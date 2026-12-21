# github-graph — Full Code Review

- **Commit reviewed:** `9870168` (HEAD, main)
- **Date:** 2026-12-21
- **Scope:** `graph_server.py`, `index.html`, `scrape_*.py`, `import_*.py`, `refresh.sh`, `backup.sh`, `deploy/*.plist`, the `schema*.sql` files, the live server on `127.0.0.1:8091`, and the ClickHouse DB `github_graph`
- **Mode:** read-only. Nothing was modified, imported, scraped or restarted. This file is the only write.
- **Implementation status (2026-12-21):** all findings F1–F29 fixed by Hermes after this review; P1 features N1–N5 implemented (per-PR drill-down, workflow leaderboard, fix latency, backport lag, freshness badge). F22/F23/F26 partially: conclusion-subset recovery, delta pruning, PID/age lock + backup status gate. Bind 0.0.0.0 intentionally kept (user request).

---

## 1. Executive summary

The serving layer is in good shape:

- All 14 API endpoints return 200 for valid input.
- Bad `kind`/`state`/`date`/`depth`/`months`/`sort`/`type`/`table` values return 400 JSON.
- No SQL injection or XSS hole was found.
- Every Python file compiles, and the inline JS parses in JavaScriptCore.

The weak spot is the **data-freshness pipeline that HEAD just added**. Data is already **about 12 days stale**: the newest issue/PR is 2026-12-09 and the newest Actions run is 2026-12-10. The new automation would not fix that as written:

- **F1 (P0):** `com.gh.refresh` has no `PATH`. Under launchd, every `gh` and `clickhouse` subprocess fails, so the first scheduled run (04:30) fails completely.
- **F2–F5 (P1):** even with PATH fixed, `refresh.sh` would:
  - never re-scan CI comments on any existing PR (all 3,625 open PRs are excluded);
  - never refresh `pr_commits` or `pr_force_pushes`;
  - permanently freeze partial Actions days and miss later re-runs;
  - append a full ~345 MB copy of issues/PRs to the JSONL every day.
- **F6 (P1):** the backport tracker misses **74% of backport PRs** (12,382 of 16,793) because modern PR bodies use URL links.
- **F7 (P1):** the UTC migration is incomplete. The ClickHouse server timezone is `Europe/Moscow`, so:
  - issue/PR times are shown and bucketed at UTC+3;
  - commit-table times are stored 3 hours early;
  - `/api/health` and the `ci_events` CSV export are off by 3 hours.

There are 29 findings in total: **1 × P0, 7 × P1, 21 × P2**.

---

## 2. Validation results

### 2.1 Compile and syntax

| Check | Result |
|---|---|
| `compile()` of all 11 `.py` files (Python 3.15.2) | **all OK** |
| `index.html` inline `<script>` (51,196 bytes) parsed with JavaScriptCore (`osascript -l JavaScript`, `new Function(src)`) | **JS PARSE OK** |
| Manual inspection of `index.html` | No broken references. All `$("#id")` targets exist. The `api()` error path surfaces JSON `error`. |

### 2.2 Endpoint probes (live server, port 8091)

**Valid parameters: all 200.**

| Endpoint (sample) | Code | Time | Size |
|---|---|---|---|
| `/` | 200 | 3 ms | 70,830 B |
| `/api/health` | 200 | 47 ms | 228 B |
| `/api/stats` (+ `from`/`to`) | 200 | 230–270 ms | ~400 B |
| `/api/facets` (+ `kind=pr&state=merged`) | 200 | 100–210 ms | 2.4 KB |
| `/api/search?q=parallel` / `?q=%2380000` / merged ASC sort | 200 | 0.1–0.47 s | — |
| `/api/graph?from=2026-11-21` | 200 | 150 ms | 210 KB |
| `/api/closes_graph` (default / focus / `mindeg=2&kind=issue`) | 200 | 0.18–0.48 s | up to 461 KB |
| `/api/retrigger_graph` (+ `type`/`from`/`to`) | 200 | 105 ms | ~300 KB |
| `/api/retrigger_analytics` | 200 | 80 ms | 14 KB |
| `/api/commit_ci` (+ `include_backports`, 10-year period) | 200 | 0.43–0.56 s | up to 493 KB |
| `/api/timeline` (+ `months=12&kind=pr`) | 200 | 94–188 ms | — |
| `/api/analytics` | 200 | 105 ms | 5.5 KB |
| `/api/insights` | 200 | 660 ms | 10.6 KB |
| `/api/action_runs` (+ full window) | 200 | 270 ms | up to 38 KB |
| `/api/export?table=closes_edges` / `ci_events&from&to` | 200 | 50 ms | streamed |
| `/api/nope` | 404 | — | — |

**Bad parameters:**

