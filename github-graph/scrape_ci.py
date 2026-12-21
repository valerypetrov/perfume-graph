#!/usr/bin/env python3
"""Scrape CI-related comment events for ClickHouse PRs.

Source (default: ALL PRs from ClickHouse - a 50-PR comment batch costs
~0-1 GraphQL points and ~1s, so a full 102k-PR pass is cheap):
  python scrape_ci.py               # all PRs from github_graph.pull_requests
  python scrape_ci.py --candidates  # only PRs from data_ci/candidates.json
  python scrape_ci.py --limit 200   # smoke test: first N PRs only

For each PR fetch issue comments via aliased GraphQL (50 PRs/query,
paginating past the 100-comment page) and extract:
  - ci_report : bot comment containing 'CI automatic comment start :report:'
                (one per CI workflow run report)
  - retrigger : human comment matching a CI-retrigger phrase regex

Output: data_ci/events.jsonl  {pr, type, author, at, phrase, url}
Checkpoint: data_ci/state_ci.json {"done": N, "source": "..."} - resume safe
  (changing source resets the checkpoint; ci_events dedupes by url anyway).
Run:    nohup python -u scrape_ci.py > data_ci/scrape.log 2>&1 &
"""
import json
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data_ci")
BATCH = 50   # aliased pullRequest subqueries per GraphQL query
PAGE = 100   # comments fetched per page

BOT_MARKER = "CI automatic comment start :report:"
PATTERNS = [
    ("retest", re.compile(r"(?i)/retest|\bre-?tests?\b")),
    ("rerun", re.compile(r"(?i)\bre-?runs?\b|\bre-?running\b")),
    ("retrigger", re.compile(r"(?i)\bre-?trigger(s|ed|ing)?\b")),
    ("trigger ci", re.compile(r"(?i)\btrigger.{0,24}\bci\b")),
    ("run ci", re.compile(r"(?i)\brun.{0,24}\bci\b")),
    ("jenkins-style", re.compile(r"(?i)\b(test|build) this please\b|\bok to test\b")),
]

stop = False


def on_term(signum, frame):
    global stop
    stop = True


signal.signal(signal.SIGTERM, on_term)
signal.signal(signal.SIGINT, on_term)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def gql(payload, max_tries=6):
    for attempt in range(max_tries):
        p = subprocess.run(["gh", "api", "graphql", "--input", "-"],
                           input=json.dumps(payload), capture_output=True,
                           text=True, timeout=300)
        if p.returncode == 0:
            return json.loads(p.stdout)
        err = p.stderr
        if "rate limit" in err.lower() or "403" in err:
            wait = 300 * (attempt + 1)
            log("rate limited (%ds): %s" % (wait, err[:150]))
            time.sleep(wait)
            continue
        raise RuntimeError("graphql failed: %s" % err[:300])
    raise RuntimeError("gave up after %d tries" % max_tries)


def rate_check():
    try:
        p = subprocess.run(["gh", "api", "rate_limit"], capture_output=True,
                           text=True, timeout=60)
        g = json.loads(p.stdout)["resources"]["graphql"]
        if int(g["remaining"]) < 300:
            wait = max(60, int(g["reset"]) - int(time.time()) + 30)
            log("graphql budget low (%s), sleeping %ds" % (g["remaining"], wait))
            time.sleep(wait)
    except Exception as e:
        log("rate_check failed: %s" % e)


