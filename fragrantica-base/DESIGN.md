---
name: Perfume Graph
description: A local-first explorer for 140,228 perfumes — similarity graph, search, gift finder, and watchlist.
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
  body:
    fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif"
    fontSize: "14px"
    lineHeight: 1.5
  headline:
    fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif"
    fontSize: "21px"
    fontWeight: 700
    lineHeight: 1.2
  title:
    fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif"
    fontSize: "14px"
    fontWeight: 700
    lineHeight: 1.3
  label:
    fontFamily: "-apple-system, 'Segoe UI', Roboto, sans-serif"
    fontSize: "12px"
    lineHeight: 1.4
rounded:
  sm: "8px"
  md: "12px"
  lg: "14px"
  pill: "999px"
spacing:
  xs: "6px"
  sm: "8px"
  md: "16px"
  lg: "24px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.bg-dark}"
    rounded: "{rounded.sm}"
    padding: "7px 14px"
  button-primary-hover:
    backgroundColor: "{colors.accent}"
    rounded: "{rounded.sm}"
    padding: "7px 14px"
  card:
    backgroundColor: "{colors.panel-dark}"
    rounded: "{rounded.lg}"
    padding: "16px 18px"
  chip:
    backgroundColor: "{colors.panel2-dark}"
    rounded: "{rounded.pill}"
    padding: "3px 10px"
  tab:
    backgroundColor: "{colors.panel2-dark}"
    rounded: "{rounded.sm}"
    padding: "7px 14px"
---

# Design System: Perfume Graph

## Overview

**Creative North Star: "The Field Guide"** *(provisional — inferred from the incumbent UI; confirm or replace)*

Perfume Graph is a working tool for people who already know what a perfume is. The design behaves like a well-made field guide: dense with facts, calm about it, and built to be scanned repeatedly — never a marketing page, never a storefront. Every surface answers a collector's question (what smells like this? what is it worth? what should I try next?) with the evidence on screen: votes, shared notes, longevity, safety.

The visual world is a dark-first instrument panel with a light mode that carries the same hierarchy. One accent (teal) marks the interactive and the important; everything else is neutral surface. Data is the decoration.

**Key Characteristics:**

- Dark-first, light-complete: both themes carry the same hierarchy, contrast, and tokens.
- One shell everywhere: identical nav order, components, and terminology on all pages.
- Evidence on screen: votes, shared notes, and safety figures sit next to every claim.
- Plain language: no developer jargon, no marketing voice.
- Snapshot-honest: features that need two data snapshots hide until the data exists.

## Colors

The palette is a neutral instrument-panel gray-blue with a single teal accent. Direction and gender colors are semantic data colors, defined once in `shared/pg.css` and read by canvas, SVG, and CSS alike.

### Primary

