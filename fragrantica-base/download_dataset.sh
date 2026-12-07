#!/usr/bin/env bash
# Download the FULL Fragrantica dataset (140,228 perfumes) and flatten it into
# ClickHouse-ready JSONL.
#
# Source: Kaggle "ledecanteur/fragrantica-perfumes" (Free to use), fetched via a
# public Git-LFS mirror so no Kaggle login is required.
#
# Produces:
#   download/perfumes.jsonl        nested dump (~556 MB, 140 228 records)
#   clickhouse/fragrances.jsonl    flat records (matches clickhouse/schema.sql)
#   clickhouse/similar.jsonl       similarity edges (~2.47 M)
#
# Then:  bash clickhouse/import.sh          (load into ClickHouse)
#        python3 clickhouse/build_base_graph.py   (build the base graph)
set -euo pipefail
cd "$(dirname "$0")"

URL="https://media.githubusercontent.com/media/PullenN9163/scentiq/main/datasets/raw/fragrantica_full_kaggle.zip"
ZIP="download/fragrantica_full_kaggle.zip"

mkdir -p download
if [ ! -f download/perfumes.jsonl ]; then
  if [ ! -f "$ZIP" ]; then
    echo "== downloading full dataset (~146 MB zip) =="
    curl -fL --retry 3 --retry-delay 5 --retry-all-errors -o "$ZIP" "$URL"
  else
    echo "== using cached $ZIP =="
  fi
  echo "== extracting =="
  unzip -o -q "$ZIP" -d download
fi

if [ ! -f download/perfumes.jsonl ]; then
  echo "ERROR: download/perfumes.jsonl not found after extraction" >&2
  exit 1
fi

echo "== flattening nested dump -> ClickHouse JSONL =="
python3 flatten.py

echo
echo "Done. Next:"
echo "  bash clickhouse/import.sh                # load into ClickHouse"
echo "  python3 clickhouse/build_base_graph.py   # build base-graph.html"