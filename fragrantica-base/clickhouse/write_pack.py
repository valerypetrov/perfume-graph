#!/usr/bin/env python3
"""Review-3 feature 10: snapshot-time static pack.

Writes the graph page's DATA payload and the cloud blob to immutable
per-snapshot files under pack/ (cloud-<snap>.bin.gz, force-<snap>.json.gz,
manifest.json). The graph server serves them with `immutable` cache headers
when the pack matches the live snapshot — a restart then never re-queries
ClickHouse for the two heaviest blobs, and browsers keep them forever.

Same-day reruns are safe: a file is rewritten only when its content hash
changed. Older snapshots' files are pruned (latest 3 kept). Run from
import.sh after capture_snapshot.sql, with ClickHouse up.
"""
import glob
import gzip
import hashlib
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PACK = os.path.join(BASE, 'pack')
KEEP = 3   # snapshots whose pack files stay on disk


def write_if_changed(path, raw):
    """Atomic write; returns (changed, sha256). Skips identical content."""
    digest = hashlib.sha256(raw).hexdigest()
    if os.path.exists(path):
        with open(path, 'rb') as f:
            if hashlib.sha256(f.read()).hexdigest() == digest:
                return False, digest
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(raw)
    os.replace(tmp, path)
    return True, digest


def prune(current):
    """Keep the newest KEEP snapshots' pack files; drop the rest."""
    snaps = sorted({os.path.basename(p).split('-', 1)[1].rsplit('.', 2)[0]
                    for p in glob.glob(os.path.join(PACK, '*.gz'))}, reverse=True)
    for s in snaps[KEEP:]:
        for p in glob.glob(os.path.join(PACK, '*-' + s + '.*')):
            os.remove(p)
            print('pack: pruned ' + os.path.basename(p))


def main():
    sys.path.insert(0, BASE)
    import graph_server as gs
    snap = gs._snap_tag()
    if snap == 'nosnap':
        print('pack: no snapshot tag — aborting')
        return 1
    os.makedirs(PACK, exist_ok=True)
    t0 = time.time()
    # identical recipes to the server's live builders => byte-identical blobs
    # (mtime=0: reproducible gzip header, so same-day reruns skip the rewrite)
    force_raw = json.dumps(gs.build_force(), ensure_ascii=False,
                           separators=(',', ':')).encode('utf-8')
    _etag, cloud_raw = gs.get_cloud_gz()   # the exact bytes /api/cloud serves
    framed_len = len(gzip.decompress(cloud_raw))
    files = {}
    for name, raw, uncompressed in (
            ('force-%s.json.gz' % snap, gzip.compress(force_raw, 9, mtime=0), len(force_raw)),
            ('cloud-%s.bin.gz' % snap, cloud_raw, framed_len)):
        changed, digest = write_if_changed(os.path.join(PACK, name), raw)
        files[name] = {'sha256': digest, 'bytes': len(raw), 'uncompressed': uncompressed}
        print(('pack: wrote  ' if changed else 'pack: unchanged ') + name)
    manifest = {'snapshot': snap, 'written': int(time.time()), 'files': files}
    write_if_changed(os.path.join(PACK, 'manifest.json'),
                     json.dumps(manifest, indent=1).encode('utf-8'))
    prune(snap)
    print('pack: snapshot %s done in %.1fs' % (snap, time.time() - t0))
    return 0


if __name__ == '__main__':
    sys.exit(main())