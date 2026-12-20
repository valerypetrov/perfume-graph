# Perfume Graph — Architecture

Private project: a Fragrantica-derived perfume similarity graph with a web UI, local ClickHouse DB, and a stdlib-Python HTTP server.

## Data layer

- **Source**: Fragrantica catalogue scraped via `fragrantica-base/clickhouse/fragrantica_scrape.py`.
- **DB**: Local ClickHouse (127.0.0.1:9000), database `fragrantica`, tables:
  - `fragrances` — ReplacingMergeTree(scraped_at), ~140k rows, current state only
  - `fragrance_similar` — ~2.5M similar-pair edges
  - `fragrance_snapshots` — append-only, PARTITION BY snapshot_date, for time comparisons
  - `perfume_opinions` — ~216k community opinions
  - `scent_families` — ~81k family assignments
- **Comments**: Separate DB `fragrantica_comments`, table `comments` (ReplacingMergeTree), ~351k scraped reviews.
- **Import pipeline**: `import.sh` — validates inputs, EXCHANGE TABLES for atomic swap, runs `capture_snapshot.sql`, `write_pack.py`, then POSTs `/api/refresh`.

## Server

- **Entry**: `fragrantica-base/clickhouse/graph_server.py` (~5.3k lines, stdlib only).
- **Transport**: HTTP on 127.0.0.1:8090; launched via launchd `com.perfume.graph` (gui/501).
- **Caching**: In-memory `_cache`, `_note_cache`, `_pg_schema_cache`, `_force_cache`; all cleared on `/api/refresh`.
- **Static pack**: `pack/` holds content-hashed blobs (cloud binary, force JSON); server prefers pack when snapshot tag matches live.
- **Playground**: `POST /api/playground` — read-only SQL against 4 whitelisted tables, double-walled (app validator + CH `playground` user with readonly=1, resource caps).

## UI

- **Templates**: `*-template.html` files; `base-graph-template.html` is the main graph UI (238 KB).
- **Shared shell**: `shared/pg.css` + `shared/pg.js` — nav, theme, palette; inlined into `base-graph.html` artifact.
- **Artifact**: `build_base_graph.py` reads the template + `shared/*` → `base-graph.html` (3.9 MB, self-contained).
- **Pages**: `/` (graph), `/search`, `/timeline`, `/analytics`, `/playground`, `/watchlist`, `/compare`, `/brand/<name>`, `/perfumer/<name>`, `/note/<name>`.

## Deployment

- **Server**: launchd `com.perfume.graph` (auto-restarts on crash, pid 2111, :8090).
- **Refresh**: launchd `com.perfume.refresh` — weekly (Monday 04:00) POST to `/api/refresh`.
- **Deck server**: launchd `com.perfume.deckdist` on 127.0.0.1:8091 (presentation copy; tailscale :8448).
- **Access**: LAN `http://10.0.0.93:8090`; tailscale serve `https://mac-studio-2.taila6b7ac.ts.net:8447` (tailnet only).

## Key invariants

- All SQL against `fragrances` uses `_search_where(p)` for consistent filtering (troll gate, loved join).
- Cache keys are JSON-lists of inputs, never delimiter-joined strings.
- `</` in JSON payloads is escaped to `<\/` before inline substitution.
- Direction values stored in Russian in DB, mapped to English via `DIR_EN` in `pg.js`.
- Watchlist `status` is ownership (`have`/`want`/`tried`), independent of stars.
- Sparkline history reads from `fragrance_snapshots`; `<2` snapshots shows placeholder, `≥2` shows trend.
- Graph export: PNG (canvas), CSV/JSON (visible set, search-page column order).
- Composition cloud: server embeds accord profile → random projection → u16 coords in cloud binary; client toggles layout.
