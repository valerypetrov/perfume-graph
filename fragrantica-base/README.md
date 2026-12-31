# Fragrantica Base

Similarity graph over the full Fragrantica dump: 140,228 perfumes,
2,469,582 "smells like" links, 216,617 community opinions. English UI,
public data only, nothing private.

Live from ClickHouse, not a static snapshot: `graph_server.py` answers
queries per request. The graph is hybrid: a force-directed focus graph
(top-500 perfumes per direction, full notes, accords, smells-like) plus
a point cloud of all 140,228 perfumes.

## Data and pipeline

1. `download_dataset.sh` downloads the dump (~146 MB) and flattens it
   into `fragrances.jsonl` and `similar.jsonl`.
2. `clickhouse/import.sh` loads the data into ClickHouse and exports
   parquet. Then `clickhouse/normalize_family.py` derives the canonical
   `family_norm` column.
3. `clickhouse/import_opinions.py` loads the dump's `ai_summary` into
   `perfume_opinions`.
4. `fragrantica_scrape.py` updates individual perfumes from Fragrantica
   pages. For incremental fixes, not the full base.
5. `clickhouse/build_base_graph.py` builds the static `base-graph.html`
   once, from ClickHouse, for offline use. It is not run per request.
6. `clickhouse/graph_server.py` is the live server on port 8090. It
   queries ClickHouse on each request and serves the graph, search,
   and the JSON API.

## Pages

- `/` graph: focus graph and full cloud, filters, compare, path finder.
- `/search` faceted search over the full base, with detail panels,
  compare, and CSV export.
- `/gift` gift finder, scored on similarity and safety.
- `/timeline` launches per decade, direction mix, notable releases.
- `/analytics` trends and snapshot diffs.
- `/compare` house vs house.
- `/playground` read-only SQL against the perfume tables.
- `/brand/<name>`, `/perfumer/<name>`, `/note/<name>` dossiers.

## API

54 endpoints under `/api/`: graph (`/api/cloud`, `/api/force`,
`/api/neighbors`, `/api/ego_graph`, `/api/path`), search
(`/api/search`, `/api/facets`, `/api/suggest`, `/api/result_stats`),
details (`/api/perfume`, `/api/perfumer`, `/api/notes`), opinions
(`/api/opinion_phrases`, `/api/reviews`), shelf features
(`/api/shelf_*`, `/api/discovery_set`), plus `/api/health` and
`/api/export.csv`. The full list is in `graph_server.py`.

## Files

- `clickhouse/schema.sql`: `fragrances`, `fragrance_similar`,
  `perfume_opinions`, `fragrance_snapshots`, `scent_families`.
- `clickhouse/*-template.html`: UI sources, served per request.
  `base-graph.html` is the built artifact.
- `clickhouse/shared/pg.css` and `pg.js`: shared shell, nav, theme,
  palette.
- `comments/`: review scraping into the `fragrantica_comments` DB.
- `deploy/`: launchd agent and VPS setup.

## Run the whole pipeline

```bash
bash pipeline.sh                  # incremental, reuses the cached dump
bash pipeline.sh --force --yes    # from scratch: truncate, reload, rebuild
bash pipeline.sh --artifact       # also rebuild the standalone artifact
```

It downloads, flattens, imports with the derived pipeline, restarts
the server, and verifies row counts and the search API. The static
`base-graph.html` artifact is optional (`--artifact`): the live server
does not use it; it exists only for offline / file:// use. Run it
from the `fragrantica-base/` directory.

## Run

```bash
cd fragrantica-base/clickhouse
python3 graph_server.py [port]   # default 8090
```

On macOS the server runs as LaunchAgent `com.perfume.graph`. Start
ClickHouse first. `deploy/com.perfume.graph.plist` is the template.
`base-graph.html` is a static fallback: force graph only, openable as a single file.
