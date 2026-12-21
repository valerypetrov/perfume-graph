# ClickHouse GitHub Graph

Data collection pipeline for building a graph of all ClickHouse/ClickHouse
issues and PRs (mirrors the perfume-graph pattern: JSONL accumulator ->
ClickHouse -> HTTP server -> HTML UI).

Scale (measured + scraped 2026-12-09): 36,406 issues + 101,954 PRs =
138,360 items (full history 2016-06 -> 2026-12), 336 MB JSONL.

## Pipeline

1. `scrape_github.py` — resumable scraper via **GraphQL cursor pagination**
   (GitHub REST rejects `page=` beyond ~10k items with HTTP 422; GraphQL
   `after`/`endCursor` is the supported way and separates issues from PRs).
   Checkpointed `data/state.json` (cursor per stream, `orderBy CREATED_AT ASC`
   so cursors stay stable). Fetches via `gh api graphql --input -` subprocess
   — python urllib in this environment gets silently downgraded to anonymous
   (60/h) on api.github.com. Cost measured: ~2 GraphQL points per 100-node
   page; full run ~1380 pages ≈ 2800 points (< 5000/h budget), ~45 min.
   - issues stream: `repository.issues`
   - pulls stream: `repository.pullRequests(states:[OPEN,CLOSED,MERGED])`
     with `isDraft`, `mergedAt`, `closingIssuesReferences`
   - Run: `python -u scrape_github.py --outdir data > data/scrape.log 2>&1 &`
   - SIGTERM-safe; restart resumes from the saved cursor; stale cursor
     restarts the stream from the beginning.
2. `schema.sql` — ClickHouse DB `github_graph`:
   `issues`, `pull_requests` (ReplacingMergeTree by number, dedupe on
   re-import), `closes_edges` (PR -> issue/PR links from GitHub's
   `closingIssuesReferences` — authoritative; body-regex mentions were
   proven false positives and dropped).
   Note: PR `state` can be `open|closed|merged` (GraphQL keeps MERGED
   separate); issues/PRs share one number space, so closes_edges.issue_number
   may reference either table — join both.
3. `import_github.py` — loads JSONL in batches, writes `closes_edges` from
   the PR rows' `closes` field, optional `--optimize` for FINAL state.
   Run: `python import_github.py --data-dir data --optimize`

## Scope notes

- v1 collects: metadata, full body, labels, assignees, comments count,
  merged/draft state. No comments/reactions bodies (would add 500k+ API
  calls; revisit for selected subsets only).
- GitHub shares one number space between issues and PRs, so issue and PR
  numbers never collide; closes edges join across the two tables safely.

4. `graph_server.py` — stdlib ThreadingHTTPServer on 0.0.0.0:8091
   (`GH_GRAPH_HOST`/`GH_GRAPH_PORT`), data via `clickhouse client`
   subprocess against `github_graph`. Endpoints: `/api/health`,
   `/api/stats`, `/api/facets`, `/api/search` (kind/state/label/author/
   q/from/to + limit/offset), `/api/graph` (author-hub force graph data),
   `/api/closes_graph` (closing-issue chains: focus=BFS depth 1-4 from
   an item, or all components; `mindeg` k-core filter drops weak
   connections like 1 issue -> 1 PR pairs), `/api/retrigger_graph`
   (author -> PR -> CI event), `/api/timeline` (monthly created/merged/
   closed series), `/api/analytics` (top authors/labels),
   `/api/commit_ci` (daily master commits / PR push commits / force
   pushes / CI reports / restart-by-push (master-sync+empty commits) +
   top PRs sorted by retrigger comments per push), `/api/action_runs`
   (true GitHub Actions re-runs: daily runs vs re-runs split bot/human,
   top actors, top PRs lower bound, truncated-day meta).
   ClickHouse gotchas handled here: `FORMAT JSONCompact` returns
   `{"meta":[...],"data":[[...]]}`; `ORDER BY ... LIMIT` after `UNION ALL`
   binds to the LAST select only — the union is wrapped in a subquery.
5. `index.html` — single self-contained dark UI (perfume-graph pattern):
   Graph with 3 modes — Authors (author hubs), Closes chains (directed
   PR -> closed-item arrows, ⌖ neighborhood focus, weak-connection
   mindeg filter), CI retriggers (author -> PR -> retrigger/CI-report
   events) — plus ⛶ fullscreen mode; Search (facets chips + table +
   pagination), Timeline (sqrt-scale SVG bars), Analytics (stat cards +
   top authors/labels tables).
