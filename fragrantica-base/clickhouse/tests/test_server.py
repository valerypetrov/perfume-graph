"""Server regression and contract tests (feature #1, Claude review).

Five fix cycles landed without a single automated check. These pin the
invariants those cycles keep re-breaking: the cache/refresh generation
guard, LRU bounds and TTL, the shared search WHERE, the recommender's
neg= rules (feature #4), the batch endpoint's shape (feature #3), the
trending sort contract (feature #2), the CSV formula guard and the
playground validator's table wall.

Open Part-1 P2 findings are pinned where they are unit-testable:
#5 edge-direction divergence (force vs cloud) and #8 validator JOIN
bypass + unmapped CH 497. The xfail markers are strict — when a fix
lands they turn into XPASS failures, reminding us to drop the marker.
#6 (fingerprint NULL skip) and #7 (gzip mtime) live in the pack
pipeline and have no unit-testable surface yet.

Run:  uv run --with pytest pytest tests/test_server.py -v
  or: python3 -m pytest tests/test_server.py -v   (where pytest exists)
"""
import inspect
import os
import re
import sys
import threading

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import graph_server as gs


@pytest.fixture(autouse=True)
def _isolate():
    """Every test gets a clean cache slate and the real ch() back."""
    orig_ch = gs.ch
    gs._agg_cache.clear()
    gs._item_cache.clear()
    yield
    gs.ch = orig_ch
    gs._agg_cache.clear()
    gs._item_cache.clear()


class FakeCH:
    """Records every SQL string; answers from (substring, rows) rules."""

    def __init__(self, rules=()):
        self.rules = list(rules)
        self.calls = []

    def __call__(self, sql):
        self.calls.append(sql)
        for pat, rows in self.rules:
            if pat in sql:
                return [dict(r) for r in rows]
        return []


def _node(i):
    """A TOP_COLS-shaped row for _force_payload's node query."""
    row = {k: None for k in ('brand', 'name', 'year', 'gender', 'dir', 'family',
                             'perfumers', 'top', 'mid', 'base', 'flat', 'acc',
                             'rating', 'rvotes', 'have', 'had', 'want', 'votes')}
    row['id'] = i
    return row


# ---------------------------------------------------------------- pure logic

def test_dig_length_cap():
    assert gs._dig('1234567890') is True          # len 10 boundary
    assert gs._dig('12345678901') is False        # len 11 -> rejected
    assert gs._dig('²') is False                   # isdigit but not ascii
    assert gs._dig('') is False
    assert gs._dig('abc') is False
    assert gs._dig(123) is False                   # non-str


def test_wilson_monotonic():
    assert gs._wilson(0, 0) == 0.0
    assert gs._wilson(20, 5) > gs._wilson(2, 5)   # more agreement -> higher
    assert gs._wilson(10, 1) > gs._wilson(10, 9)  # down-votes drag it down


# ------------------------------------------------------------ cache races

def test_cached_generation_guard():
    """A refresh landing mid-build must not publish the stale value
    (review-9 P2-1) — the value still reaches the caller."""
    started, release = threading.Event(), threading.Event()
    box = {}

    def slow():
        started.set()
        release.wait(5)
        return 'STALE-VAL'

    def run():
        box['v'] = gs.cached('snap-race-test', slow)

    t = threading.Thread(target=run)
    t.start()
    assert started.wait(5)
    gs._do_refresh()                 # bumps _cache_gen, clears caches
    release.set()
    t.join(5)
    assert box['v'] == 'STALE-VAL'
    assert 'snap-race-test' not in gs._agg_cache


def test_bounded_generation_guard():
    started, release = threading.Event(), threading.Event()
    box = {}

    def slow():
        started.set()
        release.wait(5)
        return 'STALE-VAL'

    t = threading.Thread(target=lambda: box.setdefault('v', gs._bounded('race-k', 300, slow)))
    t.start()
    assert started.wait(5)
    gs._do_refresh()
    release.set()
    t.join(5)
    assert box['v'] == 'STALE-VAL'
    assert 'race-k' not in gs._item_cache


def test_bounded_lru_eviction():
    for i in range(gs.ITEM_CACHE_MAX + 1):
        gs._bounded('k%d' % i, 300, lambda i=i: i)
    assert len(gs._item_cache) == gs.ITEM_CACHE_MAX
    assert 'k0' not in gs._item_cache                       # oldest evicted
    assert ('k%d' % gs.ITEM_CACHE_MAX) in gs._item_cache    # newest kept


def test_bounded_ttl_expiry():
    n = [0]

    def fn():
        n[0] += 1
        return n[0]

    assert gs._bounded('ttl-k', 0, fn) == 1
    assert gs._bounded('ttl-k', 0, fn) == 2                 # expired -> rebuild
    assert n[0] == 2


# ------------------------------------------------------- feature #3 batch

