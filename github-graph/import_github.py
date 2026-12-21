#!/usr/bin/env python3
"""Load scraped JSONL into ClickHouse github_graph DB. ASCII source only.

Usage:
  python3 import_github.py [--data-dir data] [--batch 2000] [--optimize]

Steps: apply schema.sql, stream issues.jsonl / pulls.jsonl into
ReplacingMergeTree (re-imports dedupe by number), parse PR bodies for
closes/fixes/resolves references into closes_edges, optional OPTIMIZE FINAL.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CLOSE_RE = re.compile(r"(?:clos\w+|fix\w+|resolve\w+)[\s.:]*#(\d+)", re.I)
URL_RE = re.compile(r"github\.com/[\w.-]+/[\w.-]+/issues/(\d+)")


def ch(sql, stdin_text=None):
    cmd = ["clickhouse", "client", "--query", sql]
    p = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("clickhouse failed: %s\n%s" % (sql[:120], p.stderr[:2000]))
    return p.stdout


def ch_file(sql_file):
    with open(sql_file, encoding="utf-8") as f:
        text = f.read()
    p = subprocess.run(["clickhouse", "client", "--multiquery"],
                       input=text, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("schema apply failed: %s" % p.stderr[:2000])


def insert_rows(table, rows):
    if not rows:
        return
    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    ch("INSERT INTO github_graph.%s FORMAT JSONEachRow" % table, payload)


def load_file(path, table, batch, rows=None, n=0):
    """Stream one JSONL file into a table; returns (rows, n) for chaining."""
    rows, n = rows or [], n
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
            if len(rows) >= batch:
                insert_rows(table, rows)
                n += len(rows)
                rows = []
                print("  %s: %d rows loaded" % (table, n), flush=True)
    insert_rows(table, rows)
    n += len(rows)
    return rows, n


def load_items(fname, table, batch):
    path = os.path.join(DATA_DIR, fname + ".jsonl")
    if not os.path.exists(path):
        print("no %s.jsonl, skipping" % fname)
        return
    _, n = load_file(path, table, batch)
    print("%s: total %d rows" % (table, n))
    # incremental delta files from scrape_github --incremental (F5)
    for delta in sorted(glob.glob(os.path.join(
            DATA_DIR, "delta-%s-*.jsonl" % fname))):
        _, dn = load_file(delta, table, batch)
        print("%s: delta %s +%d rows" % (table, os.path.basename(delta), dn))


def load_edges(batch):
    files = []
    main = os.path.join(DATA_DIR, "pulls.jsonl")
    if os.path.exists(main):
        files.append(main)
    deltas = sorted(glob.glob(os.path.join(DATA_DIR, "delta-pulls-*.jsonl")))
    files += deltas
    if not files:
        print("no pulls.jsonl, skipping edges")
        return
    rows, n = [], 0
    delta_closes = {}  # pr -> current closes set (only for delta files, F23)
    for path in files:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                pr = json.loads(line)
                # GitHub-parsed closing links only; body-regex mentions proved to
                # be false positives (URL references are not closing links).
                nums = set(pr.get("closes") or [])
                if path in deltas:
                    delta_closes[pr["number"]] = nums
                for num in nums:
                    rows.append({"pr_number": pr["number"],
                                 "issue_number": int(num),
                                 "source": "body"})
                if len(rows) >= batch:
                    insert_rows("closes_edges", rows)
                    n += len(rows)
                    rows = []
    insert_rows("closes_edges", rows)
    n += len(rows)
    print("closes_edges: total %d rows" % n)
    # prune edges for PRs re-scraped in deltas whose closing links shrank (F23)
    for prnum, keep in delta_closes.items():
        if keep:
            ch("ALTER TABLE github_graph.closes_edges DELETE "
               "WHERE pr_number = %d AND issue_number NOT IN (%s) "
               "SETTINGS mutations_sync = 1"
               % (prnum, ",".join(str(x) for x in sorted(keep))))
        else:
            ch("ALTER TABLE github_graph.closes_edges DELETE "
               "WHERE pr_number = %d SETTINGS mutations_sync = 1" % prnum)


def main():
    global DATA_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.path.join(HERE, "data"))
    ap.add_argument("--batch", type=int, default=2000)
    ap.add_argument("--optimize", action="store_true")
    args = ap.parse_args()
    DATA_DIR = args.data_dir

    ch_file(os.path.join(HERE, "schema.sql"))
    print("schema applied")
    load_items("issues", "issues", args.batch)
    load_items("pulls", "pull_requests", args.batch)
    load_edges(args.batch)
    if args.optimize:
        for t in ("issues", "pull_requests", "closes_edges"):
            ch("OPTIMIZE TABLE github_graph.%s FINAL" % t)
        print("optimized")
    out = ch("SELECT 'issues', count() FROM github_graph.issues FINAL "
             "UNION ALL SELECT 'pulls', count() FROM github_graph.pull_requests FINAL "
             "UNION ALL SELECT 'closes_edges', count() FROM github_graph.closes_edges FINAL "
             "FORMAT TSV")
    print(out)


if __name__ == "__main__":
    main()