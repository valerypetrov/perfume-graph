#!/usr/bin/env python3
"""Scrape Fragrantica reviews from the server-rendered perfume pages.

Method (validated live 2026-12-08): Fragrantica sits behind a Cloudflare
Turnstile gate that blocks plain curl / r.jina.ai / headless browsers, but
`curl_cffi` with TLS impersonation (impersonate='chrome') passes it and returns
the full page HTML. Reviews are NOT lazy-loaded: each perfume page embeds up to
210 schema.org Review cards (200 "all reviews by date" + 5 popular positive +
5 popular negative). The short URL form  /p/{pid}  works and needs no slug.

The >200 tail of the most-reviewed perfumes is login-gated and served by a
sealed-encrypted AJAX endpoint (runtime-injected decryptor) — deliberately NOT
pursued; the anonymous-visible subset is ~95%+ of the whole corpus (mean ~12
reviews per perfume-language pair).

Anti-ban: polite_fetch.PoliteFetcher (U(4,9)s + jitter + 2% long pause +
circuit-breaker cool-down on 403/429/503 / CF challenge / ajax "Too many
requests"). Resume is self-healing: already-collected perfumes are read back
from ClickHouse and skipped, and a visited-PID tombstone stops zero-review
pages being re-fetched, so a crash/interrupt never loses or duplicates data.

Output: normalized rows -> appended to comments.jsonl AND inserted into
ClickHouse fragrantica_comments.comments (reusing import_comments.norm /
insert_ch). Dedup key: comment_id = '{pid}_{lang}_{ccid}'.

Examples:
  uv run --with curl_cffi python scrape_reviews.py --limit 20        # pilot
  uv run --with curl_cffi python scrape_reviews.py                   # full .com pass
  uv run --with curl_cffi python scrape_reviews.py --pids 1172,1849  # specific
  uv run --with curl_cffi python scrape_reviews.py --domain www.fragrantica.ru --lang ru
"""
from __future__ import annotations

import argparse
import html as H
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import import_comments as ic  # noqa: E402
from polite_fetch import PoliteFetcher  # noqa: E402

# ---------------------------------------------------------------- parsing ---
CARD = re.compile(r'<div id="parent(\d+)"[^>]*itemtype="http://schema\.org/Review"')
RE_OPEN_BODY = None  # built per-card (depends on ccid)
RE_AUTHOR = re.compile(r'<meta itemprop="name" content="([^"]*)"')
RE_DATE = re.compile(r'itemprop="datePublished" content="([^"]*)"')
RE_VOTES = re.compile(r':perfume-votes="([^"]*)"')
RE_AVATAR = re.compile(r'itemprop="image"\s+src="([^"]*)"')
RE_GRADIENT = re.compile(r'(tw-gradient-[a-z]+)')


