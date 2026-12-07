#!/usr/bin/env python3
"""Fragrantica incremental scraper.

Base = the full snapshot (Kaggle ledecanteur/fragrantica-perfumes, 140228 ids, .com).
This script layers on top of it: new releases and refreshes of stale fields.

Modes:
  --seed FILE      seed the manifest from the snapshot JSONL
  --discover-cdx   add new ids via Wayback CDX (when web.archive.org is up)
  --urls FILE      add ids from a file (URL or bare id per line)
  --refresh IDS    mark ids (comma-separated) for re-fetch
  --refresh-new    fetch rows with status 'new'
  --demo           fetch 3 control ids (25252 Journey Woman, 9828 Aventus, 1)
  --limit N        max pages per run
  --max-minutes M  hard time stop (0 = no limit)
  --stats          just print the manifest statuses

Fetch: Jina Reader (r.jina.ai). Random rate limiting:
  delay U(4,9)s * jitter + 2% chance of a 30-90s pause + AIMD on 429
  + honoring x-ratelimit-remaining (65s pause when remaining <= 2).
Parsing: .com (the snapshot language), with a .ru fallback. Every raw page is
stored in sqlite (raw table). Result: updates.jsonl (flat schema matching
clickhouse/fragrances.jsonl, plus fetched_at / source).
"""
import argparse, json, os, random, re, sqlite3, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'scraper.sqlite')
UPDATES = os.path.join(BASE, 'updates.jsonl')
LOG = os.path.join(BASE, 'scraper.log')
JINA = 'https://r.jina.ai/'
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
GENERIC = {'limited', 'edition', 'pour', 'homme', 'femme', 'eau', 'parfum', 'the', 'and',
           'for', 'her', 'with', 'fragrance', 'perfume'}

# ---------------- db / manifest ----------------
def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def log(msg):
    line = f'[{now()}] {msg}'
    print(line, flush=True)
    with open(LOG, 'a') as f:
        f.write(line + '\n')

