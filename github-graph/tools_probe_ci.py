#!/usr/bin/env python3
"""Probe GitHub for CI-retrigger comment patterns in ClickHouse/ClickHouse.

Goal for the author -> PR -> CI-retrigger graph: find out (a) whether GitHub
search indexes PR comment bodies, (b) what real CI retrigger comments/bots
look like in this repo, (c) rough volume.
"""
import json
import subprocess
import urllib.parse


def gh(path):
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True,
                       timeout=120)
    if p.returncode != 0:
        return {"_error": p.stderr[:200]}
    return json.loads(p.stdout)


def count_prs_with_phrase(phrase):
    q = urllib.parse.quote('repo:ClickHouse/ClickHouse type:pr "%s"' % phrase)
    d = gh("search/issues?q=%s&per_page=1" % q)
    if isinstance(d, dict) and "total_count" in d:
        return d["total_count"]
    return d


print("== search total_count per phrase (does search cover comments?) ==")
for ph in ["retest this please", "re-run", "rerun", "retest", "trigger ci",
           "run ci", "retrigger", "test this please", "ok to test",
           "build this please", "Jenkins said", "CI is failing"]:
    print("%-22s %s" % (ph, count_prs_with_phrase(ph)))

print("\n== sample recent closed PR comments (real workflow) ==")
d = gh("repos/ClickHouse/ClickHouse/pulls?state=closed&sort=updated&direction=desc&per_page=3")
for pr in d if isinstance(d, list) else []:
    num = pr["number"]
    print("\n=== PR #%d %s" % (num, pr["title"][:70]))
    cs = gh("repos/ClickHouse/ClickHouse/issues/%d/comments?per_page=40" % num)
    if isinstance(cs, list):
        for c in cs[:25]:
            body = " ".join(c["body"].split())[:110]
            print("  %-26s %s" % (c["user"]["login"], body))
    else:
        print("  ", cs)