#!/usr/bin/env python3
"""Scrape GitHub Actions workflow runs (event=pull_request) per day.

Ground truth for CI re-runs: run_attempt > 1, with the triggering actor.
GitHub caps the runs listing at 1,000 rows per query, so for days whose
total_count > 1000 we also pull the non-completed status subsets and
union them by run id (dedup); days still short are flagged truncated.

Runs with run_attempt > 1 newer than --attempts-days get their latest
attempt fetched (/actions/runs/{id}/attempts/{n}) for the true
re-trigger actor + start time (actor_source='attempt'), as the review
asked; older re-runs keep the run-level actor.

Output: data_actions/runs.jsonl (one JSON per run, PR list embedded)
State:  data_actions/state.json (done days -> resume-safe)
UTC:    API timestamps are kept as-is (true UTC wall time).

Run: python scrape_actions.py [--from 2026-02-16] [--to YYYY-MM-DD]
                               [--attempts-days 7]
"""
import argparse
import json
import os
import re
import subprocess
import time
import datetime
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data_actions")
REPO = "ClickHouse/ClickHouse"
FIRST_DAY = date(2026, 2, 16)  # first day with PR-event runs (probed)
STATUSES = ["cancelled", "action_required", "in_progress", "waiting",
            "queued", "requested", "pending"]
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def gh_api(path, tries=6):
    """gh api GET with backoff on rate limits / transient errors."""
    delay = 20
    err = ""
    for i in range(tries):
        p, err = None, ""
        try:
            p = subprocess.run(["gh", "api", path], capture_output=True,
                               text=True, timeout=300)
        except subprocess.TimeoutExpired:
            err = "timeout"
        if p is not None and p.returncode == 0:
            out = p.stdout.strip()
            if out:
                try:
                    return json.loads(out)
                except json.JSONDecodeError:
                    err = "bad json"
            else:
                err = "empty stdout"  # gh glitch seen on graphql; retry
        else:
            err = (p.stderr or "")[:200] if p else err
        if "403" in err or "429" in err or "rate limit" in err.lower():
            delay = max(delay, 120)
        log("  retry %d/%s in %ds (%s)" % (i + 1, path[:60], delay, err[:80]))
        time.sleep(delay)
        delay = min(delay * 2, 600)
    raise RuntimeError("gh api failed after retries: %s (%s)" % (path[:80], err))


def fetch_day(d):
    """All runs created on day d. Returns (runs_by_id, total_count)."""
    runs = {}
    base = ("repos/%s/actions/runs?event=pull_request&created=%s"
            % (REPO, d))
    total = None
    for page in range(1, 11):  # hard API cap: 10 pages x 100
        batch = gh_api(base + "&per_page=100&page=%d" % page)
        if total is None:
            total = int(batch.get("total_count") or 0)
        wrs = batch.get("workflow_runs") or []
        for r in wrs:
            rid = r.get("id")
            if rid is None:
                continue
            runs[rid] = r
        if len(wrs) < 100:
            break
    if total is not None and total > 1000:
        # recover the truncated tail: union non-completed status subsets
        for st in STATUSES:
            for page in range(1, 11):
                batch = gh_api(base + "&status=%s&per_page=100&page=%d"
                               % (st, page))
                wrs = batch.get("workflow_runs") or []
                for r in wrs:
                    rid = r.get("id")
                    if rid is not None:
                        runs.setdefault(rid, r)
                if len(wrs) < 100:
                    break
        # completed runs beyond 1,000 stay lost under status=completed;
        # conclusion subsets slice the same set differently (F22)
        for concl in ("success", "failure", "cancelled", "skipped",
                      "timed_out", "neutral", "startup_failure", "stale"):
            for page in range(1, 11):
                batch = gh_api(base + "&conclusion=%s&per_page=100&page=%d"
                               % (concl, page))
                wrs = batch.get("workflow_runs") or []
                for r in wrs:
                    rid = r.get("id")
                    if rid is not None:
                        runs.setdefault(rid, r)
                if len(wrs) < 100:
                    break
    return runs, (total or 0)


