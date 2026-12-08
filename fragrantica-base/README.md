# Fragrantica Base — full similarity graph (140,228 perfumes)

A graph of the entire Fragrantica database: **140,228 perfumes**, **2.47 million**
"smells like" links. English interface, public data, no personal information.

The graph is **hybrid** and served **live from ClickHouse**: a force-directed focus graph
(top-500 perfumes per direction, with full notes/accords/smells-like) plus a full graph of
all 140,228 perfumes — a point cloud that reveals "smells like" edges as you zoom in.
`graph_server.py` queries ClickHouse on each request — the graph is not a static snapshot.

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
   ClickHouse: top-500 perfumes by votes across 9 directions + "smells like" edges
   (votes ≥ 2).
5. **`clickhouse/graph_server.py`** — the **live graph server**: queries ClickHouse for the
   force-graph payload and the full 140k cloud (nodes + 429k "smells like" edges), and serves
   the hybrid graph plus a JSON API (`/`, `/api/cloud`, `/api/notes`, `/api/note_filter`,
   `/api/snapshot`, `/api/refresh`). This
   is how the graph works with ClickHouse. Run `python3 graph_server.py [port]` (default 8090).

## clickhouse/

- `schema.sql` — `fragrances` and `fragrance_similar` tables (production-ready: Enum8 for
  gender/direction/kind, LowCardinality family, DateTime, ReplacingMergeTree).
- `import.sh` — JSONL import + parquet export.
- `graph_server.py` — **live graph server** (ClickHouse → hybrid graph + JSON API). The
  primary, interactive way to use the graph.
- `build_base_graph.py` — static export: builds a self-contained `base-graph.html` (force
  graph only; the 140k cloud graph needs `graph_server.py`).
- `base-graph-template.html` — graph template with a `__DATA__` placeholder (force graph +
  140k cloud graph; the Cloud tab auto-hides when no backend is present).
- `base-graph.html` — the built static graph (self-contained, open it directly).

## Notes

- No full scraping needed: the base is a ready-made public dump. The scraper is for
  incremental updates of individual perfumes.
- ClickHouse runs locally (server or `clickhouse-local`). For the live, ClickHouse-backed
  graph run `graph_server.py`; `base-graph.html` is a self-contained static fallback (force
  graph only, no external dependencies).
- The graph is built by olfactory directions and main accords (not individual notes): nodes
  are top perfumes by votes, edges are "smells like" links and shared accords.
- The Cloud tab renders all 140,228 perfumes as 27 direction × gender clusters: labeled
  blobs at overview zoom; clicking (or zooming into) a blob reconstructs it as a
  constellation of its members with "smells like" edges (≥2 votes) and name labels — every
  perfume is reachable without overloading the browser.
- The sidebar **Notes** filter matches every query token (space- or comma-separated,
  case-insensitive substring) against each perfume's top/middle/base notes; popular-note
  chips are one-click suggestions. It applies to the force graph, the table, and the cloud
  (blob labels, legend and stats reflect the filtered subset).