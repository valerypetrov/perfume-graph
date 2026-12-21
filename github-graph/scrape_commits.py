#!/usr/bin/env python3
"""Collect ALL ClickHouse commits - two resumable streams.

1. master: full history reachable from master (~346k commits) via REST
   /commits with sha-anchor pagination (sha=<oldest sha of prev page>,
   skip the anchor itself; avoids the deep-page 422 limit). ~0.95s/page.
2. pr: per-PR branch commits (the pushes that trigger PR CI) via
   GraphQL, 50 aliased pullRequest.commits queries per batch, with
   pagination past 100 commits.
3. force: per-PR force-push events (HeadRefForcePushedEvent). A force
   push replaces the branch, so its commits vanish from stream 2; the
   event keeps the new head commit, the pusher and the push time.

Outputs: data_commits/master.jsonl     {oid, at, name, email, login, msg}
         data_commits/pr_commits.jsonl {pr, oid, at, name, email, login, msg}
         data_commits/force_pushes.jsonl {pr, at, actor, before, after, after_at}
State:   data_commits/state.json (anchors/checkpoints; SIGTERM-safe).

Run full:  python -u scrape_commits.py > data_commits/scrape.log 2>&1 &
Smoke:     python scrape_commits.py --only master --master-pages 3
           python scrape_commits.py --only pr --pr-limit 150
"""
import json
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data_commits")
PAGE = 100     # commits per REST page
BATCH = 50     # PRs per GraphQL query
CPAGE = 100    # commits per GraphQL page

stop = False


def on_term(signum, frame):
    global stop
    stop = True


signal.signal(signal.SIGTERM, on_term)
signal.signal(signal.SIGINT, on_term)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def gh_api(path, max_tries=6):
    for attempt in range(max_tries):
        p, err = None, ""
        try:
            p = subprocess.run(["gh", "api", path], capture_output=True,
                               text=True, timeout=180)
        except subprocess.TimeoutExpired:
            p = None
            err = "timeout"
        if p is not None and p.returncode == 0:
            return json.loads(p.stdout or "null")
        err = (p.stderr if p else "") or err
        low = err.lower()
        if "rate limit" in low or "403" in err or "secondary" in low:
            wait = 120 * (attempt + 1)
            log("rate limited (%ds): %s" % (wait, err[:140]))
            time.sleep(wait)
            continue
        if re.search(r"HTTP 5\d\d", err) or "timeout" in low:
            wait = 20 * (attempt + 1)
            log("transient error (%ds retry): %s" % (wait, err[:120]))
            time.sleep(wait)
            continue
        raise RuntimeError("gh api failed on %s: %s" % (path[:90], err[:250]))
    raise RuntimeError("gave up on %s" % path[:90])


def gql(payload, max_tries=8):
    for attempt in range(max_tries):
        p, err = None, ""
        try:
            p = subprocess.run(["gh", "api", "graphql", "--input", "-"],
                               input=json.dumps(payload), capture_output=True,
                               text=True, timeout=300)
        except subprocess.TimeoutExpired:
            p = None
            err = "timeout"
        if p is not None and p.returncode == 0:
            try:
                return json.loads(p.stdout)
            except ValueError:
                # gh exited 0 but stdout was empty/truncated (GitHub blip)
                p = None
                err = "unexpected end of JSON input"
        err = (p.stderr if p else "") or err
        low = err.lower()
        if "rate limit" in low or "403" in err:
            wait = 300 * (attempt + 1)
            log("graphql rate limited (%ds): %s" % (wait, err[:150]))
            time.sleep(wait)
            continue
        if (re.search(r"HTTP 5\d\d", err) or "timeout" in low
                or "timed out" in low or "json" in low):
            wait = 20 * (attempt + 1)
            log("transient graphql error (%ds retry): %s" % (wait, err[:120]))
            time.sleep(wait)
            continue
        raise RuntimeError("graphql failed: %s" % err[:300])
    raise RuntimeError("gave up after %d tries" % max_tries)


def rate_check(res="core"):
    try:
        p = subprocess.run(["gh", "api", "rate_limit"], capture_output=True,
                           text=True, timeout=60)
        g = json.loads(p.stdout)["resources"][res]
        if int(g["remaining"]) < 300:
            wait = max(60, int(g["reset"]) - int(time.time()) + 30)
            log("%s budget low (%s), sleeping %ds"
                % (res, g["remaining"], wait))
            time.sleep(wait)
    except Exception as e:
        log("rate_check failed: %s" % e)


