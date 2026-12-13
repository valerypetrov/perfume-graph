-- Fragrantica full base -> ClickHouse
-- Source: Kaggle ledecanteur/fragrantica-perfumes (140,228 records, .com snapshot 2026-09-19)
-- Import: see import.sh (clickhouse-local) or clickhouse-client --multiquery < schema.sql
--
-- Production notes:
--   * Categorical columns use Enum8 for type safety + 1-byte storage. The value sets are
--     validated against the snapshot (zero out-of-set / empty values), so strict inserts
--     are safe; an unexpected value fails loudly instead of silently polluting the column.
--   * family is LowCardinality(String): 563 distinct phrases across 140k rows;
--     `normalize_family.py` derives the canonical `family_norm` (top-30 families,
--     junk → 'Other') which the server/search/facets use.
--   * Timestamps are DateTime (same footprint as UInt32, but date-aware; min/max/format
--     work natively). last_comment_at = epoch means "no comments yet".
--   * fragrances is ReplacingMergeTree(scraped_at): re-inserting a row with the same id and
--     a newer scraped_at replaces the old one after a merge. Read with FINAL (as the graph
--     builder does) for immediate consistency, or OPTIMIZE TABLE ... FINAL to force a merge.

CREATE TABLE IF NOT EXISTS fragrances
(
    id UInt32,
    url String,
    brand LowCardinality(String),
    name String,
    /* review-5 :65 — import-normalized accent-fold keys (backfill_folds.py):
       search/lookup/suggest match these instead of the query-time regex chain */
    brand_fold String DEFAULT '',
    name_fold String DEFAULT '',
    notes_fold Array(String) DEFAULT [],  -- parallel to arrayConcat(top, middle, base, flat notes)
    slug String,
    collection LowCardinality(String),
    year Nullable(Int16),
    gender Enum8('female' = 1, 'male' = 2, 'unisex' = 3),  -- official label
    family LowCardinality(String),          -- EN family phrase from description ("Floral Woody Musk"); 563 distinct
    family_norm LowCardinality(String) DEFAULT '',  -- canonical family (top-30 + 'Other'); filled by normalize_family.py
    direction Enum8(                        -- 9 olfactive directions (RU labels stored)
        'восточный' = 1, 'цветочный' = 2, 'фужерный' = 3, 'древесный' = 4, 'гурманский' = 5,
        'кожаный' = 6, 'шипр' = 7, 'свежий' = 8, 'другое' = 9),
    perfumers Array(String),
    top_notes Array(String),
    middle_notes Array(String),
    base_notes Array(String),
    flat_notes Array(String),               -- non-empty when the page has no pyramid (tiered XOR flat)
    accords Array(String),                  -- EN, with site strength order
    accords_ru Array(String),               -- same, translated
    rating_avg Nullable(Float32),
    rating_votes UInt32,
    rating_hist Map(String, UInt32),        -- {"1":n,...,"5":n}
    longevity_avg Nullable(Float32),
    longevity_hist Map(String, UInt32),
    sillage_avg Nullable(Float32),
    sillage_hist Map(String, UInt32),       -- buckets 1..4
    price_value_avg Nullable(Float32),
    price_value_hist Map(String, UInt32),
    have Nullable(UInt32),                  -- my-collection vote counts
    had Nullable(UInt32),
    want Nullable(UInt32),
    people Nullable(UInt32),                -- total voters on aggregates
    seasons Map(String, UInt32),            -- winter/spring/summer/autumn vote counts
    community_gender Map(String, UInt32),
    daypart Map(String, UInt32),
    popularity Float64,
    compound_magnitude Float64,
    recent_magnitude Float64,
    last_comment_at DateTime,               -- unix seconds; epoch = no comments yet
    scraped_at DateTime,                    -- page capture stamp; ReplacingMergeTree version
    description String
)
ENGINE = ReplacingMergeTree(scraped_at)
ORDER BY (id);

CREATE TABLE IF NOT EXISTS fragrance_similar
(
    id UInt32,
    similar_id UInt32,
    kind Enum8('also_liked' = 1, 'reminds' = 2),  -- reminds (carousel votes) / also_liked (algorithmic)
    up_votes UInt32,
    down_votes UInt32
)
ENGINE = MergeTree
ORDER BY (id, similar_id);

-- Community-sourced "what people say" summaries (ai_summary in the raw dump):
-- standardized pros/cons phrases with up/down votes. Powers the search page's
-- opinion bars and the "people say" filter. Imported by import_opinions.py.
CREATE TABLE IF NOT EXISTS perfume_opinions
(
    perfume_id UInt32,
    kind Enum8('pros' = 1, 'cons' = 2),
    text String,                        -- standardized phrase, e.g. "Long-lasting fragrance"
    up_votes UInt32,
    down_votes UInt32
)
ENGINE = MergeTree
ORDER BY (perfume_id, kind, text);

-- Scraper updates (fragrantica_scrape.py -> updates.jsonl): re-insert rows with a newer
-- scraped_at; ReplacingMergeTree collapses same-id rows to the latest on merge. Query with
-- FINAL for immediate consistency, or OPTIMIZE TABLE fragrances FINAL to force a merge.