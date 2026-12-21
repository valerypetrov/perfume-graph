#!/usr/bin/env python3
"""Load data_actions/runs.jsonl into github_graph.action_runs.

One row per (run_id, pr_number); runs without a linked PR get pr_number=0.
Re-import is safe: ReplacingMergeTree dedupes by (run_id, pr_number).
Timestamps are true UTC strings -> DateTime('UTC') columns.

Run: python import_actions.py [--data-dir data_actions] [--optimize]
"""
import argparse
import json
import os
import subprocess
import time

DB = "github_graph"
COLS = ["run_id", "pr_number", "run_number", "run_attempt", "workflow",
        "event", "status", "conclusion", "created_at", "started_at",
        "actor", "actor_source", "url"]


def ch(sql, stdin=None, timeout=600):
    p = subprocess.run(["clickhouse", "client", "--database", DB,
                        "--query", sql],
                       input=stdin, capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("clickhouse: %s" % p.stderr[:400])
    return p.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data_actions")
    ap.add_argument("--optimize", action="store_true")
    args = ap.parse_args()
    path = os.path.join(args.data_dir, "runs.jsonl")
    ch("CREATE TABLE IF NOT EXISTS action_runs "
       "(run_id UInt64, pr_number Int64, run_number UInt32, "
       "run_attempt UInt16, workflow LowCardinality(String), "
       "event LowCardinality(String), status LowCardinality(String), "
       "conclusion LowCardinality(String), created_at DateTime('UTC'), "
       "started_at DateTime('UTC'), actor String, "
       "actor_source LowCardinality(String), url String, "
       "scraped_at DateTime DEFAULT now()) "
       "ENGINE = ReplacingMergeTree(scraped_at) ORDER BY (run_id, pr_number)")

    batch, n, t0 = [], 0, time.time()

    def flush():
        nonlocal batch, n
        if not batch:
            return
        ch("INSERT INTO action_runs (%s) FORMAT JSONEachRow" % ",".join(COLS),
           stdin="\n".join(batch) + "\n")
        n += len(batch)
        batch = []
        print("loaded %d (%.0fs)" % (n, time.time() - t0), flush=True)

    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            prs = r.get("pr_numbers") or [0]
            for pr in prs:
                batch.append(json.dumps({
                    "run_id": int(r["run_id"]), "pr_number": int(pr),
                    "run_number": int(r.get("run_number") or 0),
                    "run_attempt": int(r.get("run_attempt") or 1),
                    "workflow": r.get("workflow", ""),
                    "event": r.get("event", ""),
                    "status": r.get("status", ""),
                    "conclusion": r.get("conclusion", ""),
                    "created_at": r.get("created_at", ""),
                    "started_at": r.get("started_at", ""),
                    "actor": r.get("actor", ""),
                    "actor_source": r.get("actor_source", "run"),
                    "url": r.get("url", ""),
                }))
            if len(batch) >= 5000:
                flush()
    flush()
    print("inserted %d rows in %.0fs" % (n, time.time() - t0), flush=True)
    if args.optimize:
        ch("OPTIMIZE TABLE action_runs FINAL")
        print("optimized", flush=True)
    print(ch("SELECT count() AS rows, uniqExact(run_id) AS runs, "
             "countIf(run_attempt > 1) AS rerun_rows FROM action_runs "
             "FORMAT TSVWithNames"), flush=True)


if __name__ == "__main__":
    main()