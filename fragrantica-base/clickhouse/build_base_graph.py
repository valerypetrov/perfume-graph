#!/usr/bin/env python3
"""ClickHouse (fragrantica) -> self-contained base-graph.html.

Pulls the top-500 perfumes by community votes in each of the 9 directions,
plus "smells like" edges (votes >= 2, top-8 per perfume) and co-occurrence
edge layers for the Accords / Notes graph spaces (IDF-weighted, top-6 per
perfume), deposits them into
base-graph-template.html (the __DATA__ placeholder), writes
clickhouse/base-graph.html and a copy into perfume-graph-dist/.
"""
import json, os, subprocess, shutil
from collections import Counter

BASE = os.path.dirname(os.path.abspath(__file__))
DIST = os.environ.get('PERFUME_DIST', os.path.join(os.path.dirname(BASE), '..', 'perfume-graph-dist'))
TPL = os.path.join(BASE, 'base-graph-template.html')
OUT = os.path.join(BASE, 'base-graph.html')

def ch(sql):
    r = subprocess.run(
        ['clickhouse', 'client', '--database', 'fragrantica', '--format', 'JSONEachRow', '--query', sql],
        capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError('CH error: ' + r.stderr[:1500])
    return [json.loads(l) for l in r.stdout.splitlines() if l.strip()]

TOP_SEL = """
SELECT id, brand, name, ifNull(year,0) year, gender, direction dir, family_norm AS family, url,
       arrayStringConcat(perfumers, '; ') perfumers,
       arrayStringConcat(top_notes, ', ') top,
       arrayStringConcat(middle_notes, ', ') mid,
       arrayStringConcat(base_notes, ', ') base,
       arrayStringConcat(flat_notes, ', ') flat,
       arrayStringConcat(accords, ', ') acc,
       rating_avg rating, ifNull(rating_votes,0) rvotes,
       ifNull(have,0) have, ifNull(had,0) had, ifNull(want,0) want,
       ifNull(have,0)+ifNull(had,0)+ifNull(want,0) votes,
       substringUTF8(description,1,220) descr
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


def _wilson(up, down):
    """Wilson lower bound of up/(up+down) at z=1.96 — ranks 'smells like'
    edges by confident agreement (review P1; mirrors graph_server.py)."""
    import math
    n = up + down
    if n <= 0:
        return 0.0
    p = up / n
    z = 1.96
    return max(0.0, (p + z * z / (2 * n)
                     - z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n))
                    / (1 + z * z / n))

SPACE_SQL = f"""
SELECT id, accords, arrayConcat(top_notes, middle_notes, base_notes, flat_notes) AS notes
FROM fragrances WHERE id IN ({TOP_IDS_SQL})
"""

SNAP_SQL = "SELECT formatDateTime(max(scraped_at), '%Y-%m-%d') d FROM fragrances"

# Top-24 dominant accords corpus-wide — shared with graph_server.py so the
# cloud payload's index-based accord colors match the static palette exactly.
ACCORD_TOP_SQL = """
SELECT arrayElement(accords,1) AS a, count() AS c
FROM fragrances WHERE length(accords) > 0
GROUP BY a ORDER BY c DESC, a ASC LIMIT 24
"""

def cooc_edges(id2idx, rows, field, topk=6):
    """Undirected co-occurrence edges among the selected nodes: per perfume the
    top-k neighbours by IDF-weighted shared-element count (rare elements weigh
    more). Deterministic: final sort by (-score, a, b)."""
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


def main():
    print('extracting nodes...')
    rows = ch(TOP_SEL)
    print('nodes:', len(rows))
    print('extracting edges...')
    erows = ch(EDGE_SQL)
    print('raw edges:', len(erows))
    snap = ch(SNAP_SQL)[0]['d']

    idx = {}
    nodes = []
    urls = {}
    for r in rows:
        i = len(nodes)
        idx[r['id']] = i
        nodes.append([r['id'], r['brand'], r['name'], r['year'], r['gender'], r['dir'],
                      r['family'], r['perfumers'], r['top'], r['mid'], r['base'], r['flat'],
                      r['acc'], r['rating'], r['rvotes'], r['have'], r['had'], r['want'],
                      r['votes'], r['descr']])
        urls[str(r['id'])] = r['url']

    # dedupe undirected pairs with the UNIFIED direction rule
    # P2 #5): (up, -down, -id) — must match graph_server._edge_rank and
    # EDGE_ALL_SQL, or the pack and the live server disagree on direction
    best = {}
    for e in erows:
        a, b = idx.get(e['id']), idx.get(e['similar_id'])
        if a is None or b is None or a == b:
            continue
        key = (min(a, b), max(a, b))
        cur = best.get(key)
        rank = (e['up'], -e['down'], -e['id'])
        if cur is None or rank > (cur[0], -cur[1], -cur[2]):
            best[key] = (e['up'], e['down'], e['id'])
    # top-8 per node by votes
    per_node = {}
    for (a, b), (up, down, _i) in best.items():
        for x, y in ((a, b), (b, a)):
            lst = per_node.setdefault(x, [])
            lst.append((up, down, y))
    edges = []
    seen = set()
    for x in per_node:
        for up, down, y in sorted(per_node[x], key=lambda t: (-_wilson(t[0], t[1]), t[2]))[:8]:
            key = (min(x, y), max(x, y))
            if key in seen:
                continue
            seen.add(key)
            edges.append([x, y, up, down])

    print('extracting space edges (accords/notes)...')
    srows = ch(SPACE_SQL)
    edges_acc = cooc_edges(idx, srows, 'accords')
    edges_note = cooc_edges(idx, srows, 'notes')
    print('acc edges:', len(edges_acc), '| note edges:', len(edges_note))

    accord_order = [r['a'] for r in ch(ACCORD_TOP_SQL)]
    # scent-family badges (offline build_families.py); missing table -> no badges
    fams = {}
    try:
        idlist = ','.join(str(r['id']) for r in rows)
        sizes = {r['family']: r['n'] for r in ch(
            f"SELECT sf.family, count() AS n FROM scent_families sf"
            # Count-consistency: INNER JOIN so an orphan perfume_id cannot
            # inflate the badge count — mirrors the live build_force / /api/families join
            f" INNER JOIN (SELECT id FROM fragrances) fr ON sf.perfume_id = fr.id"
            f" WHERE sf.family IN (SELECT family FROM scent_families WHERE perfume_id IN ({idlist}))"
            " GROUP BY sf.family")}
        for r in ch(f"SELECT perfume_id, family FROM scent_families WHERE perfume_id IN ({idlist})"):
            fams[str(r['perfume_id'])] = [r['family'], sizes.get(r['family'], 1)]
    except Exception as e:
        print('scent_families unavailable (run build_families.py):', e)
    payload = {'nodes': nodes, 'edges': edges, 'edgesAcc': edges_acc,
               'edgesNote': edges_note, 'urls': urls, 'built': snap,
               'accordOrder': accord_order, 'fams': fams}
    tpl = open(TPL).read()
    # inline the shared shell so the artifact stays self-contained (offline-openable)
    _sh = os.path.join(BASE, 'shared')
    tpl = tpl.replace('<link rel="stylesheet" href="/shared/pg.css">',
                      '<style>' + open(os.path.join(_sh, 'pg.css'), encoding='utf-8').read() + '</style>')
    tpl = tpl.replace('<script src="/shared/pg.js"></script>',
                      '<script>' + open(os.path.join(_sh, 'pg.js'), encoding='utf-8').read() + '</script>')
    assert '__DATA__' in tpl
    # `\/` keeps any literal "</script" in scraped text from breaking out of the tag
    html = tpl.replace('__DATA__', json.dumps(payload, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/').replace('<!--', '<\\!--'))
    open(OUT, 'w').write(html)
    os.makedirs(DIST, exist_ok=True)
    shutil.copy(OUT, os.path.join(DIST, 'base-graph.html'))

    dc = Counter(r['dir'] for r in rows)
    top5 = sorted(rows, key=lambda r: -r['votes'])[:5]
    print(f'OK: {len(nodes)} nodes, {len(edges)} sim + {len(edges_acc)} acc + {len(edges_note)} note edges, snapshot {snap}')
    print('per direction:', dict(dc.most_common()))
    print('top-5 by votes:', [(r['brand'], r['name'], r['votes']) for r in top5])
    print(f'html size: {len(html)//1024} KB')

if __name__ == '__main__':
    main()