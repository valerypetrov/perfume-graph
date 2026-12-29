#!/usr/bin/env python3
"""Live graph server: serves the Fragrantica hybrid graph and proxies ClickHouse.

The browser cannot talk to ClickHouse directly (CORS + exposing :8123 would let
anyone run arbitrary queries), so this thin server sits in front and returns JSON:

  GET /              graph HTML. The force-graph payload (top-500 per direction +
                     "smells like" edges) is queried from ClickHouse and embedded
                     into base-graph-template.html (__DATA__), cached for TTL s.
  GET /api/cloud     all 140k perfumes as typed-array columns (gzip) — nodes
                     plus "smells like" edges (votes>=2) for the LOD graph view;
                     cached for TTL s.
  GET /api/notes     top perfume notes by popularity (sidebar chip suggestions).
  GET /api/note_filter?q=...&notes=A&notes=B
                     ids of perfumes whose notes match: q = ANY query token
                     (case-insensitive substring over top/middle/base/flat notes);
                     notes = repeated params, exact full-note matches AND-ed
                     (chip multi-select intersects).
                     gzip, small bounded cache.
  GET /api/note_perfumes?q=...&notes=...
                     force-graph payload (nodes+edges) for note matches <= 5000.
  GET /api/families   scent families: communities over up-voted "reminds" edges
                     (offline build_families.py), size + most-voted member.
  GET /api/family_perfumes?name=...
                     force-graph payload (nodes+edges) for one family's members.
  GET /search        perfume search page (browse UI: search + facets + detail).
  GET /api/facets    global facet lists (brands/notes/accords/perfumers/genders/dirs).
  GET /api/suggest?type=&q=
                     autocomplete for one facet (brands/notes/accords/perfumers).
  GET /api/search    search + filter + sort + paginate the full 140k base.
  GET /api/perfume?id=
                    full detail row + "smells like" / "also liked" carousels.
  GET /api/similar_ex?anchor=&not_family=&not_brand=&not_note=&limit=
                    «Like this, but…» — reminds neighbours of the anchor minus
                    one family/house/note exclusion; dropdown option counts.
  GET /api/path?a=&b=
                    shortest connection chain between two perfumes through the
                    community graph (reminds + also_liked edges, both directions).
  GET /api/pair?a=&b=   "why similar" explainer for one pair (votes in both
                    directions, notes per pyramid tier, shared accords).
  GET /api/health   liveness + ClickHouse reachability + row count.
  GET /api/metrics  Prometheus text counters (cache hit rates, status classes).
  GET /api/snapshot  {"built": "YYYY-MM-DD"}
  GET /api/refresh   (POST since review-7 #9) clears the in-memory cache.
  GET /api/playground/schema
                    the four SELECT-able tables: column structure + row counts.
  GET /static/<file>  immutable per-snapshot pack files (manifest.json is
                    no-cache; cloud/force .gz carry max-age=1y immutable).
  GET /compare + /api/compare_houses?brands=A,B
                    house-vs-house: decades, direction mix, signature notes,
                    cosine-similar houses (bounded cache).
  GET /api/status    pipeline liveness for the site-wide banner.
  GET /api/random /api/lookup /api/desc /api/neighbors /api/recommend
                    /api/occasion /api/wear_today /api/opinion_phrases.
  GET /api/export.csv /api/result_stats /api/similar_batch
                    /api/snapshot_diff /api/note_trend /api/note_shifts
                    /api/brand /api/perfumer.
  GET /timeline /analytics /playground /brand/<name>
                    /note/<name> /perfumer/<name> — page UIs (templates are
                    read per request; see the *_TPL constants).
  POST /api/playground  {"sql": "SELECT ..."} — read-only SQL, double-walled
                    (app validator + ClickHouse readonly user/quota).

Run:  python3 graph_server.py [port]     (default 8090, binds 0.0.0.0)
"""
import http.client
import http.server
import socketserver
import json
import gzip
import csv
import hashlib
import math
import random
import struct
import zlib
import io
import subprocess
import time
import sys
import os
import secrets
import select
import socket
import threading
import unicodedata
import urllib.parse
import urllib.request
import urllib.error
from collections import OrderedDict
import re
import traceback
import array

BASE = os.path.dirname(os.path.abspath(__file__))
TPL = os.path.join(BASE, 'base-graph-template.html')
SEARCH_TPL = os.path.join(BASE, 'search-template.html')
TIMELINE_TPL = os.path.join(BASE, 'timeline-template.html')
ANALYTICS_TPL = os.path.join(BASE, 'analytics-template.html')
BRAND_TPL = os.path.join(BASE, 'brand-template.html')
PLAYGROUND_TPL = os.path.join(BASE, 'playground-template.html')
NOTE_TPL = os.path.join(BASE, 'note-template.html')
COMPARE_TPL = os.path.join(BASE, 'compare-template.html')
GIFT_TPL = os.path.join(BASE, 'gift-template.html')
TTL = 300  # seconds; ClickHouse data is a daily snapshot, so this is plenty
# review-4 F1/F9: hard staleness cap — with the snapshot tag unchanged, a
# manual CH surgery must not keep aggregates/force-page stale forever;
# /api/refresh still invalidates everything instantly
AGG_MAX_AGE = 900
START_TS = time.time()
_ch_local = threading.local()   # per-thread keep-alive connection for ch()

# direction / gender are stored canonically (RU direction labels, EN gender);
# the cloud payload ships them as small integer indices to keep the JSON compact.
DIR_ORDER = ['восточный', 'цветочный', 'фужерный', 'древесный', 'гурманский',
             'кожаный', 'шипр', 'свежий', 'другое']
DIR_IDX = {d: i for i, d in enumerate(DIR_ORDER)}
GENDER_IDX = {'female': 0, 'male': 1, 'unisex': 2}

# Routes whose data only changes with the daily snapshot (or with content, via
# the body hash): served with a snapshot-keyed weak ETag + max-age=600 instead
# of no-store (review server-misc). Excluded: playground (POST), health, cloud
# (own etag), export.csv (attachment), desc (own max-age), refresh.
_CACHE_PATHS = {'/', '/search', '/timeline', '/analytics', '/playground', '/compare',
                '/gift',
                '/api/search', '/api/result_stats', '/api/facets', '/api/suggest',
                '/api/perfume', '/api/timeline', '/api/analytics', '/api/note_trend',
                '/api/note_shifts', '/api/compare_houses',
                '/api/opinion_phrases', '/api/wear_today', '/api/brand',
                '/api/perfumer', '/api/neighbors', '/api/similar_batch',
                '/api/perfume_batch',
                '/api/search_relax', '/api/collection_history',
                '/api/similar_ex',
                '/api/lookup', '/api/notes', '/api/note',
                '/api/occasion', '/api/recommend', '/api/path', '/api/snapshot_diff',
                '/api/families', '/api/family_perfumes'}


API_PASS_FILE = os.environ.get('PERFUME_API_PASS_FILE',
                               os.path.expanduser('~/.perfume-graph/api.pass'))


def _api_headers():
    """Review-3: run as the dedicated loopback-only 'api' ClickHouse user
    instead of the password-less default; fall back to default when the pass
    file is absent so a fresh checkout still works."""
    try:
        with open(API_PASS_FILE, encoding='utf-8') as f:
            pwd = f.read().strip()
        if pwd:
            return {'X-ClickHouse-User': 'api', 'X-ClickHouse-Key': pwd}
    except OSError:
        pass
    return None


def ch(sql):
    """Query ClickHouse over HTTP with a per-thread keep-alive connection.

    The old `clickhouse client` subprocess paid ~285 ms of process startup
    per query (9 sequential queries = a 2+ s uncached perfume page); HTTP to
    127.0.0.1:8123 runs 2-13 ms. Thread-local connections survive across
    requests; a stale socket is retried once on a fresh connection.
    max_execution_time caps a stuck query instead of the old 900 s subprocess
    timeout holding the handler thread."""
    conn = getattr(_ch_local, 'conn', None)
    if conn is None:
        conn = http.client.HTTPConnection('127.0.0.1', 8123, timeout=300)
        _ch_local.conn = conn
    qs = '/?database=fragrantica&default_format=JSONEachRow'
    hdrs = _api_headers() or {}
    for attempt in (0, 1):
        try:
            conn.request('POST', qs, body=sql.encode('utf-8'), headers=hdrs)
            r = conn.getresponse()
            out = r.read().decode('utf-8', 'replace')   # never split a multi-byte char
            if r.status != 200:
                raise RuntimeError('CH error: ' + out[:1500])
            return [json.loads(l) for l in out.splitlines() if l.strip()]
        except socket.timeout:
            # review-9 P2-23: a query that outlived the socket timeout is slow,
            # not a stale connection — retrying would just hold the thread again
            try:
                conn.close()
            except OSError:
                pass
            _ch_local.conn = None
            raise RuntimeError('CH query timed out (socket limit)')
        except (http.client.HTTPException, OSError) as e:
            try:
                conn.close()
            except OSError:
                pass
            _ch_local.conn = None
            if attempt:
                raise RuntimeError('CH transport error: %s' % e)
            conn = http.client.HTTPConnection('127.0.0.1', 8123, timeout=300)
            _ch_local.conn = conn


_chc_local = threading.local()


def ch_comments(sql):
    """Query the fragrantica_comments DB (reviews) over HTTP as the api user.
    Same keep-alive pattern as ch(); separate database, separate connection."""
    conn = getattr(_chc_local, 'conn', None)
    if conn is None:
        conn = http.client.HTTPConnection('127.0.0.1', 8123, timeout=120)
        _chc_local.conn = conn
    qs = '/?database=fragrantica_comments&default_format=JSONEachRow'
    hdrs = _api_headers() or {}
    for attempt in (0, 1):
        try:
            conn.request('POST', qs, body=sql.encode('utf-8'), headers=hdrs)
            r = conn.getresponse()
            out = r.read().decode('utf-8', 'replace')
            if r.status != 200:
                raise RuntimeError('CH error: ' + out[:1500])
            return [json.loads(l) for l in out.splitlines() if l.strip()]
        except (http.client.HTTPException, OSError) as e:
            try:
                conn.close()
            except OSError:
                pass
            _chc_local.conn = None
            if attempt:
                raise RuntimeError('CH transport error: %s' % e)
            conn = http.client.HTTPConnection('127.0.0.1', 8123, timeout=120)
            _chc_local.conn = conn
    raise RuntimeError('CH transport error')


# ---- SQL playground: two hard walls ----------------------------------------
# Wall 1 (here): validator (keywords/functions/tables), per-IP token bucket,
#   body size caps, concurrency semaphore, audit log.
# Wall 2 (ClickHouse): user "playground" — SELECT granted on exactly four
#   tables, readonly=1 profile (15 s, 50 M rows read, 2000 result rows),
#   hourly quota, HOST-restricted to 127.0.0.1/::1. Even a bypassed validator
#   cannot write, change settings, or touch anything but the four tables.
# Password: ~/.perfume-graph/playground.pass (0600, outside the repo).
PG_PASS_FILE = os.environ.get('PLAYGROUND_PASS_FILE',
                              os.path.expanduser('~/.perfume-graph/playground.pass'))
# review-7 #2: the audit log path must exist on Linux too — ~/Library/Logs is
# macOS-only, and on a VPS the service home is /opt/perfume-graph
if sys.platform == 'darwin':
    PG_LOG = os.path.expanduser('~/Library/Logs/perfume-graph-playground.log')
else:
    PG_LOG = os.path.expanduser('~/.perfume-graph/playground.log')
try:
    os.makedirs(os.path.dirname(PG_LOG), exist_ok=True)
except OSError:
    pass  # audit is best-effort; _pg_audit already swallows write errors
PG_TABLES = {'fragrances', 'fragrance_similar', 'fragrance_snapshots', 'perfume_opinions'}
PG_MAX_SQL = 4096
PG_MAX_BODY = 8192
PG_BURST = 10            # token bucket: burst + steady refill per client IP
PG_REFILL = 1.0 / 3.0    # tokens/sec (~20/min)
# review-7 #9: cap the bucket map (spoofed XFF entries cannot grow it forever)
# and give each IP an hourly budget below the shared 300/h playground quota,
# so one user cannot exhaust it for everyone
PG_MAX_BUCKETS = 4096
PG_HOUR_BUDGET = 100
PG_MAX_CONCURRENT = 2

_pg_sem = threading.BoundedSemaphore(PG_MAX_CONCURRENT)
_pg_buckets = {}
_pg_buckets_lock = threading.Lock()
_PG_LIT = re.compile(r"'(?:[^'\\]|\\.)*'")
_PG_BANNED = re.compile(
    r'\b(?:INSERT|UPDATE|DELETE|DROP|CREATE|ALTER|RENAME|EXCHANGE|ATTACH|DETACH|'
    r'TRUNCATE|OPTIMIZE|GRANT|REVOKE|KILL|SYSTEM|SHOW|USE|SET|SETTINGS|DESCRIBE|'
    r'VALUES|INTO|TEMPORARY|TEMP|BACKUP|RESTORE|FREEZE|UNFREEZE|SLEEP|'
    r'EXECUTABLE)\b', re.IGNORECASE)
# Engine/connection table functions and row generators. Bare words like url,
# file, database or table are NOT banned here — they are legitimate column
# names and aliases (fragrances.url, "AS database"); the "(" forms below are
# what actually matter, and ClickHouse-side grants are the real wall.
_PG_BAD_FUNC = re.compile(
    r'\b(?:url|file|s3|s3Cluster|urlCluster|fileCluster|remote|remoteSecure|mysql|'
    r'mysqlCluster|postgres|postgresCluster|jdbc|odbc|hdfs|input|zip|gzip|redis|'
    r'mongodb|kafka|rabbitmq|nats|executable|executablePool|clusterAllReplicas|'
    r'azureCluster|elastic|numbers|numbers_mt|numbersMutable|zeros|zeros_mt|'
    r'generateRandom|generate_series|merge|view|cluster|loop)\s*\(', re.IGNORECASE)
_PG_CLAUSE_STOP = re.compile(
    r'\b(?:WHERE|GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|UNION\s+ALL|UNION|WINDOW|'
    r'SETTINGS|FORMAT|INTO\s+OUTFILE)\b', re.IGNORECASE)
_PG_FORMAT = re.compile(
    r'\bFORMAT\s+(?:JSON|TSV|CSV|Tab|Pretty|Null|Row|Values|XML|CapnProto|MsgPack|'
    r'BSON|Arrow|Parquet|ORC|Avro|Protobuf|RegEx|Prometheus|Custom|Markdown|HTML|'
    r'Compact|Block|One|Vertical|Equal|Linear|Pass|Hive|SQLite|ODBC|JDBC|MongoDB|'
    r'Space|JSONCompact|JSONColumns|JSONEachRow|JSONStrings|JSONStream|SingleRow)\b',
    re.IGNORECASE)
# review-3: ClickHouse errors that leaked internals (version, host) or confused
# users — mapped to plain text before they reach the browser (audit keeps raw).
_PG_ERR_MAP = {
    '396': 'result exceeds the server\'s 2,000-row cap — a LIMIT above 2000 will not fit; aggregate or narrow the rows',
    '159': 'query exceeded the 15 s limit — narrow the scan or aggregate',
    '158': 'server limit reached — narrow the query (WHERE, LIMIT, aggregate)',
    '241': 'query aborted by server limits — narrow the query',
    # review-7: a bad/missing {name} parameter showed the raw "Code: 457"
    '457': 'query parameter problem — a {placeholder} was not set or had the wrong type; check the params panel',
    # this CH build answers UNKNOWN_QUERY_PARAMETER with 456
    '456': 'query parameter problem — a {placeholder} was not set or had the wrong type; check the params panel',
    # Claude review P2 #8: ACCESS_DENIED — a table the playground user has no
    # grant for; without a mapping the raw text (incl. the CH user name) leaks
    '497': 'table not allowed — the playground user may only read the catalogue tables',
}


def _pg_password():
    try:
        with open(PG_PASS_FILE, encoding='utf-8') as f:
            return f.read().strip() or None
    except OSError:
        return None


def validate_playground_sql(q):
    """Wall 1. Returns None when allowed, else a rejection reason. A friendly
    pre-check only — string literals are stripped before every scan so searching
    for words like 'update' or symbols like '#' inside text values does not
    false-positive. The real wall is the ClickHouse user (readonly profile +
    SELECT grants on the four tables only)."""
    if len(q) > PG_MAX_SQL:
        return 'query too long (max %d chars)' % PG_MAX_SQL
    if any(ord(c) < 32 and c not in '\n\t\r' for c in q):
        return 'control characters are not allowed'
    if not re.match(r'\s*(?:SELECT|WITH)\b', q, re.IGNORECASE):
        return 'only SELECT / WITH ... SELECT queries are allowed'
    q2 = _PG_LIT.sub("''", q)
    # comment/separator check runs on the literal-stripped text: LIKE '%#%'
    # and '--' inside a string are data, not comments (review r2-pg).
    if any(t in q2 for t in (';', '--', '/*', '*/')):
        return 'comments and statement separators (; -- /*) are not allowed'
    m = _PG_BANNED.search(q2)
    if m:
        return 'forbidden keyword: %s' % m.group(0).upper()
    m = _PG_BAD_FUNC.search(q2)
    if m:
        return 'forbidden function: %s' % m.group(0).strip().rstrip('(')
    m = _PG_FORMAT.search(q2)
    if m:
        return 'FORMAT clause is not allowed'
    ok = PG_TABLES | {'fragrantica.' + t for t in PG_TABLES}
    aliases = {m.group(1).lower() for m in re.finditer(r'\b([A-Za-z_]\w*)\s+AS\s*\(', q2)}
    # Claude review P2 #8: each FROM/JOIN gets its OWN 120-char window — the
    # old pattern consumed the window, so a JOIN or subquery inside it was
    # never scanned ("FROM fragrances f JOIN numbers_mt(1e9) n ON 1" passed)
    for m in re.finditer(r'\b(?:FROM|JOIN)\b', q2, re.IGNORECASE | re.DOTALL):
        if m.group(0).upper() == 'JOIN':
            _prev = [w.upper() for w in re.findall(r'[A-Za-z_]+', q2[:m.start()])][-2:]
            if _prev and _prev[-1] == 'ARRAY':
                continue   # ARRAY JOIN / LEFT ARRAY JOIN expand an array column, not a table
            # a bare "LEFT JOIN" is an outer join — it must be table-checked
        window = q2[m.end():m.end() + 120]
        _cs = _PG_CLAUSE_STOP.search(window)
        if _cs:
            window = window[:_cs.start()]
        # review-3: comma joins ("FROM a, b") used to check only the first
        # identifier — every top-level part of the join list is validated now
        # (depth tracking keeps commas inside arrayExists(f(x, y), col) whole;
        # grants remain the real wall for quoted names)
        parts, depth, cur = [], 0, ''
        for c in window:
            if c == '(':
                depth += 1
            elif c == ')':
                depth = max(0, depth - 1)
            if c == ',' and depth == 0:
                parts.append(cur)
                cur = ''
            else:
                cur += c
        parts.append(cur)
        for part in parts:
            rest = part.lstrip()
            if rest.startswith('('):
                continue  # subquery
            tm = re.match(r'`?([A-Za-z_][\w.]*)`?', rest)
            if not tm:
                continue
            t = tm.group(1).lower()
            if t not in ok and t not in aliases:
                return ('table not allowed: %s (allowed: %s)'
                        % (tm.group(1), ', '.join(sorted(PG_TABLES))))
    return None


def _pg_allow(ip):
    """None = allowed, else the friendly deny reason (review-7 #9: burst
    bucket + per-IP hourly budget + a capped map)."""
    now = time.time()
    with _pg_buckets_lock:
        if ip not in _pg_buckets and len(_pg_buckets) >= PG_MAX_BUCKETS:
            # drop fully-refilled (idle) buckets first, then the oldest
            cutoff = now - PG_BURST / PG_REFILL
            for k in [k for k, b in _pg_buckets.items() if now - b[1] > cutoff]:
                del _pg_buckets[k]
            while len(_pg_buckets) >= PG_MAX_BUCKETS:
                _pg_buckets.pop(next(iter(_pg_buckets)))
        b = _pg_buckets.get(ip)
        if b is None:
            _pg_buckets[ip] = [PG_BURST - 1, now, 1, now]
            return None
        tokens, ts, hc, hs = b
        if now - hs >= 3600:
            hc, hs = 0, now
        tokens = min(PG_BURST, tokens + (now - ts) * PG_REFILL)
        if hc >= PG_HOUR_BUDGET:
            _pg_buckets[ip] = [tokens, now, hc, hs]
            return 'hourly query budget reached — try again later'
        if tokens < 1:
            _pg_buckets[ip] = [tokens, now, hc, hs]
            return 'rate limit reached — slow down'
        _pg_buckets[ip] = [tokens - 1, now, hc + 1, hs]
        return None


def _pg_audit(ip, sql, status, rows, ms, err=None):
    try:
        with open(PG_LOG, 'a', encoding='utf-8') as f:
            rec = {'ts': round(time.time(), 3), 'ip': ip, 'status': status,
                   'rows': rows, 'ms': ms,
                   'sql': ' '.join(sql.split())[:300]}
            if err:
                rec['err'] = err[:300]
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except OSError:
        pass


def ch_playground(sql, pwd, params=None, qid=None):
    """Wall 2. Runs as the locked-down ClickHouse user; the server-side profile
    enforces readonly=1, 15 s, 50 M rows read, 2100 result rows and an hourly
    quota regardless of what wall 1 let through. HTTP interface with credential
    headers: the native CLI's password handshake rejects every non-empty
    password on this CH 26.11 pair while HTTP accepts the same creds
    (verified 2026-12), so the CLI subprocess cannot be used here.
    review-3 feature 9: `params` fills {name:Type} query placeholders via
    param_<name> URL args; the X-ClickHouse-Summary header is returned for
    run stats. review-7: `qid` tags the query so a client abort can
    KILL QUERY it (see _pg_kill)."""
    qd = {'database': 'fragrantica', 'default_format': 'JSONCompact',
          'wait_end_of_query': '1'}
    if qid:
        qd['query_id'] = qid
    for k, v in (params or {}).items():
        if re.fullmatch(r'\w{1,40}', str(k)):
            qd['param_' + str(k)] = str(v)[:2000]
    qs = urllib.parse.urlencode(qd)
    req = urllib.request.Request('http://127.0.0.1:8123/?' + qs, data=sql.encode('utf-8'),
                                 headers={'X-ClickHouse-User': 'playground',
                                          'X-ClickHouse-Key': pwd})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            out = r.read().decode('utf-8', 'replace')
            summary = r.headers.get('X-ClickHouse-Summary') or ''
    except urllib.error.HTTPError as e:
        raise RuntimeError(' '.join(e.read().decode('utf-8', 'replace').split())[:500])
    except urllib.error.URLError as e:
        # review-3: TimeoutError is NOT wrapped — it propagates so the handler
        # can answer 408 (the old subprocess.TimeoutExpired branch was dead)
        raise RuntimeError('CH transport error: %s' % getattr(e, 'reason', e))
    if not out.strip():
        return {'meta': [], 'data': [], 'rows': 0, 'summary': summary}
    try:
        obj = json.loads(out)
    except ValueError:
        raise RuntimeError('CH returned a malformed response')
    return {'meta': [c.get('name', '') for c in obj.get('meta', [])],
            'data': obj.get('data', []),
            'rows': obj.get('rows', len(obj.get('data', []))),
            'summary': summary}


def _pg_kill(qid):
    """review-7: cancel stopped the browser but the query kept running on CH
    and held 1 of the 2 slots — KILL QUERY frees it at once. Best-effort:
    the 15 s profile cap is the backstop. Runs as the loopback default user
    (the api/playground accounts are readonly and cannot kill)."""
    try:
        req = urllib.request.Request('http://127.0.0.1:8123/?database=fragrantica',
                                     data=("KILL QUERY WHERE query_id = '%s'" % qid).encode('utf-8'))
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except Exception:
        pass


# ---- playground schema: the four SELECT-able tables --------------------------
# Column structure (DESCRIBE) + live row counts, metadata-only on the admin
# connection. Cached; /api/refresh drops it. The page lists these tables
# instead of guardrail prose — the walls stay enforced server-side either way.
_pg_schema_cache = {'v': None}


def pg_schema():
    v = _pg_schema_cache['v']    # cycle-4: single read — _do_refresh clears the
    if v is None:                # global between check and return (TOCTOU→None)
        gen = _cache_gen          # cycle-2 P2-2: capture before the build
        out = []
        for t in sorted(PG_TABLES):
            cols = [{'name': r['name'], 'type': r['type']}
                    for r in ch('DESCRIBE TABLE ' + t)]
            n = ch('SELECT count() AS n FROM ' + t)[0]['n']
            out.append({'name': t, 'rows': n, 'columns': cols})
        # cycle-2 P2-2 + cycle-3 P2-3: a refresh landing mid-build clears the
        # cache; republishing the pre-refresh `out` would resurrect stale schema
        # under a same-day tag — check AND publish under the refresh's lock
        with _cache_lock:
            if _cache_gen == gen:
                _pg_schema_cache['v'] = out
        return out
    return v


def _wilson(up, down):
    """Wilson lower bound of up/(up+down) at z=1.96. Ranks 'smells like' edges
    by confident agreement: down-votes drag the score down instead of adding
    to it (review P1 — raw up+down counted hostility as similarity)."""
    n = up + down
    if n <= 0:
        return 0.0
    p = up / n
    z = 1.96
    return max(0.0, (p + z * z / (2 * n)
                     - z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n))
                    / (1 + z * z / n))


# Review P2: (have+had)/rating_votes >= 0.6 separates real top-rated entries
# (measured 1.4-2.7) from troll-voted novelties (0.22-0.37). Applied to rating
# sorts and leaderboards only.
_TROLL_GATE = ("ifNull(rating_votes,0) >= 1 AND "
               "10 * (ifNull(have,0) + ifNull(had,0)) >= 6 * ifNull(rating_votes,0)")

# Review: near-identical opinion phrases ("Long-lasting" in 5 variants,
# "Expensive" in ~9) stay separate. Canonical form: lowercase, alnum+Cyrillic
# only, whitespace collapsed — used for grouping AND for the say= filter so
# the chips and the filter always describe the same merged set.
_PNORM = ("trimBoth(replaceRegexpAll(replaceRegexpAll(lowerUTF8(text),"
          " '[^a-z0-9\u0430-\u0451]+', ' '), ' +', ' '))")


def _pnorm_py(s):
    """Python twin of _PNORM — the say= filter must group phrases the same way."""
    import re as _re
    return _re.sub(' +', ' ', _re.sub('[^a-z0-9\u0430-\u0451]+', ' ', s.lower())).strip()


# Review FIX7 / Analytics: near-identical opinion phrases still split after
# _PNORM ("Long-lasting (8+ hours)" vs "Long-lasting" vs "Long-lasting scent").
# Cluster the top phrases by token containment (>= 0.6 of the shorter token
# set) and merge counts into the most frequent form.
def _merge_phrases(kind, limit=24, pool=400):
    rows = ch(f"SELECT argMax(text, up_votes+down_votes) AS t, count() AS c,"
              f" sum(up_votes)-sum(down_votes) AS net, sum(up_votes)+sum(down_votes) AS n"
              f" FROM perfume_opinions WHERE kind = '{kind}' GROUP BY {_PNORM}"
              f" ORDER BY c DESC, net DESC LIMIT {int(pool)}")
    # generic words carry no discriminating power: "Good for summer" and
    # "Good for winter" must not merge on 'good'/'for' alone
    _STOP = {'good', 'for', 'the', 'a', 'an', 'and', 'of', 'to', 'in', 'on',
             'with', 'very', 'really', 'just', 'quite', 'so', 'it', 'is',
             'this', 'that', 'my', 'me', 'i', 'we', 'you', 'your', 'they',
             'them', 'are', 'was', 'were', 'be', 'been', 'has', 'have',
             'had', 'can', 'could', 'will', 'would', 'should', 'but', 'at',
             'by', 'from', 'as', 'all', 'any', 'both', 'each', 'more',
             'most', 'other', 'some', 'such', 'no', 'nor', 'or', 'own',
             'same', 'than', 'too', 'when', 'while', 'about', 'into',
             'over', 'under', 'again', 'once', 'here', 'there', 'then'}
    clusters = []
    for r in rows:
        # normalise curly apostrophes first, or "Isn't" slips past negation
        norm = (r['t'].lower().replace('\u2019', "'").replace('\u2018', "'")
                .replace("n't", ' not'))
        toks = set(_pnorm_py(norm).split())
        if not toks:
            continue
        # never merge across negation — "Sweet" and "Not sweet" share one
        # token but mean opposite things
        neg = bool(toks & {'not', 'no', 'never', 'without', 'poorly', 'weak'})
        red = toks - _STOP
        if not red:
            continue
        hit = None
        for cl in clusters:
            if neg != cl[5]:
                continue
            inter = len(red & cl[0])
            if inter and inter >= 0.6 * min(len(red), len(cl[0])):
                hit = cl
                break
        if hit is None:
            if len(clusters) >= 300:
                continue
            clusters.append([red, r['t'], r['net'], r['n'], r['c'], neg, [r['t']]])
        else:
            # compare against the seed's tokens only — union growth would
            # let A~B and B~C chain into one cluster
            hit[2] += r['net']
            hit[3] += r['n']
            hit[4] += r['c']
            hit[6].append(r['t'])
    clusters.sort(key=lambda cl: (-cl[2], -cl[3]))
    return [{'text': cl[1], 'net': cl[2], 'n': cl[3], 'c': cl[4], 'members': cl[6]}
            for cl in clusters[:limit]]


def _phrase_members(kind, phrase):
    """Normalized member phrases of the merged cluster displayed as `phrase`
    (cached; returns [] when the phrase is not a merged chip)."""
    key = 'pm:' + kind + ':' + _pnorm_py(phrase[:120])
    return _bounded(key, TTL, lambda: _phrase_members_uncached(kind, phrase))


def _phrase_members_uncached(kind, phrase):
    want = _pnorm_py(phrase[:120])
    for m in _merge_phrases(kind, limit=24, pool=400):
        if _pnorm_py(m['text']) == want:
            return [_pnorm_py(x[:120]) for x in m.get('members') or []]
    return []


def _cap_brand(rows, per_brand=2, limit=20):
    """Review FIX7: one house used to own 15/20 leaderboard slots — keep at
    most `per_brand` entries per brand."""
    seen, out = {}, []
    for r in rows:
        b = r.get('brand') or ''
        if seen.get(b, 0) >= per_brand:
            continue
        seen[b] = seen.get(b, 0) + 1
        out.append(r)
        if len(out) >= limit:
            break
    return out


# Five-star share of the rating histogram — lets the UI flag suspicious
# leaderboards (<1000 votes with >80% five-star, review FIX7).
_FIVE = ("round(ifNull(rating_hist['5'],0) / nullIf(rating_hist['1']"
         "+rating_hist['2']+rating_hist['3']+rating_hist['4']"
         "+rating_hist['5'], 0), 3) AS five")

# The same flag as a SQL predicate: leaderboards drop thin 5-star-spam entries
# in the query instead of only badge-ing them (review-3 ff8).
_NOT_FLAGGED = ("(ifNull(rating_votes,0) >= 1000 OR ifNull(rating_hist['5'],0) <= 0.8 * ("
                "ifNull(rating_hist['1'],0)+ifNull(rating_hist['2'],0)+ifNull(rating_hist['3'],0)"
                "+ifNull(rating_hist['4'],0)+ifNull(rating_hist['5'],0)))")


# review-4 #4: ClickHouse lower()/positionCaseInsensitive() are ASCII-only —
# "hermes" missed "Hermès", lower(brand) left "Ésika" unfolded. Fold
# precomposed Latin accents (NFKD-derived; ligatures/ß skipped) so SQL
# translate() and the Python token fold agree character-for-character.
_FOLD_MAP = {}
for _cp in range(0x00C0, 0x0250):
    _ch = chr(_cp)
    _dec = unicodedata.normalize('NFKD', _ch)
    if len(_dec) > 1 and unicodedata.combining(_dec[-1]):
        _base = ''.join(c for c in _dec if not unicodedata.combining(c))
        if len(_base) == 1:
            _FOLD_MAP[_ch] = _base
_FOLD_SRC = ''.join(_FOLD_MAP)
_FOLD_DST = ''.join(_FOLD_MAP[c] for c in _FOLD_SRC)
# str.translate() keys are ORDNALS, not strings — a separate ordinal map
_FOLD_PY = {ord(c): _FOLD_MAP[c] for c in _FOLD_SRC}
# ClickHouse translate() demands ASCII from/to sets — the SQL side folds
# with one replaceRegexpAll per base character. lowerUTF8() runs first, so
# uppercase sources can never appear and stay out of the classes.
_FOLD_GROUPS = {}
for _c, _b in _FOLD_MAP.items():
    if _c.lower() == _c:
        _FOLD_GROUPS.setdefault(_b, [])
        _FOLD_GROUPS[_b].append(_c)


def _fold(t):
    return t.translate(_FOLD_PY)


def _fold_sql(col):
    out = "lowerUTF8(%s)" % col
    for _b, _chars in _FOLD_GROUPS.items():
        out = "replaceRegexpAll(%s, %s, %s)" % (out, _hl('[' + ''.join(_chars) + ']'), _hl(_b))
    return out


_fold_cols = None


def _fold_cols_ready():
    """review-5 :65 — true once the import-normalized fold columns are
    populated (backfill_folds.py): search/lookup/suggest then match the
    precomputed keys instead of the per-row replaceRegexpAll chain.
    review-7: keyed per snapshot with a 60 s TTL on False — a False
    remembered forever pinned the slow path even after the backfill ran."""
    global _fold_cols
    try:
        snap = cached('snap', lambda: ch(SNAP_SQL)[0])['d']
    except Exception:
        return False
    now = time.time()
    fc = _fold_cols              # cycle-4: single read — _do_refresh sets the
    if (fc is None or fc[0] != snap        # global to None between the check and
            or (not fc[1] and now - fc[2] > 60)):  # the return (TOCTOU→TypeError)
        gen = _cache_gen          # cycle-2 P2-2: capture before the build
        try:
            ok = bool(ch(
                "SELECT countIf(name != '' AND name_fold = '') = 0"
                " AND countIf(brand != '' AND brand_fold = '') = 0 AS ok"
                " FROM fragrances")[0]['ok'])
        except Exception:
            ok = False
        # cycle-2 P2-2 + cycle-3 P2-3: a refresh landing mid-build resets
        # _fold_cols to None; republishing (snap, ok) under the unchanged
        # same-day tag would pin the pre-refresh readiness — answer this request
        # from `ok`, cache only if held, under the refresh's lock
        with _cache_lock:
            if _cache_gen == gen:
                _fold_cols = (snap, ok, now)
        return ok
    return fc[1]


def _make_favicon():
    """16x16 PNG: teal disc, pink centre — the app palette, no external asset."""
    rows = []
    for y in range(16):
        row = b''
        for x in range(16):
            dx, dy = x - 7.5, y - 7.5
            r = (dx * dx + dy * dy) ** 0.5
            if r <= 3.4:
                row += bytes((224, 122, 155, 255))
            elif r <= 7.4:
                row += bytes((95, 179, 179, 255))
            else:
                row += bytes((0, 0, 0, 0))
        rows.append(b'\x00' + row)
    raw = b''.join(rows)

    def chunk(tag, data):
        c = tag + data
        return (struct.pack('>I', len(data)) + c
                + struct.pack('>I', zlib.crc32(c) & 0xFFFFFFFF))

    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', 16, 16, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))


FAVICON_PNG = _make_favicon()


# ---- force-graph queries (mirror build_base_graph.py; SNAP_SQL uses DateTime) ----
TOP_COLS = """id, brand, name, ifNull(year,0) year, gender, direction dir, family_norm AS family,
       arrayStringConcat(perfumers, '; ') perfumers,
       arrayStringConcat(top_notes, ', ') top,
       arrayStringConcat(middle_notes, ', ') mid,
       arrayStringConcat(base_notes, ', ') base,
       arrayStringConcat(flat_notes, ', ') flat,
       arrayStringConcat(accords, ', ') acc,
       rating_avg rating, ifNull(rating_votes,0) rvotes,
       ifNull(have,0) have, ifNull(had,0) had, ifNull(want,0) want,
       ifNull(have,0)+ifNull(had,0)+ifNull(want,0) votes"""

TOP_SEL = f"""
SELECT {TOP_COLS}
FROM (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY direction
           ORDER BY ifNull(have,0)+ifNull(had,0)+ifNull(want,0) DESC, id) rk
  FROM fragrances WHERE direction != ''
) WHERE rk <= 500
"""

TOP_IDS_SQL = """
SELECT id FROM (
  SELECT id, ROW_NUMBER() OVER (PARTITION BY direction
           ORDER BY ifNull(have,0)+ifNull(had,0)+ifNull(want,0) DESC, id) rk
  FROM fragrances WHERE direction != ''
) WHERE rk <= 500
"""

EDGE_SQL = f"""
SELECT s.id, s.similar_id, s.up_votes AS up, s.down_votes AS down
FROM fragrance_similar s
WHERE s.id IN ({TOP_IDS_SQL}) AND s.similar_id IN ({TOP_IDS_SQL})
  AND s.kind = 'reminds' AND s.up_votes + s.down_votes >= 2
ORDER BY s.id, s.similar_id
"""

SPACE_SQL = f"""
SELECT id, accords, arrayConcat(top_notes, middle_notes, base_notes, flat_notes) AS notes
FROM fragrances WHERE id IN ({TOP_IDS_SQL})
"""

SNAP_SQL = "SELECT formatDateTime(max(scraped_at), '%Y-%m-%d') d, count() n FROM fragrances"

# Top-24 dominant accords corpus-wide — must match build_base_graph.py's
# ACCORD_TOP_SQL exactly (same ORDER BY tie-break) so cloud indices line up
# with the static artifact's accordOrder palette.
ACCORD_TOP_SQL = """
SELECT arrayElement(accords,1) AS a, count() AS c
FROM fragrances WHERE length(accords) > 0
GROUP BY a ORDER BY c DESC, a ASC LIMIT 24
"""
def _accord_order():
    # lazy + snapshot-keyed: an import-time-frozen top-24 map goes stale after
    # a daily snapshot without restart (new accords would index to 255)
    return cached('accord_order', lambda: [r['a'] for r in ch(ACCORD_TOP_SQL)])


def _accord_idx():
    return {a: i for i, a in enumerate(_accord_order())}

CLOUD_SEL = """
SELECT id, brand, name, ifNull(year,0) year, gender, direction dir,
       ifNull(rating_avg,0) rating,
       ifNull(have,0)+ifNull(had,0)+ifNull(want,0) votes,
       arrayElement(accords,1) AS acc
FROM fragrances
ORDER BY id
"""

# undirected "smells like" edges across the full 140k base (votes >= 2),
# deduplicated per pair with the UNIFIED direction rule — powers LOD edge
# drawing. Claude review P2 #5: the key (up, -down, -id) mirrors
# _edge_rank() and build_base_graph.py so cloud and force agree on which
# direction of a both-ways pair survives (was: max(up) here vs (up+down, up)
# in Python — 1,100 live pairs disagreed, 129 drew dashed-vs-solid)
EDGE_ALL_SQL = """
SELECT least(id, similar_id) AS a, greatest(id, similar_id) AS b,
       argMax(up_votes, (up_votes, -down_votes, -id)) AS v,
       argMax(down_votes, (up_votes, -down_votes, -id)) AS down
FROM fragrance_similar
WHERE kind = 'reminds' AND up_votes + down_votes >= 2
GROUP BY a, b
ORDER BY a, b
"""

