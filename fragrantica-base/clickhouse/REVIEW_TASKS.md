# Review remediation plan — coordination spec

Source document: `/Users/valerypetrov/perfume-graph-review.md` (reviewed 2026-12-08 against the
2026-09-19 snapshot). Line numbers in that doc refer to the Graph page's own script at review
time and may be stale — locate code by content (grep), not by line number.

This file is the coordination contract for the remediation wave. **Read your workstream section
and the Contracts section before editing anything.**

## Workstreams and file ownership (hard rule: never edit a file you do not own)

| Agent | Owns files | Scope |
|---|---|---|
| SRV | `fragrantica-base/clickhouse/graph_server.py`, `build_base_graph.py` | Server + data pipeline (priority fixes 1, 2, 9; CSV; API validation; HTTP hygiene) |
| SRCH | `fragrantica-base/clickhouse/search-template.html` | Search page (priority fix 3 + all Search items) |
| TA | `fragrantica-base/clickhouse/timeline-template.html`, `fragrantica-base/clickhouse/analytics-template.html` | Timeline + Analytics items |
| PARENT | `fragrantica-base/clickhouse/base-graph-template.html`, `base-graph.html` artifact | Graph page (priority fixes 1, 5–10 client side; all Graph items); artifact rebuild; all git commits |

Nobody except PARENT runs git commands. SRV may restart the server once, at the very end of its
work (`launchctl kickstart -k gui/501/com.perfume.graph`, then poll `/api/health` until ok).
Templates are read per-request — template edits go live on reload without restart.
`base-graph.html` (the built artifact) is rebuilt by PARENT only — SRV changes the build script
but must NOT run a full rebuild.

## Contracts (shared, binding)

### C1 — Deep links
- Search page state already lives in the hash as `#/?q=...` (parsed with `location.hash.match(/^#\/\?(.*)$/)`).
- NEW: `#/p/<id>` on Search opens the detail overlay for that perfume id (canonical form;
  `#/?p=<id>` is accepted on read as a legacy alias but never written). Opening pushes history
  (so browser Back closes the overlay instead of leaving the page); closing the overlay restores the
  previous hash. A Share button in the detail overlay copies `location.href`.
- Graph page: `#/p/<id>` selects/focuses that perfume (PARENT implements).
- Timeline "Notable launches" and Analytics perfume rows link to `/search#/p/<id>` (ids are
  already available: `/api/timeline` decades carry `notable[].id`; analytics rows carry `id`).
- Analytics ranked-list rows without an id keep `/search#/?q=...` — but the hash form is mandatory:
  `/search#/?q=...`, never `/search?q=...` (Search does not read bare query strings).

### C2 — Page bootstrap (identical snippet on all four templates)
1. Theme bootstrap, immediately AFTER the opening `<body>` tag (prevents the dark flash for
   light-theme users; the existing end-of-body applier stays and must remain idempotent):
   `<script>(function(){try{var t=localStorage.getItem('pgTheme');if(t!=='light'&&t!=='dark')t=(window.matchMedia&&matchMedia('(prefers-color-scheme: light)').matches)?'light':'dark';if(t==='light')document.body.classList.add('light');}catch(e){}})();</script>`
   Also change the late bootstrap's default from `|| 'dark'` to the same `prefers-color-scheme`
   check. Adapt the class target if a template keys the theme differently — the effect must be:
   no dark flash, and `prefers-color-scheme` honored when nothing is saved.
2. `<link rel="icon" href="/favicon.ico">` in `<head>` (SRV serves a real 16×16 icon).
3. Back button fallback — replace the bare `history.back()` onclick with:
   `if(history.length>1){history.back()}else{location.href='/'}`

### C3 — Shared palettes
- Gender (canonical = Graph page values; Analytics must adopt): female `#e07a9b`, male `#5b8dd9`,
  unisex `#9b7fd4`. Analytics light-theme variants: keep `--fem:#c0567f`, `--male:#3a6bb0`,
  add `--unisex:#7a5cc0` (verify ≥3:1 on white). Analytics currently paints unisex with
  `var(--good)` (green) — that is the mismatch to fix.
- Direction colors: Woody stays `#9a8f7e`. Chypre `#5f8a8b` → `#3d7a7c`; Other `#6b7280` →
  `#646d7d` (TA applies in Timeline; verify ≥3:1 on dark AND light backgrounds, adjust and report
  if needed; PARENT mirrors final values into Graph/Search maps). Timeline must move its hard-coded
  direction hexes onto CSS vars with light overrides, reusing the Analytics `--dir-*` pattern.

