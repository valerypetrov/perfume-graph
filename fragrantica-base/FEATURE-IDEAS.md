# Perfume Graph — Feature Ideas (research report)

Date: 2026-12-21. Scope: research + proposals only. No code was changed.

## 0. Read this first: evidence quality

The brief asked for forum quotes with URLs. Access was limited, so evidence is graded:

| Source | Status |
|---|---|
| reddit.com (r/Perfumes, r/fragrance, r/FragranceFind, r/PerfumeClub) | **Not reachable.** The search tool rejects the domain ("not accessible to our user agent"). No Reddit quotes exist in this report. |
| basenotes.com | **Fetch returns HTTP 403.** Only search-result snippets (summaries of thread contents) were available, not full posts. |
| skool.com/bos ("Stepping Away from Fragrantica") | Page readable, but only the opening post. The 50 replies were not visible. |
| parfumo.com forum, Trustpilot, retailer/app-store pages, blogs | Snippets only. |

Evidence tags used below:
- **[V]** verbatim wording that appeared in a search snippet (short quote).
- **[P]** a paraphrase from a search-result summary. Not a quote. Treat as a lead, not proof.
- **[M]** market signal: competing apps and sites already ship it. This is not a user complaint.
- **[none]** no evidence found after 2-3 phrasings. The idea is an inference from the data.

Almost nothing here is a first-hand Reddit complaint. Before committing engineering time to an L-sized item, it is worth validating by hand on Reddit. Suggested searches are in section 6.

---

## 1. Inventory: what already exists

### 1.1 Pages
| Route | Template | What it is |
|---|---|---|
| `/` | `base-graph-template.html` | Force graph (top-500 per direction) plus a 140k point cloud. Colour modes, consensus edges, bridge highlighting, on-demand neighbour expansion, compare, path finder, random pick. |
| `/search` | `search-template.html` | Faceted search over all 140k perfumes. Saved searches (localStorage), CSV export, compare mode, "Wear today" overlay, detail modal. |
| `/timeline` | `timeline-template.html` | Launches per decade, direction mix, notable releases. |
| `/analytics` | `analytics-template.html` | Direction mix, most wanted, trending, beast-mode performers, hidden gems, perfumers, "what people say", snapshot diff. |
| `/compare` | `compare-template.html` | House vs House. |
| `/brand/<name>`, `/perfumer/<name>`, `/note/<name>` | `brand-/note-template.html`, plus the perfumer overlay in `/search` | Dossiers. The brand page has collections (`collection_history`). |
| `/watchlist` | `watchlist-template.html` | Private shortlist in localStorage. Stars, Have/Want/Tried, "Blind session", "For you" recommendations, "Changes since last snapshot", "Smells-like feed", share link, JSON export. |
| `/playground` | `playground-template.html` | Read-only SQL over 4 whitelisted tables. |
| `shared/pg.js`, `pg.css`, `chsql.js` | | Shared nav, theme and palette. |

### 1.2 API (graph_server.py `_route_GET`)
`/api/cloud`, `/api/force`, `/api/notes`, `/api/note_filter`, `/api/note_perfumes`, `/api/families`, `/api/family_perfumes`, `/api/neighbors`, `/api/similar_batch`, `/api/similar_ex` ("Like this, but…" with a family, house or note exclusion), `/api/result_stats`, `/api/random`, `/api/lookup`, `/api/facets`, `/api/suggest`, `/api/search`, `/api/search_relax`, `/api/collection_history`, `/api/perfume` (includes dupes and layer ideas), `/api/perfume_batch`, `/api/wear_today` (season × daypart), `/api/desc`, `/api/opinion_phrases`, `/api/perfumer`, `/api/brand`, `/api/note`, `/api/recommend` (up to 5 favourites plus negative seeds), `/api/occasion` (office / date / gym), `/api/timeline`, `/api/note_shifts`, `/api/note_trend`, `/api/compare_houses`, `/api/analytics`, `/api/export.csv`, `/api/path`, `/api/pair`, `/api/history`, `/api/metrics`, `/api/health`, `/api/status`, `/api/snapshot`, `/api/snapshot_diff`, `/api/refresh`, `/api/playground`.

