#!/usr/bin/env python3
"""Collect Fragrantica reviews/comments into a JSONL file + ClickHouse.

Targets:
  * comments.jsonl (this directory)         - the growing, human-readable collection file
  * ClickHouse DB `fragrantica_comments`, table `comments` - the queryable store

Reads a source (FragDB parquet, or already-normalized JSONL), normalizes every row
to the common schema, parses the date, appends rows not seen before to the JSONL file,
and inserts into ClickHouse. ReplacingMergeTree(pid, comment_id) makes re-imports
idempotent.

Examples:
  uv run --with polars python import_comments.py \
      --parquet /path/to/comments.parquet --source fragdb
  uv run --with polars python import_comments.py \
      --parquet /path/to/comments_sample.parquet --source fragdb_sample
"""
import argparse, json, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
JSONL = os.path.join(HERE, "comments.jsonl")
DB, TABLE = "fragrantica_comments", "comments"


def parse_date(s):
    """Return 'YYYY-MM-DD' or None. Handles ISO and MM/DD/YY (FragDB prod format)."""
    s = (s or "").strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)            # ISO YYYY-MM-DD[ HH:MM:SS]
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s)          # MM/DD/YY  (FragDB production)
    if m:
        mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yy < 100:
            yy += 2000
        return "%04d-%02d-%02d" % (yy, mm, dd)
    m = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})", s)            # YYYY/MM/DD
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def norm(rec, source):
    try:
        pid = int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    rating = rec.get("rating")
    try:
        rating = int(rating) if rating not in (None, "") else None
    except (TypeError, ValueError):
        rating = None
    return {
        "comment_id": (rec.get("comment_id") or "").strip(),
        "pid": pid,
        "lang": (rec.get("lang") or "").strip(),
        "author": (rec.get("author") or "").strip(),
        "date_raw": (rec.get("date") or "").strip(),
        "date": parse_date(rec.get("date")),
        "text": rec.get("text") or "",
        "avatar_url": (rec.get("avatar_url") or "").strip(),
        "gradient_class": (rec.get("gradient_class") or "").strip(),
        "rating": rating,
        "votes_json": rec.get("votes_json") or "",
        "source": source,
    }


def read_jsonl(path):
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    return rows


def read_parquet(path):
    try:
        import polars as pl
        return pl.read_parquet(path).to_dicts()
    except ImportError:
        pass
    try:
        import pyarrow.parquet as pq
        return pq.read_table(path).to_pylist()
    except ImportError:
        sys.exit("parquet reader missing - run via: uv run --with polars python import_comments.py ...")


def insert_ch(rows):
    """Insert rows into ClickHouse as JSONEachRow. Returns (ok, output)."""
    if not rows:
        return True, ""
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    cmd = ['clickhouse', 'client', '--database', DB, '--query',
           'INSERT INTO %s FORMAT JSONEachRow' % TABLE]
    p = subprocess.run(cmd, input=payload, capture_output=True, text=True)
    return p.returncode == 0, (p.stdout + p.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--parquet", help="FragDB comments.parquet / comments_sample.parquet")
    src.add_argument("--jsonl", help="already-normalized JSONL (re-dedup + re-insert)")
    ap.add_argument("--source", default="import", help="label stored in the `source` column")
    a = ap.parse_args()

    raw = read_parquet(a.parquet) if a.parquet else read_jsonl(a.jsonl)
    rows = [norm(r, a.source) for r in raw]
    rows = [r for r in rows if r["comment_id"] and r["pid"] > 0]  # skip malformed

    seen = {e.get("comment_id") for e in read_jsonl(JSONL)}
    new = [r for r in rows if r["comment_id"] not in seen]

    if new:
        with open(JSONL, "a", encoding="utf-8") as f:
            for r in new:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    ok, msg = insert_ch(rows)  # insert everything; ReplacingMergeTree dedups on (pid, comment_id)
    print("source=%s read=%d new_jsonl=%d ch_insert=%s" % (a.source, len(rows), len(new), "ok" if ok else "FAIL"))
    if not ok:
        print(msg[:800])


if __name__ == "__main__":
    main()