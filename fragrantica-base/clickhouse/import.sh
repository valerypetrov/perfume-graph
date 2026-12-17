#!/usr/bin/env bash
# Import fragrances.jsonl + similar.jsonl into ClickHouse, then run the full
# derived-data pipeline (family_norm, opinions, scent families, snapshot).
# WARNING: MergeTree has no deduplication — re-running over populated tables
# creates DUPLICATES. The server branch checks count() itself and skips the
# base import when the table is non-empty; the pipeline steps are idempotent
# and ALWAYS run, so a re-import or a recovered DB gets its derived tables
# back (the 2026-12-11 rebuild lost opinions + families this way).
set -euo pipefail
cd "$(dirname "$0")"

# review-7 #10: every exit path records the run — pack/LAST_RUN.json gets the
# exit code, the failed step and the pack revision; a non-zero exit that did
# not already write pack/DERIVED_INCOMPLETE gets the marker here (a mid-run
# set -e failure used to leave no marker at all)
mkdir -p pack
on_exit() {
  local code=$? failed="" rev=""
  [ $code -ne 0 ] && failed="${BASH_COMMAND//\"/\\\"}"
  if [ -f pack/manifest.json ]; then
    rev=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("cloud",""))' \
      pack/manifest.json 2>/dev/null || true)
  fi
  printf '{"ts":"%s","exit":%s,"failed_step":"%s","pack_revision":"%s","refreshed":"%s"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$code" "$failed" "$rev" "${REFRESHED:-0}" > pack/LAST_RUN.json
  if [ $code -ne 0 ] && [ ! -f pack/DERIVED_INCOMPLETE ]; then
    printf 'derived imports incomplete — failed: %s\n' "${failed:-exit $code}" \
      > pack/DERIVED_INCOMPLETE
  fi
}
trap on_exit EXIT

# review-5 :69 — missing inputs mark the derived import INCOMPLETE instead of
# failing raw mid-pipeline. review-6 P1-4: the marker is cleared only at the
# END of a fully successful run, so a crashed run can't silently lose it
MISSING_INPUTS=""
for _f in fragrances.jsonl similar.jsonl; do
  if [ ! -f "$_f" ]; then
    mkdir -p pack
    printf 'derived imports incomplete — missing:%s\n' " $_f" > pack/DERIVED_INCOMPLETE
    echo "== DERIVED IMPORTS INCOMPLETE — missing: $_f — base files required, aborting"
    exit 2
  fi
done

