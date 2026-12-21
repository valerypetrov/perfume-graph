-- CI retrigger/run events for the author -> PR -> event graph.
-- One row per qualifying PR comment (bot :report: comment or human
-- retrigger-phrase comment). url is unique per comment and used as the
-- dedupe key for ReplacingMergeTree.
CREATE TABLE IF NOT EXISTS github_graph.ci_events
(
    pr_number UInt32,
    event_type LowCardinality(String),
    author String,
    at DateTime('UTC'),  -- GitHub UTC wall time; parsed as UTC on import
    phrase LowCardinality(String) DEFAULT '',
    url String,
    scraped_at DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(scraped_at)
ORDER BY cityHash64(url);