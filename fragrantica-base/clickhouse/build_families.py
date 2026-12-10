#!/usr/bin/env python3
"""Community detection over up-voted 'reminds' edges -> scent_families table.

Weighted label propagation, deterministic: every perfume starts with its own
label; each sweep a node adopts the strongest neighbour label (weight =
up_votes, ties -> smallest label id) until nothing changes or MAX_ITERS.
Communities smaller than MIN_SIZE stay unassigned. Each community is named
after its most-voted member (have+had+want votes): "<Name> family"; a second
community wanting the same name gets the "<Brand> <Name> family" form.

Run manually after a scrape load (offline, minutes):  python3 build_families.py
The table is rebuilt with TRUNCATE+INSERT, so the script is idempotent.
"""
import json
import os
import subprocess
import sys
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
MIN_SIZE = 3
MAX_ITERS = 25

def ch(sql, timeout=1800):
    r = subprocess.run(
        ['clickhouse', 'client', '--database', 'fragrantica', '--format', 'JSONEachRow', '--query', sql],
        capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError('CH error: ' + r.stderr[:1500])
    return [json.loads(l) for l in r.stdout.splitlines() if l.strip()]

def main():
    print('loading votes ...')
    votes = {}
    names = {}
    for r in ch("SELECT id, brand, name, ifNull(have,0)+ifNull(had,0)+ifNull(want,0) AS v FROM fragrances"):
        votes[r['id']] = r['v']
        names[r['id']] = (r['brand'] or '', r['name'] or '')
    print('loading up-voted reminds edges ...')
    edges = ch("SELECT id, similar_id, up_votes AS up FROM fragrance_similar"
               " WHERE kind = 'reminds' AND up_votes >= 1 ORDER BY id, similar_id")
    # node list: sorted ids -> stable indices
    ids = sorted({e['id'] for e in edges} | {e['similar_id'] for e in edges})
    n = len(ids)
    pos = {pid: i for i, pid in enumerate(ids)}
    # flat adjacency (CSR-style) for fast sweeps
    deg = [0] * n
    for e in edges:
        deg[pos[e['id']]] += 1
        deg[pos[e['similar_id']]] += 1
    start = [0] * (n + 1)
    for i in range(n):
        start[i + 1] = start[i] + deg[i]
    nbr = [0] * start[n]
    wt = [0] * start[n]
    cur = start[:n]
    for e in edges:
        a, b, w = pos[e['id']], pos[e['similar_id']], e['up']
        nbr[cur[a]] = b; wt[cur[a]] = w; cur[a] += 1
        nbr[cur[b]] = a; wt[cur[b]] = w; cur[b] += 1
    print(f'graph: {n} nodes, {len(edges)} edges; label propagation ...')
    labels = list(range(n))
    for it in range(1, MAX_ITERS + 1):
        changed = 0
        for i in range(n):
            s, t = start[i], start[i + 1]
            if s == t:
                continue
            best_lab = labels[i]
            best_w = -1
            for j in range(s, t):
                lab = labels[nbr[j]]
                w = wt[j]
                if w > best_w or (w == best_w and lab < best_lab):
                    best_w = w
                    best_lab = lab
            if best_lab != labels[i]:
                labels[i] = best_lab
                changed += 1
        print(f'  sweep {it}: {changed} nodes changed')
        if not changed:
            break
    # communities -> names
    groups = defaultdict(list)
    for i, lab in enumerate(labels):
        groups[lab].append(i)
    communities = []
    for lab, members in groups.items():
        if len(members) < MIN_SIZE:
            continue
        top = max(members, key=lambda i: (votes.get(ids[i], 0), -ids[i]))
        communities.append((ids[top], members))
    communities.sort(key=lambda c: c[0])          # deterministic naming order
    used = set()
    rows = []
    for top_id, members in communities:
        brand, name = names.get(top_id, ('', ''))
        label = f'{name} family' if name else f'{brand} family'
        if label in used:
            label = f'{brand} {name} family' if name else f'{brand} family #{top_id}'
        used.add(label)
        for i in members:
            rows.append({'perfume_id': ids[i], 'family': label})
    print(f'communities: {len(communities)}, assigned perfumes: {len(rows)}')
    sizes = defaultdict(int)
    for r in rows:
        sizes[r['family']] += 1
    print('largest:', sorted(sizes.items(), key=lambda kv: -kv[1])[:8])
    ch("CREATE TABLE IF NOT EXISTS scent_families (perfume_id UInt64, family String)"
       " ENGINE = MergeTree ORDER BY perfume_id")
    ch("TRUNCATE TABLE IF EXISTS scent_families")
    ins = subprocess.run(
        ['clickhouse', 'client', '--database', 'fragrantica',
         '--query', 'INSERT INTO scent_families FORMAT JSONEachRow'],
        input=''.join(json.dumps(r) + '\n' for r in rows),
        capture_output=True, text=True, timeout=900)
    if ins.returncode != 0:
        raise RuntimeError('insert failed: ' + ins.stderr[:1500])
    print('OK: scent_families populated,', len(rows), 'rows')
    # spot checks used during review-2 feature work
    for pid in (62615, 75805, 100073):
        r = ch(f"SELECT family FROM scent_families WHERE perfume_id = {pid}")
        print(f'  id {pid} ({names.get(pid, ("", ""))[1]}): {r[0]["family"] if r else "-"}')

if __name__ == '__main__':
    sys.exit(main())