def load_state():
    p = os.path.join(DATA, "state.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return {}


def save_state(st):
    path = os.path.join(DATA, "state.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def stream_master(st, out, max_pages=None):
    """Page-based full-DAG walk. NB: sha-anchor pagination (sha=<last sha>)
    follows only ONE lineage and misses merge-side commits (measured:
    101k collected vs 345,789 total, PR-branch commits absent) - the
    page parameter walks the real DAG. New commits prepend and shift
    pages during a long run: an ascending scan yields boundary dupes
    (deduped by oid on import), never gaps. Ends when a page returns
    fewer than PAGE items."""
    ms = st.setdefault("master", {})
    if "last_sha" in ms and "page" not in ms:
        # legacy anchor-based state: that walk followed one lineage only
        # (101k of 345,789 commits) - discard and redo page-based
        log("resetting legacy anchor-based master state")
        ms.clear()
    if ms.get("done"):
        log("master stream already done (%d commits)" % ms.get("count", 0))
        return
    page = ms.get("page", 0)
    count = ms.get("count", 0)
    while not stop:
        page += 1
        items = gh_api("repos/ClickHouse/ClickHouse/commits"
                       "?sha=master&per_page=%d&page=%d" % (PAGE, page))
        if not isinstance(items, list):
            log("unexpected response on page %d: %r"
                % (page, str(items)[:150]))
            break
        for c in items:
            cm = c.get("commit") or {}
            ca = cm.get("author") or {}
            out.write(json.dumps({
                "oid": c.get("sha", ""),
                "at": (ca.get("date") or "").replace("T", " ").replace("Z", ""),
                "name": ca.get("name") or "",
                "email": ca.get("email") or "",
                "login": ((c.get("author") or {}).get("login")) or "",
                "msg": (cm.get("message") or "").split("\n")[0][:400],
            }) + "\n")
        out.flush()
        count += len(items)
        ms["page"] = page
        ms["count"] = count
        save_state(st)
        if page % 50 == 0:
            rate_check("core")
            log("master: page %d, %d commits" % (page, count))
        if len(items) < PAGE or page > 4200:
            ms["done"] = True
            save_state(st)
            log("master DONE: %d commits, %d pages" % (count, page))
            break
        if max_pages and page >= max_pages:
            log("master smoke stop at page %d" % page)
            break
        time.sleep(0.25)


def ch_prs(since=None):
    q = ("SELECT number FROM github_graph.pull_requests "
         "FINAL ORDER BY number")
    if since:
        q = ("SELECT number FROM github_graph.pull_requests "
             "FINAL WHERE updated_at >= toDateTime('%s') "
             "ORDER BY number" % since)
    p = subprocess.run(["clickhouse", "client", "--query", q],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("clickhouse failed: %s" % p.stderr[:200])
    return [int(x) for x in p.stdout.split()]


def _commit_node_fields():
    return ("commit { oid messageHeadline committedDate "
            "author { name email user { login } } }")


def build_q(batch):
    parts = []
    for i, n in enumerate(batch):
        parts.append(
            "p%d: pullRequest(number: %d) { number commits(first: %d) "
            "{ totalCount pageInfo { endCursor hasNextPage } nodes { %s } } }"
            % (i, n, CPAGE, _commit_node_fields()))
    return ('query { repository(owner: "ClickHouse", name: "ClickHouse") '
            "{ %s } }" % " ".join(parts))


def fetch_more(num, after):
    q = ('query { repository(owner: "ClickHouse", name: "ClickHouse") '
         '{ pullRequest(number: %d) { commits(first: %d, after: "%s") '
         "{ pageInfo { endCursor hasNextPage } nodes { %s } } } } }"
         % (num, CPAGE, after, _commit_node_fields()))
    resp = gql({"query": q})
    pr = ((resp.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        return [], None, False
    conn = pr.get("commits") or {}
    pi = conn.get("pageInfo") or {}
    return conn.get("nodes") or [], pi.get("endCursor"), bool(pi.get("hasNextPage"))


def stream_pr(st, out, limit=0, since=None):
    ps = st.setdefault("pr", {})
    if ps.get("finished") and not since:
        log("pr stream already finished")
        return
    prs = ch_prs(since)
    if limit:
        prs = prs[:limit]
    batches = [prs[i:i + BATCH] for i in range(0, len(prs), BATCH)]
    done = 0 if since else ps.get("done", 0)
    if not isinstance(done, int):  # corrupted legacy state guard
        done = 0
    log("pr commits: %d PRs, %d batches, resuming after %d"
        % (len(prs), len(batches), done))
    rows = ps.get("rows", 0)
    start_done = done
    t0 = time.time()
    for bi in range(done, len(batches)):
        if stop:
            log("SIGTERM - pr checkpoint at %d" % bi)
            break
        if bi > done and bi % 50 == 0:
            rate_check("graphql")
        try:
            resp = gql({"query": build_q(batches[bi])})
            data = ((resp.get("data") or {}).get("repository")) or {}
            if resp.get("errors"):
                log("batch %d partial errors: %s"
                    % (bi, str(resp["errors"])[:150]))
            for key, pr in data.items():
                if not pr:
                    continue
                num = pr["number"]
                conn = pr.get("commits") or {}
                nodes = list(conn.get("nodes") or [])
                pi = conn.get("pageInfo") or {}
                npg = 0
                while pi.get("hasNextPage") and npg < 30:
                    more, cur, has = fetch_more(num, pi.get("endCursor"))
                    nodes.extend(more)
                    pi = {"hasNextPage": has, "endCursor": cur}
                    npg += 1
                    if not more:
                        break
                for nd in nodes:
                    c = nd.get("commit") or {}
                    a = c.get("author") or {}
                    u = a.get("user") or {}
                    out.write(json.dumps({
                        "pr": num, "oid": c.get("oid", ""),
                        "at": (c.get("committedDate") or "")
                              .replace("T", " ").replace("Z", ""),
                        "name": a.get("name") or "",
                        "email": a.get("email") or "",
                        "login": u.get("login") or "",
                        "msg": (c.get("messageHeadline") or "")[:400],
                    }) + "\n")
                    rows += 1
                out.flush()
        except Exception as e:
            log("pr batch %d failed: %s" % (bi, e))
            sys.exit(1)  # F20: do not report FINISHED after a failed batch
        done = bi + 1
        ps["done"] = done
        ps["rows"] = rows
        save_state(st)
        if bi % 10 == 0 or bi == len(batches) - 1:
            el = time.time() - t0
            log("pr batch %d/%d (%.0fs, %.2f batch/s) rows=%d"
                % (bi + 1, len(batches), el,
                   (done - start_done) / max(el, 0.001), rows))
    if not stop and done >= len(batches) and not limit and not since:
        ps["finished"] = True
        save_state(st)
        log("pr FINISHED: %d commit rows" % rows)


FORCE_NODE = ("... on HeadRefForcePushedEvent { createdAt actor { login } "
              "beforeCommit { oid } afterCommit { oid committedDate } }")


def build_fq(batch):
    parts = []
    for i, n in enumerate(batch):
        parts.append(
            "p%d: pullRequest(number: %d) { number timelineItems(itemTypes: "
            "[HEAD_REF_FORCE_PUSHED_EVENT], first: %d) { pageInfo "
            "{ endCursor hasNextPage } nodes { %s } } }"
            % (i, n, CPAGE, FORCE_NODE))
    return ('query { repository(owner: "ClickHouse", name: "ClickHouse") '
            "{ %s } }" % " ".join(parts))


def fetch_more_force(num, after):
    q = ('query { repository(owner: "ClickHouse", name: "ClickHouse") '
         '{ pullRequest(number: %d) { timelineItems(itemTypes: '
         '[HEAD_REF_FORCE_PUSHED_EVENT], first: %d, after: "%s") '
         "{ pageInfo { endCursor hasNextPage } nodes { %s } } } } }"
         % (num, CPAGE, after, FORCE_NODE))
    resp = gql({"query": q})
    pr = ((resp.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        return [], None, False
    conn = pr.get("timelineItems") or {}
    pi = conn.get("pageInfo") or {}
    return conn.get("nodes") or [], pi.get("endCursor"), bool(pi.get("hasNextPage"))


def stream_force(st, out, limit=0, numbers=None, since=None):
    fs = st.setdefault("force", {})
    if fs.get("finished") and not numbers and not since:
        log("force stream already finished")
        return
    prs = numbers or ch_prs(since)
    if limit:
        prs = prs[:limit]
    batches = [prs[i:i + BATCH] for i in range(0, len(prs), BATCH)]
    done = 0 if (numbers or since) else fs.get("done", 0)
    log("force pushes: %d PRs, %d batches, resuming after %d"
        % (len(prs), len(batches), done))
    rows = 0 if (numbers or since) else fs.get("rows", 0)
    t0 = time.time()
    for bi in range(done, len(batches)):
        if stop:
            log("SIGTERM - force checkpoint at %d" % bi)
            break
        if bi > done and bi % 50 == 0:
            rate_check("graphql")
        try:
            resp = gql({"query": build_fq(batches[bi])})
            data = ((resp.get("data") or {}).get("repository")) or {}
            if resp.get("errors"):
                log("batch %d partial errors: %s"
                    % (bi, str(resp["errors"])[:150]))
            for key, pr in data.items():
                if not pr:
                    continue
                num = pr["number"]
                conn = pr.get("timelineItems") or {}
                nodes = list(conn.get("nodes") or [])
                pi = conn.get("pageInfo") or {}
                npg = 0
                while pi.get("hasNextPage") and npg < 30:
                    more, cur, has = fetch_more_force(num, pi.get("endCursor"))
                    nodes.extend(more)
                    pi = {"hasNextPage": has, "endCursor": cur}
                    npg += 1
                    if not more:
                        break
                for nd in nodes:
                    if not nd:
                        continue
                    ac = nd.get("afterCommit") or {}
                    out.write(json.dumps({
                        "pr": num,
                        "at": (nd.get("createdAt") or "")
                              .replace("T", " ").replace("Z", ""),
                        "actor": ((nd.get("actor") or {}).get("login")) or "",
                        "before": ((nd.get("beforeCommit") or {}).get("oid")) or "",
                        "after": ac.get("oid") or "",
                        "after_at": (ac.get("committedDate") or "")
                                    .replace("T", " ").replace("Z", ""),
                    }) + "\n")
                    rows += 1
                out.flush()
        except Exception as e:
            log("force batch %d failed: %s" % (bi, e))
            sys.exit(1)  # F20: do not report FINISHED after a failed batch
        if not numbers:
            fs["done"] = bi + 1
            fs["rows"] = rows
            save_state(st)
        if bi % 10 == 0 or bi == len(batches) - 1:
            log("force batch %d/%d (%.0fs) rows=%d"
                % (bi + 1, len(batches), time.time() - t0, rows))
    if (not stop and not limit and not numbers and not since
            and fs.get("done", 0) >= len(batches)):
        fs["finished"] = True
        save_state(st)
        log("force FINISHED: %d force-push rows" % rows)


def main():
    os.makedirs(DATA, exist_ok=True)
    only = None
    if "--only" in sys.argv:
        only = sys.argv[sys.argv.index("--only") + 1]
    max_pages = 0
    if "--master-pages" in sys.argv:
        max_pages = int(sys.argv[sys.argv.index("--master-pages") + 1])
    pr_limit = 0
    if "--pr-limit" in sys.argv:
        pr_limit = int(sys.argv[sys.argv.index("--pr-limit") + 1])
    updated_since = None
    if "--updated-since" in sys.argv:
        updated_since = sys.argv[sys.argv.index("--updated-since") + 1]
    st = load_state()
    if only in (None, "master"):
        with open(os.path.join(DATA, "master.jsonl"), "a") as out:
            stream_master(st, out, max_pages or None)
    if only in (None, "pr"):
        with open(os.path.join(DATA, "pr_commits.jsonl"), "a") as out:
            stream_pr(st, out, pr_limit, updated_since)
    if only in (None, "force"):
        numbers = None
        if "--prs" in sys.argv:
            numbers = [int(x) for x in
                       sys.argv[sys.argv.index("--prs") + 1].split(",")]
        name = "force_smoke.jsonl" if numbers else "force_pushes.jsonl"
        with open(os.path.join(DATA, name), "a") as out:
            stream_force(st, out, pr_limit, numbers, updated_since)
    save_state(st)
    log("EXIT: master=%s pr=%s force=%s"
        % (st.get("master", {}).get("done"), st.get("pr", {}).get("finished"),
           st.get("force", {}).get("finished")))


if __name__ == "__main__":
    main()