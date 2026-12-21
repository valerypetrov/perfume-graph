#!/usr/bin/env python3
"""Resumable GitHub issues+PRs scraper -> JSONL, via GraphQL cursor pagination.

GitHub REST rejects offset pagination (page=) beyond ~10k items with HTTP 422,
so we use GraphQL connections with after/endCursor cursors, which also give
clean issues/PR separation and closingIssuesReferences (GitHub-parsed links).

Streams (each independently checkpointed in data/state.json, orderBy
CREATED_AT ASC so cursors stay stable as new items append at the end):
  issues : repository.issues
  pulls  : repository.pullRequests (states OPEN/CLOSED/MERGED, isDraft,
           mergedAt, closingIssuesReferences)

Restart is safe: resume from the saved cursor; a rejected/stale cursor
restarts that stream from the beginning. Re-import dedupes by number.
SIGTERM/SIGINT: finish current page, save state, exit 0.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

MAX_RETRIES = 6

_stop = False

_ISSUE_FIELDS = """number title state stateReason body url createdAt updatedAt
closedAt author{login __typename} comments{totalCount}
labels(first:50){nodes{name}} assignees(first:20){nodes{login}}"""

_PR_FIELDS = """number title state body url createdAt updatedAt
closedAt mergedAt isDraft baseRefName headRefName author{login __typename}
comments{totalCount} labels(first:50){nodes{name}}
assignees(first:20){nodes{login}}
closingIssuesReferences(first:20){nodes{number}}"""

_QUERY_TMPL = """query($cursor: String){repository(owner:"%s",name:"%s"){
%s(first:100,after:$cursor,orderBy:{field:CREATED_AT,direction:ASC}%s){
pageInfo{hasNextPage endCursor} nodes{%s}}}}"""

QUERIES = {
    "issues": _QUERY_TMPL % ("%s", "%s", "issues", "", _ISSUE_FIELDS),
    "pulls": _QUERY_TMPL % ("%s", "%s", "pullRequests",
                            ",states:[OPEN,CLOSED,MERGED]", _PR_FIELDS),
}


def _sig(signum, frame):
    global _stop
    _stop = True


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Fetcher:
    """Fetch via `gh api graphql --input -`: gh's Go client authenticates
    reliably; python urllib in this environment gets silently downgraded to
    anonymous (60/h) on api.github.com."""

    def __init__(self, owner, name):
        self.queries = {k: q % (owner, name) for k, q in QUERIES.items()}
        self.since_rate_check = 0

    def _rate_check(self):
        p = subprocess.run(["gh", "api", "rate_limit"],
                           capture_output=True, text=True)
        if p.returncode != 0:
            return
        try:
            gql = json.loads(p.stdout)["resources"]["graphql"]
            if int(gql["remaining"]) < 300:
                wait = min(max(0, int(gql["reset"]) - int(time.time())) + 5, 3700)
                log("graphql rate low (%s left), sleeping %ds"
                    % (gql["remaining"], wait))
                time.sleep(wait)
        except (ValueError, KeyError):
            pass

    def connection(self, kind, cursor):
        """Return (nodes, pageInfo) for one GraphQL page."""
        payload = json.dumps({"query": self.queries[kind],
                              "variables": {"cursor": cursor}})
        for attempt in range(1, MAX_RETRIES + 1):
            self.since_rate_check += 1
            if self.since_rate_check >= 25:
                self.since_rate_check = 0
                self._rate_check()
            p = subprocess.run(["gh", "api", "graphql", "--input", "-"],
                               input=payload, capture_output=True, text=True)
            if p.returncode != 0:
                err = (p.stderr or "").strip()
                low = err.lower()
                if "doesn't exist on type" in low or "unknown field" in low:
                    raise RuntimeError("graphql schema error: %s" % err[:200])
                if "rate limit" in low or "secondary" in low or "abuse" in low:
                    wait = min(120 * attempt, 1800)
                    log("graphql throttle (attempt %d/%d): %s"
                        % (attempt, MAX_RETRIES, err[:160]))
                    time.sleep(wait)
                    continue
                log("gh api error (attempt %d/%d): %s"
                    % (attempt, MAX_RETRIES, err[:160]))
                time.sleep(5 * attempt)
                continue
            try:
                resp = json.loads(p.stdout)
            except ValueError as e:
                raise RuntimeError("bad JSON from gh api graphql: %s" % e)
            errors = resp.get("errors")
            data = resp.get("data")
            if errors and not data:
                msg = json.dumps(errors)[:200]
                if "rate limit" in msg.lower() or "RATE_LIMIT" in msg:
                    wait = min(300 * attempt, 1800)
                    log("graphql rate limited (attempt %d/%d), sleeping %ds"
                        % (attempt, MAX_RETRIES, wait))
                    time.sleep(wait)
                    continue
                raise RuntimeError("graphql errors: %s" % msg)
            if not data or not data.get("repository"):
                raise RuntimeError("graphql empty data: %s" % json.dumps(resp)[:200])
            conn = data["repository"]["issues" if kind == "issues"
                                else "pullRequests"]
            return conn["nodes"], conn["pageInfo"]
        raise RuntimeError("gave up on %s stream" % kind)


def norm_common(n):
    a = n.get("author") or {}
    return {
        "number": n["number"],
        "title": (n.get("title") or "").replace("\n", " ").strip(),
        "state": (n.get("state") or "").lower(),
        "state_reason": (n.get("stateReason") or "").lower(),
        "author": a.get("login") or "",
        "author_type": a.get("__typename") or "",
        "created_at": n.get("createdAt"),
        "updated_at": n.get("updatedAt"),
        "closed_at": n.get("closedAt"),
        "comments": ((n.get("comments") or {}).get("totalCount")) or 0,
        "labels": [l["name"] for l in ((n.get("labels") or {}).get("nodes") or [])
                   if l.get("name")],
        "assignees": [x["login"] for x in ((n.get("assignees") or {}).get("nodes") or [])
                      if x.get("login")],
        "body": n.get("body") or "",
        "url": n.get("url") or "",
    }


def norm_issue(n):
    return norm_common(n)


def norm_pr(n):
    row = norm_common(n)
    row["draft"] = bool(n.get("isDraft"))
    row["merged_at"] = n.get("mergedAt")
    row["base"] = n.get("baseRefName") or ""
    row["head"] = n.get("headRefName") or ""
    row["closes"] = [x["number"] for x in
                     ((n.get("closingIssuesReferences") or {}).get("nodes") or [])
                     if x.get("number")]
    return row


def load_state(outdir):
    path = os.path.join(outdir, "state.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(outdir, state):
    path = os.path.join(outdir, "state.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, path)


def run_stream(kind, fetcher, outdir, state, limit_pages=None):
    st = state.setdefault(kind, {"cursor": None, "count": 0, "done": False})
    if st.get("done"):
        log("%s: already done (%d items), skipping" % (kind, st["count"]))
        return
    st.setdefault("started", time.strftime("%Y-%m-%dT%H:%M:%S"))
    path = os.path.join(outdir, kind + ".jsonl")
    norm = norm_issue if kind == "issues" else norm_pr
    pages = 0
    while not _stop:
        if limit_pages is not None and pages >= limit_pages:
            log("%s: page limit %d reached" % (kind, limit_pages))
            break
        try:
            nodes, page_info = fetcher.connection(kind, st.get("cursor"))
        except RuntimeError as e:
            if st.get("cursor"):
                log("%s: cursor problem (%s), restarting stream" % (kind, e))
                st["cursor"] = None
                st["count"] = 0
                if os.path.exists(path):
                    os.replace(path, path + ".stale")
                save_state(outdir, state)
                continue
            raise
        with open(path, "a", encoding="utf-8") as f:
            for n in nodes:
                f.write(json.dumps(norm(n), ensure_ascii=False) + "\n")
        st["count"] += len(nodes)
        pages += 1
        if not page_info.get("hasNextPage"):
            st["done"] = True
            st["cursor"] = None
            save_state(outdir, state)
            log("%s page %d: +%d -> stream complete (%d items)"
                % (kind, pages, len(nodes), st["count"]))
            return
        st["cursor"] = page_info.get("endCursor")
        save_state(outdir, state)
        log("%s page %d: +%d (total %d, cursor=%s...)"
            % (kind, pages, len(nodes), st["count"],
               (page_info.get("endCursor") or "")[:12]))
    save_state(outdir, state)
    if _stop:
        log("%s: stopped after %d pages, resumable from cursor" % (kind, pages))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="ClickHouse/ClickHouse")
    ap.add_argument("--outdir", default=os.path.join(os.path.dirname(__file__), "data"))
    ap.add_argument("--streams", default="issues,pulls")
    ap.add_argument("--limit-pages", type=int, default=None,
                    help="max pages per stream (smoke test)")
    args = ap.parse_args()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    os.makedirs(args.outdir, exist_ok=True)
    owner, _, name = args.repo.partition("/")
    if not name:
        raise SystemExit("--repo must be OWNER/NAME")
    fetcher = Fetcher(owner, name)
    state = load_state(args.outdir)
    log("scrape start repo=%s outdir=%s state=%s"
        % (args.repo, args.outdir, json.dumps(state)))
    for kind in [s.strip() for s in args.streams.split(",") if s.strip()]:
        run_stream(kind, fetcher, args.outdir, state, args.limit_pages)
    log("scrape exit (stop=%s)" % _stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())