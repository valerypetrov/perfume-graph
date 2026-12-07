# perfume-graph

An interactive graph of perfume similarities, built on a full Fragrantica database dump
(**140,228 perfumes**, September 2026 snapshot). Public data only, English interface, no
personal information.

## What's inside

- **`fragrantica-base/`** — the whole project: dataset download script, flattener,
  ClickHouse schema + import, incremental scraper, and the self-contained similarity
  graph at `fragrantica-base/clickhouse/base-graph.html`.

## Quick start

```bash
cd fragrantica-base
./download_dataset.sh         # ~146 MB download → fragrances.jsonl + similar.jsonl (~10 s)
cd clickhouse && ./import.sh  # load into ClickHouse (server or clickhouse-local)
python3 build_base_graph.py   # build base-graph.html
```

Or just open the prebuilt graph directly: `fragrantica-base/clickhouse/base-graph.html`
(self-contained, no server needed).

## Data

The public Fragrantica dump (140,228 perfumes, September 2026 snapshot). The original
Kaggle dataset (`ledecanteur/fragrantica-perfumes`) was taken down, so `download_dataset.sh`
fetches a Git-LFS mirror. Schema: `fragrantica-base/clickhouse/schema.sql`.

## Notes

- The graph is built from the top-180 perfumes by community votes in each of 9 olfactory
  directions, plus "smells like" edges (votes ≥ 2).
- All data is public; this repo contains no personal diary or private information.