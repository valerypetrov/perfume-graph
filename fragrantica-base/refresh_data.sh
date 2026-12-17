#!/usr/bin/env bash
# refresh_data.sh — scheduled dataset refresh (feature #6, Claude review).
#
# The catalogue comes from a static Kaggle mirror (download_dataset.sh); the
# only snapshot was 2026-09-19 and nothing re-checked the source. This script
# is that check: fetch the mirror's zip, compare sha256 with the cached one —
# unchanged (the common case) is a cheap no-op. On a genuine dataset change it
# runs the full cycle: extract -> flatten -> sanity-check -> TRUNCATE the live
# base (import.sh's own documented reload path) -> import.sh (staging-validated
# load + derived pipeline + snapshot capture + pack publish + cache refresh).
#
# Failure mode is loud, not silent: every step that can fail runs BEFORE the
# TRUNCATE, and import.sh writes pack/DERIVED_INCOMPLETE + LAST_RUN.json on
# its own failures (the site banner then says "Pipeline incomplete").
# Log: refresh.log.
#
#   bash refresh_data.sh              # full cycle when the dataset changed
#   bash refresh_data.sh --check-only # fetch + hash compare, report, touch nothing
set -euo pipefail
cd "$(dirname "$0")"

URL="https://media.githubusercontent.com/media/PullenN9163/scentiq/main/datasets/raw/fragrantica_full_kaggle.zip"
ZIP="download/fragrantica_full_kaggle.zip"
NEW="$ZIP.new"
LOG="refresh.log"
CHECK_ONLY=0
[ "${1:-}" = "--check-only" ] && CHECK_ONLY=1

mkdir -p download
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a "$LOG"; }

log "refresh: fetching dataset (check_only=$CHECK_ONLY)"
if ! curl -fL --retry 3 --retry-delay 5 --retry-all-errors -o "$NEW" "$URL"; then
  log "refresh: download FAILED — previous dataset kept, nothing touched"
  exit 1
fi
NEW_H=$(shasum -a 256 "$NEW" | cut -d' ' -f1)
OLD_H=""
[ -f "$ZIP" ] && OLD_H=$(shasum -a 256 "$ZIP" | cut -d' ' -f1)
log "refresh: sha256 new=${NEW_H:0:16}... cached=${OLD_H:0:16}..."

if [ -n "$OLD_H" ] && [ "$NEW_H" = "$OLD_H" ]; then
  rm -f "$NEW"
  log "refresh: dataset unchanged — no-op"
  exit 0
fi
if [ "$CHECK_ONLY" = "1" ]; then
  rm -f "$NEW"
  log "refresh: dataset CHANGED — check-only mode, cycle NOT run (drop --check-only to run it)"
  exit 0
fi

log "refresh: dataset changed — running the full cycle"
mv "$NEW" "$ZIP"
rm -f download/perfumes.jsonl
bash download_dataset.sh 2>&1 | tee -a "$LOG"

# sanity before anything destructive: the flatten must have produced real files
for f in clickhouse/fragrances.jsonl clickhouse/similar.jsonl; do
  if [ ! -f "$f" ]; then
    log "refresh: ABORT — $f missing after flatten; live data untouched"
    exit 2
  fi
  n=$(wc -l < "$f" | tr -d '[:space:]')
  if [ "$n" -lt 1000 ]; then
    log "refresh: ABORT — $f too small ($n lines); live data untouched"
    exit 2
  fi
done

log "refresh: truncating live base tables (import.sh's documented reload path)"
clickhouse client --query "TRUNCATE TABLE IF EXISTS fragrantica.fragrances; TRUNCATE TABLE IF EXISTS fragrantica.fragrance_similar"

bash clickhouse/import.sh 2>&1 | tee -a "$LOG"
log "refresh: cycle complete — snapshot captured, pack published, caches refreshed"