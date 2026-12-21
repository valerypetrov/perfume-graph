#!/usr/bin/env python3
"""Enumerate candidate PRs for the CI-retrigger graph.

GitHub search indexes PR comment bodies (verified: the bot marker
'CI automatic comment start' matches 35k+ PRs and appears nowhere else).
Search caps at 1000 results per query, so each phrase is enumerated with
recursive date-range halving until every chunk is <= 1000 items.

Output: data_ci/candidates.json  {phrase: [numbers...], all: [union]}
Run:    python tools_find_candidates.py   (foreground ~10-20 min,
        search rate limit is 30 req/min)
"""
import json
import os
import subprocess
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data_ci")
START = "2016-06-01"
END = "2026-12-31"
PHRASES = ["rerun", "re-run", "retest", "retrigger", "run ci", "trigger ci",
           "test this please", "build this please", "ok to test",
           "run the ci", "ci rerun", "pipeline rerun"]

_search_calls = 0


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def gh_json(path, max_tries=6):
    global _search_calls
    _search_calls += 1
    time.sleep(2.1)  # search API: 30 req/min
    for attempt in range(max_tries):
        p = subprocess.run(["gh", "api", path], capture_output=True, text=True,
                           timeout=120)
        if p.returncode == 0:
            return json.loads(p.stdout)
        err = p.stderr
        if "403" in err or "429" in err or "secondary rate" in err.lower():
            wait = 90 * (attempt + 1)
            log("rate limited, sleeping %ds: %s" % (wait, err[:120]))
            time.sleep(wait)
            continue
        raise RuntimeError("gh api failed: %s" % err[:300])
    raise RuntimeError("gave up after %d tries" % max_tries)


def daysplit(a, b):
    """Split [a, b] date range in half at the midpoint."""
    from datetime import date, timedelta
    da = date.fromisoformat(a)
    db = date.fromisoformat(b)
    if (db - da).days <= 7:
        return None
    mid = da + (db - da) / 2
    return a, mid.isoformat(), (mid + timedelta(days=1)).isoformat(), b


def search_range(phrase, d1, d2, depth=0):
    """Return list of PR numbers for phrase within created:d1..d2."""
    q = 'repo:ClickHouse/ClickHouse type:pr "%s" created:%s..%s' % (phrase, d1, d2)
    enc = urllib.parse.quote(q)
    d = gh_json("search/issues?q=%s&per_page=100&page=1" % enc)
    total = d.get("total_count", 0)
    if total > 1000:
        parts = daysplit(d1, d2)
        if parts is None:
            log("WARN: >1000 in %s..%s for '%s', truncating" % (d1, d2, phrase))
        else:
            out = []
            for lo, hi in ((parts[0], parts[1]), (parts[2], parts[3])):
                out.extend(search_range(phrase, lo, hi, depth + 1))
            return out
    items = d.get("items", [])
    nums = [it["number"] for it in items]
    page = 1
    while len(nums) < total and page < 10:
        page += 1
        d = gh_json("search/issues?q=%s&per_page=100&page=%d" % (enc, page))
        more = d.get("items", [])
        if not more:
            break
        nums.extend(it["number"] for it in more)
    return nums


def main():
    os.makedirs(OUT, exist_ok=True)
    result = {}
    allnums = set()
    for phrase in PHRASES:
        t0 = time.time()
        nums = search_range(phrase, START, END)
        s = set(nums)
        result[phrase] = sorted(s)
        allnums |= s
        log("phrase %-20s -> %5d PRs (%.0fs, %d search calls total)"
            % (phrase, len(s), time.time() - t0, _search_calls))
        # incremental save so a crash keeps progress
        with open(os.path.join(OUT, "candidates.json"), "w") as f:
            json.dump({"phrases": result, "all": sorted(allnums),
                       "search_calls": _search_calls}, f)
    log("DONE: union = %d candidate PRs, %d search calls"
        % (len(allnums), _search_calls))


if __name__ == "__main__":
    main()