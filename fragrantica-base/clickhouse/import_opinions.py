#!/usr/bin/env python3
"""Stream download/perfumes.jsonl -> perfume_opinions (ai_summary pros/cons).

The raw dump carries an ai_summary per perfume: standardized "what people say"
phrases with up/down votes. ~35% of perfumes have them. Idempotent: rows are
built into perfume_opinions_new and EXCHANGE'd in (review-4 pipeline: the old
TRUNCATE+INSERT left the live table empty for the whole stream duration, and
a crash mid-way lost all opinions — build_families uses the same pattern).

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
    has = subprocess.run(CH + ['--query', 'EXISTS TABLE perfume_opinions'],
                         capture_output=True, text=True, timeout=60)
    fresh = has.stdout.strip() == '1'
    if fresh:
        # review-4 pipeline: build into _new and EXCHANGE — the live table
        # keeps serving the old rows until the swap is atomic
        for q in ('CREATE TABLE IF NOT EXISTS perfume_opinions_new AS perfume_opinions',
                  'TRUNCATE TABLE IF EXISTS perfume_opinions_new'):
            r = subprocess.run(CH + ['--query', q],
                               capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                sys.exit('prepare _new failed: ' + r.stderr[:300])
        target = 'perfume_opinions_new'
    else:
        target = 'perfume_opinions'
    proc = subprocess.Popen(CH + ['--query', f'INSERT INTO {target} FORMAT JSONEachRow'],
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
    if fresh:
        # review-7: a truncated source used to EXCHANGE an empty opinions
        # table over the live one — sanity-check the new rows first
        new_n = _count('perfume_opinions_new')
        old_n = _count('perfume_opinions')
        if new_n == 0 or (old_n and new_n < old_n // 2 and '--force' not in sys.argv):
            subprocess.run(CH + ['--query', 'TRUNCATE TABLE IF EXISTS perfume_opinions_new'],
                           capture_output=True, text=True, timeout=120)
            sys.exit(f'refusing to EXCHANGE: {new_n} new rows vs {old_n} live '
                     f'(source truncated? pass --force to override)')
        r = subprocess.run(CH + ['--query',
            'EXCHANGE TABLES perfume_opinions AND perfume_opinions_new'],
            capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            sys.exit('EXCHANGE failed: ' + r.stderr[:300])
        # _new now holds the displaced old table; empty it for the next run
        subprocess.run(CH + ['--query', 'TRUNCATE TABLE IF EXISTS perfume_opinions_new'],
                       capture_output=True, text=True, timeout=120)
    v = subprocess.run(CH + ['--format', 'TSV', '--query',
        "SELECT count(), uniqExact(perfume_id), countIf(kind='pros'), countIf(kind='cons') FROM perfume_opinions"],
        capture_output=True, text=True, timeout=120)
    print(f'DONE in {time.time()-t0:.0f}s | perfumes with opinions: {n_perf} | bad lines: {n_skip}')
    print('verify (rows, perfumes, pros, cons):', v.stdout.strip())
    # review-7: import.sh refreshes ONCE at the END of the full pipeline
    # (after the pack publishes); refreshing here exposed partially-built
    # state (opinions in, families not yet) mid-pipeline
    if os.environ.get('PG_PIPELINE') != '1':
        _refresh_server()


def _count(table):
    r = subprocess.run(CH + ['--format', 'TSV', '--query', f'SELECT count() FROM {table}'],
                       capture_output=True, text=True, timeout=120)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def _refresh_server():
    """Best-effort: drop the graph server's aggregate caches so the fresh data
    shows up without a manual /api/refresh (server not running -> no-op)."""
    try:
        import urllib.request
        # review-4 #9: POST with the pipeline token (loopback passes without)
        tok = ''
        try:
            with open(os.path.expanduser('~/.perfume-graph/refresh.token')) as f:
                tok = f.read().strip()
        except OSError:
            pass
        req = urllib.request.Request('http://127.0.0.1:8090/api/refresh',
                                     data=b'', method='POST',
                                     headers={'X-Refresh-Token': tok})
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


if __name__ == '__main__':
    main()