6. CI events pipeline — `tools_find_candidates.py` (search-based phrase
   enumeration, kept for cross-checks), `scrape_ci.py` (all PRs by
   default; 50 aliased `pullRequest` comment fetches per GraphQL query
   ≈ 0-1 points/batch, pagination past 100 comments, resumable
   checkpoint), `schema_ci.sql` + `import_ci.py` (`ci_events`
   ReplacingMergeTree deduped by comment url). Events: `ci_report` (bot
   'CI automatic comment start :report:' marker) and `retrigger` (human
   comments matching retest/rerun/retrigger/run-ci phrases).
   Run: `python -u scrape_ci.py > data_ci/scrape.log 2>&1 &` then
   `python import_ci.py --optimize`.
7. Actions pipeline (true CI re-runs) — `scrape_actions.py` lists
   `event=pull_request` workflow runs per day (REST `created=DAY`).
   GitHub caps the listing at 1,000 runs/query and `page=` dies past 10,
   so overflow days also pull the non-completed `status=` subsets and
   union them by run id; days still short are recorded in
   `data_actions/day_meta.jsonl` (truncated flags shown in the UI).
   Data exists only since 2026-02-16 (probed; `created` ranges cap at
   total_count 2,500 and GraphQL has no workflowRuns listing). Re-runs =
   `run_attempt > 1`; re-runs newer than `--attempts-days` (default 7)
   get their latest attempt fetched (`/actions/runs/{id}/attempts/{n}`)
   for the true re-trigger actor (`actor_source='attempt'`). Timestamps
   are true UTC (`DateTime('UTC')`, same as the ci_events fix). The
   `pull_requests[]` link exists for only ~20-50% of runs (fork-branch /
   master-sync runs often have none; check_suite + associatedPullRequests
   recovery probed, also empty) — the per-PR table is a lower bound.
   Run: `python -u scrape_actions.py --from 2026-02-16
   > data_actions/scrape.log 2>&1 &` then `python import_actions.py
   --optimize`.

## Deployment (live)

- LaunchAgent `com.gh.graph` (KeepAlive, `/opt/homebrew/bin/python3`,
  logs `~/Library/Logs/gh-graph.log`); template in `deploy/`, install:
  `cp deploy/com.gh.graph.plist ~/Library/LaunchAgents/ && launchctl
  bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gh.graph.plist`
  Restart after code changes:
  `launchctl kickstart -k gui/$(id -u)/com.gh.graph`
- Tailnet: https://mac-studio-2.taila6b7ac.ts.net:8448/
  (`tailscale serve --bg --https=8448 8091`)
- Local: http://127.0.0.1:8091/ · LAN: http://10.0.0.93:8091/
  (binds 0.0.0.0, `GH_GRAPH_HOST` to override)

## Refreshing data

`python -u scrape_github.py --outdir data` resumes from `data/state.json`
cursors (finished streams are skipped; delete the stream entry in
state.json to re-scrape it), then
`python import_github.py --data-dir data --optimize` — ReplacingMergeTree
dedupes by number, so re-import is safe.
CI events: `python -u scrape_ci.py` (resume-safe checkpoint) then
`python import_ci.py --optimize`.
Commits: `clickhouse client < schema_commits.sql`, then
`python -u scrape_commits.py` (two streams: master full DAG ~345,789
commits via REST `page=N` pagination — sha-anchor walks follow only one
lineage and miss merge-side commits; per-PR branch commits via GraphQL
50-PR batches; force pushes via GraphQL `HEAD_REF_FORCE_PUSHED_EVENT`
timeline items, since a force push drops the old commits from the PR's
commit list; `--only force` runs just that stream; state in
`data_commits/state.json`), then
`python import_commits.py --data-dir data_commits --optimize`. Master
rows get `pr_number` parsed from the merge/squash message headline.
API: `/api/commit_ci?from&to&top` — daily master commits / PR push
commits / retriggers / ci_reports + top PRs by commit count (UI: CI
analytics tab, "commits vs CI" block).
Actions (true re-runs): `python -u scrape_actions.py` (resume-safe day
checkpoint in `data_actions/state.json`) then
`python import_actions.py --optimize`.

## Hardening (passes 2-3, 2026-12)

Server: CSP `default-src 'none'` (inline-only UI), concurrency semaphore
(24 -> 503), gzip >1KB, ETag/304, `Server: GHGraph/1.0` (no Python
leak), URI >8192 -> 414, >64 params -> 400, XSS-escaped output (`esc`)
+ URL allowlist (`ghUrl`), LIKE-wildcard/quote-safe params, control-char
stripping, date/period caps with explicit `period_truncated` flags, all
event-time boundaries as UTC literals (`_in_range(..., utc=True)`).
Regression suite: 58 checks (`/tmp/regress.py` pattern) incl. injection
probes and 60-parallel burst — run after every server change.

## Next phase ideas

- label co-occurrence graph; assignee dimension
- review latency / time-to-first-CI-report (needs per-run timing joins)
- attempt-level actors for re-runs older than `--attempts-days`
  (one REST attempt fetch per run — budget-dependent)
- comment/reaction counts for selected subsets (not full bodies)