# Perfume Graph — UI review (read-only)

**Date:** 2026-12-21
**Scope:** every page of the web app: Graph, Search, Timeline, Analytics, Brand/Perfumer/Note, Playground, Watchlist, Compare, Gift, plus the shared shell (`shared/pg.js`, `shared/pg.css`) and the page/caching/security surface of `graph_server.py`.
**Nothing was run in a browser.** No server was started, no URL was fetched, no file other than this one was written. All findings come from reading code. Rendering, focus and history behaviour are reasoned from code, not observed.

## How to read this report

Evidence tags:
- **[V]** the lead reviewer re-read the code or ran grep for this claim.
- **[A]** found by a delegated read-only audit of one page (Graph, Search, or Watchlist/Compare/Gift). Line numbers are as that audit reported them. I did not independently re-read each one, so check the line before you edit.

Severity: **P0** broken or exploitable. **P1** significant functional or accessibility failure. **P2** polish, hardening or edge case. **There are no P0 findings.** I found no confirmed XSS path from URL, hash or API data on any page.

`(known)` means the item is already in `clickhouse/REVIEW_TASKS.md` (contracts C1 to C5) or `FEATURE-IDEAS.md`. `FEATURE-IDEAS.md` is a feature-research report with no UI-bug list, so nothing below is marked known from it, other than noting that features it proposes already exist.

## Files reviewed

`clickhouse/graph_server.py`, `clickhouse/base-graph-template.html` (4394 lines), `search-template.html` (2732), `timeline-template.html`, `analytics-template.html`, `brand-template.html`, `note-template.html`, `playground-template.html`, `watchlist-template.html` (1046), `compare-template.html`, `gift-template.html`, `shared/pg.js`, `shared/pg.css`, `shared/chsql.js` (syntax only), `build_base_graph.py`, `FEATURE-IDEAS.md`, `clickhouse/REVIEW_TASKS.md`.

## Checks run and results

| Check | Result |
|---|---|
| `python3 -m py_compile clickhouse/graph_server.py` | **OK** |
| `scripts/js_syntax_check.py` | **Cannot run: the file does not exist.** There is no `scripts/` directory in the repo, and `find` found no `js_syntax_check*` anywhere under the parent. The repo root has `flatten.py` and `refresh_data.sh` but no checker. |
| Substitute: extract every inline `<script>` from each HTML file and run `node --check` on it via stdin, no temp files | **All pass.** Checked: analytics (2 blocks), base-graph-template (2), base-graph.html (3), brand (2), compare (2), gift (2), note (2), playground (4), search (2), timeline (2), watchlist (2), `shared/pg.js`, `shared/chsql.js`. `playground-template.html` and `chsql.js` contain ES-module code, so they fail under plain `node --check` and pass under `--input-type=module`. |
| Every `/api/...` string in the templates and `pg.js` has a matching `elif path == ...` branch in `graph_server.py` | **No missing routes.** |
| Duplicate ids and `getElementById('x')` / `$('x')` targets that do not exist, per template | **None real.** The only reported duplicates (`dLoading`, `pfClose`, `brClose` in Search; `blindEnd` in Watchlist) are in mutually exclusive render branches, so only one exists in the DOM at a time. `pgShareOv` is created by `pg.js`. |
| `base-graph.html` artifact vs `base-graph-template.html` + inlined `pg.css`/`pg.js` (everything except `__DATA__`) | **In sync** (prefix and suffix match exactly). |
| `PG_OFFLINE` / `file:` artifact handling | Reviewed in `pg.js`; the artifact hides server-only controls. |

Note on prior-work overlap: the sub-audits for Graph and Search did not find `FEATURE-IDEAS.md` because it lives at the repo root, not in `clickhouse/`. I checked their findings against both documents myself.

---

# Cross-cutting findings

### U1 — P1 — Gift page never applies the saved or system theme on load (known: C2)
- **File:** `clickhouse/gift-template.html:49` **[V]**
- **Evidence:** the bootstrap snippet sits in `<head>` (line 49), two lines before `<body>` (line 51):
  `<script>(function(){try{var t=localStorage.getItem('pgTheme'); ... if(t==='light')document.body.classList.add('light');}catch(e){}})();</script>`
  `document.body` is `null` there, so `.classList` throws and the empty `catch` swallows it. The only later code is the click handler (`gift-template.html:~99-102`) and `if(document.body.classList.contains('light'))` (no-op, nothing set it).
- **Impact:** a user with a saved `light` theme, or with no saved value and a light OS preference, always gets the dark Gift page. `REVIEW_TASKS.md` contract C2 requires the snippet "immediately AFTER the opening `<body>` tag". Every other template does this correctly. The ☀ button shows the dark-mode glyph, so the first click appears to do nothing in some setups.
- **Fix:** move line 49 to the first line inside `<body>`. Better: include the shared bootstrap from `pg.js` (see U67).

### U2 — P1 — Playground editor text is invisible if the highlighter module fails to load
- **File:** `clickhouse/playground-template.html` CSS `#sql{...color:transparent;caret-color:var(--text)...}` and `<script type="module">import { highlight } from '/shared/chsql.js'` (line ~564) **[V]**
- **Evidence:** the textarea is deliberately transparent, with a mirrored `<pre id="hlPre">` painting the colour. If `/shared/chsql.js` fails (the server returns 404 JSON when `open()` fails or returns empty bytes, `graph_server.py:4759-4770`; a blocked request; an old browser), the module script throws on import. The `<pre>` stays empty.
- **Impact:** the user types SQL and sees nothing. The same module hosts autocomplete, the schema panel and the mobile schema relocation, so all three die too. The textarea also has no `<label>` or `aria-label` (placeholder only), so assistive tech has no name for it.
- **Fix:** make the textarea text visible by default. Add a class (for example `.hl-on` on `#editorWrap`) in the module only after the first successful `renderHl()`, and scope `color:transparent` to that class. Add `aria-label="SQL query"`.

### U3 — P1 — Profile export/import omits the watchlist, and its import control is not keyboard-operable
- **File:** `clickhouse/shared/pg.js:347` (`PG_PROFILE_KEYS= [ 'pgSavedSearches', 'pgQueryHistory', 'pgSavedViews']`), button tooltip around `pg.js:440`, modal around `pg.js:395-425` **[V]**
- **Evidence:**
  - The button's `title` says "Profile export / import (watchlist, saved searches, history, views)". The key list has no `pgWatchlist`. The stray space in `[ 'pgSavedSearches'` suggests an entry was removed.
  - It also omits `pgWearLog`, `pgCompareViews` (Compare saved views) and the blind-session key. [A for the last]
  - `<label class="pgbtn">⬆ Import .json<input type="file" id="pgProfFile" ... style="display:none"></label>`: a label around a `display:none` input is not focusable, so a keyboard user cannot import.
  - The modal overlay `div.pgprof-ov` has no `role="dialog"` or `aria-modal` (only the inner card has `role`), no Escape handler, no focus move on open, and no focus restore on close.
  - `#pgProfileBtn` is a fixed 38px circle at bottom-right with `z-index:300` on every page (`pg.css:69`). Whether it covers page controls (Graph zoom controls, Search tray) was not checked in a browser.
- **Impact:** a user who clicks 👤 expecting to back up their shortlist gets a file without it, and a later import silently restores nothing for the watchlist. The Watchlist page has its own JSON export, but the profile button implies it is complete.
- **Fix:** add `pgWatchlist` and `pgWearLog` to `PG_PROFILE_KEYS` (the id-based merge at `pg.js:360` already fits the watchlist), and add `pgCompareViews`. Otherwise fix the tooltip. Replace the hidden-input label with a real `<button>` that calls `input.click()`. Give the overlay `role="dialog" aria-modal="true"`, Escape handling, initial focus and focus return.

### U4 — P2 — `pgPairHtml` leaves two note lists unescaped
- **File:** `clickhouse/shared/pg.js` (pair explainer, around line 295-300) **[V]**
- **Evidence:** `'only ' + esc(A.name) + ': ' + (n.aOnly.join(', ') || '—') + ' · only ' + esc(B.name) + ': ' + (n.bOnly.join(', ') || '—')` inside an `innerHTML` string. `n.shared` and `ac.shared` are mapped through `esc`, but `aOnly` and `bOnly` are not.
- **Impact:** note names come from scraped data via `/api/pair`. A note containing `<` renders as markup. Not exploitable from URL parameters, and the server data is trusted, but this is the only unescaped text path in the shared code, and it is used on Search and Graph.
- **Fix:** `n.aOnly.map(esc).join(', ')` and the same for `bOnly`.

