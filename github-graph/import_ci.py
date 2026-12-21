#!/usr/bin/env python3
"""Load data_ci/events.jsonl into github_graph.ci_events.

Run: python import_ci.py [--data-dir data_ci] [--optimize]
Re-import is safe: ReplacingMergeTree dedupes by cityHash64(url).
"""
import argparse
import json
import os
import subprocess
import time

DB = "github_graph"
COLS = ["pr_number", "event_type", "author", "at", "phrase", "url"]


def ch(sql, stdin=None, timeout=600):
    p = subprocess.run(["clickhouse", "client", "--database", DB, "--query", sql],
                       input=stdin, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("clickhouse: %s" % p.stderr[:400])
    return p.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data_ci")
    ap.add_argument("--optimize", action="store_true")
    args = ap.parse_args()
    path = os.path.join(args.data_dir, "events.jsonl")
    ch("CREATE TABLE IF NOT EXISTS ci_events "
       "(pr_number UInt32, event_type LowCardinality(String), author String, "
       "at DateTime('UTC'), phrase LowCardinality(String) DEFAULT '', url String, "
       "scraped_at DateTime DEFAULT now()) "
       "ENGINE = ReplacingMergeTree(scraped_at) ORDER BY cityHash64(url)")

    batch, n, t0 = [], 0, time.time()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            row = {"pr_number": int(ev["pr"]), "event_type": ev["type"],
                   "author": ev.get("author", ""), "at": ev.get("at", ""),
                   "phrase": ev.get("phrase", ""), "url": ev.get("url", "")}
            batch.append(json.dumps(row))
            if len(batch) >= 5000:
                ch("INSERT INTO ci_events (%s) FORMAT JSONEachRow"
                   % ",".join(COLS), stdin="\n".join(batch) + "\n")
                n += len(batch)
                batch = []
                log = "loaded %d (%.0fs)" % (n, time.time() - t0)
                print(log, flush=True)
    if batch:
        ch("INSERT INTO ci_events (%s) FORMAT JSONEachRow" % ",".join(COLS),
           stdin="\n".join(batch) + "\n")
        n += len(batch)
    print("inserted %d rows in %.0fs" % (n, time.time() - t0), flush=True)
    if args.optimize:
        ch("OPTIMIZE TABLE ci_events FINAL")
        print("optimized", flush=True)
    print(ch("SELECT event_type, count() FROM ci_events GROUP BY event_type "
             "FORMAT TSVWithNames"), flush=True)


if __name__ == "__main__":
    main()