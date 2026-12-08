#!/usr/bin/env python3
"""Live graph server: serves the Fragrantica hybrid graph and proxies ClickHouse.

The browser cannot talk to ClickHouse directly (CORS + exposing :8123 would let
anyone run arbitrary queries), so this thin server sits in front and returns JSON:

  GET /              graph HTML. The force-graph payload (top-500 per direction +
                     "smells like" edges) is queried from ClickHouse and embedded
                     into base-graph-template.html (__DATA__), cached for TTL s.
  GET /api/cloud     all 140k perfumes as compact columnar JSON (gzip) — nodes
                     plus "smells like" edges (votes>=2) for the LOD graph view;
                     cached for TTL s.
  GET /api/notes     top perfume notes by popularity (sidebar chip suggestions).
  GET /api/note_filter?q=...
                     ids of perfumes whose notes match ALL query tokens
                     (case-insensitive substring over top/middle/base/flat notes);
                     gzip, small bounded cache.
  GET /api/snapshot  {"built": "YYYY-MM-DD"}
  GET /api/refresh   clears the in-memory cache (next request recomputes).

Run:  python3 graph_server.py [port]     (default 8090, binds 0.0.0.0)
"""
import http.server
import socketserver
import json
import gzip
import subprocess
import time
import sys
import os
import threading
import urllib.parse
import re

BASE = os.path.dirname(os.path.abspath(__file__))
TPL = os.path.join(BASE, 'base-graph-template.html')
TTL = 300  # seconds; ClickHouse data is a daily snapshot, so this is plenty

# direction / gender are stored canonically (RU direction labels, EN gender);
# the cloud payload ships them as small integer indices to keep the JSON compact.
DIR_ORDER = ['восточный', 'цветочный', 'фужерный', 'древесный', 'гурманский',
             'кожаный', 'шипр', 'свежий', 'другое']
DIR_IDX = {d: i for i, d in enumerate(DIR_ORDER)}
GENDER_IDX = {'female': 0, 'male': 1, 'unisex': 2}


