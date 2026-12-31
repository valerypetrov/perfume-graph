# Product

## Platform

Web, single machine. ClickHouse plus a stdlib-only Python server on a
Mac, port 8090, published over Tailscale.

## Users

Primary: fragrance collectors with a shelf. They track what they love,
skip, and own, compare bottles, and look for dupes and layering ideas.
Secondary: buyers researching a next bottle, and gift buyers.

## Purpose

Explore the full Fragrantica catalogue (140,228 perfumes) through
community knowledge: a similarity graph from "smells like" votes,
faceted search, a gift finder scored on similarity and safety, and
trend analytics. The question it answers: what smells like this, what
is it worth, what should I try next?

## Positioning

Unlike static catalogue pages, every perfume gets a live graph, with a
composition-similarity fallback for perfumes with no community edges.
Local-first: sign-up free, and personal data never leaves the browser.
Personal data
(taste profile, saved views, wear log) lives only in browser
localStorage.

## Constraints

- Sign-up free; personal data stays in the browser.
- Snapshot-based history and diffs need two snapshots; hide them until
  the data exists.
- Private repo. No personal diary data or secrets in commits.
- UI changes are verified in a real browser before being called done.
- Undecided: public hosting or accounts.

## Voice and brand

Perfume Graph, flower mark. Plain language, no developer jargon in the
UI. Dark-first theme with light mode, teal accent, one shared shell on
all pages.

## Principles

1. Verify in the real browser.
2. Hide what the data cannot support.
3. Plain language.
4. Local-first privacy.
5. One shell, one voice.
