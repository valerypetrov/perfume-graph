#!/usr/bin/env python3
"""Load data_commits/*.jsonl into ClickHouse github_graph.

  commits       <- master.jsonl     (pr_number parsed from the message
  pr_commits    <- pr_commits.jsonl    headline: 'Merge pull request #N'
                                       or squash '... (#N)'; 0 = none)
  pr_force_pushes <- force_pushes.jsonl

Rows are inserted as JSONEachRow; ReplacingMergeTree dedupes by key on
re-import. Run:
  clickhouse client < schema_commits.sql
  python import_commits.py --data-dir data_commits [--optimize]
"""
import argparse
import json
import os
import re
import subprocess
import time

MERGE_RE = re.compile(r"Merge pull request #(\d+)")
SQUASH_RE = re.compile(r"\(#(\d+)\)\s*$")
EPOCH = "1970-01-01 00:00:00"


def ch(sql, stdin=None, timeout=900):
    p = subprocess.run(["clickhouse", "client", "--query", sql],
                       input=stdin, capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("clickhouse: %s" % p.stderr[:300])


def insert_rows(table, rows):
    if not rows:
        return
    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    ch("INSERT INTO github_graph.%s FORMAT JSONEachRow" % table,
       stdin=payload + "\n")


def master_row(ev):
    msg = ev.get("msg") or ""
    m = MERGE_RE.search(msg) or SQUASH_RE.search(msg)
    return {"oid": ev.get("oid") or "",
            "committed_at": ev.get("at") or EPOCH,
            "author_name": ev.get("name") or "",
            "author_email": ev.get("email") or "",
            "author_login": ev.get("login") or "",
            "message": msg,
            "pr_number": int(m.group(1)) if m else 0}


def pr_row(ev):
    return {"pr_number": int(ev.get("pr") or 0),
            "oid": ev.get("oid") or "",
            "committed_at": ev.get("at") or EPOCH,
            "author_name": ev.get("name") or "",
            "author_email": ev.get("email") or "",
            "author_login": ev.get("login") or "",
            "message": ev.get("msg") or ""}


def force_row(ev):
    return {"pr_number": int(ev.get("pr") or 0),
            "pushed_at": ev.get("at") or EPOCH,
            "actor": ev.get("actor") or "",
            "before_oid": ev.get("before") or "",
            "after_oid": ev.get("after") or "",
            "after_committed_at": ev.get("after_at") or EPOCH}


def load_jsonl(path, mapper, table):
    n = 0
    batch = []
    t0 = time.time()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            batch.append(mapper(json.loads(line)))
            if len(batch) >= 5000:
                insert_rows(table, batch)
                n += len(batch)
                batch = []
    insert_rows(table, batch)
    n += len(batch)
    print("loaded %s: %d rows (%.0fs)" % (table, n, time.time() - t0),
          flush=True)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data_commits")
    ap.add_argument("--optimize", action="store_true")
    args = ap.parse_args()
    # apply schema first (idempotent) so a fresh DB works without a manual step
    schema = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "schema_commits.sql")
    with open(schema, encoding="utf-8") as f:
        text = f.read()
    p = subprocess.run(["clickhouse", "client", "--multiquery"], input=text,
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("schema apply failed: %s" % p.stderr[:2000])
    print("schema applied", flush=True)
    d = args.data_dir
    mpath = os.path.join(d, "master.jsonl")
    ppath = os.path.join(d, "pr_commits.jsonl")
    if os.path.exists(mpath):
        load_jsonl(mpath, master_row, "commits")
    if os.path.exists(ppath):
        load_jsonl(ppath, pr_row, "pr_commits")
    fpath = os.path.join(d, "force_pushes.jsonl")
    if os.path.exists(fpath):
        load_jsonl(fpath, force_row, "pr_force_pushes")
    if args.optimize:
        for t in ("commits", "pr_commits", "pr_force_pushes"):
            ch("OPTIMIZE TABLE github_graph.%s FINAL" % t)
            print("optimized", t, flush=True)


if __name__ == "__main__":
    main()