def db():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS pages(
        id INTEGER PRIMARY KEY, url TEXT, brand TEXT DEFAULT '', name TEXT DEFAULT '',
        status TEXT DEFAULT 'new', attempts INTEGER DEFAULT 0, snapshot_at INTEGER DEFAULT 0,
        fetched_at TEXT, parse_ok INTEGER DEFAULT 0, error TEXT DEFAULT '')""")
    con.execute("""CREATE TABLE IF NOT EXISTS raw(
        id INTEGER PRIMARY KEY, content TEXT, source TEXT, fetched_at TEXT)""")
    con.commit()
    return con

def seed_snapshot(con, path):
    n = 0
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            con.execute('INSERT OR IGNORE INTO pages(id,url,brand,name,status,snapshot_at) VALUES(?,?,?,?,?,?)',
                        (int(r['id']), r.get('url', ''), r.get('brand', ''), r.get('name', ''),
                         'snapshot', int((r.get('meta') or {}).get('scraped_at') or 0)))
            n += 1
            if n % 25000 == 0:
                con.commit()
                log(f'seeded {n}...')
    con.commit()
    return n

def add_urls(con, path):
    pat = re.compile(r'fragrantica\.(?:com|ru)/perfume/[^/]+/[^/]*?-(\d+)\.html')
    added = refreshed = 0
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            m = pat.search(line)
            pid = int(m.group(1)) if m else (int(line) if line.isdigit() else None)
            if not pid:
                continue
            cur = con.execute('SELECT status FROM pages WHERE id=?', (pid,)).fetchone()
            if cur is None:
                url = line if m else f'https://www.fragrantica.com/perfume/x/x-{pid}.html'
                con.execute("INSERT INTO pages(id,url,status) VALUES(?,?,'new')", (pid, url))
                added += 1
            elif cur[0] == 'snapshot':
                con.execute("UPDATE pages SET status='refresh' WHERE id=?", (pid,))
                refreshed += 1
    con.commit()
    return added, refreshed

def discover_cdx(con, domain='fragrantica.com', limit='3000000'):
    q = urllib.parse.quote(f'{domain}/perfume/*', safe='')
    url = f'https://web.archive.org/cdx/search/cdx?url={q}&fl=original&collapse=urlkey&filter=statuscode:200&limit={limit}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': UA})
        r = urllib.request.urlopen(req, timeout=300)
    except Exception as e:
        log(f'CDX unavailable ({type(e).__name__}: {e}) — discovery skipped')
        return 0
    pat = re.compile(r'-(\d+)\.html')
    n = 0
    for raw in r:
        u = raw.decode('utf8', 'replace').strip()
        m = pat.search(u)
        if not m:
            continue
        pid = int(m.group(1))
        if con.execute('SELECT 1 FROM pages WHERE id=?', (pid,)).fetchone() is None:
            con.execute("INSERT INTO pages(id,url,status) VALUES(?,?,'new')", (pid, u))
            n += 1
    con.commit()
    log(f'CDX: added {n} new ids')
    return n

def stats(con):
    rows = con.execute('SELECT status, count(*) FROM pages GROUP BY status ORDER BY 2 DESC').fetchall()
    done = con.execute("SELECT count(*), max(fetched_at), sum(parse_ok) FROM pages WHERE status='done'").fetchone()
    total = con.execute('SELECT count(*) FROM pages').fetchone()[0]
    out = {'total': total, 'by_status': dict(rows), 'done': done[0], 'parse_ok': done[2] or 0, 'last_fetch': done[1]}
    log('STATS ' + json.dumps(out, ensure_ascii=False))
    return out

# ---------------- parsing (ported from perfume-graph/parse_jina.py) ----------------
def split_notes(s):
    s = s.strip().rstrip('.').strip()
    out = []
    for p in re.split(r',\s*|\s+и\s+', s):
        p = p.strip()
        if p and p.lower() not in ('и', 'и т.д.', 'etc'):
            out.append(p)
    return out

def norm_for_check(s):
    return re.sub(r'[^a-zа-яё0-9]+', ' ', s.lower()).strip()

def validate(c, brand, name):
    """ALL significant name tokens (>=4 chars, not generic) must appear at the top of the page."""
    head = norm_for_check(c[:900])
    toks = [t for t in norm_for_check(name).split() if len(t) >= 4 and t not in GENERIC]
    if toks:
        return all(t in head for t in toks)
    btoks = [t for t in norm_for_check(brand).split() if len(t) >= 5]
    return any(t in head for t in btoks) if btoks else True

def parse_accords_com(c):
    m = re.search(r'main accords\s+(.+?)\s*\[Search by accords\]', c, re.S)
    if not m:
        return []
    return [a.strip().lower() for a in re.split(r'\s{2,}|\n', m.group(1)) if a.strip()][:12]

def parse_accords_ru(c):
    m = re.search(r'основные аккорды\s+(.+?)\s*\[Поиск по аккордам\]', c, re.S)
    if not m:
        return []
    return [a.strip() for a in re.split(r'\s{2,}|\n', m.group(1)) if a.strip() and len(a.strip()) > 2][:12]

def has_notes(p):
    return bool(p.get('top') or p.get('middle') or p.get('base') or p.get('notes'))

def parse_com(c):
    out = {}
    m = re.search(r'perfume - a fragrance for (women and men|women|men)\s*\(?(\d{4})?\)?', c)
    if m:
        out['gender'] = {'women and men': 'unisex', 'women': 'female', 'men': 'male'}[m.group(1)]
        if m.group(2):
            out['year'] = int(m.group(2))
    def section(name, nxt):
        i = c.find(name)
        if i < 0:
            return None
        j = c.find(nxt, i + 1) if nxt else len(c)
        if j < 0:
            j = len(c)
        return re.findall(r'!\[Image \d+: ([^\]]+)\]', c[i:j])
    top = section('Top Notes', 'Middle Notes')
    mid = section('Middle Notes', 'Base Notes')
    base = section('Base Notes', 'Vote for ingredients')
    if top: out['top'] = top
    if mid: out['middle'] = mid
    if base: out['base'] = base
    if not (top or mid or base):
        m = re.search(r'Top notes are (.+?); middle notes are (.+?); base notes are (.+?)\.', c, re.I)
        if m:
            out['top'], out['middle'], out['base'] = split_notes(m.group(1)), split_notes(m.group(2)), split_notes(m.group(3))
        else:
            m = re.search(r'Top Notes are (.+?)(?:\.|Middle)', c)
            if m:
                out['notes'] = split_notes(m.group(1)); out['flat'] = True
    if not has_notes(out):
        m = re.search(r'^NOTES:\s*(.+)$', c, re.M)
        if m:
            out['notes'] = split_notes(m.group(1)); out['flat'] = True
    acc = parse_accords_com(c)
    if acc: out['accords'] = acc
    m = re.search(r'(\d\.\d{1,2})\s*(?:out of 5|/5)', c)
    if m: out['rating'] = float(m.group(1))
    return out

def parse_ru(c):
    out = {}
    mt = re.search(r'(?:[Вв]ерхн(?:ие ноты|яя нота)|Ноты верха)\s*:\s*(.+?)\s*;', c)
    mm = re.search(r'(?:[Сс]редн(?:ие ноты|яя нота)|Ноты сердца)\s*:\s*(.+?)\s*;', c)
    mb = re.search(r'(?:[Бб]азов(?:ые ноты|ая нота)|Ноты базы)\s*:\s*(.+?)\s*\.(?=\s|\n|$)', c)
    if mt: out['top'] = split_notes(mt.group(1))
    if mm: out['middle'] = split_notes(mm.group(1))
    if mb: out['base'] = split_notes(mb.group(1))
    if not (mt or mm or mb):
        m = re.search(r'[Кк]омпозиция аромата включает ноты:\s*(.+?)\.', c)
        if m:
            out['notes'] = split_notes(m.group(1)); out['flat'] = True
    m = re.search(r'аромат для (женщин и мужчин|мужчин и женщин|женщин|мужчин)', c)
    if m:
        g = m.group(1)
        out['gender'] = 'unisex' if ('и мужчин' in g or 'и женщин' in g) else ('female' if g == 'женщин' else 'male')
    m = re.search(r'принадлежит к группе (?:ароматов\s+)?([^.]+?)\.', c)
    if m: out['family'] = re.sub(r'\s*ароматов\s*$', '', m.group(1).strip())
    m = re.search(r'выпущен в (\d{4})', c)
    if m: out['year'] = int(m.group(1))
    m = re.search(r'Парфюмер:\s*([^\n.]+)', c)
    if not m: m = re.search(r'(?:был|были) создан[аы]?\s+([^.]+?)\s*\.', c)
    if m: out['perfumer'] = m.group(1).strip()
    m = re.search(r'(\d[.,]\d{1,2})\s*(?:из 5|из пяти|голос)', c)
    if not m: m = re.search(r'рейтинг[^\d]{0,20}(\d[.,]\d{1,2})', c)
    if m: out['rating'] = float(m.group(1).replace(',', '.'))
    acc = parse_accords_ru(c)
    if acc: out['accords'] = acc
    return out

ACC_EN2RU = {
 'woody': 'древесный', 'sweet': 'сладкий', 'warm spicy': 'теплый пряный', 'citrus': 'цитрусовый',
 'powdery': 'пудровый', 'fresh spicy': 'свежий пряный', 'musky': 'мускусный', 'green': 'зеленый',
 'amber': 'амбровый', 'floral': 'цветочный', 'fruity': 'фруктовый', 'vanilla': 'ванильный',
 'aromatic': 'ароматический', 'fresh': 'свежий', 'rose': 'розовый', 'earthy': 'землистый',
 'patchouli': 'пачулиевый', 'chocolate': 'шоколад', 'balsamic': 'бальзамический',
 'white floral': 'белые цветы', 'yellow floral': 'желтые цветы', 'soft spicy': 'мягкий пряный',
 'nutty': 'ореховый', 'honey': 'медовый', 'tobacco': 'табачный', 'leather': 'кожаный',
 'smoky': 'дымный', 'animalic': 'животный', 'aquatic': 'акватический', 'ozonic': 'озоновый',
 'marine': 'морской', 'woody spicy': 'древесный пряный', 'lactonic': 'лактонный',
 'resiny': 'смолистый', 'incense': 'ладан',
}
AQUA = {'aquatic', 'marine', 'ozonic', 'акватический', 'морской', 'озоновый'}
FLORAL = {'floral', 'white floral', 'rose', 'yellow floral', 'iris', 'violet',
          'цветочный', 'белые цветы', 'розовый', 'желтые цветы', 'ирис'}
ORIENT = {'amber', 'animalic', 'smoky', 'balsamic', 'oud', 'амбровый', 'животный', 'дымный', 'бальзамический', 'удовый'}
GOURM = {'vanilla', 'lactonic', 'caramel', 'honey', 'rum', 'chocolate',
         'ванильный', 'лактонный', 'карамельный', 'медовый', 'ромовый', 'какао'}
WOODY = {'woody', 'patchouli', 'earthy', 'mossy', 'древесный', 'пачулиевый', 'землистый', 'мшистый'}
FRESH = {'citrus', 'fresh', 'green', 'herbal', 'цитрусовый', 'свежий', 'зеленый', 'травяной'}

FAMILY2DIR = (('восточн', 'восточный'), ('oriental', 'восточный'),
              ('цветочн', 'цветочный'), ('floral', 'цветочный'),
              ('древесн', 'древесный'), ('woody', 'древесный'),
              ('фужерн', 'фужерный'), ('fougere', 'фужерный'), ('fougère', 'фужерный'),
              ('шипр', 'шипр'), ('chypre', 'шипр'),
              ('кожан', 'кожаный'), ('leather', 'кожаный'),
              ('гурман', 'гурманский'), ('gourmand', 'гурманский'),
              ('свеж', 'свежий'), ('fresh', 'свежий'), ('цитрусов', 'свежий'), ('citrus', 'свежий'),
              ('ароматическ', 'фужерный'), ('aromatic', 'фужерный'))

def dir_from_family(fam):
    f = (fam or '').lower()
    for k, d in FAMILY2DIR:
        if k in f:
            return d
    return None

def direction_of(accords, family=None):
    d = dir_from_family(family)
    if d:
        return d
    a = set(x.lower() for x in accords)
    if (a & AQUA) and not (a & FLORAL): return 'свежий'
    if (a & {'leather', 'tobacco', 'кожаный', 'табачный'}): return 'кожаный'
    if (a & ORIENT) or (a & {'warm spicy', 'soft spicy', 'теплый пряный', 'мягкий пряный'}): return 'восточный'
    if a & GOURM: return 'гурманский'
    if (a & FLORAL) or 'powdery' in a or 'пудровый' in a: return 'цветочный'
    if 'aromatic' in a or 'herbal' in a or 'ароматический' in a: return 'фужерный'
    if a & WOODY: return 'древесный'
    if (a & FRESH) or 'fruity' in a or 'мускусный' in a or 'musky' in a: return 'свежий'
    return 'другое'

# ---------------- fetching ----------------
class Rate:
    def __init__(self, dmin, dmax):
        self.delay = (dmin + dmax) / 2
        self.dmin, self.dmax = dmin, dmax
        self.streak = 0

    def sleep(self):
        d = self.delay * random.uniform(0.8, 1.3)
        if random.random() < 0.02:
            d += random.uniform(30, 90)
        time.sleep(d)

    def ok(self):
        self.streak += 1
        if self.streak % 25 == 0:
            self.delay = max(self.dmin * 0.75, self.delay * 0.95)

    def backoff(self):
        self.streak = 0
        self.delay = min(120.0, max(self.delay * 2, self.dmax))

def fetch(url, rate):
    req = urllib.request.Request(JINA + url, headers={'User-Agent': UA})
    try:
        r = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            wait = int(e.headers.get('retry-after') or 0) or 120
            rate.backoff()
            log(f'429 — pause {wait}s (delays up to {rate.delay:.0f}s)')
            time.sleep(wait)
            return None, 'retry429'
        if e.code in (403, 404):
            return None, f'http{e.code}'
        raise
    rem = r.headers.get('x-ratelimit-remaining')
    body = r.read().decode('utf8', 'replace')
    if rem is not None and rem.isdigit() and int(rem) <= 2:
        log('jina: quota remaining <= 2 — pause 65s')
        time.sleep(65)
    return body, 'ok'

def slug_of(url):
    m = re.search(r'/perfume/([^/]+/[^/]+?)-\d+\.html', url)
    return m.group(1) if m else ''

def flat_record(pid, url, brand, name, p, src):
    accs = p.get('accords') or []
    accs_ru = [ACC_EN2RU.get(a, a) if src != 'ru' else a for a in accs]
    return {
        'id': pid, 'url': url, 'brand': brand, 'name': name, 'slug': slug_of(url),
        'collection': '', 'year': p.get('year'), 'gender': p.get('gender', ''),
        'family': p.get('family', ''), 'direction': direction_of(accs_ru if src == 'ru' else accs, p.get('family')),
        'perfumers': [x.strip() for x in re.split(r',\s*|\s+и\s+', p['perfumer']) if x.strip()] if p.get('perfumer') else [],
        'top_notes': p.get('top', []), 'middle_notes': p.get('middle', []),
        'base_notes': p.get('base', []), 'flat_notes': p.get('notes', []),
        'accords': accs, 'accords_ru': accs_ru,
        'rating_avg': p.get('rating'), 'rating_votes': 0,
        'fetched_at': now(), 'source': src, 'parse_ok': int(has_notes(p)),
    }

def process(con, pid, url, brand, name, rate):
    c, st = fetch(url, rate)
    if c is None:
        if st == 'retry429':
            con.execute("UPDATE pages SET status='retry', attempts=attempts+1 WHERE id=?", (pid,))
        else:
            con.execute("UPDATE pages SET status='failed', attempts=attempts+1, error=? WHERE id=?", (st, pid))
        con.commit()
        return False
    p, src = parse_com(c), 'com'
    if not has_notes(p) or not validate(c, brand, name):
        ru_url = url.replace('fragrantica.com/', 'fragrantica.ru/')
        rate.sleep()
        c2, st2 = fetch(ru_url, rate)
        if c2 and st2 == 'ok':
            p2 = parse_ru(c2)
            if has_notes(p2) and validate(c2, brand, name):
                merged = dict(p)
                for k, v in p2.items():
                    if not merged.get(k):
                        merged[k] = v
                p, src = merged, 'ru' if not has_notes(parse_com(c)) else 'com+ru'
                c = c2
            elif has_notes(p2) and not p:
                p, src, c = p2, 'ru_mismatch', c2
    ok = has_notes(p) and 'mismatch' not in src
    con.execute('INSERT OR REPLACE INTO raw(id,content,source,fetched_at) VALUES(?,?,?,?)', (pid, c, src, now()))
    rec = flat_record(pid, url, brand, name, p, src)
    with open(UPDATES, 'a') as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(',', ':')) + '\n')
    con.execute("UPDATE pages SET status=?, fetched_at=?, parse_ok=?, attempts=attempts+1, error='' WHERE id=?",
                ('done' if ok else 'mismatch', now(), int(ok), pid))
    con.commit()
    if ok:
        rate.ok()
    return ok

# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--seed')
    ap.add_argument('--discover-cdx', action='store_true')
    ap.add_argument('--urls')
    ap.add_argument('--refresh')
    ap.add_argument('--refresh-new', action='store_true')
    ap.add_argument('--demo', action='store_true')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--max-minutes', type=float, default=0)
    ap.add_argument('--min-delay', type=float, default=4.0)
    ap.add_argument('--max-delay', type=float, default=9.0)
    ap.add_argument('--stats', action='store_true')
    args = ap.parse_args()

    con = db()
    if args.seed:
        log(f'seeded {seed_snapshot(con, args.seed)} ids from snapshot')
        return
    if args.urls:
        a, r = add_urls(con, args.urls)
        log(f'--urls: +{a} new, {r} marked for refresh')
    if args.refresh:
        ids = [int(x) for x in re.split(r'[,\s]+', args.refresh.strip()) if x]
        for i in ids:
            con.execute("UPDATE pages SET status='refresh' WHERE id=? AND status!='done'", (i,))
        con.commit()
        log(f'marked for refresh: {ids}')
    if args.demo:
        for i in (25252, 9828, 1):
            con.execute("UPDATE pages SET status='refresh' WHERE id=?", (i,))
        con.commit()
        log('demo: refresh 25252 (Journey Woman), 9828 (Aventus), 1 (Orange Tonic)')
    if args.discover_cdx:
        discover_cdx(con)
    if args.stats:
        stats(con)
        return
    if not (args.refresh_new or args.demo or args.refresh or con.execute(
            "SELECT 1 FROM pages WHERE status IN ('new','refresh','retry') LIMIT 1").fetchone()):
        log('nothing to fetch (use --refresh-new / --refresh IDS / --discover-cdx / --demo)')
        return

    rate = Rate(args.min_delay, args.max_delay)
    t0 = time.time()
    q = ("SELECT id,url,brand,name FROM pages WHERE status IN ('new','refresh','retry') AND attempts<6 "
         "ORDER BY CASE WHEN status='new' THEN 1 ELSE 0 END, id")
    if args.limit:
        q += f' LIMIT {args.limit}'
    rows = con.execute(q).fetchall()
    log(f'queue: {len(rows)} pages, starting delay ~{rate.delay:.1f}s')
    done = fail = 0
    try:
        for pid, url, brand, name in rows:
            if args.max_minutes and (time.time() - t0) / 60 > args.max_minutes:
                log(f'time limit {args.max_minutes} min — stopping at {done} pages')
                break
            rate.sleep()
            ok = process(con, pid, url, brand, name, rate)
            done += 1 if ok else 0
            fail += 0 if ok else 1
            n_done = con.execute("SELECT count(*) FROM pages WHERE status='done'").fetchone()[0]
            if (done + fail) % 10 == 0:
                log(f'progress: total done={n_done}, run ok={done} fail={fail}, delay={rate.delay:.1f}s')
    except KeyboardInterrupt:
        log('interrupted by user')
    con.commit()
    stats(con)
    log(f'run summary: ok={done}, fail={fail}, time {(time.time()-t0)/60:.1f} min')

if __name__ == '__main__':
    main()