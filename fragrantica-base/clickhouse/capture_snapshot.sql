-- capture_snapshot.sql — freeze the current fragrances table as a dated snapshot
-- for the /api/snapshot_diff comparison (review #9).
--
-- Run ONCE after each scrape/load finishes. The captured date comes from the
-- data's own scraped_at, computed once per run; a date that already has a
-- snapshot is skipped, so reruns and replays of an older scrape are no-ops
-- and every unrelated date's partition survives untouched (review-8 P0: the
-- old `DELETE WHERE snapshot_date = today()` erased whichever snapshot
-- happened to be dated the capture day — replaying September over December
-- destroyed December).
--
--   clickhouse client --multiquery < capture_snapshot.sql
--
-- The INSERT is a single statement, so a snapshot is all-or-nothing: an
-- interrupted run leaves no partial date behind, and a captured date is
-- complete by construction. FINAL deduplicates the ReplacingMergeTree so a
-- snapshot never carries stale row versions.
--
-- After two snapshots exist, /analytics shows new releases, rising "want"
-- counts and rating movers between the two most recent ones.
SET mutations_sync = 1;

CREATE TABLE IF NOT EXISTS fragrantica.fragrance_snapshots
(
    snapshot_date Date,
    id UInt32,
    brand LowCardinality(String),
    name String,
    direction String,
    year Nullable(Int16),
    gender String,
    rating_avg Nullable(Float32),
    rating_votes UInt32,
    want Nullable(UInt32),
    have Nullable(UInt32),
    had Nullable(UInt32),
    popularity Float64
)
ENGINE = MergeTree
PARTITION BY snapshot_date
ORDER BY (id);

-- review-8 P0: staging table for INTENTIONAL replacements only — the
-- automatic path below never deletes or swaps anything. To re-capture a date
-- that already has a snapshot (e.g. a same-day re-scrape with updated data),
-- stage the new rows for that ONE date and swap just that partition:
--
--   INSERT INTO fragrantica.fragrance_snapshots_staging
--     SELECT <date>, id, brand, name, toString(direction), year, toString(gender),
--            rating_avg, rating_votes, want, have, had, popularity
--     FROM fragrantica.fragrances FINAL;
--   ALTER TABLE fragrantica.fragrance_snapshots
--     REPLACE PARTITION '<date>' FROM fragrantica.fragrance_snapshots_staging;
--   TRUNCATE TABLE fragrantica.fragrance_snapshots_staging;
--
-- REPLACE PARTITION is atomic and per-partition: an interrupted replacement
-- leaves the old snapshot in place, and unrelated dates are never touched.
CREATE TABLE IF NOT EXISTS fragrantica.fragrance_snapshots_staging
AS fragrantica.fragrance_snapshots;

-- review-4 pipeline: date by the data's own scrape date (the server's
-- _snap_tag uses toDate(max(scraped_at))); dating the same scrape by
-- today() added an identical second snapshot the diff reported as
-- "ready, 0 changes". Skip when that date is already captured — a re-run
-- over the same scrape is then a no-op, and replaying an OLDER scrape can
-- no longer remove a newer snapshot (review-8 P0).
-- review-7 #1 [reg 1ac75be]: the aggregate must be a WITH scalar, not a
-- SELECT expression beside plain columns — ClickHouse 26.11 throws Code 215
-- NOT_AN_AGGREGATE for `SELECT toDate(max(scraped_at)), id, … ` without GROUP BY,
-- which killed import.sh at "capture snapshot" (set -e) and never reached
-- write_pack/refresh. Verified on clickhouse-local 26.11.12.3.
INSERT INTO fragrantica.fragrance_snapshots
  (snapshot_date, id, brand, name, direction, year, gender,
   rating_avg, rating_votes, want, have, had, popularity)
WITH (SELECT toDate(max(scraped_at)) FROM fragrantica.fragrances) AS d
SELECT d, id, brand, name, toString(direction), year,
       toString(gender), rating_avg, rating_votes, want, have, had, popularity
FROM fragrantica.fragrances FINAL
WHERE (SELECT count() FROM fragrantica.fragrances) > 0
  AND (SELECT count() FROM fragrantica.fragrance_snapshots
       WHERE snapshot_date = d) = 0;