# ---- note filtering ----
# top/middle/base(+flat) notes are Array(String); a perfume matches when EVERY
# query token occurs (case-insensitive substring) in at least one of its notes.
# Tokens go in as unhex('<hex>') literals — no quoting, no injection surface.
_NOTE_ARR = "arrayConcat(top_notes, middle_notes, base_notes, flat_notes)"

NOTE_TOP_SQL = f"""
SELECT note, uniqExact(id) AS c
FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances)
ARRAY JOIN ns AS note
WHERE note != ''
GROUP BY note
ORDER BY c DESC
LIMIT 24
"""

NOTE_ALL_SQL = f"""
SELECT note, uniqExact(id) AS c
FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances)
ARRAY JOIN ns AS note
WHERE note != ''
GROUP BY note
ORDER BY c DESC
LIMIT 5000
"""


def build_note_filter(q, sel=None):
    where = note_match_notes(sel) if sel else note_match_sql(q)
    if not where:
        return {'ids': [], 'total': 0, 'maxId': 0}
    rows = ch(f"SELECT id FROM fragrances WHERE {where}")
    ids = [r['id'] for r in rows]
    return {'ids': ids, 'total': len(ids), 'maxId': max(ids) if ids else 0}


DYN_MAX = 5000   # above this the force graph stays on the static top-500 subset
FAM_LIST_LIMIT = 300  # overlay lists the largest families; totalFamilies stays honest


def note_match_sql(q):
    tokens = [t[:32] for t in re.split(r'[,\s]+', q.strip()) if t][:6]
    if not tokens:
        return None
    # intersection: a perfume must match EVERY token (one arrayExists each, AND-ed)
    return ' AND '.join(
        "arrayExists(x -> positionCaseInsensitive(x, unhex('%s')) > 0, %s)"
        % (t.encode('utf-8').hex(), _NOTE_ARR) for t in tokens)


def note_match_notes(sel):
    """Chip multi-select: case-insensitive FULL-note matches, INTERSECTED across chips (must carry EVERY note).
    Each chip is one note name — names may contain commas ('Cupuacu, Cupuassu'),
    so clients send repeated notes= params, never a comma-joined string."""
    notes = [n.strip()[:80] for n in sel if n and n.strip()][:8]
    if not notes:
        return None
    return ' AND '.join(
        "arrayExists(x -> lowerUTF8(x) = lowerUTF8(unhex('%s')), %s)"
        % (n.encode('utf-8').hex(), _NOTE_ARR) for n in notes)


def _edge_rank(up, down, eid):
    """Unified edge-direction rule (Claude review P2 #5): of a pair's both-ways
    rows the winner has most up-votes; ties go to fewer down-votes, then the
    smaller source id. Mirrored by EDGE_ALL_SQL's argMax key and by
    build_base_graph.py — keep all three in sync."""
    return (up, -down, -eid)


def _force_payload(ids, total):
    """Shared force payload: node rows + intra-set reminds edges (up+down>=2)."""
    if not ids:
        return {'nodes': [], 'edges': [], 'total': total, 'capped': total > DYN_MAX}
    idlist = ','.join(str(i) for i in ids)
    nodes = []
    for r in ch(f"SELECT {TOP_COLS} FROM fragrances WHERE id IN ({idlist})"):
        nodes.append([r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
                      r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
                      r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
                      r['votes']])
    # review-9 P1-5: index by the COMPLETED nodes order — the old map came from
    # the vote-ranked `ids` list, but the unordered IN(...) query can return rows
    # in a different order, silently misattaching every edge to the wrong perfume
    pos = {row[0]: k for k, row in enumerate(nodes)}
    best = {}
    for e in ch(f"SELECT id, similar_id, up_votes AS up, down_votes AS down FROM fragrance_similar"
                f" WHERE id IN ({idlist}) AND similar_id IN ({idlist})"
                f" AND kind = 'reminds' AND up_votes + down_votes >= 2"
                f" ORDER BY id, similar_id"):
        a, b = pos.get(e['id']), pos.get(e['similar_id'])
        if a is None or b is None or a == b:
            continue
        key = (min(a, b), max(a, b))
        cur = best.get(key)
        if cur is None or _edge_rank(e['up'], e['down'], e['id']) > _edge_rank(*cur):
            best[key] = (e['up'], e['down'], e['id'])
    return {'nodes': nodes, 'edges': [[a, b, up, down] for (a, b), (up, down, _i) in best.items()],
            'total': total, 'capped': total > DYN_MAX}


def build_note_perfumes(q, sel=None):
    """Force-format payload (nodes/edges/urls) for note matches, top DYN_MAX by votes."""
    where = note_match_notes(sel) if sel else note_match_sql(q)
    if not where:
        return {'nodes': [], 'edges': [], 'total': 0, 'capped': False}
    total = ch(f"SELECT count() AS c FROM fragrances WHERE {where}")[0]['c']
    ids = [r['id'] for r in ch(
        f"SELECT id FROM fragrances WHERE {where}"
        f" ORDER BY ifNull(have,0)+ifNull(had,0)+ifNull(want,0) DESC, id LIMIT {DYN_MAX}")]
    return _force_payload(ids, total)


def build_family_perfumes(name):
    """Force payload for one scent family's members; None when the family is unknown."""
    fam = _hl(name)
    # review-9 count-consistency: count against LIVE fragrances like the members
    # query below — raw scent_families rows include orphans and inflated the total
    total = ch(f"SELECT count() AS c FROM scent_families sf"
               f" INNER JOIN (SELECT id FROM fragrances) fr ON sf.perfume_id = fr.id"
               f" WHERE sf.family = {fam}")[0]['c']
    if not total:
        return None
    ids = [r['perfume_id'] for r in ch(
        f"SELECT f.perfume_id FROM scent_families f"
        f" INNER JOIN (SELECT id, ifNull(have,0)+ifNull(had,0)+ifNull(want,0) AS v"
        f" FROM fragrances) g ON f.perfume_id = g.id"
        f" WHERE f.family = {fam}"
        f" ORDER BY g.v DESC, f.perfume_id LIMIT {DYN_MAX}")]
    return _force_payload(ids, total)


def build_family_list():
    """Overlay list: families by size, each with its most-voted member (ties -> lowest id)."""
    # INNER JOIN fragrances: a family row whose perfume was removed must not
    # inflate family sizes (audit-2: orphan perfume_id 142882 was counted)
    rows = ch("SELECT sf.family, count() AS n FROM scent_families sf"
              " INNER JOIN (SELECT id FROM fragrances) fr ON sf.perfume_id = fr.id"
              " GROUP BY sf.family ORDER BY n DESC, sf.family LIMIT %d" % FAM_LIST_LIMIT)
    agg = ch("SELECT count() AS c, uniqExact(sf.family) AS f FROM scent_families sf"
             " INNER JOIN (SELECT id FROM fragrances) fr ON sf.perfume_id = fr.id")[0]
    out = {'families': [], 'totalFamilies': agg['f'], 'totalPerfumes': agg['c']}
    if not rows:
        return out
    tops = {r['family']: r for r in ch(
        "SELECT family, argMax(perfume_id, k) AS top_id, argMax(brand, k) AS top_brand,"
        " argMax(name, k) AS top_name, max(v) AS top_votes FROM ("
        " SELECT f.family AS family, f.perfume_id AS perfume_id, g.brand AS brand, g.name AS name,"
        " ifNull(g.have,0)+ifNull(g.had,0)+ifNull(g.want,0) AS v,"
        " (ifNull(g.have,0)+ifNull(g.had,0)+ifNull(g.want,0), -toInt64(f.perfume_id)) AS k"
        " FROM scent_families f"
        " INNER JOIN (SELECT id, brand, name, have, had, want FROM fragrances) g"
        " ON f.perfume_id = g.id) GROUP BY family")}
    for r in rows:
        t = tops.get(r['family']) or {}
        out['families'].append({'name': r['family'], 'size': r['n'], 'top': {
            'id': t.get('top_id', 0), 'brand': t.get('top_brand', ''),
            'name': t.get('top_name', ''), 'votes': t.get('top_votes', 0)}})
    return out


def get_neighbors(pid):
    """Top-30 reminds-neighbors of a perfume (any direction), for on-demand
    graph expansion beyond the static top-500 subset."""
    rows = ch(f"SELECT id, similar_id, up_votes AS up, down_votes AS down"
              f" FROM fragrance_similar WHERE kind = 'reminds'"
              f" AND (id = {pid} OR similar_id = {pid}) AND up_votes + down_votes >= 2")
    best = {}
    for e in rows:
        other = e['similar_id'] if e['id'] == pid else e['id']
        if other == pid:
            continue
        cur = best.get(other)
        if cur is None or _edge_rank(e['up'], e['down'], e['id']) > _edge_rank(*cur):
            best[other] = (e['up'], e['down'], e['id'])
    total = len(best)
    items = sorted(best.items(), key=lambda kv: (-_wilson(kv[1][0], kv[1][1]), kv[0]))[:30]
    if not items:
        return {'nodes': [], 'edges': [], 'total': 0}
    idlist = ','.join(str(i) for i, _ in items)
    # review-9 P1-7: nodes must come back in the same Wilson-ranked order as
    # edges — the IN() query is unordered, so index the rows and walk items
    byid = {r['id']: r for r in ch(f"SELECT {TOP_COLS} FROM fragrances WHERE id IN ({idlist})")}
    nodes = []
    for i, (up, down, _i) in items:
        r = byid.get(i)
        if r is None:
            continue
        nodes.append([r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
                      r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
                      r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
                      r['votes']])
    edges = [[pid, i, up, down] for i, (up, down, _i) in items]
    return {'nodes': nodes, 'edges': edges, 'total': total}


def _node_row(r):
    return [r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
            r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
            r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
            r['votes']]


def get_random_perfume():
    """One well-voted perfume at random — powers the graph's lucky button.
    Never cached: every click should surprise."""
    rows = ch("SELECT " + TOP_COLS + " FROM fragrances"
              " WHERE ifNull(have,0)+ifNull(had,0)+ifNull(want,0) >= 10"
              " ORDER BY rand() LIMIT 1")
    if not rows:
        return {'node': None}
    r = rows[0]
    return {'node': _node_row(r)}


def get_similar_batch(ids):
    """Top-4 reminds-neighbors for each of up to 50 perfumes — one pass over
    the edge table, powers the hover 'more like this' chips on search cards."""
    ids = sorted({int(i) for i in ids if _dig(str(i).strip())})[:50]
    if not ids:
        return {}
    idlist = ','.join(map(str, ids))
    rows = ch(f"SELECT id, similar_id, up_votes AS up, down_votes AS down"
              f" FROM fragrance_similar"
              f" WHERE kind = 'reminds' AND up_votes + down_votes >= 2"
              f" AND (id IN ({idlist}) OR similar_id IN ({idlist}))")
    best = {i: {} for i in ids}
    for e in rows:
        a, b = e['id'], e['similar_id']
        if a == b:
            continue
        # unified rule (Claude review P2 #5): (up, -down, -id) — the id rides
        # along so the tie-break stays deterministic whatever order rows arrive in
        rank = _edge_rank(e['up'], e['down'], e['id'])
        pair = (e['up'], e['down'], e['id'])
        if a in best and (b not in best[a] or rank > _edge_rank(*best[a][b])):
            best[a][b] = pair
        if b in best and (a not in best[b] or rank > _edge_rank(*best[b][a])):
            best[b][a] = pair
    out, need = {}, set()
    for i, nbrs in best.items():
        # Wilson-ranked (P1); the number shown stays the total vote count
        top = sorted(nbrs.items(), key=lambda kv: (-_wilson(kv[1][0], kv[1][1]), kv[0]))[:4]
        out[str(i)] = [[n, u + d] for n, (u, d, _i) in top]
        need.update(n for n, _ in top)
    names = {}
    if need:
        for r in ch(f"SELECT id, brand, name FROM fragrances"
                    f" WHERE id IN ({','.join(map(str, sorted(need)))})"):
            names[r['id']] = [r['brand'], r['name']]
    for lst in out.values():
        for item in lst:
            item.extend(names.get(item[0], ['?', '?']))
    return out

def get_perfume_batch(ids):
    """Feature #3 (Claude review): one PK lookup for many ids — the watchlist
    used to fire a full /api/perfume dossier (~8 queries incl. layering) per
    item, so 500 items meant 500 requests. Returns the TOP_COLS fields the
    watchlist reads (refreshRatings: rating/year; catalog check: brand/name/
    year/rating + existence) keyed by id, plus the ids the catalog lacks."""
    if not ids:
        return {'items': {}, 'missing': []}
    idlist = ','.join(ids)   # route pre-validated every id with _dig()
    items = {}
    for r in ch(f"SELECT {TOP_COLS} FROM fragrances WHERE id IN ({idlist})"):
        items[r['id']] = r
    missing = [int(i) for i in ids if int(i) not in items]
    return {'items': items, 'missing': missing}


def lookup_perfume(q):
    """Top-5 relevance matches for the graph search fallback and the
    watchlist add picker. Every query token must match somewhere in
    'brand name' (so multi-word 'lattafa khamrah' works); exact name first,
    then prefix, then containment, then community votes."""
    if not q:
        return {'nodes': []}
    # review-7 #6: FOLD FIRST, then tokenise on Unicode \W+ — the old class
    # treated 'É' as a separator and dropped it ('Ésika' -> 'sika', no Ésika
    # back), and 'chanel n°5' lost its 'n'/'5' tokens to the len>=2 filter
    toks = [t for t in re.split(r'\W+', _fold(q.lower())) if t][:6]
    if not toks:
        toks = [_fold(q.lower())[:40]]
    # review-4 #4: accent-folded UTF-8 matching; exact brand match ranks
    # above token counts ("hermes" now finds Terre d'Hermès)
    # review-5 :65 — the precomputed fold columns replace the regex chain
    # once populated (lookup shares the search keys)
    if _fold_cols_ready():
        lk = "concat(brand_fold, ' ', name_fold)"
        fb, fn = "brand_fold", "name_fold"
    else:
        lk = _fold_sql("concat(brand, ' ', name)")
        fb, fn = _fold_sql('brand'), _fold_sql('name')
    ftoks = [_fold(t) for t in toks]
    qh = _hl(_fold(' '.join(ftoks)))
    conds = ' AND '.join("positionCaseInsensitiveUTF8(%s, %s) > 0"
                         % (lk, _hl(t))
                         for t in ftoks)
    rows = ch("SELECT " + TOP_COLS + " FROM fragrances WHERE " + conds +
              f" ORDER BY ({fb}) = {qh} DESC,"
              f" ({fn}) = {qh} DESC,"
              f" startsWith({fn}, {qh}) DESC,"
              f" (positionCaseInsensitiveUTF8({fn}, {qh}) > 0) DESC,"
              " ifNull(have,0)+ifNull(had,0)+ifNull(want,0) DESC LIMIT 5")
    nodes = [_node_row(r) for r in rows]
    out = {'nodes': nodes}
    # review-7 #6: zero matches still get a hint ('sauvge' -> Sauvage) —
    # the graph search fallback and the shelf picker render didYouMean
    if not nodes:
        dym = _did_you_mean(q)
        if dym:
            out['didYouMean'] = dym
    return out


def cooc_edges(id2idx, rows, field, topk=6):
    """Undirected co-occurrence edges among the top-4500 nodes — must match
    build_base_graph.py's cooc_edges exactly (same idf + sort) so the served
    page and the static artifact render identical Accords/Notes spaces."""
    import math
    n_nodes = len(id2idx)
    inv, elems = {}, {}
    for r in rows:
        i = id2idx.get(r['id'])
        if i is None:
            continue
        es = list(dict.fromkeys(e for e in (r[field] or []) if e))
        elems[i] = es
        for e in es:
            inv.setdefault(e, []).append(i)
    idf = {e: math.log(n_nodes / (1 + len(v))) for e, v in inv.items()}
    best = {}
    for i, es in elems.items():
        cand = {}
        for e in es:
            w = idf[e]
            for j in inv[e]:
                if j != i:
                    cand[j] = cand.get(j, 0.0) + w
        for j, sc in sorted(cand.items(), key=lambda t: (-t[1], t[0]))[:topk]:
            key = (min(i, j), max(i, j))
            if sc > best.get(key, 0.0):
                best[key] = sc
    return [[a, b, round(sc, 2)] for (a, b), sc in
            sorted(best.items(), key=lambda t: (-t[1], t[0][0], t[0][1]))]


def build_force():
    """Return the force-graph payload {nodes, edges, edgesAcc, edgesNote, built}."""
    rows = ch(TOP_SEL)
    erows = ch(EDGE_SQL)
    snap = ch(SNAP_SQL)[0]['d']
    idx, nodes = {}, []
    for r in rows:
        idx[r['id']] = len(nodes)
        nodes.append([r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
                      r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
                      r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
                      r['votes']])
    best = {}
    for e in erows:
        a, b = idx.get(e['id']), idx.get(e['similar_id'])
        if a is None or b is None or a == b:
            continue
        key = (min(a, b), max(a, b))
        cur = best.get(key)
        if cur is None or _edge_rank(e['up'], e['down'], e['id']) > _edge_rank(*cur):
            best[key] = (e['up'], e['down'], e['id'])
    per_node = {}
    for (a, b), (up, down, _i) in best.items():
        for x, y in ((a, b), (b, a)):
            per_node.setdefault(x, []).append((up, down, y))
    edges, seen = [], set()
    for x in per_node:
        for up, down, y in sorted(per_node[x], key=lambda t: (-_wilson(t[0], t[1]), t[2]))[:8]:
            key = (min(x, y), max(x, y))
            if key in seen:
                continue
            seen.add(key)
            edges.append([x, y, up, down])
    srows = ch(SPACE_SQL)
    edges_acc = cooc_edges(idx, srows, 'accords')
    edges_note = cooc_edges(idx, srows, 'notes')
    # scent-family badges (offline build_families.py); missing table -> no badges
    fams = {}
    try:
        idlist = ','.join(str(r['id']) for r in rows)
        sizes = {r['family']: r['n'] for r in ch(
            f"SELECT sf.family, count() AS n FROM scent_families sf"
            # audit-2 mirror: INNER JOIN so an orphan perfume_id cannot inflate
            # the badge count — /api/families already joins, build_force didn't
            f" INNER JOIN (SELECT id FROM fragrances) fr ON sf.perfume_id = fr.id"
            f" WHERE sf.family IN (SELECT family FROM scent_families WHERE perfume_id IN ({idlist}))"
            " GROUP BY sf.family")}
        for r in ch(f"SELECT perfume_id, family FROM scent_families WHERE perfume_id IN ({idlist})"):
            fams[str(r['perfume_id'])] = [r['family'], sizes.get(r['family'], 1)]
    except Exception as e:
        print('scent_families unavailable (run build_families.py):', e, flush=True)
    return {'nodes': nodes, 'edges': edges, 'edgesAcc': edges_acc,
            'edgesNote': edges_note, 'built': snap,
            'accordOrder': _accord_order(), 'fams': fams}


def _cloud_coords(ids):
    """feature #15: 2-D composition embedding — each perfume's top-accord
    vocabulary vector projected onto a fixed deterministic basis (random
    projection keeps similar compositions near each other), quantised to u16
    around the observed centroid. The client rescales to world units; the
    basis is seeded, so every server/process computes identical coordinates."""
    order = _accord_order()
    vidx = {a: i for i, a in enumerate(order)}
    rng = random.Random(20260919)
    basis = [(rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0)) for _ in order]
    acc_by_id = {r['id']: r['accords'] for r in ch("SELECT id, accords FROM fragrances ORDER BY id")}
    xs, ys = [], []
    for pid in ids:
        x = y = 0.0
        for a in acc_by_id.get(pid, ()):
            j = vidx.get(a)
            if j is not None:
                x += basis[j][0]
                y += basis[j][1]
        xs.append(x)
        ys.append(y)
    if not xs:
        return [], []
    cx0 = (min(xs) + max(xs)) / 2.0
    cy0 = (min(ys) + max(ys)) / 2.0
    s = max(max(xs) - min(xs), max(ys) - min(ys)) or 1.0
    xq = [int(round((x - cx0) / s * 32767.0 + 32768.0)) for x in xs]
    yq = [int(round((y - cy0) / s * 32767.0 + 32768.0)) for y in ys]
    return xq, yq


def build_cloud():
    """Return the 140k cloud as compact columnar JSON (dict)."""
    rows = ch(CLOUD_SEL)
    a_idx = _accord_idx()   # lazy + snapshot-keyed (was import-frozen ACCORD_IDX)
    ids, names, brands, years, dirs, genders, ratings, votes, accs = [], [], [], [], [], [], [], [], []
    for r in rows:
        ids.append(r['id'])
        names.append(r['name'])
        brands.append(r['brand'])
        years.append(r['year'])
        dirs.append(DIR_IDX.get(r['dir'], 8))
        genders.append(GENDER_IDX.get(r['gender'], 2))
        ratings.append(round(r['rating'], 1))
        votes.append(r['votes'])
        accs.append(a_idx.get(r['acc'], 255))
    pos = {pid: i for i, pid in enumerate(ids)}
    ea, eb, ev, ed = [], [], [], []
    for e in ch(EDGE_ALL_SQL):
        ai, bi = pos.get(e['a']), pos.get(e['b'])
        if ai is None or bi is None or ai == bi:
            continue
        ea.append(ai); eb.append(bi); ev.append(e['v']); ed.append(e['down'])
    # cycle-3 P2-6: ship the accord dictionary WITH the cloud — the client colors
    # cloud indices from this payload's own list, so a stale page's ACCORD_ORDER
    # can never mislabel a newer cloud's colors/legend
    cx, cy = _cloud_coords(ids)   # feature #15: composition-embedding columns
    return {'n': len(ids), 'ids': ids, 'names': names, 'brands': brands,
            'years': years, 'dirs': dirs, 'genders': genders,
            'ratings': ratings, 'votes': votes, 'acc': accs,
            'cx': cx, 'cy': cy,
            'ea': ea, 'eb': eb, 'ev': ev, 'ed': ed,
            'accordOrder': _accord_order()}


def pack_cloud(c):
    """Pack build_cloud()'s dict as [header JSON][little-endian binary cols].

    4-byte columns come first so every typed-array view lands aligned; the
    client maps zero-copy views over one buffer and keeps the same indexed
    shape the JSON payload had (names/brands materialized as string arrays).
    Returns (header_bytes, body_bytes).
    """
    n = c['n']
    # brand lookup table: 8k+ distinct brands, referenced by Uint16 index
    bmap, blist = {}, []
    bidx = array.array('H')
    for b in c['brands']:
        j = bmap.get(b)
        if j is None:
            j = bmap[b] = len(blist)
            blist.append(b)
        bidx.append(j)
    # name string table: cumulative offsets + UTF-8 bytes
    name_off = array.array('I', [0])
    name_buf = bytearray()
    for s in c['names']:
        name_buf += s.encode('utf-8')
        name_off.append(len(name_buf))

    body = bytearray()
    cols = {}

    def _col(name, typecode, values):
        nonlocal body  # `body += b` below would otherwise make it _col-local
        a = array.array(typecode, values)
        if sys.byteorder != 'little':
            a.byteswap()
        b = a.tobytes()
        cols[name] = [len(body), len(b)]
        body += b

    _col('ids', 'i', c['ids'])
    _col('ratings', 'f', c['ratings'])
    _col('votes', 'I', c['votes'])
    _col('nameOff', 'I', name_off)
    _col('ea', 'i', c['ea'])
    _col('eb', 'i', c['eb'])
    _col('ev', 'I', c['ev'])
    _col('ed', 'I', c['ed'])
    _col('years', 'h', c['years'])
    _col('brandIdx', 'H', bidx)
    # feature #15: composition embedding — u16 columns sit with the other
    # 2-byte columns so every TypedArray view stays 4-byte aligned
    _col('cx', 'H', c.get('cx') or [])
    _col('cy', 'H', c.get('cy') or [])
    _col('dirs', 'B', c['dirs'])
    _col('genders', 'B', c['genders'])
    _col('acc', 'B', c['acc'])
    cols['nameBytes'] = [len(body), len(name_buf)]
    body += name_buf

    header = json.dumps({'n': n, 'm': len(c['ea']), 'brands': blist,
                         'cols': cols, 'accordOrder': c.get('accordOrder')},
                        separators=(',', ':')).encode('utf-8')
    # pad to 4 bytes: [u32 len][header] must land the first column view on a
    # 4-byte boundary (TypedArray views throw RangeError when misaligned)
    header += b' ' * (-len(header) % 4)
    return header, bytes(body)


# ---- search page API (browse: search + facets + sort + detail) ----
SEASON_KEYS = ['winter', 'spring', 'summer', 'autumn']
DAYPART_KEYS = ['day', 'night']

SEARCH_COLS = """id, url, slug, brand, name, year, gender, direction dir, family_norm AS family, collection,
       rating_avg rating, ifNull(rating_votes,0) rating_votes,
       ifNull(have,0) have, ifNull(had,0) had, ifNull(want,0) want,
       ifNull(have,0)+ifNull(had,0)+ifNull(want,0) votes,
       ifNull(longevity_avg,0) lng, ifNull(sillage_avg,0) sil, ifNull(price_value_avg,0) val,
       popularity,
       arrayStringConcat(top_notes, ', ') top,
       arrayStringConcat(middle_notes, ', ') mid,
       arrayStringConcat(base_notes, ', ') base,
       arrayStringConcat(flat_notes, ', ') flat,
       arrayStringConcat(accords, ', ') acc,
       arrayStringConcat(perfumers, '; ') perfumers,
       substringUTF8(description,1,220) descr"""

# Rating-distribution std-dev ("controversy"): high = love-it-or-hate-it.
# Computed from the 5-star histogram via E[X^2]-E[X]^2; guarded to >=50 votes
# so low-sample noise can never top the "Most controversial" sort.
_RSTD = ("if(ifNull(rating_votes,0) >= 50, ifNull(sqrt(greatest(0, "
         "(rating_hist['1']*1 + rating_hist['2']*4 + rating_hist['3']*9 + rating_hist['4']*16 + rating_hist['5']*25)"
         " / nullIf(rating_hist['1']+rating_hist['2']+rating_hist['3']+rating_hist['4']+rating_hist['5'], 0)"
         " - pow((rating_hist['1']*1 + rating_hist['2']*2 + rating_hist['3']*3 + rating_hist['4']*4 + rating_hist['5']*5)"
         " / nullIf(rating_hist['1']+rating_hist['2']+rating_hist['3']+rating_hist['4']+rating_hist['5'], 0), 2)"
         ")), 0), 0)")
SEARCH_COLS += ", " + _RSTD + " AS rstd"

# 'rating' uses Bayesian shrinkage toward the base mean (prior 150 votes,
# review-3 ff8: the old prior 500 buried genuine mid-volume ratings) so
# obscure 5.0-with-3-votes entries don't top the list — same idea as decant.
_SHRUNK = ("((ifNull(rating_votes,0) * ifNull(rating_avg,0) + 150 * "
           "(SELECT avg(rating_avg) FROM fragrances)) / (ifNull(rating_votes,0) + 150))")


def _shrunk_col(col, hist):
    """Shrinkage twin of _SHRUNK for the quality columns (review-3 ff8):
    same prior, base mean taken from the column's own catalogue average."""
    v = f"arraySum(mapValues({hist}))"
    return (f"(({v} * ifNull({col},0) + 150 * (SELECT avg({col}) FROM fragrances))"
            f" / ({v} + 150))")
SORT_SQL = {
    'rating': _SHRUNK + " DESC, votes DESC, id ASC",
    'votes': 'votes DESC, id ASC',
    'popularity': 'popularity DESC, id ASC',
    # feature #2 (Claude review): what's hot NOW — recent community activity
    # over overall size (corr(recent, popularity) = 0.86, so the ratio
    # separates risers from incumbents); ≥100-vote floor, below-floor rows
    # score -1 and sink
    'trending': ("if(rating_votes >= 100, recent_magnitude / (popularity + 1000), -1)"
                 " DESC, id ASC"),
    'year': 'ifNull(year,0) DESC, id ASC',
    'name': 'trimBoth(name) ASC, id ASC',  # review-3: leading-space names sorted first
    'longevity': _shrunk_col('longevity_avg', 'longevity_hist') + " DESC, id ASC",
    'sillage': _shrunk_col('sillage_avg', 'sillage_hist') + " DESC, id ASC",
    'price': _shrunk_col('price_value_avg', 'price_value_hist') + " DESC, id ASC",
    'controversial': 'if(ifNull(rating_votes,0) >= 300, rstd, -1) DESC, votes DESC, id ASC',
    # review-4 #5: a vote floor — 78-vote rstd outliers (SpongeBob for
    # Girls) topped the sort before
}


def _hl(s):
    """Hex-encode a user string into an unhex() literal — no quoting, no injection surface."""
    return "unhex('" + s.encode('utf-8').hex() + "')"


def _dig(s, n=10):
    """True only for short ASCII digit strings (len<=n). Guards int() against
    giant literals that break ClickHouse (Code 62), 4300+ digit ValueError,
    and Unicode digits like '²' (isdigit but not int()-able -> 500)."""
    return isinstance(s, str) and s.isdigit() and s.isascii() and len(s) <= n


_LIST_PARAMS = ('genders', 'dirs', 'notes', 'accords', 'brands',
                'perfumers', 'xnotes', 'xaccords')


def _raw_list_params(qs, raw):
    """review-3: re-split list params on RAW commas before percent-decoding
    (mirrors the client's paramsFromRaw): an encoded %2C inside one name
    ("H%C3%B6v%C3%A9+Parfumeur%2C+Ltd.") stays a single value, while a plain
    "Dior,Chanel" still yields two. Repeated params accumulate."""
    out = {}
    for part in raw.split('&'):
        if '=' not in part:
            continue
        k, _, v = part.partition('=')
        k = urllib.parse.unquote_plus(k)
        if k in _LIST_PARAMS:
            out.setdefault(k, []).extend(
                urllib.parse.unquote_plus(x) for x in v.split(','))
    for k, vals in out.items():
        qs[k] = vals


# review-5: reviewed note-alias vocabulary for the nvar=1 "include variants"
# expansion. Keys are lowercased filter values; values are the case-
# insensitive stems allowed to widen the match (corpus variants like
# "Madagascar Vanilla" under "vanilla"). The blind 5-char stem matched
# "Black" for both Black Pepper and Black Currant and "Orang" pulled
# Mandarin Orange into Orange Blossom. Notes absent here match exactly.
NOTE_VARIANTS = {
    'vanilla': ('vanil',),
    'sandalwood': ('sandal',),
    'patchouli': ('patchoul',),
    'jasmine': ('jasmin',),
    'bergamot': ('bergamot',),
    'tonka bean': ('tonka',),
    'lavender': ('lavend',),
    'cardamom': ('cardamom',),
    'pink pepper': ('pink pepper',),
    'violet': ('violet',),
    'grapefruit': ('grapefruit',),
    'oakmoss': ('oakmoss',),
    'saffron': ('saffron',),
    'cinnamon': ('cinnamo',),
    'labdanum': ('labdanum',),
    'benzoin': ('benzoin',),
    'ginger': ('ginger',),
    'neroli': ('neroli',),
    'nutmeg': ('nutmeg',),
    'tuberose': ('tuberose',),
    'agarwood (oud)': ('agarwood',),
    'cedar': ('cedar',),
    'cedarwood': ('cedarwood',),
    'tobacco': ('tobacco',),
    'caramel': ('caramel',),
    'magnolia': ('magnolia',),
    'raspberry': ('raspberry',),
    'freesia': ('freesia',),
    'peony': ('peony',),
    'ylang-ylang': ('ylang',),
    'incense': ('incense',),
    'geranium': ('geranium',),
    'lemon': ('lemon',),
    'peach': ('peach',),
    'mint': ('mint',),
    'rose': ('rose',),
    'black pepper': ('black pepper',),
    'black currant': ('black currant',),
    'white musk': ('white musk',),
    'musk': ('musk',),
    'amber': ('amber',),
    'ambergris': ('ambergris',),
    'oud': ('oud',),
    'orange blossom': ('orange blossom',),
    'mandarin orange': ('mandarin orange',),
    'woody notes': ('woody',),
    'green notes': ('green notes',),
    'floral notes': ('floral notes',),
    'citruses': ('citrus',),
    'lily-of-the-valley': ('lily-of-the-valley',),
    'apple': ('apple',),
    'pear': ('pear',),
    'iris': ('iris',),
}


def search_clauses(p):
    """WHERE clauses for the current filter set — shared by /api/search and
    /api/result_stats so histograms always describe exactly the shown results."""
    w = []
    q = (p.get('q') or [''])[0].strip()[:60]
    if q:
        # tokenize: every token (2+ chars) must match somewhere (brand/name/notes),
        # case-insensitive substring — so "creed aventus" and "rose oud" work
        toks = [t for t in re.split(r'[^0-9A-Za-zА-Яа-яЁё]+', _fold(q).lower()) if len(t) >= 2][:6]
        if not toks:
            # tokenizer strips CJK and other scripts entirely — match the raw
            # query instead of dropping the filter (q=香水 used to return all)
            toks = [q.lower()]
        for t in toks:
            # review-4 #4: accent-folded UTF-8 matching on all three fields
            h = _hl(_fold(t))
            if _fold_cols_ready():
                # review-5 :65 — precomputed import-time keys: no per-row
                # replaceRegexpAll chain (cold search was 1.0-2.5 s)
                w.append(f"(positionCaseInsensitiveUTF8(brand_fold, {h}) > 0"
                         f" OR positionCaseInsensitiveUTF8(name_fold, {h}) > 0"
                         f" OR arrayExists(x -> positionCaseInsensitiveUTF8(x, {h}) > 0, notes_fold))")
            else:
                w.append(f"(positionCaseInsensitiveUTF8({_fold_sql('brand')}, {h}) > 0"
                         f" OR positionCaseInsensitiveUTF8({_fold_sql('name')}, {h}) > 0"
                         f" OR arrayExists(x -> positionCaseInsensitiveUTF8({_fold_sql('x')}, {h}) > 0, {_NOTE_ARR}))")
    genders = [g for v in p.get('genders', []) for g in re.split(r'[,\s]+', v)
               if g in ('female', 'male', 'unisex')]
    if genders:
        w.append("gender IN (" + ','.join("'%s'" % g for g in genders) + ")")
    # review-7: the note dossier's Top/Heart/Base rows link here — filter by
    # the pyramid position field the selected notes must appear in
    _PYR_COL = {'top': 'top_notes', 'heart': 'middle_notes', 'mid': 'middle_notes',
                'base': 'base_notes', 'other': 'flat_notes', 'flat': 'flat_notes'}
    pyr = (p.get('pyr') or [''])[0].strip().lower()
    if pyr in _PYR_COL:
        col = _PYR_COL[pyr]
        pvals = [v.strip()[:120] for v in p.get('notes', []) if v.strip()][:40]
        if pvals:
            _pclauses = ["hasAny(" + col + ", [" + ','.join(_hl(v) for v in pvals) + "])"]
            if (p.get('nvar') or ['0'])[0] == '1':
                # include-variants applies to the position column too —
                # a pyramid link used to silently cancel nvar
                for v in pvals:
                    for st in NOTE_VARIANTS.get(v.lower(), ()):
                        _pclauses.append("arrayExists(n -> match(lower(n), '\\\\b" + st + "'), " + col + ")")
                    for alt in _note_alias_siblings(v.lower()):
                        _pclauses.append("arrayExists(n -> lower(n) = " + _hl(alt.lower()) + ", " + col + ")")
            w.append('(' + ' OR '.join(_pclauses) + ')')
        else:
            w.append(f"NOT empty({col})")
    dirs = [d for v in p.get('dirs', []) for d in re.split(r'[,\s]+', v) if d in DIR_ORDER]
    if dirs:
        w.append("toString(direction) IN (" + ','.join("'%s'" % d for d in dirs) + ")")
    # multi-value facets are OR within the facet (hasAny), AND across facets.
    # perfumers stays table-qualified: the SEARCH_COLS output alias of the same name shadows the Array column in WHERE (CH Code 43).
    # values arrive pre-split (_raw_list_params / repeated params) — one
    # decoded comma inside a value is part of the name, not a separator
    # review-3 feature 3: nvar=1 adds "include variants" matching for notes
    nvar = (p.get('nvar') or ['0'])[0] == '1'
    for key, arr in (('notes', _NOTE_ARR), ('accords', 'accords'), ('perfumers', 'fragrances.perfumers')):
        vals = [v.strip()[:120] for v in p.get(key, []) if v.strip()][:40]
        if vals:
            clauses = ["hasAny(" + arr + ", [" + ','.join(_hl(v) for v in vals) + "])"]
            if nvar and key == 'notes':
                # review-5: the blind 5-char stem ("Black Pepper" -> "Black")
                # pulled Black Currant and "Orang" pulled Mandarin Orange into
                # Orange Blossom. Expansion now uses the reviewed NOTE_VARIANTS
                # vocabulary; notes outside the table match exactly.
                for v in vals:
                    for st in NOTE_VARIANTS.get(v.lower(), ()):
                        # review-7 #6: leading word boundary, not substring —
                        # 'oud' no longer drags in Cloudberry, 'apple' no
                        # longer Pineapple; pre-modified spellings
                        # ('Ethiopian Black Pepper') still match
                        clauses.append("arrayExists(n -> match(lower(n), '\\\\b"
                                       + st + "'), " + arr + ")")
                    # review-7 #8: alias-table siblings are exact spellings
                    for alt in _note_alias_siblings(v.lower()):
                        clauses.append("arrayExists(n -> lower(n) = " + _hl(alt.lower())
                                       + ", " + arr + ")")
            w.append('(' + ' OR '.join(clauses) + ')')
    bvals = [v.strip()[:200] for v in p.get('brands', []) if v.strip()][:40]
    if bvals:
        w.append("brand IN (" + ','.join(_hl(v) for v in bvals) + ")")
    # feature #9: exclusion filters + concentration (vocabulary-validated,
    # word-boundary match on the raw name — same extraction as _concentration)
    xbs = [v.strip()[:200] for v in p.get('xbrand', []) if v.strip()][:40]
    if xbs:
        # audit4: case-insensitive prefix match — keep brands that do NOT start
        # with the term, so short names ("Lattafa") exclude "Lattafa Perfumes"
        # instead of silently matching nothing (exact IN matched full names only).
        # accent-folded both sides: excluding "Hermes" must drop "Hermès"
        for v in xbs:
            w.append("positionCaseInsensitiveUTF8(brand_fold, " + _hl(_fold(v)) + ") != 1")
    xps = [v.strip()[:120] for v in p.get('xperfumer', []) if v.strip()][:40]
    if xps:
        w.append("NOT hasAny(fragrances.perfumers, [" + ','.join(_hl(v) for v in xps) + "])")
    conc = (p.get('conc') or [''])[0].strip()
    if conc in _CONC_VOCAB:
        w.append("match(name, '\\\\b" + conc + "\\\\b')")
    season = (p.get('season') or [''])[0]
    if season in SEASON_KEYS:
        op = '=' if (p.get('season_not') or ['0'])[0] == '1' else '>'
        w.append(f"seasons['{season}'] {op} 0")
    dp = (p.get('daypart') or [''])[0]
    if dp in DAYPART_KEYS:
        op = '=' if (p.get('daypart_not') or ['0'])[0] == '1' else '>'
        w.append(f"daypart['{dp}'] {op} 0")
    ymin, ymax = (p.get('ymin') or [''])[0], (p.get('ymax') or [''])[0]
    if _dig(ymin) and _dig(ymax) and int(ymin) > int(ymax):
        ymin, ymax = ymax, ymin
    if _dig(ymin):
        w.append(f"year >= {int(ymin)}")
    if _dig(ymax):
        w.append(f"year <= {int(ymax)}")
    mv = (p.get('mv') or [''])[0]
    if _dig(mv):
        w.append(f"ifNull(have,0)+ifNull(had,0)+ifNull(want,0) >= {int(mv)}")
    # "what people say" filter: say=<kind>:<phrase> — perfumes carrying this
    # community opinion phrase (top phrases come from /api/opinion_phrases)
    say = (p.get('say') or [''])[0].strip()
    if ':' in say:
        kind, phrase = say.split(':', 1)
        if kind in ('pros', 'cons') and phrase:
            # chips are merged clusters — match every member phrase so the
            # chip count and the filter describe the same set
            _forms = [m for m in _phrase_members(kind, phrase) if m]
            if not _forms:
                _forms = [_pnorm_py(phrase[:120])]
            w.append(f"id IN (SELECT perfume_id FROM perfume_opinions"
                     f" WHERE kind = '{kind}' AND {_PNORM} IN ({','.join(_hl(x) for x in _forms)}))")
    # Exclude filters (review #3): "no oud", "NOT cloying", excluded accords —
    # the include vocabulary negated; a bare phrase without kind: counts as a complaint
    for key, arr in (('xnotes', _NOTE_ARR), ('xaccords', 'accords')):
        vals = [v.strip()[:120] for v in p.get(key, []) if v.strip()][:40]
        if vals:
            # review-7: exclusion takes the note's known variants too —
            # excluding "Agarwood (Oud)" used to leave plain "Oud" rows;
            # stored notes keep their spelling, so compare case-insensitively
            if key == 'xnotes':
                vs = set(vals)
                for v in vals:
                    vs.update(_note_alias_siblings(v.lower()))
                    vs.update(NOTE_ALIASES.get(v, ()))
                w.append("NOT arrayExists(x -> lower(x) IN ("
                         + ','.join(_hl(v.lower()) for v in sorted(vs)) + "), " + arr + ")")
            else:
                w.append(f"NOT hasAny({arr}, [" + ','.join(_hl(v) for v in vals) + "])")
    xsay = (p.get('xsay') or [''])[0].strip()[:120]
    if xsay:
        if ':' in xsay:
            kind, phrase = xsay.split(':', 1)
            if kind not in ('pros', 'cons'):
                kind, phrase = 'cons', xsay
        else:
            kind, phrase = 'cons', xsay
        phrase = phrase.strip()
        if phrase:
            _forms = [m for m in _phrase_members(kind, phrase) if m]
            if not _forms:
                _forms = [_pnorm_py(phrase[:120])]
            w.append(f"id NOT IN (SELECT perfume_id FROM perfume_opinions"
                     f" WHERE kind = '{kind}' AND {_PNORM} IN ({','.join(_hl(x) for x in _forms)}))")
    fam = (p.get('family') or [''])[0].strip()[:60]
    if fam:
        w.append(f"family_norm = {_hl(fam)}")
    coll = (p.get('collection') or [''])[0].strip()[:60]
    if coll:
        w.append(f"collection = {_hl(coll)}")
    for key, col in (('mr', 'rating_avg'), ('ml', 'longevity_avg'),
                     ('ms', 'sillage_avg'), ('mpv', 'price_value_avg')):
        raw_v = (p.get(key) or [''])[0]
        # review-7: float() takes full-width digits — keep ASCII-only;
        # review-8: clamp into the shared _NUM_RANGES bound (ms caps at 4)
        if not re.fullmatch(r'[0-9]+(\.[0-9]+)?', raw_v or ''):
            continue
        hi = _NUM_RANGES[key][1]
        f = min(float(raw_v), hi)
        if 0 < f <= hi:
            w.append(f"{col} >= {f}")
    return w