### C4 — Similarity edge payload (SRV → PARENT)
- Edge weight `v` = **up-votes only** (was `up + down`). Payloads keep exposing `up` and `down`
  per edge everywhere they are returned (artifact DATA edges, `/api/cloud` edges, `/api/neighbors`,
  path/similar endpoints).
- Ranking of "smells like"/similar lists uses the Wilson lower bound of `up/(up+down)`
  (z = 1.96). Min-votes slider semantics = `up` votes.
- Edges with `down > up` stay in the payload; the Graph client renders them dashed/dimmed
  (PARENT). SRV does not drop them.
- Payload slimming: `desc` and `urls` fields are REMOVED from the artifact payload and
  `/api/cloud`. Description becomes `GET /api/desc?id=<int>` → `{"desc": "..."}` (full text,
  truncated at a word/sentence boundary — never mid-word). Perfume URLs are built client-side as
  `https://www.fragrantica.com/perfume/<slug(brand)>/<slug(name)>-<id>.html`; SRV must first
  validate the slug function reproduces the stored URL for ALL perfumes in the current artifact's
  `urls` map (parse `base-graph.html`); if the match is not 100%, keep a compact `id → slug` map
  in the payload instead and report which strategy was used.
- Caching: ETag keyed on snapshot date + content, `304` revalidation, on page HTML, `/api/cloud`,
  `/api/desc`, `/api/analytics`, `/api/timeline`.

### C5 — Troll filter (SRV)
`(have + had) / rating_votes < 0.6` ⇒ excluded from rating-ordered sorts and leaderboards:
Search default "Top rated" (`/api/search` rating sort), `/api/analytics` `beast_modes` and
`hidden_gems`. Implement as one shared SQL helper. Report how many rows each list loses.
`hidden_gems` additionally excludes high-visibility brands (brands in the global top 25 by total
opinion votes) — report the excluded brands and resulting list.

## Environment quirks (apply to everyone)
- Live server: `http://127.0.0.1:8090` (launchd `com.perfume.graph`). Do not kill it except SRV's
  single final restart.
- ClickHouse: `clickhouse client --database fragrantica --query "..."` (the bare `--database`
  flag is mandatory; there is no `clickhouse-client` binary; no `--param` — inline literals via
  `unhex('<hex>')`; `--multiquery` for several statements).
- Browser verification via `browser_exec` with YOUR OWN named session (SRCH: `uix-srch`,
  TA: `uix-ta`). Desktop 1440×900 and, where relevant, phone 390×844. DOM measurements are the
  source of truth (`getComputedStyle`, `getBoundingClientRect`, `scrollWidth`); screenshots and
  vision models are supplementary. `window.__err` must stay null after your changes.
- Headless artifact: CSS transitions and smooth scrolling do not animate (frozen timeline).
  Verify end states or use instant `scrollIntoView`/`window.scrollTo`.
- UI strings are English-only (repo is public-English). Russian strings in templates are DATA
  (direction names in the DB), not UI — do not translate them.
- Patch style: surgical edits with unique anchors; verify each edit landed; do not reformat
  untouched code; keep the existing code style.
- Do NOT commit, stash, or touch git state. Do NOT edit `graph_server.py`,
  `build_base_graph.py`, `base-graph.html`, or any file outside your ownership. Do not touch
  `perfume-graph-dist/`.

## Report format (all agents)
Per doc item you were assigned: status `fixed` / `deferred` / `blocked` / `already-ok`,
one-line detail, and the measurement or curl output that proves it. Plus: files changed,
any contract deviations, anything you could not verify and why.

## Wave plan (context)
- Wave 1 (now): SRV + SRCH + TA + PARENT graph fixes described above.
- Wave 2: shared nav/CSS/JS extraction into one file set (doc: "Shared shell" last item),
  Graph `#/p/<id>` deep link + filter state in URL, artifact rebuild + sync commit,
  opinion-phrase normalization review, keyboard shortcuts ("?" overlay).
- Wave 3 (features, doc "New features"): #2 dupe finder, #3 exclude filters, #5 "wear today",
  #6 layering ideas, #7 path-on-canvas, #8 compare up to 4 + radar/Venn, #10 brand/perfumer
  pages. #4 "My shelf" is EXCLUDED per user instruction (2026-12-08). #9 snapshot diffs are
  BLOCKED until the next scrape lands (home IP currently rate-limited).