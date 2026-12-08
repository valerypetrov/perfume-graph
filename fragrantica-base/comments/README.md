# Fragrantica comments collection

Collects Fragrantica user reviews/comments into a queryable ClickHouse store plus a
growing JSONL file. Separate database from the main `fragrantica` base; joined to it
by `pid`.

## Layout
- `schema.sql`         — ClickHouse DDL: database `fragrantica_comments`, table `comments`, join view.
- `import_comments.py` — normalizes a source into the JSONL file + ClickHouse.
- `comments.jsonl`     — the collected comments (grows over time; git-ignored, local only).

## Schema (table `fragrantica_comments.comments`)
| column         | type                   | notes                                  |
|----------------|------------------------|----------------------------------------|
| comment_id     | String                 | `{pid}_{lang}_{12hex}`, stable dedup key |
| pid            | UInt32                 | joins to `fragrantica.fragrances.id`   |
| lang           | LowCardinality(String) | en, ru, de, … (23 languages)           |
| author         | String                 |                                        |
| date_raw       | String                 | as published (format varies by source) |
| date           | Nullable(Date)         | best-effort parsed; NULL if unparseable |
| text           | String                 | full review body, UTF-8, no HTML       |
| avatar_url     | String                 |                                        |
| gradient_class | String                 | Fragrantica colour-badge class         |
| source         | LowCardinality(String) | fragdb / fragdb_sample / ru_corpus / scrape |
| imported_at    | DateTime               |                                        |

`ENGINE = ReplacingMergeTree(imported_at) ORDER BY (pid, comment_id)` — re-imports are
idempotent. For exact counts after a re-import run
`OPTIMIZE TABLE fragrantica_comments.comments FINAL`, or query with `FINAL`.

## Import
```
# FragDB full dataset (~5.07M rows) or the free sample:
uv run --with polars python import_comments.py --parquet /path/to/comments.parquet --source fragdb

# Free 25-row sample (validates schema + pipeline end-to-end):
uv run --with polars python import_comments.py --parquet comments_sample.parquet --source fragdb_sample
```

## Sources
- **FragDB `comments.parquet`** — 5,067,950 reviews, 23 languages, 98,805 fragrances
  (snapshot 2026-12-01). Paid dataset; the free 25-row sample validates this pipeline.
  https://github.com/FragDB/fragrance-database
- **Russian Fragrantica corpus** — 931 ru reviews (Kaggle `rumaxpie/russian-fragrantica-corpus`).
- Live Fragrantica bulk scraping is Cloudflare-blocked (reviews load via AJAX behind a
  challenge); only a slow trickle of the public feed is reachable — not used for bulk.

## Status
Seeded with the 25-row free sample — schema, normalization, date parsing and the
pid→fragrance join are validated end-to-end. The full FragDB load is a single command
once the dataset is acquired.