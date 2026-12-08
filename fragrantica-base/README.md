# Fragrantica Base — full similarity graph (140,228 perfumes)

A graph of the entire Fragrantica database: **140,228 perfumes**, **2.47 million**
"smells like" links, plus **216,617 community opinions** (pros/cons with votes).
English interface, public data, no personal information.

The graph is **hybrid** and served **live from ClickHouse**: a force-directed focus graph
(top-500 perfumes per direction, with full notes/accords/smells-like) plus a full graph of
all 140,228 perfumes — a point cloud that reveals "smells like" edges as you zoom in.
`graph_server.py` queries ClickHouse on each request — the graph is not a static snapshot.
The same server also serves a **perfume search page** at `/search` — a decant-style browse
UI (full-text search + facets + sorts + detail modals + compare) over the full base.

## Data

Source: the public Fragrantica dump from September 2026 (`ledecanteur/fragrantica-perfumes`,
**140,228** records; the original Kaggle dataset was taken down, but a Git-LFS mirror is
available — `download_dataset.sh` fetches it). The dump has, for each perfume: brand, name,
year, gender, olfactory family, notes pyramid (top/middle/base), main accords, "smells like"
links, community vote counts (have/had/want), and an `ai_summary` block — community
pros/cons phrases with up/down votes (imported into the separate `perfume_opinions` table:
216,617 rows over 12,788 perfumes).

## Pipeline

1. **`download_dataset.sh`** — downloads the dump (~146 MB) and runs `flatten.py`, producing
   `fragrances.jsonl` (140,228 perfumes) and `similar.jsonl` (2,469,586 links) in ~10 s.
2. **`clickhouse/import.sh`** — loads the data into ClickHouse (server or clickhouse-local)
   using `schema.sql`; also exports parquet. Afterwards run **`clickhouse/normalize_family.py`**
   (idempotent mutation) to derive the canonical `family_norm` column: 563 raw family phrases
   → top-30 canonical families, marketing junk → `Other`.
3. **`clickhouse/import_opinions.py`** — streams the raw dump's `ai_summary` into
   `perfume_opinions` (TRUNCATE + JSONEachRow, idempotent; ~3 s for 216k rows).
4. **`fragrantica_scrape.py`** — incremental scraper: fetches specific perfume pages from
   Fragrantica (.ru or .com) via Jina Reader, with rate limiting, validation, and SQLite
   storage. For updates to individual perfumes, not the full base.
5. **`clickhouse/build_base_graph.py`** — builds the self-contained `base-graph.html` from
   ClickHouse: top-500 perfumes by votes across 9 directions + "smells like" edges
   (votes ≥ 2) + the dominant-accord palette shared with the live server.
6. **`clickhouse/graph_server.py`** — the **live graph server**: queries ClickHouse for the
   force-graph payload and the full 140k cloud (nodes + 429k "smells like" edges), and serves
   the hybrid graph, the search page, and a JSON API. Responses >1 KB are gzipped when the
   client supports it. Run `python3 graph_server.py [port]` (default 8090).

## JSON API

`/api/cloud` (full 140k cloud, pre-gzipped) · `/api/force` (focus graph) ·
`/api/notes`, `/api/note_filter`, `/api/note_perfumes` (note filters) ·
`/api/facets` (gender/direction/season/daypart/brands/perfumers/families/collections) ·
`/api/suggest` (autocomplete) · `/api/search` (faceted search + sorts) ·
`/api/result_stats` (year + rating histograms of the current result set) ·
`/api/perfume` (detail: pyramid, accords, carousels, opinions) ·
`/api/opinion_phrases?kind=pros|cons` (top community phrases) ·
`/api/perfumer?name=` (portfolio: stats, signature notes, top works) ·
`/api/neighbors?id=` (on-demand graph expansion) · `/api/similar_batch?ids=` (top-4
"smells like" neighbors for up to 50 perfumes) · `/api/random` (feeling lucky) ·
`/api/lookup` (corpus-wide search fallback) · `/api/path?a=&b=` (shortest connection
chain between two perfumes through the community graph, both edge kinds, both
directions, ≤4 hops) · `/api/health` (liveness + ClickHouse reachability) ·
`/api/export.csv` (current search/filters as CSV, up to 10k rows, respects all sorts) ·
`/api/timeline` (launches per decade, direction mix, top accords + notable releases) ·
`/api/snapshot`, `/api/refresh`.

## clickhouse/

- `schema.sql` — `fragrances`, `fragrance_similar` and `perfume_opinions` tables
  (production-ready: Enum8 for gender/direction/kind, LowCardinality family, DateTime,
  ReplacingMergeTree).
- `import.sh` — JSONL import + parquet export. `import_opinions.py` — community opinions.
  `normalize_family.py` — canonical family derivation (`family` → `family_norm`).
- `timeline-template.html` — **timeline page** (served at `/timeline`): launches per decade
  (1900s → 2020s), direction mix as stacked bars, top accords and the 3 most-voted releases
  per decade; click a decade to inspect it. Self-contained, light/dark theme.
- `graph_server.py` — **live graph server** (ClickHouse → hybrid graph + search page +
  JSON API). The primary, interactive way to use the graph.
