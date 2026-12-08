#!/usr/bin/env python3
"""Normalize the messy `family` column into a canonical `family_norm`.

The raw family field of the Fragrantica dump mixes real olfactory families
with marketing junk ("captivating", "limited edition", "new", "unisex", ...).
This script adds a LowCardinality `family_norm` column and fills it with:
  * the raw value when it is one of the top-30 canonical families,
  * the canonical family for case / hyphen / whitespace variants of it,
  * 'Other' for everything else (empty family stays empty).

Idempotent: the column is added once, the mutation can be re-issued.
Run after (re-)importing the base:  python3 normalize_family.py
"""
import subprocess
import sys
import time

TOP_N = 30
# marketing junk that must never become a canonical family even when frequent
JUNK = {'new', 'unknown', 'other', 'unisex'}


def client(sql):
    r = subprocess.run(['clickhouse', 'client', '--database', 'fragrantica',
                        '--format', 'TSV', '--query', sql],
                       capture_output=True, text=True, timeout=900)
    if r.returncode:
        sys.exit(f"clickhouse error: {r.stderr.strip()[:400]}")
    return r.stdout.strip()


def norm_key(s):
    return ' '.join(s.lower().replace('-', ' ').split())


def esc(s):
    return s.replace('\\', '\\\\').replace("'", "\\'")


def main():
    # 1. canonical set = top-N families by row count (junk excluded)
    rows = client("SELECT family FROM fragrances WHERE family != '' "
                  "GROUP BY family ORDER BY count() DESC LIMIT %d" % (TOP_N + len(JUNK) + 5))
    canon = [ln for ln in rows.splitlines()
             if ln and ln.lower().strip() not in JUNK][:TOP_N]
    canon_lookup = {norm_key(c): c for c in canon}
    print(f"canonical families ({len(canon)}): {', '.join(canon[:8])}, ...")

    # 2. map every distinct raw value
    vals = [ln for ln in client("SELECT DISTINCT family FROM fragrances").splitlines()]
    cases = []
    for raw in vals:
        if raw == '':
            continue  # empty family stays empty
        tgt = raw if raw in canon else canon_lookup.get(norm_key(raw), 'Other')
        cases.append((raw, tgt))
    case_sql = ('CASE ' + ' '.join("WHEN family = '%s' THEN '%s'" % (esc(c), esc(t))
                                   for c, t in cases) + " END")
    print(f"mapping {len(cases)} distinct values...")

    # 3. add the column (idempotent) + one-pass mutation
    client("ALTER TABLE fragrances ADD COLUMN IF NOT EXISTS "
           "family_norm LowCardinality(String) DEFAULT ''")
    print("issuing mutation...")
    client(f"ALTER TABLE fragrances UPDATE family_norm = {case_sql} WHERE family != ''")

    # 4. wait for the mutation to finish
    for _ in range(120):
        pending = client("SELECT count() FROM system.mutations "
                         "WHERE database = 'fragrantica' AND table = 'fragrances' "
                         "AND is_done = 0")
        if pending == '0':
            break
        time.sleep(1)
    else:
        sys.exit("mutation did not finish in 120s")

    # 5. verify
    bad = client("SELECT count() FROM fragrances WHERE family != '' AND family_norm = ''")
    other = client("SELECT countIf(family_norm = 'Other') FROM fragrances")
    distinct = client("SELECT uniqExact(family_norm) FROM fragrances")
    print(f"verify: unmapped={bad} (want 0) | Other={other} | distinct family_norm={distinct}")
    top = client("SELECT family_norm, count() c FROM fragrances "
                 "WHERE family_norm != '' GROUP BY family_norm ORDER BY c DESC LIMIT 8")
    print("top:", ' | '.join(top.splitlines()))
    if bad != '0':
        sys.exit("FAILED: some rows unmapped")
    print("OK")


if __name__ == '__main__':
    main()