#!/usr/bin/env python3
"""HTTP server for the ClickHouse GitHub graph (issues/PRs of ClickHouse/ClickHouse).

Stdlib only. Data: ClickHouse DB `github_graph` via `clickhouse client`
subprocess. Single self-contained UI served at / (index.html next to this
file). Binds 0.0.0.0 by default (GH_GRAPH_HOST to override); tailscale
serve proxies the 8091 backend for tailnet access.

Endpoints (all GET, JSON unless noted):
  /api/health     {"ok":true}
  /api/stats      totals and breakdowns
  /api/facets     top labels/authors for filter chips
  /api/search     item search with filters + pagination
  /api/graph      author-hub graph for the canvas view
  /api/timeline   monthly created/merged/closed series
  /api/analytics  top authors/labels tables + resolution stats
  /api/export     CSV download of any table (?table=issues|pull_requests|
                  closes_edges|ci_events|commits|pr_commits, optional
                  from/to/pr_number filters)
"""
import datetime
import gzip
import hashlib
import json
import os
import re
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB = "github_graph"
HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("GH_GRAPH_PORT", "8091"))

SEARCH_COLS = ["kind", "number", "title", "state", "author", "created_at",
               "closed_at", "merged_at", "labels", "comments", "url"]

# Per-table SELECT over the shared column list; WHERE is injected.
_UNION_TPL = {
    "issues": ("SELECT 'issue' AS kind, number, title, state, author, "
               "created_at, closed_at, "
               "CAST(NULL, 'Nullable(DateTime)') AS merged_at, "
               "labels, comments, url FROM issues FINAL WHERE %s"),
    "pull_requests": ("SELECT 'pr' AS kind, number, title, state, author, "
                      "created_at, closed_at, merged_at, labels, comments, url "
                      "FROM pull_requests FINAL WHERE %s"),
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Hardening: strict CSP (inline-only app, zero external resources) and a
# concurrency cap so one client cannot spawn unbounded ClickHouse queries.
_CSP = ("default-src 'none'; script-src 'unsafe-inline';"
        " style-src 'unsafe-inline'; img-src 'self' data:;"
        " connect-src 'self'; base-uri 'none';"
        " form-action 'none'; frame-ancestors 'none'")
_BUSY = threading.Semaphore(24)
_STATES = {"issues": {"open", "closed"},
           "pull_requests": {"open", "closed", "merged"}}

# CSV export: table -> (table, column list). Arrays joined with '|';
# scraped_at omitted (import artifact, not repo data).
EXPORT_TABLES = {
    "issues": ("issues",
               "number, created_at, updated_at, closed_at, state, state_reason,"
               " author, author_type, comments,"
               " arrayStringConcat(labels, '|') AS labels,"
               " arrayStringConcat(assignees, '|') AS assignees, title, body, url"),
    "pull_requests": ("pull_requests",
                      "number, created_at, updated_at, closed_at, merged_at,"
                      " state, state_reason, author, author_type, draft, comments,"
                      " arrayStringConcat(labels, '|') AS labels,"
                      " arrayStringConcat(assignees, '|') AS assignees,"
                      " base, head, title, body, url"),
    "closes_edges": ("closes_edges", "pr_number, issue_number, source"),
    "ci_events": ("ci_events", "pr_number, event_type, author, at, phrase, url"),
    "commits": ("commits", "oid, committed_at, author_login, author_name,"
                " author_email, pr_number, message"),
    "pr_commits": ("pr_commits", "pr_number, oid, committed_at, author_login,"
                   " author_name, author_email, message"),
    "pr_force_pushes": ("pr_force_pushes", "pr_number, pushed_at, actor,"
                        " before_oid, after_oid, after_committed_at"),
    "action_runs": ("action_runs", "run_id, pr_number, run_number, run_attempt,"
                    " workflow, event, status, conclusion, created_at,"
                    " started_at, actor, actor_source, url"),
}
# primary date column for the optional from/to filter (None = no date filter)
EXPORT_DATE_COL = {"issues": "created_at", "pull_requests": "created_at",
                   "ci_events": "at", "commits": "committed_at",
                   "pr_commits": "committed_at", "closes_edges": None,
                   "pr_force_pushes": "pushed_at", "action_runs": "created_at"}


def ch(sql, timeout=180):
    p = subprocess.run(["clickhouse", "client", "--database", DB,
                        "--query", sql], capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("clickhouse: %s" % p.stderr[:400])
    return p.stdout


def ch_json(sql):
    """Run query with FORMAT JSONCompact -> (column_names, rows).
    JSONCompact returns {"meta": [...], "data": [[...], ...], ...}."""
    out = ch(sql.rstrip() + " FORMAT JSONCompact")
    obj = json.loads(out)
    return [m["name"] for m in obj.get("meta", [])], obj.get("data", [])


def _dig(params, key, default, max_len=10):
    """Bounded int parse: never trust user numerics (perfume _dig pattern).
    ASCII digits only - str.isdigit() accepts Unicode digits that int()
    and ClickHouse then choke on (F11)."""
    v = params.get(key, [str(default)])[0]
    if re.fullmatch(r"[0-9]+", v) and len(v) <= max_len:
        return int(v)
    return default


def _qesc(s):
    s = "".join(c for c in s if ord(c) >= 32 or c in "\t\n")  # no control chars
    return s.replace("\\", "\\\\").replace("'", "\\'")


# Automation accounts (review #6): one shared list for every tab. Base
# patterns always apply; the client-editable list arrives as bot_patterns
# (comma/newline separated, trailing '*' = prefix match).
BOT_BASE_PATTERNS = ("clickhouse-gh",)


def _bot_patterns(params):
    raw = params.get("bot_patterns", [""])[0].strip()
    # strip LIKE wildcards: user entries are login prefixes, not globs
    pats = [re.sub(r"[%_]", "", p).strip()[:40]
            for p in raw.replace("\n", ",").split(",")]
    return [p for p in pats if p][:50]


def bot_cond(params):
    """SQL boolean: row author is a bot / automation account."""
    parts = ["author LIKE '%[bot]'", "author LIKE 'robot-%'"]
    parts += ["author = '%s'" % p for p in BOT_BASE_PATTERNS]
    for p in _bot_patterns(params):
        if p.endswith("*"):
            parts.append("author LIKE '%s%%'" % _qesc(p[:-1]))
        else:
            parts.append("author = '%s'" % _qesc(p))
    return " OR ".join(parts)


def bot_matcher(params):
    """Same logic in Python for per-row checks outside SQL."""
    pats = _bot_patterns(params)

    def is_bot(login):
        if not login:
            return False
        if login.endswith("[bot]") or login.startswith("robot-"):
            return True
        if login in BOT_BASE_PATTERNS:
            return True
        for p in pats:
            if (p.endswith("*") and login.startswith(p[:-1])) or login == p:
                return True
        return False
    return is_bot


def build_where(params, table, date_col="created_at"):
    """Shared result-set-changing clauses for every query touching a table.
    Returns None when the table is excluded by kind/state filters, so
    search/graph/count always agree (count-consistency gate).
    date_col: from/to apply to this column (timeline uses merged_at/closed_at)."""
    kind = params.get("kind", ["all"])[0]
    if kind == "issue" and table != "issues":
        return None
    if kind == "pr" and table != "pull_requests":
        return None
    state = params.get("state", ["all"])[0]
    conds = []
    if state != "all":
        if state not in _STATES[table]:
            return None
        conds.append("state = '%s'" % state)  # whitelisted literal
    label = params.get("label", [""])[0].strip()[:100]
    if label:
        conds.append("has(labels, '%s')" % _qesc(label))
    author = params.get("author", [""])[0].strip()[:100]
    if author:
        conds.append("author = '%s'" % _qesc(author))
    q = params.get("q", [""])[0].strip()[:200]
    if q:
        ql = _qesc(q.lower())
        conds.append("(position(lowerUTF8(title), '%s') > 0 "
                     "OR position(lowerUTF8(body), '%s') > 0)" % (ql, ql))
    dfrom = params.get("from", [""])[0].strip()
    if _DATE_RE.match(dfrom):
        # all event tables are DateTime('UTC') now (F7) - UTC day bounds
        conds.append("%s >= toDateTime('%s 00:00:00', 'UTC')"
                     % (date_col, dfrom))
    dto = params.get("to", [""])[0].strip()
    if _DATE_RE.match(dto):
        nxt = (datetime.date.fromisoformat(dto)
               + datetime.timedelta(days=1)).isoformat()
        conds.append("%s < toDateTime('%s 00:00:00', 'UTC')"
                     % (date_col, nxt))
    if params.get("bots", ["0"])[0] != "1":
        conds.append("NOT (%s)" % bot_cond(params))
    return conds or ["1"]


def _union_sql(params, order=None, limit=None, offset=0):
    parts = []
    for table, tpl in _UNION_TPL.items():
        conds = build_where(params, table)
        if conds is None:
            continue
        parts.append(tpl % " AND ".join(conds))
    if not parts:
        return None
    sql = " UNION ALL ".join(parts)
    if order or limit is not None:
        # CH binds ORDER BY/LIMIT to the LAST SELECT of a UNION, not the
        # whole set - wrap in a subquery so limit/order apply globally.
        sql = "SELECT * FROM (%s) AS u" % sql
    if order:
        sql += " ORDER BY " + order
    if limit is not None:
        sql += " LIMIT %d OFFSET %d" % (limit, offset)
    return sql


def count_matching(params):
    total = 0
    for table in ("issues", "pull_requests"):
        conds = build_where(params, table)
        if conds is None:
            continue
        _, rows = ch_json("SELECT count() FROM %s FINAL WHERE %s"
                          % (table, " AND ".join(conds)))
        total += int(rows[0][0])
    return total


def log(msg):
    print(msg, flush=True)


def validate_params(path, params):
    """Short 400s for bad input instead of raw ClickHouse errors
    (review #8). Returns an error message, or None when everything
    parses. Free-text params (author/label/q) are escaped downstream."""
    for nm in ("from", "to"):
        v = params.get(nm, [""])[0].strip()
        if v:
            # strict YYYY-MM-DD only: fromisoformat also accepts
            # 20240101 / 2024-W01-1, which query builders then ignore (F12)
            if not _DATE_RE.match(v):
                return "bad %s '%s' (want YYYY-MM-DD)" % (nm, v[:20])
            try:
                datetime.date.fromisoformat(v)
            except ValueError:
                return "bad %s '%s' (want YYYY-MM-DD)" % (nm, v[:20])
    kind = params.get("kind", ["all"])[0]
    if kind not in ("all", "issue", "pr"):
        return "bad kind '%s' (want all|issue|pr)" % kind[:20]
    st = params.get("state", ["all"])[0]
    if st not in ("all", "open", "closed", "merged"):
        return "bad state '%s' (want all|open|closed|merged)" % st[:20]
    if kind == "issue" and st == "merged":
        return "state=merged applies to PRs only (use kind=pr)"
    if path == "/api/retrigger_graph":
        t = params.get("type", ["all"])[0]
        if t not in ("all", "retrigger", "ci_report"):
            return "bad type '%s' (want all|retrigger|ci_report)" % t[:20]
    if path == "/api/timeline":
        m = params.get("months", ["36"])[0].strip()
        if not (re.fullmatch(r"[0-9]+", m) and 1 <= int(m) <= 132):
            return "bad months '%s' (want 1..132)" % m[:20]
    if path == "/api/search":
        sort = params.get("sort", ["created_at"])[0]
        if sort not in ("created_at", "closed_at", "merged_at", "author",
                        "number"):
            return "bad sort '%s' (want created_at|closed_at|merged_at|author|number)" % sort[:20]
        sd = params.get("sortdir", ["desc"])[0].lower()
        if sd not in ("asc", "desc"):
            return "bad sortdir '%s' (want asc|desc)" % sd[:10]
    if path == "/api/closes_graph":
        f = params.get("focus", [""])[0].strip()
        if f and not re.match(r"^(issue|pr):\d+$", f):
            return "bad focus '%s' (want issue:N or pr:N)" % f[:30]
        d = params.get("depth", ["2"])[0].strip()
        if not (re.fullmatch(r"[0-9]+", d) and 1 <= int(d) <= 4):
            return "bad depth '%s' (want 1..4)" % d[:20]
        md = params.get("mindeg", ["0"])[0].strip()
        if not (re.fullmatch(r"[0-9]+", md) and int(md) <= 10):
            return "bad mindeg '%s' (want 0..10)" % md[:20]
    return None


def q_stats(params=None):
    """Headline numbers. Optional from/to scope every count to a period
    (created_at for totals, merged_at/closed_at for the rate and the
    median) so Analytics can compare two periods (review #8)."""
    params = params or {}
    c0 = params.get("from", [""])[0].strip()
    c1 = params.get("to", [""])[0].strip()
    has_p = bool(_DATE_RE.match(c0) and _DATE_RE.match(c1))
    if has_p:
        lo = "toDateTime('%s 00:00:00', 'UTC')" % c0
        hi = "toDateTime('%s 00:00:00', 'UTC')" % (
            datetime.date.fromisoformat(c1)
            + datetime.timedelta(days=1)).isoformat()
        ic = "created_at >= %s AND created_at < %s" % (lo, hi)
        mc = "merged_at >= %s AND merged_at < %s" % (lo, hi)
        cc = "closed_at >= %s AND closed_at < %s" % (lo, hi)
    else:
        ic, cc = "1", "1"
        mc = "state = 'merged'"
    _, rows = ch_json(
        "SELECT 'issues', count(), countIf(state='open'), uniqExact(author), "
        "min(created_at), max(created_at) FROM issues FINAL WHERE %s "
        "UNION ALL "
        "SELECT 'pulls', count(), countIf(state='open'), uniqExact(author), "
        "min(created_at), max(created_at) FROM pull_requests FINAL WHERE %s"
        % (ic, ic))
    out: dict = {"issues": {}, "pulls": {}}
    for r in rows:
        out[r[0]] = {"total": int(r[1]), "open": int(r[2]),
                     "authors": int(r[3]), "first": r[4], "last": r[5]}
    _, rows = ch_json(
        "SELECT countIf(%s), countIf(state='closed' AND %s), "
        "countIf(state='open' AND draft=1 AND %s) FROM pull_requests FINAL" % (mc, cc, ic))
    out["pulls"].update({"merged": int(rows[0][0]),
                         "closed_not_merged": int(rows[0][1]),
                         "draft": int(rows[0][2])})
    _, rows = ch_json(
        "SELECT count() FROM closes_edges FINAL WHERE pr_number IN "
        "(SELECT number FROM pull_requests FINAL WHERE %s)" % ic)
    out["closes_edges"] = int(rows[0][0])
    # one author may open both issues and PRs - count each login once;
    # item totals stay raw, the author-centric count follows the toggle
    b = ("1" if params.get("bots", ["0"])[0] == "1"
         else "NOT (%s)" % bot_cond(params))
    _, rows = ch_json(
        "SELECT uniqExact(author) FROM ("
        "SELECT author FROM issues FINAL WHERE author != '' AND %s AND %s "
        "UNION ALL SELECT author FROM pull_requests FINAL "
        "WHERE author != '' AND %s AND %s)" % (b, ic, b, ic))
    out["authors_distinct"] = int(rows[0][0])
    _, rows = ch_json(
        "SELECT quantile(0.5)(dateDiff('hour', created_at, closed_at)) "
        "FROM issues FINAL WHERE closed_at IS NOT NULL AND %s" % cc)
    out["issues"]["median_close_hours"] = rows[0][0]
    out["period"] = [c0, c1] if has_p else None
    return out


def q_facets(params):
    labels, authors = {}, {}
    for table in ("issues", "pull_requests"):
        conds = build_where(params, table)
        if conds is None:
            continue
        w = " AND ".join(conds)
        _, rows = ch_json(
            "SELECT l AS lab, count() AS c FROM %s FINAL "
            "ARRAY JOIN labels AS l WHERE %s GROUP BY lab "
            "ORDER BY c DESC LIMIT 30" % (table, w))
        for lab, c in rows:
            labels[lab] = labels.get(lab, 0) + int(c)
        _, rows = ch_json(
            "SELECT author, count() AS c FROM %s FINAL WHERE %s "
            "AND author != '' GROUP BY author ORDER BY c DESC LIMIT 30"
            % (table, w))
        for a, c in rows:
            authors[a] = authors.get(a, 0) + int(c)
    top_labels = sorted(labels.items(), key=lambda x: (-x[1], x[0]))[:30]
    top_authors = sorted(authors.items(), key=lambda x: (-x[1], x[0]))[:30]
    return {"labels": [{"name": n, "count": c} for n, c in top_labels],
            "authors": [{"name": n, "count": c} for n, c in top_authors]}


def q_search(params):
    limit = min(_dig(params, "limit", 100), 500)
    offset = _dig(params, "offset", 0, max_len=12)
    sort = params.get("sort", ["created_at"])[0]
    if sort not in ("created_at", "closed_at", "merged_at", "author", "number"):
        sort = "created_at"
    sdir = ("ASC" if params.get("sortdir", ["desc"])[0].lower() == "asc"
            else "DESC")
    sql = _union_sql(params, order="%s %s, number DESC" % (sort, sdir),
                     limit=limit, offset=offset)
    if sql is None:
        return {"columns": SEARCH_COLS, "rows": [], "total": 0,
                "limit": limit, "offset": offset, "exact": None}
    _, rows = ch_json(sql)
    # "#12345" / "12345" -> jump straight to the item (review #4).
    # GitHub shares one number space: a number is an issue or a PR.
    exact = None
    m = re.match(r"^#?(\d{1,10})$", params.get("q", [""])[0].strip())
    if m:
        n = int(m.group(1))
        _, erows = ch_json(
            "SELECT 'issue', number, title, state, url FROM issues FINAL "
            "WHERE number = %d UNION ALL "
            "SELECT 'pr', number, title, state, url FROM pull_requests FINAL "
            "WHERE number = %d" % (n, n))
        if erows:
            e = erows[0]
            exact = {"kind": e[0], "number": int(e[1]), "title": e[2],
                     "state": e[3], "url": e[4]}
    return {"columns": SEARCH_COLS, "rows": rows,
            "total": count_matching(params), "limit": limit, "offset": offset,
            "exact": exact}


def q_graph(params):
    """Author-hub graph: filtered items -> top authors among them -> edges."""
    max_items = min(_dig(params, "max_items", 600), 3000)
    max_authors = min(_dig(params, "max_authors", 80), 200)
    total = count_matching(params)
    sql = _union_sql(params, order="created_at DESC", limit=max_items)
    if sql is None:
        return {"nodes": [], "edges": [], "total": 0, "shown": 0,
                "capped": False}
    _, rows = ch_json(sql)
    counts = {}
    for r in rows:
        a = r[4]
        if a:
            counts[a] = counts.get(a, 0) + 1
    top = sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:max_authors]
    keep = {a for a, _ in top}
    nodes = [{"id": "author:" + a, "kind": "author", "name": a,
              "weight": counts[a]} for a, _ in top]
    edges, shown = [], 0
    for r in rows:
        a = r[4]
        if a not in keep:
            continue
        shown += 1
        nodes.append({"id": "item:%s:%d" % (r[0], r[1]), "kind": "item",
                      "name": r[2][:80], "item_kind": r[0], "number": r[1],
                      "state": r[3], "author": a, "created": r[5][:10],
                      "labels": r[8]})  # array col; r[6] would be closed_at
        edges.append({"source": "author:" + a,
                      "target": "item:%s:%d" % (r[0], r[1])})
    return {"nodes": nodes, "edges": edges, "total": total, "shown": shown,
            "capped": total > shown}


def q_timeline(params):
    """Monthly series honouring the shared filter bar (review #timeline):
    author/label/kind/state/q/bots via build_where; explicit from/to replace
    the months window and apply to each series' own date column."""
    months = min(_dig(params, "months", 36), 132)
    zero = {"created_issues": 0, "created_prs": 0, "merged_prs": 0,
            "closed_issues": 0}
    out = {}

    def bucket(m):
        return out.setdefault(str(m), dict(zero))

    dfrom = params.get("from", [""])[0].strip()
    dto = params.get("to", [""])[0].strip()
    has_dates = bool(_DATE_RE.match(dfrom)) or bool(_DATE_RE.match(dto))

    def add_series(table, col, key):
        conds = build_where(params, table, date_col=col)
        if conds is None:
            return  # table excluded by the kind/state filters
        conds = list(conds)
        if not has_dates:
            # start at the first day of the window's first month (F19)
            conds.append("%s >= toStartOfMonth(subtractMonths(today(), %d))"
                         % (col, months - 1))
        _, rows = ch_json(
            "SELECT toYYYYMM(%s) AS m, count() AS c FROM %s FINAL "
            "WHERE %s GROUP BY m" % (col, table, " AND ".join(conds)))
        for m, c in rows:
            bucket(m)[key] = int(c)

    add_series("issues", "created_at", "created_issues")
    add_series("pull_requests", "created_at", "created_prs")
    add_series("pull_requests", "merged_at", "merged_prs")
    add_series("issues", "closed_at", "closed_issues")
    series = sorted(out.items())
    keys = ("created_issues", "created_prs", "merged_prs", "closed_issues")
    return {"months": [m for m, _ in series],
            "data": {k: [v[k] for _, v in series] for k in keys}}


def q_analytics(params):
    b = ("1" if params.get("bots", ["0"])[0] == "1"
         else "NOT (%s)" % bot_cond(params))
    _, authors = ch_json(
        "SELECT author, sum(iss) AS issues, sum(prs) AS prs, sum(mrg) AS merged "
        "FROM (SELECT author, count() AS iss, 0 AS prs, 0 AS mrg "
        "FROM issues FINAL WHERE author != '' AND %s GROUP BY author "
        "UNION ALL "
        "SELECT author, 0 AS iss, count() AS prs, countIf(state='merged') AS mrg "
        "FROM pull_requests FINAL WHERE author != '' AND %s GROUP BY author) AS u "
        "GROUP BY author ORDER BY (issues + prs) DESC LIMIT 50" % (b, b))
    _, labels = ch_json(
        "SELECT lab, sum(iss) AS issues, sum(prs) AS prs FROM ("
        "SELECT l AS lab, count() AS iss, 0 AS prs FROM issues FINAL "
        "ARRAY JOIN labels AS l WHERE %s GROUP BY lab "
        "UNION ALL "
        "SELECT l AS lab, 0 AS iss, count() AS prs FROM pull_requests FINAL "
        "ARRAY JOIN labels AS l WHERE %s GROUP BY lab) AS u "
        "GROUP BY lab ORDER BY (issues + prs) DESC LIMIT 40" % (b, b))
    return {"top_authors": [{"author": a, "issues": int(i), "prs": int(p),
                             "merged": int(m)} for a, i, p, m in authors],
            "top_labels": [{"label": l, "issues": int(i), "prs": int(p)}
                           for l, i, p in labels],
            "bots_excluded": b != "1"}


def q_insights(params):
    """Insights for the Analytics tab (review new-features #3-#7):
    PR ageing board, merge latency, bus-factor (assignee share - the
    dataset has no review events, so assignees are the reviewer proxy),
    backport tracker and orphan bugs. Params: from/to (latency window,
    default last 365 days), bots."""
    today = datetime.date.today()
    c1 = params.get("to", [""])[0].strip() or today.isoformat()
    c0 = params.get("from", [""])[0].strip() or \
        (today - datetime.timedelta(days=364)).isoformat()
    if not _DATE_RE.match(c0):
        c0 = (today - datetime.timedelta(days=364)).isoformat()
    if not _DATE_RE.match(c1):
        c1 = today.isoformat()
    lo = "toDateTime('%s 00:00:00', 'UTC')" % c0
    hi = "toDateTime('%s 00:00:00', 'UTC')" % (
        datetime.date.fromisoformat(c1) + datetime.timedelta(days=1)).isoformat()
    b = ("1" if params.get("bots", ["0"])[0] == "1"
         else "NOT (%s)" % bot_cond(params))
    out: dict = {"period": [c0, c1]}
    # --- PR ageing board: open PRs by age + stale (no update in 30 d) ---
    _, rows = ch_json(
        "SELECT count(), countIf(age_d <= 7), countIf(age_d BETWEEN 8 AND 30), "
        "countIf(age_d BETWEEN 31 AND 90), countIf(age_d > 90), "
        "quantile(0.5)(age_d), countIf(stale) "
        "FROM (SELECT dateDiff('day', created_at, now()) AS age_d, "
        "dateDiff('day', updated_at, now()) > 30 AS stale "
        "FROM pull_requests FINAL WHERE state = 'open' AND %s)" % b)
    r = rows[0]
    out["ageing"] = {"total": int(r[0]), "b0_7": int(r[1]), "b8_30": int(r[2]),
                     "b31_90": int(r[3]), "b90p": int(r[4]),
                     "med_age": float(r[5]), "stale": int(r[6])}
    _, rows = ch_json(
        "SELECT l AS lab, count() AS n, "
        "quantile(0.5)(dateDiff('day', created_at, now())) AS med "
        "FROM pull_requests FINAL ARRAY JOIN labels AS l "
        "WHERE state = 'open' AND %s GROUP BY lab ORDER BY n DESC LIMIT 12" % b)
    out["age_by_label"] = [{"label": a, "n": int(n), "med_age": float(m)}
                           for a, n, m in rows]
    # --- merge latency: median / p90 hours, by label and by month ---
    inper = ("state = 'merged' AND merged_at >= %s AND merged_at < %s AND %s"
             % (lo, hi, b))
    _, rows = ch_json(
        "SELECT lab, quantile(0.5)(h), quantile(0.9)(h), count() FROM ("
        "SELECT l AS lab, dateDiff('hour', created_at, merged_at) AS h "
        "FROM pull_requests FINAL ARRAY JOIN labels AS l WHERE %s) "
        "GROUP BY lab HAVING count() >= 20 ORDER BY count() DESC LIMIT 10"
        % inper)
    out["latency_by_label"] = [{"label": a, "med_h": float(m), "p90_h": float(p),
                                "n": int(n)} for a, m, p, n in rows]
    _, rows = ch_json(
        "SELECT toYYYYMM(merged_at) AS m, quantile(0.5)(h), "
        "quantile(0.9)(h), count() FROM ("
        "SELECT merged_at, dateDiff('hour', created_at, merged_at) AS h "
        "FROM pull_requests FINAL WHERE %s) GROUP BY m ORDER BY m DESC "
        "LIMIT 12" % inper)
    out["latency_by_month"] = [{"month": str(m), "med_h": float(md),
                                "p90_h": float(p), "n": int(n)}
                               for m, md, p, n in rows]
    # --- bus factor: one assignee covering most of a label's PRs ---
    _, rows = ch_json(
        "SELECT lab, sum(n) AS tot, max(n) AS topn, argMax(a, n) AS topa "
        "FROM (SELECT l AS lab, a, count() AS n FROM pull_requests FINAL "
        "ARRAY JOIN labels AS l ARRAY JOIN assignees AS a "
        "WHERE draft = 0 AND author != a AND %s GROUP BY lab, a) "
        "GROUP BY lab HAVING tot >= 50 "
        "ORDER BY topn / tot DESC, tot DESC LIMIT 12" % b)
    out["bus_factor"] = [{"label": a, "top_assignee": t, "top_n": int(tn),
                          "total": int(tt), "share": round(tn / tt, 3)}
                         for a, tt, tn, t in rows]
    # --- backport tracker: release branches reached + pending ---
    bp_where = "match(title, '^Backport|^Cherry pick')"
    _, rows = ch_json(
        "SELECT base, count(), countIf(state = 'merged'), "
        "countIf(state = 'open') FROM pull_requests FINAL "
        "WHERE %s AND %s AND base NOT LIKE 'backport/%%' "
        "GROUP BY base ORDER BY count() DESC LIMIT 15" % (bp_where, b))
    out["backport_branches"] = [{"base": a, "total": int(t), "merged": int(m),
                                 "pending": int(p)} for a, t, m, p in rows]
    _, rows = ch_json(
        "SELECT orig, count() AS n, groupUniqArray(base) AS brs, "
        "countIf(state = 'open') AS pend FROM ("
        "SELECT if(extract(body, "
        "'Original pull-request (?:#|https://github[.]com/ClickHouse/ClickHouse/pull/)([0-9]+)') != '', "
        "extract(body, 'Original pull-request (?:#|https://github[.]com/ClickHouse/ClickHouse/pull/)([0-9]+)'), "
        "extract(title, '^(?:Backport|Cherry pick) #([0-9]+)')) AS orig, base, state "
        "FROM pull_requests FINAL WHERE %s AND %s AND base NOT LIKE 'backport/%%')"
        " WHERE orig != '' GROUP BY orig ORDER BY n DESC LIMIT 20"
        % (bp_where, b))
    origs = [(int(o), int(n), list(brs), int(p)) for o, n, brs, p in rows]
    titles = {}
    if origs:
        _, trows = ch_json(
            "SELECT number, title FROM pull_requests FINAL WHERE number IN (%s)"
            % ",".join(str(o) for o, _, _, _ in origs))
        titles = {int(t[0]): t[1] for t in trows}
    out["backport_originals"] = [
        {"pr": o, "title": titles.get(o, ""), "n": n,
         "branches": sorted(brs), "pending": p} for o, n, brs, p in origs]
    # --- orphan bugs: bug issues with no closing/linked PR ---
    noedge = ("number NOT IN (SELECT issue_number FROM closes_edges FINAL)")
    bugs = "hasAny(labels, ['bug', 'potential bug'])"
    _, rows = ch_json(
        "SELECT count() FROM issues FINAL WHERE %s AND state = 'closed' "
        "AND state_reason = 'completed' AND %s AND %s" % (bugs, noedge, b))
    closed_n = int(rows[0][0])
    _, rows = ch_json(
        "SELECT count() FROM issues FINAL WHERE %s AND state = 'open' "
        "AND created_at < now() - INTERVAL 365 DAY AND %s AND %s" % (bugs, noedge, b))
    open_n = int(rows[0][0])
    _, rows = ch_json(
        "SELECT number, title, toString(closed_at) FROM issues FINAL "
        "WHERE %s AND state = 'closed' AND state_reason = 'completed' "
        "AND %s AND %s ORDER BY closed_at DESC "
        "LIMIT 10" % (bugs, noedge, b))
    closed_list = [{"number": int(a), "title": b, "closed": c[:10]}
                   for a, b, c in rows]
    _, rows = ch_json(
        "SELECT number, title, toString(created_at) FROM issues FINAL "
        "WHERE %s AND state = 'open' AND %s AND %s AND created_at < now() "
        "- INTERVAL 365 DAY ORDER BY created_at ASC LIMIT 10" % (bugs, noedge, b))
    open_list = [{"number": int(a), "title": b, "created": c[:10]}
                 for a, b, c in rows]
    out["orphans"] = {"closed_no_pr": closed_n, "open_year_no_pr": open_n,
                      "closed_list": closed_list, "open_list": open_list}
    # --- issue -> fix latency (N3): issue created -> closing PR merged ---
    _, rows = ch_json(
        "SELECT quantile(0.5)(d), quantile(0.9)(d), count() FROM ("
        "SELECT dateDiff('day', i.created_at, x.merged_at) AS d "
        "FROM (SELECT e.issue_number, e.pr_number, p.merged_at, "
        "p.author AS author FROM closes_edges AS e FINAL "
        "JOIN pull_requests AS p FINAL ON e.pr_number = p.number "
        "WHERE p.state = 'merged' AND p.merged_at >= %s "
        "AND p.merged_at < %s AND %s) AS x "
        "JOIN issues AS i FINAL ON x.issue_number = i.number)" % (lo, hi, b))
    out["fix_latency"] = {"med_days": float(rows[0][0]),
                          "p90_days": float(rows[0][1]),
                          "n": int(rows[0][2])}
    _, rows = ch_json(
        "SELECT lab, quantile(0.5)(d), quantile(0.9)(d), count() FROM ("
        "SELECT l AS lab, dateDiff('day', i.created_at, x.merged_at) AS d "
        "FROM (SELECT e.issue_number, e.pr_number, p.merged_at, "
        "p.author AS author FROM closes_edges AS e FINAL "
        "JOIN pull_requests AS p FINAL ON e.pr_number = p.number "
        "WHERE p.state = 'merged' AND p.merged_at >= %s "
        "AND p.merged_at < %s AND %s) AS x "
        "JOIN issues AS i FINAL ON x.issue_number = i.number "
        "ARRAY JOIN i.labels AS l) "
        "GROUP BY lab HAVING count() >= 20 ORDER BY count() DESC LIMIT 10"
        % (lo, hi, b))
    out["fix_latency_by_label"] = [
        {"label": a, "med_days": float(m), "p90_days": float(p), "n": int(n)}
        for a, m, p, n in rows]
    _, rows = ch_json(
        "SELECT toYYYYMM(ci) AS m, quantile(0.5)(d), "
        "quantile(0.9)(d), count() FROM ("
        "SELECT i.created_at AS ci, dateDiff('day', i.created_at, x.merged_at) AS d "
        "FROM (SELECT e.issue_number, e.pr_number, p.merged_at, "
        "p.author AS author FROM closes_edges AS e FINAL "
        "JOIN pull_requests AS p FINAL ON e.pr_number = p.number "
        "WHERE p.state = 'merged' AND p.merged_at >= %s "
        "AND p.merged_at < %s AND %s) AS x "
        "JOIN issues AS i FINAL ON x.issue_number = i.number) "
        "GROUP BY m ORDER BY m DESC LIMIT 12" % (lo, hi, b))
    out["fix_latency_by_month"] = [
        {"month": str(m), "med_days": float(md), "p90_days": float(p),
         "n": int(n)} for m, md, p, n in rows]
    # --- backport lag (N4): original merged -> backport merged ---
    bp_orig = ("if(extract(body, "
               "'Original pull-request (?:#|https://github[.]com/ClickHouse/ClickHouse/pull/)([0-9]+)') != '', "
               "extract(body, 'Original pull-request (?:#|https://github[.]com/ClickHouse/ClickHouse/pull/)([0-9]+)'), "
               "extract(title, '^(?:Backport|Cherry pick) #([0-9]+)'))")
    _, rows = ch_json(
        "SELECT quantile(0.5)(lag), quantile(0.9)(lag), count() FROM ("
        "SELECT dateDiff('day', o.merged_at, bp.merged_at) AS lag "
        "FROM (SELECT %s AS orig, merged_at, author AS author "
        "FROM pull_requests FINAL WHERE match(title, '^Backport|^Cherry pick') "
        "AND base NOT LIKE 'backport/%%' AND state = 'merged' "
        "AND merged_at >= %s AND merged_at < %s AND %s) AS bp "
        "JOIN pull_requests AS o FINAL ON o.number = toUInt32(bp.orig) "
        "WHERE o.state = 'merged' AND bp.merged_at >= o.merged_at "
        "AND bp.orig != '')"
        % (bp_orig, lo, hi, b))
    out["backport_lag"] = {"med_days": float(rows[0][0]),
                           "p90_days": float(rows[0][1]),
                           "n": int(rows[0][2])}
    _, rows = ch_json(
        "SELECT count() FROM ("
        "SELECT %s AS orig, merged_at FROM pull_requests FINAL "
        "WHERE match(title, '^Backport|^Cherry pick') "
        "AND base NOT LIKE 'backport/%%' AND state = 'open' AND %s) AS bp "
        "JOIN pull_requests AS o FINAL ON o.number = toUInt32(bp.orig) "
        "WHERE o.state = 'merged' AND bp.orig != '' "
        "AND o.merged_at < now() - INTERVAL 30 DAY"
        % (bp_orig, b))
    out["backport_pending_old"] = int(rows[0][0])
    return out


def _node_id(kind, number):
    return "%s:%d" % (kind, int(number))


def _fetch_meta(node_ids):
    """node_ids: list of 'issue:123'/'pr:456' -> {id: meta dict}."""
    meta = {}
    by_kind = {"issue": set(), "pr": set()}
    for nid in node_ids:
        kind, _, num = nid.partition(":")
        if kind in by_kind and num.isdigit():
            by_kind[kind].add(int(num))
    for table, kind in (("issues", "issue"), ("pull_requests", "pr")):
        nums = sorted(by_kind[kind])
        for i in range(0, len(nums), 500):
            chunk = nums[i:i + 500]
            _, rows = ch_json(
                "SELECT number, title, state, author, created_at, labels, url "
                "FROM %s FINAL WHERE number IN (%s)"
                % (table, ",".join(map(str, chunk))))
            for r in rows:
                nid = _node_id(kind, r[0])
                meta[nid] = {"id": nid, "kind": kind, "number": int(r[0]),
                             "title": r[1], "state": r[2], "author": r[3],
                             "created": r[4], "labels": r[5], "url": r[6]}
    return meta


def _closes_adjacency():
    """All closes edges as (pr_id, closed_id) + two-way adjacency.
    closed_id may be 'pr:...' - GitHub shares one number space between
    issues and PRs, so a closing reference can point at a PR."""
    _, erows = ch_json("SELECT pr_number, issue_number FROM closes_edges FINAL")
    _, prrows = ch_json("SELECT number FROM pull_requests FINAL")
    pr_nums = {int(r[0]) for r in prrows}
    adj, edges = {}, []
    for pr, closed in erows:
        a = _node_id("pr", pr)
        b = _node_id("pr" if int(closed) in pr_nums else "issue", closed)
        if a == b:
            continue
        edges.append((a, b))
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    return adj, edges


def _filters_active(params):
    if params.get("kind", ["all"])[0] != "all":
        return True
    if params.get("state", ["all"])[0] != "all":
        return True
    return any(params.get(k, [""])[0].strip()
               for k in ("label", "author", "q", "from", "to"))


def _matching_edge_nodes(params, adj):
    """Edge-graph nodes passing the item filters. Only numbers that appear
    in closes_edges are considered, so the IN-lists stay bounded."""
    cand = {"issue": set(), "pr": set()}
    for nid in adj:
        kind, _, num = nid.partition(":")
        if num.isdigit():
            cand[kind].add(int(num))
    matching = set()
    for table, kind in (("issues", "issue"), ("pull_requests", "pr")):
        conds = build_where(params, table)
        if conds is None or not cand[kind]:
            continue
        base = " AND ".join(conds)
        nums = sorted(cand[kind])
        for i in range(0, len(nums), 4000):
            chunk = nums[i:i + 4000]
            _, rows = ch_json(
                "SELECT number FROM %s FINAL WHERE number IN (%s) AND (%s)"
                % (table, ",".join(map(str, chunk)), base))
            for r in rows:
                matching.add(_node_id(kind, r[0]))
    return matching


def _components(cedges, adj, limit):
    """Union-find connected components, ranked by recency (max number =
    newest, one shared number space). Include while budget allows;
    BFS-truncate oversized components from their newest node."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    for a, b in cedges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    comps = {}
    for x in list(parent):
        comps.setdefault(find(x), []).append(x)

    def num(x):
        return int(x.split(":")[1])

    def newest(c):
        return max(num(x) for x in c)

    nodes, nset = [], set()
    for comp in sorted(comps.values(), key=newest, reverse=True):
        room = limit - len(nodes)
        if room <= 0:
            break
        if len(comp) <= room:
            nodes.extend(comp)
            nset.update(comp)
        else:
            cset = set(comp)
            start = max(comp, key=num)
            seen, frontier = {start}, [start]
            while frontier and len(seen) < room:
                nxt = []
                for u in frontier:
                    for v in adj.get(u, ()):
                        if v in cset and v not in seen:
                            seen.add(v)
                            nxt.append(v)
                frontier = nxt
            add = sorted(seen - nset, key=lambda z: -num(z))[:room]
            nodes.extend(add)
            nset.update(add)
    return nodes, nset


def _prune_weak(nodes, edges, mindeg, keep_node=None):
    """k-core style pruning: iteratively drop nodes with fewer than mindeg
    incident edges, so 1-issue-1-PR pairs and pendants disappear and real
    chains (issue -> PR -> issue -> ...) remain. mindeg < 2 = no pruning."""
    if mindeg < 2:
        return list(nodes), list(edges)
    adj = {}
    for a, b in edges:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    alive = set(nodes)
    while True:
        dead = [n for n in alive
                if n != keep_node
                and len([m for m in adj.get(n, ()) if m in alive]) < mindeg]
        if not dead:
            break
        alive -= set(dead)
    return ([n for n in nodes if n in alive],
            [(a, b) for a, b in edges if a in alive and b in alive])


def q_closes_graph(params):
    """Issue/PR connection graph over closes_edges: chains like
    issue <- PR <- PR ... / issue <- PR -> issue. Modes:
    - focus=issue:123 / pr:456 -> BFS neighborhood up to `depth` hops
    - filters active         -> edges touching matching items, by component
    - no filters             -> all edges, biggest/newest components first
    mindeg >= 2 prunes weak connections (k-core) before selection."""
    limit = min(_dig(params, "limit", 1200), 3000)
    depth = min(_dig(params, "depth", 2), 4)
    mindeg = _dig(params, "mindeg", 0)
    focus = params.get("focus", [""])[0].strip()
    adj, edges = _closes_adjacency()

    if focus and re.match(r"^(issue|pr):\d+$", focus):
        # ordered BFS: keep visit order, always include the focus node (F18)
        seen, frontier, order = {focus}, [focus], [focus]
        for _ in range(depth):
            nxt = []
            for u in frontier:
                for v in adj.get(u, ()):
                    if v not in seen:
                        seen.add(v)
                        nxt.append(v)
                        order.append(v)
                        if len(order) >= limit:
                            break
                if len(order) >= limit:
                    break
            frontier = nxt
            if len(order) >= limit:
                break
        nodes = order[:limit]
        nset = set(nodes)
        eout = [(a, b) for a, b in edges if a in nset and b in nset]
        nodes, eout = _prune_weak(nodes, eout, mindeg, keep_node=focus)
    else:
        if _filters_active(params):
            keep = _matching_edge_nodes(params, adj)
            cedges = [(a, b) for a, b in edges if a in keep or b in keep]
        else:
            cedges = edges
        if mindeg >= 2:
            cand = {x for e in cedges for x in e}
            _, cedges = _prune_weak(cand, cedges, mindeg)
        nodes, _nset = _components(cedges, adj, limit)
        nset = set(nodes)
        eout = [(a, b) for a, b in edges if a in nset and b in nset]

    meta = _fetch_meta(nodes)
    return {"nodes": [meta[nid] for nid in nodes if nid in meta],
            "edges": [{"source": a, "target": b} for a, b in eout],
            "focus": focus or None, "depth": depth, "mindeg": mindeg,
            "total_edges": len(edges), "shown_edges": len(eout)}


def q_retrigger_graph(params):
    """author -> PR -> CI event graph over ci_events.
    Filters: author (event author OR PR author), from/to (event date),
    type (retrigger|ci_report), limit - newest events first."""
    limit = min(_dig(params, "limit", 600), 2000)
    author = params.get("author", [""])[0].strip()[:100]
    typ = params.get("type", ["all"])[0]
    is_bot = bot_matcher(params)
    conds = []
    if typ in ("retrigger", "ci_report"):
        conds.append("e.event_type = '%s'" % typ)
    dfrom = params.get("from", [""])[0].strip()
    if _DATE_RE.match(dfrom):
        conds.append("e.at >= toDateTime('%s 00:00:00', 'UTC')" % dfrom)
    dto = params.get("to", [""])[0].strip()
    if _DATE_RE.match(dto):
        dnext = (datetime.date.fromisoformat(dto)
                 + datetime.timedelta(days=1)).isoformat()
        conds.append("e.at < toDateTime('%s 00:00:00', 'UTC')" % dnext)
    where = " AND ".join(conds) if conds else "1"
    if author:
        qa = _qesc(author)
        where += " AND (e.author = '%s' OR p.author = '%s')" % (qa, qa)
    _, rows = ch_json(
        "SELECT e.pr_number, e.event_type, e.author, e.at, e.phrase, e.url, "
        "p.author, p.state, p.title, p.created_at "
        "FROM (SELECT pr_number, event_type, author, at, phrase, url "
        "FROM ci_events FINAL) AS e "
        "LEFT JOIN (SELECT number, author, state, title, created_at "
        "FROM pull_requests FINAL) AS p ON e.pr_number = p.number "
        "WHERE %s ORDER BY e.at DESC LIMIT %d" % (where, limit))

    nodes, edges = {}, []
    for i, r in enumerate(rows):
        prn, etype, eauth, at, phrase, url, pauth, pstate, ptitle, pcreated = r
        pid = "pr:%d" % int(prn)
        if pid not in nodes:
            nodes[pid] = {"id": pid, "kind": "pr", "number": int(prn),
                          "name": (ptitle or "")[:80],
                          "item_kind": "pr",
                          "title": (ptitle or "")[:80],
                          "state": pstate or "unknown",
                          "author": pauth or "", "created": str(pcreated or "")}
            if pauth:
                aid = "author:" + pauth
                nodes.setdefault(aid, {"id": aid, "kind": "author",
                                       "name": pauth, "weight": 0})
                edges.append({"source": aid, "target": pid})
        eid = "ev:%d" % i
        nodes[eid] = {"id": eid, "kind": "event", "event_type": etype,
                      "name": ("CI run report" if etype == "ci_report"
                               else "retrigger: " + (phrase or "?")),
                      "at": str(at), "phrase": phrase, "url": url}
        edges.append({"source": pid, "target": eid})
        if etype == "retrigger" and eauth and not is_bot(eauth):
            aid = "author:" + eauth
            nodes.setdefault(aid, {"id": aid, "kind": "author",
                                   "name": eauth, "weight": 0})
            edges.append({"source": aid, "target": eid})
    deg = {}
    for e in edges:
        deg[e["source"]] = deg.get(e["source"], 0) + 1
    for n in nodes.values():
        if n["kind"] == "author":
            n["weight"] = deg.get(n["id"], 0)
    _, stats = ch_json("SELECT event_type, count() FROM ci_events FINAL "
                       "GROUP BY event_type")
    return {"nodes": list(nodes.values()), "edges": edges,
            "shown_events": len(rows), "limit": limit,
            "total_events": sum(int(c) for _, c in stats),
            "by_type": {t: int(c) for t, c in stats}}


# PRs that only carry other PRs' commits (backports, cherry-picks, release
# and version-bump PRs): their pushes are robot work, not developer CI use.
_BP_PRS = ("SELECT number FROM pull_requests FINAL WHERE match(title, "
           "'^(Backport|Cherry pick)|^Update version|^Release pull request')")


def _in_range(col, d0, d1, utc=False):
    if utc:  # ci_events.at is DateTime('UTC'): explicit UTC day bounds
        d1p1 = (d1 + datetime.timedelta(days=1)).isoformat()
        return ("%s >= toDateTime('%s 00:00:00', 'UTC') "
                "AND %s < toDateTime('%s 00:00:00', 'UTC')"
                % (col, d0.isoformat(), col, d1p1))
    return ("%s >= toDateTime('%s') AND %s < addDays(toDate('%s'), 1)"
            % (col, d0.isoformat(), col, d1.isoformat()))


def _ci_triggers_sql(d0, d1):
    """Rows (pr_number, author, t, kind): every PR commit and every force
    push in [d0, d1] is one CI trigger. A commit counts for its GitHub
    author, or the PR author when the commit email has no account."""
    return ("SELECT c.pr_number AS pr_number, "
            "if(c.author_login != '', c.author_login, p.author) AS author, "
            "c.committed_at AS t, 'commit' AS kind FROM "
            "(SELECT pr_number, author_login, committed_at FROM pr_commits "
            "FINAL WHERE %s AND pr_number NOT IN (%s)) AS c "
            "LEFT JOIN (SELECT number, author FROM pull_requests FINAL) AS p "
            "ON p.number = c.pr_number "
            "UNION ALL SELECT pr_number, actor AS author, pushed_at AS t, "
            "'force' AS kind FROM pr_force_pushes FINAL "
            "WHERE %s AND pr_number NOT IN (%s)"
            % (_in_range("committed_at", d0, d1), _BP_PRS,
               _in_range("pushed_at", d0, d1), _BP_PRS))


def q_retrigger_analytics(params):
    """CI triggers per day per user: each PR commit and each force push
    counts as one CI run trigger (backport/release PRs excluded).
    Params: from/to (period capped at 400 days), top (users in
    heatmap/table, default 30), bots=1 includes automation accounts."""
    today = datetime.date.today()
    dto = params.get("to", [""])[0].strip()
    dfrom = params.get("from", [""])[0].strip()
    if not _DATE_RE.match(dto):
        dto = today.isoformat()
    if not _DATE_RE.match(dfrom):
        dfrom = (today - datetime.timedelta(days=89)).isoformat()
    d0 = datetime.date.fromisoformat(dfrom)
    d1 = datetime.date.fromisoformat(dto)
    if d1 < d0:
        d0, d1 = d1, d0
    truncated = (d1 - d0).days > 399
    if truncated:
        d0 = d1 - datetime.timedelta(days=399)
    top = min(_dig(params, "top", 30), 100)
    include_bots = params.get("bots", ["0"])[0] == "1"
    where = "1" if include_bots else "NOT (%s)" % bot_cond(params)
    _, ud = ch_json("SELECT author, toYYYYMMDD(t) AS d, count() AS c, "
                    "countIf(kind = 'force') AS f FROM (%s) WHERE %s "
                    "GROUP BY author, d" % (_ci_triggers_sql(d0, d1), where))

    def fmt_di(di):
        s = str(int(di))
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:])

    days = []
    dcur = d0
    while dcur <= d1:
        days.append(dcur.isoformat())
        dcur += datetime.timedelta(days=1)
    daily_map, per_user, forced = {}, {}, 0
    for auth, di, c, f in ud:
        u = per_user.setdefault(auth, {"total": 0, "days": {}})
        u["total"] += int(c)
        ds = fmt_di(di)
        u["days"][ds] = u["days"].get(ds, 0) + int(c)
        daily_map[ds] = daily_map.get(ds, 0) + int(c)
        forced += int(f)
    ranked = sorted(per_user.items(),
                    key=lambda x: (-x[1]["total"], x[0]))[:top]
    users_out, matrix = [], []
    for auth, u in ranked:
        users_out.append({"author": auth, "total": u["total"],
                          "active_days": len(u["days"]),
                          "max_day": max(u["days"].values()),
                          "last": max(u["days"].keys())})
        matrix.append([u["days"].get(ds, 0) for ds in days])
    return {"days": days, "daily": [daily_map.get(ds, 0) for ds in days],
            "users": users_out, "matrix": matrix,
            "total": sum(daily_map.values()),
            "force_pushes": forced,
            "nusers": len(per_user),
            "period": [d0.isoformat(), d1.isoformat()],
            "bots_included": include_bots, "top": top,
            "period_truncated": truncated}


class _Server(ThreadingHTTPServer):
    request_queue_size = 128  # on the server, not the handler (F16)
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GHGraph/1.0"

    def version_string(self):
        return self.server_version  # don't advertise the Python version

    def log_message(self, format, *args):  # noqa: A002 - silence request logs
        pass

    def _export(self, params):
        """Stream a table as CSV. Optional: from/to on the table's primary
        date column, pr_number for the commit/event tables."""
        table = params.get("table", [""])[0].strip()
        spec = EXPORT_TABLES.get(table)
        if not spec:
            return self._send(400, {"error": "unknown table '%s'; want one of: %s"
                                    % (table[:30], ", ".join(sorted(EXPORT_TABLES)))})
        tbl, cols = spec
        conds = []
        dfrom = params.get("from", [""])[0].strip()
        dto = params.get("to", [""])[0].strip()
        dcol = EXPORT_DATE_COL.get(tbl)
        if (dfrom or dto) and not dcol:
            return self._send(400, {"error": "table '%s' has no date column;"
                               " drop from/to" % tbl})
        if dcol and (dfrom or dto):
            ok = {}
            for nm, v in (("from", dfrom), ("to", dto)):
                if not v:
                    continue
                if not _DATE_RE.match(v):
                    return self._send(400, {"error": "bad %s date '%s'"
                                            " (want YYYY-MM-DD)" % (nm, v[:20])})
                try:
                    ok[nm] = datetime.date.fromisoformat(v).isoformat()
                except ValueError:
                    return self._send(400, {"error": "bad %s date '%s'"
                                            " (want YYYY-MM-DD)" % (nm, v[:20])})
            utc_tbl = tbl in ("ci_events", "action_runs")  # DateTime('UTC')
            if "from" in ok:
                if utc_tbl:
                    conds.append("%s >= toDateTime('%s 00:00:00', 'UTC')"
                                 % (dcol, ok["from"]))
                else:
                    conds.append("%s >= toDateTime('%s')" % (dcol, ok["from"]))
            if "to" in ok:
                if utc_tbl:
                    nxt = (datetime.date.fromisoformat(ok["to"])
                           + datetime.timedelta(days=1)).isoformat()
                    conds.append("%s < toDateTime('%s 00:00:00', 'UTC')"
                                 % (dcol, nxt))
                else:
                    conds.append("%s < addDays(toDate('%s'), 1)"
                                 % (dcol, ok["to"]))
        prn = params.get("pr_number", [""])[0].strip()
        if prn:
            if not re.fullmatch(r"[0-9]{1,10}", prn):
                return self._send(400, {"error": "bad pr_number"})
            if tbl not in ("issues", "pull_requests"):
                conds.append("pr_number = %s" % prn)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        sql = "SELECT %s FROM %s FINAL%s FORMAT CSVWithNames" % (cols, tbl, where)
        # validate before sending headers, so a bad query gives JSON, not 200 (F14)
        try:
            ch("SELECT 1 FROM %s LIMIT 0" % tbl, timeout=15)
        except Exception:
            return self._send(400, {"error": "export query rejected by ClickHouse"})
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s-%s.csv"'
                         % (table, datetime.date.today().isoformat()))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")  # streamed, no Content-Length
        self.end_headers()
        p = None
        try:
            p = subprocess.Popen(["clickhouse", "client", "--database", DB,
                                  "--max_execution_time=300",
                                  "--query", sql],
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL)
            out = p.stdout
            if out is None:
                return
            while True:
                chunk = out.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)
            p.wait()
        except Exception:
            pass  # stream already started (client cancel etc.) - just close
        finally:
            if p is not None:
                try:
                    p.kill()
                except Exception:
                    pass
                try:
                    p.wait()
                except Exception:
                    pass
        self.close_connection = True

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        etag = '"%s"' % hashlib.sha1(data).hexdigest()[:20]
        cache = ("public, max-age=60"
                 if self.path.split("?")[0] in ("/", "/index.html")
                 else "public, max-age=30")
        if code != 200 or self.path.split("?")[0] == "/api/health":
            cache = "no-store"  # errors/503s and health must never be cached
        # graph payloads are 260-460 KB: revalidating beats resending
        if code == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        gz = (code == 200 and len(data) > 1024
              and "gzip" in self.headers.get("Accept-Encoding", ""))
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        if gz:
            data = gzip.compress(data, 6)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            self.close_connection = True  # client vanished mid-response

    def do_GET(self):
        if len(self.path) > 8192:
            return self._send(414, {"error": "URI too long"})
        if not _BUSY.acquire(blocking=False):
            return self._send(503, {"error": "server busy - try again later"})
        try:
            u = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(u.query)
            if len(params) > 64:
                return self._send(400, {"error": "too many parameters"})
            path = u.path
            err = validate_params(path, params)
            if err:
                return self._send(400, {"error": err})
            if path == "/favicon.ico":
                svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
                       "<text y='.9em' font-size='88'>\U0001F578</text></svg>")
                return self._send(200, svg.encode("utf-8"),
                                  ctype="image/svg+xml")
            if path == "/api/health":
                try:
                    # format every max in UTC so ages compare correctly (F7/F8)
                    out = ch(
                        "SELECT 'pull_requests', formatDateTime(max(created_at), "
                        "'%Y-%m-%d %H:%i:%s', 'UTC') FROM pull_requests UNION ALL "
                        "SELECT 'issues', formatDateTime(max(created_at), "
                        "'%Y-%m-%d %H:%i:%s', 'UTC') FROM issues UNION ALL "
                        "SELECT 'ci_events', formatDateTime(max(at), "
                        "'%Y-%m-%d %H:%i:%s', 'UTC') FROM ci_events UNION ALL "
                        "SELECT 'commits', formatDateTime(max(committed_at), "
                        "'%Y-%m-%d %H:%i:%s', 'UTC') FROM commits UNION ALL "
                        "SELECT 'action_runs', formatDateTime(max(created_at), "
                        "'%Y-%m-%d %H:%i:%s', 'UTC') FROM action_runs "
                        "FORMAT TSV", timeout=15)
                    fresh = dict(l.split("\t") for l in out.strip().splitlines()
                                 if l)
                    now_utc = datetime.datetime.now(datetime.timezone.utc)
                    ages, stale = {}, {}
                    for k, v in fresh.items():
                        try:
                            ts = datetime.datetime.strptime(
                                v, "%Y-%m-%d %H:%M:%S").replace(
                                tzinfo=datetime.timezone.utc)
                            ages[k] = round((now_utc - ts).total_seconds()
                                            / 3600, 1)
                        except ValueError:
                            ages[k] = None
                        stale[k] = ages[k] is None or ages[k] > 48
                    is_stale = any(stale.values())
                    strict = params.get("strict", ["0"])[0] == "1"
                    code = 503 if (strict and is_stale) else 200
                    return self._send(code, {"ok": not is_stale,
                                             "clickhouse": True,
                                             "stale": is_stale,
                                             "stale_tables": stale,
                                             "ages_hours": ages,
                                             "freshness": fresh})
                except Exception as e:
                    log("health check failed: %r" % (e,))
                    return self._send(503, {"ok": False, "clickhouse": False})
            if path == "/api/stats":
                return self._send(200, q_stats(params))
            if path == "/api/insights":
                return self._send(200, q_insights(params))
            if path == "/api/facets":
                return self._send(200, q_facets(params))
            if path == "/api/search":
                return self._send(200, q_search(params))
            if path == "/api/graph":
                return self._send(200, q_graph(params))
            if path == "/api/closes_graph":
                return self._send(200, q_closes_graph(params))
            if path == "/api/retrigger_graph":
                return self._send(200, q_retrigger_graph(params))
            if path == "/api/retrigger_analytics":
                return self._send(200, q_retrigger_analytics(params))
            if path == "/api/commit_ci":
                return self._send(200, q_commit_ci(params))
            if path == "/api/action_runs":
                return self._send(200, q_action_runs(params))
            if path == "/api/pr":
                return self._send(200, q_pr(params))
            if path == "/api/workflows":
                return self._send(200, q_workflows(params))
            if path == "/api/timeline":
                return self._send(200, q_timeline(params))
            if path == "/api/analytics":
                return self._send(200, q_analytics(params))
            if path == "/api/export":
                return self._export(params)
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html")
            self._send(404, {"error": "not found"})
        except Exception as e:
            # details stay in the server log; clients get no version/host info
            log("500 on %s: %r" % (self.path[:160], e))
            try:
                self._send(500, {"error": "internal error - see server log"})
            except OSError:
                pass
        finally:
            _BUSY.release()


def q_commit_ci(params):
    """Commits vs CI activity: daily series (master commits, PR push
    commits, PR force pushes, ci_reports) + top PRs by CI triggers
    (commits + force pushes) in the period. Backport/cherry-pick/
    release PRs (~35% of PRs, they inflate the daily series) are excluded
    unless include_backports=1. GitHub caps commit lists at 250/PR -
    capped rows are flagged. Params: from/to, top (<=100), include_backports."""
    today = datetime.date.today()
    dto = params.get("to", [""])[0].strip()
    dfrom = params.get("from", [""])[0].strip()
    if not _DATE_RE.match(dto):
        dto = today.isoformat()
    if not _DATE_RE.match(dfrom):
        dfrom = (today - datetime.timedelta(days=89)).isoformat()
    d0 = datetime.date.fromisoformat(dfrom)
    d1 = datetime.date.fromisoformat(dto)
    if d1 < d0:
        d0, d1 = d1, d0
    truncated = (d1 - d0).days > 3650
    if truncated:
        d0 = d1 - datetime.timedelta(days=3650)
    top = min(_dig(params, "top", 30), 100)
    inc_bp = params.get("include_backports", ["0"])[0].strip() in ("1", "true", "yes")
    commit_cond = _in_range("committed_at", d0, d1)
    push_cond = _in_range("pushed_at", d0, d1)
    bp_cond = "1" if inc_bp else "pr_number NOT IN (%s)" % _BP_PRS
    event_cond = _in_range("at", d0, d1, utc=True)
    _, mc = ch_json("SELECT toYYYYMMDD(committed_at) AS d, count() "
                    "FROM commits FINAL WHERE %s GROUP BY d" % commit_cond)
    _, pc = ch_json("SELECT toYYYYMMDD(committed_at) AS d, "
                    "uniqExact((pr_number, oid)) FROM pr_commits FINAL "
                    "WHERE %s AND %s GROUP BY d" % (commit_cond, bp_cond))
    _, fp = ch_json("SELECT toYYYYMMDD(pushed_at) AS d, count() FROM "
                    "pr_force_pushes FINAL WHERE %s AND %s GROUP BY d"
                    % (push_cond, bp_cond))
    # CI reports come from the clickhouse-gh bot, so no bot filter here.
    _, cr = ch_json("SELECT toYYYYMMDD(at) AS d, count() FROM ci_events "
                    "FINAL WHERE %s AND event_type = 'ci_report' "
                    "GROUP BY d" % event_cond)
    # review: pushes that only merge master or are empty commits = restarts
    _, rp = ch_json("SELECT toYYYYMMDD(committed_at) AS d, count() "
                    "FROM pr_commits FINAL WHERE %s AND %s "
                    "AND (message = '' OR match(message, "
                    "'(?i)^Merge (branch|remote-tracking branch) .*master.*')) "
                    "GROUP BY d" % (commit_cond, bp_cond))

    def fmt(di):
        s = str(int(di))
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:])

    days = []
    dcur = d0
    while dcur <= d1:
        days.append(dcur.isoformat())
        dcur += datetime.timedelta(days=1)
    mcm = {fmt(r[0]): int(r[1]) for r in mc}
    pcm = {fmt(r[0]): int(r[1]) for r in pc}
    fpm = {fmt(r[0]): int(r[1]) for r in fp}
    crm = {fmt(r[0]): int(r[1]) for r in cr}
    rpm = {fmt(r[0]): int(r[1]) for r in rp}
    daily = [{"day": ds,
              "master_commits": mcm.get(ds, 0),
              "pr_commits": pcm.get(ds, 0),
              "force_pushes": fpm.get(ds, 0),
              "ci_reports": crm.get(ds, 0),
              "restart_push": rpm.get(ds, 0)} for ds in days]
    # Top PRs by CI triggers in the period: commits + force pushes.
    _, prs = ch_json("SELECT pr_number, countIf(k = 0) AS c, "
                     "countIf(k = 1) AS f FROM ("
                     "SELECT pr_number, 0 AS k FROM pr_commits FINAL "
                     "WHERE %s AND %s UNION ALL "
                     "SELECT pr_number, 1 AS k FROM pr_force_pushes FINAL "
                     "WHERE %s AND %s) GROUP BY pr_number "
                     "ORDER BY c + f DESC LIMIT %d"
                     % (commit_cond, bp_cond, push_cond, bp_cond, top * 3))
    in_list = ",".join(str(int(r[0])) for r in prs) or "0"
    _, evs = ch_json("SELECT pr_number, countIf(event_type = 'retrigger'), "
                     "countIf(event_type = 'ci_report') FROM ci_events FINAL "
                     "WHERE %s AND pr_number IN (%s) GROUP BY pr_number"
                     % (event_cond, in_list))
    evm = {int(r[0]): (int(r[1]), int(r[2])) for r in evs}
    _, metas = ch_json("SELECT number, title, state FROM pull_requests FINAL "
                       "WHERE number IN (%s)" % in_list)
    mmap = {int(m[0]): (m[1], m[2]) for m in metas}
    # the 250-commit cap is per PR across all time, not per period (F17)
    _, allc = ch_json("SELECT pr_number, count() FROM pr_commits FINAL "
                      "WHERE pr_number IN (%s) GROUP BY pr_number" % in_list)
    allc = {int(r[0]): int(r[1]) for r in allc}
    cands = []
    for r in prs:
        n, c, f = int(r[0]), int(r[1]), int(r[2])
        title, st = mmap.get(n, ("", ""))
        retr, rep = evm.get(n, (0, 0))
        cands.append({"pr_number": n, "commits": c, "force_pushes": f,
                      "triggers": c + f, "retr": retr, "reports": rep,
                      "capped": allc.get(n, 0) >= 250, "title": title,
                      "state": st})
    # review fix #2: sort by retrigger comments per push, then by volume
    cands.sort(key=lambda x: (-x["retr"] / max(x["triggers"], 1),
                              -x["triggers"]))
    top_prs = cands[:top]
    # say so when the chosen period begins before the CI reports exist
    _, dsq = ch_json("SELECT toString(minIf(at, event_type = 'ci_report')) "
                     "FROM ci_events FINAL")
    report_start = (str(dsq[0][0]) or "")[:10] if dsq and dsq[0][0] else None
    return {"days": days, "daily": daily, "top_prs": top_prs,
            "period": [d0.isoformat(), d1.isoformat()], "top": top,
            "period_truncated": truncated,
            "backports_excluded": not inc_bp,
            "report_start": report_start}


def q_action_runs(params):
    """True CI re-runs from GitHub Actions (run_attempt > 1) - ground
    truth vs the comment proxy. The Actions listing covers 2026-02-16+.
    Rows are exploded per PR link, so uniqExact(run_id) everywhere.
    PR links exist for only ~20-50% of runs (API limitation) -> top_prs
    is a lower bound. Params: from/to (UTC days), top (<=100), bots."""
    today = datetime.date.today()
    dto = params.get("to", [""])[0].strip()
    dfrom = params.get("from", [""])[0].strip()
    if not _DATE_RE.match(dto):
        dto = today.isoformat()
    if not _DATE_RE.match(dfrom):
        dfrom = (today - datetime.timedelta(days=89)).isoformat()
    d0 = datetime.date.fromisoformat(dfrom)
    d1 = datetime.date.fromisoformat(dto)
    if d1 < d0:
        d0, d1 = d1, d0
    truncated = (d1 - d0).days > 400
    if truncated:
        d0 = d1 - datetime.timedelta(days=400)
    top = min(_dig(params, "top", 30), 100)
    cond = _in_range("created_at", d0, d1, utc=True)
    bot = "(" + bot_cond(params) + ")"
    src = "(SELECT *, actor AS author FROM action_runs)"
    _, daily = ch_json("SELECT toYYYYMMDD(created_at) AS d, "
                       "uniqExact(run_id), "
                       "uniqExactIf(run_id, run_attempt > 1), "
                       "uniqExactIf(run_id, run_attempt > 1 AND %s), "
                       "uniqExactIf(run_id, run_attempt > 1 AND NOT %s) "
                       "FROM %s WHERE %s GROUP BY d ORDER BY d"
                       % (bot, bot, src, cond))
    _, users = ch_json("SELECT actor, uniqExact(run_id), "
                       "uniqExactIf(run_id, run_attempt > 1), any(%s) "
                       "FROM %s WHERE %s GROUP BY actor "
                       "ORDER BY uniqExactIf(run_id, run_attempt > 1) DESC, "
                       "uniqExact(run_id) DESC LIMIT %d"
                       % (bot, src, cond, top))
    _, prs = ch_json("SELECT pr_number, uniqExact(run_id), "
                     "uniqExactIf(run_id, run_attempt > 1) FROM %s "
                     "WHERE %s AND pr_number > 0 GROUP BY pr_number "
                     "ORDER BY uniqExactIf(run_id, run_attempt > 1) DESC, "
                     "uniqExact(run_id) DESC LIMIT %d" % (src, cond, top))
    in_list = ",".join(str(int(r[0])) for r in prs) or "0"
    _, metas = ch_json("SELECT number, title, state FROM pull_requests FINAL "
                       "WHERE number IN (%s)" % in_list)
    mmap = {int(m[0]): (m[1], m[2]) for m in metas}
    _, cov = ch_json("SELECT uniqExactIf(run_id, pr_number > 0), "
                     "uniqExact(run_id), uniqExact(actor) "
                     "FROM %s WHERE %s" % (src, cond))
    mapped = int(cov[0][0]) if cov and cov[0] else 0
    allr = int(cov[0][1]) if cov and cov[0] else 0
    nusers = int(cov[0][2]) if cov and cov[0] else 0

    def fmt(di):
        s = str(int(di))
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:])

    dmap = {fmt(r[0]): (int(r[1]), int(r[2]), int(r[3]), int(r[4]))
            for r in daily}
    days = []
    dcur = d0
    while dcur <= d1:
        days.append(dcur.isoformat())
        dcur += datetime.timedelta(days=1)
    dly = [{"day": ds, "runs": dmap.get(ds, (0, 0, 0, 0))[0],
            "reruns": dmap.get(ds, (0, 0, 0, 0))[1],
            "reruns_bot": dmap.get(ds, (0, 0, 0, 0))[2],
            "reruns_human": dmap.get(ds, (0, 0, 0, 0))[3]} for ds in days]
    trunc_days = []
    mp = os.path.join(HERE, "data_actions", "day_meta.jsonl")
    if os.path.exists(mp):
        with open(mp) as f:
            for line in f:
                try:
                    m = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if int(m.get("truncated_missing") or 0) > 0 \
                        and d0.isoformat() <= m.get("day", "") <= d1.isoformat():
                    trunc_days.append({"day": m["day"],
                                       "truncated_missing": int(m["truncated_missing"])})
    top_prs = [{"pr_number": int(r[0]), "runs": int(r[1]),
                "reruns": int(r[2]),
                "title": mmap.get(int(r[0]), ("", ""))[0],
                "state": mmap.get(int(r[0]), ("", ""))[1]} for r in prs]
    urows = [{"actor": r[0], "runs": int(r[1]), "reruns": int(r[2]),
              "is_bot": bool(int(r[3]))} for r in users]
    return {"days": days, "daily": dly, "top_prs": top_prs,
            "users": urows,
            "period": [d0.isoformat(), d1.isoformat()],
            "period_truncated": truncated,
            "total_runs": sum(x["runs"] for x in dly),
            "total_reruns": sum(x["reruns"] for x in dly),
            "reruns_bot": sum(x["reruns_bot"] for x in dly),
            "reruns_human": sum(x["reruns_human"] for x in dly),
            "nusers": nusers, "mapped_runs": mapped, "all_runs": allr,
            "first_day": "2026-02-16", "truncated_days": trunc_days}


def q_pr(params):
    """Per-PR drill-down (N1): meta, commits, force pushes, CI events,
    Actions attempts and closing links for one PR number."""
    num = params.get("number", [""])[0].strip()
    if not re.fullmatch(r"[0-9]{1,10}", num):
        return {"error": "bad number"}
    num = int(num)
    _, rows = ch_json(
        "SELECT number, title, state, author, draft, created_at, merged_at, "
        "closed_at, labels, base, head, comments FROM pull_requests FINAL "
        "WHERE number = %d" % num)
    if not rows:
        return {"error": "PR #%d not found" % num, "not_found": True}
    r = rows[0]
    pr = {"number": int(r[0]), "title": r[1], "state": r[2], "author": r[3],
          "draft": bool(r[4]), "created_at": str(r[5]),
          "merged_at": str(r[6]) if r[6] else None,
          "closed_at": str(r[7]) if r[7] else None,
          "labels": list(r[8] or []), "base": r[9], "head": r[10],
          "comments": int(r[11])}
    _, ncr = ch_json("SELECT count() FROM pr_commits FINAL "
                     "WHERE pr_number = %d" % num)
    _, cr = ch_json("SELECT oid, committed_at, author_login, message "
                    "FROM pr_commits FINAL WHERE pr_number = %d "
                    "ORDER BY committed_at DESC LIMIT 10" % num)
    _, nfr = ch_json("SELECT count() FROM pr_force_pushes FINAL "
                     "WHERE pr_number = %d" % num)
    _, fr = ch_json("SELECT pushed_at, actor, after_oid, after_committed_at "
                    "FROM pr_force_pushes FINAL WHERE pr_number = %d "
                    "ORDER BY pushed_at DESC LIMIT 10" % num)
    _, ci = ch_json("SELECT event_type, author, at, phrase, url "
                    "FROM ci_events FINAL WHERE pr_number = %d "
                    "ORDER BY at DESC LIMIT 15" % num)
    _, ar = ch_json("SELECT uniqExact(run_id), countIf(run_attempt > 1), "
                    "max(run_attempt) FROM action_runs FINAL "
                    "WHERE pr_number = %d" % num)
    _, runs = ch_json("SELECT run_number, run_attempt, workflow, status, "
                      "conclusion, actor, created_at, url FROM action_runs FINAL "
                      "WHERE pr_number = %d ORDER BY created_at DESC LIMIT 15"
                      % num)
    _, cl = ch_json("SELECT issue_number FROM closes_edges FINAL "
                    "WHERE pr_number = %d ORDER BY issue_number" % num)
    return {
        "pr": pr,
        "commits": {"count": int(ncr[0][0]),
                    "recent": [{"oid": a[:10], "committed_at": str(b),
                                "author": c, "message": d}
                               for a, b, c, d in cr]},
        "force_pushes": {"count": int(nfr[0][0]),
                         "recent": [{"pushed_at": str(a), "actor": b,
                                     "after_oid": c[:10],
                                     "after_committed_at": str(d)}
                                    for a, b, c, d in fr]},
        "ci_events": [{"type": a, "author": b, "at": str(c),
                       "phrase": d, "url": e} for a, b, c, d, e in ci],
        "actions": {"runs": int(ar[0][0]), "reruns": int(ar[0][1]),
                    "max_attempt": int(ar[0][2]),
                    "recent": [{"run_number": int(a), "attempt": int(b),
                                "workflow": c, "status": d, "conclusion": e,
                                "actor": f, "created_at": str(g), "url": h}
                               for a, b, c, d, e, f, g, h in runs]},
        "closes": [int(x[0]) for x in cl],
    }


def q_workflows(params):
    """Flaky-workflow leaderboard (N2): re-run rate and attempt-1 failure
    rate per workflow from action_runs. Params: from/to (UTC days, default
    last 90), top (<=50)."""
    today = datetime.date.today()
    dto = params.get("to", [""])[0].strip()
    dfrom = params.get("from", [""])[0].strip()
    if not _DATE_RE.match(dto):
        dto = today.isoformat()
    if not _DATE_RE.match(dfrom):
        dfrom = (today - datetime.timedelta(days=89)).isoformat()
    d0 = datetime.date.fromisoformat(dfrom)
    d1 = datetime.date.fromisoformat(dto)
    if d1 < d0:
        d0, d1 = d1, d0
    truncated = (d1 - d0).days > 400
    if truncated:
        d0 = d1 - datetime.timedelta(days=400)
    top = min(_dig(params, "top", 15), 50)
    cond = _in_range("created_at", d0, d1, utc=True)
    _, rows = ch_json(
        "SELECT workflow, uniqExact(run_id), "
        "uniqExactIf(run_id, run_attempt > 1), "
        "uniqExactIf(run_id, run_attempt = 1 AND conclusion = 'failure'), "
        "uniqExactIf(run_id, run_attempt = 1), max(run_attempt) "
        "FROM action_runs FINAL WHERE %s GROUP BY workflow "
        "ORDER BY uniqExactIf(run_id, run_attempt > 1) DESC LIMIT %d"
        % (cond, top))
    out = []
    for w, runs, rer, fail, a1, mx in rows:
        runs, rer, fail, a1, mx = int(runs), int(rer), int(fail), int(a1), int(mx)
        out.append({"workflow": w, "runs": runs, "reruns": rer,
                    "rerun_rate": round(rer / runs, 3) if runs else 0,
                    "a1_fail_rate": round(fail / a1, 3) if a1 else 0,
                    "a1": a1, "max_attempt": mx})
    return {"period": [d0.isoformat(), d1.isoformat()],
            "period_truncated": truncated, "workflows": out}


def main():
    host = os.environ.get("GH_GRAPH_HOST", "0.0.0.0")
    srv = _Server((host, PORT), Handler)
    print("gh-graph server on %s:%d" % (host, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()