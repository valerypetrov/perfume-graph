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
import fcntl
import glob
import gzip
import hashlib
import json
import os
import struct
import sys
import tempfile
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
    # review-9 P2-32: unique temp file — a fixed '<path>.tmp' let a concurrent
    # writer (or --prune-only) interleave and publish a half-written blob
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.',
                               prefix=os.path.basename(path) + '.tmp.')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return True, digest


GRACE = int(os.environ.get('PACK_GRACE_SECONDS', '86400'))


def _load_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, obj):
    # review-9 P2-32: unique temp file (see write_if_changed)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.',
                               prefix=os.path.basename(path) + '.tmp.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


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
    old_files = (old_manifest or {}).get('files') or {}
    for name in old_files:
        if name not in new_files:
            # cycle-3 P1-8: keep the expected digest so /static/ can still verify
            # a superseded blob during its grace window (None = legacy/unknown)
            sup[name] = {'ts': now, 'sha256': (old_files.get(name) or {}).get('sha256')}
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
        # cycle-3 P1-8: entries are {ts, sha256} now; tolerate the legacy int form
        ts = stamp.get('ts') if isinstance(stamp, dict) else stamp
        if not isinstance(ts, (int, float)):
            sup[name] = {'ts': now, 'sha256': None}   # first sight — start the window
            changed = True
            continue
        if now - ts >= GRACE:
            try:
                os.remove(p)
                sup.pop(name, None)
                changed = True
                print('pack: pruned ' + name)
            except OSError:
                pass
    if changed:
        _write_json(sup_path, sup)


def _check_edge_list(edges, nn, label):
    """review-9 P1-7: every force edge layer's endpoints are indices into nodes —
    an out-of-range index would attach a vote to the wrong perfume client-side.
    Returns an error string, or None when the layer is sound."""
    for _e in edges:
        if not (isinstance(_e, (list, tuple)) and len(_e) >= 2):
            return '%s edge is not a [a, b, ...] pair: %r' % (label, _e)
        _a, _b = _e[0], _e[1]
        # cycle-2 P2-4: type() is int, NOT isinstance — bool is an int subclass,
        # so [false,1,4] passed isinstance yet crashes the JS graph init
        if not (type(_a) is int and type(_b) is int
                and 0 <= _a < nn and 0 <= _b < nn):
            return '%s edge index out of range (nodes=%d): %r' % (label, nn, _e)
    return None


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
    # review-9 P2-32: edge endpoints are indices into nodes — an out-of-range
    # index would attach a vote to the wrong perfume client-side (cf. P1-5)
    # review-9 P1-7: the same index check applies to EVERY edge layer — a bad
    # edgesNote/edgesAcc endpoint breaks graph init just the same
    _nn = len(payload['nodes'])
    _err = _check_edge_list(payload['edges'], _nn, 'force')
    if _err:
        return _err
    if not isinstance(payload.get('edgesNote'), list) or not payload['edgesNote']:
        return 'force payload has no note edges'
    _err = _check_edge_list(payload['edgesNote'], _nn, 'note')
    if _err:
        return _err
    if not payload.get('built'):
        return 'force payload has no snapshot tag'
    # review-7: a scent-families failure used to ship a pack with no badges —
    # the family map and the accord edges must be present and non-empty
    fams = payload.get('fams')
    if not isinstance(fams, dict) or not fams:
        return 'force payload has no fams (scent families missing — did build_families run?)'
    if not isinstance(payload.get('edgesAcc'), list) or not payload['edgesAcc']:
        return 'force payload has no edgesAcc'
    _err = _check_edge_list(payload['edgesAcc'], _nn, 'accord')
    if _err:
        return _err
    return None


