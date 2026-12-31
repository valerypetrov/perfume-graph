#!/usr/bin/env bash
# pipeline.sh: the whole data pipeline in one command, from raw dump to
# live server. Stages: download -> flatten -> import (staging-validated
# load, derived tables, snapshot, pack, cache refresh) -> server restart
# -> verification. The static base-graph.html artifact is optional: the
# live server does not use it; it exists only for offline / file:// use.
#
#   bash pipeline.sh                  # incremental: reuse cached dump, skip
#                                     # the base load if tables are populated
#   bash pipeline.sh --force --yes    # from scratch: TRUNCATE the base
#                                     # tables first, then reload everything
#   bash pipeline.sh --no-download    # skip download/flatten, use existing JSONL
#   bash pipeline.sh --artifact       # also rebuild the standalone
#                                     # base-graph.html artifact
set -euo pipefail
cd "$(dirname "$0")"

FORCE=0; YES=0; DO_DOWNLOAD=1; DO_ARTIFACT=0
while [ $# -gt 0 ]; do
  case "$1" in
    --force) FORCE=1 ;;
    --yes) YES=1 ;;
    --no-download) DO_DOWNLOAD=0 ;;
    --artifact) DO_ARTIFACT=1 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

PY="${PERFUME_PYTHON:-/opt/homebrew/bin/python3}"
[ -x "$PY" ] || PY="$(command -v python3)"
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a pipeline.log; }

for tool in clickhouse curl unzip; do
  command -v "$tool" >/dev/null || { log "missing tool: $tool"; exit 1; }
done

log "== preflight: ClickHouse =="
if ! clickhouse client --query "SELECT 1" >/dev/null 2>&1; then
  log "ClickHouse not answering, starting it (brew services)..."
  brew services start clickhouse >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do
    clickhouse client --query "SELECT 1" >/dev/null 2>&1 && break
    sleep 1
  done
fi
clickhouse client --query "SELECT 1" >/dev/null || { log "ClickHouse still down, aborting"; exit 1; }
[ -f clickhouse/pack/SWAP_IN_PROGRESS ] && { log "refusing: interrupted import journal present (clickhouse/pack/SWAP_IN_PROGRESS)"; exit 2; }

if [ "$DO_DOWNLOAD" = 1 ]; then
  log "== download + flatten =="
  bash download_dataset.sh
else
  log "== skip download, using existing JSONL =="
  for f in clickhouse/fragrances.jsonl clickhouse/similar.jsonl; do
    [ -s "$f" ] || { log "missing: $f"; exit 2; }
  done
fi

if [ "$FORCE" = 1 ]; then
  if [ "$YES" != 1 ]; then
    printf 'TRUNCATE fragrantica.fragrances and fragrantica.fragrance_similar? [y/N] '
    read -r ans; [ "${ans:-}" = "y" ] || { log "aborted by user"; exit 1; }
  fi
  log "== from scratch: truncate base tables =="
  clickhouse client --query "TRUNCATE TABLE IF EXISTS fragrantica.fragrances; TRUNCATE TABLE IF EXISTS fragrantica.fragrance_similar"
fi

log "== import + derived pipeline (import.sh) =="
bash clickhouse/import.sh

if [ "$DO_ARTIFACT" = 1 ]; then
  log "== static artifact (build_base_graph.py) =="
  "$PY" clickhouse/build_base_graph.py
fi

if command -v launchctl >/dev/null 2>&1; then
  log "== restart server =="
  launchctl kickstart -k "gui/$(id -u)"/com.perfume.graph || log "launchctl restart failed (server may be down)"
fi

log "== verify =="
OK=0
for _ in $(seq 1 30); do
  if curl -sf --max-time 5 http://127.0.0.1:8090/api/health | grep -q '"ok": true'; then OK=1; break; fi
  sleep 1
done
[ "$OK" = 1 ] || { log "health check failed"; exit 1; }

for t in fragrances fragrance_similar perfume_opinions scent_families fragrance_snapshots; do
  log "  $t: $(clickhouse client --database fragrantica --query "SELECT count() FROM $t")"
done
[ "$(clickhouse client --database fragrantica --query 'SELECT count() FROM fragrances')" -ge 100000 ] || { log "fragrances count too low"; exit 1; }
[ "$(clickhouse client --database fragrantica --query 'SELECT count() FROM fragrance_similar')" -ge 1000000 ] || { log "edge count too low"; exit 1; }
[ "$(clickhouse client --database fragrantica --query 'SELECT count() FROM perfume_opinions')" -ge 100000 ] || { log "opinions count too low"; exit 1; }
curl -sf --max-time 10 "http://127.0.0.1:8090/api/search?q=chanel&limit=1" | grep -q '"total": [1-9]' || { log "search smoke test failed"; exit 1; }
if [ "$DO_ARTIFACT" = 1 ]; then
  [ -s clickhouse/base-graph.html ] && ! grep -q '__DATA__' clickhouse/base-graph.html || { log "artifact bad"; exit 1; }
fi
log "== pipeline complete =="
