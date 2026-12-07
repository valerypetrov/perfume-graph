# Fragrantica Base — full similarity graph (140,228 perfumes)

A graph of the entire Fragrantica database: **140,228 perfumes**, **2.47 million**
"smells like" links. English interface, public data, no personal information.

## Data

Source: the public Fragrantica dump from September 2026 (`ledecanteur/fragrantica-perfumes`,
**140,228** records; the original Kaggle dataset was taken down, but a Git-LFS mirror is
available — `download_dataset.sh` fetches it). The dump has, for each perfume: brand, name,
year, gender, olfactory family, notes pyramid (top/middle/base), main accords, "smells like"
links, and community vote counts (have/had/want).

## Pipeline

1. **`download_dataset.sh`** — downloads the dump (~146 MB) and runs `flatten.py`, producing
   `fragrances.jsonl` (140,228 perfumes) and `similar.jsonl` (2,469,586 links) in ~10 s.
2. **`clickhouse/import.sh`** — loads the data into ClickHouse (server or clickhouse-local)
   using `schema.sql`; also exports parquet.
3. **`fragrantica_scrape.py`** — incremental scraper: fetches specific perfume pages from
   Fragrantica (.ru or .com) via Jina Reader, with rate limiting, validation, and SQLite
   storage. For updates to individual perfumes, not the full base.
4. **`clickhouse/build_base_graph.py`** — builds the self-contained `base-graph.html` from
   ClickHouse: top-180 perfumes by votes across 9 directions + "smells like" edges
   (votes ≥ 2).

## clickhouse/

- `schema.sql` — `fragrances` and `fragrance_similar` tables (ClickHouse syntax).
- `import.sh` — JSONL import + parquet export.
- `build_base_graph.py` — graph builder (ClickHouse → HTML).
- `base-graph-template.html` — graph template with a `__DATA__` placeholder.
- `base-graph.html` — the built graph (self-contained, open it directly).

## Notes

- No full scraping needed: the base is a ready-made public dump. The scraper is for
  incremental updates of individual perfumes.
- ClickHouse runs locally (server or `clickhouse-local`); the graph is a single self-contained
  HTML file with no external dependencies.
- The graph is built by olfactory directions and main accords (not individual notes): nodes
  are top perfumes by votes, edges are "smells like" links and shared accords.