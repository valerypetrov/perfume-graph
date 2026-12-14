#!/usr/bin/env python3
"""Review-3 feature 10: snapshot-time static pack (review-4 #1 rework).

Writes the graph page's DATA payload and the cloud blob under pack/ with
CONTENT-HASH file names (cloud-<snap>-<hash12>.bin.gz,
force-<snap>-<hash12>.json.gz) plus manifest.json pointing at the current
pair. The graph server serves the files it names; the force DATA carries
cloudUrl so browsers cache the hashed cloud file and never the bare
/api/cloud URL (which the server sends as no-cache + ETag).

Same-day reruns are safe and cheap: unchanged content keeps its name (the
hash is IN the name), so an immutable browser cache stays valid; changed
content gets a NEW name instead of rewriting an immutable one. Prune drops
files the current manifest does not reference. Run from import.sh after
capture_snapshot.sql, with ClickHouse up.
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


GRACE = int(os.environ.get('PACK_GRACE_SECONDS', '86400'))


def prune(current):
    """Drop pack files the current manifest does not reference. Content-hashed
    names mean a rewritten file gets a NEW name, so anything unreferenced is
    dead weight (review-4 #1) — EXCEPT files younger than the grace window:
    tabs opened before this publish still reference the previous hash names,
    and deleting those blobs strands them (review-6 P1-4)."""
    cutoff = time.time() - GRACE
    for p in glob.glob(os.path.join(PACK, '*.gz')):
        if os.path.basename(p) not in current:
            try:
                if os.path.getmtime(p) >= cutoff:
                    continue   # inside the grace window — keep for open tabs
            except OSError:
                pass
            os.remove(p)
            print('pack: pruned ' + os.path.basename(p))


def _validate(force_raw):
    """review-5 :69 — build AND VALIDATE before publishing: the manifest only
    moves once the force payload parses and carries a non-empty graph, so a
    bad build leaves the last valid pack in place."""
    try:
        payload = json.loads(force_raw.decode('utf-8'))
    except Exception as e:
        return 'force payload does not parse: %s' % e
    if not isinstance(payload.get('nodes'), list) or not payload['nodes']:
        return 'force payload has no nodes'
    if not isinstance(payload.get('edges'), list):
        return 'force payload has no edges list'
    if not payload.get('built'):
        return 'force payload has no snapshot tag'
    return None


def main():
    sys.path.insert(0, BASE)
    import graph_server as gs
    snap = gs._snap_tag()
    if snap == 'nosnap':
        print('pack: no snapshot tag — aborting')
        return 1
    os.makedirs(PACK, exist_ok=True)
    t0 = time.time()
    try:
        # cloud first: the force payload's cloudUrl must name the content-hashed
        # cloud file (review-4 #1), so the hash has to exist before force is built
        _etag, cloud_raw = gs.get_cloud_gz()   # the exact bytes /api/cloud serves
        framed_len = len(gzip.decompress(cloud_raw))
        cloud_name = 'cloud-%s-%s.bin.gz' % (snap,
                                             hashlib.sha256(cloud_raw).hexdigest()[:12])
        # identical recipes to the server's live builders => byte-identical blobs
        # (mtime=0: reproducible gzip header, so same-day reruns skip the rewrite)
        force_payload = gs.build_force()
        force_payload['cloudUrl'] = '/static/' + cloud_name
        force_raw = json.dumps(force_payload, ensure_ascii=False,
                               separators=(',', ':')).encode('utf-8')
        force_name = 'force-%s-%s.json.gz' % (snap,
                                              hashlib.sha256(force_raw).hexdigest()[:12])
        err = _validate(force_raw)
        if err:
            # review-5 :69 — validation gate: nothing is written, the previous
            # manifest and its pack stay published
            print('pack: VALIDATION FAILED (%s) — keeping the last published pack' % err)
            return 1
        files = {}
        for name, raw, uncompressed in (
                (cloud_name, cloud_raw, framed_len),
                (force_name, gzip.compress(force_raw, 9, mtime=0), len(force_raw))):
            changed, digest = write_if_changed(os.path.join(PACK, name), raw)
            files[name] = {'sha256': digest, 'bytes': len(raw), 'uncompressed': uncompressed}
            print(('pack: wrote  ' if changed else 'pack: unchanged ') + name)
        manifest = {'snapshot': snap, 'written': int(time.time()),
                    'cloud': cloud_name, 'force': force_name, 'files': files}
        # review-6 P1-4: keep the replaced manifest so the server can keep
        # serving the previous blobs by their valid hashes (grace window)
        man_path = os.path.join(PACK, 'manifest.json')
        prev_path = os.path.join(PACK, 'manifest.prev.json')
        if os.path.exists(man_path):
            with open(man_path, 'rb') as f:
                prev_raw = f.read()
            with open(prev_path + '.tmp', 'wb') as f:
                f.write(prev_raw)
            os.replace(prev_path + '.tmp', prev_path)
        elif os.path.exists(prev_path):
            os.remove(prev_path)
        # review-5 :69 — the manifest is the publish point: it moves atomically
        # (tmp + os.replace) only after both validated blobs are on disk
        write_if_changed(man_path,
                         json.dumps(manifest, indent=1).encode('utf-8'))
        prune(files)
    except Exception as e:
        # review-5 :69 — a build failure must not disturb the published pack
        print('pack: BUILD FAILED (%s) — keeping the last published pack' % e)
        return 1
    print('pack: snapshot %s done in %.1fs' % (snap, time.time() - t0))
    return 0


if __name__ == '__main__':
    sys.exit(main())