def test_perfume_batch_shape():
    fake = FakeCH([('FROM fragrances', [
        {'id': 3, 'brand': 'Givenchy', 'name': 'Amarige'},
        {'id': 4, 'brand': 'Givenchy', 'name': 'Organza'},
    ])])
    gs.ch = fake
    r = gs.get_perfume_batch(['3', '4', '999999999'])
    assert set(r['items']) == {3, 4}
    assert r['items'][3]['name'] == 'Amarige'
    assert r['missing'] == [999999999]
    assert gs.get_perfume_batch([]) == {'items': {}, 'missing': []}
    # one query for the whole batch, not one per id
    assert len(fake.calls) == 1


# ------------------------------------------------- feature #4 recommender

def _rec_fake():
    """X=100: agreed pos edge from seed 3 AND agreed neg edge from 9.
    W=200: pos edge only.  Z=300: neg-only anchor -> must be dropped."""
    return FakeCH([
        ('fragrance_similar', [
            {'src': 3, 'oid': 100, 'up': 20, 'down': 5},
            {'src': 9, 'oid': 100, 'up': 15, 'down': 2},
            {'src': 3, 'oid': 200, 'up': 12, 'down': 1},
            {'src': 9, 'oid': 300, 'up': 12, 'down': 1},
        ]),
        ('FROM fragrances', [
            {'id': 100, 'brand': 'B1', 'name': 'X', 'year': 2020, 'rating': 4.0, 'votes': 100},
            {'id': 200, 'brand': 'B2', 'name': 'W', 'year': 2021, 'rating': 4.2, 'votes': 90},
            {'id': 300, 'brand': 'B3', 'name': 'Z', 'year': 2019, 'rating': 3.9, 'votes': 80},
        ]),
    ])


def test_recommend_neg_drops_unanchored():
    gs.ch = _rec_fake()
    out = gs.build_recommend([3], [9])
    ids = [r['id'] for r in out]
    assert 300 not in ids                 # neg-only anchor -> dropped
    assert 100 in ids and 200 in ids


def test_recommend_neg_demotes_and_in_pos_only():
    gs.ch = _rec_fake()
    out = gs.build_recommend([3], [9])
    order = [r['id'] for r in out]
    by = {r['id']: r for r in out}
    # W (pos-only) outscores X (pos+neg): the -120 demotion inverts them
    assert order.index(200) < order.index(100)
    # 'in' cites positive anchors only — never the disliked seed
    assert by[100]['in'] == [3]
    assert all(9 not in r['in'] for r in out)


def test_recommend_compat_without_neg():
    """neg=() keeps the pre-feature-#4 behaviour: every agreed anchor counts."""
    fake = FakeCH([
        ('fragrance_similar', [
            {'src': 3, 'oid': 100, 'up': 20, 'down': 5},
            {'src': 3, 'oid': 200, 'up': 12, 'down': 1},
        ]),
        ('FROM fragrances', [
            {'id': 100, 'brand': 'B1', 'name': 'X', 'year': 2020, 'rating': 4.0, 'votes': 100},
            {'id': 200, 'brand': 'B2', 'name': 'W', 'year': 2021, 'rating': 4.2, 'votes': 90},
        ]),
    ])
    gs.ch = fake
    out = gs.build_recommend([3])
    assert {r['id'] for r in out} == {100, 200}
    assert all(r['in'] == [3] for r in out)


# ------------------------------------------------- feature #2 trending

def test_sort_sql_covers_dropdown():
    """Every sort= value the search dropdown offers must exist server-side
    (or be a documented best/loved special case) — a dropdown/server drift
    would 400 the whole sort axis."""
    html = open(os.path.join(os.path.dirname(HERE), 'search-template.html'),
                encoding='utf-8').read()
    m = re.search(r'<select id="sort".*?</select>', html, re.DOTALL)
    assert m, 'sort dropdown not found in search-template.html'
    opts = re.findall(r'<option value="([a-z]+)"', m.group(0))
    assert opts, 'no options parsed'
    for v in opts:
        assert v in gs.SORT_SQL or v in ('best', 'loved'), v


def test_trending_floor_and_ratio():
    s = gs.SORT_SQL['trending']
    assert 'rating_votes >= 100' in s                    # vote floor
    assert 'recent_magnitude / (popularity + 1000)' in s  # riser ratio
    assert s.endswith('DESC, id ASC')                     # deterministic


# ------------------------------------------------- sibling count contract

def test_sibling_builders_share_where():
    """search / result_stats / relax must build their WHERE through the
    shared gate chain (_search_where, or _search_count which wraps it —
    review-9 P1-3) — a hand-rolled copy is exactly the drift the count
    gate (search total = result_stats = CSV rows) exists to catch."""
    for name in ('build_search', 'build_result_stats', 'build_relax'):
        body = inspect.getsource(getattr(gs, name))
        assert '_search_where(' in body or '_search_count(' in body, name


# ------------------------------------------------------- CSV formula guard

