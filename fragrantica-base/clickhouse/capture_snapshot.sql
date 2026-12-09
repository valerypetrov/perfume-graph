-- capture_snapshot.sql — freeze the current fragrances table as a dated snapshot
-- for the /api/snapshot_diff comparison (review #9).
--
-- Run ONCE after each scrape/load finishes (the DELETE makes a same-day rerun
-- safe; the partition is dropped/rewritten, the catalogue itself is untouched):
--
--   clickhouse client --multiquery < capture_snapshot.sql
--
-- After two snapshots exist, /analytics shows new releases, rising "want"
-- counts and rating movers between the two most recent ones.
ALTER TABLE fragrantica.fragrance_snapshots DELETE WHERE
  snapshot_date = (SELECT max(toDate(scraped_at)) FROM fragrantica.fragrances);

INSERT INTO fragrantica.fragrance_snapshots
  (snapshot_date, id, brand, name, direction, year, gender,
   rating_avg, rating_votes, want, have, had, popularity)
SELECT toDate(scraped_at), id, brand, name, toString(direction), year, toString(gender),
       rating_avg, rating_votes, want, have, had, popularity
FROM fragrantica.fragrances;