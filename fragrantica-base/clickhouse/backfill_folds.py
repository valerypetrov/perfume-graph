#!/usr/bin/env python3
"""review-5 :65 — import-time fold normalisation.

brand_fold / name_fold / notes_fold mirror the query-time accent folding
(_fold_sql) so /api/search, /api/lookup and /api/suggest match precomputed
keys instead of running the nested replaceRegexpAll chain per row (cold
search measured 1.0-2.5 s on this LAN). Idempotent: only empty rows are
backfilled, so a rerun after a partial fill finishes the job.

Usage: backfill_folds.py [local]   (default: clickhouse server on :9000)
"""
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from graph_server import _fold_sql, _NOTE_ARR

COLS = [('brand_fold', "String DEFAULT ''"),
        ('name_fold', "String DEFAULT ''"),
        ('notes_fold', 'Array(String) DEFAULT []')]

UPDATES = [
    "ALTER TABLE fragrances UPDATE brand_fold = %s"
    " WHERE brand_fold = '' AND brand != '' SETTINGS mutations_sync = 1" % _fold_sql('brand'),
    "ALTER TABLE fragrances UPDATE name_fold = %s"
    " WHERE name_fold = '' AND name != '' SETTINGS mutations_sync = 1" % _fold_sql('name'),
    "ALTER TABLE fragrances UPDATE notes_fold = arrayMap(x -> %s, %s)"
    " WHERE length(notes_fold) = 0 AND length(%s) > 0 SETTINGS mutations_sync = 1"
    % (_fold_sql('x'), _NOTE_ARR, _NOTE_ARR),
]


def main():
    local = len(sys.argv) > 1 and sys.argv[1] == 'local'
    c = (['clickhouse-local', '--path', os.path.join(BASE, 'ch_data')] if local
         else ['clickhouse', 'client', '--database', 'fragrantica'])
    for name, ddl in COLS:
        subprocess.run(c + ['--query',
                            'ALTER TABLE fragrances ADD COLUMN IF NOT EXISTS %s %s'
                            % (name, ddl)], check=True)
        print('backfill: column %s ready' % name)
    for q in UPDATES:
        subprocess.run(c + ['--query', q], check=True)
        print('backfill: mutation done')
    print('backfill: done')


if __name__ == '__main__':
    main()