def _validate_cloud_plain(data):
    """review-9 P2-32/P1-7: the cloud blob is [4-byte LE header length][header
    JSON padded to 4][little-endian columns]. Validate the framing, the header
    counts AND every column offset/length/alignment so a header-only or
    truncated build cannot publish (a bad column breaks the client's zero-copy
    TypedArray views). Returns an error string, or None when sound."""
    if len(data) < 4:
        return 'cloud blob too short for a header'
    hlen = int.from_bytes(data[:4], 'little')
    if hlen <= 0 or 4 + hlen > len(data):
        return 'cloud header length out of range: %d (blob %d bytes)' % (hlen, len(data))
    # cycle-2 P1-5: the header is padded to a 4-byte multiple, so the body must
    # start 4-aligned or EVERY TypedArray view lands misaligned (client RangeError)
    if hlen % 4 != 0:
        return 'cloud header length %d is not a multiple of 4 (body misaligned)' % hlen
    try:
        header = json.loads(data[4:4 + hlen].decode('utf-8'))
    except Exception as e:
        return 'cloud header is not valid JSON: %s' % e
    if not isinstance(header, dict):
        return 'cloud header is not an object'
    n, m = header.get('n'), header.get('m')
    if type(n) is not int or n <= 0:
        return 'cloud header has no valid point count (n>0): %r' % (n,)
    if type(m) is not int or m < 0:
        return 'cloud header has no valid edge count (m>=0): %r' % (m,)
    # cycle-2 P1-5: brands is a client lookup table — a missing/non-list brands
    # crashes the brand filter (TypeError reading '0')
    if not isinstance(header.get('brands'), list):
        return 'cloud header has no brands list'
    cols = header.get('cols')
    if not isinstance(cols, dict) or not cols:
        return 'cloud header has no column map'
    body = data[4 + hlen:]
    for name, span in cols.items():
        if not (isinstance(span, (list, tuple)) and len(span) == 2):
            return 'cloud column %r is not an [offset, length] pair: %r' % (name, span)
        off, ln = span
        if (type(off) is not int or type(ln) is not int or off < 0 or ln < 0
                or off + ln > len(body)):
            return 'cloud column %r out of range (body %d bytes): %r' % (name, len(body), span)
    # per-column size must match the point/edge counts — catches a truncated body
    # that still fits the framing (ids/ratings/votes are 4 B per point, nameOff
    # carries n+1 cumulative offsets, years/brandIdx 2 B, dirs/genders/acc 1 B,
    # the four edge columns 4 B per edge)
    expect = {'ids': 4 * n, 'ratings': 4 * n, 'votes': 4 * n, 'nameOff': 4 * (n + 1),
              'years': 2 * n, 'brandIdx': 2 * n, 'dirs': n, 'genders': n, 'acc': n,
              'ea': 4 * m, 'eb': 4 * m, 'ev': 4 * m, 'ed': 4 * m}
    for name, want in expect.items():
        span = cols.get(name)
        if span is None:
            return 'cloud is missing column %r' % name
        if span[1] != want:
            return ('cloud column %r length %d != expected %d (n=%d m=%d)'
                    % (name, span[1], want, n, m))
    if 'nameBytes' not in cols:
        return 'cloud is missing column nameBytes'
    # cycle-2 P1-5: element alignment — 4-byte columns %4, 2-byte columns %2, so
    # each client TypedArray view lands on a legal offset (Python tolerates more)
    for name in ('ids', 'ratings', 'votes', 'nameOff', 'ea', 'eb', 'ev', 'ed'):
        if cols[name][0] % 4 != 0:
            return 'cloud column %r at unaligned offset %d' % (name, cols[name][0])
    for name in ('years', 'brandIdx'):
        if cols[name][0] % 2 != 0:
            return 'cloud column %r at odd offset %d (needs 2-byte alignment)' % (name, cols[name][0])
    # cycle-2 P1-5: column spans must not overlap — a collision corrupts decode
    spans = sorted((sp[0], sp[0] + sp[1], nm) for nm, sp in cols.items())
    for i in range(1, len(spans)):
        if spans[i][0] < spans[i - 1][1]:
            return ('cloud columns %r and %r overlap at offset %d'
                    % (spans[i - 1][2], spans[i][2], spans[i][0]))
    # cycle-2 P1-5: edge endpoints are node indices — an out-of-range ea/eb crashes
    # the client edge draw, so decode and bound-check them (m can be large, once)
    if m:
        for name in ('ea', 'eb'):
            vals = struct.unpack_from('<%di' % m, body, cols[name][0])
            for j, v in enumerate(vals):
                if not (0 <= v < n):
                    return ('cloud edge column %s has node index %d out of range '
                            '(n=%d) at edge %d' % (name, v, n, j))
    # cycle-3 P1-6: brandIdx indexes the header brands list — an out-of-range
    # value makes the client's brand lookup undefined (TypeError on the brand
    # color/filter); bound-check it, and require string brand entries
    brands = header['brands']
    if not all(isinstance(b, str) for b in brands):
        return 'cloud header brands has a non-string entry'
    bvals = struct.unpack_from('<%dH' % n, body, cols['brandIdx'][0])
    if bvals and max(bvals) >= len(brands):
        return ('cloud brandIdx %d out of range (brands=%d)'
                % (max(bvals), len(brands)))
    # nameOff carries n+1 cumulative UTF-8 offsets into nameBytes — they must be
    # non-decreasing and end within nameBytes, or the client's name slices throw
    noff = struct.unpack_from('<%dI' % (n + 1), body, cols['nameOff'][0])
    nb_len = cols['nameBytes'][1]
    for j in range(1, n + 1):
        if noff[j] < noff[j - 1]:
            return ('cloud nameOff decreases at node %d (%d < %d)'
                    % (j, noff[j], noff[j - 1]))
    if noff[n] > nb_len:
        return ('cloud nameOff end %d exceeds nameBytes length %d'
                % (noff[n], nb_len))
    return None