def slim(r, actor, actor_source, started=None):
    prs = [int(p["number"]) for p in (r.get("pull_requests") or [])
           if p.get("number")]
    return {
        "run_id": int(r["id"]),
        "pr_numbers": prs,
        "run_number": int(r.get("run_number") or 0),
        "run_attempt": int(r.get("run_attempt") or 1),
        "workflow": (r.get("name") or "")[:80],
        "event": r.get("event") or "",
        "status": r.get("status") or "",
        "conclusion": r.get("conclusion") or "",
        "created_at": (r.get("created_at") or "").replace("Z", "")
                      .replace("T", " "),
        "started_at": (started or r.get("run_started_at")
                       or "").replace("Z", "").replace("T", " "),
        "actor": actor,
        "actor_source": actor_source,
        "url": r.get("html_url") or "",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="dfrom", default=FIRST_DAY.isoformat())
    ap.add_argument("--to", dest="dto", default=None)
    ap.add_argument("--attempts-days", type=int, default=7,
                    help="fetch attempt details for re-runs newer than N days")
    ap.add_argument("--rolling-days", type=int, default=7,
                    help="re-fetch days younger than N days even if marked done (F4)")
    args = ap.parse_args()
    today_utc = datetime.datetime.now(datetime.timezone.utc).date()
    d0 = date.fromisoformat(args.dfrom)
    d1 = date.fromisoformat(args.dto) if args.dto else today_utc
    os.makedirs(DATA, exist_ok=True)
    state_path = os.path.join(DATA, "state.json")
    state = {"done": []}
    if os.path.exists(state_path):
        with open(state_path) as f:
            state = json.load(f)
    done = set(state.get("done") or [])
    out = open(os.path.join(DATA, "runs.jsonl"), "a")
    attempt_cutoff = today_utc - timedelta(days=args.attempts_days)
    freeze_before = today_utc - timedelta(days=args.rolling_days)
    n_days = n_runs = n_reruns = 0
    d = d0
    while d <= d1:
        ds = d.isoformat()
        if ds in done and d <= freeze_before:
            d += timedelta(days=1)
            continue  # frozen day; recent days are re-fetched (F4)
        runs, total = fetch_day(ds)
        n_trunc = 0
        for rid, r in runs.items():
            actor = ((r.get("triggering_actor") or {}).get("login") or "")
            asrc = "run"
            started = (r.get("run_started_at") or "").replace("Z", "")
            att = int(r.get("run_attempt") or 1)
            if att > 1 and ds >= attempt_cutoff.isoformat():
                # review fix: attempt-level actor is the true re-trigger
                try:
                    a = gh_api("repos/%s/actions/runs/%d/attempts/%d"
                               % (REPO, rid, att), tries=3)
                    actor = ((a.get("triggering_actor") or {}).get("login")
                             or actor)
                    asrc = "attempt"
                    started = (a.get("run_started_at") or started
                               ).replace("Z", "")
                except RuntimeError:
                    pass  # keep run-level actor
            out.write(json.dumps(slim(r, actor, asrc, started)) + "\n")
            n_runs += 1
            if att > 1:
                n_reruns += 1
        truncated = total > len(runs)
        if truncated:
            n_trunc = total - len(runs)
        with open(os.path.join(DATA, "day_meta.jsonl"), "a") as mf:
            mf.write(json.dumps({"day": ds, "api_total": total,
                                 "recovered": len(runs),
                                 "truncated_missing": n_trunc}) + "\n")
        out.flush()
        done.add(ds)
        state["done"] = sorted(done)
        tmp = state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, state_path)
        n_days += 1
        log("%s: %d runs (api total %d%s)" % (ds, len(runs), total,
            ", TRUNCATED +%d missing" % n_trunc if truncated else ""))
        d += timedelta(days=1)
    out.close()
    log("DONE %d days, %d runs (%d re-runs)" % (n_days, n_runs, n_reruns))


if __name__ == "__main__":
    main()