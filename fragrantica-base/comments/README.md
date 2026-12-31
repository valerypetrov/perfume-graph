# Fragrantica comments

User reviews into a ClickHouse store plus a growing JSONL file.
Separate database `fragrantica_comments`, joined to the main base by
`pid`.

## Layout

- `schema.sql`: DDL for `fragrantica_comments.comments`.
- `import_comments.py`: normalizes a source into JSONL and ClickHouse.
- `scrape_reviews.py`: live scraper, paced, resumable.
- `comments.jsonl`: collected reviews, git-ignored.

Table: `comments`, ReplacingMergeTree by `imported_at`, ordered by
`(pid, comment_id)`. Re-imports are idempotent. Use `FINAL` for exact
counts after a re-import.

## Import

```bash
uv run --with polars python import_comments.py --parquet /path/to/comments.parquet --source fragdb
uv run --with polars python import_comments.py --parquet comments_sample.parquet --source fragdb_sample
```

Sources: FragDB `comments.parquet` (5,067,950 reviews, 23 languages),
the Russian Fragrantica corpus (931 reviews), and live scraping.