def ch(sql):
    r = subprocess.run(
        ['clickhouse', 'client', '--database', 'fragrantica',
         '--format', 'JSONEachRow', '--query', sql],
        capture_output=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError('CH error: ' + r.stderr.decode('utf-8', 'replace')[:1500])
    out = r.stdout.decode('utf-8', 'replace')   # never split a multi-byte char in descr
    return [json.loads(l) for l in out.splitlines() if l.strip()]


# ---- force-graph queries (mirror build_base_graph.py; SNAP_SQL uses DateTime) ----
TOP_COLS = """id, brand, name, ifNull(year,0) year, gender, direction dir, family, url,
       arrayStringConcat(perfumers, '; ') perfumers,
       arrayStringConcat(top_notes, ', ') top,
       arrayStringConcat(middle_notes, ', ') mid,
       arrayStringConcat(base_notes, ', ') base,
       arrayStringConcat(flat_notes, ', ') flat,
       arrayStringConcat(accords, ', ') acc,
       rating_avg rating, ifNull(rating_votes,0) rvotes,
       ifNull(have,0) have, ifNull(had,0) had, ifNull(want,0) want,
       ifNull(have,0)+ifNull(had,0)+ifNull(want,0) votes,
       substringUTF8(description,1,220) descr"""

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
SELECT s.id, s.similar_id, s.up_votes + s.down_votes AS v
FROM fragrance_similar s
WHERE s.id IN ({TOP_IDS_SQL}) AND s.similar_id IN ({TOP_IDS_SQL})
  AND s.up_votes + s.down_votes >= 2
"""

SNAP_SQL = "SELECT formatDateTime(max(scraped_at), '%Y-%m-%d') d FROM fragrances"

CLOUD_SEL = """
SELECT id, brand, name, ifNull(year,0) year, gender, direction dir,
       ifNull(rating_avg,0) rating,
       ifNull(have,0)+ifNull(had,0)+ifNull(want,0) votes
FROM fragrances
"""

# undirected "smells like" edges across the full 140k base (votes >= 2),
# deduplicated to the strongest vote count per pair — powers LOD edge drawing.
EDGE_ALL_SQL = """
SELECT least(id, similar_id) AS a, greatest(id, similar_id) AS b,
       max(up_votes + down_votes) AS v
FROM fragrance_similar
WHERE up_votes + down_votes >= 2
GROUP BY a, b
"""

# ---- note filtering ----
# top/middle/base(+flat) notes are Array(String); a perfume matches when EVERY
# query token occurs (case-insensitive substring) in at least one of its notes.
# Tokens go in as unhex('<hex>') literals — no quoting, no injection surface.
_NOTE_ARR = "arrayConcat(top_notes, middle_notes, base_notes, flat_notes)"

NOTE_TOP_SQL = f"""
SELECT note, count() AS c
FROM (SELECT {_NOTE_ARR} AS ns FROM fragrances)
ARRAY JOIN ns AS note
WHERE note != ''
GROUP BY note
ORDER BY c DESC
LIMIT 24
"""

NOTE_ALL_SQL = f"""
SELECT note, count() AS c
FROM (SELECT {_NOTE_ARR} AS ns FROM fragrances)
ARRAY JOIN ns AS note
WHERE note != ''
GROUP BY note
ORDER BY c DESC
LIMIT 5000
"""


def build_note_filter(q):
    tokens = [t[:32] for t in re.split(r'[,\s]+', q.strip()) if t][:6]
    if not tokens:
        return {'ids': [], 'total': 0, 'maxId': 0}
    where = note_match_sql(q)
    rows = ch(f"SELECT id FROM fragrances WHERE {where}")
    ids = [r['id'] for r in rows]
    return {'ids': ids, 'total': len(ids), 'maxId': max(ids) if ids else 0}


DYN_MAX = 1500   # above this the force graph stays on the static top-500 subset


def note_match_sql(q):
    tokens = [t[:32] for t in re.split(r'[,\s]+', q.strip()) if t][:6]
    if not tokens:
        return None
    cond = ' OR '.join("positionCaseInsensitive(x, unhex('%s')) > 0"
                       % t.encode('utf-8').hex() for t in tokens)
    return f"arrayExists(x -> {cond}, {_NOTE_ARR})"


def build_note_perfumes(q):
    """Force-format payload (nodes/edges/urls) for note matches, top DYN_MAX by votes."""
    where = note_match_sql(q)
    if not where:
        return {'nodes': [], 'edges': [], 'urls': {}, 'total': 0, 'capped': False}
    total = ch(f"SELECT count() AS c FROM fragrances WHERE {where}")[0]['c']
    ids = [r['id'] for r in ch(
        f"SELECT id FROM fragrances WHERE {where}"
        f" ORDER BY ifNull(have,0)+ifNull(had,0)+ifNull(want,0) DESC, id LIMIT {DYN_MAX}")]
    if not ids:
        return {'nodes': [], 'edges': [], 'urls': {}, 'total': total, 'capped': total > DYN_MAX}
    idlist = ','.join(str(i) for i in ids)
    pos = {pid: k for k, pid in enumerate(ids)}
    nodes, urls = [], {}
    for r in ch(f"SELECT {TOP_COLS} FROM fragrances WHERE id IN ({idlist})"):
        urls[str(r['id'])] = r['url']
        nodes.append([r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
                      r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
                      r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
                      r['votes'], r['descr']])
    best = {}
    for e in ch(f"SELECT id, similar_id, up_votes + down_votes AS v FROM fragrance_similar"
                f" WHERE id IN ({idlist}) AND similar_id IN ({idlist})"
                f" AND up_votes + down_votes >= 2"):
        a, b = pos.get(e['id']), pos.get(e['similar_id'])
        if a is None or b is None or a == b:
            continue
        key = (min(a, b), max(a, b))
        if e['v'] > best.get(key, 0):
            best[key] = e['v']
    return {'nodes': nodes, 'edges': [[a, b, v] for (a, b), v in best.items()],
            'urls': urls, 'total': total, 'capped': total > DYN_MAX}


def build_force():
    """Return the force-graph payload {nodes, edges, urls, built}."""
    rows = ch(TOP_SEL)
    erows = ch(EDGE_SQL)
    snap = ch(SNAP_SQL)[0]['d']
    idx, nodes, urls = {}, [], {}
    for r in rows:
        idx[r['id']] = len(nodes)
        nodes.append([r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
                      r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
                      r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
                      r['votes'], r['descr']])
        urls[str(r['id'])] = r['url']
    best = {}
    for e in erows:
        a, b = idx.get(e['id']), idx.get(e['similar_id'])
        if a is None or b is None or a == b:
            continue
        key = (min(a, b), max(a, b))
        if e['v'] > best.get(key, 0):
            best[key] = e['v']
    per_node = {}
    for (a, b), v in best.items():
        for x, y in ((a, b), (b, a)):
            per_node.setdefault(x, []).append((v, y))
    edges, seen = [], set()
    for x in per_node:
        for v, y in sorted(per_node[x], reverse=True)[:8]:
            key = (min(x, y), max(x, y))
            if key in seen:
                continue
            seen.add(key)
            edges.append([x, y, v])
    return {'nodes': nodes, 'edges': edges, 'urls': urls, 'built': snap}


def build_cloud():
    """Return the 140k cloud as compact columnar JSON (dict)."""
    rows = ch(CLOUD_SEL)
    ids, names, brands, years, dirs, genders, ratings, votes = [], [], [], [], [], [], [], []
    for r in rows:
        ids.append(r['id'])
        names.append(r['name'])
        brands.append(r['brand'])
        years.append(r['year'])
        dirs.append(DIR_IDX.get(r['dir'], 8))
        genders.append(GENDER_IDX.get(r['gender'], 2))
        ratings.append(round(r['rating'], 1))
        votes.append(r['votes'])
    pos = {pid: i for i, pid in enumerate(ids)}
    ea, eb, ev = [], [], []
    for e in ch(EDGE_ALL_SQL):
        ai, bi = pos.get(e['a']), pos.get(e['b'])
        if ai is None or bi is None or ai == bi:
            continue
        ea.append(ai); eb.append(bi); ev.append(e['v'])
    return {'n': len(ids), 'ids': ids, 'names': names, 'brands': brands,
            'years': years, 'dirs': dirs, 'genders': genders,
            'ratings': ratings, 'votes': votes,
            'ea': ea, 'eb': eb, 'ev': ev}


# ---- in-memory cache (key -> (timestamp, value)) ----
_cache = {}
_cache_lock = threading.Lock()


def cached(key, fn):
    now = time.time()
    with _cache_lock:
        e = _cache.get(key)
        if e and now - e[0] < TTL:
            return e[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
    return val


def get_force_html():
    tpl = open(TPL, encoding='utf-8').read()
    payload = cached('force', build_force)
    return tpl.replace('__DATA__', json.dumps(payload, ensure_ascii=False,
                                               separators=(',', ':'))).encode('utf-8')


def get_cloud_gz():
    def _build():
        return gzip.compress(json.dumps(build_cloud(), ensure_ascii=False,
                                         separators=(',', ':')).encode('utf-8'), 6)
    return cached('cloud_gz', _build)


# user-typed note queries -> unbounded keys, so keep a small bounded gzip cache
_note_cache = {}


def get_note_filter_gz(q):
    key = q.lower()
    now = time.time()
    with _cache_lock:
        e = _note_cache.get(key)
        if e and now - e[0] < TTL:
            return e[1]
    body = gzip.compress(json.dumps(build_note_filter(q),
                                    separators=(',', ':')).encode('utf-8'), 6)
    with _cache_lock:
        while len(_note_cache) >= 32:
            _note_cache.pop(min(_note_cache, key=lambda kk: _note_cache[kk][0]))
        _note_cache[key] = (now, body)
    return body


def get_note_perfumes_gz(q):
    key = 'p:' + q.lower()
    now = time.time()
    with _cache_lock:
        e = _note_cache.get(key)
        if e and now - e[0] < TTL:
            return e[1]
    body = gzip.compress(json.dumps(build_note_perfumes(q),
                                    separators=(',', ':')).encode('utf-8'), 6)
    with _cache_lock:
        while len(_note_cache) >= 32:
            _note_cache.pop(min(_note_cache, key=lambda kk: _note_cache[kk][0]))
        _note_cache[key] = (now, body)
    return body


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='application/json', gzipped=False):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        if gzipped:
            self.send_header('Content-Encoding', 'gzip')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ('/', '/index.html', '/base-graph.html'):
                self._send(200, get_force_html(), 'text/html; charset=utf-8')
            elif path == '/api/cloud':
                self._send(200, get_cloud_gz(), gzipped=True)
            elif path == '/api/notes':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                all_notes = (qs.get('all') or ['0'])[0] == '1'
                sql = NOTE_ALL_SQL if all_notes else NOTE_TOP_SQL
                self._send(200, json.dumps(cached('notes_all' if all_notes else 'notes_top',
                                                  lambda s=sql: ch(s))))
            elif path == '/api/note_filter':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                q = (qs.get('q') or [''])[0][:200]
                self._send(200, get_note_filter_gz(q), gzipped=True)
            elif path == '/api/note_perfumes':
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                q = (qs.get('q') or [''])[0][:200]
                self._send(200, get_note_perfumes_gz(q), gzipped=True)
            elif path == '/api/snapshot':
                snap = cached('snap', lambda: ch(SNAP_SQL)[0]['d'])
                self._send(200, json.dumps({'built': snap}))
            elif path == '/api/refresh':
                with _cache_lock:
                    _cache.clear()
                self._send(200, json.dumps({'ok': True}))
            else:
                self._send(404, json.dumps({'error': 'not found'}))
        except BrokenPipeError:
            pass
        except Exception as e:  # surface errors to the client instead of hanging
            try:
                self._send(500, json.dumps({'error': str(e)[:500]}))
            except Exception:
                pass

    def log_message(self, *a):
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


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


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8090
    # warm the caches in the background so the first page load is instant
    threading.Thread(target=prewarm, daemon=True).start()
    srv = Server(('0.0.0.0', port), Handler)
    print(f'graph_server listening on 0.0.0.0:{port} (Ctrl-C to stop)', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('stopping')