def main():
    os.makedirs(PACK, exist_ok=True)
    # review-9 P2-32: serialize publish and prune — a concurrent writer, or a
    # prune racing a publish, shared the pack dir and fixed tmp names; the flock
    # is held until the process exits (this script exits right after main)
    _lock_f = open(os.path.join(PACK, '.publish.lock'), 'w')
    fcntl.flock(_lock_f, fcntl.LOCK_EX)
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
    # cycle-2 P1-4: fingerprint EVERY source table BEFORE either build — the old
    # check ran after the cloud build and only covered fragrances, so a same-day
    # change between cloud and force (or in edges/families/opinions) slipped through
    # cycle-3 P1-5: counts miss same-size replacements and in-place vote/family
    # edits — fingerprint each table with a content hash over ALL its columns
    # (cityHash64 handles arrays; the sum is deterministic), so any source change
    # during the build shows up as a different hash
    def _table_cols(t):
        return [r['name'] for r in gs.ch(
            "SELECT name FROM system.columns WHERE database = 'fragrantica' "
            "AND table = '%s' ORDER BY position" % t)]
    _rev_parts = []
    for _t in ('fragrances', 'fragrance_similar', 'perfume_opinions', 'scent_families'):
        _rev_parts.append("(SELECT count() FROM %s) AS c_%s" % (_t, _t))
        # cityHash64(tuple(...)): a bare multi-arg cityHash64 returns NULL for
        # any row containing a NULL column, and sum() skips NULLs silently —
        # Claude review P2 #6: 51,819 of 140,228 fragrance rows were invisible
        _rev_parts.append("(SELECT sum(cityHash64(tuple(%s))) FROM %s) AS h_%s"
                          % (', '.join(_table_cols(_t)), _t, _t))
    _rev_q = "SELECT " + ", ".join(_rev_parts)
    _rev0 = gs.ch(_rev_q)[0]
    t0 = time.time()
    try:
        # cloud first: the force payload's cloudUrl must name the content-hashed
        # cloud file (review-4 #1), so the hash has to exist before force is built
        _etag, cloud_raw = gs.get_cloud_gz()   # the exact bytes /api/cloud serves
        # review-9 P2-32: validate the cloud framing, not just its length — a
        # truncated or corrupt blob must not publish
        try:
            cloud_plain = gzip.decompress(cloud_raw)
        except Exception as e:
            print('pack: CLOUD DOES NOT DECOMPRESS (%s) — keeping the last published pack' % e)
            return 1
        cerr = _validate_cloud_plain(cloud_plain)
        if cerr:
            print('pack: CLOUD VALIDATION FAILED (%s) — keeping the last published pack' % cerr)
            return 1
        framed_len = len(cloud_plain)
        cloud_name = 'cloud-%s-%s.bin.gz' % (snap,
                                             hashlib.sha256(cloud_raw).hexdigest()[:12])
        # identical recipes to the server's live builders => byte-identical blobs
        # (mtime=0: reproducible gzip header, so same-day reruns skip the rewrite)
        force_payload = gs.build_force()
        _rev1 = gs.ch(_rev_q)[0]
        # review-9 P2-32: reject a mixed-revision build — the pack records one
        # snapshot tag but build_force() re-queried the DB; if the snapshot moved
        # in between, the force data belongs to a different revision
        if force_payload.get('built') != snap:
            print('pack: MIXED REVISION (manifest %s != force built %s) — keeping the last published pack'
                  % (snap, force_payload.get('built')))
            return 1
        # cycle-2 P1-4 + cycle-3 P1-5: the fingerprint now carries per-table
        # counts AND content hashes — compare the whole row, any difference is
        # a mixed-revision build
        if _rev0 != _rev1:
            print('pack: DB CHANGED DURING BUILD (%s -> %s) — keeping the last published pack'
                  % (dict(_rev0), dict(_rev1)))
            return 1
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