### U5 — P2 — No `Content-Security-Policy`, `X-Content-Type-Options` or frame protection on HTML pages
- **File:** `clickhouse/graph_server.py` (`_send`, 4625-4680; page branches 4755-5395) **[V]**
- **Evidence:** `grep` for `Content-Security-Policy`, `Referrer-Policy` and `frame-ancestors` returns nothing. `X-Frame-Options: DENY` and `nosniff` are set only for `/playground` (lines 4985-4986) and some JSON error paths.
- **Impact:** defence in depth only. Every page uses inline scripts and styles, so a strict script CSP is not possible without a refactor. The pages can be framed (clickjacking over the Share, Remove and Import buttons).
- **Fix:** add a global `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` and `Content-Security-Policy: frame-ancestors 'none'` (this one does not need inline-script changes) in `_send`. Optionally add `base-uri 'none'; object-src 'none'`. Plan a nonce-based `script-src` later.

### U6 — P2 — Cache-policy inconsistency between pages
- **File:** `clickhouse/graph_server.py:125-136` (`_CACHE_PATHS`), `4755-4758`, `4975-4983` **[V]**
- **Evidence:**
  - `/` is served with `Cache-Control: public, max-age=300` plus ETag. A template or `__DATA__` change can show up to 5 minutes late, with no revalidation.
  - `/search`, `/timeline`, `/analytics`, `/playground`, `/compare` are in `_CACHE_PATHS`, so they get a weak ETag and `no-cache` (revalidate).
  - `/watchlist` and `/gift` are not in `_CACHE_PATHS` and fall through to `Cache-Control: no-store`. They are re-downloaded in full on every visit.
  - `/shared/pg.js`, `pg.css`, `chsql.js` use `no-cache` plus ETag (fine).
- **Impact:** after a deploy, the Graph page and the other pages disagree on freshness: the 5-minute window can pair a fresh `pg.js` (revalidated) with an old page. `/watchlist` and `/gift` waste bandwidth.
- **Fix:** use `no-cache` plus ETag for `/` as well (or keep max-age but add the template mtime to the ETag and drop `public, max-age`). Add `/watchlist` and `/gift` to `_CACHE_PATHS`.

### U7 — P2 — Page HTML build hardening: `<!--` in scraped data
- **File:** `clickhouse/graph_server.py:4153` and `build_base_graph.py:207` **[V]**
- **Evidence:** `json.dumps(payload, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')`. This neutralises `</script`, but not `<!--` followed by `<script` inside the embedded JSON.
- **Impact:** the HTML parser enters "script data double escaped" state, and the real `</script>` no longer closes the block. It needs a perfume name or description containing both strings, so it is very unlikely, but one hostile scraped record would blank the Graph page.
- **Fix:** also replace `<!--` with `<\\!--` (or escape every `<` as `\\u003c`). Apply in both the server and the builder.

### U8 — P2 — Theme does not follow live OS change or other tabs
- **Files:** all templates' `applyTheme` blocks **[V]**
- **Evidence:** every page resolves saved, then `prefers-color-scheme` once at load. None listens to `matchMedia('(prefers-color-scheme: light)')` `change` or to the `storage` event.
- **Impact:** toggling the theme on one tab leaves other open tabs on the old theme until reload. If the user never clicked the button, an OS appearance change is not picked up while the page is open.
- **Fix:** one shared listener in `pg.js` for `storage` (key `pgTheme`) and, when nothing is saved, for the media query. It would call each page's existing apply function.

### U9 — P2 — Missing `rel="icon"` on two templates (known: C2 item 2)
- **Files:** `base-graph-template.html`, `playground-template.html` **[V]**
- **Evidence:** `grep -L 'rel="icon"'` lists only those two. The server serves `/favicon.ico`, so browsers request it anyway. The C2 contract asks for the explicit link on every template.
- **Fix:** add `<link rel="icon" href="/favicon.ico">`.

### U10 — P2 — Contract deviation: Back-button fallback and deep-link write form (known: C1, C2)
- **Evidence:**
  - C2 item 3 specifies `if(history.length>1){history.back()}else{location.href='/'}`. `pg.js` (around line 190-205) implements `cameFromApp()` and **hides** the button for fresh tabs, as an explicit later decision (comment "review-7 … the ⌂ button dropped the current hash"). `gift-template.html:~99` still binds a plain `history.back()` (see U67). **[V]**
  - C1 says opening a Search detail pushes `#/?p=<id>`. Search pushes `#/p/<id>` (`search-template.html:1653`) but its 🔗 Share button copies `#/?p=<id>` (line 1804), and several pages link with the `#/p/<id>` form: Timeline `:273`, Analytics `:183,398`, Brand `:306`, Note `:269`, Gift `:163`, Watchlist `:273,371,379,386,403`. Search's `readHash` accepts both (`search-template.html:681`). **[V]**
- **Impact:** none functional. Both forms resolve. The risk is only drift: two spellings for one deep link, and the parser must keep accepting both.
- **Fix:** pick one spelling and write only that; keep the parser tolerant. Update C1 to say which.

---

# Page: Graph (`/`, `base-graph-template.html`)

**Inventory audited** [A]: nav (`#navBack`, `#shareBtn`, `#themeBtn`, `#savedViewsBtn` + popover, `#menuBtn`), sidebar (`#q` + suggest listbox, `#luckyBtn`, `#bridgeBtn`, `#famBtn`/`#famClearBtn`, space chips, `#dirChips`/`#genders`/`#eras`, `#noteQ`, `#noteChips`, `#notesAllBtn`, `#minV`, `#colorMode`, `#resetAll`), view tabs (`#tabGraph`/`#tabCloud`/`#tabTable`, `#cloudLayoutSel`, `#cloudRetry`), canvas (`#graph` pointer, wheel, dblclick, keyboard lens), zoom controls (`#zIn/#zOut/#zFit/#zReset/#zPng/#zCsv/#zJson`), details panel (`#detClose/#detExpand/#detCompare/#detHops/#detLens/#detFam`, `.simrow`, "why" buttons), overlays (`#cmpTray`, `#cmpOverlay`, `#pathOv`, `#pathBar`, `#trailBar`, `#famOverlay`, `#emptyHint`), table (header sort, row open). No dead handlers and no handler bound to a missing id were found. All script runs at end of body, so DOM exists before binding.

### U11 — P1 — Details panel and several overlays lack dialog semantics and focus management [A]
- **File:** `base-graph-template.html:254` (`#details`), `2670` (`selectPerfume`), `2822`, `2933`, `3787`, `180` (`#viewsPop`)
- **Evidence:** `#details` has no role or label. `selectPerfume` opens it without moving focus, and closing never restores focus. On phones the details panel is a full-screen sheet, but the canvas, sidebar and table stay tabbable behind it. `#cmpOverlay`, `#pathOv` and `#famOverlay` set `role="dialog" aria-modal="true"` but no `aria-label`/`aria-labelledby`. `#viewsPop` has no role, trap or focus return to `#savedViewsBtn`.
- **Impact:** screen-reader users get no announcement that a panel opened. Keyboard users can tab into hidden-behind content on phones.
- **Fix:** `#details` gets `role="complementary"` (or `dialog` on phones) and `aria-labelledby="detName"`. On open, focus `#detClose` or the title; on close, restore the opener. Add labels to the overlays. Make the main area `inert` while the phone sheet is open.

### U12 — P1 — Click-only controls cannot be reached by keyboard [A]
- **File:** `base-graph-template.html:2729/2682` (`#detFam` is a `span` with `onclick`), `2851` (`.cmpSlot` spans), `3159` (`/api/recommend` result rows `.simrow[data-rid]` with no `tabindex`/`role`; the Enter/Space delegate at `2052` never matches them), canvas `aria-label` at `240`
- **Impact:** a keyboard user cannot open a perfume's family, remove a compare slot, or open a recommended perfume. The canvas label promises "arrow keys walk the radial lens rings", but keydown only acts when the lens is on (`1907`); there is no keyboard zoom/pan, and in Cloud view no keyboard path to a point except the search box Enter.
- **Fix:** use `<button>` (or `tabindex="0" role="button"` plus Enter/Space) for the three controls. Add `+`/`-`/arrow handling on the canvas, or point the label at the Table view as the accessible alternative.

### U13 — P2 — Stale legend/stats and stuck retry button after returning from Cloud to Graph [A, reading matches `setView` at 4003-4011 **[V]**]
- **Evidence:** the `graph` branch only runs `if(_graphDirty) applyFilters();` then restores the camera or draws. It never calls `buildLegend(...)` or `updateStats(...)`. `#cloudRetry` is hidden only by its own click handler (`1154`).
- **Impact:** after using Cloud without changing a filter, the legend and the "140,228 perfumes · 27 clusters" status line from the cloud remain on the graph view.
- **Fix:** in the `graph` branch call `buildLegend(visiblePerfumes())` and `updateStats(...)`, and hide `#cloudRetry` whenever `v !== 'cloud'`.