# review-4 #10: prefer the SERVER branch when a live ClickHouse answers —
# the clickhouse-local branch skips the whole derived pipeline and was taken
# whenever that binary existed (a fresh deploy repeated the data failure)
if command -v clickhouse-local >/dev/null 2>&1 \
   && ! (command -v clickhouse >/dev/null 2>&1 && clickhouse client --query "SELECT 1" >/dev/null 2>&1); then
  echo "== clickhouse-local (data dir: ./ch_data) =="
  clickhouse-local --path ./ch_data -q "$(cat schema.sql)"
  # review-9 P1-2: load into staging tables and validate BEFORE swapping — the
  # old code truncated both live tables up front, so a malformed input or a
  # failed insert destroyed the previous usable ./ch_data. Staging keeps the
  # live tables untouched until the new load is proven complete and unique.
  clickhouse-local --path ./ch_data -q "CREATE TABLE IF NOT EXISTS fragrances_staging AS fragrances"
  clickhouse-local --path ./ch_data -q "CREATE TABLE IF NOT EXISTS fragrance_similar_staging AS fragrance_similar"
  clickhouse-local --path ./ch_data -q "TRUNCATE TABLE IF EXISTS fragrances_staging"
  clickhouse-local --path ./ch_data -q "TRUNCATE TABLE IF EXISTS fragrance_similar_staging"
  clickhouse-local --path ./ch_data -q "INSERT INTO fragrances_staging SELECT * FROM file('fragrances.jsonl', JSONEachRow)"
  # WHERE id != similar_id: the source dump contains a few self-loop edges
  clickhouse-local --path ./ch_data -q "INSERT INTO fragrance_similar_staging SELECT * FROM file('similar.jsonl', JSONEachRow) WHERE id != similar_id"
  # review-9 P1-1: validate the staged load against the input files + uniqueness
  # before it can replace the live tables (a partial/corrupt load aborts here)
  EXP_F=$(wc -l < fragrances.jsonl | tr -d '[:space:]')
  STG_F=$(clickhouse-local --path ./ch_data -q "SELECT count() FROM fragrances_staging")
  STG_DUPF=$(clickhouse-local --path ./ch_data -q "SELECT count() - uniqExact(id) FROM fragrances_staging")
  STG_DUPS=$(clickhouse-local --path ./ch_data -q "SELECT count() - uniqExact(id, similar_id, kind) FROM fragrance_similar_staging")
  if [ "$STG_F" -lt "$EXP_F" ] || [ "$STG_DUPF" != "0" ] || [ "$STG_DUPS" != "0" ]; then
    mkdir -p pack
    printf 'refusing: staged local import mismatch — fragrances %s/%s (dup ids %s, dup edges %s)\n' \
      "$STG_F" "$EXP_F" "$STG_DUPF" "$STG_DUPS" > pack/DERIVED_INCOMPLETE
    echo "== import stopped: staged local import does not match input — live ./ch_data untouched — marker: pack/DERIVED_INCOMPLETE" >&2
    clickhouse-local --path ./ch_data -q "DROP TABLE IF EXISTS fragrances_staging" || true
    clickhouse-local --path ./ch_data -q "DROP TABLE IF EXISTS fragrance_similar_staging" || true
    exit 2
  fi
  # atomic swap: the live tables now hold the validated data; drop the staging
  # shells (after EXCHANGE they reference the superseded previous contents)
  clickhouse-local --path ./ch_data -q "EXCHANGE TABLES fragrances AND fragrances_staging"
  clickhouse-local --path ./ch_data -q "EXCHANGE TABLES fragrance_similar AND fragrance_similar_staging"
  clickhouse-local --path ./ch_data -q "DROP TABLE IF EXISTS fragrances_staging"
  clickhouse-local --path ./ch_data -q "DROP TABLE IF EXISTS fragrance_similar_staging"
  # review-3 pipeline: bad scrape years (20, 1070, 1533) must not leak into
  # yearMin — NULL them after load (idempotent; no-op on clean data)
  clickhouse-local --path ./ch_data -q "ALTER TABLE fragrances UPDATE year = NULL WHERE year IS NOT NULL AND year < 1700"
  # review-5 :65 — import-time fold normalisation (search/lookup/suggest keys)
  python3 backfill_folds.py local
  clickhouse-local --path ./ch_data -q "SELECT count() AS fragrances FROM fragrances"
  clickhouse-local --path ./ch_data -q "SELECT count() AS similar_edges FROM fragrance_similar"
  echo "== parquet export (optional) =="
  clickhouse-local --path ./ch_data -q "INSERT INTO FUNCTION file('fragrances.parquet', Parquet) SELECT * FROM file('fragrances.jsonl', JSONEachRow)" || echo "(parquet skipped)"
  ls -la fragrances.parquet 2>/dev/null || true
  # review-7: the local branch builds ./ch_data only — the live site is NOT
  # updated; leave a marker and exit non-zero instead of a silent success
  mkdir -p pack
  printf 'clickhouse-local branch — live pipeline NOT run (ClickHouse server down); data in ./ch_data\n' \
    > pack/DERIVED_INCOMPLETE
  echo "== clickhouse-local done — live site NOT updated (server down); run marked incomplete =="
  exit 2