### 1.3 Data
| Table | Key columns |
|---|---|
| `fragrances` (~140k, current state) | `brand`, `name`, `slug`, `collection`, `year`, `gender` (official), `family` / `family_norm` (top-30), `direction` (9, stored in RU), `perfumers[]`, `top/middle/base_notes[]`, `flat_notes[]`, `accords[]` (ordered by strength), `rating_avg/votes/hist`, `longevity_avg/hist`, `sillage_avg/hist`, `price_value_avg/hist`, `have/had/want/people`, `seasons{}`, `community_gender{}`, `daypart{}`, `popularity`, `description`, accent-folded search keys. |
| `fragrance_similar` (~2.5M) | `id`, `similar_id`, `kind` (`reminds` = carousel votes, `also_liked` = algorithmic), `up_votes`, `down_votes`. |
| `perfume_opinions` (~217k rows, only ~12.8k perfumes) | `kind` (pros/cons), standardized `text`, `up_votes`, `down_votes`. |
| `fragrance_snapshots` | Per-date copy of year, gender, rating, votes, want/have/had, popularity. Powers snapshot diff and sparklines. Needs ≥2 snapshots. |
| `scent_families` | Family assignments. |
| `fragrantica_comments.comments` | `pid`, `lang`, `author`, `date`, `text`, `rating` (reviewer's own), `votes_json` (per-reviewer longevity/sillage/seasons/gender/relation). ARCHITECTURE.md says ~351k rows. The local `comments.jsonl` has 74,567 rows in 5 languages. **No server route or page reads this database** (grep for `fragrantica_comments` in server and templates is empty). |

### 1.4 Not present (verified)
- Absolute prices or currency. Only the `price_value_avg` perception score exists, mapped to luxury / mid / budget tiers.
- Any "discontinued", "reformulated" or batch/version field.
- Concentration (EDT/EDP/Parfum) as a field. It only appears in names.
- Per-user wear log, cost per wear, decant or sample inventory.
- Any use of comment text.
- Note exclusion **does exist** (Exclude notes / accords / "Avoid phrase"), so it is not proposed.

### 1.5 Already covered (do not rebuild)
Dupes with price-tier arrow ("Better-value alternatives"), Layer ideas, occasion tabs (office/date/gym), Wear-today (season × daypart), recommendations from favourites with dislikes, Blind session, controversial sort, Bayesian top-rated, troll gate, "Avoid phrase" filter, saved searches, compare, path finder, "Like this, but…".

---

## 2. Pain points found (with evidence)

| # | Pain | Evidence | Tag |
|---|---|---|---|
| A | Community note pyramids are unverified, so they can be wrong. | "the notes are voted by community and put in, without any real verification on accuracy, it can end up risking misinformation" — Skool post, https://www.skool.com/bos/stepping-away-from-fragrantica. A Basenotes member in https://basenotes.com/threads/whats-with-fragrantica.554263/ is reported to say Fragrantica's "scent descriptions and note trees" can be "less dependable" (snippet paraphrase). | [V] + [P] |
| B | "Similar fragrances" lists contain bad matches. | "I've seen weird suggestions here but nothing like at Fragrantica." — Parfumo forum, https://www.parfumo.com/forums/post/170566. The same thread says people sometimes add similars just by searching notes. | [V] |
| C | Suspected fake, AI-written or non-owner reviews, and suspected vote manipulation. | Trustpilot reviewers say Fragrantica reviews look AI or bot written and that reviewers never owned the perfume (https://www.trustpilot.com/review/www.fragrantica.com?page=4). One buyer says they bought Lattafa scents on those reviews and found little sillage or longevity. Basenotes "Hype and bullshit" says a new release was "running high" in Fragrantica's Best 2025 voting and the poster assumed manipulation (https://basenotes.com/threads/hype-and-bullshit.570809/). | [P] |
| D | Dupes disappoint on longevity. | A dupe-guide blog calls longevity "The most common complaint, and the fairest one" (https://fragplace.com/en/blog/fragrance-dupes-vs-originals-are-cheap-perfume-alternatives-worth-it.md). Trustpilot dupe-seller pages report weak wear (https://au.trustpilot.com/review/dittofragrances.com?page=8). Skinsort says "two products can look alike and have little in common" (https://skinsort.com/dupes?category=fragrance). | [V] + [P] |
| E | Collection gaps: "what is my collection missing?" | Basenotes thread https://basenotes.com/threads/what-is-my-collection-missing.480622/. Replies suggest leather, vetiver, citrus, rose and a family checklist (oud, tobacco, gourmand, amber, incense, vanilla, animalic). Snippets only. | [P] |
| F | Seasonal rotation and wardrobe thinking. | Fragplace says check a wardrobe "by family and by occasion rather than by bottle count" (https://fragplace.com/en/blog/what-is-a-fragrance-wardrobe-and-why-it-matters). The same page is a retailer's blog. | [P] |
| G | Reformulation and batch uncertainty: the same name, but is it the old juice? | A batch code "tells you which production run" but not the formula. Basenotes says there is "no technical standard for what constitutes reformulation" (https://basenotes.com/threads/what-technically-legally-counts-as-a-reformulation.483267/). Practical advice is to compare old and new bottles side by side (https://whatscent.app/magazine/reformulations-identifying-versions). | [P] |
| H | Discontinued scents and finding replacements. | Replacements "rarely match exactly"; vintage eBay buyers end up with reformulations. One reader says they "bought 2 bottles of "vintage" Lauren on eBay and had to return both because they were both reformulations!" Source is among the results for that query: https://boisdejasmin.com/?p=21509 and https://nstperfume.com/2018/06/25/what-to-do-when-your-favorite-perfume-is-discontinued. I could not pin the quote to one URL. | [V] (unattributed) |
| I | Longevity/sillage votes reflect the rater's climate and skin. | A regional article argues enthusiast forums are dominated by people in a different climate, so their longevity and sillage reads may not match readers elsewhere (https://thenodmag.com/content/perfume-fragrance-indian-skin-changes-notes — URL from a snippet, content not verified). Humidity vs projection effects are in https://www.scento.com/blog/how-weather-affects-perfume-longevity. | [P] |
| J | Flankers: which version do I buy? | Guides say flanker naming "is not standardised" and to compare the pyramids; "if the pyramids differ meaningfully, expect a different perfume" (https://theperfumespot.com/what-is-a-fragrance-flanker-intense-elixir-le-parfum-more-explained/, https://whatscent.app/magazine/what-is-a-flanker-perfume). Basenotes has a "flanker trap" discussion (https://www.skool.com/bos/the-flanker-trap-why-i-never-trust-anyone-who-hypes-flankers). | [P] |
| K | Find your taste from what you already love. | "look up the notes of the fragrances you already love and identify the repeat offenders" — buying-guide snippet (retailer editorial; the source is among https://www.rituals.com/en-us/mag/home-and-lifestyle/your-guide-to-understanding-fragrance-and-finding-one-you-love-5mQZqz5iIlmnm16HWeFWlh results). Another editor: "when a fragrance has three or more notes I like in it, I know it's going to be a winner". | [V] |
| L | Fragrantica lacks features that Parfumo is credited with. | A Skool poster (https://www.skool.com/bos/stepping-away-from-fragrantica?p=c7e33992) lists: random pick, an advisor by season, daytime and formality, most-worn tracking and a voted "best to layer with" list. These are one user's claims, and the thread is partly a political dispute. Fragplace says neither site answers "what you actually wear rather than what you own". | [P] + [M] |
| M | Gifting: buy for someone else. | Gift guides say to find the recipient's taste by family, set a budget, and pick unisex or a discovery set if unsure (https://theperfumeshop.com/blog/fragrance/how-to-choose-perfume-for-your-partner). Editorial, not user complaints. | [M] |
| N | Collection apps ship a recurring feature set. | App-store listings: cost per wear, fill-level and burn-rate, decant tracking in mL, wishlist priority and price, buy/skip advisor with note-overlap vs owned bottles, weather advisor, dupe detection (https://apps.apple.com/app/id6759278187 "Drydown", https://apps.apple.com/us/app/id6761390616 "ScentBuddy", https://apps.apple.com/app/id6760923912 "ScentCast"). Marketing text, not demand evidence. | [M] |
| O | Allergen avoidance (oakmoss, coumarin). | Only regulatory sources (EU SCCS). I found no consumer-facing filter and no user quote. | [none] |

---

## 3. Proposals

Legend. Effort: S ≤ 1 day, M ≈ 2-5 days, L > 1 week. Priority: P0 quick win, P1 next, P2 later, P3 moonshot. "Covered?" marks overlap with existing features.

### F1. Shelf gap analyzer ("what is my collection missing?")
- **Pain:** E, F. Collectors ask forums what their shelf lacks. A checklist of families and occasions is the typical answer.
- **Data we have:** watchlist `Have` items (localStorage IDs) joined to `family_norm`, `direction`, `accords`, `seasons`, `daypart`, `community_gender`.
- **New data:** none.
- **UI:** extension of `/watchlist`. A coverage matrix (season × daypart, family, and a note checklist of oud, tobacco, gourmand, amber, incense, vanilla, animalic, leather, vetiver, citrus, rose). Empty cells link to top-rated perfumes in that cell via `/api/wear_today` or search.
- **Covered?** Partially. `/api/recommend` suggests neighbours of favourites but never reports gaps.
- **Effort:** M. **Priority:** P0/P1.

### F2. Scent DNA / taste profile from Have + Want
- **Pain:** K. Users manually look up notes of perfumes they love and hunt for repeats.
- **Data:** the same shelf IDs, plus `top/middle/base_notes`, `accords`, `year`, `family_norm`.
- **New data:** none.
- **UI:** `/watchlist` panel, with a shareable card. It shows the top notes and accords weighted by stars, a decade skew, and "you never rate X above 3 stars" from Tried/low-star items. A button turns the top 3 notes into a pre-filled `/search` hash.
- **Covered?** Not covered. Recommend uses graph edges, not an explicit note profile.
- **Effort:** S-M. **Priority:** P0.

### F3. "Wear from my shelf today"
- **Pain:** F, L. "Which of my bottles fits today?"
- **Data:** `seasons`, `daypart` maps per owned perfume.
- **New data:** none.
- **UI:** a "My shelf" toggle on the existing Wear-today overlay in `/search`, and a button on `/watchlist`. The ranking reuses `build_wear_today` smoothing but scopes to IDs.
- **Covered?** Partially: Wear-today exists but ranks the whole catalogue.
- **Effort:** S. **Priority:** P0.

### F4. Dupe performance delta
- **Pain:** D. Cheaper clones "look alike" but fade faster.
- **Data:** `longevity_avg/hist`, `sillage_avg/hist`, `price_value_avg`, `rating_avg` for both the original and each dupe.
- **New data:** none.
- **UI:** extend dupe cards in the `/search` detail modal with "Longevity −0.6 · Sillage −0.2 vs original" chips and a vote-count floor. The same data can add a "performance ≥ original" filter.
- **Covered?** Partially: dupes show the price-tier arrow and rating, not performance.
- **Effort:** S. **Priority:** P0.

### F5. "Why is this similar?" explanation and low-overlap flag
- **Pain:** B. Weird "similar" entries.
- **Data:** `fragrance_similar` votes, plus note and accord overlap (Jaccard) computed from `fragrances`.
- **New data:** none.
- **UI:** a tooltip or badge on every smells-like card and graph edge: "7 shared notes · 3 of 4 accords · 41▲/12▼". Add a "hide weak matches" toggle (low overlap and low votes).
- **Covered?** Partially: dashed consensus edges and compare "Shared DNA" exist. No per-edge reason.
- **Effort:** S-M. **Priority:** P0.

### F6. Blind-buy risk score
- **Pain:** C, D. Buying unsampled from inflated reviews.
- **Data:** `rating_votes`, `rating_hist` spread, controversy, share of "cons" in `perfume_opinions` (weak, synthetic, headache), `have/had` ratio (had ≫ have signals regret), `longevity_avg`, `want`.
- **New data:** none.
- **UI:** a coloured badge ("safe blind buy / sample first / risky") in the detail modal and search cards, with a drill-down listing its inputs.
- **Covered?** Partially: the troll gate and the Controversial sort exist.
- **Effort:** M. **Priority:** P1.

### F7. Reviews-search and "what reviewers say" from the comments DB
- **Pain:** A, C. Voted metadata is questionable; real review text is more trusted.
- **Data:** `fragrantica_comments.comments` (`text`, `lang`, `rating`, `date`) joined to `fragrances`.
- **New data:** none, assuming the full FragDB load is done. The local file has 74.5k rows across 5 languages. ARCHITECTURE.md cites ~351k.
- **UI:** a new "Reviews" tab in the perfume modal, plus a text-search facet ("reviews mention: 'office'"). The comments DB is currently not exposed anywhere.
- **Covered?** Not covered.
- **Effort:** M. **Priority:** P1.

### F8. Opinion coverage extension: derive pros/cons phrases from comments
- **Pain:** A. `perfume_opinions` covers only ~12.8k of 140k perfumes, so "People say" is empty for most of the catalogue.
- **Data:** comments text plus the existing phrase vocabulary (the standardized phrases serve as a classifier lexicon).
- **New data:** none, but it needs a keyword or embedding pass.
- **UI:** extends the existing "What people say" bars and the "People say" / "Avoid phrase" facets, with a "from reviews" label.
- **Covered?** Partially, and only for 9% of perfumes.
- **Effort:** L. **Priority:** P2.

### F9. Flanker family view
- **Pain:** J. Which Intense/Elixir/Parfum should I buy?
- **Data:** `name` prefix grouping within `brand`, plus `top/middle/base_notes` diffs, `rating_avg`, `longevity_avg`, `sillage_avg`, `year`, `fragrance_similar` edges.
- **New data:** none. Concentration is parsed from the name.
- **UI:** a "Versions" section in the detail modal: a table of siblings with pyramid diff, rating and performance, and "buy this one if you want X" derived from deltas. Add a link to `/brand/<name>`.
- **Covered?** Partially: `collection_history` groups by collection on the brand page. Flankers are not grouped.
- **Effort:** M. **Priority:** P1.

### F10. Gift finder
- **Pain:** M. Buying for someone with unknown taste.
- **Data:** accords, families, `community_gender`, `price_value_avg` tier, `rating_avg`, controversy, `have` (popularity).
- **New data:** none.
- **UI:** a new `/gift` wizard (or a `/search` preset): up to 3 perfumes they like or 2 accord sliders, gender, budget tier. It outputs "crowd-pleasers", low controversy and high rating, with a safe-pick flag. It reuses `/api/recommend`.
- **Covered?** Partially: recommend plus filters can do it manually.
- **Effort:** M. **Priority:** P1.

### F11. More occasion tabs
- **Pain:** F, L, M. Office/date/gym are covered. Competitor advisors add formality and more occasions.
- **Data:** `perfume_opinions` text, regexes added to `OCC_ASPECTS` (wedding, travel, winter holiday, school, summer day, compliment-getter), `daypart`.
- **New data:** none.
- **UI:** extra tabs on the Wear-today overlay.
- **Covered?** Partially, by 3 tabs. Note the opinions table covers only 12.8k perfumes.
- **Effort:** S. **Priority:** P0.

### F12. Climate-aware performance
- **Pain:** I. Ratings from other climates mislead.
- **Data:** `comments.votes_json` (per-reviewer longevity/sillage) × `comments.lang` as a weak regional proxy (the sample has 5 languages).
- **New data:** none in theory. First verify that `votes_json` is populated in the full load. In the local file 74,542 of 74,567 rows have the key, but I did not inspect its content.
- **UI:** an optional "performance by reviewer language" bar in the modal. A true climate view needs a location signal that the data lacks.
- **Covered?** Not covered.
- **Effort:** M. **Priority:** P2.

### F13. Temperature/humidity "Wear today"
- **Pain:** L, I. Weather-based advisors are a competitor feature.
- **Data:** `seasons`, `daypart`. Map a temperature input to a season weight.
- **New data:** optional free weather API call, made client-side (no user data sent to the server).
- **UI:** a slider or geolocation button on the Wear-today overlay.
- **Covered?** Partially: season and daypart pickers exist.
- **Effort:** S-M. **Priority:** P2.

### F14. Reformulation and rating-drift watch
- **Pain:** G, H. "Did it change?"
- **Data:** `fragrance_snapshots` (rating and want over time) plus comments mentioning "reformulated", "new batch", "used to be", by date.
- **New data:** needs ≥2 snapshots (the weekly refresh creates them). Note the snapshot table has no notes column, so pyramid changes cannot be detected from it.
- **UI:** a badge "rating dropped 0.3 since 2026-09" or "reviewers mention reformulation (N)", surfaced in the modal and on the watchlist "Changes" section.
- **Covered?** Partially: snapshot diff and watchlist "Changes since last snapshot" exist for rating, want and new releases.
- **Effort:** M. **Priority:** P2.

### F15. Discontinued/vintage replacement finder
- **Pain:** H. Replacements "rarely match exactly".
- **Data:** `fragrance_similar` plus `reminds` votes, plus comments mentioning "discontinued".
- **New data:** a reliable discontinued flag is needed. The sources I found are brand customer service, retailers and forums, and there is no authoritative directory. This needs a new source, which is uncertain.
- **UI:** a "Discontinued?" toggle and a "Closest living alternative" panel.
- **Covered?** Partially: smells-like and dupes already give alternatives, but without any discontinuation signal.
- **Effort:** L. **Priority:** P3.

### F16. Wear log, cost per wear and decant tracker
- **Pain:** N, L. Competitor apps all offer it, and Fragplace says no big site answers what you actually wear.
- **Data:** user-entered, in localStorage like the watchlist.
- **New data:** none (private). Price is user-entered, because the base has no absolute prices.
- **UI:** a new tab in `/watchlist`: last-worn, wears, ml left, cost per wear, wishlist priority.
- **Covered?** Not covered. Watchlist status (`have/want/tried`) is ownership only.
- **Effort:** M. **Priority:** P2. It extends scope from exploration to a personal tool.

### F17. Layering scorer on your own shelf
- **Pain:** L. A voted layering list is cited as a Parfumo strength.
- **Data:** `build_layer_ideas` exists. Add pyramid complementarity (shared base and distinct tops) over shelf IDs.
- **New data:** none. Voted layering needs a real vote source, so this stays algorithmic.
- **UI:** a "Layer on my shelf" button in `/watchlist`.
- **Covered?** Partially: Layer ideas exist in the modal for any perfume.
- **Effort:** S-M. **Priority:** P2.

### F18. Discovery-set builder (minimal samples to try)
- **Pain:** K, M. Overwhelmed by 140k options. Sampling first is the repeated advice.
- **Data:** accord/note vectors plus ratings. A set-cover or max-diversity pick that spans the user's liked families.
- **New data:** none.
- **UI:** "Pick 5 samples that cover my taste" on `/watchlist` or `/gift`.
- **Covered?** Not covered. The watchlist's Blind session picks randomly.
- **Effort:** M. **Priority:** P2.

### F19. Review-integrity signals
- **Pain:** C. Suspected bot or non-owner reviews and vote manipulation.
- **Data:** comments `author`, `date`, `rating`, `lang`. Look for date bursts, authors with many identical ratings, and rating spikes for new releases (snapshots).
- **New data:** none. The comments data is already there.
- **UI:** a "review burst" flag in the modal and an analytics panel "most suspicious launches". It must be worded as a statistical signal, not an accusation.
- **Covered?** Partially: the troll gate (≥60% own-or-had votes) is a related heuristic.
- **Effort:** M-L. **Priority:** P3 (high false-positive risk).

### F20. Note-trust indicator
- **Pain:** A. Note pyramids are unverified.
- **Data:** compare listed notes to the accord list and to notes mentioned in review text (comments) for the same perfume.
- **New data:** none, assuming the comments are loaded.
- **UI:** a per-note "mentioned by reviewers" dot in the pyramid.
- **Covered?** Not covered.
- **Effort:** L. **Priority:** P3 moonshot.

### F21. Real price in the buyer's currency
- **Pain:** M, N. Budgets need real numbers. The base has only a perception score.
- **Data:** none locally.
- **New data:** a retailer or price API. This has terms-of-service and scraping risk, so check licences first.
- **UI:** a price band on cards and a "price per ml" sort.
- **Covered?** Partially: the luxury/mid/budget tier from `price_value_avg`.
- **Effort:** L. **Priority:** P3.

### F22. Allergen/sensitivity presets
- **Pain:** O. No user evidence found, so this is a hypothesis.
- **Data:** note names (oakmoss, tonka, lavender, and similar), via the existing exclude-notes filter.
- **New data:** an allergen-to-note mapping. It is only a proxy, since full formulas are not listed.
- **UI:** presets in the Exclude section of `/search`.
- **Covered?** Mostly: the Exclude notes/accords filter exists. Only the preset layer is new.
- **Effort:** S. **Priority:** P3. A medical-sounding claim needs a clear disclaimer.

---

## 4. Ranked top 10

| Rank | Feature | Why |
|---|---|---|
| 1 | F2 Scent DNA from Have + Want | Automates the most-cited manual workflow (K). Zero new data. |
| 2 | F1 Shelf gap analyzer | Directly answers the recurring "what is my collection missing?" thread (E). Zero new data. |
| 3 | F4 Dupe performance delta | Hits the top dupe complaint (D) and is a tiny change on an existing card. |
| 4 | F5 "Why similar?" explanation | Addresses the "weird suggestions" complaint (B) and strengthens the project's core similarity graph. |
| 5 | F3 Wear from my shelf | Small change that links Wear-today to the watchlist. |
| 6 | F7 Reviews tab from the comments DB | Unlocks an unused dataset, and trusted real text (A, C). |
| 7 | F6 Blind-buy risk score | Combines existing signals into one verdict (C, D). |
| 8 | F9 Flanker family view | A clear gap (J), and the data is local. |
| 9 | F10 Gift finder | Real use case (M), mostly an assembly of existing endpoints. |
| 10 | F11 More occasion tabs | Cheap extension of a working feature. Limited by the 12.8k-perfume opinion coverage. |

## 5. Quick wins (current data only, no new scraping)

F2, F1, F3, F4, F5, F11 (S-M each, one to three days) and, with a little more work, F6, F9, F10, F17 and F22. F7 is also zero new scraping, but it depends on the comments load being complete.

Suggested first sprint: F4 → F3 → F5 → F2 → F1.

## 6. Gaps and suggested validation

- Reddit evidence is missing. Before building F6, F10 or F14, manually search r/Perfumes, r/fragrance, r/FragranceFind and r/PerfumeClub for: "wish Fragrantica", "blind buy", "collection gap", "reformulation", "dupe longevity", "layering".
- Basenotes threads worth reading directly (the fetch was blocked, so use a normal browser): `what-is-my-collection-missing.480622`, `whats-with-fragrantica.554263`, `how-do-you-know-when-a-new-batch-is-out.484954`, `hype-and-bullshit.570809`.
- The Skool thread has 50 replies that were not visible. They may contain more feature wishes.
- Several sources are competitor blogs or app listings (Fragplace, WhatScent, retailer guides). They show what products ship, not what users demanded.
- No evidence was found for F22 (allergens) or F12 (climate-adjusted ratings), beyond a single regional article.
- Fragrantica's rating formula and similar-list algorithm are not documented in anything found, so claims about them stay unverified.