### U14 — P2 — Min-votes slider shows in spaces where it does nothing [A]
- **File:** `base-graph-template.html:3984` vs `2449` (`syncSpaceLock`)
- **Evidence:** `setView` sets `minVWrap.style.display = v==='graph' ? '' : 'none'`, overriding `syncSpaceLock`. After Table, then Graph with `sp=acc` or `sp=note`, the slider is visible but inert.
- **Fix:** call `syncSpaceLock()` at the end of `setView`.

### U15 — P2 — Hash restore of `hops=` leaves the Lens button hidden [A]
- **File:** `base-graph-template.html:4211-4222`
- **Evidence:** `hoodHl` is set after `selectPerfume` has rendered, and `updateLensVis()` is called only inside the `lens=` branch. A shared link with `hops=1` and no `lens=` leaves `#lensSec` hidden.
- **Fix:** call `updateLensVis()` after restoring hops.

### U16 — P2 — "Add to compare" clears the 1-2 hop highlight and drops focus [A]
- **File:** `base-graph-template.html:2745` (`cmpBtn.onclick` → `toggleCompare` then `selectPerfume(p.id)`), `2627-2629`
- **Evidence:** with the lens off, `selectPerfume` runs `else if(state.hoodHl){ state.hoodHl = null; hoodHops = 0 }` and re-renders the whole panel.
- **Fix:** update only the button label via the existing `syncCmpBtn`, or skip the clearing when `id === state.selected`.

### U17 — P2 — Unchecked `r.ok` turns failures into misleading empty or garbled states [A]
- **File:** `base-graph-template.html:3152` (`/api/recommend`: a 404 object produces "failed to load: TypeError: (rows || []).filter is not a function"), `3169` (`/api/neighbors` in compare: error object → "No shared neighbors"), `3353` and `3715` (`/api/note_filter`, `/api/note_perfumes`: catch resets the mask but `state.noteQ` stays, so the status reads "0 perfumes match"), `3426` (`/api/lookup`: error → "no match in the corpus"), `3459` (`/api/random`: silent catch, no feedback), `3680` and `3809` (`/api/notes` errors swallowed)
- **Fix:** one `jget(url)` helper that rejects on `!r.ok` with `j.error`, and surface it in the status line.

### U18 — P2 — No timeouts; out-of-base selection has no loading state [A]
- **File:** `base-graph-template.html:2524` (`ensureById`)
- **Evidence:** the panel opens only after `/api/perfume` resolves, so a slow request leaves the old panel up with no feedback. No `fetch` in the file has a timeout or `AbortController`; a hung `/api/cloud` leaves "loading 140k point cloud…" forever.
- **Fix:** open the panel with "Loading…" immediately and add a ~15 s timeout with a retry message.

### U19 — P2 — `driftLoop` keeps a 60 Hz `requestAnimationFrame` running in Cloud and Table views [V]
- **File:** `base-graph-template.html:1036-1046`
- **Evidence:**
  ```
  function driftLoop(){ driftRAF = null;
    if(document.hidden || REDUCED_MOTION) return;
    if(state.view === 'graph' && !simRunning && ... ){ if(_t >= driftUntil) return; ... }
    driftRAF = requestAnimationFrame(driftLoop);
  }
  ```
  The idle exit (`return` after 5 s) sits inside the `state.view === 'graph'` branch. In Cloud or Table view the condition is false, so the loop re-queues itself forever as a no-op.
- **Impact:** wasted wakeups and battery on phones whenever the user sits on Cloud or Table. The header comment says the old loop "burned ~18% of a core forever"; this is a smaller version of the same issue.
- **Fix:** `if(state.view !== 'graph') return;` at the top, and call `pokeDrift()` when entering the graph view.

### U20 — P2 — Search-box suggestions: stale response and Escape swallowing [A]
- **File:** `base-graph-template.html:2022`, `1926`, `2038`, `191`
- **Evidence:** typing fewer than 2 characters hides the list but does not bump the sequence number, so a late response reopens suggestions for a now-short query. Plain Enter does not hide the open listbox. `Escape` calls `e.stopPropagation()` unconditionally, so Escape in `#q` never reaches the document handler (`3215`) that closes the details panel. `aria-describedby="qSuggest"` makes screen readers read the whole listbox as a description (`aria-controls` is already set).
- **Fix:** bump `seq` on short input, hide on Enter, stop propagation only when the list was open, drop `aria-describedby`.

### U21 — P2 — Compare "Go" can be a silent no-op while hash `cmp=` ids load [A]
- **File:** `base-graph-template.html:3107-3108`, `2855`
- **Evidence:** `openCompare` returns quietly if fewer than 2 ids are in `byId`, but the tray renders `#cmpGo` based on `compare.length` alone.
- **Fix:** disable `#cmpGo` until ids resolve, or `await ensureById` first.

### U22 — P2 — Hash parsing gaps [A]
- **File:** `base-graph-template.html:4142`, `4127-4139`, `4151`, `4114`
- **Evidence:** `sort=` is validated only by the regex `^[a-z]+[+-]$`, not against `COLS`. A sparse hash on Back/Forward does not reset `sortKey`/`sortDir`. `eras=` is filtered against `ERAS`, so dynamically added decades (note/family views) are dropped on load. `#/p/123/` or a trailing query is silently ignored because the pattern is `^#\/p\/(\d+)$`.
- **Fix:** validate `sort` against `COLS`, reset sort in `readGraphHash`, allow a trailing slash.

