-- Fragrantica full base -> ClickHouse
-- Source: Kaggle ledecanteur/fragrantica-perfumes (140,228 records, .com snapshot 2026-09-19)
-- Import: see import.sh (clickhouse-local) or clickhouse-client --multiquery < schema.sql

CREATE TABLE IF NOT EXISTS fragrances
(
    id UInt32,
    url String,
    brand LowCardinality(String),
    name String,
    slug String,
    collection LowCardinality(String),
    year Nullable(Int16),
    gender LowCardinality(String),          -- female / male / unisex (official label)
    family String,                          -- EN family phrase from description ("Floral Woody Musk")
    direction LowCardinality(String),       -- 9 directions (RU): восточный/цветочный/фужерный/древесный/гурманский/кожаный/шипр/свежий/другое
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
    last_comment_at UInt64,                 -- unix seconds
    scraped_at UInt64,                      -- unix seconds, page capture stamp
    description String
)
ENGINE = MergeTree
ORDER BY (id);

CREATE TABLE IF NOT EXISTS fragrance_similar
(
    id UInt32,
    similar_id UInt32,
    kind LowCardinality(String),            -- reminds (carousel votes) / also_liked (algorithmic)
    up_votes UInt32,
    down_votes UInt32
)
ENGINE = MergeTree
ORDER BY (id, similar_id);

-- Scraper updates (fragrantica_scrape.py -> updates.jsonl) merge into fragrances via:
--   ALTER TABLE fragrances UPDATE ... WHERE id IN (SELECT id FROM updates)  -- targeted
-- or recreate the table as ReplacingMergeTree(scraped_at) and load snapshot+updates.