# review-8: same bounds as the client NUM_RANGE; DB score caps are 5/5/4/5
# (rating/longevity/sillage/price-value); mv cap a guard (max 105693).
_NUM_RANGES = {'ymin': (1800, 2100), 'ymax': (1800, 2100), 'mv': (0, 10000000),
               'mr': (0, 5), 'ml': (0, 5), 'ms': (0, 4), 'mpv': (0, 5)}
# review-9 P1-4: years and vote counts are integers — a decimal like ymin=2020.5
# passed validation but _dig() then dropped the condition, so the filter silently
# vanished; only the score fields accept decimals
_NUM_INT_FIELDS = ('ymin', 'ymax', 'mv')


def _num_param_errors(qs):
    """review-7: malformed numeric params were silently dropped; review-8:
    out-of-range values also 400, naming the field and its bounds; review-9:
    integer fields reject decimals so validation matches what _dig() keeps."""
    bad = []
    for k in ('ymin', 'ymax', 'mv', 'mr', 'ml', 'ms', 'mpv'):
        v = (qs.get(k) or [''])[0]
        if not v:
            continue
        pat = r'[0-9]+' if k in _NUM_INT_FIELDS else r'[0-9]+(\.[0-9]+)?'
        if not re.fullmatch(pat, v):
            bad.append(k + '=' + v[:16])
            continue
        # review-9 P2-5: _dig() caps integers at 10 digits — reject the same
        # length here so an over-long value 400s instead of passing validation
        # and being silently dropped by _search_where
        if k in _NUM_INT_FIELDS and len(v) > 10:
            bad.append(k + '=' + v[:16] + ' too long (max 10 digits)')
            continue
        lo, hi = _NUM_RANGES[k]
        if not lo <= float(v) <= hi:
            bad.append(k + '=' + v[:16] + ' out of range ' + str(lo) + '-' + str(hi))
    return bad


# review-8 feature: empty-result recovery — for each active filter, how many
# matches come back with that one filter removed (client shows the top 3)
_RELAX_LABELS = [
    ('q', 'query text'), ('genders', 'gender'), ('dirs', 'direction'),
    ('pyr', 'pyramid position'),
    ('notes', 'notes'), ('accords', 'accords'), ('perfumers', 'perfumers'),
    ('brands', 'brand'), ('xbrand', 'excluded brands'), ('xperfumer', 'excluded perfumers'),
    ('conc', 'concentration'), ('season', 'season'), ('daypart', 'daypart'),
    ('ymin', 'year range'), ('mv', 'wishlist (have/had/want)'), ('say', 'what people say'),
    ('xnotes', 'excluded notes'), ('xaccords', 'excluded accords'),
    ('xsay', 'excluded opinions'), ('family', 'family'), ('collection', 'collection'),
    ('mr', 'minimum rating'), ('ml', 'minimum longevity'),
    ('ms', 'minimum sillage'), ('mpv', 'minimum value'),
]


def _search_count(p):
    """The count /api/search would return for p — the same WHERE plus the
    sort-specific loved join, so relaxation previews never promise rows the
    search cannot actually return (review-9 P1-3)."""
    w, sort_key, gated = _search_where(p)
    base = (' WHERE ' + ' AND '.join(w)) if w else ''
    join = _LOVED_JOIN if sort_key == 'loved' else ''
    return ch(f"SELECT count() AS c FROM fragrances{join}{base}")[0]['c']


def build_relax(p):
    # _search_count carries the troll gate + flag filter AND the loved join, so
    # the preview counts describe exactly what /api/search would return
    cur = _search_count(p)
    seen, out = set(), []
    for k, lbl in _RELAX_LABELS:
        if k in seen:
            continue
        if k == 'ymin':
            # the year filter is the ymin+ymax pair — relax it as one
            seen.add('ymax')
            if not ((p.get('ymin') or [''])[0].strip() or (p.get('ymax') or [''])[0].strip()):
                continue
            drop = ('ymin', 'ymax')
        else:
            if not (p.get(k) or [''])[0].strip():
                continue
            drop = (k,)
        p2 = {kk: vv for kk, vv in p.items() if kk not in drop}
        n = _search_count(p2)
        if n > cur:
            out.append({'key': k, 'label': lbl, 'n': n})
    out.sort(key=lambda x: -x['n'])
    return {'current': cur, 'relax': out[:3]}


# shared by /api/search, /api/result_stats and /api/export.csv so the loved
# ranking and every count derived from it describe the same set (>=3 opinions).
_LOVED_JOIN = (" INNER JOIN (SELECT perfume_id, sum(up_votes) - sum(down_votes) AS net"
               " FROM perfume_opinions GROUP BY perfume_id HAVING count() >= 3) AS o"
               " ON fragrances.id = o.perfume_id")


def _search_where(p):
    """WHERE list + sort key shared by /api/search, /api/result_stats and
    /api/export.csv. The rating troll gate lives here so all three always
    describe the same result set (histograms/CSV must not drift)."""
    w = search_clauses(p)
    sort_key = (p.get('sort') or [''])[0]
    if not sort_key:
        # no explicit sort: relevance ranking when a query is present, else top rated
        sort_key = 'best' if (p.get('q') or [''])[0].strip() else 'rating'
    if sort_key not in SORT_SQL and sort_key not in ('best', 'loved'):
        sort_key = 'rating'  # unknown sort (e.g. sort=bogus) must not skip the gate
    gated = False
    if sort_key != 'loved':
        # one rule everywhere (review-3 ff8): the troll gate is a SQL condition,
        # never just a UI badge — loved carries its own >=3-opinion floor
        w.append(_TROLL_GATE)
        gated = True
    if sort_key == 'rating':
        # review-7 #5: the top-rated landing led with 5-star-spam entries the
        # app's own flag already caught (6 of the first 24: Nusuk Ateeq 809
        # votes 85% five-star, Spiderman 275 votes 91%) — filtering in SQL
        # keeps search, result stats and the CSV describing the same set
        w.append(_NOT_FLAGGED)
    if sort_key == 'longevity':
        w.append("longevity_avg IS NOT NULL AND arraySum(mapValues(longevity_hist)) >= 20")
    elif sort_key == 'sillage':
        w.append("sillage_avg IS NOT NULL AND arraySum(mapValues(sillage_hist)) >= 20")
    elif sort_key == 'price':
        w.append("price_value_avg IS NOT NULL AND arraySum(mapValues(price_value_hist)) >= 20")
    return w, sort_key, gated


def build_result_stats(p):
    """Year + rating histograms of the current result set (one request, two
    cheap aggregate queries over the same WHERE as /api/search). When sort=loved
    the same opinion join applies, so the histograms describe exactly the ranked
    result set and stay consistent with the /api/search total."""
    w, sort_key, gated = _search_where(p)
    base = (' WHERE ' + ' AND '.join(w)) if w else ''
    extra = lambda cond: base + (' AND ' if base else ' WHERE ') + cond
    join = _LOVED_JOIN if sort_key == 'loved' else ''
    total = ch(f"SELECT count() AS c FROM fragrances{join}{base}")[0]['c']
    yrs = ch(f"SELECT year AS y, count() AS c FROM fragrances{join}"
             f"{extra('year IS NOT NULL AND year > 1900 AND year <= 2100')}"
             " GROUP BY y ORDER BY y")
    rts = ch(f"SELECT toInt32(rating_avg * 2) AS b, count() AS c FROM fragrances{join}"
             f"{extra('rating_avg IS NOT NULL')}"
             " GROUP BY b ORDER BY b")
    return {'total': total,
            'years': [[r['y'], r['c']] for r in yrs],
            'ratings': [[r['b'], r['c']] for r in rts]}


def _best_rel(q):
    """ORDER BY expression for relevance ranking (review-3 ff4): exact name,
    then prefix, then contains, then how many query tokens the name carries,
    then brand contains, then votes. Shared by /api/search and export.csv.
    review-5: normalized full-name match (accents/punctuation stripped on
    both sides) ranks first so the original Terre d'Hermès beats its flankers;
    house+name full match covers 'le labo santal 33'; notes are a secondary
    signal below the name tiers. review-7 #6: every tier runs on the FOLDED
    text (unfolded tiers 3-5 let an accented original lose to its own
    flankers), an exact-brand tier ordered by votes lands house queries on
    the house ('le labo' -> Le Labo before substring luck), and the token
    tier matches on WORD BOUNDARIES ('le' no longer scores inside
    'Vanille'/'Lemon', folded brand+name carries house tokens)."""
    q = (q or '').strip()[:60]
    qh = _hl(q.lower())
    # review-7 #6: fold BEFORE tokenising, on Unicode \W+ — the old class
    # treated 'É' as a separator and dropped it ('Ésika' -> 'sika')
    toks = [t for t in re.split(r'\W+', _fold(q.lower())) if t][:6]
    if not toks:
        # CJK and other scripts survive only as one raw token; escape regex
        # metacharacters so a punctuation-heavy query cannot break match()
        # review-9 P2-23
        toks = [re.sub(r'([.$*+?()|\[\]{}\\^-])', r'\\\1', q.lower())]
    # precomputed fold columns when populated, regex chain otherwise —
    # both wrapped in the punctuation-strip so every tier compares against
    # the same space-free qn (the fold columns KEEP spaces and apostrophes)
    _strip = "replaceRegexpAll(%s, '[^0-9a-zа-яё]+', '')"
    if _fold_cols_ready():
        bn = _strip % 'brand_fold'
        nn = _strip % 'name_fold'
        bnn = _strip % "concat(brand_fold, ' ', name_fold)"
    else:
        bn = _strip % _fold_sql('brand')
        nn = _strip % _fold_sql('name')
        bnn = _strip % _fold_sql("concat(brand, ' ', name)")
    parts = []
    # normalized comparison — fold accents to base chars first (Hermès ->
    # Hermes), then strip punctuation; skip for scripts the class empties
    qn = re.sub(r'[^0-9a-zа-яё]+', '', _fold(q.lower()))
    if qn:
        qnh = _hl(qn)
        parts.append(f'({nn} = {qnh}) DESC')
        parts.append(f'({bnn} = {qnh}) DESC')
        # review-7 #6: exact-brand tier — votes decide inside the house
        parts.append(f'({bn} = {qnh}) DESC')
        # when the query IS a house, its lineup orders by votes: the
        # name-prefix tier below otherwise lets a flanker subline ('hermes'
        # -> 20 Hermessence rows) bury the house's icons
        # review-9 P1-9: bounded LRU, not the snapshot-keyed aggregate cache —
        # every distinct query text used to add a permanent brandq: entry plus
        # a _rebuild_locks entry that were never evicted
        if _bounded('brandq:' + qn, TTL, lambda: bool(ch(
                "SELECT 1 FROM fragrances WHERE " + bn + " = " + qnh + " LIMIT 1"))):
            parts.append('votes DESC')
        parts.append(f'startsWith({nn}, {qnh}) DESC')
        parts.append(f'(positionCaseInsensitive({nn}, {qnh}) > 0) DESC')
    # a bare constant would be read as a positional column ref (Code 36);
    # boundaries run on the UNFOLDED text — folding strips the spaces that
    # carry \b ('le labo' -> 'lelabo' has no boundary left to find)
    bnb = "lower(concat(brand, ' ', name))"
    parts.append('(' + '+'.join("match(%s, concat('\\\\b', %s, '\\\\b'))" % (bnb, _hl(t))
                                 for t in toks) + ') DESC')
    # secondary: the query as a note match (name-like queries keep notes last)
    parts.append(f'arrayExists(x -> positionCaseInsensitiveUTF8({_fold_sql("x")}, {qh}) > 0, '
                 + _NOTE_ARR + ') DESC')
    if qn:
        parts.append(f'(positionCaseInsensitive({bn}, {_hl(qn)}) > 0) DESC')
    else:
        parts.append(f'(positionCaseInsensitive(brand, {qh}) > 0) DESC')
    parts.append('votes DESC, id ASC')
    return ', '.join(parts)


# review-7 #8: ONE reviewed alias table — spelling variants of the same note,
# keyed by the canonical (most frequent) corpus spelling. Used by note_trend
# merging, the note dossier's "same note, other spelling" list and the nvar
# expansion, so a renamed note counts as one note everywhere. Distinct notes
# (Lily vs Lily-of-the-Valley, Virginia Cedar vs Cedar, Madagascar Vanilla
# vs Vanilla) are NOT aliases and must never be added here.
NOTE_ALIASES = {
    'Mandarin Orange': ('mandarin',),
    'Lily-of-the-Valley': ('lily of the valley',),
    'Agarwood (Oud)': ('oud', 'agarwood'),
    'Cedar': ('cedarwood',),
    'Vanilla': ('vanille',),
    'Oakmoss': ('oak moss',),
}
# shrunk-lift constant: (c+k·p)/(n+k) pulls tiny-sample lifts toward 1
_LIFT_K = 10


def _note_canon(low):
    """Canonical display name for a lower-cased note, or None when the note
    has no reviewed aliases."""
    for canon, variants in NOTE_ALIASES.items():
        if low == canon.lower() or low in variants:
            return canon
    return None


def _note_canon_case(col):
    """review-8 P1: SQL mirror of _note_canon over the reviewed alias table —
    grouping by this expression lets uniqExact(id) count a perfume once even
    when two of its layers carry different spellings of the same note."""
    parts = []
    for canon, variants in NOTE_ALIASES.items():
        cv = _hl(canon)
        for low in [canon.lower()] + [v.lower() for v in variants]:
            # col is an internal identifier ('n'/'note') — inserted raw;
            # _hl() would hex-quote it into a string literal and every
            # branch would compare against the letter itself
            parts.append("lowerUTF8(%s) = %s, %s" % (col, _hl(low), cv))
    return "multiIf(" + ", ".join(parts) + ", %s)" % col


def _note_alias_siblings(low):
    """Other spellings of the same note per the alias table."""
    canon = _note_canon(low)
    if not canon:
        return []
    return [a for a in [canon] + list(NOTE_ALIASES[canon])
            if a.lower() != low]


def _shrunk_lift(c, n, p, k=_LIFT_K):
    """review-7 #8: one shrunk lift for every page — (c+k·p)/(n+k) over the
    base rate p, so tiny samples (Beer/Ale ×1001.63 on 1 perfume) collapse
    toward 1 instead of topping the list."""
    if not p or n + k <= 0:
        return 0.0
    return ((c + k * p) / (n + k)) / p


def _note_variant_expansion(vals):
    """review-5: which distinct corpus note names the nvar stems actually
    pull in — the UI shows this next to the Include-variants checkbox so the
    expansion is never a black box."""
    stems = []
    sib = []
    for v in vals:
        lv = v.strip().lower()
        stems.extend(NOTE_VARIANTS.get(lv, ()))
        sib.extend(_note_alias_siblings(lv))
    if not stems and not sib:
        return []
    parts = ["match(lower(n), '\\\\b%s')" % s for s in stems]
    parts += ["n = %s" % _hl(s) for s in dict.fromkeys(sib)]
    cond = ' OR '.join(parts)
    rows = ch(f"SELECT DISTINCT note AS n FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances)"
              f" ARRAY JOIN ns AS note WHERE {cond} AND note != '' ORDER BY n LIMIT 40")
    return [r['n'] for r in rows]


def _did_you_mean(q):
    """review-7 #6: 'sauvge' gave 0 results and no hint — ngramDistance over
    the folded names offers the nearest ones when the result set is empty.
    ~0.3 s over the full table, and only the zero-result path pays for it."""
    qf = re.sub(r'[^0-9a-zа-яё]+', '', _fold((q or '').lower()))
    if len(qf) < 4 or not _fold_cols_ready():
        return []
    try:
        rows = ch("SELECT brand, name FROM fragrances"
                  " ORDER BY ngramDistance(lower(name_fold), " + _hl(qf) + ") ASC,"
                  " ifNull(have,0)+ifNull(had,0)+ifNull(want,0) DESC"
                  " LIMIT 12")
    except Exception:
        return []
    out, seen = [], set()
    for r in rows:
        key = (r['brand'], r['name'])
        if key in seen:
            continue
        seen.add(key)
        out.append({'brand': r['brand'], 'name': r['name']})
        if len(out) >= 5:
            break
    return out


def _hidden_count(p, w, gated):
    """How many matching rows the quality gates hide — disclosed in the UI.
    Count rows matching the other filters but FAILING the troll gate (or
    the spam-flag gate on rating sort), not the whole population."""
    if not gated:
        return 0
    gates = [g for g in (_TROLL_GATE, _NOT_FLAGGED) if g in w]
    w2 = [x for x in w if x not in gates]
    try:
        fail = ' OR '.join('NOT (' + g + ')' for g in gates)
        where = (' WHERE ' + ' AND '.join(w2) + ' AND (' + fail + ')') if w2 else \
                (' WHERE (' + fail + ')')
        return int(ch(f"SELECT count() AS c FROM fragrances{where}")[0]['c'])
    except Exception:
        return 0


def build_search(p):
    w, sort_key, gated = _search_where(p)
    nv = []
    if (p.get('nvar') or ['0'])[0] == '1' and p.get('notes'):
        nv = _note_variant_expansion(p.get('notes'))
    lim = (p.get('limit') or ['24'])[0]
    limit = min(int(lim), 60) if _dig(lim) else 24
    off = (p.get('offset') or [''])[0]
    offset = min(int(off), 100000) if _dig(off) else 0
    where = (' WHERE ' + ' AND '.join(w)) if w else ''
    if sort_key == 'loved':
        # community verdict: net opinion score (up-down) over all reviews;
        # only perfumes with >= 3 opinions join the ranking
        total = ch(f"SELECT count() AS c FROM fragrances{_LOVED_JOIN}{where}")[0]['c']
        rows = ch(f"SELECT {SEARCH_COLS} FROM fragrances{_LOVED_JOIN}{where}"
                  f" ORDER BY o.net DESC, id ASC LIMIT {limit} OFFSET {offset}")
        return {'total': total, 'offset': offset, 'limit': limit, 'rows': rows, 'noteVariants': nv,
                'hidden': _hidden_count(p, w, gated),
                'didYouMean': _did_you_mean((p.get('q') or [''])[0]) if total == 0 else []}
    if sort_key == 'best':
        rel = _best_rel((p.get('q') or [''])[0])
        total = ch(f"SELECT count() AS c FROM fragrances{where}")[0]['c']
        rows = ch(f"SELECT {SEARCH_COLS} FROM fragrances{where}"
                  f" ORDER BY {rel} LIMIT {limit} OFFSET {offset}")
        return {'total': total, 'offset': offset, 'limit': limit, 'rows': rows, 'noteVariants': nv,
                'hidden': _hidden_count(p, w, gated),
                'didYouMean': _did_you_mean((p.get('q') or [''])[0]) if total == 0 else []}
    total = ch(f"SELECT count() AS c FROM fragrances{where}")[0]['c']
    sort = SORT_SQL.get(sort_key, SORT_SQL['rating'])
    rows = ch(f"SELECT {SEARCH_COLS} FROM fragrances{where}"
              f" ORDER BY {sort} LIMIT {limit} OFFSET {offset}")
    return {'total': total, 'offset': offset, 'limit': limit, 'rows': rows, 'noteVariants': nv,
            'hidden': _hidden_count(p, w, gated),
            'didYouMean': _did_you_mean((p.get('q') or [''])[0]) if total == 0 else []}


FACETS_SQL = [
    ('brands', "SELECT brand AS n, count() AS c FROM fragrances GROUP BY brand ORDER BY c DESC LIMIT 300"),
    ('notes', f"SELECT note AS n, uniqExact(id) AS c FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances)"
              f" ARRAY JOIN ns AS note WHERE note != '' GROUP BY note ORDER BY c DESC LIMIT 300"),
    ('accords', "SELECT x AS n, uniqExact(id) AS c FROM (SELECT id, accords FROM fragrances)"
                f" ARRAY JOIN accords AS x WHERE x != '' GROUP BY x ORDER BY c DESC LIMIT 60"),
    ('perfumers', "SELECT x AS n, uniqExact(id) AS c FROM (SELECT id, perfumers FROM fragrances)"
                  f" ARRAY JOIN perfumers AS x WHERE x != '' GROUP BY x ORDER BY c DESC LIMIT 200"),
    ('genders', "SELECT gender AS g, count() AS c FROM fragrances GROUP BY g ORDER BY c DESC"),
    ('dirs', "SELECT toString(direction) AS d, count() AS c FROM fragrances GROUP BY d ORDER BY c DESC"),
    ('families', "SELECT family_norm AS n, count() AS c FROM fragrances"
                 " WHERE family_norm != '' AND family_norm != 'Other'"
                 " AND lower(family_norm) NOT IN ('new','unknown','other','unisex')"
                 " GROUP BY family_norm ORDER BY c DESC LIMIT 30"),
    ('collections', "SELECT collection AS n, count() AS c FROM fragrances"
                    " WHERE collection != '' AND collection NOT IN ('new','unknown','other')"
                    " GROUP BY collection ORDER BY c DESC LIMIT 30"),
]


def build_facets():
    out = {'total': ch("SELECT count() AS c FROM fragrances")[0]['c']}
    for key, sql in FACETS_SQL:
        out[key] = ch(sql)
    y = ch("SELECT min(year) AS a, max(year) AS b FROM fragrances")[0]
    out['yearMin'], out['yearMax'] = y['a'], y['b']
    return out


SUG_TPL = {
    'brands': "SELECT brand AS n, count() AS c FROM fragrances"
              " WHERE positionCaseInsensitiveUTF8(" + _fold_sql('brand') + ", {h}) > 0"
              " GROUP BY brand ORDER BY c DESC LIMIT 8",
    # review-5 P1: {{h}} in a plain (non-f) concat segment survived .format()
    # as the literal CH placeholder {h} -> syntax error; single braces here
    'notes': f"SELECT note AS n, uniqExact(id) AS c FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances)"
             f" ARRAY JOIN ns AS note WHERE positionCaseInsensitiveUTF8(" + _fold_sql('note') + ", {h}) > 0"
             f" GROUP BY note ORDER BY c DESC LIMIT 8",
    'accords': "SELECT x AS n, uniqExact(id) AS c FROM (SELECT id, accords FROM fragrances)"
               f" ARRAY JOIN accords AS x WHERE positionCaseInsensitiveUTF8(" + _fold_sql('x') + ", {h}) > 0"
               f" GROUP BY x ORDER BY c DESC LIMIT 8",
    'perfumers': "SELECT x AS n, uniqExact(id) AS c FROM (SELECT id, perfumers FROM fragrances)"
                 f" ARRAY JOIN perfumers AS x WHERE positionCaseInsensitiveUTF8(" + _fold_sql('x') + ", {h}) > 0"
                 f" GROUP BY x ORDER BY c DESC LIMIT 8",
    # review-3: the graph search box got a suggestion dropdown; it needs perfume names
    # review-5 :22 — rank by lookup quality (exact folded name, then prefix /
    # earliest position), not by duplicate-label counts that bury the exact
    # perfume under its flankers. review-7 #6: the live template moved into
    # build_suggest (token-AND matching); this entry is the single-token shape
    'perfumes': "SELECT concat(brand, ' — ', name) AS n, any(name) AS nm, count() AS c,"
                " min(if(" + _fold_sql('name') + " = {h}, 0, 1)) AS exact,"
                " min(positionCaseInsensitiveUTF8(" + _fold_sql('name') + ", {h})) AS pos"
                " FROM fragrances"
                " WHERE positionCaseInsensitiveUTF8(" + _fold_sql("concat(brand, ' ', name)") + ", {h}) > 0"
                " GROUP BY n ORDER BY exact ASC, pos ASC, c DESC LIMIT 8",
}
# Exclude-facet aliases (review #3): same suggestion vocabulary, negated state key
SUG_TPL['xnotes'] = SUG_TPL['notes']
SUG_TPL['xaccords'] = SUG_TPL['accords']

# review-7: accords/perfumers suggestion vocabulary — folded once per
# snapshot, filtered in Python (ms) instead of a 0.66 s per-row regex fold
# over ARRAY JOINs on every new prefix
_SUG_VOCAB = {}


# review-8 P1: explicit type→vocabulary map — the old startswith('accord')
# test routed 'xaccords' (Exclude accords) to perfumers, so that menu
# offered perfumer names. Both accord types share one vocabulary.
_SUG_COL = {'accords': 'accords', 'xaccords': 'accords', 'perfumers': 'perfumers'}


def _suggest_vocab(t, q):
    col = _SUG_COL.get(t, 'perfumers')
    try:
        snap = cached('snap', lambda: ch(SNAP_SQL)[0])['d']
    except Exception:
        snap = 'x'
    e = _SUG_VOCAB.get(col)
    if not e or e[0] != snap:
        gen = _cache_gen          # cycle-2 P2-2: capture before the build
        rows = ch("SELECT x AS n, count() AS c FROM (SELECT arrayJoin(%s) AS x"
                  " FROM fragrances) WHERE x != '' GROUP BY x" % col)
        # review-8 P1: lowercase BEFORE folding (mirrors _fold_sql's
        # lowerUTF8-first order) — 'morillas' found nothing against the
        # folded-but-case-kept 'Alberto Morillas' entry
        e = (snap, [(_fold(r['n'].lower()), r['n'], int(r['c'])) for r in rows])
        # cycle-2 P2-2 + cycle-3 P2-3: a refresh landing mid-build clears
        # _SUG_VOCAB; republishing the pre-refresh vocab under the unchanged
        # same-day tag is exactly the stale-vocabulary survival — answer from
        # `e`, cache only if gen held, under the refresh's lock
        with _cache_lock:
            if _cache_gen == gen:
                _SUG_VOCAB[col] = e
    h = _fold(q[:40].lower())   # review-8 P1: same folding on entries and input
    hits = [(n, c) for fk, n, c in e[1] if (not h or h in fk)]
    hits.sort(key=lambda nc: -nc[1])
    return [{'n': n, 'c': c} for n, c in hits[:8]]


# review-5 :22 — concentration token inside the name (Fragrantica carries
# EDT/EDP/Parfum/... as a name suffix, not a column); longest alternatives
# first so "Eau de Toilette" wins over "Eau"
_CONC_RE = re.compile(
    r'\b(EDT|EDP|EDC|EDS|Extrait|Parfum|Eau de Toilette|Eau de Parfum|'
    r'Eau de Cologne|Eau Fra(?:c|î)c?he|Eau Claire|Eau Suave|Cologne|Mist|'
    r'Splash|Hair Milk|Talc|Concentrate|Oil|Balm)\b')


def _concentration(name):
    m = _CONC_RE.search(name or '')
    return m.group(1) if m else ''


# feature #9: fixed vocabulary for the concentration filter — keep in sync
# with the alternatives in _CONC_RE above (client mirrors it in CONC_VOCAB)
_CONC_VOCAB = ('EDT', 'EDP', 'EDC', 'EDS', 'Extrait', 'Parfum',
               'Eau de Toilette', 'Eau de Parfum', 'Eau de Cologne',
               'Eau Fraîche', 'Eau Fraiche', 'Eau Claire', 'Eau Suave',
               'Cologne', 'Mist', 'Splash', 'Hair Milk', 'Talc',
               'Concentrate', 'Oil', 'Balm')


_IDS = {}
_IDS_LOCK = threading.Lock()


def _id_exists(pid):
    """review-7: neighbors/recommend answered 200 with an empty result for
    ids that do not exist — the id set is built once per snapshot.
    review-9 P1-8: snap and set publish together under a lock; a failed reload
    keeps the previous set instead of pinning a matching snap with a stale or
    absent one (which repeated 500s until the next refresh)."""
    try:
        snap = cached('snap', lambda: ch(SNAP_SQL)[0])['d']
    except Exception:
        return True          # CH down: do not 404 on a server problem
    with _IDS_LOCK:
        gen0 = _cache_gen          # review-9 P1-3: capture the refresh generation
        if _IDS.get('snap') != snap:
            try:
                new_set = {int(r['id']) for r in ch('SELECT id FROM fragrances')}
            except Exception:
                if _IDS.get('set') is None:
                    return True              # never built: no 404 on server trouble
                return pid in _IDS['set']    # keep serving the previous set
            if _cache_gen != gen0:
                # review-9 P1-3: a refresh landed while the query ran — do not
                # publish the pre-refresh set under the (unchanged) same-day
                # snap tag, or it would be reused indefinitely (false 404s).
                # cycle-2 P2-1: answer from new_set — _IDS['set'] is still empty
                # on a first build, so serving from it 404'd every valid id
                return pid in new_set
            _IDS['snap'] = snap
            _IDS['set'] = new_set
        return pid in _IDS.get('set', ())


def build_suggest(t, q):
    # review-4 #4: fold the query so accented/case variants stop caching []
    h = _hl(_fold(q[:40].lower()))   # review-9 P2-6: _fold keeps case; columns are lowerUTF8'd
    if t in ('accords', 'perfumers', 'xaccords'):
        # review-7: per-snapshot vocabulary + Python substring filter
        return _suggest_vocab(t, q)
    if t == 'perfumes':
        # review-7 #6: token-AND matching — a contiguous substring missed
        # 'lattafa khamrah' and 'terre d hermes' entirely; every folded
        # token must appear in the folded brand+name, exact match first
        toks = [x for x in re.split(r'\W+', _fold(q[:40])) if x][:6]
        if not toks:
            toks = [_fold(q[:40])]
        qnh = _hl(re.sub(r'[^0-9a-zа-яё]+', '', _fold(q[:40].lower())))   # review-9 P2-6: exact target must be lowercase to match the folded column
        if _fold_cols_ready():
            lk, nko = "concat(brand_fold, ' ', name_fold)", 'name_fold'
        else:
            lk, nko = _fold_sql("concat(brand, ' ', name)"), _fold_sql('name')
        rx = "replaceRegexpAll(" + lk + ", '[^0-9a-zа-яё]+', '')"
        rxn = "replaceRegexpAll(" + nko + ", '[^0-9a-zа-яё]+', '')"
        conds = ' AND '.join("positionCaseInsensitiveUTF8(%s, %s) > 0" % (lk, _hl(x))
                             for x in toks)
        # Claude review P2 #13: carry the group's top-voted id — the client
        # focuses by id (the "Brand — Name" display string can re-match a
        # different release through /api/lookup)
        tpl = ("SELECT concat(brand, ' — ', name) AS n, any(name) AS nm, count() AS c,"
               " min(if(" + rxn + " = " + qnh + ", 0, if(" + rx + " = " + qnh + ", 0, 1))) AS exact,"
               " min(positionCaseInsensitiveUTF8(" + rx + ", " + qnh + ")) AS pos,"
               " max(ifNull(have,0)+ifNull(had,0)+ifNull(want,0)) AS v,"
               " argMax(id, ifNull(have,0)+ifNull(had,0)+ifNull(want,0)) AS pid"
               " FROM fragrances WHERE " + conds +
               " GROUP BY n ORDER BY exact ASC, pos ASC, v DESC LIMIT 8")
    else:
        tpl = SUG_TPL[t]
        if _fold_cols_ready():
            # review-5 :65 — brands and notes match the precomputed fold columns
            # (notes_fold is parallel to the note array; arrayZip keeps the
            # display name paired with its folded key)
            if t == 'brands':
                tpl = ("SELECT brand AS n, count() AS c FROM fragrances"
                       " WHERE positionCaseInsensitiveUTF8(brand_fold, {h}) > 0"
                       " GROUP BY brand ORDER BY c DESC LIMIT 8")
            elif t == 'notes':
                tpl = ("SELECT pair.1 AS n, uniqExact(id) AS c FROM"
                       " (SELECT id, arrayZip(" + _NOTE_ARR + ", notes_fold) AS z FROM fragrances)"
                       " ARRAY JOIN z AS pair WHERE positionCaseInsensitiveUTF8(pair.2, {h}) > 0"
                       " GROUP BY pair.1 ORDER BY c DESC LIMIT 8")
    rows = ch(tpl.format(h=h))
    if t == 'perfumes':
        # review-5 :22 — show house AND concentration on every suggest row
        for r in rows:
            r['conc'] = _concentration(r.get('nm', ''))
    return rows


DETAIL_COLS = """id, url, slug, brand, name, collection, year, gender, family_norm AS family,
       toString(direction) dir, perfumers, top_notes, middle_notes, base_notes, flat_notes,
       accords, rating_avg rating, ifNull(rating_votes,0) rating_votes,
       rating_hist, longevity_avg, longevity_hist, sillage_avg, sillage_hist,
       price_value_avg, price_value_hist, have, had, want, people,
       seasons, community_gender, daypart, popularity, scraped_at, description"""


def content_similar(pid, topk=6):
    """Composition fallback for perfumes with no "smells like" edge: SQL
    accord-IDF retrieval over the full catalogue (top 300), then re-ranked
    by pair_content (notes/accords/wear/perf, 0..1) instead of the old
    accord-only IDF sum. Rides the dossier cache like everything else."""
    topk = max(1, min(int(topk), 50))
    cand = ch(f"""
        WITH (SELECT count() FROM fragrances) AS N
        SELECT x.j AS j, sum(log(N / (1 + c.cnt))) AS sc
        FROM (SELECT DISTINCT arrayJoin(accords) AS e
              FROM fragrances WHERE id = {int(pid)}) AS me
        INNER JOIN (SELECT DISTINCT id AS j, arrayJoin(accords) AS e
                    FROM fragrances) AS x USING (e)
        INNER JOIN (SELECT e, uniqExact(id) AS cnt
                    FROM (SELECT id, arrayJoin(accords) AS e FROM fragrances)
                    GROUP BY e) AS c USING (e)
        WHERE x.j != {int(pid)}
        GROUP BY j ORDER BY sc DESC, j ASC LIMIT 300""")
    if not cand:
        return []
    ids = list(dict.fromkeys([int(pid)] + [r['j'] for r in cand]))
    rows = ch(f"SELECT {_PAIR_COLS} FROM fragrances "
              f"WHERE id IN ({','.join(map(str, ids))})")
    m = {r['id']: r for r in rows}
    if int(pid) not in m:
        return []
    idf = _pair_idf()
    anchor = _pair_prep(m[int(pid)], idf)
    out = []
    for r in rows:
        if r['id'] == int(pid):
            continue
        score, parts = pair_content(anchor, _pair_prep(r, idf))
        out.append({'id': r['id'], 'brand': r['brand'], 'name': r['name'],
                    'year': r['year'], 'rating': r['rating'],
                    'sc': round(score, 2),
                    'parts': {k: round(v, 3) for k, v in parts.items()}})
    out.sort(key=lambda r: (-r['sc'], r['id']))
    return out[:topk]