- `search-template.html` — the **perfume search page** (served at `/search`): full-text
  search over brand/perfume/note; facets for gender, direction, season, occasion, family,
  collection, year range, min votes, min rating/longevity/sillage/price-value, notes/accords/
  brands/perfumers with autocomplete, and **"People say"** (top community pros/cons phrases
  as one-click filters); 9 sorts including Bayesian top-rated (prior 500 votes toward the
  base mean) and **Community loved** (net opinion score across community reviews, ≥3
  opinions); year + rating **histograms of the current result set**; paginated card grid
  with bottle images, hover **"more like this"** chips (top "smells like" neighbors) and a
  per-card **⚖ compare** button; detail modal with vote histograms, community
  seasons/occasion/gender, note pyramid, accords, perfumers (click → **perfumer profile**:
  stats, signature notes, top works), description, **"What people say"** pros/cons bars,
  "smells like" + "also liked" carousels; **compare mode** — pick any two perfumes for a
  side-by-side table with rating-distribution histograms and shared/unique accords, plus a
  🧭 **path finder** — BFS through the community graph showing how two perfumes are
  connected (hop-by-hop chain, each node clickable);
  **⬇ CSV export** of the current filtered result set (same filters/sorts, up to 10k rows);
  🎲 random perfume and keyboard shortcuts (`/` focus search, `r` random, Esc close).
  Filter state is shareable via the URL hash; light/dark theme is shared with the graph page;
  layout adapts to mobile (touch devices reveal hover-only controls).
- `build_base_graph.py` — static export: builds a self-contained `base-graph.html` (force
  graph only; the 140k cloud graph needs `graph_server.py`).
- `base-graph-template.html` — graph template with a `__DATA__` placeholder (force graph +
  140k cloud graph; the Cloud tab auto-hides when no backend is present).
- `base-graph.html` — the built static graph (self-contained, open it directly).

## Graph features

- **Color modes**: by direction (default), brand, and **dominant accord** (top-24 accords,
  golden-angle palette shared with the cloud), plus data-driven rating / year / votes scales.
- **Consensus edges**: "smells like" links where the community disagrees (down-votes ≥
  up-votes) render dashed; edge tooltips carry ▲/▼ vote counts.
- **Bridge highlighting**: cross-direction hubs (perfumes that connect two olfactory
  families) can be highlighted as a layer.
- **On-demand expansion**: clicking a node pulls its top-30 "smells like" neighbors live
  from ClickHouse as satellites — the focus graph grows beyond the static top-500 subset.
- **Corpus-wide search focus**: searching a note or brand focuses the graph on matches from
  the full 140k base, not just the visible subset.
- **Compare**: ⚖ any two nodes for a side-by-side table with **Shared DNA** — the
  intersection of their "smells like" neighborhoods. Pick exactly two and a **🧭 Path**
  button appears: BFS chain between them (same API as the search page), each node clickable.
- **🎲 Feeling lucky**: jumps to a random well-voted perfume.

## Notes

- No full scraping needed: the base is a ready-made public dump. The scraper is for
  incremental updates of individual perfumes.
- ClickHouse runs locally (server or `clickhouse-local`). For the live, ClickHouse-backed
  graph run `graph_server.py`; `base-graph.html` is a self-contained static fallback (force
  graph only, no external dependencies).
- The graph is built by olfactory directions and main accords (not individual notes): nodes
  are top perfumes by votes, edges are "smells like" links and shared accords. Family facets
  and filters use the canonical `family_norm` (junk-free top-30 families).
- The Cloud tab renders all 140,228 perfumes as 27 direction × gender clusters: labeled
  blobs at overview zoom; clicking (or zooming into) a blob reconstructs it as a
  constellation of its members with "smells like" edges (≥2 votes) and name labels — every
  perfume is reachable without overloading the browser.
- The sidebar **Notes** filter is **multi-match**: a perfume matches when **any** query token
  (space- or comma-separated, case-insensitive substring) hits its top/middle/base notes.
  Popular-note chips are one-click suggestions; "Show all notes" expands to the full list.
- The force graph **re-renders for every note filter**: when the match set is ≤ 1,500 perfumes,
  the server builds a dedicated graph of all of them (nodes + their "smells like" edges), so
  rare notes (e.g. "maple syrup" — 506 perfumes) are fully visible. For larger sets the graph
  keeps the top-500-per-direction focus and reports the overlap; the Cloud tab always renders
  the full match set (blob labels, legend and stats reflect the filtered subset).
- **Community opinions** power three things: the "What people say" bars in detail modals
  (log-scaled vote bars, top 6 each side), the "People say" search facet (top-16 phrases),
  and the compare views. The table is `perfume_opinions(perfume_id, kind, text, up_votes,
  down_votes)`.
- A **light/dark theme** toggle (☀/☾ beside the zoom controls) recolours the UI and the canvas;
  the choice persists in `localStorage`.
- **macOS auto-start**: `deploy/com.perfume.graph.plist` is a LaunchAgent template
  (KeepAlive + RunAtLoad, logs to `~/Library/Logs/perfume-graph.log`). Install with
  `cp deploy/com.perfume.graph.plist ~/Library/LaunchAgents/ && launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.perfume.graph.plist`.
  ClickHouse itself is not managed by the agent — start it first (the server recovers
  automatically once the database is reachable; `/api/health` reports the state).