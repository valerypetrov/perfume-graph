# Perfume Graph: Architecture

Private project: Fragrantica-derived perfume similarity graph, web UI,
local ClickHouse, stdlib-only Python HTTP server.

## Data

- Source: Fragrantica dump (September 2026), plus incremental scrapes.
- DB: ClickHouse on 127.0.0.1, database `fragrantica`:
  `fragrances` (ReplacingMergeTree by `scraped_at`, 140,228 rows),
  `fragrance_similar` (2,469,582 edges), `perfume_opinions` (216,617),
  `scent_families` (81,279), `fragrance_snapshots` (append-only,
  partitioned by `snapshot_date`).
- Reviews: separate DB `fragrantica_comments`, table `comments`.
- Import: `import.sh` validates, swaps tables atomically, captures a
  snapshot, writes the static pack, then POSTs `/api/refresh`.

## Server

- `fragrantica-base/clickhouse/graph_server.py` (6,391 lines, stdlib
  only), HTTP on 127.0.0.1:8090, launchd `com.perfume.graph`.
- Templates are read per request. The rendered `/` page is cached by
  template mtime. In-memory caches (`_cache`, `_note_cache`,
  `_pg_schema_cache`, `_force_cache`) clear on `/api/refresh`.
- Static pack in `pack/`: content-hashed cloud binary and force JSON.
  The server prefers the pack when its snapshot tag matches.
- Playground: `POST /api/playground`, read-only SQL on 4 tables,
  app validator plus ClickHouse `playground` user (readonly, caps).

## UI

- `*-template.html` sources; `shared/pg.css` + `shared/pg.js` hold the
  nav, theme, and palette, inlined into `base-graph.html` (3.9 MB) by
  `build_base_graph.py`.
- Pages: `/`, `/search`, `/gift`, `/timeline`, `/analytics`,
  `/compare`, `/playground`, `/brand/<name>`, `/perfumer/<name>`,
  `/note/<name>`.

## Deployment

- launchd `com.perfume.graph` on :8090; refresh weekly on Monday 04:00.
- Access: LAN and Tailscale only.

## Invariants

- Search filters go through `_search_where(p)` everywhere, so totals
  agree across search, stats, and CSV export.
- Cache keys are JSON lists of inputs, never delimiter-joined strings.
- `</` in JSON payloads is escaped to `<\/` before inline substitution.
- Direction values are stored in Russian in the DB, shown in English
  via `DIR_EN` in `pg.js`.
- Snapshot-only UI hides until two snapshots exist.