### U23 — P2 — CSV export has formula injection [A]
- **File:** `base-graph-template.html:1842-1846` (`expCell`)
- **Evidence:** quotes only `[",\n]`; values starting with `=`, `+`, `-`, `@` are written raw, and `\r` is not quoted. Brand, name and notes are scraped text.
- **Fix:** prefix those cells with `'` and quote on `\r`. (The Playground CSV already guards `=+-@`; its remaining gap for tab/CR is U53. I did not read `/api/export.csv`'s guard.)

### U24 — P2 — Unescaped numeric/server values in `innerHTML` [A]
- **File:** `base-graph-template.html:1535-1536` (`showClusterTooltip` `${title}` from `c.label`), `2008` (`data-pid="${it.pid}"`), `2675/2718` (`${p.year}`, `${p.rating||'—'}`), `3159` (`${r.year}`, `${r.rating}`, `${r.up}`, `${r.down}`, `${r.wilson}`), `3298-3301` (table cells)
- **Impact:** all come from `/api/*` or `DATA`, not from the hash. Safe as long as the server returns numbers; this is hardening.
- **Fix:** wrap in `Number()` or `cEsc()`.

### U25 — P2 — ARIA and state gaps [A]
- `#tabGraph/#tabCloud/#tabTable` have no `aria-pressed` or `role="tab"`. `#menuBtn` has no `aria-expanded`; the drawer closes only on canvas pointerdown or selection, with no Escape or backdrop close.
- `#themeBtn` both sets `aria-pressed` (pg.js) and rewrites `aria-label` to "Switch to …", double-encoding the state.
- Locked space chips look disabled (`opacity .4`) but are not `aria-disabled`; the click is silently ignored (`2427`).
- `.simrow[role=button]` contains a nested `<button>` ("why", `2473`): invalid nesting.
- `#tblCount`, `#noteStatus`, `#stats` are not live regions.
- `pgSavedViews` read at `4270` has no `Array.isArray` guard; a non-array value makes `list.map` throw.
- Small touch targets: node hit radius `r+4` (`1652`), zoom buttons 34px, chips ~22px. `#bottomDock` padding is set from `offsetWidth` and on phones sits above the details sheet by z-index (`2818`, `84` vs `9`): unverified without rendering.

---

# Page: Search (`/search`, `search-template.html`)

**Inventory audited** [A]: nav theme/back; `#q` + Enter natural-language parse; `#sort`; `#randBtn`; filter drawer (`#filtBtn`, `#railCloseBtn`); saved searches (`#savedBtn/#savedSave/#savedLabel/.sp-name/.sp-del`); chip rows (gender, direction, season, daypart, concentration, family, collection, "say") with delegation; facet comboboxes (notes, accords, brands, perfumers, exclude-notes, exclude-accords) with ArrowUp/Down/Enter/Escape; allergen buttons; `#nvarCk`; exclude inputs; numeric inputs; Wear-today (`#wearSeason/#wearDay/#wearGo`, tabs, `#wearTemp/#wearTempGo`); `#resetAll`; results (`#csvBtn`, `#pyrChip`, `#nlChips`, relax undo, did-you-mean, empty states, `#moreBtn`, card, compare-add, brand and "more like this" chips); detail overlay (`#dBack/#dWatch/#dCmp/#dShare/#dClose`, similar cards, `data-pf`, `data-brand`, `#dupeMore`, `#revGo`, like-this-but panel); compare tray + `#cmpOv`; `#pathOv`; perfumer and brand overlays; shortcuts (`/ ? r j k Enter s c Esc`). All fetched routes exist and parameter names/validation match `graph_server.py` (`_NUM_RANGES`, `_raw_list_params`). No dead handlers found. No XSS found: every API/URL/localStorage string reaches the DOM through `esc()`, `.value`, or `textContent`.

### U26 — P1 — "Trending now" sort does not survive reload, share link or saved search [V]
- **File:** `search-template.html:647` (`const SORTS = ['best','rating','loved','votes','popularity','year','name','longevity','sillage','price','controversial']`), `:360` (`<option value="trending" ...>`); server accepts it at `graph_server.py:1384`
- **Evidence:** `trending` is an option but is not in `SORTS`. `readParams` maps an unknown sort to the default `rating` and `sortUser=false`.
- **Impact:** pick Trending, reload or open the copied link or apply a saved search: you get Top rated, and the share link lies.
- **Fix:** add `'trending'` to `SORTS`.

### U27 — P1 — Second Enter in the search box silently drops the plain-language filters [A]
- **File:** `search-template.html:1351-1366`
- **Evidence:** `nlMaybeParse` starts with `(F._nl||[]).forEach(nlClear); F._nl=[];` and re-parses only the stripped `q`. `syncHash()` runs only if `F._nl.length` is non-zero.
- **Repro:** type `summer vanilla`, Enter (season=summer, q=`vanilla`), Enter again. The season filter and its chip vanish, and the hash still says `season=summer`.
- **Fix:** don't clear previous `_nl` filters up front. Merge new finds and always `syncHash()`.

### U28 — P1 — "Show more" and CSV after the "no matches above N votes" fallback use the wrong vote floor [A]
- **File:** `search-template.html:791-797`, `1006-1013`, `872-873`
- **Evidence:** the fallback retries with `mv=0` only when `reset` is true. `doSearch(false)` (Show more) and the CSV href use `params()` with `mv=100`.
- **Impact:** Show more returns `total:0`, the header reads "0 perfumes" over visible rows, and Show more hides. The CSV downloads a different set from the one on screen.
- **Fix:** keep a `relaxedMv` flag, make `params()` send `mv=0` while it is set, reset the flag on the next reset search.

### U29 — P1 — If `/api/facets` fails, three chip rows never render and the rest throw [A]
- **File:** `search-template.html:1031`, `2633-2637`, `1943-1944`
- **Evidence:** `renderStaticChips` does `if(!facets) return;` before the Season and Daypart rows, which need no facet data. A non-200 JSON error becomes `facets = f` with no `r.ok` check, then `facets.genders.map` throws inside every chip handler before `syncHash(); doSearch(true)`.
- **Impact:** Gender and Direction chips stop searching. No error or retry UI in the rail.
- **Fix:** check `r.ok` and `Array.isArray(f.genders)`, render Season/Daypart/Concentration unconditionally, show a retry message.

### U30 — P1 — A failed perfume load closes whatever detail is currently open [A]
- **File:** `search-template.html:1665-1668`
- **Evidence:** the `.catch` calls `closeDetail()` without the `curDetailId !== id` guard that the success path has at `1662`.
- **Repro:** click perfume A (slow or failing), click B; A's error closes B.
- **Fix:** `if(curDetailId !== id) return;` at the top of the catch.

### U31 — P1 — Detail drill-down rows are not keyboard-reachable [A]
- **File:** `.dsim .sc` (`1483`, listeners `1844`, `1903`), `.pfRow` (`2064`, `2122`), `.pathNode` (`2230`), `.cmpName` (`2312`), `[data-pf]` chips (`1691`, `2118`), `.dbrand` (`1726`)
- **Evidence:** `div`/`span` with click listeners only, no `tabindex`/`role`. By contrast `.wRow` and `.cbrand` already have `tabindex="0" role="button"`.
- **Impact:** from a perfume detail, a keyboard user cannot reach similar perfumes, brand lists or the compare table.
- **Fix:** add `tabindex="0" role="button"` with Enter/Space, via one delegated handler on `#detail`.

### U32 — P2 — Focus trap includes hidden elements; focus restore uses a single slot [A]
- **File:** `search-template.html:533-537`, `518-526`, `1720`
- **Evidence:** the trap's `querySelectorAll('button,[href],input,...')` includes `#dBack`, which is `display:none` when the stack is empty and is first in the DOM. Shift+Tab from `#dWatch` never wraps. `saveFocus()` is a no-op when focus is already inside a dialog, so opening a perfumer or brand dossier from inside the detail and closing it restores to the card behind the detail.
- **Fix:** filter on `offsetParent !== null`; keep an opener stack.

### U33 — P2 — Filter drawer and saved-searches popover have no dialog semantics; Escape handling [A]
- **File:** `#rail` below 860px (`260-265`), `#savedPop` (`373`), facet inputs (`1221`)
- **Evidence:** no role, focus move, trap, restore; `#savedBtn` has no `aria-expanded`. Facet inputs call `stopPropagation()` on every Escape even when the dropdown is closed, so Escape cannot close the phone drawer while an input has focus.
- **Fix:** stop propagation only when a dropdown was open; add `role="dialog"`/focus handling for the drawer.

### U34 — P2 — Unlabeled inputs and glyph-only buttons [A]
- Inputs with placeholder only: `#ymin/#ymax` (`393`), `#mv` (`394`), `#xbrandIn/#xperfumerIn` (`390-391`), `.sugin` (`404-426`), `#xsayIn` (`431`), `#revQ` (`1791`).
- Glyph + `title` only: `#dWatch` ☆, `#dCmp` ⚖, `#dShare` 🔗, `#dClose` ×, `#dBack`, `#pathClose`, `#cmpClose`, `.cmpAdd`. `#dWatch` and `#dCmp` need `aria-pressed`.
- `#resN`, `#resSub`, `#dLoading`, `#toast` are not live regions; result and error changes are not announced. Cards are `div[tabindex=0]` containing nested interactive controls.
- **Fix:** `aria-label`s and `aria-pressed`; `aria-live="polite"` on the status nodes.

### U35 — P2 — Wear-today state and focus [A]
- **File:** `search-template.html:2509`, `2540`, `2485`, `2494`, `2502`
- **Evidence:** `_wearTemp` is never reset, so after one "Apply temp", later "Show picks" or switching to Today sends `temp=` instead of the chosen season (the slider shows 20 again). `openWear()` re-renders the whole box on each tab click and moves focus to the close button. `.wRow` handles Enter but not Space.
- **Fix:** reset `_wearTemp` when opened from the rail; keep focus on the clicked tab; handle Space.

### U36 — P2 — Keyboard shortcuts ignore modifier keys [A]
- **File:** `search-template.html:2594-2623`
- **Evidence:** Cmd/Ctrl+C with a card focused toggles compare, Cmd+S opens the detail and blocks the browser's save, Cmd+R opens a random perfume as well as reloading. `/` still focuses `#q` while a modal is open.
- **Fix:** return early on `e.ctrlKey || e.metaKey || e.altKey`; skip `/` when a dialog is open.

### U37 — P2 — Compare marks are not restored after search or Show more; stale responses in secondary panels [A]
- `renderGrid` (`968-984`) never calls `syncCmpMarks()`, so perfumes already in the tray render without the `on` state.
- `openCmp` (`2256`) and `openPath` (`2212`) have no sequence guard (an older response can overwrite a newer pair). `loadStats` (`2440`) has no `r.ok` check and leaves the previous histogram next to new results. `loadMlt` adds ids to `mltDone` before fetching (`955`) with no `r.ok` check, so one failure means those hover chips never load. `renderSayChips` (`1101`) throws on a bad `cons` response (unhandled rejection).
- `#revQ` ignores Enter (`1791`, `1637`); only the button is wired. The path overlay hides the server's message on unknown ids (`2213`: 404 body `{found:false,error:'unknown id'}` becomes "HTTP 404").

### U38 — P2 — History and hash round-trip issues [A]
- **File:** `search-template.html:681`, `2006`, `2641`, `1652`, `1962`, `598`, `2699`
- **Evidence:**
  - `#/?q=chanel&p=123`: `readHash` matches `p` only as the first param; the detail IIFE opens it, but init then calls `syncHash()` (`2641`) which rewrites to `#/?q=chanel`, losing `p`.
  - `#/?p=1&q=x` drops `q` because `readHash` returns early before `readParams`.
  - After a `#/?p=` deep link, clicking a similar card sets `prevFilterHash = '#/?p=123'` (only `#/p/` is excluded at `1652`); on close the URL still names the perfume. Unverified in a browser.
  - `syncHash` always uses `replaceState`, so Back leaves the page instead of undoing a filter; only saved-search apply and detail open push entries.
  - Saving a search while a `#/?p=` detail is open saves `#/?p=…` as a "search".
- **Fix:** treat `p` as an overlay param separate from filter params in both directions; exclude both detail forms from `prevFilterHash`; block saving while a detail hash is current.

### U39 — P2 — Smaller functional issues [A]
- Min votes cannot be cleared: `clampNum('mv','')` returns `'100'` (`623-626`), so the `mv=''` to `mv=0` branch in `syncHash` (`595`) is unreachable.
- Exclude inputs round-trip through `.join(', ')` (`709-710`) and re-split on commas (`1379`), so a brand like "Hövé Parfumeur, Ltd." splits on the next edit.
- A failed reset search shows an error with no retry. Deleting a saved search fires no toast; `openDetail` failures toast and then close.
- Hardening: `p.url` at `1794` is escaped but its scheme is not checked. An attacker-controlled `javascript:` URL in the DB would run on click. Add an `https://` allow-list. Unescaped numeric fields at `l.n`, `l.longevity`, `l.sillage`, `n.mentions`, `s.sn`, `s.sa`, `s.y0`, `s.lng`, `rv.rating`, `p.risk.rstd`, and `data-id` values depend on the server returning numbers.
- Responsive: no CSS breakage seen, but `.tbtn` is 34px and only `#filtBtn` gets 44px; body scroll is not locked behind overlays (unverified).

---

# Page: Timeline (`/timeline`)

**Inventory audited** [V] (read in full): `#themeBtn`, `#navBack` (pg.js), decade bars `g.bar[tabindex=0][role=button]` (click, Enter, Space), launches table (`.vh`), mix chart (hover title only), complexity chart, note chips `.ntChip[data-n]` + `#ntMore`, rising/fading rows (links to `/note/<name>`), Notable launches links, `hashchange` listener, resize re-render.
`/api/timeline[?y=]`, `/api/note_trend?notes=`, `/api/note_shifts` all exist. Theme: bootstrap after `<body>` (`:64`), applier at end of script with `prefers-color-scheme` fallback, write only on click (`:155`, `:559`).

### U40 — P2 — Note chips re-render on every click and drop keyboard focus [V]
- **File:** `timeline-template.html:353-375`
- **Evidence:** `ntRenderChips()` rebuilds `#ntChips.innerHTML`, destroying the focused button. After Enter/Space on a chip, focus falls to `<body>`. The decade bar path already restores focus (`focusDecadeBar`); the chips do not.
- **Fix:** after rendering, `$('ntChips').querySelector('[data-n="'+n+'"]')?.focus()`.

### U41 — P2 — `/api/note_trend` has no `r.ok` check or loading state; stale chart persists on error [V]
- **File:** `timeline-template.html:389-392`
- **Evidence:** `.then(r => r.json()).then(d => { ...; NT_DATA = d; ntRender(); })`. A 400 body has no `notes`, and `ntRender` returns early (`if(!d || !d.notes || !d.notes.length) return;`), leaving the previous chart and legend on screen while the chips show a different selection. There is no "loading…" state between clicks.
- **Fix:** check `r.ok`, render "failed to load note trends" on error, and clear or dim the chart while loading.

### U42 — P2 — Mix, complexity and trend charts have no text alternative [V]
- **File:** `timeline-template.html:239`, `291`, `421`
- **Evidence:** the launch chart has `role="button"` bars plus a `.vh` table, but the Direction-mix SVG (only `<title>` per rect), Complexity SVG and Note-trend SVG have no `role="img"`/`aria-label` and no data table.
- **Fix:** `role="img" aria-label="…"` plus a visually-hidden table (as for launches), or a short summary sentence per chart.

### U43 — P2 — Resize re-renders everything and drops focus; "Rising & fading" fails silently [V]
- **File:** `timeline-template.html:566-573`, `539-555`
- **Evidence:** the 250 ms debounced `render()` rebuilds all SVG, including the focused bar. On phones the URL bar collapsing fires `resize`. `loadShifts` has `.catch(() => {})` and no `r.ok` check, so a failing endpoint leaves the card hidden with no message; `x.s0.toFixed` on a null throws into the same empty catch.
- **Fix:** only re-render when width changed by more than ~20 px; restore focus after render; show a small error line on the shifts card.

### U44 — P2 — Shared-link `#/?dec=…&notes=…` is applied before the vocabulary check on hashchange when `vocab` is empty [V]
- **File:** `timeline-template.html:489-491`, `521-523`
- **Evidence:** `kept = TL_NOTES.filter(n => !vocab.length || vocab.some(...))`. If `note_vocab` is missing from the payload, every hash-supplied note (up to 8) is kept unverified and sent to `/api/note_trend`.
- **Impact:** low; the server validates. Mentioned for completeness.

---

# Page: Analytics (`/analytics`)

**Inventory audited** [V] (read in full): `#themeBtn`, `#navBack`, trend bars `g[tabindex=0][role=img]` with `focusin`/`click` → `#trendDetail` live region, ranked rows (`a.row` linking via `searchUrl`), perfumer links `/perfumer/<name>`, opinion bars, snapshot-diff columns. `/api/analytics` and `/api/snapshot_diff` exist. Theme: bootstrap after `<body>` (`:86`), applier at end with media-query fallback, write only on click.

### U45 — P2 — No empty states for ranked lists; `Math.max(...[])` makes bar widths `NaN` [V]
- **File:** `analytics-template.html:254`, `271`, `324`, `187`, `203`
- **Evidence:** `const rows = DATA.most_wanted, max = Math.max(...rows.map(r => r.want));` and the same for `trending_now`, `top_perfumers`, `directions`, `launch_trends`. An empty array gives `-Infinity` and `NaN%` widths. `beast_modes` and `hidden_gems` have no empty branch and render an empty card. After the C5 troll filter and hidden-gems exclusion, these lists can legitimately be short.
- **Impact:** a card with a heading and a blank body. `renderTrends` also divides by `d.n` (`tot * d.f / d.n`), which is `NaN` for a decade with zero launches.
- **Fix:** guard `if(!rows.length){ el.innerHTML = '<div class="hint">no entries</div>'; return; }`; use `Math.max(1, d.n)`.

### U46 — P2 — Snapshot diff failure is invisible; `meta` is unescaped [V]
- **File:** `analytics-template.html:391-406`
- **Evidence:** `fetch('/api/snapshot_diff').then(r => r.json())` has no `r.ok` check. The error text is written into `#diffHint` (`:406`), but `#diffCard` is `display:none` until `d.ready`, so the message is never seen. `x.meta` (built from `x.r0 + ' → ' + ...`, `x.dr`, `x.year`, `fmt(x.dw)`) is concatenated into `innerHTML` unescaped, and `x.id` into `href`.
- **Impact:** harmless today (server numbers), but this is the one place on the page not using `esc()`.
- **Fix:** `esc(String(x.meta))` and `+x.id`; on failure show the card with the message, or drop the dead `.catch` text.

### U47 — P2 — Search fallback link uses the query-string form (known: C1) [V]
- **File:** `analytics-template.html:183`
- **Evidence:** `'/search?q=' + encodeURIComponent(...)` for rows without an id. `REVIEW_TASKS.md` C1 says "never `/search?q=...`". It works today because `search-template.html:690` (`readSearch`) reads `location.search`.
- **Impact:** none now; it would break if `readSearch` were ever removed.
- **Fix:** `'/search#/?q=' + ...`.

### U48 — P2 — Resize re-render drops focus on a focused bar [V]
- **File:** `analytics-template.html:411-415`, `231`, `250`
- **Evidence:** `renderTrends` replaces `box.innerHTML` and clears nothing but `#trendDetail` on focusout. After a resize while a bar has focus, focus goes to `<body>`.

---

# Page: Brand / Perfumer / Note (`/brand/<name>`, `/perfumer/<name>`, `/note/<name>`)

**Inventory audited** [V] (read in full): `#themeBtn`, `#navBack`; chips `a.chip` (signature notes → `/note/…` and "find in Search" → `/search?brands=…&notes=…`; accords; perfumers); Houses table links; collaborations table; Collection history; Most-voted table; note: decade bars, companion chips, Top perfumes table, over-using brands chips, pyramid rows (links to `/search#/?notes=…&pyr=…`), aliases, "Did you mean" and fallback boxes. `/api/brand`, `/api/perfumer`, `/api/note`, `/api/collection_history`, `/api/suggest` exist. URL parsing handles malformed `%` and names containing `/`. Error paths use `textContent` first, then `innerHTML +=` for suggestions with `esc()` (safe: the re-serialised text is already escaped).

### U49 — P2 — Charts have no keyboard or text alternative; note chart `role="img"` is unlabeled [V]
- **File:** `brand-template.html:166-184` (timeline bars with `<title>` only), `note-template.html:198` (`<svg ... role="img">` with no `aria-label`)
- **Impact:** the SVG announces as an unnamed image on the note page; brand bars are hover-only.
- **Fix:** `aria-label="Share of launches per decade"`; add a hidden table or summary text.

### U50 — P2 — Non-JSON error responses show a misleading "Network error" [V]
- **File:** `note-template.html:231-236`, `316`; `brand-template.html:213-217` (this one handles it: `r.json().catch(() => ({}))`)
- **Evidence:** the Note page calls `resp.json()` directly. A 500 with a text body rejects, and the catch prints "Network error: Unexpected token …".
- **Fix:** copy the brand page's `r.json().catch(() => ({}))` pattern.

### U51 — P2 — Brand/perfumer facet links rely on the legacy query-string reader [V]
- **File:** `brand-template.html:164` (`FACET_URL = '/search?' + FACET + '=' + ... + '&mv=0'`), used at `:259`, `:286`, `:299`
- **Evidence:** the links work only because `search-template.html:690` reads `location.search`. Same fragility as U47.
- **Fix:** write `#/?brands=…&mv=0` links and keep the legacy reader as a fallback.

---

# Page: Playground (`/playground`)

**Inventory audited** [V] (read in full): `#runBtn`, `#explainBtn`, `#cancelBtn`, `#draftBtn`, `#csvBtn`, `#histBtn` + `#histBox`, preset chips, `{name:Type}` param inputs, `#sql` with ⌘/Ctrl+Enter, autocomplete box `#acBox` (ArrowUp/Down, Tab, Enter, Escape, mouse), schema panel, "Show in graph" button (`window.open('/#/?sel=…')` or `cmp=…`, which Graph's hash parser accepts), `#themeBtn` (uses `data-theme` on `<html>`), resize-driven schema relocation. All handlers target existing ids. POST `/api/playground` with `Content-Type: application/json` is required by the server (CSRF-safe), the response is parsed as text first, and `AbortError` restores the last good URL. Query history is read defensively. The theme bootstrap is in `<head>` (`:8`), which is fine for `<html data-theme>`.

### U52 — P2 — A link with `?q=` auto-runs its SQL on load [V]
- **File:** `playground-template.html:177-186`
- **Evidence:** `if (_qsRun.get('q')) setTimeout(function(){ run(!!_qsRun.get('explain')); }, 0);`. Review-7 made this deliberate ("the URL was produced by a real execution").
- **Impact:** anyone who gets a crafted `/playground?q=…` link and opens it triggers that read-only query against ClickHouse. The server whitelists tables and rate-limits via a token bucket, so it is a cost issue, not an exposure. It does still allow a third party to make a visitor run an expensive allowed query.
- **Fix:** for links from other origins (`document.referrer` not same-origin) prefill the editor and show "Run shared query?" instead of running.

### U53 — P2 — CSV formula guard misses tab and CR; result table lacks semantics; status regions are silent [V]
- **File:** `playground-template.html:211`, `:127`, `:123`, `:134`, `:136`
- **Evidence:** `if('=+-@'.indexOf(s[0]) >= 0) s = "'" + s;` does not cover leading `\t` or `\r`. `#errBox`, `#status`, `#meta` have no `role="alert"`/`aria-live`. `th` has no `scope`. The autocomplete popup has no `role="listbox"`/`aria-activedescendant`, and Tab is intercepted whenever it is open (Escape closes it).
- **Fix:** extend the guard to `\t\r`; add `role="alert"` to `#errBox` and `aria-live="polite"` to `#status`/`#meta`; ARIA combobox on the editor.

---

# Page: Watchlist (`/watchlist`, `watchlist-template.html`)

**Inventory audited** [A]: `#themeBtn`; add form (`#addQ`, `#addBtn`, lookup picks); toolbar (`#wlExport`, `#wlImport`/`#wlFile`, `#wlShare`, `#wlShareIds`); table (stars, Have/Want/Tried, Remove; delegated on `document`); cards (want chips, For-you `.addb`, Blind session `#blindGo/#blindReveal/#blindEnd`, textareas), wear log (`[data-wear]`, `[data-wml]`, `[data-wcost]`), retry button, `hashchange` import. No dead clicks or missing ids. No XSS: imported fields go through `esc()`, `safeYear()` or `textContent`. Theme resolves saved, then media query, written only on click.

### U54 — P1 — One malformed stored item bricks the page [A]
- **File:** `watchlist-template.html:253`, `326-327`, `216`, `629`
- **Evidence:** `load()` returns `Array.isArray(v) ? v : []` and nothing else. An element of `null`, or an object without `id`, throws at `it.id` in `render()`. `renderBlind`, `buildFeed` and the extras never run, and there is no recovery UI. Items with no id render as `undefined` and cannot be removed (`parseInt` → NaN, Remove never matches). The legacy `'***'` merge (`:211-218`; I confirmed the key is the literal string `***`) pushes raw objects unvalidated.
- **Fix:** filter in `load()`: `x && Number.isInteger(+x.id) && +x.id > 0`, coerce types, clamp `stars` to 0 to 5.

### U55 — P1 — Feed card sticks on "loading…" after a star or status change [A]
- **File:** `watchlist-template.html:257`, `584`, `557`
- **Evidence:** `mutate()` for stars and status calls `save(list)`, which bumps `_shelfRev`. An in-flight `buildFeed` then bails at `557` (`rev !== _shelfRev`), and nothing restarts it, because only `render()` calls `buildFeed` and `mutate` skips `render()` for these actions. The review-9 P2-30 `noRev` fix covers background refreshes only.
- **Fix:** have `mutate` call `buildFeed(...)` after star/status changes, or pass `noRev` since they do not change the feed inputs.

### U56 — P1 — Mobile card labels are off by one column [V]
- **File:** `watchlist-template.html:82-83` vs `:143-144`
- **Evidence:** the header is `Perfume, Year, Rating, Trend, My stars, Status, (blank)`, so columns 4, 5, 6 are Trend, stars, status. The mobile CSS says `td:nth-child(4)::before{content:"My stars: "}` and `td:nth-child(5)::before{content:"Status: "}`.
- **Impact:** at ≤640px the sparkline reads "My stars:", the stars read "Status:", and the Have/Want/Tried buttons have no label.
- **Fix:** label 4 "Trend: ", 5 "My stars: ", 6 "Status: ".

### U57 — P1 — "Nothing changed on your shelf" can be false [A]
- **File:** `watchlist-template.html:1007`, `997-1001`, `985-989`; `graph_server.py:~3155-3180`
- **Evidence:** the server caps `new`, `want_risers`, `rating_movers` at `LIMIT 20` each over the whole catalogue; the page only intersects with those lists. A shelf item that moved but ranks below the top 20 is never shown. There is no `r.ok` check, so a 5xx JSON without `ready` shows "Needs a second snapshot", and the server's `reason` field is unused.
- **Fix:** add an `ids=` filter to `/api/snapshot_diff`, or reword to "none of the top movers are on your shelf". Check `r.ok` and show `reason`.

### U58 — P1 — Silent server caps on id lists give partial results with no message [A, caps **[V]**]
- **File:** `watchlist-template.html:430`, `351`, `760`; `graph_server.py:5469` and `:1017` (`[:50]`), `:4249-4256` (`_parse_ids` `cap=200`)
- **Evidence:**
  - `/api/history` keeps only the 50 lowest ids (`sorted(...)[:50]`), so with more than 50 shelf items the rest show "–" for trend.
  - `/api/shelf_dna`, `shelf_gaps`, `shelf_layer`, `discovery_set` silently truncate to 200 ids, so DNA on a larger shelf is built from some items with no note.
  - `/api/perfume_batch` truncates to 1000 ids; the "missing" list is computed over the truncated list, so extra items return as neither found nor missing, and Retry resends them forever.
- **Fix:** chunk client requests (50 / 200 / 1000), or return a `truncated` flag and show it. Cap imports at 500 items.

### U59 — P1 — Shelf-extras cards have no loading, error or stale-response handling [A]
- **File:** `watchlist-template.html:353`, `362`, `374`, `381`, `388`, `434`
- **Evidence:** the four cards show immediately, every `.then` bails on `!d`, and every `.catch` is empty. A failure leaves a header with an empty body forever; empty picks render as a blank card. `renderShelfExtras`, `fillSparks` and `buildDiff` have no generation token, and `render()` fires them on every add, remove or import, so a slow older response can overwrite a newer one (in `fillSparks` it overwrites a newer sparkline with "–").
- **Fix:** add a generation counter, a "loading…" placeholder, and an error line.

### U60 — P2 — Add paths diverge: status and refresh [A]
- **File:** `watchlist-template.html:735`, `645`, `637-651`, `309`, `231-235`
- **Evidence:** `pickAdd` stores `status: null`, while the review-8 comment at `:645` says new items must use `''` (and `addb` does). After rating a `pickAdd` item, `itemStatus` derives "have" from stars but status buttons are not repainted; a reload runs the migration (`:231-235`) and writes `'have'` permanently, so For-you counts it as Have. `.addb` calls `render()` but not `buildForYou`/`buildDiff`; `pickAdd` does.
- **Fix:** use `status: ''` in `pickAdd`; call `buildForYou` and `buildDiff` in the `addb` path.

### U61 — P2 — Wear log: focus loss, hostile storage, bad numbers [A]
- **File:** `watchlist-template.html:392`, `400`, `406-407`, `413`, `420`
- **Evidence:** `data-wcost` change and "+ wear" call `renderWearLog`, which rebuilds the DOM, so a keyboard user tabbing out of "price" loses focus. `wLoad()` returns whatever `JSON.parse` gives (`'null'` or an array breaks `log[id]`). `value="' + (w.ml || '') + '"` is unescaped (self-XSS only; no import path for the wear log). Negative price and ml are accepted. "last worn" uses `toISOString()`, the UTC date, so it can be a day off. No undo for "+ wear". Buttons and inputs lack per-perfume `aria-label`s.
- **Fix:** `wLoad` returns `{}` unless a plain object; `Number(x) || 0` with `Math.max(0, …)`; update the row in place; local date.

### U62 — P2 — JSON import and share-link validation [A]
- **File:** `watchlist-template.html:886-894`, `760`, `1020`, `858`
- **Evidence:**
  - Import has no file-size or item cap (share links cap at 500). `+x.id` passes `"Infinity"` and floats like `1.5`; `rating` and `stars` are stored raw (stars of 999, strings, `NaN` ratings).
  - Opening `/watchlist#ids=…&meta=…` silently merges up to 500 items with stars and status into the viewer's list, with no confirmation. `meta` values are unvalidated.
  - `persist()` unshifts any item not in `startIds` and not in the store, so an item removed while "unverified" is shown comes back when Retry succeeds.
  - Export revokes the object URL after `setTimeout(...,0)` (`:883`); `pg.js` uses 4000 ms. A 0 ms revoke can cancel the download in Safari and Firefox (unverified).
  - `save()` and `wSave()` swallow `setItem` exceptions (`:257`, `:393`); on a full quota the item appears added, then vanishes on the next `render()`.
- **Fix:** `Number.isInteger(id) && id>0 && id<1e7`; clamp stars; cap items and file size; a "Merge N items?" confirm for share links; revoke after ~4 s; return a boolean from `save()` and show an error.

### U63 — P2 — Blind session and misc [A]
- **File:** `watchlist-template.html:509`, `488`, `520`, `539`, `725`, `1056`
- **Evidence:** `bLoad()` does not validate `s.impressions` or `s.ids`; if `ids` is an array but `impressions` is missing, `s.impressions[id]` throws, and a non-array `ids` throws, so `render()` is broken for good. "End session" discards impressions with no confirmation. Impression textareas have placeholders only. `buildFeed` fires 10 separate `/api/perfume` fetches with no `r.ok` check (`/api/similar_batch` would do it in one call). `/api/lookup` truncates to 40 characters (`graph_server.py:4959`) but the input allows 80. A non-JSON error from lookup shows "Network error: Unexpected token…". Rows' stars and status groups use identical `aria-label`s ("My rating", "Shelf status") with no perfume name, and `#addMsg`/`#wlCount` are not live regions.
- **Fix:** validate in `bLoad`; confirm End session; use `similar_batch`; per-row labels.

---

# Page: Compare (`/compare`, `compare-template.html`)

**Inventory audited** [A]: `.brandIn` comboboxes (arrows, Enter, Escape, Tab, mouse), `.xBtn`, `+ Add house` (cap 6), `Compare` + Enter, `.simChip` swap, `💾 Save view` and the saved-views select, `#themeBtn`, house links to `/brand/<name>`, note links to `/note/<name>`. `/api/compare_houses?brands=` repeated: client slices to 6, server caps at 6 with 60 characters each. `esc()` on all dynamic strings. Theme: after `<body>` (`:94`), toggle writes `pgTheme` only on click (`:540`). Stale-response guard `_cmpReq` plus `AbortController` works apart from U64.

### U64 — P1 — "Comparing houses…" sticks when the last house is removed mid-request [A]
- **File:** `compare-template.html:386-392`, `406`
- **Evidence:** `run()` returns early on an empty brand list without hiding `loading` or aborting the in-flight request. The old response is then discarded as stale (`myReq !== _cmpReq`) before `loading.style.display='none'`.
- **Repro:** remove all houses while a request is in flight; "comparing houses…" shows forever next to "Type at least one house name."
- **Fix:** hide `loading` and abort the controller in the empty branch.

### U65 — P2 — Saved views: unvalidated storage, no delete, listener leak [A]
- **File:** `compare-template.html:507-522`, `367`, `202`, `297`
- **Evidence:** `savedViews()` returns whatever parses; a stored `null` or object throws in `refreshSaved`/`saveBtn.onclick`; a non-array `v.brands` throws in `setInputs`. Views can only fall off at 12; there is no delete; the select has no label and keeps its value, so re-choosing the same view does not fire `change`. `pgCompareViews` is not in `PG_PROFILE_KEYS` (U3) and its name differs from `pgSavedViews`. `attachHousePopup` adds one `document` `mousedown` listener per input and `setInputs` re-adds them on every chip click or view load without removal. `h.brand.trim()` at `:297` contradicts the server rule that "Clash " is its own brand row (`graph_server.py:4965`); unverified whether such houses appear in Compare. `#err` and `#loading` have no `role="alert"`/`aria-live`.
- **Fix:** validate arrays and string items; add a delete control; use one shared document listener; add `aria-live`.

---

# Page: Gift (`/gift`, `gift-template.html`)

**Inventory audited**: `#seedQ` (debounced `/api/search?q=…&limit=8`), suggestion rows `.sugdrop .it`, seed chip ×, `#giftGender`, `#giftBudget`, `#giftGo`, `#navBack`, `#themeBtn`, result links to `/search#/p/<id>`. The server routes and params (`/api/gift` `ids` capped at 5 on both sides, `gender`, `budget` validated) match. All dynamic strings are escaped. See U1 for the theme bug.

### U66 — P1 — The suggestion dropdown cannot be used from the keyboard [A]
- **File:** `gift-template.html:121-136`
- **Evidence:** rows are plain `div.it` with a click handler; no `tabindex`, role, arrow keys, Enter or Escape; `#seedQ` has no label or combobox semantics.
- **Fix:** reuse the Compare combobox pattern (it already has arrows, Enter, Esc, ARIA), and add `aria-label="Perfumes they like"`.

### U67 — P2 — Gift diverges from the shared shell [V, grep count 0 for `shared/pg.js`]
- **File:** `gift-template.html` (no `<script src="/shared/pg.js">`, no `pg.css`; own nav CSS at `:16-24`)
- **Evidence:** consequences: no profile button, no status/age banner, no `pgSyncNavH`, no `aria-pressed` sync (the HTML has a hard-coded `aria-pressed="false"` and the click handler never updates it), no `cameFromApp` Back handling (`gift-template.html:~99` binds a bare `history.back()`, which does nothing on a fresh tab), no `.tn-links` scroll cue on phones.
- **Fix:** add `<link rel="stylesheet" href="/shared/pg.css">` and `<script src="/shared/pg.js">`, delete the duplicate nav CSS and the Back handler.

### U68 — P2 — Stale responses, loading and table overflow [A]
- **File:** `gift-template.html:126`, `157`, `161-164`
- **Evidence:** no sequence guard on seed search or `giftGo`, so an older response can overwrite a newer one. No `AbortController`; `#giftGo` is not disabled while loading; `#giftBody` is not `aria-live`; the chip × button has `title` but no `aria-label`, small padding, and loses focus when chips re-render. The result table has no `overflow-x:auto` wrapper, so six columns can overflow at 390px. `r.votes.toLocaleString()` throws if `votes` is null (the server uses `ifNull`, so safe today). All non-OK responses show the same generic text.
- **Fix:** request counter, disable the button while loading, an overflow wrapper, per-chip `aria-label`.

---

# Verified OK — what was actually audited and found working

Grouped by what was checked. "Read" means I read the code path; nothing was exercised in a browser.

**Server and build**
- `graph_server.py` compiles. Every `/api/*` string used by a template or `pg.js` has a route, with matching param names (Search, Graph and Watchlist/Compare/Gift agents each cross-checked their endpoints).
- `base-graph.html` is byte-identical to template + inlined `pg.css` + `pg.js` around `__DATA__`. It cannot lag the template right now.
- `get_force_html` caching: key is template mtime, snapshot/pack revision and a TTL; the ETag is weak and the response uses `If-None-Match`. After `/api/refresh`, the cache is cleared. `/shared/*` uses `no-cache` plus ETag.
- Playground POST requires `Content-Type: application/json` (cross-origin forms cannot send it without a preflight), and replies with `X-Frame-Options: DENY` and `nosniff`.
- `DATA` injection escapes `</` (U7 covers the remaining `<!--` case).

**Theme (saved, then `prefers-color-scheme`, never hardcoded dark, write only on user click)**
- Graph, Search, Timeline, Analytics, Brand, Note, Playground, Watchlist, Compare: all resolve this way, with a bootstrap in the right place and a click-only `setItem('pgTheme', …)`. **Gift fails** (U1). No page follows live OS or cross-tab changes (U8).

**Graph**
- Pointer model: pointer capture, `touch-action:none`, 8 px cumulative drag-vs-click threshold, pinch handled before the single-pointer guard, `pointercancel` cleanup, wheel `passive:false`; cloud blob vs point hit-testing consistent between pointerup, hover and dblclick; `setCam` keeps `target` and `transform` in sync.
- Sidebar chip groups rebuild with fresh bindings and correct `aria-pressed`; note chips and note free-text (450 ms debounce + race guard); family overlay including load-failure fallback; table keyboard sort and row Enter/Space; saved views (save, apply, delete with focus restore, Escape, outside click); `#emptyHint`, Reset all, Lucky button re-enable.
- Hash: `#/p/<id>` rewritten to `#/?sel=` and selected; `sel`, `cmp`, `trail`, `fam`, `ns`, `view` round-trip; a stale id shows the "no longer in the catalog" panel; selection changes `pushState` so Back works.
- Path and Compare overlays: `pathSeq` / `cmpSeq` stale guards, error text in the overlay, 2/3/4-way visuals, mobile pager. Dialog focus: compare, path and family overlays trap Tab and restore focus; Escape closes the topmost first.
- No hash-to-`innerHTML` path; `detHref` forced to `http*`/fragrantica prefix; `pgSavedViews` labels escaped.
- Responsive: sidebar drawer (`#menuBtn` at ≤760px), `#zoomctl` and `#menuBtn` hidden while the details sheet is open, `body{overflow:hidden}` so no page-level horizontal scroll.

**Search**
- Filter encode/decode round trip (`params()` / `paramsFromRaw` vs `_raw_list_params`) preserves commas in names; numeric and enum values validated on read.
- `doSearch` generation token drops stale responses, including stale errors; pagination reuses the generation; a failed reset clears grid, CSV link, histogram and hints.
- Facet suggest: `sugSeq` discards stale dropdowns; combobox ARIA, ArrowUp/Down/Enter/Escape and retry work.
- Detail close logic (`pushedDetail`, `noReopen`, `deepLinkBase`) for the `#/p/<id>` form including Back/Forward; `_detGen`, `simExSeq`, `pfSeq`/`brSeq` and `_wearReq` + `AbortController` guards.
- Saved searches (cap 30), reset/relax/undo, compare tray + table + path overlay, `_ovStack` Escape handling, `pgWatchlist` read defensively (non-array → empty).

**Timeline / Analytics / Brand / Note / Playground**
- Timeline: decade bars (click, Enter, Space, focus restore), `.vh` accessible launches table, hash state (`dec`, `notes`, `y`) with `hashchange` re-derive, year drill-down refetch, sequence guard on note trends (`NT_SEQ`), light-theme palette swap on toggle.
- Analytics: keyboard/tap access to gender counts via `#trendDetail` (`aria-live`), tick stride from measured text width, error state with `HTTP <status>`, perfumer links encoded.
- Brand/Note: malformed `%` URL sequences and names with `/` handled; error body surfaces `{error}` (Brand); "closest matches" retry with shorter prefix (Brand); fallback box on unknown note; all output through `esc()`.
- Playground: Run/Explain/Cancel (AbortError restores the last good URL), Share draft, History (bounded to 20, non-array safe), param inputs preserve values across edits, preset chips, CSV BOM, "Show in graph", schema fetch failure tolerated, schema panel relocation at ≤900px.

**Watchlist / Compare / Gift**
- Watchlist: star/status delegation survives `innerHTML` re-renders; `syncWidgets` updates duplicates; `/api/recommend` seed caps match; lookup race guard `_addReq`; `buildForYou`/`buildFeed` gen/rev guards; `esc()` on every name, brand, `via`, `why` and `data-*`; `#ids=` parse (digits and commas only, 500 cap, `replaceState` clears the hash); `pgWatchlist` key matches Search.
- Compare: `_cmpReq` + `AbortController`, URL parse (handles `+`, bad `%`, dedupe, default Chanel/Dior), sort/swap logic, `/api/facets` cache recovery, responsive grid.
- Gift: seed cap 5 with dedupe, chip removal rebinding, outside-click close, loading/error states, validated gender/budget selects.

**Shared shell (`pg.js` / `pg.css`)**
- Status/age banner (`role` set, dismissible, nav height re-synced); `showUrlField` fallback dialog (Escape, focus restore); Share button (clipboard with execCommand fallback); `.tn-links` active tab centring and `aria-current`; `pgSparkSvg` and friends; palette sync via `MutationObserver` on `data-theme` and `body.class`.

**Not audited**
- Real rendering, touch behaviour, focus order, colour contrast values, and anything that needs a running server or ClickHouse. Contrast ratios were not measured. The ≤760px layouts were read from CSS, not rendered. Items tagged [A] were not individually re-read by me.

---

# Finding index

| ID | Sev | Page | One line |
|---|---|---|---|
| U1 | P1 | Gift | theme bootstrap in `<head>`: saved/system light never applies (known C2) |
| U2 | P1 | Playground | editor text transparent if `chsql.js` fails: invisible SQL |
| U3 | P1 | Shell | profile export omits watchlist; import label unreachable by keyboard |
| U4 | P2 | Shell | `pgPairHtml` unescaped `aOnly`/`bOnly` |
| U5 | P2 | Server | no CSP / nosniff / frame protection on pages |
| U6 | P2 | Server | `/` max-age=300; `/watchlist`,`/gift` no-store |
| U7 | P2 | Server | `<!--` not escaped in embedded JSON |
| U8 | P2 | All | theme not synced across tabs/OS change |
| U9 | P2 | Graph, Playground | missing `rel="icon"` (known C2) |
| U10 | P2 | All | C1/C2 deep-link and Back deviations (known) |
| U11 | P1 | Graph | details panel/overlays: no dialog semantics or focus handling |
| U12 | P1 | Graph | click-only controls (family, compare slot, recommend rows) |
| U13–U25 | P2 | Graph | stale legend, slider, hops lens, compare clears highlight, `r.ok`, timeouts, idle rAF, suggest/Escape, compare no-op, hash gaps, CSV formula, unescaped numerics, ARIA |
| U26 | P1 | Search | `trending` sort missing from `SORTS` |
| U27 | P1 | Search | second Enter drops NL filters |
| U28 | P1 | Search | Show more / CSV wrong `mv` after fallback |
| U29 | P1 | Search | facets failure kills chips |
| U30 | P1 | Search | failed load closes another detail |
| U31 | P1 | Search | drill-down rows not keyboard-reachable |
| U32–U39 | P2 | Search | focus trap, drawer semantics, labels, wear state, shortcuts, races, history/hash, misc |
| U40–U44 | P2 | Timeline | chip focus, `r.ok`, no chart alternatives, resize, vocab check |
| U45–U48 | P2 | Analytics | empty states/NaN, diff error hidden, legacy search link (known C1), resize focus |
| U49–U51 | P2 | Brand/Note | chart a11y, "Network error" on non-JSON, legacy query links |
| U52–U53 | P2 | Playground | `?q=` auto-run, CSV guard/ARIA gaps |
| U54 | P1 | Watchlist | malformed stored item bricks the page |
| U55 | P1 | Watchlist | feed card stuck on "loading…" |
| U56 | P1 | Watchlist | mobile labels off by one |
| U57 | P1 | Watchlist | false "nothing changed" |
| U58 | P1 | Watchlist | silent 50/200/1000 id caps |
| U59 | P1 | Watchlist | extras: no loading/error/stale guard |
| U60–U63 | P2 | Watchlist | add-path divergence, wear log, import/share validation, blind session |
| U64 | P1 | Compare | "comparing…" sticks |
| U65 | P2 | Compare | saved-view validation, delete, leak |
| U66 | P1 | Gift | dropdown not keyboard-usable |
| U67–U68 | P2 | Gift | diverges from shared shell; races and overflow |

**Counts:** P0: 0. P1: 19 (U1, U2, U3, U11, U12, U26–U31, U54–U59, U64, U66). P2: the other 49.

**Suggested order:** U1 (one-line move), U26 (one-word fix), U56 (three CSS strings), U2, U54, U55, U64, then the Search P1 set (U27–U30), then the keyboard-access group (U12, U31, U66, U3).
