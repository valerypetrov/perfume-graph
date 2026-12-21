-- ClickHouse GitHub graph: commits tables (schema_commits.sql).
-- Applied via: clickhouse client < schema_commits.sql

-- All commits reachable from master (~346k, collected 2026-12).
-- pr_number parsed from the message headline at import time
-- ('Merge pull request #N' / '... (#N)' squash format); 0 = none.
CREATE TABLE IF NOT EXISTS github_graph.commits
(
    `oid` String,
    `committed_at` DateTime('UTC'),
    `author_name` String,
    `author_email` String,
    `author_login` String,
    `message` String,
    `pr_number` Int64
)
ENGINE = ReplacingMergeTree()
ORDER BY oid;

-- Commits of each PR branch (pullRequest.commits), the pushes that
-- trigger PR CI runs. One row per (pr, commit); a commit can belong
-- to several PRs (rebases/cherry-picks).
CREATE TABLE IF NOT EXISTS github_graph.pr_commits
(
    `pr_number` Int64,
    `oid` String,
    `committed_at` DateTime('UTC'),
    `author_name` String,
    `author_email` String,
    `author_login` String,
    `message` String
)
ENGINE = ReplacingMergeTree()
ORDER BY (pr_number, oid);

-- Force pushes on PR branches (HeadRefForcePushedEvent). A force push
-- replaces the branch, so its commits drop out of pr_commits; each row
-- keeps the new head commit, the pusher and the push time.
CREATE TABLE IF NOT EXISTS github_graph.pr_force_pushes
(
    `pr_number` Int64,
    `pushed_at` DateTime('UTC'),
    `actor` String,
    `before_oid` String,
    `after_oid` String,
    `after_committed_at` DateTime('UTC')
)
ENGINE = ReplacingMergeTree()
ORDER BY (pr_number, pushed_at, after_oid);