def _shared_counts(pid, ids):
    """F5: shared note/accord counts + pair_content evidence between the
    anchor and each neighbour id (why-similar evidence). One batch query
    for the anchor + neighbours; sn/sa keep their old meaning, now over
    canonical notes including flat lists."""
    if not ids:
        return {}
    ids = [int(i) for i in ids]
    qids = list(dict.fromkeys([int(pid)] + ids))  # anchor must be fetched too
    rows = ch(f"SELECT {_PAIR_COLS} FROM fragrances "
              f"WHERE id IN ({','.join(map(str, qids))})")
    m = {r['id']: r for r in rows}
    if int(pid) not in m:
        return {}
    idf = _pair_idf()
    anchor = _pair_prep(m[int(pid)], idf)
    out = {}
    for i in ids:
        if i == int(pid) or i not in m:
            continue
        r = _pair_prep(m[i], idf)
        score, parts = pair_content(anchor, r)
        shared = sorted((n for n in anchor['tiers'].keys() & r['tiers'].keys()),
                        key=lambda n: -anchor['nw'][n])[:3]
        out[i] = {'sn': len(anchor['tiers'].keys() & r['tiers'].keys()),
                  'sa': len(anchor['aw'].keys() & r['aw'].keys()),
                  'content': round(score, 3),
                  'parts': {k: round(v, 3) for k, v in parts.items()},
                  'shared': [r['disp'].get(n) or anchor['disp'].get(n) or n
                             for n in shared]}
    return out


def build_perfume(pid):
    rows = ch(f"SELECT {DETAIL_COLS} FROM fragrances WHERE id = {pid}")
    if not rows:
        return None

    def carousel(kind):
        # Review FIX1: volume alone ranks hostile pairs high (a Khamrah
        # neighbour carried 2.4k down-votes and still topped the carousel).
        # Take the top 40 by volume, then re-rank by the Wilson lower bound
        # of up/(up+down) — down-votes drag instead of add.
        rows = ch(f"SELECT s.similar_id AS id, f.brand AS brand, f.name AS name, f.year AS year,"
                  f" s.up_votes AS up, s.down_votes AS down, f.rating_avg AS rating"
                  f" FROM fragrance_similar AS s LEFT JOIN fragrances AS f ON f.id = s.similar_id"
                  f" WHERE s.id = {pid} AND s.kind = '{kind}'"
                  f" ORDER BY s.up_votes + s.down_votes DESC, s.similar_id ASC LIMIT 40")
        rows = [r for r in rows if r['id'] is not None]
        # review-3: also_liked edges carry no votes — rank those by the
        # neighbour's rating instead of leaving them in id order
        rows.sort(key=lambda r: (-_wilson(r['up'], r['down']), -(r['up'] + r['down']), -(r['rating'] or 0)))
        top = rows[:15]
        for r in top:
            r['v'] = r['up'] + r['down']
        # F5: why-similar evidence — shared notes / accords vs the anchor
        for i, sc in _shared_counts(pid, [r['id'] for r in top]).items():
            for r in top:
                if r['id'] == i:
                    r.update(sc)
        return top

    def opinions(kind):
        return ch(f"SELECT text AS t, up_votes AS u, down_votes AS d FROM perfume_opinions"
                  f" WHERE perfume_id = {pid} AND kind = '{kind}'"
                  f" ORDER BY (up_votes - down_votes) DESC, t ASC LIMIT 6")

    def dupes():
        # Review FIX3: the old list was one-directional and same-brand flankers
        # (Khamrah Qahwa/Dukhan) outranked real dupes. Now: BOTH directions of
        # the "smells like" edge, up-votes strictly over down-votes, a different
        # brand, similar rating, and a real price-value margin (>= 0.3).
        rows = ch(f"""
            SELECT f.id AS id, f.brand AS brand, f.name AS name, f.rating_avg AS rating,
                   f.price_value_avg AS pv, f.longevity_avg AS lo, f.sillage_avg AS si,
                   s.ud.1 AS up, s.ud.2 AS down,
                   s.ud.1 + s.ud.2 AS v
            FROM (SELECT oid, max_by((up_votes, down_votes),
                                    (up_votes, -down_votes, d)) AS ud
                  FROM (SELECT similar_id AS oid, up_votes, down_votes, 1 AS d
                        FROM fragrance_similar WHERE id = {pid} AND kind = 'reminds'
                        UNION ALL
                        SELECT id AS oid, up_votes, down_votes, 0 AS d
                        FROM fragrance_similar WHERE similar_id = {pid} AND kind = 'reminds')
                  GROUP BY oid HAVING ud.1 > ud.2 AND ud.1 >= 20) AS s
            INNER JOIN fragrances AS f ON f.id = s.oid
            WHERE {_TROLL_GATE} AND f.id != {pid}
              AND f.brand != (SELECT brand FROM fragrances WHERE id = {pid})
              AND f.rating_avg IS NOT NULL
              AND abs(f.rating_avg - (SELECT rating_avg FROM fragrances WHERE id = {pid})) <= 0.2
              AND f.price_value_avg IS NOT NULL
              AND (SELECT price_value_avg FROM fragrances WHERE id = {pid}) IS NOT NULL
              AND f.price_value_avg >= (SELECT price_value_avg FROM fragrances WHERE id = {pid}) + 0.3
            ORDER BY f.price_value_avg DESC, f.id ASC LIMIT 120""")
        # review-4 #5: rank by Wilson confidence first, then price-value —
        # price-value-first let a ▲21/▼19 edge top a ▲7,739 dupe (Aventus)
        # review-7 #5: Wilson × evidence — quality alone floated ▲30-168
        # dupes over the real ▲3.9k neighbour; the log-evidence factor makes
        # volume matter without letting it drown agreement out. max() per pair
        # above de-doubles the votes (both edge directions were summed).
        for r in rows:
            r['agree'] = round(100.0 * (r['up'] or 0) / max(1, (r['up'] or 0) + (r['down'] or 0)))
        # F4: performance delta vs the original (longevity / sillage)
        orig = ch(f"SELECT longevity_avg, sillage_avg FROM fragrances WHERE id = {pid}")
        if orig:
            olo, osi = orig[0].get('longevity_avg'), orig[0].get('sillage_avg')
            for r in rows:
                r['d_long'] = (round(r['lo'] - olo, 2)
                               if r.get('lo') is not None and olo is not None else None)
                r['d_sill'] = (round(r['si'] - osi, 2)
                               if r.get('si') is not None and osi is not None else None)
        for i, sc in _shared_counts(pid, [r['id'] for r in rows]).items():
            for r in rows:
                if r['id'] == i:
                    r.update(sc)
        rows.sort(key=lambda r: (-_wilson(r['up'] or 0, r['down'] or 0)
                                 * math.log1p((r['up'] or 0) + (r['down'] or 0)),
                                 -(r['pv'] or 0), r['id']))
        return rows[:40]

    p = rows[0]
    cons_rows = opinions('cons')
    # Review feature: blind-buy risk — rating spread + 1-2 star share straight
    # from the 5-star histogram, plus the most-upvoted cons. "safe" needs real
    # evidence: 300+ histogram votes, tight spread, low 1-2 star share.
    hist = p.get('rating_hist') or {}
    hv = sum(int(hist.get(k) or 0) for k in '12345')
    risk = None
    if hv >= 30:
        wts = {k: int(hist.get(k) or 0) for k in '12345'}
        mean = sum(wts[k] * int(k) for k in '12345') / hv
        rstd = math.sqrt(max(0.0, sum(wts[k] * (int(k) - mean) ** 2
                                      for k in '12345') / hv))
        low = (wts['1'] + wts['2']) / hv
        risk = {'votes': hv, 'rstd': round(rstd, 2), 'low_share': round(low, 3),
                'safe': bool(hv >= 300 and rstd <= 0.95 and low <= 0.12),
                'cons': [c['t'] for c in cons_rows
                         if (c['u'] or 0) >= 3 and (c['u'] or 0) > (c['d'] or 0)][:2]}
    p['risk'] = risk
    rem = carousel('reminds')
    # review-7 #5: no perfume in two lists at once — Smells like already shows
    # the strongest reminds edges; dupes repeating them read as filler
    rem_ids = {r['id'] for r in rem}
    _all_dupes = dupes()
    dup = [d for d in _all_dupes if d['id'] not in rem_ids][:24]
    # Review FIX4: layering must not repeat the smells-like/dupe lists.
    excl = {r['id'] for r in rem} | {d['id'] for d in dup}
    # review-5 :38 — sample size beside the phrase bars: the number of
    # opinion records behind them (records ≠ votes)
    _orow = ch(f"SELECT count() AS n FROM perfume_opinions WHERE perfume_id = {int(pid)}")
    oprec = _orow[0]['n'] if _orow else 0
    alk = carousel('also_liked')
    # feature #5 (Claude review): with no "smells like" edges at all the
    # panel's similarity section just disappears — fall back to composition
    # similarity. also_liked edges carry no votes, so they don't block it
    # (41,607 perfumes qualify; 11,990 of those also show also-liked)
    cl = content_similar(pid) if not rem else []
    # F14: rating drift across snapshots + reformulation mentions in reviews.
    # Both are best-effort: a comments/snapshot outage must not break the
    # dossier (the <2-snapshot case just reports ready=False).
    drift = {'ready': False, 'reformulation_mentions': 0}
    try:
        snaps = ch(f"SELECT snapshot_date, rating_avg, want FROM "
                   f"fragrance_snapshots WHERE id = {int(pid)} "
                   f"ORDER BY snapshot_date")
        if len(snaps) >= 2 and snaps[0].get('rating_avg') is not None \
                and snaps[-1].get('rating_avg') is not None:
            drift = {'ready': True,
                     'from': str(snaps[0]['snapshot_date']),
                     'to': str(snaps[-1]['snapshot_date']),
                     'rating_delta': round(snaps[-1]['rating_avg']
                                           - snaps[0]['rating_avg'], 2),
                     'want_delta': (snaps[-1].get('want') or 0)
                     - (snaps[0].get('want') or 0)}
    except Exception:
        pass
    try:
        rfm = ch_comments(
            f"SELECT count() AS n FROM comments WHERE pid = {int(pid)} "
            f"AND match(lowerUTF8(text), "
            f"'reformulat|new batch|used to be|vintage version|discontinued')")
        drift['reformulation_mentions'] = int(rfm[0]['n']) if rfm else 0
    except Exception:
        pass
    return {'p': p, 'reminds': rem, 'alsoLiked': alk,
            'opinions': {'pros': opinions('pros'), 'cons': cons_rows, 'n': oprec},
            'dupes': dup, 'dupes_all': _all_dupes, 'layers': build_layer_ideas(pid, excl),
            'contentLike': cl, 'drift': drift}


