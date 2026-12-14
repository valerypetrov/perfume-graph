#!/usr/bin/env bash
# review-7 fix-first #1: fixture test for the pipeline SQL — runs every .sql the
# import pipeline executes against clickhouse-local with a tiny fixture set, so
# aggregate/schema regressions fail HERE instead of on a real import.
# (The old capture_snapshot form threw Code 215 NOT_AN_AGGREGATE on CH 26.11
# and killed import.sh at "capture snapshot" under set -e.)
#
# Usage: tests/pipeline_sql.sh   (CH=/path/to/clickhouse overrides the binary)
set -euo pipefail
cd "$(dirname "$0")/.."
CH="${CH:-clickhouse}"
command -v "$CH" >/dev/null 2>&1 || { echo "FAIL: clickhouse binary not found (set CH=/path)"; exit 1; }

D=$(mktemp -d); trap 'rm -rf "$D"' EXIT
mkdir -p "$D/chd"
"$CH" local --path "$D/chd" -q "CREATE DATABASE IF NOT EXISTS fragrantica"
C() { "$CH" local --path "$D/chd" --database fragrantica -q "$1"; }

# 1. schema.sql creates every pipeline table
C "$(cat schema.sql)"
for t in fragrances fragrance_similar perfume_opinions; do
  n=$(C "SELECT count() FROM system.tables WHERE database='fragrantica' AND name='$t'")
  [ "$n" = "1" ] || { echo "FAIL: table $t missing after schema.sql"; exit 1; }
done
echo "ok: schema.sql creates fragrances + fragrance_similar + perfume_opinions"

# 2. fixture rows (enum values must be in-set; scraped_at dates the snapshot)
C "INSERT INTO fragrances (id, url, brand, name, slug, collection, year, gender, family, direction, scraped_at, description)
   VALUES (1,'u1','Brand A','Perfume One','s1','c',2020,'unisex','Floral','цветочный','2026-09-19 10:00:00','d1'),
          (2,'u2','Brand B','Perfume Two','s2','c',2021,'female','Woody','восточный','2026-09-19 10:00:00','d2')"
C "INSERT INTO fragrance_similar VALUES (1,2,'reminds',30,2)"
echo "ok: fixture rows inserted"

# 3. capture_snapshot.sql snapshots the fixtures, dated by scraped_at
C "$(cat capture_snapshot.sql)"
n=$(C "SELECT count() FROM fragrantica.fragrance_snapshots")
d=$(C "SELECT toString(max(snapshot_date)) FROM fragrantica.fragrance_snapshots")
[ "$n" = "2" ] || { echo "FAIL: expected 2 snapshot rows, got $n"; exit 1; }
[ "$d" = "2026-09-19" ] || { echo "FAIL: snapshot date $d != 2026-09-19"; exit 1; }
echo "ok: capture_snapshot.sql snapshotted 2 rows (date 2026-09-19)"

# 4. same-scrape rerun is a no-op (the snapshot_date guard)
C "$(cat capture_snapshot.sql)"
n2=$(C "SELECT count() FROM fragrantica.fragrance_snapshots")
[ "$n2" = "2" ] || { echo "FAIL: rerun is not idempotent (rows: $n2)"; exit 1; }
echo "ok: capture_snapshot.sql rerun idempotent"

echo "PIPELINE SQL: PASS"