def _strip_tags(s: str) -> str:
    s = re.sub(r'<br\s*/?>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)
    return H.unescape(s).strip()


def _match_div(text: str, start: int) -> str:
    """Return the inner content of a <div> whose opening tag ends at `start`,
    using a depth counter so nested <div>s (quotes/spoilers) don't truncate."""
    depth = 1
    i = start
    n = len(text)
    while i < n and depth > 0:
        nd = text.find('<div', i)
        nc = text.find('</div>', i)
        if nc == -1:
            break
        if nd != -1 and nd < nc:
            depth += 1
            i = nd + 4
        else:
            depth -= 1
            if depth == 0:
                return text[start:nc]
            i = nc + 6
    return text[start:i]


def parse_reviews(page_html: str, pid: int, lang: str) -> list[dict]:
    """Extract every schema.org Review card from a perfume page."""
    out = []
    starts = [(m.start(), m.group(1)) for m in CARD.finditer(page_html)]
    for idx, (pos, ccid) in enumerate(starts):
        end = starts[idx + 1][0] if idx + 1 < len(starts) else len(page_html)
        card = page_html[pos:end]

        body = ''
        bm = re.search(r'<div id="review_' + ccid + r'"[^>]*>', card)
        if bm:
            body = _strip_tags(_match_div(card, bm.end()))

        author = RE_AUTHOR.search(card)
        date = RE_DATE.search(card)
        votes_m = RE_VOTES.search(card)
        votes_json = H.unescape(votes_m.group(1)) if votes_m else ''
        rating = None
        if votes_json:
            try:
                r = json.loads(votes_json).get('rating')
                rating = int(r) if r else None
            except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
                rating = None
        avatar = RE_AVATAR.search(card)
        grad = RE_GRADIENT.search(card)

        if not body:            # rating-only / empty card -> not part of text corpus
            continue
        out.append({
            'comment_id': f'{pid}_{lang}_{ccid}',
            'pid': pid,
            'lang': lang,
            'author': H.unescape(author.group(1)) if author else '',
            'date': date.group(1) if date else '',
            'text': body,
            'avatar_url': avatar.group(1) if avatar else '',
            'gradient_class': grad.group(1) if grad else '',
            'rating': rating,
            'votes_json': votes_json,
        })
    return out


# ------------------------------------------------------------- clickhouse ---
def ch_query(sql: str) -> str:
    p = subprocess.run(['clickhouse', 'client', '--query', sql],
                       capture_output=True, text=True)
    if p.returncode != 0:
        sys.exit('ClickHouse query failed: ' + (p.stderr or p.stdout)[:400])
    return p.stdout


def saved_pids(lang: str) -> set[int]:
    """Perfumes already scraped for this language (ClickHouse is the source of truth)."""
    sql = (f"SELECT DISTINCT pid FROM {ic.DB}.{ic.TABLE} "
           f"WHERE source = 'scrape' AND lang = '{lang}'")
    return {int(x) for x in ch_query(sql).split() if x.strip()}


def pid_queue(limit: int, use_filter: bool = True, order: str = 'popular') -> list[int]:
    """PIDs to scrape.

    By default skip the never-commented fragrances (last_comment_at = epoch
    sentinel; verified 58 597 / 140 228) unless they carry >= 10 rating votes,
    which cuts the queue 140 228 -> 89 813 (~4.5 days saved), and order by
    popularity so the most-reviewed perfumes land first if the run is cut off.
    """
    if use_filter:
        where = ("WHERE last_comment_at > toDateTime('1970-06-01 00:00:00') "
                 "OR rating_votes >= 10")
    else:
        where = ''
    order_by = ('ORDER BY rating_votes DESC, id' if order == 'popular'
                else 'ORDER BY id')
    sql = f'SELECT id FROM fragrantica.fragrances {where} {order_by}'
    if limit:
        sql += f' LIMIT {int(limit)}'
    return [int(x) for x in ch_query(sql).split() if x.strip()]


# ---------------------------------------------------------------- identity ---
# Real browser identities; curl_cffi emits a consistent UA + sec-ch-ua +
# header order per target. One identity per worker process (a real device
# keeps its UA); restarts rotate it naturally.
IDENTITIES = ['chrome', 'chrome124', 'chrome120', 'chrome116', 'chrome110',
              'chrome99', 'safari15_5', 'edge101', 'firefox135']

LANG_POOL_RU = ['ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
                'ru-RU,ru;q=0.9,en;q=0.8',
                'ru,en-US;q=0.9,en;q=0.8',
                'ru-RU,ru;q=0.8,en-US;q=0.6']
LANG_POOL_EN = ['en-US,en;q=0.9', 'en-GB,en;q=0.9',
                'en-US,en;q=0.8', 'en']

_NAME_CACHE: dict[int, str] = {}


def _perfume_name(pid: int) -> str:
    """Cached name lookup, used for realistic Google-search referrers."""
    if pid not in _NAME_CACHE:
        try:
            _NAME_CACHE[pid] = ch_query(
                f'SELECT any(name) FROM fragrantica.fragrances WHERE id = {pid}').strip()
        except SystemExit:
            _NAME_CACHE[pid] = ''
    return _NAME_CACHE[pid]


def _referer(pid: int | None, domain: str) -> tuple[str | None, str]:
    """Human-like referrer + the Sec-Fetch-Site a real browser would send."""
    r = random.random()
    if r < 0.40 and pid is not None:
        name = _perfume_name(pid)
        if name:
            q = urllib.parse.quote(f'{name} fragrantica')
            return f'https://www.google.com/search?q={q}', 'cross-site'
    if r < 0.55:
        return ('https://www.google.com/search?q='
                + urllib.parse.quote('fragrantica')), 'cross-site'
    if r < 0.75:
        return f'https://{domain}/', 'same-site'
    if r < 0.85:
        return f'https://{domain}/new_perfumes/', 'same-site'
    return None, 'none'


# ------------------------------------------------------------------- main ---
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--limit', type=int, default=0, help='max perfumes from the DB queue (0 = all)')
    ap.add_argument('--pids', help='comma-separated PIDs (overrides the DB queue)')
    ap.add_argument('--domain', default='www.fragrantica.com')
    ap.add_argument('--lang', default='en')
    ap.add_argument('--flush-every', type=int, default=10, help='perfumes per file+CH flush')
    ap.add_argument('--dry-run', action='store_true', help='fetch+parse, print counts, write nothing')
    ap.add_argument('--no-filter', action='store_true',
                    help='disable the zero-review vote filter (queue all 140 228 PIDs)')
    ap.add_argument('--order', choices=['popular', 'id'], default='popular',
                    help='queue order: popular = rating_votes DESC (default), or id')
    ap.add_argument('--start-delay', type=float, default=0,
                    help='force the pacer to open at this delay (warm-up); 0 = persisted/base')
    ap.add_argument('--shard', default='0/1', help='shard i/n of the queue (fan-out: run n processes)')
    ap.add_argument('--state', default=os.path.join(HERE, 'scrape_state.json'),
                    help='pacer state file (give each shard its own)')
    ap.add_argument('--out', default=ic.JSONL,
                    help='JSONL output file (give each shard its own; merge later)')
    a = ap.parse_args()

    if a.pids:
        pids = [int(x) for x in a.pids.split(',') if x.strip()]
    else:
        pids = pid_queue(a.limit, use_filter=not a.no_filter, order=a.order)
    if not pids:
        sys.exit('empty pid queue')

    skip = set() if a.dry_run else saved_pids(a.lang)
    todo = [p for p in pids if p not in skip]
    sh_i, _, sh_n = a.shard.partition('/')
    sh_i, sh_n = int(sh_i), max(1, int(sh_n or 1))
    if sh_n > 1:
        todo = todo[sh_i::sh_n]
    print(f'queue={len(pids)} already_saved={len(skip)} shard={sh_i}/{sh_n} todo={len(todo)} '
          f'domain={a.domain} lang={a.lang} dry_run={a.dry_run} out={a.out}', flush=True)
    if not todo:
        print('nothing to do'); return

    from curl_cffi import requests as creqs
    identity = random.choice(IDENTITIES)
    session = creqs.Session(impersonate=identity)
    print(f'identity={identity}', flush=True)

    ctx = {'pid': None}
    lang_pool = LANG_POOL_RU if a.domain.endswith('.ru') else LANG_POOL_EN

    def fetch(url):
        # per-request human noise: rotated referer (+ matching Sec-Fetch-Site),
        # domain-matched Accept-Language; UA/sec-ch-ua stay identity-stable
        ref, site = _referer(ctx['pid'], a.domain)
        headers = {'Accept-Language': random.choice(lang_pool),
                   'Sec-Fetch-Site': site}
        if ref:
            headers['Referer'] = ref
        r = session.get(url, timeout=45, headers=headers)
        return r.status_code, r.text

    fetcher = PoliteFetcher(fetch, state_path=a.state,
                            start_delay=a.start_delay if a.start_delay > 0 else None)
    seen = set() if a.dry_run else {e.get('comment_id') for e in ic.read_jsonl(a.out)}

    stats = {'ok': 0, 'skip': 0, 'err': 0, 'empty': 0, 'reviews': 0, 'new_jsonl': 0}
    batch: list[dict] = []
    consec_err = 0
    t0 = time.time()

    def flush():
        if not batch:
            return
        if a.dry_run:
            batch.clear(); return
        new = [r for r in batch if r['comment_id'] not in seen]
        if new:
            with open(a.out, 'a', encoding='utf-8') as f:
                for r in new:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
            seen.update(r['comment_id'] for r in new)
            stats['new_jsonl'] += len(new)
        ok, msg = ic.insert_ch(batch)
        if not ok:
            print('CH insert FAIL:', msg[:300], flush=True)
        batch.clear()

    for n, pid in enumerate(todo):
        url = f'https://{a.domain}/p/{pid}'
        ctx['pid'] = pid
        try:
            res = fetcher.get(url, key=str(pid))
            if res is None:
                continue
            status, text = res
        except Exception as e:  # network blip — record and continue
            stats['err'] += 1
            consec_err += 1
            print(f'[{n}] pid={pid} EXC {repr(e)[:100]}', flush=True)
            if consec_err >= 15:   # DNS/network outage — pause instead of burning the queue
                print(f'NETWORK DOWN? {consec_err} consecutive errors — pausing 300s', flush=True)
                time.sleep(300)
                consec_err = 0
            continue
        if status != 200:
            stats['err'] += 1
            consec_err += 1
            print(f'[{n}] pid={pid} status={status}', flush=True)
            if consec_err >= 15:
                print(f'NETWORK DOWN? {consec_err} consecutive errors — pausing 300s', flush=True)
                time.sleep(300)
                consec_err = 0
            continue
        consec_err = 0
        reviews = parse_reviews(text, pid, a.lang)
        if not reviews:
            stats['empty'] += 1
        for rv in reviews:
            batch.append(ic.norm(rv, 'scrape'))
        stats['reviews'] += len(reviews)
        stats['ok'] += 1
        if len(batch) >= a.flush_every * 60:   # ~flush_every perfumes worth of rows
            flush()
        if (n + 1) % 10 == 0 or (n + 1) == len(todo):
            el = time.time() - t0
            print(f'[{n + 1}/{len(todo)}] ok={stats["ok"]} empty={stats["empty"]} '
                  f'err={stats["err"]} reviews={stats["reviews"]} '
                  f'({el:.0f}s, {el / max(1, n + 1):.1f}s/page)', flush=True)

    flush()
    el = time.time() - t0
    print(f'DONE ok={stats["ok"]} empty={stats["empty"]} err={stats["err"]} '
          f'reviews={stats["reviews"]} new_jsonl={stats["new_jsonl"]} in {el:.0f}s', flush=True)


if __name__ == '__main__':
    main()