def build_similar_ex(pid, fam, brand, note, limit):
    """«Like this, but…» — the anchor's reminds neighbours (dupes() vote
    threshold, both edge directions) minus one family/house/note exclusion.
    Dropdown options are counted over the UNFILTERED candidate set."""
    if not ch(f"SELECT id FROM fragrances WHERE id = {pid}"):
        return None
    cands = ch(f"""
        SELECT f.id AS id, f.brand AS brand, f.name AS name, f.year AS year,
               f.family_norm AS family, f.rating_avg AS rating,
               s.ud.1 AS up, s.ud.2 AS down, s.ud.1 + s.ud.2 AS v,
               {_NOTE_ARR} AS notes
        FROM (SELECT oid, max_by((up_votes, down_votes),
                                (up_votes, -down_votes, d)) AS ud
              FROM (SELECT similar_id AS oid, up_votes, down_votes, 1 AS d
                    FROM fragrance_similar WHERE id = {pid} AND kind = 'reminds'
                    UNION ALL
                    SELECT id AS oid, up_votes, down_votes, 0 AS d
                    FROM fragrance_similar WHERE similar_id = {pid} AND kind = 'reminds')
              GROUP BY oid HAVING ud.1 > ud.2 AND ud.1 >= 20) AS s
        INNER JOIN fragrances AS f ON f.id = s.oid
        WHERE {_TROLL_GATE} AND f.id != {pid}
        ORDER BY s.ud.1 + s.ud.2 DESC, f.id ASC LIMIT 400""")
    fam_l, note_l = fam.lower(), note.lower()
    rows, bc, nc = [], {}, {}
    for c in cands:
        for x in (c['notes'] or []):
            if x:
                nc[x] = nc.get(x, 0) + 1
        bc[c['brand']] = bc.get(c['brand'], 0) + 1
        if fam_l and (c['family'] or '').lower() == fam_l:
            continue
        if brand and c['brand'] == brand:
            continue
        if note_l and any((x or '').lower() == note_l for x in (c['notes'] or [])):
            continue
        rows.append({'id': c['id'], 'brand': c['brand'], 'name': c['name'],
                     'year': c['year'], 'rating': c['rating'],
                     'up': c['up'], 'down': c['down'], 'v': c['v']})
    # review-7 #5: Wilson × evidence ranking + agreement % (same model as
    # dupes) — the raw neighbour order led with small-sample rows
    for r in rows:
        r['agree'] = round(100.0 * (r['up'] or 0) / max(1, (r['up'] or 0) + (r['down'] or 0)))
    rows.sort(key=lambda r: (-_wilson(r['up'] or 0, r['down'] or 0)
                             * math.log1p((r['up'] or 0) + (r['down'] or 0)), r['id']))
    # review-8: agreement floor — the Wilson lower bound of the up-share must
    # reach 0.50, so a "62% agreement" row backed by few voters cannot lead;
    # the count the floor removes rides back for the summary
    kept = [r for r in rows if _wilson(r['up'] or 0, r['down'] or 0) >= 0.50]
    dropped = len(rows) - len(kept)
    bt = sorted(bc.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    nt = sorted(nc.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    fc = {}   # review-7: family options came from the catalog top-30 — count
    for c in cands:   # the candidates' own families instead
        if c['family']:
            fc[c['family']] = fc.get(c['family'], 0) + 1
    ft = sorted(fc.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    return {'rows': kept[:limit], 'dropped': dropped,
            'excluded': {'family': fam, 'brand': brand, 'note': note},
            'options': {'brands': [k for k, _ in bt], 'notes': [k for k, _ in nt],
                        'families': [k for k, _ in ft]}}


def build_opinion_phrases(kind, limit=16):
    """Most frequent community opinion phrases — powers the 'people say' facet.
    Uses the same token-containment merge as /analytics so near-duplicate
    forms ("Excellent value for the price" / "Exceptional value for the
    price") don't split into separate chips."""
    kind = 'cons' if kind == 'cons' else 'pros'
    merged = _merge_phrases(kind, limit=int(limit), pool=400)
    out = []
    for m in merged:
        # split the merged vote total by the merged net: u - d = net, u + d = n
        out.append({'t': m['text'], 'c': m['c'],
                    'u': int((m['n'] + m['net']) / 2), 'd': int((m['n'] - m['net']) / 2)})
    return out


def get_desc(pid):
    """Full description + canonical URL for one perfume. The graph payload
    ships neither (review P9); the details panel fetches this when a node is
    opened — and it is the complete text, not the old 220-char stub."""
    if not _dig(str(pid).strip()):
        return None
    rows = ch(f"SELECT url, ifNull(description,'') AS description"
              f" FROM fragrances WHERE id = {int(pid)}")
    if not rows:
        return None
    return {'url': rows[0]['url'], 'desc': rows[0]['description']}


def build_wear_today(season, daypart, genders, dirs, temp=None, ids=None):
    """Review FIX5: the old ranking put niche novelties on the podium (a 2026
    release with 23 rating votes topped Winter/night). Now: smoothed season +
    daypart share x log(votes) — the log term rewards evidence, the >= 300
    seasonal-vote floor keeps single-season fads out, and at most 2 rows per
    brand survive (Brazilian houses used to fill half the list).
    F13: an explicit temperature overrides the season picker."""
    if temp is not None:
        season = ('winter' if temp < 8 else 'summer' if temp >= 24
                  else 'spring' if temp < 16 else 'autumn')
    season = season if season in SEASON_KEYS else 'summer'
    daypart = daypart if daypart in DAYPART_KEYS else 'night'
    w = [_TROLL_GATE, 'rating_avg IS NOT NULL']
    g = [x for x in re.split(r'[\s,]+', genders) if x in ('female', 'male', 'unisex')]
    if g:
        w.append("gender IN (" + ','.join("'%s'" % x for x in g) + ")")
    d = [x for x in re.split(r'[\s,]+', dirs) if x in DIR_ORDER]
    if d:
        w.append("toString(direction) IN (" + ','.join("'%s'" % x for x in d) + ")")
    if ids:
        w.append("id IN (" + ','.join(map(str, ids)) + ")")
    stot = ("ifNull(seasons['winter'],0)+ifNull(seasons['spring'],0)"
            "+ifNull(seasons['summer'],0)+ifNull(seasons['autumn'],0)")
    dtot = "ifNull(daypart['day'],0)+ifNull(daypart['night'],0)"
    bs = f"(ifNull(seasons['{season}'],0) + 12.5) / ({stot} + 50)"
    bd = f"(ifNull(daypart['{daypart}'],0) + 25.0) / ({dtot} + 50)"
    score = f"(0.65 * ({bs}) + 0.35 * ({bd})) * log(2 + ({stot}) + ({dtot}))"
    rows = ch(f"""
        SELECT id, brand, name, year, rating_avg AS rating, ifNull(rating_votes,0) AS votes,
               ifNull(seasons['{season}'],0) AS sv, ifNull(daypart['{daypart}'],0) AS dv
        FROM fragrances
        WHERE {' AND '.join(w)} AND ({stot}) >= 300 AND ({dtot}) >= 50
          AND ifNull(seasons['{season}'],0) >= 30 AND ifNull(daypart['{daypart}'],0) >= 10
          AND ifNull(daypart['{daypart}'],0) * 2 >= ({dtot})
        ORDER BY {score} DESC, id ASC
        LIMIT 80""")
    out, per_brand = [], {}
    for r in rows:
        b = r['brand']
        if per_brand.get(b, 0) >= 2:
            continue
        per_brand[b] = per_brand.get(b, 0) + 1
        out.append(r)
        if len(out) >= 24:
            break
    return out


def build_layer_ideas(pid, excl=None):
    """Review #6: layering pairs the same voters also like ('reminds'/'also_liked'
    edges) whose accords complement instead of overlap. Scored in Python:
    complementary accords + pyramid crossover (one's base under the other's
    heart/top). Review FIX4: anything already shown as a smells-like or a dupe
    is excluded — the same perfume in two lists read as a contradiction."""
    rows = ch(f"SELECT brand, name, rating_avg AS rating, accords, top_notes, middle_notes, base_notes, flat_notes"
              f" FROM fragrances WHERE id = {pid}")
    if not rows:
        return None
    x = rows[0]
    excl = excl or set()
    cands = ch(f"""
        SELECT f.id AS id, f.brand AS brand, f.name AS name, f.rating_avg AS rating,
               f.accords AS accords, f.top_notes AS top_notes, f.middle_notes AS middle_notes,
               f.base_notes AS base_notes, f.flat_notes AS flat_notes, s.v AS v, s.kind AS kind
        FROM ((SELECT similar_id AS sid, up_votes + down_votes AS v, 'reminds' AS kind
              FROM fragrance_similar
              WHERE id = {pid} AND kind = 'reminds' AND up_votes + down_votes >= 5
              ORDER BY v DESC, similar_id ASC LIMIT 25)
             UNION ALL
             /* review-7: also-liked candidates need votes too and are ranked
                behind the smells-like ones below — they used to fill 4 of the
                top 5 layer ideas for Sauvage/Aventus */
             (SELECT similar_id AS sid, up_votes + down_votes AS v, 'also_liked' AS kind
             FROM fragrance_similar
             WHERE id = {pid} AND kind = 'also_liked' AND up_votes + down_votes >= 5
             ORDER BY v DESC, similar_id ASC LIMIT 25)) AS s
        INNER JOIN fragrances AS f ON f.id = s.sid
        ORDER BY s.v DESC, s.sid ASC LIMIT 60""")
    accX = set(x['accords'])
    baseX = set(x['base_notes']) | set(x.get('flat_notes') or [])
    heartX = set(x['top_notes']) | set(x['middle_notes']) | set(x.get('flat_notes') or [])
    out = []
    seen = set()   # review-7: a perfume on both edge kinds counts once, as reminds
    for c in cands:
        if c['id'] == pid or c['id'] in excl or c['id'] in seen:
            continue
        seen.add(c['id'])
        accY = set(c['accords'])
        baseY = set(c['base_notes']) | set(c.get('flat_notes') or [])
        heartY = set(c['top_notes']) | set(c['middle_notes']) | set(c.get('flat_notes') or [])
        comp = len(accY - accX) + len(accX - accY)
        blend = len(baseY & heartX) + len(baseX & heartY)
        if comp + blend == 0:
            continue
        if comp == 0 and c['rating'] is not None and x['rating'] is not None \
                and abs(c['rating'] - x['rating']) <= 0.15:
            continue  # near-identical accords and rating — a dupe, not a layer
        hint = []
        via = sorted(baseY & heartX)[:2] or sorted(baseX & heartY)[:2]
        if via:
            hint.append('blends via ' + ', '.join(via))
        adds = sorted(accY - accX)[:3]
        if adds:
            hint.append('adds ' + ', '.join(adds))
        out.append({'id': c['id'], 'brand': c['brand'], 'name': c['name'], 'rating': c['rating'],
                    'v': c['v'], 'hint': '; '.join(hint), 'score': blend * 2 + comp,
                    'kind': c['kind']})
    # review-7: smells-like first — also-liked pairs only fill the gaps
    out.sort(key=lambda r: (0 if r['kind'] == 'reminds' else 1, -r['score'], r['id']))
    return out[:5]


def _catalog_note_counts():
    """note -> distinct-perfume count over the whole catalogue — the same
    unit as the per-slice queries (count(DISTINCT id)); occurrence counts
    would double-count a note listed in two tiers and inflate the baseline."""
    rows = ch(f"SELECT x AS n, count(DISTINCT id) AS c FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances)"
              " ARRAY JOIN ns AS x WHERE x != '' GROUP BY x")
    return {r['n']: r['c'] for r in rows}


def _signature(notes, cat, slice_tot=None):
    """Signature notes measured against the whole catalogue (review #10):
    lift = slice's share of note occurrences / catalogue's share — not raw
    counts. Guard: >= 5 occurrences in the slice (review-7 #8) so tiny
    slices don't top it.
    review-4 #5: slice_tot = the slice's WHOLE note occurrences — the old
    top-40-only denominator inflated lifts (Chanel ×1.34)."""
    tot = slice_tot or sum(x['c'] for x in notes) or 1
    cat_tot = sum(cat.values()) or 1
    out = []
    for x in notes:
        cc = cat.get(x['n'], 0)
        if x['c'] < 5 or not cc:
            continue
        out.append({'n': x['n'], 'c': x['c'],
                    'lift': round(_shrunk_lift(x['c'], tot, cc / cat_tot), 1)})
    out.sort(key=lambda r: (-r['lift'], -r['c']))
    return out[:10]


def _fill_timeline(rows):
    """review-3: empty decades were dropped, so 1950 sat next to 1970 —
    fill the gaps with zeros to keep the axis linear."""
    if not rows:
        return []
    tl = {int(r['d']): int(r['c']) for r in rows}
    d0, d1 = min(tl), max(tl)
    return [[d, tl.get(d, 0)] for d in range(d0, d1 + 10, 10)]


def build_perfumer(name):
    """Perfumer profile: stats, signature notes, top-30 perfumes by rating votes."""
    h = _hl(name[:200])
    # review-3: stats first — an unknown name should not run the other 8
    # queries (2.6 s); stop as soon as n = 0
    # review-5 :48 — vote-weighted average, the same aggregation Analytics'
    # top_perfumers uses (the plain avg() disagreed with it)
    stats = ch(f"SELECT count() AS n,"
               f" round(sum(ifNull(rating_avg,0) * ifNull(rating_votes,0))"
               f" / nullIf(sum(ifNull(rating_votes,0)), 0), 2) AS avg_r,"
               f" min(year) AS y0, max(year) AS y1"
               f" FROM fragrances WHERE has(perfumers, {h})")[0]
    if not stats['n']:
        return {'name': name, 'stats': stats}
    rows = ch(f"""SELECT id, brand, name, year, rating_avg AS rating, ifNull(rating_votes,0) AS rvotes,"""
              f""" toString(direction) AS dir,"""
              f""" ifNull(have,0)+ifNull(had,0)+ifNull(want,0) AS votes, family, url,"""
              f""" length(perfumers) AS np"""
              f""" FROM fragrances WHERE has(perfumers, {h})"""
              f""" ORDER BY rating_votes DESC, id ASC LIMIT 30""")
    # review-3: the perfumer page rendered only 2 cards because these mixes
    # were never returned — same shape as the brand dossier
    dirs = ch(f"SELECT toString(direction) AS d, count() AS c FROM fragrances"
              f" WHERE has(perfumers, {h}) GROUP BY d ORDER BY c DESC")
    genders = ch(f"SELECT gender AS g, count() AS c FROM fragrances"
                 f" WHERE has(perfumers, {h}) GROUP BY g ORDER BY c DESC")
    accords = ch(f"SELECT x AS n, count() AS c FROM (SELECT accords AS a FROM fragrances"
                 f" WHERE has(perfumers, {h})) ARRAY JOIN a AS x WHERE x != ''"
                 f" GROUP BY x ORDER BY c DESC LIMIT 12")
    # review-4 #5: no SQL LIMIT — the full list feeds the lift denominator
    # review-7: troll-gated + flag-filtered like the linked Search (build_brand)
    # count(DISTINCT id): a note in two position arrays counted twice
    notes_all = ch(f"SELECT x AS n, count(DISTINCT id) AS c FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances"
                   f" WHERE has(perfumers, {h}) AND {_TROLL_GATE} AND {_NOT_FLAGGED}) ARRAY JOIN ns AS x WHERE x != ''"
                   f" GROUP BY x ORDER BY c DESC")
    slice_tot = sum(x['c'] for x in notes_all) or 1
    notes40 = notes_all[:40]
    timeline = ch(f"SELECT intDiv(year,10)*10 AS d, count() AS c FROM fragrances"
                  f" WHERE has(perfumers, {h}) AND year IS NOT NULL AND year >= 1900"
                  " GROUP BY d ORDER BY d")
    cat = cached('cat_notes', _catalog_note_counts)
    # review-5 :48 — Houses section: which houses this nose worked for, with
    # launch counts and active years (co-credited works count for each nose)
    houses = ch(f"SELECT brand, count() AS n, min(year) AS y0, max(year) AS y1"
                f" FROM fragrances WHERE has(perfumers, {h}) AND brand != ''"
                f" GROUP BY brand ORDER BY n DESC LIMIT 20")
    # review-7: the 20-row cut needs its denominator — Morillas showed 20 of 558
    house_total = ch(f"SELECT count() AS n FROM (SELECT brand FROM fragrances"
                     f" WHERE has(perfumers, {h}) AND brand != '' GROUP BY brand)")[0]['n']
    # review-8 feature: collaborations — other noses sharing credits, ranked
    # by shared works; 4 sample (id, name) pairs let the client link the works
    # review-9 P2-18: arrayDistinct dedupes a collaborator listed twice on one
    # perfume (perfumers is a free-form array), so count() no longer double-counts
    collabs = ch(f"SELECT other AS collab, count() AS n,"
                 # review-9 P2-7: arraySort + slice keeps a DETERMINISTIC sample —
                 # groupArray(4) returned an arbitrary, rebuild-varying 4 works
                 f" arraySlice(arraySort(groupArray((id, concat(brand, ' · ', name)))), 1, 4) AS works"
                 f" FROM (SELECT id, brand, name, arrayJoin(arrayDistinct(arrayFilter(x -> x != {h}, perfumers))) AS other"
                 f" FROM fragrances WHERE has(perfumers, {h}))"
                 f" WHERE other != '' GROUP BY other ORDER BY n DESC, collab ASC LIMIT 12")
    return {'name': name, 'stats': stats, 'dirs': dirs, 'genders': genders,
            'accords': accords, 'notes': notes40[:10],
            'signature': _signature(notes40, cat, slice_tot),
            'timeline': _fill_timeline(timeline), 'perfumes': rows,
            'houses': houses, 'houseTotal': house_total, 'collabs': collabs}


# review-8 feature: collection release history — a house's releases grouped by
# collection; empty/'new'/'unknown'/'other' stay a separate unsorted group
def build_collection_history(brand):
    h = _hl(brand[:200])
    rows = ch(f"SELECT collection AS coll, id, name, year, perfumers, top_notes"
              f" FROM fragrances WHERE brand = {h}")
    groups = OrderedDict()
    for r in rows:
        c = (r['coll'] or '').strip()
        key = c if c and c not in ('new', 'unknown', 'other') else ''
        g = groups.setdefault(key, {'coll': key, 'n': 0, 'y0': None, 'y1': None, 'members': []})
        g['n'] += 1
        y = r['year']
        if y:
            g['y0'] = y if g['y0'] is None else min(g['y0'], y)
            g['y1'] = y if g['y1'] is None else max(g['y1'], y)
        pf = r['perfumers'] or []
        g['members'].append({'id': r['id'], 'name': r['name'], 'year': r['year'],
                             'conc': _concentration(r['name']),
                             'pf': pf[0] if pf else '',
                             'top': (r['top_notes'] or [])[:3]})
    # review-9 P2-17: order each group's members by release year (unknown years
    # last), then id — the unordered query made the UI's first-twelve change
    # between rebuilds and could hide a collection's earliest editions
    for g in groups.values():
        g['members'].sort(key=lambda m: (not m['year'], m['year'] or 0, m['id']))
    out = sorted(groups.values(), key=lambda g: -g['n'])
    unk = [g for g in out if not g['coll']]
    return {'brand': brand, 'total': len(rows),
            'groups': [g for g in out if g['coll']] + unk}


def build_brand(name):
    """Brand/house dossier: collection stats, direction & gender mix, signature
    notes, top perfumers, top accords, and the house's most-voted releases.
    Heavy ClickHouse aggregation (GROUP BY + ARRAY JOIN over the brand slice)."""
    h = _hl(name[:200])
    w = f"brand = {h}"
    # review-3 ff7: the header counts every perfume of the house (the old
    # rating_avg IS NOT NULL filter counted only rated ones — Dua Brand showed
    # 2,095 against its own charts' 3,347), and the quality averages skip
    # NULLs instead of counting them as 0 (Clash price-value 0.94 vs 3.75).
    stats = ch(f"SELECT count() AS n,"
               # review-7: the tooltip said vote-weighted, the code was
               # avg(rating_avg) — Dua showed 3.79 against 4.01 weighted
               f" round(sum(ifNull(rating_avg,0) * ifNull(rating_votes,0))"
               f" / nullIf(sum(ifNull(rating_votes,0)), 0), 2) AS avg_r,"
               f" min(year) AS y0, max(year) AS y1,"
               f" sum(ifNull(have,0)+ifNull(had,0)+ifNull(want,0)) AS votes,"
               f" round(avg(longevity_avg),2) AS lng,"
               f" round(avg(sillage_avg),2) AS sil,"
               f" round(avg(price_value_avg),2) AS val"
               f" FROM fragrances WHERE {w}")[0]
    # review-3: unknown names ran all 9 queries (2.6 s) — stop after stats
    if not stats['n']:
        return {'name': name, 'stats': stats}
    dirs = ch(f"SELECT toString(direction) AS d, count() AS c FROM fragrances"
              f" WHERE {w} GROUP BY d ORDER BY c DESC")
    genders = ch(f"SELECT gender AS g, count() AS c FROM fragrances"
                 f" WHERE {w} GROUP BY g ORDER BY c DESC")
    perfumers = ch(f"SELECT x AS n, count() AS c FROM (SELECT perfumers AS ps FROM fragrances"
                   f" WHERE {w}) ARRAY JOIN ps AS x WHERE x != ''"
                   f" GROUP BY x ORDER BY c DESC LIMIT 8")
    # review-4 #5: no SQL LIMIT — the full list feeds the lift denominator
    # review-7: the troll gate + flag filter match the linked Search ("find in
    # Search" carries mv=0 but sort=rating applies _NOT_FLAGGED) — the chips
    # used to count perfumes Search then hides (Dua Caramel ×306 → 171)
    # count(DISTINCT id): a note in two position arrays counted twice
    notes_all = ch(f"SELECT x AS n, count(DISTINCT id) AS c FROM (SELECT id, {_NOTE_ARR} AS ns FROM fragrances"
                   f" WHERE {w} AND {_TROLL_GATE} AND {_NOT_FLAGGED}) ARRAY JOIN ns AS x WHERE x != ''"
                   f" GROUP BY x ORDER BY c DESC")
    slice_tot = sum(x['c'] for x in notes_all) or 1
    notes40 = notes_all[:40]
    accords = ch(f"SELECT x AS n, count() AS c FROM (SELECT accords AS a FROM fragrances"
                 f" WHERE {w}) ARRAY JOIN a AS x WHERE x != ''"
                 f" GROUP BY x ORDER BY c DESC LIMIT 12")
    rows = ch(f"SELECT id, brand, name, year, rating_avg AS rating,"
              f" ifNull(rating_votes,0) AS rvotes, toString(direction) AS dir, url FROM fragrances"
              f" WHERE {w} ORDER BY rating_votes DESC, id ASC LIMIT 30")
    timeline = ch(f"SELECT intDiv(year,10)*10 AS d, count() AS c FROM fragrances"
                  f" WHERE {w} AND year IS NOT NULL AND year >= 1900"
                  " GROUP BY d ORDER BY d")
    cat = cached('cat_notes', _catalog_note_counts)
    return {'name': name, 'stats': stats, 'dirs': dirs, 'genders': genders,
            'perfumers': perfumers, 'notes': notes40[:12], 'accords': accords,
            'signature': _signature(notes40, cat, slice_tot),
            'timeline': _fill_timeline(timeline), 'perfumes': rows}


# ---- review-2 builders: occasion picker, 3-favourite recommendations,
# ---- per-note dossiers -----------------------------------------------------
# review-4 #5: word-bounded — bare substrings put "transports" (sPORT) in
# Gym and "blend of dates" (DATE) in Date night
OCC_ASPECTS = {
    'office': (r'\\b(office|workplace|business|professional|classroom|meeting)s?\\b|\\b(at|for) (the )?work\\b|\\bsubtle enough\\b',
               r'\\b(office|workplace|business)s?\\b|\\b(at|for) (the )?work\\b'),
    'date': (r'\\b(date|romantic|night out|sexy|charm)s?\\b|\\b(seduct|intimat)',
             r'\\b(date|romantic)s?\\b|\\b(seduct|intimat)'),
    'gym': (r'\\b(gym|sport|workout|sweat)s?\\b',
            r'\\b(gym|sport|workout)s?\\b'),
    # F11: extra occasion tabs (pro = endorsement, con = warning)
    'wedding': (r'\\b(wedding|bridal|ceremony|vows|aisle|reception)s?\\b',
                r'\\b(wedding|bridal)s?\\b'),
    'travel': (r'\\b(travel|vacation|carry-on|carry on|summer holiday)s?\\b',
               r'\\b(travel|vacation)s?\\b'),
    'holiday': (r'\\b(christmas|winter holiday|festive|new year|holiday season)s?\\b',
                r'\\b(christmas|festive)s?\\b'),
    'school': (r'\\b(school|college|university|classroom|lecture)s?\\b',
               r'\\b(school|college)s?\\b'),
    'summer': (r'\\b(summer|beach|heat|hot weather|tropical)s?\\b',
               r'\\b(summer|heat)s?\\b'),
    'compliment': (r'\\b(compliment|complimented|people ask|signature scent)s?\\b',
                   r'\\b(compliment)s?\\b'),
}
# review-7 #5: gym's pro regex carried "shower" — "shower gel" scent notes
# qualified 4 of the 10 rows without endorsing the occasion. Fruit-date
# phrases ("dates and dried fruits") are flavour talk, not endorsements either.
OCC_EXCL = {'date': r'\\bdates? (and|of)\\b'}
# review-5: the displayed quote must ENDORSE the use — the broad regex matched
# "compares this to sport scents" for Gym. Strict quotes need an endorsement
# verb; both tiers drop comparison phrasing ("compar*", "like a", "too … for").
OCC_QUOTE_RE = (r'\\b(perfect|great|good|best|ideal|amazing|excellent|love|loved|'
                r'wear|wore|wearing|use|used|using|recommend|suitable|right|'
                r'fits?|works?|worked|appropriate|polite|subtle|fresh|'
                r'comfortable|safe|signature)\\b')
OCC_CMP_RE = (r'\\b(compar\\w*|similar to|like a|instead of|rather than|unlike|'
              r'too (strong|heavy|much|warm|sweet) for|not for|'
              r'olfactory work|work of art|pieces? of work)\\b')


def build_occasion(name):
    """Review feature: perfumes whose reviewers explicitly endorse (or warn
    about) one occasion. Net phrase score with an evidence floor, troll gate,
    <= 2 per brand. Regexes are fixed constants — never user input."""
    pro_re, con_re = OCC_ASPECTS[name]
    # review-7 #5: comparison phrasing ("compares this to a sport scent")
    # inflated the PRO net and fruit "dates and/of" phrasing crept into the
    # date net — both drop at SQL level now; the tab scores net = pnet − cnet
    # so complaints subtract instead of adding evidence
    excl_re = OCC_EXCL.get(name, '')
    ne = f"AND NOT match(lowerUTF8(text), '{excl_re}')" if excl_re else ''
    rows = ch(f"""
        SELECT perfume_id AS id,
               sumIf(up_votes - down_votes, kind = 'pros'
                     AND match(lowerUTF8(text), '{pro_re}')
                     AND NOT match(lowerUTF8(text), '{OCC_CMP_RE}') {ne}) AS pnet,
               sumIf(up_votes - down_votes, kind = 'cons'
                     AND match(lowerUTF8(text), '{con_re}') {ne}) AS cnet,
               argMaxIf(text, up_votes, kind = 'pros'
                        AND match(lowerUTF8(text), '{pro_re}')
                        AND match(lowerUTF8(text), '{OCC_QUOTE_RE}')
                        AND NOT match(lowerUTF8(text), '{OCC_CMP_RE}') {ne}) AS why
        FROM perfume_opinions
        GROUP BY perfume_id
        HAVING pnet > 0 AND pnet - cnet >= 2
        ORDER BY pnet - cnet DESC, perfume_id ASC
        LIMIT 80""")
    if not rows:
        return []
    ids = ','.join(str(int(r['id'])) for r in rows)
    meta = {r['id']: r for r in ch(
        f"SELECT id, brand, name, ifNull(year,0) AS year, rating_avg AS rating,"
        f" ifNull(rating_votes,0) AS votes FROM fragrances"
        f" WHERE id IN ({ids}) AND {_TROLL_GATE} AND rating_avg IS NOT NULL"
        f"  AND ifNull(rating_votes,0) >= 50")}
    out, per_brand = [], {}
    for r in rows:
        m = meta.get(r['id'])
        if not m:
            continue
        # review-7 #5: "Dior Homme Sport 2021" qualified for Gym on the word
        # in its NAME — a model line is not an occasion endorsement — and the
        # quote must endorse the occasion (no unquoted fallback rows)
        if name == 'gym' and re.search(r'(?i)\bsport\b', m['name'] or ''):
            continue
        why = (r['why'] or '').strip()
        if not why:
            continue
        b = m['brand']
        if per_brand.get(b, 0) >= 2:
            continue
        per_brand[b] = per_brand.get(b, 0) + 1
        out.append({'id': m['id'], 'brand': m['brand'], 'name': m['name'],
                    'year': m['year'], 'rating': round(m['rating'], 2),
                    'votes': m['votes'], 'net': int(r['pnet']) - int(r['cnet']),
                    'why': why[:120]})
        if len(out) >= 12:
            break
    return out


def build_recommend(ids, neg=()):
    """Review feature: start from up to five favourites — the union of their
    'smells like' neighbourhoods, ranked by how many of the inputs share the
    edge, then Wilson confidence, then popularity.
    Feature #4 (Claude review): `neg` seeds (Tried / low-star shelf items)
    join the same neighbourhood query; a candidate anchored only to them is
    dropped, and every agreed dislike-edge demotes the pick."""
    ids = list(dict.fromkeys(int(x) for x in ids if x))[:5]
    neg = [x for x in dict.fromkeys(int(x) for x in neg if x) if x not in ids][:10]
    if not ids:
        return []
    pos_set = set(ids)
    in_set = ','.join(map(str, ids + neg))
    # Normalise edge direction: src is always one of the inputs, oid always a
    # neighbour. (The raw OR let an input's own reverse edges make the input
    # itself a candidate with its neighbours as fake sources.)
    rows = ch(f"""
        SELECT if(s.id IN ({in_set}), s.id, s.similar_id) AS src,
               if(s.id IN ({in_set}), s.similar_id, s.id) AS oid,
               s.up_votes AS up, s.down_votes AS down
        FROM fragrance_similar AS s
        WHERE s.kind = 'reminds' AND s.id != s.similar_id
          AND (s.id IN ({in_set}) OR s.similar_id IN ({in_set}))""")
    agg = {}
    for r in rows:
        a = agg.setdefault(r['oid'], [0, 0, {}])
        se = a[2].setdefault(r['src'], [0, 0])
        # review-7 #5: the table stores both directions of an edge, so the
        # normalised (src, oid) pair sees the same votes twice — max per pair,
        # sum across DIFFERENT sources (the doubled counts inflated the floors)
        se[0] = max(se[0], r['up'] or 0)
        se[1] = max(se[1], r['down'] or 0)
        a[0] = sum(v[0] for v in a[2].values())
        a[1] = sum(v[1] for v in a[2].values())
    if not agg:
        return []
    # cycle-3 P2-4: the old code cut candidates to 500 by a meta-independent
    # score BEFORE metadata eligibility/popularity/diversification — with seeds
    # 9828,33519,485,14982,3 that dropped candidate 26059 from the uncapped
    # top 20. Fetch metadata for ALL candidates in batches, then rank by the
    # final score (the round-robin below still diversifies across seeds)
    all_oids = list(agg.keys())
    meta = {}
    for i in range(0, len(all_oids), 500):
        chunk = ','.join(str(o) for o in all_oids[i:i + 500])
        for r in ch(
                f"SELECT id, brand, name, ifNull(year,0) AS year, rating_avg AS rating,"
                f" ifNull(rating_votes,0) AS votes FROM fragrances"
                f" WHERE id IN ({chunk}) AND {_TROLL_GATE} AND rating_avg IS NOT NULL"
                f"  AND ifNull(rating_votes,0) >= 20"):
            meta[r['id']] = r
    out = []
    for oid, (up, down, srcmap) in agg.items():
        m = meta.get(oid)
        if not m:
            continue
        w = _wilson(up, down)
        # review-4 #5: a source counts only when its own edge is agreed
        # (up > down, up >= 10); score sums those edges' Wilson scores
        qual = [(u, d) for s, (u, d) in srcmap.items() if s in pos_set and u > d and u >= 10]
        # feature #4: agreed edges from neg seeds demote the pick (~one good
        # edge each); with no positive anchor the candidate is pushed away
        qual_neg = [(u, d) for s, (u, d) in srcmap.items()
                    if s not in pos_set and u > d and u >= 10]
        pos_srcs = sorted(s for s in srcmap if s in pos_set)
        if not pos_srcs or (qual_neg and not qual):
            continue
        score = (100 * len(qual)
                 + 40 * sum(_wilson(u, d) for u, d in qual)
                 + math.log(1 + m['votes']))
        if qual_neg:
            score -= 120 * len(qual_neg)
        out.append((score, oid, m, up, down, w, pos_srcs))
    out.sort(key=lambda t: (-t[0], t[1]))
    # review-7: round-robin across seeds — a plain score sort let one seed's
    # neighbourhood fill 7 of the top 10
    buckets = {}
    for t in out:
        smap = agg[t[1]][2]
        # cycle-2 P2-3: deterministic seed tie-break — max() on a tie returned the
        # first seed in query order, so reversed input reshuffled the round-robin
        primary = max(smap, key=lambda s: (smap[s][0], -s)) if smap else 0
        buckets.setdefault(primary, []).append(t)
    final = []
    for i in range(max((len(b) for b in buckets.values()), default=0)):
        for b in buckets.values():
            if i < len(b):
                final.append(b[i])
    return [{'id': m['id'], 'brand': m['brand'], 'name': m['name'], 'year': m['year'],
             'rating': round(m['rating'], 2), 'votes': m['votes'], 'up': up, 'down': down,
             'wilson': round(w, 4), 'in': srcs}
            for _, oid, m, up, down, w, srcs in final[:20]]


def build_note_page(name):
    """Review feature: a /note/<name> dossier — how often the note rides along
    with each decade's launches (share, not raw counts), top perfumes carrying
    it, its most common companions (with catalogue lift) and the brands
    over-using it. Returns None when the note does not exist."""
    name = name.strip()[:60]
    if not name:
        return None
    h = _hl(name)
    n = ch(f"SELECT uniqExact(id) AS n FROM fragrances"
           f" WHERE arrayExists(x -> x = {h}, {_NOTE_ARR})")[0]['n']
    if not n:
        # case-insensitive fallback: resolve the canonical spelling first
        canon = ch(f"SELECT any(note) AS x FROM (SELECT arrayJoin({_NOTE_ARR}) AS note"
                   f" FROM fragrances) WHERE lowerUTF8(note) = lowerUTF8({h})")[0]['x']
        if not canon:
            return None
        name, h = canon, _hl(canon)
        n = ch(f"SELECT uniqExact(id) AS n FROM fragrances"
               f" WHERE arrayExists(x -> x = {h}, {_NOTE_ARR})")[0]['n']
    dec = ch(f"SELECT intDiv(year,10)*10 AS d, uniqExact(id) AS n FROM fragrances"
             f" WHERE year >= 1900 AND year <= 2027"
             f" AND arrayExists(x -> x = {h}, {_NOTE_ARR}) GROUP BY d ORDER BY d")
    tot = cached('dec_tot', lambda: ch(
        "SELECT intDiv(year,10)*10 AS d, count() AS n FROM fragrances"
        " WHERE year >= 1900 AND year <= 2027 GROUP BY d"))
    totm = {r['d']: r['n'] for r in tot}
    # review-3: empty decades were dropped (the axis jumped 1950 → 1970) —
    # fill the span with zero-share decades
    decm = {r['d']: r for r in dec}
    decades = []
    if dec:
        d0, d1 = min(decm), max(decm)
        for d in range(d0, d1 + 10, 10):
            r = decm.get(d)
            decades.append({'d': d, 'n': r['n'] if r else 0,
                            'tot': totm.get(d, 0),
                            'pct': round(100.0 * r['n'] / totm[d], 2) if r and totm.get(d) else 0})
    top = ch(f"SELECT id, brand, name, ifNull(year,0) AS year, rating_avg AS rating,"
             f" ifNull(rating_votes,0) AS votes, ifNull(want,0) AS want, url"
             f" FROM fragrances WHERE arrayExists(x -> x = {h}, {_NOTE_ARR})"
             f" ORDER BY rating_votes DESC, id ASC LIMIT 20")
    pair = ch(f"SELECT y AS n, uniqExact(id) AS c FROM (SELECT arrayJoin({_NOTE_ARR})"
              f" AS y, id FROM fragrances WHERE arrayExists(x -> x = {h}, {_NOTE_ARR}))"
              f" WHERE y != '' AND y != {h} GROUP BY y ORDER BY c DESC LIMIT 14")
    cat = cached('cat_notes', _catalog_note_counts)
    tot_p = cached('total_perfumes',
                     lambda: ch("SELECT count() AS n FROM fragrances")[0]['n']) or 1
    # lift = P(carries companion | carries note) / P(carries companion) — both
    # per-perfume shares (review-3 ff7: the old base divided by per-occurrence
    # shares across the four note tiers, inflating lift ~8x — Vanilla/Musk x9.44
    # against a real x1.14)
    # review-7 #8: shrunk lift everywhere; under c<5 the chip hides (None)
    pairs = [{'n': r['n'], 'c': r['c'],
              'lift': round(_shrunk_lift(r['c'], n, cat[r['n']] / tot_p), 2)
                      if (cat.get(r['n']) and r['c'] >= 5) else None}
             for r in pair]
    brands = ch(f"SELECT brand, uniqExact(id) AS c FROM fragrances"
                f" WHERE arrayExists(x -> x = {h}, {_NOTE_ARR})"
                f" GROUP BY brand ORDER BY c DESC LIMIT 60")
    btot = cached('brand_tot', lambda: ch(
        "SELECT brand, count() AS n FROM fragrances GROUP BY brand"))
    btotm = {r['brand']: r['n'] for r in btot}
    share = n / float(tot_p)
    over = []
    for r in brands:
        bn = btotm.get(r['brand'], 0)
        # review-7 #8: c>=5 replaces the brand-total>=3 floor — Beer/Ale
        # showed Wren Atelier ×1001.63 on a single perfume
        if r['c'] < 5 or not share:
            continue
        lift = _shrunk_lift(r['c'], bn, share)
        if lift >= 1.3:
            over.append({'brand': r['brand'], 'c': r['c'], 'n': bn, 'lift': round(lift, 2)})
    over.sort(key=lambda x: (-x['c'], -x['lift']))
    # pyramid position: perfumes listing the note in each field (exact name)
    pyr = ch(f"""SELECT countIf(arrayExists(x -> x = {h}, top_notes)) AS t,"""
             f""" countIf(arrayExists(x -> x = {h}, middle_notes)) AS m,"""
             f""" countIf(arrayExists(x -> x = {h}, base_notes)) AS b,"""
             f""" countIf(arrayExists(x -> x = {h}, flat_notes)) AS f"""
             f""" FROM fragrances""")[0]
    # review-8: rating-eligible counts (troll gate + flag filter — the same
    # gates /api/search applies without q), so the page can show catalog AND eligible
    g = f"{_TROLL_GATE} AND {_NOT_FLAGGED}"
    pe = ch(f"""SELECT countIf(arrayExists(x -> x = {h}, top_notes) AND {g}) AS t,"""
            f""" countIf(arrayExists(x -> x = {h}, middle_notes) AND {g}) AS m,"""
            f""" countIf(arrayExists(x -> x = {h}, base_notes) AND {g}) AS b,"""
            f""" countIf(arrayExists(x -> x = {h}, flat_notes) AND {g}) AS f"""
            f""" FROM fragrances""")[0]
    # review-7 #8: "same note, other spelling" = the reviewed alias table;
    # the old stem/6-char-prefix heuristic listed unrelated notes (Vanilla ->
    # Vanilla Orchid) and missed the real ones (Mandarin -> Mandarin Orange)
    low = name.lower()
    canon = _note_canon(low)
    aliases = []
    if canon:
        for v, c in cat.items():
            if c < 20 or v.lower() == low:
                continue
            if _note_canon(v.lower()) == canon:
                aliases.append({'name': v, 'n': c})
    aliases.sort(key=lambda r: (-r['n'], r['name']))
    return {'name': name, 'total': n, 'decades': decades, 'top': top,
            'pairs': pairs, 'overuse': over[:10],
            'pyramid': {'top': pyr['t'], 'mid': pyr['m'],
                        'base': pyr['b'], 'flat': pyr['f']},
            'pyrElig': {'top': pe['t'], 'mid': pe['m'],
                        'base': pe['b'], 'flat': pe['f']},
            'aliases': aliases[:8]}


# ---- snapshot diffs (review #9) ----
def build_snapshot_diff(ids=None):
    # U57: ids= restricts the three lists to a shelf, so "nothing changed"
    # is computed over the shelf itself, not the catalogue-wide top 20
    """Compare the two most recent catalogue snapshots (fragrance_snapshots):
    new releases, rising 'want' counts, rating movers. Reports ready=False
    until a second scrape has been captured via capture_snapshot.sql."""
    try:
        snaps = ch("SELECT toString(snapshot_date) AS d, count() AS n FROM fragrance_snapshots"
                   " GROUP BY d ORDER BY d DESC LIMIT 2")
    except Exception:
        return {'ready': False, 'snapshots': [], 'reason': 'snapshot table not created yet'}
    out = {'ready': False, 'snapshots': [[s['d'], s['n']] for s in reversed(snaps)]}
    if len(snaps) < 2:
        out['reason'] = 'need at least two captured snapshots'
        return out
    db, da = snaps[0]['d'], snaps[1]['d']      # newer, older
    B = f"snapshot_date = toDate('{db}')"
    A = f"snapshot_date = toDate('{da}')"
    new_n = ch(f"SELECT count() AS c FROM fragrance_snapshots"
               f" WHERE {B} AND id NOT IN (SELECT id FROM fragrance_snapshots WHERE {A})")[0]['c']
    idf = '' if not ids else ' AND id IN (' + ','.join(str(i) for i in ids) + ')'
    lim = ' LIMIT 50' if ids else ' LIMIT 20'   # shelf diffs were unbounded
    new = ch(f"SELECT id, brand, name, year, rating_votes AS rv FROM fragrance_snapshots"
             f" WHERE {B}{idf} AND id NOT IN (SELECT id FROM fragrance_snapshots WHERE {A})"
             f" ORDER BY rv DESC, id ASC{lim}")
    risers_n = ch(f"SELECT count() AS c FROM fragrance_snapshots AS b"
                  f" INNER JOIN fragrance_snapshots AS a ON a.id = b.id AND a.{A}"
                  f" WHERE b.{B} AND ifNull(b.want,0) > ifNull(a.want,0)")[0]['c']
    risers = ch(f"SELECT b.id, b.brand, b.name, ifNull(a.want,0) AS w0, ifNull(b.want,0) AS w1,"
                f" ifNull(b.want,0) - ifNull(a.want,0) AS dw FROM fragrance_snapshots AS b"
                f" INNER JOIN fragrance_snapshots AS a ON a.id = b.id AND a.{A}"
                f" WHERE b.{B}{idf} AND ifNull(b.want,0) > ifNull(a.want,0)"
                f" ORDER BY dw DESC, b.id ASC{lim}")
    movers = ch(f"SELECT b.id, b.brand, b.name, a.rating_avg AS r0, b.rating_avg AS r1,"
                f" b.rating_avg - a.rating_avg AS dr, b.rating_votes AS rv"
                f" FROM fragrance_snapshots AS b"
                f" INNER JOIN fragrance_snapshots AS a ON a.id = b.id AND a.{A}"
                f" WHERE b.{B}{idf} AND a.rating_avg IS NOT NULL AND b.rating_avg IS NOT NULL"
                f" AND a.rating_votes >= 50 AND b.rating_votes >= 100"
                f" AND abs(b.rating_avg - a.rating_avg) >= 0.1"
                f" ORDER BY abs(b.rating_avg - a.rating_avg) DESC, b.id ASC{lim}")
    gone_n = ch(f"SELECT count() AS c FROM fragrance_snapshots"
                f" WHERE {A} AND id NOT IN (SELECT id FROM fragrance_snapshots WHERE {B})")[0]['c']
    out.update({'ready': True, 'a': da, 'b': db, 'new_n': new_n, 'risers_n': risers_n,
                'gone_n': gone_n,
                'new': [{'id': r['id'], 'brand': r['brand'], 'name': r['name'],
                         'year': r['year'], 'rv': r['rv']} for r in new],
                'want_risers': [{'id': r['id'], 'brand': r['brand'], 'name': r['name'],
                                 'w0': r['w0'], 'w1': r['w1'], 'dw': r['dw']} for r in risers],
                'rating_movers': [{'id': r['id'], 'brand': r['brand'], 'name': r['name'],
                                   'r0': round(r['r0'], 2), 'r1': round(r['r1'], 2),
                                   'dr': round(r['dr'], 2), 'rv': r['rv']} for r in movers]})
    return out


# ---- community graph pathfinder (E5) ----
# BFS over fragrance_similar in both directions (reminds + also_liked edges).
# The graph is small-world (avg degree ~18, hubs in the thousands), so most
# pairs connect within 2-3 hops; frontier and edge caps keep worst cases sane.
_PATH_FRONTIER_CAP = 4000
_PATH_EDGE_CAP = 250000


def _path_nodes(ids):
    rows = ch("SELECT id, brand, name, year, url, rating_avg AS rating,"
              " ifNull(rating_votes,0) AS rvotes FROM fragrances"
              f" WHERE id IN ({','.join(map(str, ids[:20]))})")
    by = {r['id']: r for r in rows}
    return [by[i] for i in ids if i in by]


def build_pair(a, b):
    """feature #7: "why similar" explainer data for one pair — vote edges in
    both directions (both kinds) + shared/unique notes per pyramid tier and
    accords, computed from the cached dossiers."""
    pa, pb = get_perfume(a), get_perfume(b)
    if pa is None or pb is None:
        return None
    rows = ch(f"SELECT id, similar_id, kind, up_votes, down_votes FROM fragrance_similar"
              f" WHERE (id = {a} AND similar_id = {b}) OR (id = {b} AND similar_id = {a})")
    votes = [{'from': r['id'], 'to': r['similar_id'], 'kind': r['kind'],
              'up': r['up_votes'], 'down': r['down_votes']} for r in rows]
    na, nb = pa['p'], pb['p']

    def su(ka, kb, cap=12):
        sa, sb = set(ka or []), set(kb or [])
        return {'shared': sorted(sa & sb),
                'aOnly': sorted(sa - sb)[:cap], 'bOnly': sorted(sb - sa)[:cap]}

    _rows = ch(f"SELECT {_PAIR_COLS} FROM fragrances WHERE id IN ({a},{b})")
    _m = {r['id']: r for r in _rows}
    content, parts = None, None
    if a in _m and b in _m:
        _idf = _pair_idf()
        content, parts = pair_content(_pair_prep(_m[a], _idf),
                                      _pair_prep(_m[b], _idf))
    return {'a': {'id': a, 'brand': na.get('brand'), 'name': na.get('name')},
            'b': {'id': b, 'brand': nb.get('brand'), 'name': nb.get('name')},
            'votes': votes,
            'content': round(content, 3) if content is not None else None,
            'parts': ({k: round(v, 3) for k, v in parts.items()}
                      if parts else None),
            'notes': {'top': su(na.get('top_notes'), nb.get('top_notes')),
                      'heart': su(na.get('middle_notes'), nb.get('middle_notes')),
                      'base': su(na.get('base_notes'), nb.get('base_notes'))},
            'accords': su(na.get('accords'), nb.get('accords'))}


def build_history(ids):
    """feature #12: per-perfume snapshot history — rating/votes/want over time.
    fragrance_snapshots is append-only (one row per perfume per snapshot
    date), so the series grows with each weekly refresh."""
    if not ids:
        return {}
    rows = ch(f"SELECT id, toString(snapshot_date) AS d, rating_avg, rating_votes, want, have"
              f" FROM fragrance_snapshots WHERE id IN ({','.join(map(str, ids))})"
              f" ORDER BY id, snapshot_date")
    out = {}
    for r in rows:
        out.setdefault(str(r['id']), []).append(
            {'d': r['d'], 'rating': r['rating_avg'], 'votes': r['rating_votes'],
             'want': r['want'], 'have': r['have']})
    return out


def build_path(a, b, depth=4, kinds=None):
    if a == b:
        return {'found': True, 'depth': 0, 'path': _path_nodes([a])}
    parent = {a: None}          # id -> (prev_id, edge_kind)
    frontier = [a]
    found = None
    # review-5: opt-in edge kinds (default: everything); 'reminds' only skips
    # the co-likes bridges the BFS sorts behind strong edges anyway
    kind_sql = ''
    if kinds:
        safe = [k for k in kinds if k in ('reminds', 'also_liked')]
        if safe:
            kind_sql = " AND kind IN (%s)" % ','.join("'%s'" % k for k in safe)
    for _ in range(depth):
        if not frontier:
            break
        ids = ','.join(map(str, frontier[:_PATH_FRONTIER_CAP]))
        rows = ch(f"SELECT id, similar_id, kind, up_votes, down_votes FROM fragrance_similar"
                  f" WHERE (id IN ({ids}) OR similar_id IN ({ids})){kind_sql}"
                  f" LIMIT {_PATH_EDGE_CAP}")
        # review-3: BFS expanded every kind unweighted — a contested 1-vote
        # link could route the whole path. Expand strong reminds edges first.
        # review-5 :64 — prefer "smells like" (reminds) edges over co-likes:
        # contested reminds still outrank any also_liked bridge
        rows.sort(key=lambda r: (0 if (r['kind'] == 'reminds'
                    and (r['up_votes'] or 0) > (r['down_votes'] or 0))
                    else 1 if r['kind'] == 'reminds' else 2))
        nxt = []
        for r in rows:
            s, t, k = r['id'], r['similar_id'], r['kind']
            if s in parent and t not in parent:
                parent[t] = (s, k)
                if t == b:
                    found = t
                    break
                nxt.append(t)
            elif t in parent and s not in parent:
                parent[s] = (t, k)
                if s == b:
                    found = s
                    break
                nxt.append(s)
        if found is not None:
            break
        frontier = nxt[:_PATH_FRONTIER_CAP]
    if found is None:
        return {'found': False, 'depth': depth, 'path': [], 'reached': len(parent)}
    chain, kinds, cur = [found], [], found
    while parent[cur] is not None:
        prev_id, kind = parent[cur]
        chain.append(prev_id)
        kinds.append(kind)
        cur = prev_id
    chain.reverse()
    kinds.reverse()
    nodes = _path_nodes(chain)
    for i, nd in enumerate(nodes):
        nd['via'] = kinds[i - 1] if i > 0 else ''
    return {'found': True, 'depth': len(chain) - 1, 'path': nodes}


# ---- CSV export (E-backlog) ----
def build_csv(p):
    """Same clauses/sort as /api/search, as CSV text. BOM so Excel detects
    UTF-8; the header row is written even when nothing matches. review-7:
    direction in English like the UI, NULL quality columns stay empty (the
    API's ifNull(...,0) wrote 0 for "no data" in 878 of 10 000 rows), rstd
    rounded, descr cut on a word boundary, and the 10 000-row cap rides the
    X-Export-Truncated header instead of a comment line inside the data."""
    w, sort_key, gated = _search_where(p)
    where = (' WHERE ' + ' AND '.join(w)) if w else ''
    join, order = '', SORT_SQL.get(sort_key, SORT_SQL['rating'])
    if sort_key == 'loved':
        join = _LOVED_JOIN
        order = 'o.net DESC, id ASC'
    elif sort_key == 'best':
        order = _best_rel((p.get('q') or [''])[0])
    cols = (SEARCH_COLS
            .replace('ifNull(longevity_avg,0) lng', 'longevity_avg AS lng')
            .replace('ifNull(sillage_avg,0) sil', 'sillage_avg AS sil')
            .replace('ifNull(price_value_avg,0) val', 'price_value_avg AS val'))
    rows = ch(f"SELECT {cols} FROM fragrances{join}{where}"
              f" ORDER BY {order} LIMIT 10001")
    truncated = len(rows) > 10000
    rows = rows[:10000]
    DIR_EN_CSV = {'восточный': 'Oriental', 'цветочный': 'Floral', 'фужерный': 'Fougère',
                  'древесный': 'Woody', 'гурманский': 'Gourmand', 'кожаный': 'Leather',
                  'шипр': 'Chypre', 'свежий': 'Fresh', 'другое': 'Other'}
    for r in rows:
        if r.get('dir') in DIR_EN_CSV:
            r['dir'] = DIR_EN_CSV[r['dir']]
        if isinstance(r.get('rstd'), float):
            r['rstd'] = round(r['rstd'], 2)
        dsc = r.get('descr')
        if isinstance(dsc, str) and len(dsc) >= 218:
            cut = dsc.rfind(' ')
            if cut > 150:
                r['descr'] = dsc[:cut] + '…'
    buf = io.StringIO()
    buf.write('\ufeff')
    wr = csv.writer(buf)
    header = (list(rows[0].keys()) if rows else
              ['id', 'url', 'slug', 'brand', 'name', 'year', 'gender', 'dir',
               'family', 'collection', 'rating', 'rating_votes', 'have', 'had',
               'want', 'votes', 'lng', 'sil', 'val', 'popularity', 'top', 'mid',
               'base', 'flat', 'acc', 'perfumers', 'descr', 'rstd'])
    wr.writerow(header)
    for r in rows:
        # keep the export line-based: strip CR/LF inside free-text fields;
        # prefix formula-leading characters so spreadsheets treat them as text
        def _cell(v):
            if v is None:
                return ''
            if isinstance(v, str):
                s = v.replace('\r', ' ').replace('\n', ' ')
                return "'" + s if s[:1] in ('=', '+', '-', '@') else s
            return v
        wr.writerow([_cell(v) for v in r.values()])
    return buf.getvalue(), truncated


# ---- corpus timeline (E-backlog) ----
def build_note_shifts():
    """Review-3 feature 7: rank notes by the change in their share of launches
    per decade, automatically. Share is normalised per decade (notes of that
    decade's note-listing launches), so a growing catalogue cannot fake a
    decline; the last two decades with data are compared, volume-filtered."""
    try:
        # review-4 #5: count PERFUMES per note-decade, not occurrences (a
        # perfume listing a note in three layers used to count three times)
        # review-8 P1: canonicalise in SQL before uniqExact(id) — a perfume
        # listing two alias spellings of one note used to land in both
        # spelling groups and the Python sum counted it twice (the Oud family
        # summed 6,535 against 6,237 distinct releases)
        counts = ch("SELECT " + _note_canon_case('n') + " AS note,"
                    " intDiv(year,10)*10 AS d, uniqExact(id) AS c FROM fragrances"
                    " ARRAY JOIN arrayConcat(top_notes, middle_notes, base_notes, flat_notes) AS n"
                    " WHERE year IS NOT NULL AND year >= 1900 AND length(n) > 2"
                    " GROUP BY note, d")
        tots = ch("SELECT intDiv(year,10)*10 AS d, count() AS c FROM fragrances"
                  " WHERE year IS NOT NULL AND year >= 1900"
                  " AND length(arrayConcat(top_notes, middle_notes, base_notes, flat_notes)) > 0"
                  " GROUP BY d")
    except Exception as e:
        return {'ready': False, 'reason': str(e)[:200]}
    tot = {r['d']: r['c'] for r in tots}
    decs = sorted(tot)
    if len(decs) < 2:
        return {'ready': False, 'reason': 'need at least two decades with data'}
    d1, d0 = decs[-1], decs[-2]
    per = {}
    for r in counts:
        # review-7 #8: one reviewed alias table — the old 4-key merge left
        # Mandarin (+3.9pp) and Mandarin Orange (−5.7pp) as opposing movers
        canon = _note_canon(r['note'].strip().lower()) or r['note']
        dd = per.setdefault(canon, {})
        dd[r['d']] = dd.get(r['d'], 0) + r['c']
    out = []
    for note, m in per.items():
        n_tot = sum(m.values())
        if n_tot < 100 or not tot.get(d0) or not tot.get(d1):
            continue
        s0 = 100.0 * m.get(d0, 0) / tot[d0]
        s1 = 100.0 * m.get(d1, 0) / tot[d1]
        out.append({'note': note, 's0': round(s0, 2), 's1': round(s1, 2),
                    'd': round(s1 - s0, 2), 'n': n_tot})
    out.sort(key=lambda x: -x['d'])
    return {'ready': True, 'd0': d0, 'd1': d1,
            'rising': out[:10],
            'fading': sorted(out, key=lambda x: x['d'])[:10]}


def build_compare_houses(brands):
    """Review-3 feature 8: house-vs-house compare. Per requested house:
    releases per decade, direction mix, signature notes (share lift vs the
    corpus), plus the most similar houses by note-vector cosine (share
    profiles, so house size cannot dominate; pool = brands with >= 30
    launches). Brand names keep trailing spaces — canonical spellings are
    resolved case-insensitively and reported back."""
    want = [b.strip()[:60] for b in brands if b.strip()][:6]
    if not want:
        return {'brands': [], 'missing': [], 'houses': [], 'similar': {}, 'pool': 0,
                'resolved': []}
    # review-4 #4: accent-folded UTF-8 matching — ASCII lower() left
    # "Ésika" unfolded on both sides (É stays É), so Compare missed it
    # review-7: a legacy comma-joined value (brands=Chanel,Dior) may hold
    # two houses — but "Hové Parfumeur, Ltd." is ONE house whose name
    # contains a comma. Resolve every candidate (whole + parts) at once,
    # then expand only when the whole is unknown and all parts are real.
    cands = list(want)
    for b in want:
        if ',' in b:
            cands.extend(p.strip()[:60] for p in b.split(',') if p.strip())
    rows = ch("SELECT DISTINCT brand FROM fragrances WHERE %s IN (%s)"
              % (_fold_sql('brand'),
                 ', '.join(sorted({_hl(_fold(c.lower())) for c in cands}))))
    canon = {}
    for r in rows:
        canon.setdefault(_fold(r['brand'].strip().lower()), r['brand'])
    expanded, resolved = [], []
    # review-8 P1: per-INPUT canonical mapping — the client rebuilds its
    # controls from this, so "Chanel,Dior" becomes two columns carrying the
    # canonical names instead of one input above two columns
    for b in want:
        if ',' in b and _fold(b.lower()) not in canon:
            ps = [p.strip()[:60] for p in b.split(',') if p.strip()]
            if ps and all(_fold(p.lower()) in canon for p in ps):
                expanded.extend(ps)
                resolved.append([canon[_fold(p.lower())] for p in ps])
                continue
        expanded.append(b)
        cb = canon.get(_fold(b.lower()))
        resolved.append([cb] if cb else [])
    want = expanded[:6]
    # sorted: the response cache is keyed by the brand SET, so the column
    # order must not depend on which request computed it first
    found = []
    seen_f = set()
    for b in want:
        cb = canon.get(_fold(b.lower()))
        # review-7: "Dior" and "dior" resolved to two identical columns
        if cb and cb not in seen_f:
            seen_f.add(cb)
            found.append(cb)
    found.sort()
    missing = [b for b in want if _fold(b.lower()) not in canon]
    if not found:
        return {'brands': [], 'missing': missing, 'houses': [], 'similar': {}, 'pool': 0,
                'resolved': resolved}
    hf = ', '.join(_hl(b) for b in found)
    decades = ch("SELECT brand, intDiv(year,10)*10 AS d, count() AS c FROM fragrances"
                 " WHERE year IS NOT NULL AND year >= 1700 AND brand IN (%s)"
                 " GROUP BY brand, d ORDER BY d" % hf)
    dirs = ch("SELECT brand, toString(direction) AS d, count() AS c FROM fragrances"
              " WHERE brand IN (%s) GROUP BY brand, d" % hf)
    # note profiles for the whole cosine pool (HAVING trims one-off noise
    # from candidates only — the denominator below uses ALL mentions)
    bnotes = ch("SELECT brand, n AS note, count() AS c FROM fragrances"
                " ARRAY JOIN arrayConcat(top_notes, middle_notes, base_notes, flat_notes) AS n"
                " WHERE length(n) > 2 GROUP BY brand, n HAVING c >= 3")
    brand_totals = {}
    for r in ch("SELECT brand, count() AS c FROM fragrances"
                " ARRAY JOIN arrayConcat(top_notes, middle_notes, base_notes, flat_notes) AS n"
                " WHERE length(n) > 2 GROUP BY brand"):
        brand_totals[r['brand']] = r['c']
    gnotes = ch("SELECT n AS note, count() AS c FROM fragrances"
                " ARRAY JOIN arrayConcat(top_notes, middle_notes, base_notes, flat_notes) AS n"
                " WHERE length(n) > 2 GROUP BY n")
    launches = ch("SELECT brand, count() AS c FROM fragrances GROUP BY brand")
    launch_map = {r['brand']: r['c'] for r in launches}
    pool = {b for b, c in launch_map.items() if c >= 30}
    # review-7: Clash (28 launches) got no signature notes or similar houses —
    # requested houses always get a profile; the 30-launch floor stays for
    # the neighbour pool
    wanted = set(found)
    prof = {}
    for r in bnotes:
        if r['brand'] in pool or r['brand'] in wanted:
            prof.setdefault(r['brand'], {})[r['note']] = r['c']
    gtotal = sum(r['c'] for r in gnotes) or 1
    gshare = {r['note']: r['c'] / gtotal for r in gnotes}
    # cosine over share profiles CENTRED on the corpus: raw profiles are all
    # ~0.9 similar (common musks/amber dominate every house), the deviation
    # from the corpus is what actually separates house styles
    vecs, norms = {}, {}
    gkeys = list(gshare.items())
    for b, d in prof.items():
        t = brand_totals.get(b) or sum(d.values()) or 1   # full denominator, not the >=3 subset
        v = {k: c / t - gshare.get(k, 0.0) for k, c in d.items()}
        vecs[b] = v
        # full centred vector: notes the house never mentions deviate by -gshare
        norms[b] = math.sqrt(sum(x * x for x in v.values()) +
                             sum(g * g for k, g in gkeys if k not in v))
    def cos(x, y):
        if x not in vecs or y not in vecs or not norms[x] or not norms[y]:
            return 0.0
        a, b2 = (vecs[x], vecs[y]) if len(vecs[x]) <= len(vecs[y]) else (vecs[y], vecs[x])
        # a note absent from the other profile deviates by -gshare (mentioned
        # less than the corpus), not by 0 — keeps the centring consistent
        dot = sum(v * b2.get(k, -gshare.get(k, 0.0)) for k, v in a.items())
        # cross terms for notes only y mentions (x deviates by -gshare there):
        # the textbook centred cosine dots over the union of both profiles
        # (audit-2 F7: the smaller-profile-only dot swapped adjacent ranks)
        dot += sum(-gshare.get(k, 0.0) * v for k, v in b2.items() if k not in a)
        # notes absent from BOTH profiles still contribute (+gshare)*(-gshare)
        # = +g^2 each — without this term identical sparse profiles scored < 1
        dot += sum(g * g for k, g in gkeys if k not in a and k not in b2)
        return dot / (norms[x] * norms[y])
    similar = {}
    for b in found:
        sims = sorted(((cos(b, o), o) for o in vecs if o != b), reverse=True)
        # review-4 #6: a ~0% cosine is noise (Clash → "Nankeji 0%") — hide
        # anything under 5%; an empty list renders "no comparable houses"
        similar[b] = [{'brand': o, 'cos': round(c, 3)} for c, o in sims[:5] if c >= 0.05]
    dmap, dirmap = {}, {}
    for r in decades:
        dmap.setdefault(r['brand'], []).append({'d': r['d'], 'c': r['c']})
    for r in dirs:
        dirmap.setdefault(r['brand'], []).append({'d': r['d'], 'c': r['c']})
    houses = []
    for b in found:
        nb = prof.get(b, {})
        t = brand_totals.get(b) or sum(nb.values()) or 1
        sig = []
        for note, c in nb.items():
            # review-4 #6: the flat c<25 floor gave mid-size houses (MFK,
            # Le Labo) zero signature notes — the >=1% share gate below is
            # the real noise filter and it scales with house size
            if c < 5:
                continue
            g = gshare.get(note, 0.0)
            if g <= 0 or c / t < 0.01:
                continue   # rare-note lift is noise: need >= 1% of the house's mentions
            sig.append({'note': note, 'c': c, 'share': round(100 * c / t, 1),
                        'lift': round(_shrunk_lift(c, t, g), 1)})
        sig.sort(key=lambda x: (-x['lift'], -x['c']))
        dtot = sum(x['c'] for x in dirmap.get(b, [])) or 1
        dlist = sorted(({'d': x['d'], 'c': x['c'], 'pct': round(100 * x['c'] / dtot, 1)}
                        for x in dirmap.get(b, [])), key=lambda x: -x['c'])
        dcs = dmap.get(b, [])
        houses.append({'brand': b, 'launches': launch_map.get(b, 0),
                       # review-7: label small samples — the neighbour pool
                       # floor (30) no longer hides small houses entirely
                       'small': launch_map.get(b, 0) < 30,
                       'firstDecade': min((x['d'] for x in dcs), default=None),
                       'decades': dcs, 'dirs': dlist, 'sigNotes': sig[:8]})
    return {'brands': found, 'missing': missing, 'houses': houses,
            'similar': similar, 'pool': len(pool), 'resolved': resolved}

def build_timeline(y=None):
    """Launches per decade + direction mix + top accords + notable releases.
    review-7: y=<year> answers the year drill-down — the card used to be
    titled "1995" over 1992–1999 launches (LIMIT 3 BY d) claiming nothing
    was recorded for that year."""
    dec = ch("SELECT intDiv(year,10)*10 AS d, count() AS n FROM fragrances"
             " WHERE year IS NOT NULL AND year >= 1900 GROUP BY d ORDER BY d")
    dirs = ch("SELECT intDiv(year,10)*10 AS d, toString(direction) AS dir, count() AS c"
              " FROM fragrances WHERE year IS NOT NULL AND year >= 1900 GROUP BY d, dir")
    accs = ch("SELECT intDiv(year,10)*10 AS d, a AS acc, count() AS c FROM fragrances"
              " ARRAY JOIN accords AS a WHERE year IS NOT NULL AND year >= 1900"
              " GROUP BY d, acc ORDER BY c DESC")
    if y is not None:
        notables = ch(f"SELECT d, id, brand, name, year, rating, rvotes FROM"
                      f" (SELECT intDiv(year,10)*10 AS d, id, brand, name, year,"
                      f"  rating_avg AS rating, ifNull(rating_votes,0) AS rvotes"
                      f"  FROM fragrances WHERE year = {int(y)})"
                      f" ORDER BY rvotes DESC LIMIT 12")
    else:
        notables = ch("SELECT d, id, brand, name, year, rating, rvotes FROM"
                      " (SELECT intDiv(year,10)*10 AS d, id, brand, name, year,"
                      "  rating_avg AS rating, ifNull(rating_votes,0) AS rvotes"
                      "  FROM fragrances WHERE year IS NOT NULL AND year >= 1900)"
                      " ORDER BY d, rvotes DESC LIMIT 3 BY d")
    by_dec = {}
    for r in dec:
        by_dec[r['d']] = {'decade': r['d'], 'n': r['n'], 'dirs': {},
                          'accords': [], 'notable': []}
    for r in dirs:
        if r['d'] in by_dec:
            by_dec[r['d']]['dirs'][r['dir']] = r['c']
    for r in accs:                      # globally count-sorted → top-6 per decade
        b = by_dec.get(r['d'])
        if b and len(b['accords']) < 6:
            b['accords'].append([r['acc'], r['c']])
    for r in notables:
        b = by_dec.get(r['d'])
        if b:
            b['notable'].append({'id': r['id'], 'brand': r['brand'], 'name': r['name'],
                                 'year': r['year'], 'rating': r['rating'],
                                 'votes': r['rvotes']})
    years = ch("SELECT year AS y, count() AS n FROM fragrances"
               " WHERE year IS NOT NULL GROUP BY y ORDER BY y")
    # F3: composition complexity = mean distinct notes per (note-bearing) launch
    cx = ch("SELECT d, avg(cx) AS c FROM (SELECT intDiv(year,10)*10 AS d,"
            " length(arrayDistinct(arrayFilter(x -> x != '',"
            " arrayConcat(top_notes,middle_notes,base_notes,flat_notes)))) AS cx"
            " FROM fragrances WHERE year IS NOT NULL AND year >= 1900)"
            " WHERE cx > 0 GROUP BY d ORDER BY d")
    # F3: note vocabulary (most common notes) to seed the trend picker
    vocab = ch("SELECT note, count() AS c FROM fragrances"
               " ARRAY JOIN arrayDistinct(arrayConcat(top_notes,middle_notes,base_notes,flat_notes)) AS note"
               " WHERE length(note) > 1 GROUP BY note ORDER BY c DESC LIMIT 80")
    return {'decades': [by_dec[k] for k in sorted(by_dec)],
            'years': [[r['y'], r['n']] for r in years],
            'complexity': [[r['d'], round(r['c'], 2)] for r in cx],
            'note_vocab': [[r['note'], r['c']] for r in vocab],
            # review-5 :45 — the partial decade is marked with the snapshot date
            'snapshot': _snap_tag(),
            # review-7: echo the drill-down year so the card can title itself
            'year': int(y) if y is not None else None}


# ---- F3: note trends (rise & fall of notes) ----
def _note_canon_map():
    """lower-spelling -> canonical note name over the whole catalogue."""
    rows = ch("SELECT DISTINCT x AS note FROM (SELECT arrayJoin(" + _NOTE_ARR +
              ") AS x FROM fragrances) WHERE x != ''")
    return {r['note'].lower(): r['note'] for r in rows}


def build_note_trend(notes):
    """Launches per decade for each selected note (case-insensitive)."""
    notes = [n.strip() for n in notes if n.strip()]
    if len(notes) > 8:
        # Review: the endpoint used to truncate past 8 silently.
        return None
    notes = notes[:8]
    if not notes:
        return {'notes': [], 'series': {}, 'display': {}}
    # review-3 ff7: resolve near-miss spellings ("ylang" -> "Ylang-Ylang")
    # like the note page does, instead of drawing a flat 0% line
    canon = cached('note_canon', _note_canon_map)
    # review-8 P1: the same alias table as build_note_shifts — one note
    # family is one series, and a perfume carrying two of its spellings
    # contributes once (the trend used to count exact spellings only)
    alias_low = {}
    for cv, cvs in NOTE_ALIASES.items():
        alias_low[cv.lower()] = cv
        for v in cvs:
            alias_low[v.lower()] = cv
    lowered, seen = [], set()
    for n in notes:
        ln = n.lower()
        if ln in canon:
            hit = canon[ln]
        else:
            hit = next((c for c in canon if c.startswith(ln)), None) or n
        hit = alias_low.get(hit.lower(), hit)
        if hit.lower() not in seen:
            seen.add(hit.lower())
            lowered.append(hit.lower())
    in_list = ','.join(_hl(n) for n in lowered)
    cc = _note_canon_case('note')
    # review-8: rating-eligible subset per decade — the troll-gated count the
    # rest of the app uses, so trend tooltips can say what is ratable
    gate = f"{_TROLL_GATE} AND {_NOT_FLAGGED}"
    rows = ch("SELECT intDiv(year,10)*10 AS d, lowerUTF8(" + cc + ") AS ln,"
              " uniqExact(id) AS n, uniqExactIf(id, " + gate + ") AS ne,"
              " any(" + cc + ") AS orig FROM fragrances"
              " ARRAY JOIN arrayDistinct(arrayConcat(top_notes,middle_notes,base_notes,flat_notes)) AS note"
              f" WHERE year IS NOT NULL AND year >= 1900 AND lowerUTF8({cc}) IN ({in_list})"
              " GROUP BY d, ln ORDER BY d")
    series, display, elig = {}, {}, {}
    for r in rows:
        series.setdefault(r['ln'], []).append([r['d'], r['n']])
        elig.setdefault(r['ln'], []).append([r['d'], r['ne']])
        display[r['ln']] = r['orig']
    # review-3 ff7: shares must divide by launches that LIST notes, not by all
    # launches — old entries often carry no note data, which faked the 1920s dip
    tot = ch("SELECT intDiv(year,10)*10 AS d, count() AS n FROM fragrances"
             " WHERE year IS NOT NULL AND year >= 1900"
             f" AND notEmpty({_NOTE_ARR}) GROUP BY d ORDER BY d")
    # review-9 P2-25: deterministic note order — the cache key sorts the raw
    # notes, so the response must not depend on request order or ["a","b"]
    # and ["b","a"] would share an entry with mismatched output
    return {'notes': sorted(lowered), 'series': series, 'display': display,
            'elig': elig,
            'totals': {str(r['d']): r['n'] for r in tot}}


# ---- catalog analytics dashboard ----
# Catalog-level aggregates ("what the world wears / wants / says") — the kind
# of view no single platform ships. Cheap: ClickHouse pre-aggregates 140K rows
# and `cached()` holds the JSON for the TTL.
def build_analytics():
    dirs = ch("SELECT toString(direction) AS dir, count() AS n FROM fragrances"
              " GROUP BY dir ORDER BY n DESC")
    # Review FIX7: leaderboards were gameable — one house filled 15/20 slots
    # with 5-star-heavy novelties (233-373 votes, (have+had)/votes just over
    # the 0.6 troll line). Search-quality gate on every list, <= 2 rows per
    # brand, and the five-star share so the UI can flag thin entries.
    wanted = _cap_brand(ch("SELECT id, brand, name, ifNull(want,0) AS want,"
                           " ifNull(have,0) AS have, round(rating_avg,2) AS rating,"
                           " ifNull(rating_votes,0) AS votes, " + _FIVE +
                           " FROM fragrances WHERE ifNull(want,0) > 0"
                           "  AND ifNull(rating_votes,0) >= 50 AND " + _TROLL_GATE +
                           "  AND " + _NOT_FLAGGED +
                           " ORDER BY want DESC, id ASC LIMIT 40"))
    gems = _cap_brand(ch("SELECT id, brand, name, round(" + _SHRUNK + ",2) AS bayes,"
                         " round(rating_avg,2) AS rating, ifNull(rating_votes,0) AS votes,"
                         " " + _FIVE +
                         " FROM fragrances WHERE ifNull(rating_votes,0) BETWEEN 20 AND 400"
                         "  AND ifNull(rating_avg,0) >= 4.0 AND " + _TROLL_GATE +
                         "  AND " + _NOT_FLAGGED +
                         "  AND brand NOT IN (SELECT brand FROM (SELECT brand,"
                         "   sum(ifNull(have,0)+ifNull(had,0)+ifNull(want,0)) AS v FROM fragrances"
                         "   GROUP BY brand ORDER BY v DESC LIMIT 25))"
                         "  AND brand NOT IN (SELECT brand FROM fragrances GROUP BY brand"
                         "   HAVING max(ifNull(have,0)+ifNull(had,0)+ifNull(want,0)) >= 5000)"
                         " ORDER BY bayes DESC, votes DESC LIMIT 40"))
    beasts = _cap_brand(ch("SELECT id, brand, name, round(longevity_avg,2) AS lng,"
                           " round(sillage_avg,2) AS sil, round(rating_avg,2) AS rating,"
                           " ifNull(rating_votes,0) AS votes, " + _FIVE +
                           " FROM fragrances WHERE longevity_avg >= 4.0 AND sillage_avg >= 3.2"
                           "  AND ifNull(rating_votes,0) >= 50 AND ifNull(rating_avg,0) >= 4.0"
                           "  AND arraySum(mapValues(longevity_hist)) >= 20"
                           "  AND arraySum(mapValues(sillage_hist)) >= 20"
                           "  AND " + _TROLL_GATE + "  AND " + _NOT_FLAGGED +
                           # rank by shrunk quality, not raw averages — 49-vote
                           # 4.78 no longer out-ranks a proven 4.9 over 500 votes
                           " ORDER BY (" + _shrunk_col('longevity_avg', 'longevity_hist') +
                           " + " + _shrunk_col('sillage_avg', 'sillage_hist') +
                           ") DESC, rating_votes DESC LIMIT 40"))
    # feature #2: sort=trending's ratio as a leaderboard — recent activity
    # over overall size, vote-floored and troll-gated like its siblings
    trending = _cap_brand(ch("SELECT id, brand, name, ifNull(year,0) AS year,"
                             " round(rating_avg,2) AS rating, ifNull(rating_votes,0) AS votes,"
                             " round(recent_magnitude,0) AS recent,"
                             " round(compound_magnitude,0) AS compound, " + _FIVE +
                             " FROM fragrances WHERE rating_votes >= 100"
                             "  AND " + _TROLL_GATE + "  AND " + _NOT_FLAGGED +
                             " ORDER BY recent_magnitude / (popularity + 1000) DESC, id ASC"
                             " LIMIT 40"))
    # review-3 ff7/analytics: count EVERY work, weight the average by votes —
    # unweighted rated-only averages put 6-vote entries next to proven ones
    noses = ch("SELECT arrayJoin(perfumers) AS p, count() AS n,"
               " round(sum(ifNull(rating_avg,0) * ifNull(rating_votes,0))"
               " / nullIf(sum(ifNull(rating_votes,0)), 0), 2) AS avg_rating,"
               " sum(ifNull(rating_votes,0)) AS votes"
               " FROM fragrances WHERE notEmpty(perfumers)"
               " GROUP BY p HAVING n >= 25 ORDER BY n DESC LIMIT 20")
    # Review: near-identical phrases ("Long-lasting (8+ hours)" in 4 variants)
    # still split after _PNORM — merge by token containment in Python.
    pros = _merge_phrases('pros')
    cons = _merge_phrases('cons')
    # review-5 :46 — opinion records (review texts) are not votes: report
    # the record count so the UI can keep the two distinct
    oprec = ch("SELECT count() AS n FROM perfume_opinions")
    oprec = oprec[0]['n'] if oprec else 0
    trends = ch("SELECT intDiv(year,10)*10 AS d, count() AS n,"
                " countIf(gender = 'female') AS f, countIf(gender = 'male') AS m,"
                " countIf(gender = 'unisex') AS u FROM fragrances"
                " WHERE year >= 1900 AND year <= 2027 GROUP BY d ORDER BY d")
    return {'directions': dirs, 'most_wanted': wanted, 'hidden_gems': gems,
            'beast_modes': beasts, 'trending_now': trending, 'top_perfumers': noses,
            'opinion_pros': pros, 'opinion_cons': cons, 'launch_trends': trends,
            'opinion_records': oprec,
            # review-3: header said "catalog snapshot" with no date
            'snapshot': _snap_tag()}


# ---- in-memory cache (key -> (timestamp, value)) ----
# Two cache tiers (review 3 ff2): long-lived aggregates change only with the
# daily snapshot, so they are keyed by snapshot date and never evicted by
# per-item traffic; per-item and per-query results live in an LRU of 1024.
# The old single 512-entry dict — and the 32-entry _note_cache _bounded also
# wrote into — let 33 suggest keystrokes evict /api/families and hot perfumes.
_agg_cache = {}
_item_cache = OrderedDict()
ITEM_CACHE_MAX = 1024
_cache_lock = threading.Lock()

# memoized gzip bytes (review-3 server: the 2.5MB graph page and 1.95MB
# chsql.js were re-gzipped on every request, 25-68 ms each)
_gz_cache = OrderedDict()


def _wants_gzip(ae):
    """review-5 :67 — parse Accept-Encoding for gzip WITH its quality value:
    'gzip;q=0' is an explicit refusal, not an acceptance."""
    if 'gzip' not in (ae or '').lower():
        return False
    for part in ae.split(','):
        name, _, params = part.partition(';')
        if name.strip().lower() != 'gzip':
            continue
        for kv in params.split(';'):
            kv = kv.strip()
            if kv.startswith('q='):
                try:
                    return float(kv[2:]) > 0
                except ValueError:
                    return True
        return True          # bare gzip, or params without a q
    return True


# --- Prometheus-style counters (feature #8) --------------------------------
# Approximate by design: plain dict increments can race under concurrent
# writes and lose a count or two; these are trend numbers, not billing.
_metrics = {}


def _metric(name, n=1):
    _metrics[name] = _metrics.get(name, 0) + n


def _metrics_text():
    lines = []
    for k in sorted(_metrics):
        lines.append('# TYPE pg_%s counter' % k)
        lines.append('pg_%s %d' % (k, _metrics[k]))
    return '\n'.join(lines) + '\n'


def _gzip_cached(body):
    k = hashlib.sha1(body).digest()[:16]
    with _cache_lock:
        e = _gz_cache.get(k)
        if e is not None:
            _gz_cache.move_to_end(k)
            _metric('gz_hit')
            return e
    _metric('gz_miss')
    g = gzip.compress(body, 6)
    with _cache_lock:
        _gz_cache[k] = g
        while len(_gz_cache) > 24:
            _gz_cache.popitem(last=False)
    return g


# single-flight: concurrent misses on one key rebuild once, not once per thread
_rebuild_locks = {}
# review-9 P2-24: bumped by /api/refresh; a builder that started before the
# bump discards its result instead of writing stale aggregates back post-clear
_cache_gen = 0


def _snap_tag():
    try:
        return cached('snap', lambda: ch(SNAP_SQL)[0])['d']
    except Exception:
        return 'nosnap'


PACK_DIR = os.path.join(BASE, 'pack')
_pack_cache = None   # (manifest mtime, manifest dict or None when stale)

def _pack_manifest():
    """Review-3 feature 10: the current snapshot's static pack, or None.
    Cached on the manifest's mtime; a pack from an older snapshot is ignored
    and the server falls back to its live builders."""
    global _pack_cache
    p = os.path.join(PACK_DIR, 'manifest.json')
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    now = time.time()
    # review-4 #1: re-check the snapshot tag when the entry is older than 60 s
    # too — a new snapshot without a rewritten manifest must not keep the old
    # pack serving
    if _pack_cache and _pack_cache[0] == mt and now - _pack_cache[2] < 60:
        return _pack_cache[1]
    try:
        m = json.load(open(p, encoding='utf-8'))
        # review-7 #3: blobs are served by content-hash NAME whatever the live
        # snapshot tag says — during an import the tag changes before
        # write_pack rewrites the manifest, and gating here 404'd the very
        # blobs open tabs still load (indefinitely after a failed pack step).
        # Pack staleness is reported via /api/status, not by refusing bytes.
        ok = isinstance(m.get('files'), dict)
    except Exception:
        ok = False
    _pack_cache = (mt, m if ok else None, now)
    return _pack_cache[1]


_pack_prev_cache = None   # (mtime, dict or None)


def _pack_prev():
    """review-6 P1-4: the manifest the latest publish replaced. /static/ keeps
    serving the blobs it names during the prune grace window, so tabs opened
    before the publish don't 404 their cloud file."""
    global _pack_prev_cache
    p = os.path.join(PACK_DIR, 'manifest.prev.json')
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    if _pack_prev_cache and _pack_prev_cache[0] == mt:
        return _pack_prev_cache[1]
    try:
        m = json.load(open(p, encoding='utf-8'))
        m = m if isinstance(m, dict) else None
    except Exception:
        m = None
    _pack_prev_cache = (mt, m)
    return m


_pack_sup_cache = None   # (mtime, dict or None)


def _pack_superseded():
    """review-8 P1: the superseded-file registry write_pack.py stamps when a
    blob leaves the manifest and prunes against. /static/ serves a replaced
    blob while its grace window is open — before, only the current and the
    previous manifest were recognized, so publishing a SECOND pack 404'd
    blobs open tabs from the first still needed."""
    global _pack_sup_cache
    p = os.path.join(PACK_DIR, 'superseded.json')
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return {}
    if _pack_sup_cache and _pack_sup_cache[0] == mt:
        return _pack_sup_cache[1]
    try:
        m = json.load(open(p, encoding='utf-8'))
        m = m if isinstance(m, dict) else {}
    except Exception:
        m = {}
    _pack_sup_cache = (mt, m)
    return m


REFRESH_TOKEN_FILE = os.path.expanduser('~/.perfume-graph/refresh.token')


def _do_refresh():
    """Clear every server-side cache (audit-2 F6: the _force_cache reset needs
    _force_lock so a refresh landing mid-build cannot be overwritten by the
    building thread's stale write)."""
    global _force_cache, _fold_cols, _cache_gen
    # cycle-3 P2-3: bump the generation AND clear the generation-guarded caches
    # under the SAME lock the guards publish under, so a build cannot pass its
    # `gen == _cache_gen` check and then republish after the refresh cleared it
    with _cache_lock:
        _cache_gen += 1      # review-9 P2-24: invalidate in-flight builds first
        _agg_cache.clear()
        _item_cache.clear()
        _note_cache.clear()
        _gz_cache.clear()
        _pg_schema_cache['v'] = None
        # review-7: snapshot-keyed caches must reset on refresh too — a False
        # fold check or a stale vocabulary was remembered forever
        _fold_cols = None
        _SUG_VOCAB.clear()
    with _IDS_LOCK:      # review-9 P1-3: same lock as _id_exists' rebuild — the
        _IDS.clear()     # clear can no longer be overwritten by an in-flight publish
    with _force_lock:
        _force_cache = None
    return json.dumps({'ok': True})


def _real_ip(h):
    """review-7 #9: the trustworthy client IP behind a proxy — nginx's
    $proxy_add_x_forwarded_for APPENDS the real client to whatever the caller
    sent, so the LAST XFF entry wins (the first is caller-spoofable);
    X-Real-IP (nginx sets it to $remote_addr) is the fallback."""
    peer = h.client_address[0]
    if peer not in ('127.0.0.1', '::1'):
        return peer
    xff = h.headers.get('X-Forwarded-For') or ''
    if xff:
        last = xff.split(',')[-1].strip()
        if last:
            return last
    return (h.headers.get('X-Real-IP') or '').strip() or peer


def _refresh_allowed(h):
    """review-4 #9 / review-7 #9: refresh is pipeline-only. Behind tailscale
    serve / nginx every client arrives as loopback, so the real peer comes
    from the LAST XFF hop (_real_ip); proxied callers present the token from
    refresh.token (0600) in X-Refresh-Token — POST-only, no query-string
    token (it leaks into logs and proxies)."""
    real = _real_ip(h)
    if real in ('127.0.0.1', '::1'):
        return True
    try:
        with open(REFRESH_TOKEN_FILE, encoding='utf-8') as f:
            tok = f.read().strip()
    except OSError:
        return False
    given = h.headers.get('X-Refresh-Token') or ''
    return bool(tok) and tok == given


def _ensure_refresh_token():
    """Create the pipeline token at startup if missing (review-4 #9)."""
    try:
        os.makedirs(os.path.dirname(REFRESH_TOKEN_FILE), exist_ok=True)
        if not os.path.exists(REFRESH_TOKEN_FILE):
            with open(REFRESH_TOKEN_FILE, 'w', encoding='utf-8') as f:
                f.write(secrets.token_hex(16))
            os.chmod(REFRESH_TOKEN_FILE, 0o600)
    except OSError:
        pass


def cached(key, fn):
    """Aggregate cache: snapshot-keyed ('snap*' entries exempt), pruned when
    the snapshot advances; /api/refresh clears everything."""
    if key.startswith('snap'):
        # review-4 #1: the snapshot tag was memoized forever, so a failed
        # post-import refresh pinned stale aggregates indefinitely; entries
        # older than 60 s re-read from ClickHouse
        with _cache_lock:
            e = _agg_cache.get(key)
            if e and time.time() - e[0] < 60:
                _metric('agg_hit')
                return e[2]
        _metric('agg_miss')
        gen = _cache_gen          # review-9 P2-1: capture before the build
        val = fn()
        with _cache_lock:
            if _cache_gen != gen:
                return val        # a refresh landed mid-build — don't cache stale
            _agg_cache[key] = (time.time(), '', val)
        return val
    tag = _snap_tag()
    with _cache_lock:
        e = _agg_cache.get(key)
        if e and e[1] == tag and time.time() - e[0] < AGG_MAX_AGE:
            _metric('agg_hit')
            return e[2]
        lk = _rebuild_locks.get(key)
        if lk is None:
            lk = _rebuild_locks[key] = threading.Lock()
    with lk:
        with _cache_lock:  # another thread may have rebuilt while we waited
            e = _agg_cache.get(key)
            if e and e[1] == tag and time.time() - e[0] < AGG_MAX_AGE:
                _metric('agg_hit')
                return e[2]
        _metric('agg_miss')
        gen = _cache_gen          # review-9 P2-24: capture before the build
        val = fn()
        with _cache_lock:
            if _cache_gen != gen:
                return val        # a refresh cleared the cache mid-build — drop it
            _agg_cache[key] = (time.time(), tag, val)
            for k in [k for k, v in _agg_cache.items() if v[1] and v[1] != tag]:
                _agg_cache.pop(k, None)
    return val


_force_cache = None  # (etag, html, tpl_mtime, ts, snap)
_force_lock = threading.Lock()  # serializes page builds; refresh resets under it

# cycle-2 P1-6: pack blobs are content-hashed and immutable, so a truncated file
# still reads fine — verify each blob's sha256 against the manifest instead of
# trusting a clean read. cycle-3 P1-7: key the cache by FILE IDENTITY too — a
# name-only cache kept serving a blob truncated AFTER it verified (and kept
# rejecting a repaired one); an mtime+size change forces a re-verify
_blob_hash_ok = {}


def _blob_hash_verified(name, body, want):
    # Claude review (lower priority): `want` is part of the key and an empty
    # want is never cached — a miss recorded under (name, mtime, size) with
    # want=None made /static/ keep 404ing a repaired blob until its mtime moved
    if not want:
        _metric('blob_nowant')
        return False
    try:
        st = os.stat(os.path.join(PACK_DIR, name))
        key = (name, st.st_mtime_ns, st.st_size, want)
    except OSError:
        key = (name, None, None, want)
    ok = _blob_hash_ok.get(key)
    if ok is None:
        ok = hashlib.sha256(body).hexdigest() == want
        _blob_hash_ok[key] = ok
    _metric('blob_ok' if ok else 'blob_fail')
    return ok


def get_force_html():
    global _force_cache
    # audit-2 F6: the check-then-act and the write must be atomic against a
    # concurrent /api/refresh reset, or a build in flight resurrects pre-
    # refresh HTML after the reset (staleness, not corruption — GIL-safe)
    with _force_lock:
        mtime = os.path.getmtime(TPL)
        # cycle-3 P2-2: _snap_tag() returns the 'nosnap' sentinel when ClickHouse
        # is down — comparing it as a real tag missed the warm page and rebuilt
        # into a 500; normalise it to None so the warm cache stays servable
        snap = _snap_tag()
        if snap == 'nosnap':
            snap = None
        # review-3 feature 10: prefer the immutable per-snapshot pack — a disk
        # read replaces the multi-second ClickHouse cold start after a restart
        m = _pack_manifest()
        # cycle-3 P2-1: the warm key must carry the pack REVISION, not just the
        # snapshot DATE — a same-day republish kept the date and served the old
        # cloud for up to AGG_MAX_AGE. The content-hashed force blob name changes
        # whenever the force data does; live builds fall back to the tag
        fn = (m or {}).get('force') or ''
        pack_ok = bool(m) and fn in (m.get('files') or {}) and m.get('snapshot') == snap
        rev = fn if pack_ok else ('tag:%s' % snap if snap else None)
        # review-4 F9: TTL the page too — a tpl-mtime-only key pinned stale
        # DATA forever after a manual CH surgery (refresh clears it instantly)
        # cycle-3 P2-2: with CH down (snap None) a warm page is still servable —
        # skip the revision check rather than rebuild into a 500
        if (_force_cache and _force_cache[2] == mtime
                and (snap is None or _force_cache[4] == rev)
                and time.time() - _force_cache[3] < AGG_MAX_AGE):
            return _force_cache[0], _force_cache[1]
        tpl = open(TPL, encoding='utf-8').read()
        payload = None
        # review-9 P1-4/P1-5 + cycle-3 P1-8: trust the pack ONLY when its snapshot
        # matches the live tag AND the blob sha256 matches the manifest — a stale,
        # truncated or tampered force blob must fall back to the live builders.
        # (EOFError/zlib.error caught too: a truncated gzip raises those.)
        if pack_ok:
            try:
                with open(os.path.join(PACK_DIR, fn), 'rb') as f:
                    raw = f.read()
                if _blob_hash_verified(fn, raw, ((m['files'].get(fn) or {}).get('sha256'))):
                    payload = json.loads(gzip.decompress(raw).decode('utf-8'))
                else:
                    print('pack: force blob hash mismatch (%s), live build' % fn, flush=True)
            except (OSError, ValueError, KeyError, EOFError, zlib.error) as e:
                print('pack: force blob unreadable (%s), live build' % e, flush=True)
        if payload is None:
            payload = cached('force', build_force)
        # `\/` is a valid JSON escape with identical JS semantics; it neutralizes
        # any literal "</script" in scraped text before it can break out of the tag
        html = tpl.replace('__DATA__', json.dumps(payload, ensure_ascii=False,
                                                  separators=(',', ':')).replace('</', '<\\/').replace('<!--', '<\\!--')).encode('utf-8')
        # Weak ETag: the same page gzips to different bytes per Accept-Encoding,
        # so a strong validator would lie to one of the two representations.
        etag = 'W/"' + hashlib.sha1(html).hexdigest()[:20] + '"'
        _force_cache = (etag, html, mtime, time.time(), rev)
        return etag, html


def get_cloud_gz():
    def _build():
        header, body = pack_cloud(build_cloud())
        # mtime=0: write_pack.py persists THESE exact bytes as the content-hashed
        # cloud blob — a timestamped gzip header (CLT 3.9) would rename the blob
        # on every rerun and churn the manifest (Claude review P2 #7)
        raw = gzip.compress(len(header).to_bytes(4, 'little') + header + body, 9, mtime=0)
        return '"' + hashlib.md5(raw).hexdigest()[:20] + '"', raw
    return cached('cloud_gz', _build)


# user-typed note queries -> unbounded keys, so keep a small bounded gzip cache
_note_cache = {}


def get_note_filter_gz(q, sel=None):
    # endpoint+mode namespaced, chip list repr'd: comma-joined vs repeated
    # params, q-mode vs chip mode and the two note endpoints can no longer
    # collide on one key (audit-2 F1 — all three classes were live-reproducible)
    key = ('nf:n:' + repr(sorted(n.lower() for n in sel))) if sel else 'nf:q:' + q.lower()
    now = time.time()
    with _cache_lock:
        e = _note_cache.get(key)
        if e and now - e[0] < TTL:
            return e[1]
    gen = _cache_gen          # review-9 P2-1: capture before the build
    body = gzip.compress(json.dumps(build_note_filter(q, sel),
                                    separators=(',', ':')).encode('utf-8'), 6)
    with _cache_lock:
        if _cache_gen != gen:
            return body       # a refresh landed mid-build — don't cache stale
        while len(_note_cache) >= 32:
            _note_cache.pop(min(_note_cache, key=lambda kk: _note_cache[kk][0]))
        _note_cache[key] = (now, body)
    return body


def get_note_perfumes_gz(q, sel=None):
    key = ('np:n:' + repr(sorted(n.lower() for n in sel))) if sel else 'np:q:' + q.lower()
    now = time.time()
    with _cache_lock:
        e = _note_cache.get(key)
        if e and now - e[0] < TTL:
            return e[1]
    gen = _cache_gen          # review-9 P2-1: capture before the build
    body = gzip.compress(json.dumps(build_note_perfumes(q, sel),
                                    separators=(',', ':')).encode('utf-8'), 6)
    with _cache_lock:
        if _cache_gen != gen:
            return body       # a refresh landed mid-build — don't cache stale
        while len(_note_cache) >= 32:
            _note_cache.pop(min(_note_cache, key=lambda kk: _note_cache[kk][0]))
        _note_cache[key] = (now, body)
    return body


def _bounded(key, ttl, fn):
    """Per-item/per-query cache: LRU-bounded (1024), per-entry TTL."""
    now = time.time()
    with _cache_lock:
        e = _item_cache.get(key)
        if e:
            if now - e[0] < e[1]:
                _item_cache.move_to_end(key)
                _metric('item_hit')
                return e[2]
            del _item_cache[key]
    _metric('item_miss')
    gen = _cache_gen          # review-9 P2-1: capture before the build
    val = fn()
    with _cache_lock:
        if _cache_gen != gen:
            return val        # a refresh landed mid-build — don't cache stale
        _item_cache[key] = (now, ttl, val)
        _item_cache.move_to_end(key)
        while len(_item_cache) > ITEM_CACHE_MAX:
            _item_cache.popitem(last=False)
    return val


def get_suggest(t, q):
    # review-9 P2-25: key off the folded query the builder actually matches on —
    # q.lower() kept accent/case variants as separate cache entries
    return _bounded('s:%s:%s' % (t, _fold(q[:40].lower())), TTL, lambda: build_suggest(t, q))


# ---- Feature wave 2 (FEATURE-IDEAS F1,F2,F7,F9,F10,F12,F15,F17,F18,F19,F20) -
def _parse_ids(qs, cap=200):
    out, seen = [], set()
    for x in (qs.get('ids') or [''])[0].split(','):
        x = x.strip()
        if _dig(x) and int(x) not in seen:   # dedupe on the int: "07" == "7"
            seen.add(int(x))
            out.append(int(x))
    return out[:cap]


def _parse_ids_info(qs, cap=200):
    """(ids, requested, truncated) — shelf endpoints report truncation so a
    250-item collection never silently computes insights over the first 200."""
    raw = (qs.get('ids') or [''])[0]
    uniq = {int(x.strip()) for x in raw.split(',') if _dig(x.strip())}
    return _parse_ids(qs, cap), len(uniq), len(uniq) > cap


def _sql_str(s):
    return "'" + str(s).replace('\\', '\\\\').replace("'", "''") + "'"


def build_reviews(pid, q='', limit=20):
    """F7: real review text from the comments DB (not previously exposed)."""
    q = (q or '').strip()[:80]
    cond = f"pid = {int(pid)}"
    if q:
        cond += f" AND positionCaseInsensitiveUTF8(text, {_sql_str(q)}) > 0"
    rows = ch_comments(f"SELECT author, date, rating, lang, text FROM comments "
                       f"WHERE {cond} ORDER BY date DESC LIMIT {int(limit)}")
    tot = ch_comments(f"SELECT count() AS n FROM comments WHERE {cond}")
    return {'total': int(tot[0]['n']) if tot else 0,
            'reviews': [{'author': r['author'], 'date': str(r['date']),
                         'rating': r['rating'], 'lang': r['lang'],
                         'text': (r['text'] or '')[:2000]} for r in rows]}


def build_perf_by_lang(pid):
    """F12: longevity/sillage from per-reviewer votes_json, by language
    (a weak regional proxy — reviewers' climate/skin differ by market)."""
    rows = ch_comments(f"SELECT lang, votes_json FROM comments "
                       f"WHERE pid = {int(pid)} AND votes_json != '' LIMIT 2000")
    agg = {}
    for r in rows:
        try:
            v = json.loads(r['votes_json'])
        except Exception:
            continue
        lo, si = v.get('longevity'), v.get('sillage')
        if not lo or not si:
            continue
        a = agg.setdefault(r['lang'], {'n': 0, 'lo': 0.0, 'si': 0.0})
        a['n'] += 1
        a['lo'] += lo
        a['si'] += si
    return {'langs': [{'lang': k, 'n': v['n'],
                       'longevity': round(v['lo'] / v['n'], 2),
                       'sillage': round(v['si'] / v['n'], 2)}
                      for k, v in agg.items() if v['n'] >= 5]}


def build_note_trust(pid):
    """F20: how often reviewers actually mention each pyramid note."""
    rows = ch(f"SELECT top_notes, middle_notes, base_notes FROM fragrances "
              f"WHERE id = {int(pid)}")
    if not rows:
        return {'notes': []}
    notes = list(dict.fromkeys((rows[0].get('top_notes') or [])
                               + (rows[0].get('middle_notes') or [])
                               + (rows[0].get('base_notes') or [])))
    out = []
    for n in notes[:20]:
        # escape regex metacharacters and word-bound: "rose" must not count
        # "prose", and "Agarwood (Oud)" must match literally
        _pat = '\\b' + re.escape(n.lower()) + '\\b'
        r = ch_comments(f"SELECT count() AS c FROM comments WHERE pid = {int(pid)} "
                        f"AND match(lowerUTF8(text), {_sql_str(_pat)})")
        out.append({'note': n, 'mentions': int(r[0]['c']) if r else 0})
    return {'notes': out}


def build_review_bursts(limit=20):
    """F19: statistical burst signal — >=8 comments on one perfume in a day.
    A signal, not an accusation: new releases legitimately burst too."""
    rows = ch_comments(f"SELECT pid, toString(toDate(date)) AS d, count() AS n "
                       f"FROM comments GROUP BY pid, d HAVING n >= 8 "
                       f"ORDER BY n DESC, pid ASC LIMIT {int(limit)}")
    if not rows:
        return {'bursts': []}
    ids = ','.join(str(int(r['pid'])) for r in rows)
    meta = {r['id']: r for r in ch(
        f"SELECT id, brand, name FROM fragrances WHERE id IN ({ids})")}
    return {'bursts': [{'pid': int(r['pid']), 'date': r['d'], 'n': int(r['n']),
                        'brand': (meta.get(int(r['pid'])) or {}).get('brand', ''),
                        'name': (meta.get(int(r['pid'])) or {}).get('name', '')}
                       for r in rows if int(r['pid']) in meta]}


def build_replacements(pid):
    """F15: closest living alternatives — reminds edges (up>down) annotated
    with how often reviewers call the candidate discontinued."""
    rows = ch(f"""SELECT f.id AS id, f.brand AS brand, f.name AS name,
                   f.rating_avg AS rating, s.ud.1 AS up, s.ud.2 AS down
            FROM (SELECT oid, max_by((up_votes, down_votes),
                                    (up_votes, -down_votes, d)) AS ud
                  FROM (SELECT similar_id AS oid, up_votes, down_votes, 1 AS d
                        FROM fragrance_similar WHERE id = {int(pid)} AND kind = 'reminds'
                        UNION ALL SELECT id AS oid, up_votes, down_votes, 0 AS d
                        FROM fragrance_similar WHERE similar_id = {int(pid)} AND kind = 'reminds')
                  GROUP BY oid HAVING ud.1 > ud.2) AS s
            INNER JOIN fragrances AS f ON f.id = s.oid
            WHERE f.id != {int(pid)} ORDER BY s.ud.1 - s.ud.2 DESC, s.oid ASC LIMIT 12""")
    if not rows:
        return {'rows': []}
    ids = ','.join(str(int(r['id'])) for r in rows)
    try:
        disc = {r['pid']: int(r['n']) for r in ch_comments(
            f"SELECT pid, count() AS n FROM comments WHERE pid IN ({ids}) "
            f"AND match(lowerUTF8(text), 'discontinued') GROUP BY pid")}
    except Exception:
        disc = {}
    for r in rows:
        r['disc_mentions'] = disc.get(int(r['id']), 0)
    return {'rows': rows}


_F_SUFFIX = {'intense', 'elixir', 'parfum', 'extreme', 'noir', 'blanc', 'royal',
             'prive', 'privé', 'eau', 'de', 'toilette', 'edt', 'edp', 'absolu',
             'essence', 'extra', 'gold'}


def build_flankers(pid):
    """F9: same-brand siblings sharing the name stem (concentration/flanker
    suffixes stripped). Concentration lives only in names, so this is a
    heuristic grouping, not a curated field."""
    rows = ch(f"SELECT brand, name FROM fragrances WHERE id = {int(pid)}")
    if not rows:
        return {'rows': []}
    brand, name = rows[0]['brand'], rows[0]['name']
    stem_words = [w for w in re.split(r"[^A-Za-zÀ-ÿ']+", name)
                  if w and w.lower().strip("'") not in _F_SUFFIX]
    if not stem_words:
        return {'rows': []}
    # full stem, not the first word: "Le Male" must not match every "Le …"
    stem = ' '.join(stem_words)
    sibs = ch(f"SELECT id, name, year, rating_avg AS rating, longevity_avg AS lo, "
              f"sillage_avg AS si, top_notes, middle_notes, base_notes "
              f"FROM fragrances WHERE brand = {_sql_str(brand)} AND id != {int(pid)} "
              f"AND match(lowerUTF8(name), lowerUTF8({_sql_str('^' + re.escape(stem))})) "
              f"ORDER BY rating_avg DESC LIMIT 12")
    return {'rows': sibs, 'stem': stem}


def _shelf_rows(ids):
    if not ids:
        return []
    return ch(f"SELECT id, brand, name, year, family_norm, direction, seasons, "
              f"daypart, top_notes, middle_notes, base_notes, flat_notes, accords, "
              f"rating_avg, rating_votes FROM fragrances "
              f"WHERE id IN ({','.join(map(str, ids))})")


_CHECKLIST = ['oud', 'tobacco', 'vanilla', 'amber', 'incense', 'leather',
              'vetiver', 'citrus', 'rose', 'gourmand']


def build_shelf_gaps(ids):
    """F1: what a shelf is missing — family coverage + note checklist."""
    rows = _shelf_rows(ids)
    if not rows:
        return {'n': 0, 'checklist': [], 'families_missing': []}
    notelist = {x.strip().lower() for r in rows
                for k in ('top_notes', 'middle_notes', 'base_notes', 'flat_notes')
                for x in (r.get(k) or []) if x.strip()}

    accordset = {a.strip().lower() for r in rows for a in (r.get('accords') or []) if a.strip()}
    _ACCORD_CHECK = {'gourmand': {'gourmand'}, 'citrus': {'citrus'}}

    def _checklist_has(term):
        # exact note, the term as a whole word in a note name ("Madagascar
        # Vanilla", "Turkish Rose"), or a parenthetical alias
        # ("agarwood (oud)"); whole words only, so "rose" never matches
        # "rosemary". Style/group terms check the accord list instead.
        if term in _ACCORD_CHECK:
            return bool(_ACCORD_CHECK[term] & accordset)
        for n in notelist:
            if n == term or term in re.split(r'[^a-z0-9]+', n):
                return True
            if '(' in n and term in [p.strip() for p in n.split('(', 1)[1].split(')')[0].split(',')]:
                return True
        return False

    checklist = [{'note': n, 'have': _checklist_has(n)} for n in _CHECKLIST]
    fams = {r.get('family_norm') for r in rows if r.get('family_norm')}
    top_fams = ch("SELECT family_norm AS f, count() AS n FROM fragrances "
                  "WHERE family_norm != '' GROUP BY f ORDER BY n DESC LIMIT 30")
    missing = [r['f'] for r in top_fams if r['f'] not in fams][:6]
    sugg = {}
    for f in missing:
        sugg[f] = ch(f"SELECT id, brand, name, rating_avg AS rating FROM fragrances "
                     f"WHERE family_norm = {_sql_str(f)} AND rating_avg IS NOT NULL "
                     f"AND ifNull(rating_votes,0) >= 100 ORDER BY rating_avg DESC LIMIT 3")
    return {'n': len(rows), 'checklist': checklist,
            'families_present': sorted(fams), 'families_missing': missing,
            'suggestions': sugg}


def build_shelf_dna(ids, stars):
    """F2: scent DNA — notes/accords weighted by shelf stars."""
    rows = _shelf_rows(ids)
    if not rows:
        return {'top_notes': [], 'top_accords': [], 'decades': {}, 'low_notes': []}
    nw, aw, decades, low = {}, {}, {}, set()
    for r in rows:
        w = float(stars[str(r['id'])]) if str(r['id']) in stars else 3.0
        for n in dict.fromkeys((r.get('top_notes') or [])
                               + (r.get('middle_notes') or [])
                               + (r.get('base_notes') or [])
                               + (r.get('flat_notes') or [])):
            nw[n] = nw.get(n, 0) + w
        for a in (r.get('accords') or []):
            aw[a] = aw.get(a, 0) + w
        if r.get('year'):
            dk = str(int(r['year']) // 10 * 10) + 's'
            decades[dk] = decades.get(dk, 0) + 1
        if w <= 2:
            low |= set((r.get('top_notes') or []) + (r.get('middle_notes') or [])
                       + (r.get('base_notes') or []) + (r.get('flat_notes') or []))
    return {'top_notes': [{'note': k, 'weight': round(v, 1)}
                          for k, v in sorted(nw.items(), key=lambda kv: -kv[1])[:15]],
            'top_accords': [{'accord': k, 'weight': round(v, 1)}
                            for k, v in sorted(aw.items(), key=lambda kv: -kv[1])[:10]],
            'decades': decades, 'low_notes': sorted(low)[:15]}


def build_shelf_layer(ids, anchor=None):
    """F17: complementary pairs within the shelf itself. With anchor=, only
    pairs involving that perfume are scored (the detail page asks for it)."""
    rows = _shelf_rows(ids)
    if anchor is not None:
        rows = [r for r in rows if r.get('id') == anchor] + [r for r in rows if r.get('id') != anchor]
    out = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if anchor is not None and a.get('id') != anchor and b.get('id') != anchor:
                continue
            accA, accB = set(a.get('accords') or []), set(b.get('accords') or [])
            baseA, baseB = set(a.get('base_notes') or []), set(b.get('base_notes') or [])
            heartA = set(a.get('top_notes') or []) | set(a.get('middle_notes') or [])
            heartB = set(b.get('top_notes') or []) | set(b.get('middle_notes') or [])
            comp = len(accA ^ accB)
            blend = len(baseA & heartB) + len(baseB & heartA)
            if comp + blend == 0:
                continue
            if baseA & heartB:
                hint = 'blends via ' + ', '.join(sorted(baseA & heartB)[:2])
            elif baseB & heartA:
                hint = 'blends via ' + ', '.join(sorted(baseB & heartA)[:2])
            else:
                extra = sorted((accB - accA) | (accA - accB))[:3]
                hint = 'adds ' + ', '.join(extra) if extra else ''
            out.append({'a': {'id': a['id'], 'brand': a['brand'], 'name': a['name']},
                        'b': {'id': b['id'], 'brand': b['brand'], 'name': b['name']},
                        'score': blend * 2 + comp, 'hint': hint})
    out.sort(key=lambda r: -r['score'])
    return {'pairs': out[:10]}


def build_discovery_set(ids, n=5, exclude=None):
    """F18: a minimal sample set — greedy fit-vs-diversity over the cached
    gift pool (well-known, not-widely-disliked) instead of the old
    top-200-by-rating accord tally; shelf fit via pair_content."""
    n = max(1, min(int(n), 10))
    idf = _pair_idf()
    shelf = []
    if ids:
        rows = ch(f"SELECT {_PAIR_COLS} FROM fragrances "
                  f"WHERE id IN ({','.join(map(str, ids))})")
        # deterministic reference sample: top 20 by votes, not DB order
        rows.sort(key=lambda r: (-(r.get('votes') or 0), r['id']))
        shelf = [_pair_prep(r, idf) for r in rows[:20]]
    shelf_ids = set(exclude) if exclude is not None else set(ids)
    pool = [c for c in _gift_pool() if c['id'] not in shelf_ids]
    short = []
    for c in pool:
        fit = max((pair_content(s, c)[0] for s in shelf), default=0.0)
        short.append((fit, c))
    short.sort(key=lambda t: (-t[0], -t[1]['shrunk'], t[1]['id']))
    short = short[:300]
    picks, picked_rows = [], []
    while len(picks) < n and short:
        best, best_key = None, None
        for fit, c in short:
            div = 1.0 - max((pair_content(c, p)[0] for p in picked_rows), default=0.0)
            key = (0.5 * fit + 0.5 * div, c['shrunk'], -c['id'])
            if best_key is None or key > best_key:
                best, best_key, best_fit = c, key, fit
        picks.append({'id': best['id'], 'brand': best['brand'], 'name': best['name'],
                      'year': best['year'], 'rating': best['rating'],
                      'content': round(best_fit, 3)})
        picked_rows.append(best)
        short = [(f, c) for f, c in short if c['id'] != best['id']]
    return {'picks': picks, 'shelf_used': len(shelf), 'shelf_total': len(ids)}


# ---- pairwise perfume similarity (gift finder; shared by compare later) ----
_PAIR_COLS = ("id, brand, name, ifNull(year,0) AS year, toString(gender) AS gender, "
              "toString(direction) AS dir, top_notes, middle_notes, base_notes, flat_notes, "
              "accords, rating_avg AS rating, ifNull(rating_votes,0) AS votes, rating_hist, "
              "longevity_avg AS lo, sillage_avg AS si, price_value_avg AS pv, seasons, daypart")

_TIERS = (('top', 'top_notes'), ('mid', 'middle_notes'),
          ('base', 'base_notes'), ('flat', 'flat_notes'))


def _pair_note(x):
    """Canonical lower-cased note key (reviewed alias table only, never stems)."""
    x = x.strip().lower()
    return (_note_canon(x) or x).lower()


def _pair_idf():
    def build():
        n = ch("SELECT count() AS n, avg(rating_avg) AS mu, "
               "avg(longevity_avg) AS lo_mu, avg(sillage_avg) AS si_mu FROM fragrances")[0]
        notes = {}
        for r in ch(f"SELECT {_note_canon_case('x')} AS k, uniqExact(id) AS c FROM (SELECT id, "
                    f"arrayJoin({_NOTE_ARR}) AS x FROM fragrances) GROUP BY k"):
            notes[_pair_note(r['k'])] = r['c']
        accords = {}
        for r in ch("SELECT lowerUTF8(x) AS x, uniqExact(id) AS c FROM "
                    "(SELECT id, arrayJoin(accords) AS x FROM fragrances) GROUP BY x"):
            accords[r['x']] = max(accords.get(r['x'], 0), r['c'])
        return {'n': n['n'], 'mu': n['mu'], 'lo_mu': n['lo_mu'], 'si_mu': n['si_mu'],
                'notes': notes, 'accords': accords}
    return cached('pair_idf', build)


def _pair_prep(r, idf):
    """Attach comparison vectors to one _PAIR_COLS row (mutates r)."""
    w = lambda c: math.log(1 + idf['n'] / (1 + c))
    tiers, disp = {}, {}
    for t, col in _TIERS:
        for x in r.pop(col) or []:
            if x.strip():
                k = _pair_note(x)
                tiers.setdefault(k, set()).add(t)
                disp.setdefault(k, x.strip())
    r['tiers'] = tiers
    r['disp'] = disp
    r['nw'] = {x: w(idf['notes'].get(x, 0)) for x in tiers}
    r['nsum'] = sum(r['nw'].values())
    aw = {}
    for i, x in enumerate(r.get('accords') or []):
        k = x.strip().lower()
        if k and k not in aw:
            aw[k] = w(idf['accords'].get(k, 0)) * (1 - 0.09 * i)
    r['aw'] = aw
    r['anorm'] = math.sqrt(sum(v * v for v in aw.values()))

    def shares(m, keys):
        q = [float((m or {}).get(k) or 0) for k in keys]
        tot = sum(q)
        return [v / tot for v in q] if tot >= 20 else None
    r['sea'] = shares(r.pop('seasons'), SEASON_KEYS)
    r['dp'] = shares(r.pop('daypart'), DAYPART_KEYS)
    h = r.pop('rating_hist') or {}
    hist = [int(h.get(k) or 0) for k in '12345']
    r['low'] = (hist[0] + hist[1]) / (sum(hist) or 1)
    r['shrunk'] = ((r['votes'] * (r['rating'] or 0) + 150 * idf['mu'])
                   / (r['votes'] + 150))
    r['lo_mu'], r['si_mu'] = idf['lo_mu'], idf['si_mu']
    return r


def pair_content(a, b):
    """0..1 composition similarity. Missing blocks get a neutral prior;
    renormalising instead lifts perfumes with no notes to the top."""
    notes, acc, wear = 0.05, 0.35, 0.7
    if a['tiers'] and b['tiers']:
        sh = sum((1.0 if a['tiers'][n] & b['tiers'][n] else 0.8) * a['nw'][n]
                 for n in a['tiers'].keys() & b['tiers'].keys())
        den = a['nsum'] + b['nsum'] - sh
        if den > 0:
            notes = sh / den
    if a['anorm'] and b['anorm']:
        acc = (sum(a['aw'][x] * b['aw'][x] for x in a['aw'].keys() & b['aw'].keys())
               / (a['anorm'] * b['anorm']))
    if a['sea'] and b['sea'] and a['dp'] and b['dp']:
        wear = (0.6 * sum(map(min, a['sea'], b['sea']))
                + 0.4 * sum(map(min, a['dp'], b['dp'])))
    def d(v, m):
        return m if v is None else v
    perf = 1 - min(1, (abs(d(a['lo'], a['lo_mu']) - d(b['lo'], b['lo_mu'])) / 1.5
                       + abs(d(a['si'], a['si_mu']) - d(b['si'], b['si_mu'])) / 1.2) / 2)
    return (0.5 * notes + 0.3 * acc + 0.15 * wear + 0.05 * perf,
            {'notes': notes, 'accords': acc, 'wear': wear, 'perf': perf})


def pair_fuse(c, up, down):
    """Fuse a content score with a community 'reminds' edge (either direction)."""
    if not up + down:
        return c
    ev = (_wilson(max(up, down), min(up, down))
          * min(1, math.log1p(up + down) / math.log1p(1000)))
    return 1 - (1 - c) * (1 - 0.6 * ev) if up > down else c * (1 - 0.5 * ev)


def _gift_pool():
    def build():
        idf = _pair_idf()
        return [_pair_prep(r, idf) for r in ch(
            f"SELECT {_PAIR_COLS} FROM fragrances WHERE ifNull(rating_votes,0) >= 300 "
            f"AND rating_avg >= 3.6 AND {_TROLL_GATE} AND {_NOT_FLAGGED}")]
    return cached('gift_pool', build)


def _seed_edges(seed_ids):
    """'reminds' edges touching the seeds, keyed (seed_id, other_id), max per pair."""
    out = {}
    if not seed_ids:
        return out
    ids = ','.join(map(str, seed_ids))
    for r in ch(f"SELECT id, similar_id, up_votes AS up, down_votes AS down "
                f"FROM fragrance_similar WHERE kind = 'reminds' "
                f"AND (id IN ({ids}) OR similar_id IN ({ids}))"):
        if r['id'] in seed_ids and r['similar_id'] not in seed_ids:
            k = (r['id'], r['similar_id'])
        elif r['similar_id'] in seed_ids and r['id'] not in seed_ids:
            k = (r['similar_id'], r['id'])
        else:
            continue
        if k not in out or (r['up'] + r['down'], r['up']) > (out[k][0] + out[k][1], out[k][0]):
            out[k] = (r['up'], r['down'])
    return out


def _gift_ok(c, gender, budget, seed_ids):
    if c['id'] in seed_ids or c['votes'] < 500 or c['low'] > 0.18:
        return False
    if gender == 'unisex':
        if c['gender'] != 'unisex':
            return False
    elif gender in ('female', 'male') and c['gender'] not in (gender, 'unisex'):
        return False
    if budget == 'luxury' and not (c['pv'] is not None and c['pv'] < 3.0):
        return False
    if budget == 'mid' and not (c['pv'] is not None and 3.0 <= c['pv'] <= 4.0):
        return False
    if budget == 'budget' and not (c['pv'] is not None and c['pv'] > 4.0):
        return False
    return True


def _gift_line(c):
    return (c['brand'] or '').lower(), ((c['name'] or '').strip().split(' ')[0].lower())


def _gift_evidence(seed, cand):
    shared = sorted((n for n in seed['tiers'].keys() & cand['tiers'].keys()),
                    key=lambda n: -seed['nw'][n])[:4]
    order = ('top', 'mid', 'base', 'flat')
    def tier_of(tiers, n):
        for t in order:
            if t in tiers[n]:
                return t
        return 'flat'
    notes = [{'n': cand['disp'].get(n) or seed['disp'].get(n) or n,
              'seed_tier': tier_of(seed['tiers'], n),
              'tier': tier_of(cand['tiers'], n)} for n in shared]
    accs = sorted((x for x in seed['aw'].keys() & cand['aw'].keys()),
                  key=lambda x: -seed['aw'][x])[:4]
    return notes, accs


def _gift_pick(scored, seed_p):
    remaining = list(scored)
    picks, seen_brand, seen_line, seed_picks, voted = [], {}, {}, {}, 0
    per_seed_cap = -(-12 // max(1, len(seed_p))) + 1  # ceil(12/seeds) + 1
    maxsim = {}
    while remaining and len(picks) < 12:
        best_i, best_adj = None, None
        for i, item in enumerate(remaining):
            c, s = item['c'], item['best'][1]
            if seen_brand.get(c['brand'], 0) >= 2 or seen_line.get(_gift_line(c), 0) >= 1:
                continue
            if seed_picks.get(s['id'], 0) >= per_seed_cap:
                continue
            e = item['best'][4]
            if e and e[0] > e[1] and voted >= 8:
                continue
            adj = item['score'] - 0.25 * maxsim.get(id(item), 0.0)
            if best_adj is None or adj > best_adj:
                best_i, best_adj = i, adj
        if best_i is None:
            break
        item = remaining.pop(best_i)
        c, best = item['c'], item['best']
        picks.append(item)
        seen_brand[c['brand']] = seen_brand.get(c['brand'], 0) + 1
        seen_line[_gift_line(c)] = 1
        seed_picks[best[1]['id']] = seed_picks.get(best[1]['id'], 0) + 1
        if best[4] and best[4][0] > best[4][1]:
            voted += 1
        for r in remaining:
            v = pair_content(c, r['c'])[0]
            if v > maxsim.get(id(r), 0.0):
                maxsim[id(r)] = v
    out = []
    for item in picks:
        c, best = item['c'], item['best']
        sim, s, content, parts, e = best
        notes, accs = _gift_evidence(s, c)
        pm = {pos: len({n for n in s['tiers'] if pos in s['tiers'][n]}
                       & {n for n in c['tiers'] if pos in c['tiers'][n]})
              for pos in ('top', 'mid', 'base')}
        out.append({'id': c['id'], 'brand': c['brand'], 'name': c['name'],
                    'year': c['year'], 'gender': c['gender'],
                    'rating': c['rating'], 'votes': c['votes'], 'pv': c['pv'],
                    'score': round(item['score'], 3),
                    'low_share': round(c['low'], 3), 'low_risk': c['low'] <= 0.12,
                    'kind': 'voted' if e and e[0] > e[1] else 'style',
                    'match': {'id': s['id'], 'brand': s['brand'], 'name': s['name'],
                              'up': e[0] if e else None, 'down': e[1] if e else None},
                    'shared_notes': notes, 'shared_accords': accs,
                    'parts': {k: round(v, 3) for k, v in parts.items()},
                    'pyramid': pm, 'pyramid_match': sum(pm.values()),
                    'accord_match': len(accs)})
    return out


def _gift_popular(pool):
    cand = [c for c in pool if c['votes'] >= 2000 and c['low'] <= 0.12]
    cand.sort(key=lambda c: (-c['shrunk'], -c['votes'], c['id']))
    picks, deferred = [], []
    seen_brand, seen_line, seen_dir, last_g = {}, {}, {}, None
    def ok(c):
        return (seen_brand.get(c['brand'], 0) < 2 and seen_line.get(_gift_line(c), 0) < 1
                and seen_dir.get(c['dir'], 0) < 3)
    for c in cand:
        if len(picks) >= 12:
            break
        if not ok(c):
            continue
        if c['gender'] == last_g and len(cand) > 12:
            deferred.append(c)
            continue
        picks.append(c)
        seen_brand[c['brand']] = seen_brand.get(c['brand'], 0) + 1
        seen_line[_gift_line(c)] = 1
        seen_dir[c['dir']] = seen_dir.get(c['dir'], 0) + 1
        last_g = c['gender']
    for c in deferred:
        if len(picks) >= 12:
            break
        if ok(c):
            picks.append(c)
            seen_brand[c['brand']] = seen_brand.get(c['brand'], 0) + 1
            seen_line[_gift_line(c)] = 1
            seen_dir[c['dir']] = seen_dir.get(c['dir'], 0) + 1
    return {'mode': 'popular', 'pool': len(cand), 'rows': [
        {'id': c['id'], 'brand': c['brand'], 'name': c['name'], 'year': c['year'],
         'gender': c['gender'], 'rating': c['rating'], 'votes': c['votes'],
         'pv': c['pv'], 'score': round(c['shrunk'], 3),
         'low_share': round(c['low'], 3), 'low_risk': True, 'kind': 'popular'}
        for c in picks]}


def build_gift(seeds, gender='', budget=''):
    """Gift picks: full-pool pairwise similarity (notes/accords/wear/perf,
    fused with community 'reminds' votes), safety-gated and diversified.
    Returns None when seeds were supplied but none exist."""
    idf = _pair_idf()
    seed_set = set(seeds)
    if seeds:
        rows = ch(f"SELECT {_PAIR_COLS} FROM fragrances "
                  f"WHERE id IN ({','.join(map(str, seeds))})")
        if not rows:
            return None
        seed_p = [_pair_prep(r, idf) for r in rows]
        edges = _seed_edges(seed_set)
    else:
        seed_p, edges = [], {}
    pool = [c for c in _gift_pool() if _gift_ok(c, gender, budget, seed_set)]
    if not seed_p:
        return _gift_popular(pool)
    seed_genders = {s['gender'] for s in seed_p if s['gender'] in ('female', 'male')}
    scored = []
    for c in pool:
        sims, best = [], None
        for s in seed_p:
            content, parts = pair_content(s, c)
            e = edges.get((s['id'], c['id']))
            sim = pair_fuse(content, *e) if e else content
            sims.append(sim)
            if best is None or sim > best[0]:
                best = (sim, s, content, parts, e)
        fit = 0.7 * max(sims) + 0.3 * (sum(sims) / len(sims))
        qual = min(1.0, max(0.0, (c['shrunk'] - 3.6) / 0.8))
        gf = 1.0
        if not gender and len(seed_genders) == 1:
            g0 = next(iter(seed_genders))
            if c['gender'] in ('female', 'male') and c['gender'] != g0:
                gf = 0.85
        scored.append({'c': c, 'score': fit * (0.8 + 0.2 * qual) * gf,
                       'best': best})
    scored.sort(key=lambda t: (-t['score'], -t['c']['votes'], t['c']['id']))
    return {'mode': 'seeded', 'pool': len(pool), 'rows': _gift_pick(scored[:150], seed_p)}


def build_ego_graph(pid, depth=2, per_hop=12, node_cap=60):
    """Dynamic ego graph around one perfume: BFS over 'reminds' edges (both
    directions, Wilson-ranked). Perfumes with no (or too few) community
    edges get composition-similarity neighbours instead, so even the least
    popular perfume gets a real graph, not an empty one."""
    if not ch(f"SELECT id FROM fragrances WHERE id = {int(pid)}"):
        return None
    edges, seen, frontier = [], {int(pid)}, [int(pid)]
    for hop in range(1, depth + 1):
        cand = {}
        for u in frontier:
            rows = ch(f"""SELECT oid, up, down FROM (
                SELECT similar_id AS oid, up_votes AS up, down_votes AS down
                FROM fragrance_similar WHERE id = {u} AND kind = 'reminds'
                UNION ALL
                SELECT id AS oid, up_votes AS up, down_votes AS down
                FROM fragrance_similar WHERE similar_id = {u} AND kind = 'reminds')""")
            for r in rows:
                if r['oid'] in seen or r['oid'] == u:
                    continue
                w = _wilson(r['up'], r['down'])
                if r['oid'] not in cand or w > cand[r['oid']][3]:
                    cand[r['oid']] = (u, r['up'], r['down'], w)
        ranked = sorted(cand.items(), key=lambda kv: (-kv[1][3], -kv[1][1], kv[0]))[:per_hop]
        nxt = []
        for oid, (u, up, down, w) in ranked:
            if len(seen) >= node_cap:
                break
            seen.add(oid)
            nxt.append(oid)
            edges.append({'a': u, 'b': oid, 'up': up, 'down': down,
                          'kind': 'reminds', 'hop': hop})
        if not nxt:
            break
        frontier = nxt
    # too few community neighbours at hop 1 -> augment with composition sim
    if sum(1 for e in edges if e['hop'] == 1 and e['kind'] == 'reminds') < 4:
        for r in content_similar(pid, topk=per_hop):
            if r['id'] in seen:
                continue
            seen.add(r['id'])
            edges.append({'a': int(pid), 'b': r['id'], 'up': 0, 'down': 0,
                          'kind': 'content', 'hop': 1, 'sc': r.get('sc')})
    kinds = {e['kind'] for e in edges}
    source = 'content' if kinds == {'content'} else 'mixed' if len(kinds) > 1 else 'votes'
    ids = ','.join(map(str, sorted(seen)))
    nodes = ch(f"SELECT id, brand, name, year, rating_avg AS rating, "
               f"family_norm AS family, toString(direction) AS dir "
               f"FROM fragrances WHERE id IN ({ids})")
    return {'anchor': int(pid), 'nodes': nodes, 'edges': edges, 'source': source}


def get_perfume(pid):
    return _bounded('d:%d' % pid, 600, lambda: build_perfume(pid))


# feature #14: bounded concurrency — ThreadingTCPServer spawns a thread per
# connection and each thread holds its own ClickHouse connection, so shed
# load past the cap with a 503 instead of queueing unboundedly.
MAX_CONCURRENT = int(os.environ.get('PG_MAX_CONCURRENT', '32'))
_SEM = threading.Semaphore(MAX_CONCURRENT)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'perfume-graph'
    sys_version = ''

    protocol_version = 'HTTP/1.1'

    # review-3 server: keep-alive sockets never timed out (a handler thread
    # stayed held 95 s on an idle socket); 30 s releases it
    timeout = 30

    def _send(self, code, body, ctype='application/json', gzipped=False, headers=None):
        _metric('http_%dxx' % (code // 100))
        if isinstance(body, str):
            body = body.encode('utf-8')
        ae = self.headers.get('Accept-Encoding') or ''
        # review-5 :67 — honour quality values ("gzip;q=0" is a refusal)
        want_gz = _wants_gzip(ae)
        # pre-gzipped endpoints (cloud, note_filter, note_perfumes) must not
        # advertise gzip to clients that never asked for it
        if gzipped and not want_gz:
            try:
                body = gzip.decompress(body)
            except Exception:
                pass
            else:
                gzipped = False
        # transparent gzip for bodies >1KB when the client supports it —
        # the 3MB graph page drops to ~0.6MB on the wire; the compressed
        # bytes are memoized so the 2.5MB page is not re-gzipped per request
        if not gzipped and len(body) > 1024 and want_gz:
            # review-7: memoize page/static/dossier bodies only — every
            # per-query API body evicted the graph page's entry (LRU thrash:
            # / went 3-5 ms -> 96 ms after 30 perfume calls)
            _ppz = urllib.parse.urlparse(self.path).path
            if (_ppz in ('/', '/index.html', '/base-graph.html')
                    or _ppz.startswith(('/shared/', '/brand/', '/perfumer/', '/note/'))):
                body = _gzip_cached(body)
            else:
                body = gzip.compress(body, 6)
            gzipped = True
        headers = dict(headers or {})
        # defence in depth on every response (U5): no script-src change —
        # inline scripts/styles are everywhere, so only frame/base/object
        # directives, which do not affect them
        headers.setdefault('X-Content-Type-Options', 'nosniff')
        headers.setdefault('Referrer-Policy', 'same-origin')
        headers.setdefault('Content-Security-Policy',
                           "frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        # review-7: paths that set close_connection still sent keep-alive
        # headers — the client pipelined onto a connection about to drop
        if self.close_connection:
            headers.setdefault('Connection', 'close')
        etag = headers.pop('ETag', None)
        cache = headers.pop('Cache-Control', 'no-store')
        # Review server-misc: pages/APIs over daily-snapshot data shipped
        # no-store while the graph and cloud already revalidated — key them
        # by snapshot date + body hash (weak: the same content gzips two ways).
        if etag is None and code == 200 and cache == 'no-store' and self.command in ('GET', 'HEAD'):
            # HEAD mirrors GET's validators (RFC 9110); _head_only skips the body
            pp = urllib.parse.urlparse(self.path)
            if pp.path in _CACHE_PATHS or pp.path.startswith(('/brand/', '/perfumer/', '/note/')):
                try:
                    snap = cached('snap', lambda: ch(SNAP_SQL)[0])['d']
                except Exception:
                    snap = 'x'
                etag = 'W/"%s-%s"' % (snap, hashlib.md5(body).hexdigest()[:12])
                # no-store (not no-cache): bfcache restores skip revalidation
                # entirely, so a fixed page could look unchanged forever
                cache = 'no-store'
        if etag and not etag.startswith('W/'):
            # review-5 :67 — a strong validator must identify the encoding
            # too: identity and gzip are separate representations of one
            # resource (weak validators stay shared, per the review)
            etag = etag[:-1] + ('-gz' if gzipped else '-id') + '"'
        inm = (self.headers.get('If-None-Match') or '').strip()
        # review-7: a list ("old, etag") or * must match too; the 304 needs
        # its Cache-Control or clients cache the revalidation itself
        if etag and (inm == '*' or any(t.strip() == etag for t in inm.split(','))):
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', cache)
            self.send_header('Vary', 'Accept-Encoding')
            self.end_headers()
            return
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', cache)
        # review-5 :67 — both representations vary by encoding, both say so
        self.send_header('Vary', 'Accept-Encoding')
        if etag:
            self.send_header('ETag', etag)
        for k, v in headers.items():
            self.send_header(k, v)
        if gzipped:
            self.send_header('Content-Encoding', 'gzip')
        self.end_headers()
        if not getattr(self, '_head_only', False):
            self.wfile.write(body)

    def _drain_body(self):
        """review-7: a GET/HEAD/OPTIONS with a body left the bytes on the
        socket — the next pipelined read parsed them as a request, so the
        client got two responses. review-9 P2-27: a malformed or oversized
        Content-Length cannot be consumed safely — close the socket instead of
        leaving unread bytes to desync the next request on the connection."""
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            n = -1
        if n == 0:
            return
        if n < 0 or n > (1 << 20):
            self.close_connection = True   # cannot consume safely
            return
        self.rfile.read(n)

    def _method_not_allowed(self):
        # review-7: PUT/DELETE/PATCH fell through to the base 501; 405 with
        # Allow says the server understood the method but does not offer it
        self._drain_body()
        self._send(405, json.dumps({'error': 'method not allowed'}),
                   headers={'Allow': 'GET, HEAD, POST, OPTIONS',
                            'Cache-Control': 'no-store'})

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def send_error(self, code, message=None, explain=None):
        # review-7: protocol errors close the socket — say so, or keep-alive
        # clients pipeline onto a connection the server is dropping
        self.close_connection = True
        super().send_error(code, message, explain)

    def do_HEAD(self):
        # review-3 server: HEAD used to fall through to a 501
        self._t0 = time.time()
        # review-9 P2-27: do_GET() already drains the request body — draining
        # again here read Content-Length bytes a second time, consuming the next
        # pipelined request and desyncing the keep-alive connection
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_OPTIONS(self):
        self._t0 = time.time()
        self._drain_body()
        self._send(204, b'', headers={
            'Allow': 'GET, HEAD, POST, OPTIONS', 'Cache-Control': 'no-store'})

    def do_GET(self):
        # feature #14: bounded concurrency — 503 + Retry-After past the cap
        if not _SEM.acquire(timeout=2):
            _metric('503')
            self._send(503, json.dumps({'error': 'server busy, retry shortly'}),
                       headers={'Retry-After': '2'})
            return
        try:
            self._route_GET()
        finally:
            _SEM.release()

    def _route_GET(self):
        self._t0 = time.time()
        self._drain_body()
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ('/', '/index.html', '/base-graph.html'):
                etag, html = get_force_html()
                self._send(200, html, 'text/html; charset=utf-8',
                           headers={'ETag': etag, 'Cache-Control': 'no-store'})
            elif path in ('/shared/pg.css', '/shared/pg.js', '/shared/chsql.js'):
                try:
                    data = open(os.path.join(BASE, 'shared', os.path.basename(path)), 'rb').read()
                except OSError:
                    data = b''
                if data:
                    self._send(200, data,
                               'text/css; charset=utf-8' if path.endswith('.css') else 'text/javascript; charset=utf-8',
                               headers={'ETag': '"pgs-%s"' % hashlib.md5(data).hexdigest()[:12],
                                        'Cache-Control': 'no-store'})
                else:
                    self._send(404, json.dumps({'error': 'not found'}))
            elif path == '/api/cloud':
                # review-4 #1: the bare URL revalidates (no-cache + ETag);
                # browsers cache the content-hashed /static/cloud-* file the
                # force DATA points at (DATA.cloudUrl), never this URL
                m = _pack_manifest()
                cn = (m or {}).get('cloud') or ('cloud-%s.bin.gz' % m['snapshot'] if m else '')
                body = None
                # review-9 P1-4: only the pack cloud whose snapshot matches the
                # live tag may shadow the live cloud for the ACTIVE endpoint
                if m and cn in m.get('files', {}) and m.get('snapshot') == _snap_tag():
                    try:
                        with open(os.path.join(PACK_DIR, cn), 'rb') as f:
                            body = f.read()
                        # cycle-2 P1-6: a truncated blob still reads fine — verify
                        # its sha256 against the manifest before serving it as 200
                        if not _blob_hash_verified(cn, body, (m['files'][cn] or {}).get('sha256')):
                            print('pack: cloud blob hash mismatch (%s), live build' % cn, flush=True)
                            body = None
                    except OSError as e:
                        # review-9 P1-5: a missing/unreadable pack blob must fall
                        # back to the live builder, not 500
                        print('pack: cloud blob unreadable (%s), live build' % e, flush=True)
                        body = None
                if body is not None:
                    self._send(200, body, gzipped=True, ctype='application/octet-stream',
                               headers={'ETag': '"' + m['files'][cn]['sha256'][:20] + '"',
                                        'Cache-Control': 'no-cache'})
                else:
                    etag, body = get_cloud_gz()
                    self._send(200, body, gzipped=True, ctype='application/octet-stream',
                               headers={'ETag': etag, 'Cache-Control': 'no-cache'})
            elif path.startswith('/static/'):
                # review-3 feature 10: the pack's immutable files (manifest
                # itself is no-cache — it names the current snapshot)
                name = path[len('/static/'):]
                m = _pack_manifest()
                if name == 'manifest.json':
                    try:
                        with open(os.path.join(PACK_DIR, name), 'rb') as f:
                            body = f.read()
                    except OSError:
                        body = b'{}'
                    self._send(200, body, headers={
                        'ETag': '"' + hashlib.sha256(body).hexdigest()[:20] + '"',
                        'Cache-Control': 'no-cache'})
                else:
                    # review-6 P1-4: current manifest first; during the prune
                    # grace window the replaced manifest's names still serve
                    src = m if (m and name in m.get('files', {})) else None
                    mprev = None if src else _pack_prev()
                    if src is None and mprev and name in mprev.get('files', {}):
                        src = mprev
                    # review-8 P1: superseded registry — blobs replaced one or
                    # more publishes ago keep serving until the same grace
                    # window the pruner uses expires (same registry, same clock)
                    sup = False
                    sup_dg = None
                    if src is None:
                        st = _pack_superseded().get(name)
                        # cycle-3 P1-8: entries are {ts, sha256} now; the legacy
                        # int form / unknown digest falls back to ts alone
                        st_ts = st.get('ts') if isinstance(st, dict) else \
                            (st if isinstance(st, (int, float)) else None)
                        sup_dg = st.get('sha256') if isinstance(st, dict) else None
                        sup = st_ts is not None and \
                            time.time() - st_ts < int(os.environ.get('PACK_GRACE_SECONDS', '86400'))
                    fp = os.path.join(PACK_DIR, name)
                    if (src or sup) and '..' not in name and os.path.exists(fp) \
                            and all(c.isalnum() or c in '.-_' for c in name):
                        with open(fp, 'rb') as f:
                            body = f.read()
                        # cycle-2 P1-6 + cycle-3 P1-8: verify against the expected
                        # digest — the current/prev manifest, or the superseded
                        # registry's copy — so a truncated blob never serves as 200;
                        # unknown expected digest (legacy) falls back to the body hash
                        want = ((src['files'].get(name) or {}).get('sha256') if src else sup_dg)
                        # cycle-4: a current/prev-manifest blob always carries
                        # sha256 (write_pack); a missing digest there is corruption
                        # — fail closed. Fail-open stays for legacy superseded
                        # entries (int form, no digest) inside the grace window.
                        # The verifier is not called with want=None — that would
                        # cache a meaningless False under the file identity.
                        verified = (src is None) if want is None \
                            else _blob_hash_verified(name, body, want)
                        if verified:
                            etag = (want or hashlib.sha256(body).hexdigest())[:20]
                            self._send(200, body, gzipped=name.endswith('.gz'),
                                       ctype='application/json' if name.endswith('.json.gz')
                                             else 'application/octet-stream',
                                       headers={'ETag': '"' + etag + '"',
                                                'Cache-Control': 'public, max-age=31536000, immutable'})
                        else:
                            self._send(404, json.dumps({'error': 'not found'}))
                    else:
                        self._send(404, json.dumps({'error': 'not found'}))
            elif path == '/api/notes':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                all_notes = (qs.get('all') or ['0'])[0] == '1'
                sql = NOTE_ALL_SQL if all_notes else NOTE_TOP_SQL
                self._send(200, json.dumps(cached('notes_all' if all_notes else 'notes_top',
                                                  lambda s=sql: ch(s))))
            elif path == '/api/note_filter':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                q = (qs.get('q') or [''])[0][:200]
                sel = [s for s in (qs.get('notes') or []) if s.strip()][:8]
                self._send(200, get_note_filter_gz(q, sel or None), gzipped=True)
            elif path == '/api/note_perfumes':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                q = (qs.get('q') or [''])[0][:200]
                sel = [s for s in (qs.get('notes') or []) if s.strip()][:8]
                self._send(200, get_note_perfumes_gz(q, sel or None), gzipped=True)
            elif path == '/api/families':
                d = cached('families', build_family_list)
                self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/family_perfumes':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name = (qs.get('name') or [''])[0].strip()[:160]
                if not name:
                    self._send(400, json.dumps({'error': 'bad name'}))
                    return
                d = _bounded('fam:' + name, TTL, lambda: build_family_perfumes(name))
                if d is None:
                    self._send(404, json.dumps({'error': 'family not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/neighbors':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                elif not (0 < int(pid) < 10**7):
                    # review-5 :63 — well-formed but out of range: missing, not malformed
                    self._send(404, json.dumps({'error': 'not found'}))
                elif not _id_exists(int(pid)):
                    # review-7: an unknown id answered 200 with an empty list
                    self._send(404, json.dumps({'error': 'unknown id'}))
                else:
                    self._send(200, json.dumps(_bounded('nbr' + pid, TTL,
                                     lambda p=int(pid): get_neighbors(p)), ensure_ascii=False))
            elif path == '/api/ego_graph':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                try:
                    depth = max(1, min(3, int((qs.get('depth') or ['2'])[0])))
                except ValueError:
                    depth = 2
                if not _id_exists(int(pid)):
                    self._send(404, json.dumps({'error': 'unknown id'}))
                    return
                d = _bounded('ego:' + pid + ':' + str(depth), TTL,
                             lambda: build_ego_graph(int(pid), depth))
                if d is None:
                    self._send(404, json.dumps({'error': 'not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/similar_batch':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ids = (qs.get('ids') or [''])[0].split(',')
                # sha1 of the full key: the old 300-char cut let different
                # searches share one cached answer (review 3 ff9)
                valid = [x.strip() for x in ids if _dig(x.strip())]
                if qs.get('ids') is not None and not valid:
                    # review-7: ?ids=abc answered 200 {}
                    self._send(400, json.dumps(
                        {'error': 'ids must be comma-separated perfume ids'}))
                    return
                key = 'sb:' + hashlib.sha1(','.join(
                    sorted(valid)).encode()).hexdigest()[:16]
                self._send(200, json.dumps(_bounded(key, TTL, lambda: get_similar_batch(valid)), ensure_ascii=False))
            elif path == '/api/result_stats':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                _raw_list_params(qs, urllib.parse.urlparse(self.path).query)
                _bad = _num_param_errors(qs)
                if _bad:
                    self._send(400, json.dumps({'error': 'bad numeric parameter: ' + ', '.join(_bad)}))
                    return
                key = 'rs:' + hashlib.sha1(
                    urllib.parse.urlencode(sorted(qs.items())).encode()).hexdigest()[:16]
                self._send(200, json.dumps(_bounded(key, TTL, lambda: build_result_stats(qs)), ensure_ascii=False))
            elif path == '/api/random':
                # never cacheable: the whole point is a different perfume each call
                self._send(200, json.dumps(get_random_perfume(), ensure_ascii=False),
                           headers={'Cache-Control': 'no-store'})
            elif path == '/api/lookup':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                q = (qs.get('q') or [''])[0].strip()[:40]
                self._send(200, json.dumps(lookup_perfume(q), ensure_ascii=False))
            elif path.startswith('/brand/') or path.startswith('/perfumer/') \
                    or path.startswith('/note/'):
                kind, _, rest = path.lstrip('/').partition('/')
                # raw "/" inside the name is legal ("BENCH/PH", "V/SITEUR") —
                # take everything after the first slash, then unquote; no
                # strip(): "Clash " is its own brand row, not "Clash"
                name = urllib.parse.unquote(rest)[:200]
                if kind not in ('brand', 'perfumer', 'note') or not name.strip():
                    # review-7: page routes answered a JSON-labelled 404
                    self._send(404, 'not found', 'text/plain; charset=utf-8')
                else:
                    self._send(200, open(NOTE_TPL if kind == 'note' else BRAND_TPL,
                                         encoding='utf-8').read(),
                               'text/html; charset=utf-8')
            elif path == '/search':
                self._send(200, open(SEARCH_TPL, encoding='utf-8').read(), 'text/html; charset=utf-8')
            elif path == '/gift':
                self._send(200, open(GIFT_TPL, encoding='utf-8').read(), 'text/html; charset=utf-8')
            elif path == '/playground':
                self._send(200, open(PLAYGROUND_TPL, encoding='utf-8').read(),
                           'text/html; charset=utf-8',
                           headers={'X-Frame-Options': 'DENY',
                                    'X-Content-Type-Options': 'nosniff'})
            elif path == '/api/playground/schema':
                self._send(200, json.dumps({'tables': pg_schema()}, ensure_ascii=False))
            elif path == '/api/facets':
                self._send(200, json.dumps(cached('facets', build_facets), ensure_ascii=False))
            elif path == '/api/suggest':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                t = (qs.get('type') or [''])[0]
                q = (qs.get('q') or [''])[0].strip()[:40]
                if t not in SUG_TPL:
                    self._send(400, json.dumps(
                        {'error': 'type must be one of: ' + ', '.join(sorted(SUG_TPL))}))
                elif not q:
                    self._send(200, '[]')
                else:
                    self._send(200, json.dumps(get_suggest(t, q), ensure_ascii=False))
            elif path == '/api/search':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                _raw_list_params(qs, urllib.parse.urlparse(self.path).query)
                _bad = _num_param_errors(qs)
                if _bad:
                    self._send(400, json.dumps({'error': 'bad numeric parameter: ' + ', '.join(_bad)}))
                    return
                # in-memory LRU too: the HTTP max-age layer alone left every
                # call at ~0.2-0.7 s (review 3 ff2 "search never cached")
                key = 'q:' + hashlib.sha1(
                    urllib.parse.urlencode(sorted(qs.items())).encode()).hexdigest()[:16]
                self._send(200, json.dumps(_bounded(key, TTL, lambda: build_search(qs)), ensure_ascii=False))
            elif path == '/api/search_relax':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                _raw_list_params(qs, urllib.parse.urlparse(self.path).query)
                _bad = _num_param_errors(qs)
                if _bad:
                    self._send(400, json.dumps({'error': 'bad numeric parameter: ' + ', '.join(_bad)}))
                    return
                self._send(200, json.dumps(build_relax(qs), ensure_ascii=False))
            elif path == '/api/collection_history':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                brand = (qs.get('brand') or [''])[0][:200]
                if not brand.strip():
                    self._send(400, json.dumps({'error': 'bad brand'}))
                    return
                d = _bounded('ch:' + brand, TTL, lambda: build_collection_history(brand))
                self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/perfume':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                else:
                    d = get_perfume(int(pid))
                    if d is None:
                        self._send(404, json.dumps({'error': 'not found'}))
                    else:
                        self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/perfume_batch':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ids = (qs.get('ids') or [''])[0].split(',')
                valid, _seen = [], set()
                for x in ids:
                    x = x.strip()
                    if _dig(x) and x not in _seen:
                        _seen.add(x)
                        valid.append(x)
                if qs.get('ids') is not None and not valid:
                    # review-7 (same as similar_batch): ?ids=abc must not 200 {}
                    self._send(400, json.dumps(
                        {'error': 'ids must be comma-separated perfume ids'}))
                    return
                if len(valid) > 1000:
                    valid = valid[:1000]   # watchlist holds ≤500; headroom for share links
                key = 'pb:' + hashlib.sha1(','.join(
                    sorted(valid)).encode()).hexdigest()[:16]
                self._send(200, json.dumps(
                    _bounded(key, TTL, lambda: get_perfume_batch(valid)),
                    ensure_ascii=False))
            elif path == '/api/similar_ex':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('anchor') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad anchor'}))
                    return
                fam = (qs.get('not_family') or [''])[0][:120]
                brand = (qs.get('not_brand') or [''])[0][:120]
                note = (qs.get('not_note') or [''])[0][:120]
                try:
                    limit = int((qs.get('limit') or ['12'])[0])
                except ValueError:
                    self._send(400, json.dumps({'error': 'bad limit'}))
                    return
                limit = max(1, min(30, limit))
                # review-7: a JSON-list key — free text joined with ":" let
                # different filter combos collide ("a:b"+"c" == "a"+"b:c")
                key = 'sx:' + json.dumps([pid, fam, brand, note, limit])
                d = _bounded(key, TTL,
                             lambda: build_similar_ex(int(pid), fam, brand, note, limit))
                if d is None:
                    self._send(404, json.dumps({'error': 'not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/wear_today':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                season = (qs.get('season') or [''])[0][:10]
                daypart = (qs.get('daypart') or [''])[0][:10]
                temp = None
                if (qs.get('temp') or [''])[0]:
                    try:
                        temp = int((qs.get('temp') or [''])[0])
                    except ValueError:
                        self._send(400, json.dumps({'error': 'bad temp'}))
                        return
                    if temp < -20 or temp > 45:
                        self._send(400, json.dumps({'error': 'temp out of range'}))
                        return
                # Review FIX5: an unknown season used to fall back to summer
                # silently — a typo'd deep link now says so.
                if season and season not in SEASON_KEYS and temp is None:
                    self._send(400, json.dumps({'error': 'unknown season'}))
                    return
                if daypart and daypart not in DAYPART_KEYS:
                    self._send(400, json.dumps({'error': 'unknown daypart'}))
                    return
                genders = (qs.get('genders') or [''])[0][:60]
                dirs = (qs.get('dirs') or [''])[0][:120]
                _wt_ids, _wt_req, _wt_trunc = _parse_ids_info(qs, cap=200)
                if 'ids' in qs and not _wt_ids:
                    self._send(400, json.dumps({'error': 'bad ids'}))
                    return
                # review-9 P2-25: structured cache key — ':'-joined fields collided
                # when genders/dirs themselves contained a colon
                _wt_key = 'wt:' + json.dumps([season, daypart, genders, dirs, temp, _wt_ids])
                self._send(200, json.dumps(
                    _bounded(_wt_key, TTL,
                             lambda: build_wear_today(season, daypart, genders, dirs, temp, _wt_ids)),
                    ensure_ascii=False))
            elif path == '/api/desc':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                d = get_desc(pid)
                if d is None:
                    # Review: a well-formed id for a perfume that does not
                    # exist is a 404, not a 400.
                    self._send(404, json.dumps({'error': 'not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False),
                               headers={'Cache-Control': 'public, max-age=86400'})
            elif path == '/api/opinion_phrases':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                kind = (qs.get('kind') or ['pros'])[0]
                if kind not in ('pros', 'cons'):
                    self._send(400, json.dumps({'error': "kind must be 'pros' or 'cons'"}))
                else:
                    self._send(200, json.dumps(
                        _bounded('op:' + kind, TTL, lambda: build_opinion_phrases(kind)),
                        ensure_ascii=False))
            elif path == '/api/perfumer':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                # no strip(): "Clash "-style trailing spaces are distinct names
                name = (qs.get('name') or [''])[0][:200]
                if not name.strip():
                    self._send(400, json.dumps({'error': 'bad name'}))
                    return
                d = _bounded('pf:' + name, TTL, lambda: build_perfumer(name))
                if not (d.get('stats') or {}).get('n'):
                    # Review: an unknown perfumer rendered an empty dossier
                    # with HTTP 200 — say 404 instead.
                    self._send(404, json.dumps({'error': 'perfumer not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/brand':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name = (qs.get('name') or [''])[0][:200]
                if not name.strip():
                    self._send(400, json.dumps({'error': 'bad name'}))
                    return
                d = _bounded('brand:' + name, TTL, lambda: build_brand(name))
                if not (d.get('stats') or {}).get('n'):
                    # Review: an unknown brand rendered an empty dossier with
                    # HTTP 200 — say 404 instead.
                    self._send(404, json.dumps({'error': 'brand not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/note':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name = (qs.get('name') or [''])[0].strip()[:200]
                if not name:
                    self._send(400, json.dumps({'error': 'bad name'}))
                    return
                # review-4 #4: key by the EXACT name — 'Plum' (3,999) and
                # 'plum' (69) are different notes and collided on .lower()
                d = _bounded('np:' + name, TTL, lambda: build_note_page(name))
                if d is None:
                    self._send(404, json.dumps({'error': 'note not found'}))
                else:
                    self._send(200, json.dumps(d, ensure_ascii=False))
            elif path == '/api/recommend':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                # review-9 P2-30: the watchlist seeds up to five favourites and
                # build_recommend keeps five — the endpoint's [:3] silently dropped
                # the 4th/5th seed, so agree on the same limit
                ids = [int(x.strip()) for x in (qs.get('ids') or [''])[0].split(',')
                       if _dig(x.strip()) and 0 < int(x.strip()) < 10 ** 7][:5]
                if qs.get('ids') is not None and not ids:
                    self._send(400, json.dumps({'error': 'ids must be comma-separated perfume ids'}))
                    return
                # review-7: unknown ids answered 200 with an empty result
                known = [i for i in ids if _id_exists(i)]
                if ids and not known:
                    self._send(404, json.dumps({'error': 'unknown id'}))
                    return
                # feature #4 (Claude review): neg = Tried / low-star shelf
                # items — same validation shape, separate cache-key segment
                neg = [int(x.strip()) for x in (qs.get('neg') or [''])[0].split(',')
                       if _dig(x.strip()) and 0 < int(x.strip()) < 10 ** 7][:10]
                neg = [i for i in dict.fromkeys(neg) if _id_exists(i) and i not in known]
                key = ('rec:' + ','.join(map(str, sorted(set(known))))
                       + '|neg:' + ','.join(map(str, sorted(neg))))
                self._send(200, json.dumps(
                    _bounded(key, TTL, lambda: build_recommend(known, neg)), ensure_ascii=False))
            elif path == '/api/occasion':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name = (qs.get('name') or [''])[0].strip().lower()
                if name not in OCC_ASPECTS:
                    self._send(400, json.dumps(
                        {'error': 'name must be one of: ' + ', '.join(OCC_ASPECTS)}))
                else:
                    self._send(200, json.dumps(
                        _bounded('occ:' + name, TTL, lambda: build_occasion(name)),
                        ensure_ascii=False))
            elif path == '/api/reviews':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                try:
                    limit = max(1, min(50, int((qs.get('limit') or ['20'])[0])))
                except ValueError:
                    limit = 20
                q = (qs.get('q') or [''])[0][:80]
                self._send(200, json.dumps(
                    _bounded('rv:' + json.dumps([pid, q, limit]), TTL,
                             lambda: build_reviews(int(pid), q, limit)),
                    ensure_ascii=False))
            elif path == '/api/perf_by_lang':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                self._send(200, json.dumps(
                    _bounded('pbl:' + pid, TTL,
                             lambda: build_perf_by_lang(int(pid))),
                    ensure_ascii=False))
            elif path == '/api/note_trust':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                self._send(200, json.dumps(
                    _bounded('ntrust:' + pid, TTL,
                             lambda: build_note_trust(int(pid))),
                    ensure_ascii=False))
            elif path == '/api/review_bursts':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    limit = max(1, min(50, int((qs.get('limit') or ['20'])[0])))
                except ValueError:
                    limit = 20
                self._send(200, json.dumps(
                    _bounded('rb:' + str(limit), TTL,
                             lambda: build_review_bursts(limit)),
                    ensure_ascii=False))
            elif path == '/api/replacements':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                self._send(200, json.dumps(
                    _bounded('rep:' + pid, TTL,
                             lambda: build_replacements(int(pid))),
                    ensure_ascii=False))
            elif path == '/api/flankers':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                pid = (qs.get('id') or [''])[0]
                if not _dig(pid):
                    self._send(400, json.dumps({'error': 'bad id'}))
                    return
                self._send(200, json.dumps(
                    _bounded('flk:' + pid, TTL,
                             lambda: build_flankers(int(pid))),
                    ensure_ascii=False))
            elif path == '/api/shelf_gaps':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ids, req, trunc = _parse_ids_info(qs)
                res = _bounded('sg:' + json.dumps(sorted(ids)), TTL,
                               lambda: build_shelf_gaps(ids))
                res = dict(res); res['requested'] = req; res['truncated'] = trunc
                self._send(200, json.dumps(res, ensure_ascii=False))
            elif path == '/api/shelf_dna':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ids, _req, _trunc = _parse_ids_info(qs)
                stars = {}
                for part in (qs.get('stars') or [''])[0].split(','):
                    if ':' in part:
                        k, v = part.split(':', 1)
                        if _dig(k) and _dig(v) and 0 <= int(v) <= 5:
                            stars[k] = int(v)
                res = _bounded('sd:' + json.dumps([sorted(ids), sorted(stars.items())]), TTL,
                               lambda: build_shelf_dna(ids, stars))
                res = dict(res); res['requested'] = _req; res['truncated'] = _trunc
                self._send(200, json.dumps(res, ensure_ascii=False))
            elif path == '/api/shelf_layer':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ids, req, trunc = _parse_ids_info(qs)
                _anch = (qs.get('anchor') or [''])[0]
                if _anch and not _dig(_anch):
                    self._send(400, json.dumps({'error': 'bad anchor'}))
                    return
                anchor = int(_anch) if _anch else None
                if anchor is not None and anchor not in ids:
                    ids = [anchor] + ids[:199]   # anchor always survives the cap
                _want = {int(x.strip()) for x in (qs.get('ids') or [''])[0].split(',')
                         if _dig(x.strip())}
                trunc = trunc or not _want <= set(ids)
                res = _bounded('sl:' + json.dumps([sorted(ids), anchor]), TTL,
                               lambda: build_shelf_layer(ids, anchor))
                res = dict(res); res['requested'] = req; res['truncated'] = trunc
                self._send(200, json.dumps(res, ensure_ascii=False))
            elif path == '/api/discovery_set':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ids, req, trunc = _parse_ids_info(qs)
                exclude = sorted({int(x.strip()) for x in (qs.get('ids') or [''])[0].split(',')
                                  if _dig(x.strip())})
                res = _bounded('ds:' + json.dumps([sorted(ids), exclude]), TTL,
                               lambda: build_discovery_set(ids, exclude=exclude))
                res = dict(res); res['requested'] = req; res['truncated'] = trunc
                self._send(200, json.dumps(res, ensure_ascii=False))
            elif path == '/api/gift':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                seeds = _parse_ids(qs, cap=5)
                gender = (qs.get('gender') or [''])[0][:10]
                budget = (qs.get('budget') or [''])[0][:10]
                if gender not in ('', 'female', 'male', 'unisex') or \
                        budget not in ('', 'luxury', 'mid', 'budget'):
                    self._send(400, json.dumps({'error': 'bad gender/budget'}))
                    return
                res = _bounded('gift2:' + json.dumps([sorted(seeds), gender, budget]), TTL,
                               lambda: build_gift(seeds, gender, budget))
                if res is None:
                    self._send(404, json.dumps({'error': 'unknown perfume id'}))
                    return
                self._send(200, json.dumps(res, ensure_ascii=False))
            elif path == '/timeline':
                self._send(200, open(TIMELINE_TPL, encoding='utf-8').read(),
                           'text/html; charset=utf-8')
            elif path == '/compare':
                # review-3 feature 8: house-vs-house compare page
                self._send(200, open(COMPARE_TPL, encoding='utf-8').read(),
                           'text/html; charset=utf-8')
            elif path == '/api/compare_houses':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                bvals = qs.get('brands', [])
                # review-7: values pass through verbatim — the legacy
                # comma-joined split moved into build_compare_houses, where
                # the corpus decides whether "Chanel,Dior" is two houses or
                # "Hové Parfumeur, Ltd." is one name
                brands = [b.strip()[:60] for b in bvals if b.strip()][:6]
                # review-8 P1: structured key — the comma-join lost value
                # boundaries ("Hové Parfumeur, Ltd." as ONE value hashed the
                # same as the two parts it could expand to), and the response
                # now carries a per-input mapping, so the key keeps the list
                # shape verbatim
                key = 'cmph:' + json.dumps([b.lower() for b in brands])
                # _bounded, not cached(): user-keyed entries must be LRU-capped
                # (audit: 300 unique brand combos grew RSS ~230 MB unbounded)
                self._send(200, json.dumps(
                    _bounded(key, TTL, lambda: build_compare_houses(brands)),
                    ensure_ascii=False))
            elif path == '/api/timeline':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                yv = (qs.get('y') or [''])[0]
                if _dig(yv, 4):
                    # review-7: the year drill-down was ignored — ?y=1995
                    # answered the whole decade
                    y = int(yv)
                    self._send(200, json.dumps(
                        _bounded('timeline:y:%d' % y, TTL,
                                 lambda y=y: build_timeline(y=y)), ensure_ascii=False))
                else:
                    self._send(200, json.dumps(cached('timeline', build_timeline),
                                               ensure_ascii=False))
            elif path == '/api/note_shifts':
                # review-3 feature 7: automatic rising/fading note ranking
                self._send(200, json.dumps(
                    cached('noteshifts', build_note_shifts), ensure_ascii=False))
            elif path == '/api/note_trend':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                raw = (qs.get('notes') or [''])[0]
                all_notes = [n for n in raw.split(',') if n.strip()]
                if len(all_notes) > 8:
                    # Review: the endpoint used to truncate past 8 silently.
                    self._send(400, json.dumps({'error': 'max 8 notes'}))
                    return
                notes = all_notes
                if any(len(n) > 64 for n in notes):
                    # review-7: the endpoint echoed note names of any length
                    self._send(400, json.dumps({'error': 'note name too long (max 64)'}))
                    return
                if not notes:
                    self._send(200, json.dumps({'notes': [], 'series': {}, 'display': {}}))
                else:
                    key = 'ntrend:' + ','.join(sorted(n.strip().lower() for n in notes))
                    self._send(200, json.dumps(
                        _bounded(key, TTL, lambda: build_note_trend(notes)),
                        ensure_ascii=False))
            elif path == '/analytics':
                self._send(200, open(ANALYTICS_TPL, encoding='utf-8').read(),
                           'text/html; charset=utf-8')
            elif path == '/api/analytics':
                self._send(200, json.dumps(cached('analytics', build_analytics),
                                           ensure_ascii=False))
            elif path == '/api/export.csv':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                _raw_list_params(qs, urllib.parse.urlparse(self.path).query)
                _bad = _num_param_errors(qs)
                if _bad:
                    self._send(400, json.dumps({'error': 'bad numeric parameter: ' + ', '.join(_bad)}))
                    return
                csv_text, truncated = build_csv(qs)
                self._send(200, csv_text, 'text/csv; charset=utf-8',
                           headers={'Content-Disposition':
                                    'attachment; filename="perfumes.csv"',
                                    **({'X-Export-Truncated': '1'} if truncated else {})})
            elif path == '/api/path':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                a, b = (qs.get('a') or [''])[0], (qs.get('b') or [''])[0]
                ok = _dig(a) and _dig(b)
                if not ok:
                    self._send(400, json.dumps({'error': 'bad ids'}))
                elif (qs.get('kinds') or [''])[0] and not set(k for k in (qs.get('kinds') or [''])[0].split(',') if k) <= {'reminds', 'also_liked'}:
                    self._send(400, json.dumps({'error': 'bad kinds'}))
                else:
                    ia, ib = int(a), int(b)
                    if not (0 < ia < 10**7 and 0 < ib < 10**7):
                        # review-5 :63 — well-formed ints outside the id space
                        # are missing resources, not malformed requests
                        self._send(404, json.dumps({'found': False, 'error': 'unknown id'}))
                    else:
                        # review-5: check both ids exist up front — an unknown id
                        # used to sweep the whole frontier cap (82k nodes, ~1 s)
                        # before returning found:false
                        ex = ch(f"SELECT id FROM fragrances WHERE id IN ({ia}, {ib})")
                        # review-7: compare against the UNIQUE ids — the same
                        # perfume at both ends returned one row from IN (a, a)
                        # and answered 404 "unknown id"
                        if len(ex) < len({ia, ib}):
                            self._send(404, json.dumps({'found': False, 'error': 'unknown id'}))
                        else:
                            # review-5: keep the REQUESTED direction (the old
                            # min/max sort always walked lo->hi); the cache key is
                            # directed so (a,b) and (b,a) never share a result
                            ks = [k for k in (qs.get('kinds') or [''])[0].split(',') if k]
                            res = _bounded('pth:%d:%d:%s' % (int(a), int(b), ','.join(sorted(ks))), TTL,
                                           lambda: build_path(int(a), int(b), kinds=ks or None))
                            # review-7: 200 for a valid "no path found" — the
                            # 404 made clients throw before renderPath could
                            # say it; unknown ids above keep their 404
                            self._send(200, json.dumps(res))
            elif path == '/favicon.ico':
                self._send(200, FAVICON_PNG, 'image/png',
                           headers={'Cache-Control': 'public, max-age=86400'})
            elif path == '/api/metrics':
                # feature #8: Prometheus text format from the cache counters
                self._send(200, _metrics_text(), ctype='text/plain; version=0.0.4')
            elif path == '/api/pair':
                # feature #7: "why similar" explainer for one pair
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                a, b = (qs.get('a') or [''])[0], (qs.get('b') or [''])[0]
                if not (_dig(a) and _dig(b)):
                    self._send(400, json.dumps({'error': 'bad ids'}))
                else:
                    ia, ib = int(a), int(b)
                    if ia == ib:
                        self._send(400, json.dumps({'error': 'a and b must differ'}))
                    elif not (0 < ia < 10**7 and 0 < ib < 10**7):
                        self._send(404, json.dumps({'error': 'not found'}))
                    else:
                        # canonical (min,max) key — a↔b requests share the entry;
                        # the response carries its own a/b ids, so order is safe
                        d = _bounded('pair:%d:%d' % (min(ia, ib), max(ia, ib)), TTL,
                                     lambda: build_pair(ia, ib))
                        if d is None:
                            self._send(404, json.dumps({'error': 'not found'}))
                        else:
                            self._send(200, json.dumps(d))
            elif path == '/api/history':
                # feature #12: snapshot-history sparklines (search detail, watchlist)
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                raw = (qs.get('ids') or qs.get('id') or [''])[0]
                ids = sorted({int(v) for v in raw.split(',') if _dig(v.strip())})[:50]
                if not ids:
                    self._send(400, json.dumps({'error': 'ids required'}))
                else:
                    # cache key from a JSON list of the normalised ids — order-independent
                    d = _bounded('hist:' + json.dumps(ids), TTL, lambda: build_history(ids))
                    self._send(200, json.dumps(d))
            elif path == '/api/health':
                t0 = time.time()
                # review-4 #10: count each table separately — one missing table
                # must not fail the whole UNION ALL; 503 only when the core
                # fragrances table itself is unreachable
                tables, err, frag_err = {}, '', None
                for t in ('fragrances', 'fragrance_similar', 'perfume_opinions',
                          'scent_families', 'fragrance_snapshots'):
                    try:
                        tables[t] = ch('SELECT count() AS c FROM %s' % t)[0]['c']
                    except Exception as e:
                        tables[t] = 0
                        err = err or ('%s: %s' % (t, str(e)[:120]))
                        if t == 'fragrances':
                            frag_err = str(e)[:200]
                n = tables.get('fragrances', 0)
                ok = frag_err is None
                self._send(200 if ok else 503, json.dumps({
                    'ok': ok, 'rows': n, 'tables': tables,
                    'db_ms': int((time.time() - t0) * 1000),
                    'uptime_s': int(time.time() - START_TS),
                    'error': frag_err or err}))
            elif path == '/api/status':
                # Review-3 feature 2: row counts per table + the last pipeline
                # run; review-4 #10: per-table counts tolerate a missing table;
                # review-4 #1: report pack freshness so a stale pack is visible
                t0 = time.time()
                tables, err = {}, ''
                for t in ('fragrances', 'fragrance_similar', 'perfume_opinions',
                          'scent_families', 'fragrance_snapshots'):
                    try:
                        tables[t] = ch('SELECT count() AS c FROM %s' % t)[0]['c']
                    except Exception as e:
                        tables[t] = 0
                        err = err or ('%s: %s' % (t, str(e)[:120]))
                try:
                    snap = cached('snap', lambda: ch(SNAP_SQL)[0])
                    last = ch("SELECT toString(max(scraped_at)) AS s FROM fragrances")[0]['s']
                    st = {'ok': not err.startswith('fragrances'), 'tables': tables,
                          'snapshot': snap['d'],
                          'snapshot_rows': snap['n'], 'last_scrape': last,
                          'uptime_s': int(time.time() - START_TS),
                          'db_ms': int((time.time() - t0) * 1000)}
                    if err:
                        st['error'] = err
                    pm = _pack_manifest()
                    if pm:
                        try:
                            age = int(time.time() - os.path.getmtime(
                                os.path.join(PACK_DIR, 'manifest.json')))
                        except OSError:
                            age = None
                        # review-7 #10: the pack is stale when it was built
                        # from an older snapshot than the live one — and it
                        # is ALWAYS reported, never silently dropped
                        st['pack'] = {'snapshot': pm.get('snapshot'), 'age_s': age,
                                      'stale': pm.get('snapshot') != snap.get('d')}
                    else:
                        st['pack'] = {'snapshot': None, 'age_s': None, 'stale': True}
                    # review-7 #10: pipeline failure markers — import.sh writes
                    # pack/DERIVED_INCOMPLETE + pack/LAST_RUN.json; the banner
                    # says "incomplete" instead of guessing from row counts
                    try:
                        with open(os.path.join(PACK_DIR, 'DERIVED_INCOMPLETE')) as f:
                            st['incomplete'] = f.read().strip()[:200]
                    except OSError:
                        st['incomplete'] = None
                    try:
                        with open(os.path.join(PACK_DIR, 'LAST_RUN.json')) as f:
                            st['last_run'] = json.load(f)
                    except (OSError, ValueError):
                        st['last_run'] = None
                except Exception as e:
                    st = {'ok': False, 'error': str(e)[:200]}
                self._send(200 if st['ok'] else 503, json.dumps(st))
            elif path == '/api/snapshot':
                sn = cached('snap', lambda: ch(SNAP_SQL)[0])
                # review-7: max-age=3600 kept the pre-import snapshot alive
                # for an hour after the pipeline ran — revalidate instead
                self._send(200, json.dumps({'built': sn['d'], 'rows': sn['n']}),
                           headers={'ETag': '"' + str(sn['d']) + '-' + str(sn['n']) + '"',
                                    'Cache-Control': 'no-cache'})
            elif path == '/api/snapshot_diff':
                _sids = _parse_ids(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query), cap=2000)   # U57: shelf-scoped diff
                # bounded LRU + canonical set key — an unbounded per-ordering
                # aggregate entry per id list leaks keys (041)
                _sd = _bounded('snapdiff:' + json.dumps(sorted(set(_sids))), TTL,
                               lambda: build_snapshot_diff(sorted(set(_sids))))
                self._send(200, json.dumps(_sd, ensure_ascii=False))
                    # key must NOT start with 'snap': cached() exempts that
                    # prefix from snapshot tagging, which would pin the diff
                    # until the next refresh (audit-2 F3)
            elif path == '/api/refresh':
                # review-7 #9: POST-only — a GET carrying ?token= leaked the
                # pipeline token into access logs and proxy caches
                self.close_connection = True
                self._send(405, json.dumps({'error': 'method not allowed'}),
                           headers={'Allow': 'POST', 'Cache-Control': 'no-store'})
            elif path == '/api/playground':
                # review-5: POST-only endpoint — a bare GET is a wrong method,
                # not a missing resource (mirror of do_POST's 405)
                self.close_connection = True
                self._send(405, json.dumps({'error': 'method not allowed'}),
                           headers={'Allow': 'POST', 'Cache-Control': 'no-store'})
            else:
                # HTML paths get an HTML 404, APIs keep the JSON one
                if path.startswith('/api/'):
                    self._send(404, json.dumps({'error': 'not found'}))
                else:
                    self._send(404, '<!doctype html><meta charset="utf-8">'
                                '<title>404 — Perfume Graph</title>'
                                '<p style="font:16px system-ui;margin:40px">'
                                'Nothing here. <a href="/">Back to the graph</a>.</p>',
                               'text/html; charset=utf-8')
        except BrokenPipeError:
            pass
        except Exception as e:  # surface errors to the client instead of hanging
            traceback.print_exc()  # keep 500s visible in the server log
            try:
                # review-4 #9: the generic handler must not leak ClickHouse
                # text or file paths; details stay in the server log above
                self._send(500, json.dumps({'error': 'internal error'}))
            except Exception:
                pass

    def do_POST(self):
        # feature #14: bounded concurrency — playground runs are the heavy
        # POSTs; shed them past the cap like GETs
        if not _SEM.acquire(timeout=2):
            _metric('503')
            # close the connection: the unread request body must not be
            # parsed as the next request on a kept-alive socket
            self.close_connection = True
            self._send(503, json.dumps({'error': 'server busy, retry shortly'}),
                       headers={'Retry-After': '2', 'Connection': 'close'})
            return
        try:
            self._route_POST()
        finally:
            _SEM.release()

    def _route_POST(self):
        self._t0 = time.time()
        path = urllib.parse.urlparse(self.path).path
        if path == '/api/refresh':
            # review-4 #9: pipeline POSTs with X-Refresh-Token (proxied
            # callers); loopback callers pass without one
            # review-9 P2-27: consume any request body so leftover bytes cannot
            # desync a reused keep-alive socket (refresh is normally bodyless)
            self._drain_body()
            if not _refresh_allowed(self):
                self._send(403, json.dumps({'error': 'refresh denied'}))
                return
            self._send(200, _do_refresh())
            return
        if path != '/api/playground':
            # wrong method on a known API path -> 405, not 404 (review-3 server)
            if path.startswith('/api/'):
                self.close_connection = True
                self._send(405, json.dumps({'error': 'method not allowed'}),
                           headers={'Allow': 'GET, HEAD, OPTIONS',
                                    'Cache-Control': 'no-store'})
                return
            # early replies skip the body: close the connection so leftover
            # bytes cannot desync keep-alive into answering a smuggled second
            # request (review 3 ff9)
            self.close_connection = True
            self._send(404, json.dumps({'error': 'not found'}))
            return
        ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if ctype != 'application/json':
            # cross-origin forms cannot set this without a CORS preflight, which
            # we never answer — cheap CSRF wall on top of the Origin check below
            self.close_connection = True
            self._send(415, json.dumps({'error': 'Content-Type must be application/json'}))
            return
        origin = self.headers.get('Origin')
        if origin:
            try:
                ohost = urllib.parse.urlparse(origin).netloc
            except ValueError:
                ohost = ''
            if ohost and ohost != (self.headers.get('Host') or ''):
                self.close_connection = True
                self._send(403, json.dumps({'error': 'cross-origin requests are blocked'}))
                return
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > PG_MAX_BODY:
            self.close_connection = True
            self._send(413, json.dumps({'error': 'request body must be 1..%d bytes' % PG_MAX_BODY}))
            return
        body = self.rfile.read(length)
        try:
            req = json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({'error': 'invalid JSON body'}))
            return
        if not isinstance(req, dict):
            # audit: a list/str/number body made req.get() raise AttributeError
            # outside the except clause — the connection died with zero bytes
            self._send(400, json.dumps({'error': 'body must be a JSON object'}))
            return
        sql = req.get('sql')
        if not isinstance(sql, str) or not sql.strip():
            self._send(400, json.dumps({'error': 'body must be {"sql": "<query>"}'}))
            return
        # review-4 #9 / review-7 #9: proxied callers share loopback as peer —
        # key the token bucket by the real client (LAST XFF hop, not the
        # caller-spoofable first) so one abuser cannot exhaust everyone
        ip = _real_ip(self)
        err = validate_playground_sql(sql)
        if err:
            _pg_audit(ip, sql, 400, None, 0)
            self._send(400, json.dumps({'error': err}),
                       headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
            return
        pwd = _pg_password()
        if not pwd:
            self._send(503, json.dumps({'error': 'playground is disabled on this server'}))
            return
        deny = _pg_allow(ip)
        if deny:
            _metric('pg_429')
            _pg_audit(ip, sql, 429, None, 0)
            self._send(429, json.dumps({'error': deny}),
                       headers={'Cache-Control': 'no-store'})
            return
        if not _pg_sem.acquire(blocking=False):
            _metric('pg_429')
            self._send(429, json.dumps({'error': 'too many concurrent queries — try again'}),
                       headers={'Cache-Control': 'no-store'})
            return
        # review-7: watch the client socket while the query runs — an aborted
        # fetch (EOF) KILL QUERYs it instead of holding the slot until the
        # 15 s cap. select() on an idle socket cannot race the handler.
        qid = secrets.token_hex(8)
        _pg_stop = threading.Event()

        def _pg_watch():
            while not _pg_stop.wait(0.4):
                try:
                    if select.select([self.connection], [], [], 0)[0] and \
                            self.connection.recv(1, socket.MSG_PEEK) == b'':
                        _pg_kill(qid)
                        return
                except (OSError, ValueError):
                    return

        _pg_th = threading.Thread(target=_pg_watch, daemon=True)
        t0 = time.time()
        try:
            # review-3 feature 9: explain:true plans without running; params
            # fill {name:Type} placeholders via param_<name> URL args
            explain = bool(req.get('explain'))
            params = req.get('params') if isinstance(req.get('params'), dict) else {}
            _bad_param = next((k for k, v in params.items() if re.fullmatch(r'\w{1,40}', str(k)) and len(str(v)) > 2000), None)
            if _bad_param is not None:
                _pg_audit(ip, sql, 400, None, 0)
                self._send(400, json.dumps({'error': 'parameter %s exceeds 2000 characters' % _bad_param}),
                           headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
                return
            capped = False
            # review-9 P2-2: initialise request state BEFORE the watcher start —
            # a thread-start failure lands in the except handler, which reads
            # explain/params (still unbound if assigned after start())
            # review-9 P2-22: start() stays inside the try — a thread-start
            # failure can no longer leak the concurrency slot (finally frees it)
            _pg_th.start()
            # review-3: bare queries get wrapped in LIMIT 2001 so an over-cap
            # result flags `truncated` instead of erroring with a raw
            # TOO_MANY_ROWS_OR_BYTES (which leaked the CH version); the
            # profile allows 2100 rows so the wrap itself never trips the cap
            if explain:
                run_sql = 'EXPLAIN ' + sql
            else:
                # review-7: never rewrite the user's LIMIT — the first match
                # could sit inside a subquery or a string (count() over a
                # LIMIT 5000 subquery answered 2000; LIMIT 1 BY brand and
                # LIMIT 10, 5000 failed outright). Wrap instead: 2001 rows
                # prove the 2000-row cap fired, the SQL runs as typed.
                run_sql = 'SELECT * FROM (\n' + sql.rstrip().rstrip(';') + '\n) LIMIT 2001'
            try:
                res = ch_playground(run_sql, pwd, params, qid=qid)
            finally:
                _pg_stop.set()
            ms = int((time.time() - t0) * 1000)
            _pg_audit(ip, sql, 200, len(res['data']), ms)
            self._send(200, json.dumps({'columns': res['meta'], 'rows': res['data'][:2000],
                                        'total': res['rows'], 'ms': ms,
                                        'truncated': len(res['data']) > 2000,
                                        'capped': capped, 'explain': explain,
                                        'summary': res.get('summary', '')},
                                       ensure_ascii=False),
                       headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
        except RuntimeError as e:
            ms = int((time.time() - t0) * 1000)
            raw = ' '.join(str(e).split())[:600]
            if not explain and re.search(r'\bCode:\s*62\b', raw):
                # review-7: the wrapper shifts positions and quotes its own
                # LIMIT — re-run the SQL as typed (a parse fails fast, no
                # scan) so the message carries the user's coordinates
                try:
                    ch_playground(sql, pwd, params)
                except RuntimeError as e2:
                    raw2 = ' '.join(str(e2).split())[:600]
                    if re.search(r'\bCode:\s*62\b', raw2):
                        raw = raw2
            cm = re.search(r'\bCode:\s*(\d+)', raw)
            if cm and cm.group(1) in _PG_ERR_MAP:
                err = _PG_ERR_MAP[cm.group(1)]
            elif re.search(r'(?i)quota', raw):
                # review-7 #9: the shared playground_q budget spent (CH code
                # 201 showed raw text) — say so instead of leaking CH prose
                err = ('playground query quota exceeded — the shared 300/hour '
                       'budget is spent; try again later')
            else:
                # review-3: version/build details stay server-side (audit keeps raw)
                # review-7: the build suffix has NESTED parens — "(version X
                # (official build))" — the old single-level regex left a stray ")"
                err = re.sub(r'\s*\(version\b.*?\)\s*\)\s*$', '', raw)
                err = re.sub(r'\s*\(version\b[^()]*\)\s*$', '', err).strip()[:300]
            _pg_audit(ip, sql, 400, None, ms, raw)
            # CH internals (user name, host:port) stay server-side; the audit
            # log keeps the full text
            if re.search(r'Authentication failed|Code: 516|no user with such name', err):
                self._send(503, json.dumps({'error': 'playground is disabled on this server'}),
                           headers={'Cache-Control': 'no-store'})
            else:
                self._send(400, json.dumps({'error': err}),
                           headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
        except TimeoutError:
            # review-3: this branch was dead (subprocess.TimeoutExpired never
            # fires — ch_playground is urllib now); real timeouts land here
            _metric('pg_408')
            _pg_audit(ip, sql, 408, None, 25000)
            self._send(408, json.dumps({'error': 'query timed out (server-side cap 15 s)'}),
                       headers={'Cache-Control': 'no-store'})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # review-7: aborted client — the KILL QUERY answer has nowhere to go
            pass
        finally:
            _pg_stop.set()
            _pg_sem.release()

    def log_message(self, format, *args):
        # one access-log line per request (review-3 server: there was none)
        # review-7: client IP + latency — the line had neither
        try:
            lat = (time.time() - getattr(self, '_t0', time.time())) * 1000.0
            sys.stderr.write('%s %s %.1fms %s\n' % (
                _real_ip(self), self.log_date_time_string(), lat, format % args))
        except Exception:
            pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        # client resets and keep-alive idle timeouts are normal LAN noise —
        # one log line each; full tracebacks only for real bugs
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError, TimeoutError)):
            sys.stderr.write('%s %s from %s\n' % (
                time.strftime('%d/%b/%Y:%H:%M:%S %z'), type(exc).__name__,
                client_address))
        else:
            socketserver.ThreadingTCPServer.handle_error(
                self, request, client_address)


def prewarm():
    try:
        cached('force', build_force)
    except Exception as e:
        print('prewarm force warning:', e)
    try:
        get_cloud_gz()
    except Exception as e:
        print('prewarm cloud warning:', e)
    try:
        cached('notes_top', lambda: ch(NOTE_TOP_SQL))
    except Exception as e:
        print('prewarm notes warning:', e)
    try:
        cached('facets', build_facets)
    except Exception as e:
        print('prewarm facets warning:', e)
    try:
        cached('analytics', build_analytics)
    except Exception as e:
        print('prewarm analytics warning:', e)
    try:
        _gift_pool()
    except Exception as e:
        print('prewarm gift warning:', e)


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8090
    # GRAPH_BIND lets a reverse proxy setup keep the app on localhost only
    bind = os.environ.get('GRAPH_BIND', '0.0.0.0')
    # review-4 #9: pipeline token for proxied refresh callers
    _ensure_refresh_token()
    # warm the caches in the background so the first page load is instant
    threading.Thread(target=prewarm, daemon=True).start()
    srv = Server((bind, port), Handler)
    print(f'graph_server listening on {bind}:{port} (Ctrl-C to stop)', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('stopping')