def test_csv_formula_guard():
    fake = FakeCH([('FROM fragrances', [
        {'id': 1, 'name': '=CMD|calc', 'brand': '+1', 'dir': 'восточный'},
        {'id': 2, 'name': '@mention', 'brand': '-1', 'dir': 'Fresh'},
    ])])
    gs.ch = fake
    csv_text, _trunc = gs.build_csv({})
    assert "'=CMD|calc" in csv_text      # Excel formula neutralised
    assert "'+1" in csv_text
    assert "'@mention" in csv_text
    assert "'-1" in csv_text
    assert 'Oriental' in csv_text         # dir translated like the UI
    assert '=CMD' not in csv_text.replace("'=CMD", '')  # only the prefixed form


# ------------------------------------------------------- edge rule (#5)

def test_force_edge_rule_total_then_up():
    """_force_payload keeps, per pair, the row with max (up+down, up)."""
    fake = FakeCH([
        ('FROM fragrances WHERE', [_node(1), _node(2), _node(3), _node(4)]),
        ('fragrance_similar', [
            # pair (1,2): tie on total (12 = 12) -> higher up wins -> (10, 2)
            {'id': 1, 'similar_id': 2, 'up': 10, 'down': 2},
            {'id': 2, 'similar_id': 1, 'up': 3, 'down': 9},
            # pair (3,4): total wins over up -> (1, 6)
            {'id': 3, 'similar_id': 4, 'up': 5, 'down': 1},
            {'id': 4, 'similar_id': 3, 'up': 1, 'down': 6},
        ]),
    ])
    gs.ch = fake
    p = gs._force_payload([1, 2, 3, 4], 4)
    # edge endpoints are NODE INDICES (nodes order = [1, 2, 3, 4] -> 0..3)
    edges = {(a, b): (up, down) for a, b, up, down in p['edges']}
    assert edges[(0, 1)] == (10, 2)
    assert edges[(2, 3)] == (1, 6)


def test_cloud_edge_rule_divergence_known():
    """Part 1 #5 (OPEN): cloud aggregates per pair with max(up_votes) while
    _force_payload keeps max (up+down, up) — on pairs where the louder-total
    edge is not the highest-up edge the two views disagree (1,100 live).
    Pin both rules; when #5 unifies them, update this test."""
    assert 'max(up_votes) AS v' in gs.EDGE_ALL_SQL
    src = inspect.getsource(gs._force_payload)
    assert "(e['up'] + e['down'], e['up'])" in src


# ------------------------------------------------- playground validator

@pytest.mark.parametrize('q', [
    'SELECT * FROM numbers_mt(1000000)',
    'SELECT * FROM generate_series(1, 10)',
    "SELECT * FROM merge('db', 't*')",
    'SELECT * FROM view(fragrances)',
    "SELECT * FROM cluster('c', fragrances)",
    'SELECT * FROM memory(fragrances)',
    "SELECT * FROM fragrances WHERE name = remote('h', t)",
])
def test_validator_blocks_bad_functions(q):
    assert gs.validate_playground_sql(q) is not None


@pytest.mark.parametrize('q', [
    'SELECT id, brand FROM fragrances LIMIT 10',
    "SELECT * FROM fragrances WHERE name = 'update x; drop table y'",
    'WITH x AS (SELECT 1 AS one) SELECT * FROM x',
])
def test_validator_allows_good_queries(q):
    assert gs.validate_playground_sql(q) is None


@pytest.mark.xfail(strict=True, reason='Part 1 #8: JOIN targets are not table-scanned')
def test_validator_blocks_join_table_function():
    assert gs.validate_playground_sql(
        'SELECT * FROM fragrances JOIN numbers_mt(1000000) USING (id)') is not None


@pytest.mark.xfail(strict=True, reason='Part 1 #8: ARRAY JOIN targets slip through')
def test_validator_blocks_array_join_table_function():
    assert gs.validate_playground_sql(
        'SELECT * FROM fragrances ARRAY JOIN numbers_mt(3) AS n') is not None


@pytest.mark.xfail(strict=True, reason='Part 1 #8: CH 497 unmapped -> raw text leaks to client')
def test_validator_err_map_covers_497():
    assert 497 in gs._PG_ERR_MAP


# --------------------------------------------- feature #5 composition fallback

def test_content_similar_mapping():
    fake = FakeCH([('FROM fragrances', [
        {'id': 10, 'brand': 'B', 'name': 'X', 'year': 2020, 'rating': 4.1, 'sc': 11.7123},
    ])])
    gs.ch = fake
    out = gs.content_similar(3)
    assert out == [{'id': 10, 'brand': 'B', 'name': 'X', 'year': 2020,
                    'rating': 4.1, 'sc': 11.71}]
    sql = fake.calls[0]
    assert 'uniqExact(id)' in sql        # idf bucket counts over full catalogue
    assert 'DISTINCT' in sql             # deduped elements (cooc_edges parity)
    assert 'LIMIT 6' in sql              # top-k per node, same as cooc_edges


def test_content_similar_empty():
    gs.ch = FakeCH([])
    assert gs.content_similar(999999) == []