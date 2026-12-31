---
name: Perfume Graph
description: Local-first explorer for 140,228 perfumes: similarity graph, search, gift finder, trend analytics.
colors:
  accent: "#5fb3b3"
  accent-light: "#1f7a7a"
  bg-dark: "#0e1116"
  panel-dark: "#161b23"
  panel2-dark: "#1c232e"
  border-dark: "#2a3342"
  text-dark: "#dce3ec"
  muted-dark: "#8b96a5"
  bg-light: "#f4f5f7"
  panel-light: "#ffffff"
  panel2-light: "#e9ebf0"
  border-light: "#ccd3dc"
  text-light: "#1c2430"
  muted-light: "#5a6572"
  star: "#e0b252"
  up: "#4a9d6e"
  down: "#cf6b5e"
typography:
  body: { fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif", fontSize: "14px", lineHeight: 1.5 }
  headline: { fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif", fontSize: "21px", fontWeight: 700, lineHeight: 1.2 }
  title: { fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif", fontSize: "14px", fontWeight: 700, lineHeight: 1.3 }
  label: { fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif", fontSize: "12px", lineHeight: 1.4 }
rounded: { sm: "8px", md: "12px", lg: "14px", pill: "999px" }
spacing: { xs: "6px", sm: "8px", md: "16px", lg: "24px" }
components:
  button-primary: { backgroundColor: "{colors.accent}", textColor: "{colors.bg-dark}", rounded: "{rounded.sm}", padding: "7px 14px" }
  card: { backgroundColor: "{colors.panel-dark}", rounded: "{rounded.lg}", padding: "16px 18px" }
  chip: { backgroundColor: "{colors.panel2-dark}", rounded: "{rounded.pill}", padding: "3px 10px" }
  tab: { backgroundColor: "{colors.panel2-dark}", rounded: "{rounded.sm}", padding: "7px 14px" }
---

# Design System: Perfume Graph

Working tool for people who know what a perfume is. Dense with facts,
calm about it, built to be scanned. Dark-first instrument panel with a
light mode carrying the same hierarchy. One teal accent marks
interaction and state. Data is the decoration.

## Colors

Neutral gray-blue surfaces, one teal accent (#5fb3b3 dark, #1f7a7a
light). Star gold is ratings and owned state only. Direction and gender
colors are data, defined once in `shared/pg.css`.

- One accent only. Emphasis comes from weight, size, position.
- 1px borders on resting surfaces; shadows only on floating elements.

## Typography

System stack, no webfonts. Headline 21px/700 for page titles, title
14px/700, body 14px/1.5, label 12px. Functional text is 12px or above.

## Layout

Content caps at ~1060px. The graph page is full-viewport canvas with a
305px sidebar and a 370px detail panel. Cards stack with 14px gaps.
Below 760px the top nav becomes one scrolling row; below 640px pyramid
tiers stack one per row. Tables scroll inside their cards.

## Components

- Buttons: `pg-btn`, panel2 background, 1px border, 8px radius.
- Chips: pills, active chips fill with accent.
- Cards: panel surface, 14px radius, never nested.
- Navigation: sticky top nav, identical markup everywhere, canonical
  order: Graph, Search, Gift, Timeline, Analytics, Houses, Playground.
- Detail sheet: answer-first order: risk, smells-like, pyramid, rest.
- Trail bar: left-anchored next to the sidebar, content-width, grows
  with each pick, capped at the details panel edge.
- Icons: one stroke set (`pgIcon()` in `shared/pg.js`). No emoji icons.

## Rules

- Use the shared tokens from `shared/pg.css`. No private palette copies.
- Keep nav order and terminology identical on every page.
- Hide snapshot-only UI until two snapshots exist.
- Verify UI changes in a real browser at desktop and phone widths.
- No second accent, no nested cards, no developer jargon in the UI.
- Fixed bottom elements lift or yield instead of covering each other.