| Probe | Expected | Got |
|---|---|---|
| `kind=foo`, `state=bogus`, `kind=issue&state=merged`, `from=2024-13-01`, `sort=title`, `sortdir=up`, `depth=9`, `mindeg=11`, `focus=foo:1`, `months=0`, `months=999`, `type=x`, `table=x`, export `from=bad`, `closes_edges&from=…`, insights/commit_ci/action_runs bad dates | 400 | **400 JSON** ✅ |
| `depth=²`, `months=²`, `limit=²`, `max_items=²`, `top=²` (Unicode superscript digit) | 400 | **500** ❌ (F11) |
| `/api/export?table=ci_events&pr_number=٣` (Arabic-Indic digit) | 400 | **200, empty body** ❌ (F11/F14) |
| `/api/search?from=20240101`, `from=2024-W01-1`, `/api/stats?from=20250101&to=20251231` | 400 or applied | **200, filter silently ignored** ❌ (F12) |

Server log (`~/Library/Logs/gh-graph.log`):

- 19 historical `500 on …` lines. Most are `UNKNOWN_DATABASE`, from the window when the DB was missing or being restored.
- The 5 new ones come from my Unicode-digit probes.

### 2.3 Data sanity (ClickHouse, read-only)

| Table | Rows (raw = FINAL) | Max timestamp (column's own timezone) | Status |
|---|---|---|---|
| issues | 36,406 | created 2026-12-09 21:35 **(Moscow)** | stale, 12 d |
| pull_requests | 101,954 | created 2026-12-09 22:17 **(Moscow)** | stale, 12 d |
| closes_edges | 14,753 | — | OK |
| ci_events | 52,451 | 2026-12-09 19:18 UTC | stale, 12 d |
| commits | 345,795 | 2026-12-09 20:28 (UTC wall) | stale, 12 d |
| pr_commits | 558,040 | 2026-12-10 03:19 | stale; **never refreshed by refresh.sh** (F3) |
| pr_force_pushes | 47,596 | 2026-12-10 01:35 | stale; **never refreshed** (F3) |
| action_runs | 143,858 | 2026-12-10 20:53 UTC | stale; last day partial (F4) |

- **No duplicates:** raw count equals FINAL count for every table.
- **PR states:** merged 83,407 · closed-unmerged 14,922 · open 3,625.
  - Merge rate is **84.8%** of concluded PRs.
  - 0 merged PRs lack `merged_at`, and 0 non-merged PRs have one. Consistent.
- **Drafts:** `draft=1` on 2,606 PRs, but 2,226 of those are not open (F28).
- **Issue states:** closed/completed 27,603 · open 7,369 (+128 reopened) · not_planned 1,026 · duplicate 280.
- **Freshness monitoring:** `/api/health` returns `ok:true` even though everything is about 12 days old (F8). It also shows `ci_events` as 22:18:57 when the real value is 19:18:57 UTC (F7).
- **LaunchAgents:** installed plists are identical to `deploy/`.
  - `com.gh.refresh` and `com.gh.backup` have never run (status `-`, exit 0).
  - `com.gh.graph` is running (PID 67503).
  - One backup exists: `clickhouse-backups/github_graph_2026-12-21_1104` (171 MB, taken manually today).

### 2.4 Pipeline resume and state review (summary; details in Findings)

| Pipeline | Resume | Dedup key | UTC | Main problems |
|---|---|---|---|---|
| scrape_github → import_github | cursor per stream, atomic state | `number` (RMT on `scraped_at`) | ISO `Z` parsed correctly; displayed in Moscow time | F5, F21, F23 |
| scrape_ci → import_ci | batch index; non-atomic state | `cityHash64(url)` | UTC ✅ | F2, F20 |
| scrape_commits → import_commits | page / batch index; non-atomic state | `oid`, `(pr, oid)`, `(pr, pushed_at, after)` | `Z` stripped → parsed as Moscow time (−3 h) | F3, F7, F20 |
| scrape_actions → import_actions | set of done days; non-atomic state | `(run_id, pr_number)` | UTC ✅ | F4, F22 |

---

## 3. Findings

### 3.1 Table

| ID | Sev | File:line | Title |
|---|---|---|---|
| F1 | **P0** | deploy/com.gh.refresh.plist:4-27, refresh.sh:4-6 | Refresh LaunchAgent has no PATH, so `gh` and `clickhouse` are not found |
| F2 | **P1** | refresh.sh:35-37, scrape_ci.py:174-175 | CI step only scans PRs above the max PR with events, so existing PRs are never re-scanned |
| F3 | **P1** | refresh.sh:40-50, scrape_commits.py:240-242 | `pr_commits` and `pr_force_pushes` are never refreshed |
| F4 | **P1** | scrape_actions.py:131,148-191 | Partial current day is marked done; later re-runs on done days are never captured |
| F5 | **P1** | refresh.sh:20-32, scrape_github.py:212, import_github.py:47-66 | Daily full re-walk appends a full copy (~345 MB) to the JSONL every day |
| F6 | **P1** | graph_server.py:577-584 | Backport tracker regex misses 74% of backports; `coalesce(extract())` fallback is dead |
| F7 | **P1** | schema.sql:15-17, schema_commits.sql, scrape_commits.py:173,288,393, graph_server.py:1127-1134,1035-1037 | UTC migration incomplete: Moscow display, −3 h commit instants, health/export skew |
| F8 | **P1** | graph_server.py:1125-1141 | `/api/health` reports `ok:true` on 12-day-old data (no staleness gate) |
| F9 | P2 | graph_server.py:515-516 | `/api/insights` ignores the bots toggle (`b` is computed but unused) |
| F10 | P2 | graph_server.py:562 | Bus factor filter `state != 'draft'` is a no-op |
| F11 | P2 | graph_server.py:105-110,262,277,280,1040 | `str.isdigit()` accepts Unicode digits → 500, or broken export SQL |
| F12 | P2 | graph_server.py:241-247 vs 189-194, 292 | Validator accepts dates that query builders then ignore; single-bound stats ignored |
| F13 | P2 | graph_server.py:867-870, index.html:505-514,414-417 | Retrigger-graph PR nodes have no `name`/`item_kind`: blank titles, open PRs drawn green |
| F14 | P2 | graph_server.py:1046-1071 | Export sends 200 before the query runs; errors give an empty/truncated CSV; no timeout or kill |
| F15 | P2 | graph_server.py:1076-1078 | 400/500/503 and health responses are sent `Cache-Control: public, max-age=30` |
| F16 | P2 | graph_server.py:1000,1391 | `request_queue_size` is set on the Handler, so it has no effect (backlog stays 5) |
| F17 | P2 | graph_server.py:1274 | `capped` (250-commit cap) is computed from the period count, not the PR's total |
| F18 | P2 | graph_server.py:794-806 | Focus BFS is truncated by arbitrary set order and can drop the focus node |
| F19 | P2 | graph_server.py:455-456 | Timeline window starts mid-month, so the first bucket is partial and unmarked |
| F20 | P2 | scrape_ci.py:219-221, scrape_commits.py:297-299,403-405, 136-138 | Scrapers exit 0 on batch failure; non-atomic state writes |
| F21 | P2 | scrape_github.py:200-211 | Any transient error mid-walk moves the whole JSONL to `.stale` and restarts |
| F22 | P2 | scrape_actions.py:33-34,90-102 | Truncation recovery can't recover completed runs beyond 1,000/day |
| F23 | P2 | import_github.py:69-94, schema.sql (closes_edges) | Removed closing links and deleted issues are never pruned |
| F24 | P2 | index.html:1130,1081-1083,393 | Deep-link label filter isn't shown in the select; Apply silently drops it |
| F25 | P2 | index.html:928 | `loadInsights` swallows errors and leaves stale tables |
| F26 | P2 | refresh.sh:10-14, backup.sh:15-21 | Stale lock blocks refresh forever (exit 0); retention counts failed backups; no alerting |
| F27 | P2 | graph_server.py:596-609 | "Bugs closed without a PR" counts not_planned/duplicate closures |
| F28 | P2 | graph_server.py:313-314, index.html:849 | "draft PRs" card counts all-time drafts (2,606), not open drafts (380) |
| F29 | P2 | index.html:506, graph_server.py:830-852 | Retrigger mode sends kind/state/label/q, which are shown but ignored (or 400) |

### 3.2 Details

#### F1 (P0): Refresh LaunchAgent cannot find `gh` or `clickhouse`

**Problem**

- `com.gh.refresh.plist` has no `EnvironmentVariables`.
- launchd gives agents `PATH=/usr/bin:/bin:/usr/sbin:/sbin`.
- `refresh.sh` doesn't set PATH. It only pins `$PY`.
- Every scraper and importer runs `subprocess.run(["gh", …])` or `["clickhouse", "client", …]` by bare name. Examples:
  - scrape_github.py:93
  - import_github.py:24
  - scrape_ci.py:62,91
  - import_*.py
- Both binaries live in `/opt/homebrew/bin` (`which gh clickhouse`).
- Under launchd, each step therefore raises `FileNotFoundError` and nothing refreshes.

**Evidence**

- The deployed `com.gh.graph.plist:13-16` *does* set PATH. That is why the server works.
- `diff` shows the installed plists are identical to `deploy/`.

**Fix (either one)**

- Add `export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin` at the top of `refresh.sh`.
- Or add the same `EnvironmentVariables` block to `com.gh.refresh.plist`.

Then test with `launchctl kickstart -k gui/$UID/com.gh.refresh`.

#### F2 (P1): CI comments on existing PRs are never re-collected

**Problem**

`refresh.sh:35` sets `MINNUM = max(pr in events.jsonl)` and runs `scrape_ci.py --min-number $MINNUM`, so only PRs with a number above MINNUM are scraped. Consequences:

- New `:report:` comments and retrigger comments on any older PR are never collected. That includes every open PR.
- Once any new PR gets an event, MINNUM jumps past every newer PR that had no comments yet.

**Evidence**

- All **3,625 open PRs** have a number ≤ `max(ci_events.pr_number)`, so none of them would ever be re-scanned.
- CI reports land throughout a PR's life, so `/api/commit_ci` `ci_reports` and `/api/retrigger_graph` would decay toward zero for recent days.

**Fix**

Re-scan PRs whose `updated_at >= last_refresh - 1d`, using `github_graph.pull_requests` after step 1. As a simpler alternative, re-scan all open PRs plus PRs closed in the last 14 days. Dedup by `url` already makes re-scans safe.

#### F3 (P1): `pr_commits` and `pr_force_pushes` are never refreshed

**Problem**

- `refresh.sh` step 3 runs only `scrape_commits.py --only master`.
- The `pr` and `force` streams have `finished: true` in `data_commits/state.json`, so they would skip anyway.
- `/api/retrigger_analytics` and `/api/commit_ci` (default: last 90 days) read exactly these tables.

**Evidence**

- `max(pr_commits.committed_at) = 2026-12-10 03:19`.
- `max(pr_force_pushes.pushed_at) = 2026-12-10 01:35`.

**Fix**

Add a `--prs-updated-since` mode that rebuilds the PR list from `pull_requests WHERE updated_at >= watermark`. Re-run the `pr` and `force` streams for that list, appending to their JSONL files. Dedup keys already handle overlap.

#### F4 (P1): Actions days are frozen when first scraped

**Problem**

- `--to` defaults to `date.today()`, and every fetched day goes into `state.done`, including today's partial UTC day.
- A done day is never revisited, so two kinds of data are lost:
  - runs created later that day;
  - `run_attempt` increments from re-runs that happen hours or days later.

**Evidence**

- `day_meta.jsonl` last line: `2026-12-10` has 803 runs (scraped 12:57 PST) versus about 1,000–1,100 on comparable weekdays.
- The re-run share drops at the scrape edge:

  | Period | Re-run share |
  |---|---|
  | Sep 1 – Nov 19 baseline | 31.4% |
  | 2026-12-09 | 21.3% |
  | 2026-12-10 | 23.0% |

**Fix**

- Never mark a day done unless `day <= today_utc - K` (K ≈ 7).
- On each refresh, re-fetch the last K days. ReplacingMergeTree on `(run_id, pr_number)` with `scraped_at` keeps the newest `run_attempt`.
- Use `datetime.utcnow().date()`, not the local `date.today()`.

#### F5 (P1): Daily full re-walk with unbounded JSONL growth

**Problem**

- `refresh.sh:20-30` resets `cursor`/`done` and re-runs the ASC full walk.
- `scrape_github.py:212` opens `issues.jsonl` and `pulls.jsonl` in **append** mode.
- Every day therefore adds another complete copy: ~162 MB + 183 MB ≈ **+345 MB/day**, about 10 GB/month.
- `import_github.py` re-reads the whole growing file every day.
- Each walk costs about 45 min and 2,800 GraphQL points (README).
- Data stays correct, because RMT keeps the last-inserted copy, but disk use and import time grow linearly.

**Fix**

- Switch to `orderBy:{field:UPDATED_AT,direction:DESC}` and stop when `updatedAt < watermark`.
- Write each run to `data/delta-YYYYMMDD.jsonl` and import only the delta.
- Store the watermark in `state.json`.

#### F6 (P1): Backport tracker misses most backports

**Problem**

The tracker (`graph_server.py:580-581`) uses:

```sql
coalesce(extract(body, 'Original pull-request #([0-9]+)'), extract(title, '#([0-9]+)$'))
```

- Current backport bodies say `Original pull-request https://github.com/ClickHouse/ClickHouse/pull/138702`, which this regex doesn't match.
- ClickHouse `extract()` returns `''` on no match, not NULL. `coalesce` therefore never falls through to the title regex.
- The title regex is anchored at `$`, but titles look like `Backport #138702 to 26.11: …`, so it fails too.

**Evidence**

| Measure | Count |
|---|---|
| Backport PRs (base not `backport/%`) | 16,793 |
| With empty `orig` (dropped by `WHERE orig != ''`) | **12,382** |
| Rows the title fallback would rescue if it worked | 48 |
| Matched by an improved regex `Original pull-request (?:#\|https://github.com/ClickHouse/ClickHouse/pull/)([0-9]+)` | **16,608** |

The "original PR" table therefore shows only old-format backports, and the newest ones are missing.

**Fix**

- Use the improved regex above.
- Write the fallback as `if(x != '', x, extract(title, '^(?:Backport|Cherry pick) #([0-9]+)'))`, or use `nullIf(x, '')`.

#### F7 (P1): Incomplete UTC migration (server timezone is `Europe/Moscow`)

**Problem**

`SELECT timezone()` returns `Europe/Moscow`, and the host is PST. Columns without an explicit timezone behave differently depending on how they were loaded:

- **issues / pull_requests:** the ISO `…Z` strings were parsed correctly (true instants). Everything is *rendered and bucketed* in Moscow time (UTC+3):
  - issue #7: GitHub says `2016-06-15T16:30:57Z`; the DB and API show `2016-06-15 19:30:57`;
  - `/api/stats.last` and the search "created" column;
  - `toYYYYMM` buckets and `from`/`to` day bounds.
- **commits / pr_commits / pr_force_pushes:** the scrapers strip `Z` (scrape_commits.py:173,288,393), so ClickHouse parsed UTC wall time as Moscow time. The stored instants are 3 hours early, while display matches UTC wall time. Comparisons with `now()` or with UTC tables are 3 hours off.
- **ci_events / action_runs:** correct (`DateTime('UTC')`).

**Evidence of mixed results**

- `/api/health` puts `pull_requests` (Moscow) and `ci_events` (UTC) in one UNION ALL. The supertype takes the Moscow timezone, so health shows `ci_events 2026-12-09 22:18:57` while the real value is `19:18:57 UTC`. `action_runs` is shifted the same way.
- `/api/export?table=ci_events&from=2026-12-01&to=2026-12-01` uses `toDateTime('2026-12-01')` in server time. It returns **313 rows versus 284** for the true UTC day.

**Fix**

1. Run `ALTER TABLE issues/pull_requests MODIFY COLUMN created_at DateTime('UTC')` (and the same for the other DateTime columns). This is metadata-only; the instants are already right.
2. For the commit tables, reinterpret: `toDateTime(toString(col), 'UTC')` into new columns or a rebuilt table, and stop stripping `Z`.
3. Use the `utc=True` bounds in `build_where` and export.

This also removes the dependence on the server's timezone config.

#### F8 (P1): Health has no staleness signal

**Problem**

`/api/health` returns `{"ok": true}` whenever ClickHouse answers. The `refresh.sh` "health gate" just prints it (`|| true`).

**Evidence**

Today it reports ok with 12-day-old data.

**Fix**

- Add a `stale` flag per table, e.g. when `max(created_at) < now() - 48h` (24 h for PRs).
- Return a top-level `ok: false` (or 503 with `?strict=1`) when stale.
- Have `refresh.sh` fail the run when it's stale after import.
- Also return the timestamps as UTC strings (see F7).

#### F9 (P2): Insights ignore the bots toggle

**Problem**

`b` is computed at `graph_server.py:515` and never used. The docstring says insights honour `bots`.

**Evidence**

The md5 of `/api/insights?bots=0` equals that of `?bots=1`. Bot-authored PRs (backports by `robot-*`) stay in merge latency, ageing and bus factor.

**Fix**

Add `AND %s` with `b` to the ageing, latency and bus-factor WHEREs.

#### F10 (P2): Bus factor `state != 'draft'` is a no-op

**Problem**

PR `state` only takes the values merged, open and closed (verified). Draft status is stored in the `draft` UInt8 column, so this filter excludes nothing.

**Fix**

Use `draft = 0`.

#### F11 (P2): Unicode digits pass `isdigit()`

**Problem**

- `"²".isdigit()` is True, but `int("²")` raises ValueError.
- `"٣".isdigit()` is True and `int` accepts it, but ClickHouse rejects it in SQL.

**Evidence**

- `depth`, `months`, `limit`, `max_items` and `top` set to `²` all return **500** (logged as `ValueError`).
- Export with `pr_number=٣` returns **200 with an empty body**, because the ClickHouse syntax error is swallowed (F14).

**Fix**

Use `re.fullmatch(r"[0-9]{1,10}", v)` in `_dig`, `validate_params` and export.

#### F12 (P2): Accepted dates that are silently ignored

**Problem**

- `validate_params` uses `date.fromisoformat`. On Python 3.11+ that accepts `20240101`, `2024-W01-1`, and so on.
- `build_where`, `q_stats`, `q_insights` and the rest require `_DATE_RE` (`YYYY-MM-DD`).
- Such values therefore pass validation and then drop the filter.
- `q_stats` also needs *both* `from` and `to`; a single bound silently gives all-time numbers.

**Evidence**

`/api/search?from=20240101` returns 200 with the newest items (PR 139552). `/api/stats?from=20250101&to=20251231` returns all-time totals with `period: null`.

**Fix**

In `validate_params`, require `_DATE_RE.match(v)` *and* `fromisoformat`. In `q_stats`, support open-ended ranges.

#### F13 (P2): Retrigger graph PR nodes render wrong

**Problem**

`q_retrigger_graph` emits PR nodes with `title` but without `name` or `item_kind`. Verified keys: `author, created, id, kind, number, state, title`. Unlike `loadCloses`, `loadRetrigger` doesn't map them. As a result:

- the tooltip and detail panel show `#123 ` with an empty title;
- `nodeColor` uses `n.item_kind==="pr"`, so **open PRs are drawn green ("issue open")** instead of blue.

**Fix**

In `loadRetrigger`, use `Object.assign(n, {name: n.title ?? n.name, item_kind: n.kind === "pr" ? "pr" : undefined, …})`, or emit those fields from the server.

#### F14 (P2): Export error handling

**Problems**

- `send_response(200)` and headers go out before the ClickHouse process starts, and `stderr` goes to DEVNULL. Any query error therefore produces a 200 with an empty or truncated CSV (see F11).
- The export has no timeout and holds a `_BUSY` slot for as long as it runs.
- On client disconnect, `p` is never killed or waited on. Refcount GC closes the pipe, but the child is reaped late.
- The export menu and whitelist omit `pr_force_pushes` and `action_runs`.
- `pr_number` is ignored for `closes_edges`, even though that table has the column.

**Fix**

- Run a cheap `EXPLAIN`/`LIMIT 0` first, or read the first chunk before sending headers.
- Wrap the stream in `try/finally: p.kill(); p.wait()`.
- Add a timeout (e.g. `--max_execution_time`).
- Add the two missing tables.

#### F15 (P2): Error responses are cacheable

**Problem**

`_send` sets `Cache-Control: public, max-age=30` for every code (verified on the 400 response headers). It does the same for `/api/health`. A transient 503 "busy" or 500 can therefore be cached by the browser or a proxy (tailscale serve) for 30 s, and health checks can read stale results.

**Fix**

Use `no-store` when `code != 200` and for `/api/health`.

#### F16 (P2): Listen backlog not applied

**Problem**

`request_queue_size = 128` is set on `Handler` (line 1000). `socketserver` reads it from the *server* (`TCPServer.request_queue_size`, default 5).

**Fix**

Subclass `ThreadingHTTPServer` with `request_queue_size = 128`.

#### F17 (P2): `capped` flag uses the period count

**Problem**

`"capped": c >= 250` uses commits *inside the period*. GitHub's cap is per PR across all time.

**Evidence**

- 207 PRs sit exactly at 250 commits (`max = 250`).
- 57 of them have commits in the current 90-day window.
- Only 1 of the top 100 rows is flagged.

**Fix**

Look up `count()` per PR across all time for the candidate list and flag `>= 250`.

#### F18 (P2): Focus BFS truncation

**Problem**

`nodes = list(seen)[:limit]` slices a Python **set**, so the order is arbitrary. The BFS also only checks `limit` after a whole layer.

**Evidence**

`/api/closes_graph?focus=pr:62457&depth=4&limit=15` returns 15 nodes, **focus absent, 0 edges** (3 of 3 runs). The UI uses `limit=1200`, so this is rare today but reachable for large components.

**Fix**

Keep an ordered list in BFS order, always include `focus`, and stop as soon as `len == limit`.

#### F19 (P2): Partial first timeline month

**Problem**

The window is `col >= subtractMonths(today(), N)`.

**Evidence**

`months=1` returns `["202611","202612"]`, and November only counts from the 21st. The UI marks only the *last* month as partial.

**Fix**

Use `toStartOfMonth(subtractMonths(today(), N-1))`.

#### F20 (P2): Silent scraper failures and non-atomic state

**Problems**

- `scrape_ci` and `scrape_commits` (both `pr` and `force` streams) `break` on a batch exception, log "FINISHED"/"EXIT", and exit **0**. The `run` wrapper in `refresh.sh` therefore never records the failure.
- `save_state` in scrape_commits.py:136, scrape_ci.py:224 and scrape_actions.py:186 writes in place. A crash mid-write corrupts the JSON, and the next start fails in `json.load`. scrape_github does this correctly with tmp + `os.replace`.

**Fix**

- `sys.exit(1)` when the loop ended because of an exception.
- Use the tmp + `os.replace` pattern everywhere.

#### F21 (P2): Transient error treated as a stale cursor

**Problem**

`connection()` raises `RuntimeError("gave up …")` after 6 network or 5xx retries. `run_stream` treats *any* RuntimeError as a cursor problem: it renames the whole JSONL to `.stale`, overwriting any previous `.stale`, and restarts from page 1.

In refresh mode (F5) that file holds the only full dump. Two failures in one run lose it from disk. The DB still has the rows.

**Fix**

- Raise a distinct `CursorError` only for GraphQL errors about the cursor.
- For other failures, save state and exit non-zero.

#### F22 (P2): Actions truncation not fully recoverable

**Problem**

When a day has more than 1,000 runs, the scraper unions the *non-completed* status subsets. Completed runs beyond 1,000 stay lost.

**Evidence**

8 truncated days with 741 missing runs, and it is getting worse: 2026-12-07 (−66), 12-08 (−96) and 12-09 (−154) were all truncated.

**Fix**

Split the day into time ranges (`created=2026-12-09T00:00:00Z..2026-12-09T11:59:59Z` and so on) until each range is under 1,000. Alternatively, also query `status=success`, `failure` and `skipped`.

#### F23 (P2): No pruning of removed links or items

**Problem**

- `closes_edges` is RMT keyed on `(pr_number, issue_number)` and every import appends. If a PR's closing reference is removed, the edge stays forever.
- Deleted or transferred issues and PRs also stay forever.

**Fix**

On import, compute the edge set from the latest row per PR. Either delete edges for PRs present in the delta (`ALTER … DELETE WHERE pr_number IN (…)`) or add an `is_deleted` version column.

#### F24 (P2): Deep-link label filter not shown

**Problem**

`readHash` sets `state.label` but not `#labelSel.value`, and `loadFacets` preserves `sel.value`, which is empty. The select shows "all labels" while the filter is active, and clicking **Apply** reads the empty select and drops the label.

**Fix**

Set `$("#labelSel").value = state.label` after the facets load, and make `loadFacets` use `state.label` as `cur`.

#### F25 (P2): Insights errors are swallowed

**Problem**

`catch(e){ $("#cmpStatus").textContent = ""; }`. A failed `/api/insights` leaves the previous tables in place with no message.

**Fix**

Show `"insights error: " + e.message`.

#### F26 (P2): Ops robustness

**Problems**

- `refresh.sh` uses a `mkdir` lock with no PID or age check. A SIGKILLed run leaves `/tmp/gh-refresh.lock`, and every later run logs "already running, skip" and **exits 0** until the next reboot.
- `backup.sh` retention keeps the last 4 directories by name, including failed or partial `BACKUP` directories, so good backups can be pruned.
- Neither script alerts on failure.

**Fix**

- Write a PID into the lock, and break it if the PID is dead or the lock is older than 12 h.
- Check that `system.backups` status is `BACKUP_CREATED` before pruning.
- Send a notification on non-zero exit, e.g. `osascript display notification` or a webhook.

#### F27 (P2): Orphan-bug metric overcounts

**Problem**

"Bugs closed without a PR" (2,882) includes `not_planned` (196) and `duplicate` (55) closures. Those are not orphans.

**Fix**

Add `state_reason = 'completed'`.

#### F28 (P2): "draft PRs" card is misleading

**Problem**

The card counts `draft=1` across all states: 2,606, of which 2,226 are closed or merged. Open drafts number 380.

**Fix**

Use `countIf(draft=1 AND state='open')`, or relabel the card.

#### F29 (P2): Retrigger mode ignores most filters

**Problem**

The filter bar still shows kind/state chips, the label select and text search. `filt()` sends them, but `q_retrigger_graph` uses only `author`, `from`, `to` and `type`. Also, `kind=issue&state=merged` returns a 400 in this mode.

**Fix**

Hide or disable the irrelevant controls in `updateModeUI()` when `mode === "retrigger"`.

---

## 4. Security and ops notes

- **SQL injection: none found.**
  - Enumerations (`kind`/`state`/`type`/`sort`/`table`) are whitelisted.
  - Dates are regex-gated.
  - `focus` is regex-gated.
  - Numerics go through `_dig`. Fix the Unicode case (F11).
  - Free text goes through `_qesc`, which escapes `\` and `'` and strips control characters.
  - Bot patterns strip `%` and `_` before LIKE.
  - Export uses a static column whitelist.
- **XSS: none exploitable.**
  - `esc()` wraps every user- or GitHub-sourced string (titles, labels, authors, branches, phrases).
  - `ghUrl()` restricts hrefs to `https://github.com/`.
  - A few DB enumerations are concatenated unescaped: the search row `st` badge text, `n.state`/`ik` in `showDetail` and `hoverTip`, and `String(created)`. These are server-controlled values, but escaping them is cheap defence in depth.
  - The CSP is strict (`default-src 'none'`). `'unsafe-inline'` is required by the single-file design.
- **Exposure:**
  - The server binds `0.0.0.0` (the plist doesn't set `GH_GRAPH_HOST`), so it is reachable from any LAN the Mac joins, with no auth.
  - `/api/export` streams entire tables, and `/api/commit_ci` accepts 10-year windows at 24 concurrent requests.
  - tailscale serve proxies to localhost, so set `GH_GRAPH_HOST=127.0.0.1` in `com.gh.graph.plist`.
- **Secrets hygiene (outside this repo):** the workspace `git status` shows an untracked `../fragrantica-base/mac-studio-2.taila6b7ac.ts.net.key` (a TLS private key). Add it to `.gitignore` so it never gets committed.
- **Backups:**
  - Native `BACKUP` to the same disk (`workspace/clickhouse-backups`); one exists, 171 MB.
  - The raw JSONL (~630 MB, the only way to rebuild without re-scraping) isn't backed up.
  - There is no off-machine copy.
  - Restore requires the same database name (documented).
- **Scheduling:**
  - Backup runs Sunday 03:00 and refresh daily at 04:30.
  - With F5, refresh can take an hour or more. Fine today, but the two will overlap if the backup ever runs long.
  - Add `ProcessType=Background` / `LowPriorityIO` to the refresh plist.
- **Interpreters:**
  - The graph runs on `/opt/homebrew/bin/python3`.
  - Refresh runs on `/Users/valerypetrov/workspace/.venv/bin/python` (present).
  - Backup calls bare `python3`, which resolves to `/usr/bin/python3` (the CLT stub) under launchd. Pin `/opt/homebrew/bin/python3`.

---

## 5. New features

| # | Feature | Benefit | Files likely touched | Effort | Risk | Priority |
|---|---|---|---|---|---|---|
| N1 | **Per-PR CI drill-down** (`/api/pr?number=N` + side panel) | One timeline per PR: commits (`pr_commits`), force pushes, `ci_events` reports and retriggers, `action_runs` attempts, closing links. Answers "why did this PR need 9 CI runs?" | graph_server.py (new `q_pr`), index.html (detail panel; link from every PR table) | M | Low | **P1** |
| N2 | **Flaky-workflow leaderboard** | `action_runs` grouped by `workflow` and week: re-run rate, attempt-2 success after an attempt-1 failure (`conclusion`), top PRs per workflow. Shows which workflows burn CI | graph_server.py (`q_workflows`), index.html (CI analytics card) | S | Low | **P1** |
| N3 | **Issue → fix latency** | `closes_edges` ⋈ `issues.created_at` ⋈ `pull_requests.merged_at`: time-to-fix distribution by label and month, with p50/p90 trend | graph_server.py (extend `q_insights`), index.html (Analytics) | S | Low | **P1** |
| N4 | **Backport lag & pending-backport alerts** (after F6) | For each original PR: merged_at → backport merged_at per release branch; list backports pending longer than N days per branch | graph_server.py (`q_insights` backport section), index.html | S | Low | **P1** |
| N5 | **Data-freshness panel and refresh history** | Per-table freshness, stale badges in the nav bar, and the last refresh/backup result (parsed from logs or a `refresh_runs` table written by refresh.sh) | graph_server.py (`/api/health` extension), refresh.sh, index.html (nav badge) | S | Low | **P1** |
| N6 | **Retrigger-proxy calibration** | Join `ci_events` retrigger comments to `action_runs` attempts on the same PR within ±30 min. Precision and recall per regex phrase (`retest`/`rerun`/…), turning the "proxy" warning into a measured number | graph_server.py, index.html (CI analytics note), optional scrape_ci phrase tuning | M | Med (attribution heuristics) | P2 |
| N7 | **Queue / start latency** | `action_runs.started_at - created_at` by workflow and hour of day: CI runner saturation and the best time to push | graph_server.py (`q_action_runs` extension), index.html | S | Low | P2 |
| N8 | **Contributor cohorts** | First-PR month cohorts: retention at 3/6/12 months, newcomer time-to-first-merge, merge rate by cohort (`pull_requests.author`/`created_at`/`merged_at`) | graph_server.py (`q_cohorts`), index.html (Analytics) | M | Low | P2 |
| N9 | **Co-authorship graph mode** | Graph mode 4: edges between `pr_commits.author_login` and the PR author when they differ (pairing and takeover patterns); reuses the canvas engine | graph_server.py (`q_coauthor_graph`), index.html (MODES) | M | Med (graph size) | P2 |
| N10 | **"Export current view" and missing tables** | CSV of the current search or analytics result with filters applied; add `action_runs` and `pr_force_pushes` to `/api/export` | graph_server.py (`_export`, `EXPORT_TABLES`), index.html (CSV menu) | S | Low | P2 |
| N11 | **Weekly digest** | refresh.sh step 6 writes a Markdown digest (new stale PRs, bus-factor shifts, re-run spikes, new orphan bugs), optionally to a webhook | new `digest.py`, refresh.sh | M | Low | P3 |
| N12 | **Label trends in Timeline** | Toggle to stack the top-N labels per month (issues and PRs) instead of the 4 fixed series | graph_server.py (`q_timeline` `by=label`), index.html | S | Low | P3 |

---

## 6. Recommended implementation order

1. **F1:** add PATH to refresh (5-minute fix). Then `launchctl kickstart` once and watch `gh-refresh.log`.
2. **F8:** add a staleness flag to health, so the remaining refresh fixes can be verified automatically.
3. **F5, F2, F3, F4:** make the refresh truly incremental:
   - updated-since watermark for issues/PRs;
   - delta files;
   - CI re-scan of recently updated PRs;
   - `pr`/`force` streams for recently updated PRs;
   - rolling 7-day Actions re-scan.

   Also apply **F20** (non-zero exits, atomic state) and **F21** at the same time, since they touch the same scripts.
4. **F7:** UTC migration of the remaining DateTime columns. Do it before more data accumulates, and take a backup first.
5. **F6, then N4:** fix the backport regex, then build backport lag on top of it.
6. **Quick server hardening** (one small PR): F11, F12, F15, F16, F14, F9, F10, F17, F18, F19, F27, F28.
7. **UI fixes:** F13, F24, F25, F29.
8. **Ops:** F22, F23, F26, and bind `127.0.0.1`, back up the JSONL, pin backup's python.
9. **Features**, in order: N5 → N1 → N2 → N3 → N7 → N6 → N10 → N8 → N9 → N12 → N11.
