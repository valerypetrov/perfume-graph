-- ClickHouse graph DB for GitHub issues/PRs (mirror of perfume-graph pattern).
-- Issues and PRs share one number space in GitHub, so numbers are unique
-- across the two tables; closes edges join PR numbers to issue numbers.

CREATE DATABASE IF NOT EXISTS github_graph;

CREATE TABLE IF NOT EXISTS github_graph.issues
(
    number UInt32,
    title String,
    state LowCardinality(String),
    state_reason LowCardinality(String),
    author LowCardinality(String),
    author_type LowCardinality(String),
    created_at DateTime('UTC'),
    updated_at DateTime('UTC'),
    closed_at Nullable(DateTime('UTC')),
    comments UInt32,
    labels Array(String),
    assignees Array(String),
    body String,
    url String,
    scraped_at DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(scraped_at)
ORDER BY number;

CREATE TABLE IF NOT EXISTS github_graph.pull_requests
(
    number UInt32,
    title String,
    state LowCardinality(String),
    state_reason LowCardinality(String),
    author LowCardinality(String),
    author_type LowCardinality(String),
    created_at DateTime('UTC'),
    updated_at DateTime('UTC'),
    closed_at Nullable(DateTime('UTC')),
    merged_at Nullable(DateTime('UTC')),
    draft UInt8,
    comments UInt32,
    labels Array(String),
    assignees Array(String),
    base LowCardinality(String),
    head LowCardinality(String),
    body String,
    url String,
    scraped_at DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(scraped_at)
ORDER BY number;

-- PR -> issue "closes/fixes/resolves" links parsed from PR bodies.
CREATE TABLE IF NOT EXISTS github_graph.closes_edges
(
    pr_number UInt32,
    issue_number UInt32,
    source LowCardinality(String)
)
ENGINE = ReplacingMergeTree()
ORDER BY (pr_number, issue_number);