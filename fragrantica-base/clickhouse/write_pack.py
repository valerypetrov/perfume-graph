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


def _load_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _stamp_superseded(old_manifest, new_files):
    """review-7 #3: a replaced blob is stamped when it LEAVES the manifest.
    Blob mtimes say when a file was first written, not when it was superseded
    (the live blobs dated from the first publish while the manifest moved on),
    so the grace window has to key off these stamps instead."""
    sup_path = os.path.join(PACK, 'superseded.json')
    sup = _load_json(sup_path)
    if not isinstance(sup, dict):
        sup = {}
    now = int(time.time())
    for name in ((old_manifest or {}).get('files') or {}):
        if name not in new_files:
            sup[name] = now
    for name in new_files:
        sup.pop(name, None)
    _write_json(sup_path, sup)


def prune(current):
    """Drop pack files the current manifest does not reference once they have
    been superseded for longer than the grace window (review-7 #3: prune on
    superseded_at, not mtime). Content-hashed names mean a rewritten file gets
    a NEW name, so anything unreferenced is dead weight (review-4 #1) — but
    tabs opened before a publish still reference the previous names, so a
    replaced blob survives GRACE seconds from when it was REPLACED
    (review-6 P1-4). Unstamped orphans are stamped at first sight."""
    sup_path = os.path.join(PACK, 'superseded.json')
    sup = _load_json(sup_path)
    if not isinstance(sup, dict):
        sup = {}
    now = int(time.time())
    changed = False
    for p in glob.glob(os.path.join(PACK, '*.gz')):
        name = os.path.basename(p)
        if name in current:
            continue
        stamp = sup.get(name)
        if not isinstance(stamp, (int, float)):
            sup[name] = now          # first sight — start the window
            changed = True
            continue
        if now - stamp >= GRACE:
            try:
                os.remove(p)
                sup.pop(name, None)
                changed = True
                print('pack: pruned ' + name)
            except OSError:
                pass
    if changed:
        _write_json(sup_path, sup)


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
    # review-8 P1: an EMPTY primary edge list still passed — this catalog always
    # has similarity and note edges; a build that lost them must not publish
    if not payload['edges']:
        return 'force payload has no similarity edges (empty primary edges)'
    if not isinstance(payload.get('edgesNote'), list) or not payload['edgesNote']:
        return 'force payload has no note edges'
    if not payload.get('built'):
        return 'force payload has no snapshot tag'
    # review-7: a scent-families failure used to ship a pack with no badges —
    # the family map and the accord edges must be present and non-empty
    fams = payload.get('fams')
    if not isinstance(fams, dict) or not fams:
        return 'force payload has no fams (scent families missing — did build_families run?)'
    if not isinstance(payload.get('edgesAcc'), list) or not payload['edgesAcc']:
        return 'force payload has no edgesAcc'
    return None


def main():
    os.makedirs(PACK, exist_ok=True)
    if '--prune-only' in sys.argv[1:]:
        # review-7 #3: import.sh runs this AFTER the refresh — cleanup only,
        # never builds or publishes
        m = _load_json(os.path.join(PACK, 'manifest.json'))
        if not isinstance(m, dict):
            print('pack: prune-only — no manifest, nothing to do')
            return 0
        prune(m.get('files') or {})
        print('pack: prune-only done')
        return 0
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
        # review-7 #3: stamp the blobs that leave the file set (prune keys off
        # superseded_at, not mtimes), then rotate prev ONLY when the file set
        # actually changed — same-day reruns keep the names and rewrite
        # 'written', and the old unconditional rotation threw away the very
        # manifest.prev the open tabs still needed
        man_path = os.path.join(PACK, 'manifest.json')
        prev_path = os.path.join(PACK, 'manifest.prev.json')
        old_manifest = _load_json(man_path)
        _stamp_superseded(old_manifest, files)
        if isinstance(old_manifest, dict) and \
                set((old_manifest.get('files') or {})) != set(files):
            _write_json(prev_path, old_manifest)
        # review-5 :69 — the manifest is the publish point: it moves atomically
        # (tmp + os.replace) only after both validated blobs are on disk
        write_if_changed(man_path,
                         json.dumps(manifest, indent=1).encode('utf-8'))
        # review-8 P1: prune runs ONCE, after the refresh — import.sh calls
        # --prune-only there. The writer must not also prune: publishing is
        # the moment superseded blobs start their grace window, and the
        # server serves them from this same registry until it expires.
    except Exception as e:
        # review-5 :69 — a build failure must not disturb the published pack
        print('pack: BUILD FAILED (%s) — keeping the last published pack' % e)
        return 1
    print('pack: snapshot %s done in %.1fs' % (snap, time.time() - t0))
    return 0


if __name__ == '__main__':
    sys.exit(main())