# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

**Primary (inferred):** fragrance collectors who own a shelf — they track what they have, want, and have tried, compare bottles, and hunt for dupes and layering ideas. **Secondary (inferred):** people researching a next bottle before buying, and gift buyers picking something safe for someone else. Evidence: watchlist/shelf features, gift finder, compare, FEATURE-IDEAS.md forum research (`fragrantica-base/FEATURE-IDEAS.md`).

## Product Purpose

Explore the full Fragrantica catalogue (140,228 perfumes) through community knowledge instead of a static list: a similarity graph built from "smells like" votes, search with note/accord filters, a gift finder scored on value-for-money and safety, a local watchlist with shelf analytics, and trend analytics. Success means a user can answer "what smells like this, what is it worth, and what should I try next?" without leaving the app. Data lives in a local ClickHouse instance served by a stdlib-only Python server (LaunchAgent, port 8090).

## Positioning

**Inferred:** unlike Fragrantica's static pages, every perfume gets a live, dynamic graph — even unpopular ones with zero community edges get a composition-similarity fallback. The gift finder ranks by pairwise note-pyramid similarity and community safety, not raw popularity. The whole app is local-first: no accounts, no server-side user data.

## Operating Context

Single-machine deployment: ClickHouse + Python server on one Mac, published over Tailscale. Personal data (watchlist, wear log, saved views, profile) lives only in browser localStorage. UI is English-only; perfume names, brands, and notes stay in source language. Data arrives as periodic Fragrantica snapshots; when a second snapshot is missing, snapshot-only UI (history, diffs, drift) hides instead of showing empty states.

## Capabilities and Constraints

- Confirmed: no accounts; no server-side user data; watchlist/wear log/profile are localStorage-only.
- Confirmed: snapshot-based data — history/diff/drift features require two snapshots and must degrade gracefully.
- Confirmed: the workspace repo is private; personal diary data and secrets are never committed.
- Confirmed: every UI change is verified in a real browser before being called done.
- Undecided: whether the app should ever be hosted publicly or take accounts.

## Brand Commitments

- Name: **Perfume Graph** (flower mark).
- Voice: plain language, no developer jargon in user-facing text (no "Bayesian-shrunk", "anti-troll", "localStorage").
- Dark-first theme with a light mode; teal accent. One shared shell (nav, palette, components) across all pages.

## Evidence on Hand

- `fragrantica-base/FEATURE-IDEAS.md` — forum research on what perfume enthusiasts miss.
- Live data: 140,228 fragrances in ClickHouse (`fragrantica` database).
- `ARCHITECTURE.md` — server and data pipeline documentation.

## Product Principles

1. **Verify in the real browser** — a feature is not done until it is clicked through end-to-end.
2. **Hide what the data can't support** — snapshot-only UI stays hidden until the data exists; never show empty scaffolding.
3. **Plain language** — the UI speaks like a person, not like the code behind it.
4. **Local-first privacy** — personal data never leaves the browser.
5. **One shell, one voice** — nav order, components, and terminology are identical on every page.

## Accessibility & Inclusion

- WCAG AA contrast target (measured 4.97:1–14.6:1 across both themes).
- Visible keyboard focus ring on all interactive elements.
- 44px touch targets on narrow viewports (≤760px).