- **Instrument Teal** (#5fb3b3 dark / #1f7a7a light): the only accent — interactive elements, active states, focus rings, current selections. On light backgrounds it is darkened to hold contrast.
- **Star Gold** (#e0b252 dark / #8f6714 light): ratings and "have" state only; never decoration.

### Neutral

- **Panel Dark** (#0e1116 / #161b23 / #1c232e): page background, card surface, raised surface — tonal layering instead of shadows.
- **Panel Light** (#f4f5f7 / #ffffff / #e9ebf0): the same three steps in light mode.
- **Border** (#2a3342 / #ccd3dc): every card, control, and divider uses a 1px border.
- **Text** (#dce3ec / #1c2430) and **Muted** (#8b96a5 / #5a6572): primary and secondary text; muted holds ≥4.9:1 in both themes.

### Named Rules

**The One Accent Rule.** Teal marks interaction and state only. If a surface needs emphasis, reach for weight, size, or position — never a second accent color.

**The Data Color Rule.** Direction and gender colors (oriental, floral, fougère, woody, gourmand, leather, chypre, fresh; female, male, unisex) are data, defined once in `shared/pg.css`. Pages never keep private copies.

## Typography

**Body Font:** system stack (`-apple-system, 'Segoe UI', Roboto, sans-serif`) — the app is a local tool; no webfonts are loaded. **Display Font:** same stack, weight does the work.

### Hierarchy

- **Headline** (21px, 700): page titles only.
- **Title** (14px, 700): card headings and detail names.
- **Body** (14px, 1.5): default text; measure stays under ~75ch in prose areas.
- **Label** (12px, 1.4): metadata, hints, chips, table cells. 12px is the floor for functional text; 11px is reserved for decorative uppercase section labels only.

## Layout

- Content containers cap at ~1060px; the graph page is full-viewport canvas with a 305px sidebar and a 370px detail panel.
- Cards stack with 14px gaps; card padding 16–18px. Tight groups, generous separation; more space above a heading than below it.
- Breakpoints: 900 / 820 / 760 / 720 / 640 / 600 / 560 / 480 / 400 / 360px. Below 760px the top nav becomes one horizontally scrolling row; below 640px the pyramid tiers stack one per row.
- Tables scroll horizontally inside their cards (`overflow-x:auto`), never the page.

## Elevation & Depth

Flat tonal layering: page → panel → panel2, separated by 1px borders. Shadows appear only on floating elements (popovers, modals, the trail bar, the compare tray) — soft, offset, blurred.

### Shadow Vocabulary

- `0 6px 24px rgba(0,0,0,.35)` — floating bars (trail, path).
- `0 8px 28px rgba(0,0,0,.4)` — popovers and views menu.
- `0 10px 40px rgba(0,0,0,.4)` — modal cards.

**The Border-or-Shadow Rule.** Declare elevation once: a 1px border on resting surfaces, a shadow only when the element floats above content.

## Shapes

- Cards: 14px radius. Controls: 8px. Chips and tags: full pills (999px). Icon buttons: 8px or 50% circles.
- Borders: 1px solid `var(--border)` everywhere; no one-sided accent bars.
- Icons: one stroke icon set (`pgIcon()` in `shared/pg.js`, 1.8 stroke, 24 viewBox). No emoji as icons.

## Components

**Buttons** — `pg-btn` (panel2 background, 1px border, 8px radius, 7×14 padding). `.primary` fills with accent; `.quiet` is border-only. Hover moves the border to accent. 44px minimum height under 760px.

**Chips** — pill-shaped filter controls (panel2, 3×10 padding). Active chips fill with accent and get `aria-pressed`. Filter chips are dense by design; the top nav, not chips, carries the 44px touch rule.

**Cards** — panel surface, 1px border, 14px radius, 16–18px padding. Never nested cards; a card contains rows, not other cards.

**Navigation** — sticky top nav, identical markup on every page: brand, links in one canonical order (Graph, Search, Gift, Watchlist, Timeline, Analytics, Houses, Playground), right-side actions. Active link is accent-filled.

**Detail Sheet** — answer-first order: risk, "Smells like", pyramid, then the rest. Badges stay on one level (nowrap + scroll). The "why similar" link is pinned to the card bottom so it aligns across a row regardless of name length.

**Trail Bar** — bottom strip that morphs: one pick is a pill on the right; two or more stretch across the bottom, stopping at the details panel edge. Clicks pass through its gaps to the canvas.

**Tables** — 12px cells, numeric columns right-aligned, horizontal scroll inside the card.

## Do's and Don'ts

### Do:

- **Do** use the shared tokens from `shared/pg.css` — define colors once, read them everywhere.
- **Do** keep nav order, component names, and terminology identical on every page.
- **Do** hide snapshot-only UI until two snapshots exist, instead of showing empty states.
- **Do** verify every UI change in a real browser at desktop and phone widths.
- **Do** keep functional text at 12px or above; 11px only for decorative uppercase labels.

### Don't:

- **Don't** introduce a second accent color or a private copy of the palette.
- **Don't** use emoji as icons — use `pgIcon()` stroke icons.
- **Don't** show developer jargon ("Bayesian-shrunk", "anti-troll", "localStorage") in user-facing text.
- **Don't** nest cards, add kickers/eyebrows above headings, or use gradient text.
- **Don't** let a fixed bottom element (trail, dock, hint) cover another one — lift or yield instead.