def ch_all_prs():
    p = subprocess.run(["clickhouse", "client", "--query",
                        "SELECT number FROM github_graph.pull_requests "
                        "FINAL ORDER BY number"],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("clickhouse failed: %s" % p.stderr[:200])
    return [int(x) for x in p.stdout.split()]


def match_phrase(body):
    for label, rx in PATTERNS:
        if rx.search(body):
            return label
    return None


def build_query(batch):
    parts = []
    for i, n in enumerate(batch):
        parts.append(
            "p%d: pullRequest(number: %d) { number comments(first: %d) "
            "{ totalCount pageInfo { endCursor hasNextPage } "
            "nodes { databaseId body author { login } createdAt url } } }"
            % (i, n, PAGE))
    return ('query { repository(owner: "ClickHouse", name: "ClickHouse") '
            "{ %s } }" % " ".join(parts))


def fetch_more(num, after):
    """One extra comment page for a PR with >100 comments."""
    q = ('query { repository(owner: "ClickHouse", name: "ClickHouse") '
         '{ pullRequest(number: %d) { comments(first: %d, after: "%s") '
         "{ pageInfo { endCursor hasNextPage } "
         "nodes { databaseId body author { login } createdAt url } } } } }"
         % (num, PAGE, after))
    resp = gql({"query": q})
    pr = ((resp.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        return [], None, False
    conn = pr.get("comments") or {}
    pi = conn.get("pageInfo") or {}
    return conn.get("nodes") or [], pi.get("endCursor"), bool(pi.get("hasNextPage"))


def extract(nodes, num, out, counters):
    for c in nodes:
        body = c.get("body") or ""
        login = ((c.get("author") or {}).get("login")) or ""
        at = (c.get("createdAt") or "").replace("T", " ").replace("Z", "")
        url = c.get("url", "")
        if BOT_MARKER in body:
            out.write(json.dumps({"pr": num, "type": "ci_report",
                                  "author": login, "at": at, "phrase": "",
                                  "url": url}) + "\n")
            counters["ci_report"] += 1
        elif not login.endswith("[bot]"):
            label = match_phrase(body)
            if label:
                out.write(json.dumps({"pr": num, "type": "retrigger",
                                      "author": login, "at": at,
                                      "phrase": label, "url": url}) + "\n")
                counters["retrigger"] += 1


def ch_prs_updated(since):
    p = subprocess.run(["clickhouse", "client", "--query",
                        "SELECT number FROM github_graph.pull_requests "
                        "FINAL WHERE updated_at >= toDateTime('%s') "
                        "ORDER BY number" % since],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("clickhouse failed: %s" % p.stderr[:200])
    return [int(x) for x in p.stdout.split()]


def main():
    use_cand = "--candidates" in sys.argv
    limit = 0
    if "--limit" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--limit") + 1])
    min_number = 0
    if "--min-number" in sys.argv:
        min_number = int(sys.argv[sys.argv.index("--min-number") + 1])
    updated_since = None
    if "--updated-since" in sys.argv:
        updated_since = sys.argv[sys.argv.index("--updated-since") + 1]
    os.makedirs(DATA, exist_ok=True)

    if use_cand:
        with open(os.path.join(DATA, "candidates.json")) as f:
            prs = json.load(f)["all"]
        source = "candidates"
    else:
        if updated_since:
            prs = ch_prs_updated(updated_since)
            source = "updated"
        else:
            prs = ch_all_prs()
            source = "all"
    if limit:
        prs = prs[:limit]
    if min_number:
        prs = [p for p in prs if p > min_number]
    log("source=%s: %d PRs" % (source, len(prs)))

    state_path = os.path.join(DATA, "state_ci.json")
    done = 0
    if os.path.exists(state_path):
        with open(state_path) as f:
            st = json.load(f)
        done = st.get("done", 0) if st.get("source") == source else 0
    if min_number or updated_since:
        done = 0  # batch list changed by the filter
    batches = [prs[i:i + BATCH] for i in range(0, len(prs), BATCH)]
    log("%d batches, resuming after %d" % (len(batches), done))

    out = open(os.path.join(DATA, "events.jsonl"), "a")
    counters = {"retrigger": 0, "ci_report": 0}
    t0 = time.time()
    for bi in range(done, len(batches)):
        if stop:
            log("SIGTERM - checkpoint at %d" % bi)
            break
        if bi > done and bi % 50 == 0:
            rate_check()
        try:
            resp = gql({"query": build_query(batches[bi])})
            data = ((resp.get("data") or {}).get("repository")) or {}
            if resp.get("errors"):
                log("batch %d partial errors: %s" % (bi, str(resp["errors"])[:150]))
            for key, pr in data.items():
                if not pr:
                    continue
                num = pr["number"]
                conn = pr.get("comments") or {}
                nodes = list(conn.get("nodes") or [])
                pi = conn.get("pageInfo") or {}
                npages = 0
                while pi.get("hasNextPage") and npages < 20:
                    more, cur, has = fetch_more(num, pi.get("endCursor"))
                    nodes.extend(more)
                    pi = {"hasNextPage": has, "endCursor": cur}
                    npages += 1
                    if not more:
                        break
                extract(nodes, num, out, counters)
        except Exception as e:
            log("batch %d failed: %s" % (bi, e))
            sys.exit(1)  # F20: a failed batch must fail the run, not "FINISH"
        out.flush()
        done = bi + 1
        tmp = state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"done": done, "source": source}, f)
        os.replace(tmp, state_path)
        if bi % 10 == 0 or bi == len(batches) - 1:
            el = time.time() - t0
            log("batch %d/%d (%.0fs elapsed, %.1f batch/s) retrigger=%d "
                "ci_report=%d" % (bi + 1, len(batches), el,
                                  (bi + 1) / max(el, 1),
                                  counters["retrigger"], counters["ci_report"]))
    out.close()
    el = time.time() - t0
    log("FINISHED batches=%d/%d (%.0fs) retrigger=%d ci_report=%d"
        % (done, len(batches), el, counters["retrigger"], counters["ci_report"]))


if __name__ == "__main__":
    main()