# Roadmap — dataset audit & feature plan

Audit date: 2026-12-08 · snapshot: 2026-09-19 · corpus: 140,228 fragrances,
2,469,586 similarity edges.

## 1. Dataset audit findings

### Coverage (non-empty / non-zero, of 140,228)

| field | rows | % |
|---|---|---|
| brand / name / seasons / gender-map / daypart | 140,228 | 100% |
| description > 50 chars | 140,118 | 99.9% |
| accords (+ ru) | 137,437 | 98% |
| popularity / compound / recent magnitude | 135,631 | 96.7% |
| want / have / had / people | 134,898 / 121,729 / 101,739 / 121,232 | 86–96% |
| rating (+ votes) | 121,232 | 86% |
| family | 122,437 | 87% (563 distinct, long tail + junk) |
| year | 114,961 | 82% (min real 1937, p1 1937, p99 2026, one 2027, one "20") |
| longevity / sillage / price_value | ~113k / ~115k / ~106k | ~80% |
| top / middle / base notes (pyramid) | ~98.8k | 70% |
| flat_notes | 38,637 | 27.5% |
| perfumers | 53,017 | 38% |
| collection | 58,990 | 42% (8,243 distinct, mostly dupe-line labels) |
| last_comment_at | 81,631 | 58% |

### Histogram maps (already in schema, unused by UI)

`rating_hist`, `longevity_hist`, `sillage_hist`, `price_value_hist` are
`Map(String, UInt32)` with keys "1".."5" and vote counts per bucket —
ready-made distribution bars for detail modal and compare mode.
Example: `{'1':136,'2':1734,'3':364,'4':3677,'5':3340}`.

### Similarity graph structure

| fact | value |
|---|---|
| reminds edges (with votes) | 747,774 — up_votes median 2, p90 18, p99 153, max 6,141 |
| also_liked edges | 1,721,812 — **all zero-vote** (Fragrantica doesn't count them) |
| nodes with ≥1 edge | 110,611 (79%) |
| reminds edges crossing direction boundary | 463,660 = **62%** |
| reminds edges with down_votes > up_votes | 216,274 = **29%** (contested) |
| consensus ratio up/(up+down), ≥5 votes | p10 0.36 · median 0.50 · p90 0.82 |
| max out-degree (reminds) | 40 — no super-hubs, force layout stays gentle |
| bridge perfumes (edges to ≥2 directions, up≥3) | 39,476; 55 touch all 9 directions |

Implications:
1. Direction clusters hide most of the true similarity structure (62% cross).
2. Vote sum hides agreement quality: 29% of edges are majority-disagreed.
   Consensus = up/(up+down) is a first-class signal, currently unused.
3. also_liked edges are weightless — keep them out of weighted layouts,
   optionally usable as faint "context" links.

### Raw scrape extras (download/perfumes.jsonl, 555 MB)

- `ai_summary: {pros: [{text, up_votes, down_votes}], cons: [...]}` — present
  on 100% of rows, non-empty on ~35%, ~5 items each side. Not yet imported.
- `similar: {reminds_me_of: [...], also_liked: [...]}` with per-edge votes —
  source of truth already imported into `fragrance_similar`.
- `relation: {have, had, want}` — imported.

### Data quirks to handle

- 1,514 duplicate slugs (same brand+name); keep max-votes row on display.
- `family` contains user-typed junk ("more masculine", "mouth-watering",
  "reinterpretation of the first") and a "new" tag (4,061 rows) — must be
  filtered/mapped before any family-based feature.
- year=20 artifact row; treat year<1900 as unknown.

## 2. Feature plan

### Phase B — graph v2

| id | feature | design |
|---|---|---|
| B1 | On-demand expansion | click node → `GET /api/neighbors?id=` returns top-30 reminds neighbors (up≥2, any direction) + node cols → client spawns satellite nodes around the clicked node with eased layout; walk the full 140k graph beyond top-500 |
| B2 | Color modes | direction (default) / rating (diverging) / year (sequential) / community votes / gender — all fields already in node payload, pure client-side recolor + legend |
| B3 | Edge semantics | width ∝ up_votes; optional "consensus only" filter (up>down); contested edges (down>up) dashed or muted |
| B4 | Bridge highlight | server computes `nbr_dirs` per top-500 node (join on reminds, up≥3); nodes with ≥3 directions get a halo ring |
| B5 | Search focus | graph-page search box → suggest → camera flies to node; if node outside current view, fetch single-node payload and add as isolated satellite |
| B6 | Accord layer | color by dominant olfactory family mapped from `family`/`accords` via keyword rules (citrus/green, floral, oriental/spicy, woody, fresh/aqua, gourmand, leather, chypre/fougère, musky); client-side |
| B7 | Feeling lucky | `GET /api/random` → random well-voted perfume → focus camera |
| B8 | Compare two nodes | ctrl/⌘-click second node → side-by-side panel: metrics, histogram bars (rating_hist etc.), notes pyramid, shared accords |

### Phase C — search v2

| id | feature | design |
|---|---|---|
| C1 | ai_summary import | side table `fragrance_ai(id, ai_pros, ai_cons)` as `Array(Tuple(String,UInt32,UInt32))`, built from raw JSONL via JSONEachRow insert; no table mutations, LEFT JOIN at serve time |
| C2 | Detail modal pros/cons | bars with vote counts, decant-style, top 5 each side |
| C3 | Pros/cons filter | facet over normalized pros/cons texts (group by lower(text), count) — "long-lasting", "offensive projection"… |
| C4 | Perfumer profiles | click perfumer chip → filtered results + header stats (works, avg shrunk rating, total votes, top house) |
| C5 | Result histograms | year + rating distribution of current result set (SVG bars, one aggregate query) |
| C6 | More-like-this chips | card hover/expand → 4 reminds neighbors as chips (one batched query per page of cards) |
| C7 | Compare mode | pick two → side-by-side metrics + histograms + shared/unique accords |
| C8 | Random + shortcuts | 🎲 button; `/` focuses search, Esc clears, ←/→ paginate |
| C9 | family facet | curated olfactory families (mapped, junk-filtered) as a new facet row |

### Phase D — polish

- D1 mobile adaptation for all new UI
- D2 performance: facet cache (60s TTL), CH indexes if hot queries slow
- D3 README + browser test pass
- D4 batched commits, push, URL verification

## 3. Design decisions

1. **Side table, not mutations** — `fragrance_ai` keeps `fragrances` clean and
   import idempotent; server LEFT JOINs only in `/api/perfume` and C3 facet.
2. **Consensus as first-class** — every reminds edge carries (up, down);
   layouts may weight by up_votes, filters may require up>down.
3. **Client-side recolor** — node payload already has rating/year/gender/
   family/accords; color modes need zero extra queries.
4. **Olfactory taxonomy** (from F&F practice): map Fragrantica families to
   ~9 sensory families (hesperidic/citrus, green, floral, oriental-spicy,
   woody, fresh-aquatic, gourmand, leather, chypre-fougère) + musky; junk
   families fall back to direction-based guess or "other".
5. **also_liked stays weightless** — never used for edge width; optional
   faint context links only, off by default.
6. **Expansion is additive** — satellites never replace the base top-500
   layout; "reset view" clears them.
