-- fragrantica_comments: separate database for Fragrantica reviews/comments.
-- Source: FragDB comments.parquet (+ free corpora). Joined to fragrantica.fragrances by pid.
-- Idempotent re-import via ReplacingMergeTree keyed on (pid, comment_id).
--
-- Apply:  clickhouse client --multi-query < schema.sql

CREATE DATABASE IF NOT EXISTS fragrantica_comments;

CREATE TABLE IF NOT EXISTS fragrantica_comments.comments
(
    comment_id     String,                  -- '{pid}_{lang}_{12hex}', stable dedup key
    pid            UInt32,                  -- -> fragrantica.fragrances.id
    lang           LowCardinality(String),  -- en, ru, de, ... (23 on Fragrantica)
    author         String,
    date_raw       String,                  -- as published; format varies by source
    date           Nullable(Date),          -- best-effort parsed; NULL when unparseable
    text           String,                  -- full review body, UTF-8, no HTML
    avatar_url     String,
    gradient_class String,                  -- Fragrantica colour-badge CSS class
    rating         Nullable(Int8),          -- reviewer numeric rating (NULL = unrated), from :perfume-votes
    votes_json     String,                  -- full :perfume-votes JSON (longevity/sillage/seasons/gender/relation)
    source         LowCardinality(String),  -- fragdb | fragdb_sample | ru_corpus | scrape
    imported_at    DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(imported_at)
ORDER BY (pid, comment_id);

-- Convenience view: comments joined with fragrance identity (cross-database join).
CREATE OR REPLACE VIEW fragrantica_comments.comments_with_perfume AS
SELECT
    c.comment_id,
    c.pid,
    f.brand,
    f.name,
    f.year,
    c.lang,
    c.author,
    c.date,
    c.date_raw,
    c.text,
    c.avatar_url,
    c.gradient_class,
    c.source,
    c.imported_at
FROM fragrantica_comments.comments c
LEFT JOIN fragrantica.fragrances AS f ON f.id = c.pid;