#!/usr/bin/env python3
"""Stream download/perfumes.jsonl -> perfume_opinions (ai_summary pros/cons).

The raw dump carries an ai_summary per perfume: standardized "what people say"
phrases with up/down votes. ~35% of perfumes have them. Idempotent: the table
is truncated first, so re-running never duplicates (MergeTree has no dedup).

Usage: python3 import_opinions.py [path/to/perfumes.jsonl]
"""
import json, os, subprocess, sys, time

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(BASE, '..', 'download', 'perfumes.jsonl')
BATCH = 20000
CH = ['clickhouse', 'client', '--database', 'fragrantica']


def main():
    if not os.path.exists(SRC):
        sys.exit(f'source not found: {SRC}')
    r = subprocess.run(CH + ['--query', 'TRUNCATE TABLE IF EXISTS perfume_opinions'],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        sys.exit('TRUNCATE failed: ' + r.stderr[:300])
    proc = subprocess.Popen(CH + ['--query', 'INSERT INTO perfume_opinions FORMAT JSONEachRow'],
                            stdin=subprocess.PIPE, text=True)
    t0 = time.time()
    n_perf = n_rows = n_skip = 0
    buf = []

    def flush():
        nonlocal n_rows
        if not buf:
            return
        proc.stdin.write(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in buf))
        n_rows += len(buf)
        buf.clear()
        print(f'  ... {n_rows} rows, {n_perf} perfumes, {time.time()-t0:.0f}s', flush=True)

    with open(SRC, encoding='utf-8') as f:
        for line in f:
            try:
                d = json.loads(line)
            except Exception:
                n_skip += 1
                continue
            pid = d.get('id')
            ai = d.get('ai_summary')
            if not pid or not isinstance(ai, dict):
                continue
            rows = []
            for kind in ('pros', 'cons'):
                items = ai.get(kind)
                if not isinstance(items, list):
                    continue
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    text = (it.get('text') or '').strip()
                    if not text:
                        continue
                    rows.append({'perfume_id': int(pid), 'kind': kind, 'text': text[:300],
                                 'up_votes': int(it.get('up_votes') or 0),
                                 'down_votes': int(it.get('down_votes') or 0)})
            if rows:
                n_perf += 1
                buf.extend(rows)
            if len(buf) >= BATCH:
                flush()
    flush()
    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        sys.exit(f'INSERT failed rc={rc}')
    v = subprocess.run(CH + ['--format', 'TSV', '--query',
        "SELECT count(), uniqExact(perfume_id), countIf(kind='pros'), countIf(kind='cons') FROM perfume_opinions"],
        capture_output=True, text=True, timeout=120)
    print(f'DONE in {time.time()-t0:.0f}s | perfumes with opinions: {n_perf} | bad lines: {n_skip}')
    print('verify (rows, perfumes, pros, cons):', v.stdout.strip())
    _refresh_server()


def _refresh_server():
    """Best-effort: drop the graph server's aggregate caches so the fresh data
    shows up without a manual /api/refresh (server not running -> no-op)."""
    try:
        import urllib.request
        urllib.request.urlopen('http://127.0.0.1:8090/api/refresh', timeout=5).read()
    except Exception:
        pass


if __name__ == '__main__':
    main()