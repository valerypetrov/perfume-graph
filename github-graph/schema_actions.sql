-- GitHub Actions workflow runs for ClickHouse/ClickHouse, event=pull_request.
-- Ground truth for CI re-runs (run_attempt > 1), unlike comment matching.
-- api caps listing at 1,000 runs/day -> meta.truncated flags affected days.
-- at/created/started are true UTC (DateTime('UTC')), same as ci_events fix.
CREATE TABLE IF NOT EXISTS github_graph.action_runs
(
    run_id UInt64,
    pr_number Int64,  -- 0 when the run has no linked PR
    run_number UInt32,
    run_attempt UInt16,
    workflow LowCardinality(String),
    event LowCardinality(String),
    status LowCardinality(String),
    conclusion LowCardinality(String),
    created_at DateTime('UTC'),
    started_at DateTime('UTC'),
    actor String,
    actor_source LowCardinality(String),  -- run | attempt
    url String,
    scraped_at DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(scraped_at)
ORDER BY (run_id, pr_number);