elif command -v clickhouse >/dev/null 2>&1; then
  echo "== clickhouse server (localhost:9000) =="
  clickhouse client --query "CREATE DATABASE IF NOT EXISTS fragrantica"
  # review-9 P1-10: create the tables BEFORE counting so a fresh database is not
  # mistaken for a count error; the counts then fail loudly (set -e) instead of
  # silently reporting 0 and re-inserting over rows that are already there
  clickhouse client --database fragrantica --multiquery < schema.sql
  CNT_F=$(clickhouse client --database fragrantica --query "SELECT count() FROM fragrances")
  CNT_S=$(clickhouse client --database fragrantica --query "SELECT count() FROM fragrance_similar")
  # review-8 P1: check each base table separately — the old guard skipped BOTH
  # loads when fragrances alone had rows, stranding a partial load's missing
  # edges forever; an incomplete pair stops the import instead
  if [ "$CNT_F" = "0" ] && [ "$CNT_S" != "0" ]; then
    mkdir -p pack
    printf 'refusing: incomplete base load — fragrances=0 similar=%s (edges without a base)\n' \
      "$CNT_S" > pack/DERIVED_INCOMPLETE
    echo "== import stopped: base incomplete (fragrances=0, fragrance_similar=$CNT_S) — marker: pack/DERIVED_INCOMPLETE" >&2
    exit 2
  fi
  if [ "$CNT_F" != "0" ] && [ "$CNT_S" = "0" ]; then
    mkdir -p pack
    printf 'refusing: incomplete base load — fragrances=%s similar=0 (a partial run stranded the edges)\n' \
      "$CNT_F" > pack/DERIVED_INCOMPLETE
    echo "== import stopped: base incomplete (fragrances=$CNT_F, fragrance_similar=0) — marker: pack/DERIVED_INCOMPLETE" >&2
    exit 2
  fi
  if [ "$CNT_F" != "0" ]; then
    echo "Table fragrances already has $CNT_F rows — base import skipped (duplicate protection)."
    # review-9 P1-1: a previous partial import can leave duplicate ids/edges the
    # pair guard above cannot see — validate uniqueness before the pipeline
    # publishes whatever is already there
    DUP_F=$(clickhouse client --database fragrantica --query "SELECT count() - uniqExact(id) FROM fragrances")
    DUP_S=$(clickhouse client --database fragrantica --query "SELECT count() - uniqExact(id, similar_id, kind) FROM fragrance_similar")
    if [ "$DUP_F" != "0" ] || [ "$DUP_S" != "0" ]; then
      mkdir -p pack
      printf 'refusing: existing base data has duplicates — fragrances dup ids %s, similar dup edges %s (partial import?)\n' \
        "$DUP_F" "$DUP_S" > pack/DERIVED_INCOMPLETE
      echo "== import stopped: existing base data has duplicates — marker: pack/DERIVED_INCOMPLETE" >&2
      exit 2
    fi
    echo "To reload: clickhouse client --query 'TRUNCATE TABLE fragrantica.fragrances; TRUNCATE TABLE fragrantica.fragrance_similar' and retry."
  else
    # review-9 P1-10: schema.sql already ran above (idempotent CREATE IF NOT EXISTS)
    # review-9 P1-1/P1-2: load into staging tables and validate BEFORE the live
    # tables are touched — a failed or partial insert can no longer leave bad
    # data in fragrances/fragrance_similar for the next run's skip path to accept
    clickhouse client --database fragrantica --query "CREATE TABLE IF NOT EXISTS fragrances_staging AS fragrances"
    clickhouse client --database fragrantica --query "CREATE TABLE IF NOT EXISTS fragrance_similar_staging AS fragrance_similar"
    clickhouse client --database fragrantica --query "TRUNCATE TABLE IF EXISTS fragrances_staging"
    clickhouse client --database fragrantica --query "TRUNCATE TABLE IF EXISTS fragrance_similar_staging"
    time clickhouse client --database fragrantica --query "INSERT INTO fragrances_staging FORMAT JSONEachRow" < fragrances.jsonl
    time    clickhouse client --database fragrantica --query "INSERT INTO fragrance_similar_staging FORMAT JSONEachRow" < similar.jsonl
    # review-9 P1-10: a staged import must match the source — fewer rows than the
    # input means a partial insert; duplicate ids/edges mean a corrupted load.
    # Gate before the swap so the live tables stay clean on a mismatch.
    EXP_F=$(wc -l < fragrances.jsonl | tr -d '[:space:]')
    EXP_S=$(wc -l < similar.jsonl | tr -d '[:space:]')
    GOT_F=$(clickhouse client --database fragrantica --query "SELECT count() FROM fragrances_staging")
    GOT_S=$(clickhouse client --database fragrantica --query "SELECT count() FROM fragrance_similar_staging")
    DUP_F=$(clickhouse client --database fragrantica --query "SELECT count() - uniqExact(id) FROM fragrances_staging")
    DUP_S=$(clickhouse client --database fragrantica --query "SELECT count() - uniqExact(id, similar_id, kind) FROM fragrance_similar_staging")
    if [ "$GOT_F" -lt "$EXP_F" ] || [ "$GOT_S" -lt "$EXP_S" ] || [ "$DUP_F" != "0" ] || [ "$DUP_S" != "0" ]; then
      mkdir -p pack
      printf 'refusing: staged import mismatch — fragrances %s/%s (dup ids %s), similar %s/%s (dup edges %s)\n' \
        "$GOT_F" "$EXP_F" "$DUP_F" "$GOT_S" "$EXP_S" "$DUP_S" > pack/DERIVED_INCOMPLETE
      echo "== import stopped: staged import does not match input files — live tables untouched — marker: pack/DERIVED_INCOMPLETE" >&2
      clickhouse client --database fragrantica --query "DROP TABLE IF EXISTS fragrances_staging" || true
      clickhouse client --database fragrantica --query "DROP TABLE IF EXISTS fragrance_similar_staging" || true
      exit 2
    fi
    # atomic swap: live tables now hold the validated data; drop the staging shells
    clickhouse client --database fragrantica --query "EXCHANGE TABLES fragrances AND fragrances_staging"
    clickhouse client --database fragrantica --query "EXCHANGE TABLES fragrance_similar AND fragrance_similar_staging"
    clickhouse client --database fragrantica --query "DROP TABLE IF EXISTS fragrances_staging"
    clickhouse client --database fragrantica --query "DROP TABLE IF EXISTS fragrance_similar_staging"
    clickhouse client --database fragrantica --query "SELECT count() AS fragrances FROM fragrances"
    clickhouse client --database fragrantica --query "SELECT count() AS similar_edges FROM fragrance_similar"
  fi
  # review-4 pipeline: the self-loop cleanup and the year guard must run on
  # EVERY import, not just a fresh one (a recovered DB with bad years had no
  # guard); mutations_sync makes both complete before the pipeline continues
  clickhouse client --database fragrantica --query "ALTER TABLE fragrance_similar DELETE WHERE id = similar_id SETTINGS mutations_sync = 1"
  clickhouse client --database fragrantica --query "ALTER TABLE fragrances UPDATE year = NULL WHERE year IS NOT NULL AND year < 1700 SETTINGS mutations_sync = 1"
  # review-5 :65 — import-time fold normalisation (search/lookup/suggest keys)
  python3 backfill_folds.py
  echo "== pipeline: normalize family_norm =="
  python3 normalize_family.py
  echo "== pipeline: import opinions (ai_summary) =="
  if [ -f ../download/perfumes.jsonl ]; then
    PG_PIPELINE=1 python3 import_opinions.py ../download/perfumes.jsonl
  else
    echo "  skipped: ../download/perfumes.jsonl not found"
    MISSING_INPUTS="$MISSING_INPUTS ../download/perfumes.jsonl"
  fi
  # review-9 P1-11: a missing required input must abort BEFORE snapshot capture,
  # pack publication and refresh — publishing a catalog without opinions serves
  # inconsistent Most-loved searches (the old code only exited after publishing)
  if [ -n "$MISSING_INPUTS" ]; then
    mkdir -p pack
    printf 'derived imports incomplete — missing:%s\n' "$MISSING_INPUTS" > pack/DERIVED_INCOMPLETE
    echo "== DERIVED IMPORTS INCOMPLETE — missing:$MISSING_INPUTS — aborting before publication" >&2
    exit 2
  fi
  echo "== pipeline: build scent families =="
  python3 build_families.py
  echo "== pipeline: orphan guard (edges/families must point at live fragrances) =="
  clickhouse client --database fragrantica --query "ALTER TABLE fragrance_similar DELETE WHERE similar_id NOT IN (SELECT id FROM fragrances) OR id NOT IN (SELECT id FROM fragrances) SETTINGS mutations_sync = 1"
  clickhouse client --database fragrantica --query "ALTER TABLE scent_families DELETE WHERE perfume_id NOT IN (SELECT id FROM fragrances) SETTINGS mutations_sync = 1"
  echo "== pipeline: capture snapshot (same-day rerun safe) =="
  clickhouse client --multiquery < capture_snapshot.sql
  # review-6 P1-4: publish the pack FIRST and fail loudly on a bad build;
  # only then refresh the live server's caches. The old order (refresh, then
  # pack) left a window where caches were new but the pack was stale or absent,
  # and a failed pack write still exited 0.
  echo "== pipeline: write static pack (immutable per-snapshot files) =="
  if ! python3 write_pack.py; then
    mkdir -p pack
    printf 'derived imports incomplete — pack publish failed\n' > pack/DERIVED_INCOMPLETE
    echo "== PACK PUBLISH FAILED — last good pack kept; run marked incomplete =="
    exit 3
  fi
  # let the graph server drop its snapshot-keyed aggregate caches (review-4
  # #9: POST + pipeline token; loopback callers pass without one)
  # review-5 :69 — check the response, not just the exit status: curl -s without
  # -f treats an HTTP 500 as success
  RTOK=$(cat "$HOME/.perfume-graph/refresh.token" 2>/dev/null || true)
  RRESP=$(curl -sf --max-time 5 -X POST -H "X-Refresh-Token: $RTOK" \
    http://127.0.0.1:8090/api/refresh 2>/dev/null || true)
  REFRESHED=0
  case "$RRESP" in
    *'"ok": true'*|*'"ok":true'*) echo "  server caches refreshed"; REFRESHED=1 ;;
    *) echo "  (refresh did not confirm — caches may be stale: ${RRESP:-server not running})" ;;
  esac
  # review-7 #3: prune AFTER the refresh (publishing stays before it, review-6):
  # cleanup must not race the moment new data goes live
  if ! python3 write_pack.py --prune-only; then
    echo "  (warning: pack prune failed — non-fatal)" >&2
  fi
  # review-5 :69 — a run with missing inputs is incomplete: say so loudly,
  # leave a marker, and exit non-zero so no caller reads it as a full success
  if [ -n "$MISSING_INPUTS" ]; then
    mkdir -p pack
    printf 'derived imports incomplete — missing:%s\n' "$MISSING_INPUTS" > pack/DERIVED_INCOMPLETE
    echo "== DERIVED IMPORTS INCOMPLETE — missing:$MISSING_INPUTS (marker: pack/DERIVED_INCOMPLETE)"
    exit 2
  fi
  # review-6 P1-4: every step succeeded — clear any older incomplete marker
  rm -f pack/DERIVED_INCOMPLETE
  # review-7 #10: never claim "caches refreshed" when the refresh went unconfirmed
  if [ "$REFRESHED" = 1 ]; then
    echo "== import complete: snapshot captured, pack published, caches refreshed =="
  else
    echo "== import complete: snapshot captured, pack published — caches NOT confirmed refreshed (server not running?) =="
  fi
else
  echo "clickhouse-local and clickhouse not found in PATH — install (brew install clickhouse) and retry."
  exit 1
fi