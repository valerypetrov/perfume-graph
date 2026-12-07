#!/usr/bin/env python3
"""Flatten the nested Fragrantica dump into ClickHouse-ready JSONL.

Reads  : download/perfumes.jsonl   (nested dump, ~556 MB, 140 228 records)
Writes : <out>/fragrances.jsonl    (flat records, matches clickhouse/schema.sql)
         <out>/similar.jsonl       (id, similar_id, kind, up_votes, down_votes)

Get the dump first with download_dataset.sh.

`family` and `direction` are derived heuristics, calibrated against the
2026-09-19 snapshot (>99.9% agreement). A family keyword wins by olfactive
priority (fougere > oriental > chypre > woody > gourmand > aquatic/citrus >
floral > fruity > aromatic); when the description carries no recognizable
family, the accord set decides instead. The EN->RU accord labels are shared
with fragrantica_scrape.py so both pipelines emit identical accords_ru.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fragrantica_scrape import ACC_EN2RU  # EN->RU accord labels (data, shared)

SRC = os.path.join(HERE, 'download', 'perfumes.jsonl')
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, 'clickhouse')

# "X by Y is a <family> fragrance" — letters/hyphens/spaces only, so a run-on
# marketing sentence never leaks into the field (31/140228 vs snapshot).
FAMILY_RE = re.compile(r'\bis a ([A-Za-z][A-Za-z\- ]*?) fragrance\b')

# Family keyword -> direction, scanned in this order; first hit wins.
FAMILY_DIRECTION = (
    ('fougere', 'фужерный'), ('fougère', 'фужерный'),
    ('oriental', 'восточный'),
    ('chypre', 'шипр'),
    ('woody', 'древесный'),
    ('gourmand', 'гурманский'),
    ('aquatic', 'свежий'), ('marine', 'свежий'), ('ozonic', 'свежий'),
    ('citrus', 'свежий'),
    ('leather', 'кожаный'), ('tobacco', 'кожаный'),
    ('floral', 'цветочный'),
    ('fruity', 'свежий'),
    ('aromatic', 'фужерный'),
    ('vanilla', 'гурманский'),
    ('spicy', 'восточный'),
    ('green', 'свежий'),
    ('musk', 'древесный'),
    ('aldehyde', 'цветочный'),
    ('powdery', 'цветочный'),
)

AQUA = {'aquatic', 'marine', 'ozonic', 'акватический', 'морской', 'озоновый'}
FLORAL = {'floral', 'white floral', 'rose', 'yellow floral', 'iris', 'violet',
          'цветочный', 'белые цветы', 'розовый', 'желтые цветы', 'ирис'}
ORIENT = {'amber', 'animalic', 'smoky', 'balsamic', 'oud',
          'амбровый', 'животный', 'дымный', 'бальзамический', 'удовый'}
GOURM = {'vanilla', 'lactonic', 'caramel', 'honey', 'rum', 'chocolate',
         'ванильный', 'лактонный', 'карамельный', 'медовый', 'ромовый', 'какао'}
WOODY = {'woody', 'patchouli', 'earthy', 'mossy',
         'древесный', 'пачулиевый', 'землистый', 'мшистый'}
FRESH = {'citrus', 'fresh', 'green', 'herbal',
         'цитрусовый', 'свежий', 'зеленый', 'травяной'}


def direction_of(accords, family=None):
    """Direction from the olfactive family, falling back to the accord set."""
    fam = (family or '').lower()
    for kw, d in FAMILY_DIRECTION:
        if kw in fam:
            return d
    a = {x.lower() for x in accords if isinstance(x, str)}
    if (a & AQUA) and not (a & FLORAL):
        return 'свежий'
    if a & {'leather', 'tobacco', 'кожаный', 'табачный'}:
        return 'кожаный'
    if (a & ORIENT) or (a & {'warm spicy', 'soft spicy', 'теплый пряный', 'мягкий пряный'}):
        return 'восточный'
    if a & GOURM:
        return 'гурманский'
    if (a & FLORAL) or 'powdery' in a or 'пудровый' in a:
        return 'цветочный'
    if 'aromatic' in a or 'herbal' in a or 'ароматический' in a:
        return 'фужерный'
    if a & WOODY:
        return 'древесный'
    if (a & FRESH) or 'fruity' in a or 'мускусный' in a or 'musky' in a:
        return 'свежий'
    return 'другое'


def hist_map(h):
    """[{bucket,count},...] -> {"1":n,...,"5":n}"""
    return {str(b['bucket']): b['count'] for b in (h or []) if b.get('bucket') is not None}


def avg2(d):
    v = (d or {}).get('average')
    return round(v, 2) if v else None   # 0 or missing -> NULL (matches snapshot)


def note_names(lst):
    return [n['name'] for n in (lst or []) if isinstance(n, dict) and n.get('name')]


def flatten(rec):
    desc = rec.get('description') or ''
    m = FAMILY_RE.search(desc)
    family = m.group(1).strip() if m else ''
    accords = [a['name'] for a in (rec.get('accords') or []) if a.get('name')]
    notes = rec.get('notes') or {}
    tiered = notes.get('tiered') or {}
    rating = rec.get('rating') or {}
    rh = hist_map(rating.get('histogram'))
    long_ = rec.get('longevity') or {}
    sil = rec.get('sillage') or {}
    pv = rec.get('price_value') or {}
    rel = rec.get('relation') or {}
    pop = rec.get('popularity') or {}
    meta = rec.get('meta') or {}
    return {
        'id': rec['id'],
        'url': rec.get('url'),
        'brand': rec.get('brand'),
        'name': rec.get('name'),
        'slug': rec.get('slug'),
        'collection': rec.get('collection') or '',
        'year': rec.get('year'),
        'gender': rec.get('gender'),
        'family': family,
        'direction': direction_of(accords, family),
        'perfumers': [p['name'] for p in (rec.get('perfumers') or []) if p.get('name')],
        'top_notes': note_names(tiered.get('top')),
        'middle_notes': note_names(tiered.get('middle')),
        'base_notes': note_names(tiered.get('base')),
        'flat_notes': note_names(notes.get('flat')),
        'accords': accords,
        'accords_ru': [ACC_EN2RU.get(a, a) for a in accords],
        'rating_avg': avg2(rating),
        'rating_votes': sum(rh.values()),
        'rating_hist': rh,
        'longevity_avg': avg2(long_),
        'longevity_hist': hist_map(long_.get('histogram')),
        'sillage_avg': avg2(sil),
        'sillage_hist': hist_map(sil.get('histogram')),
        'price_value_avg': avg2(pv),
        'price_value_hist': hist_map(pv.get('histogram')),
        'have': rel.get('have'),
        'had': rel.get('had'),
        'want': rel.get('want'),
        'people': rec.get('people'),
        'seasons': rec.get('seasons') or {},
        'community_gender': rec.get('community_gender') or {},
        'daypart': rec.get('daypart') or {},
        'popularity': pop.get('magnitude'),
        'compound_magnitude': pop.get('compound_magnitude'),
        'recent_magnitude': pop.get('recent_magnitude'),
        'last_comment_at': pop.get('last_comment_at'),
        'scraped_at': meta.get('scraped_at'),
        'description': desc,
    }


def edges(rec):
    out = []
    sim = rec.get('similar') or {}
    for it in (sim.get('reminds_me_of') or []):
        if it.get('id') is not None:
            out.append({'id': rec['id'], 'similar_id': it['id'], 'kind': 'reminds',
                        'up_votes': it.get('up_votes') or 0,
                        'down_votes': it.get('down_votes') or 0})
    for it in (sim.get('also_liked') or []):
        if it.get('id') is not None:
            out.append({'id': rec['id'], 'similar_id': it['id'], 'kind': 'also_liked',
                        'up_votes': 0, 'down_votes': 0})
    return out


def main():
    if not os.path.exists(SRC):
        sys.exit(f'no {SRC} — run download_dataset.sh first')
    os.makedirs(OUT, exist_ok=True)
    nf = ns = 0
    with open(SRC, encoding='utf-8') as fin, \
         open(os.path.join(OUT, 'fragrances.jsonl'), 'w', encoding='utf-8') as ff, \
         open(os.path.join(OUT, 'similar.jsonl'), 'w', encoding='utf-8') as sf:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            ff.write(json.dumps(flatten(rec), ensure_ascii=False) + '\n')
            nf += 1
            for e in edges(rec):
                sf.write(json.dumps(e, ensure_ascii=False) + '\n')
                ns += 1
    print(f'fragrances: {nf}   similar edges: {ns}   -> {OUT}')


if __name__ == '__main__':
    main()