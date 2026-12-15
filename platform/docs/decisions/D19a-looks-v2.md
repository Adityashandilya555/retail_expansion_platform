---
id: D19a
title: A theme preset is a complete look
status: accepted
date: 2026-12-08
amends: D19 (ADR-001, 2026-10-15)
plan: S3-38 (issue 236), part of S3-35 (epic 233)
decision-makers: Adi (repo owner)
---

# D19a: a theme preset is a complete look

> Amends D19 / ADR-001. Proposed in S3-38 and **accepted by Adi on 2026-12-08** as written below.
> This copy lives in the repo next to the product spec. It is filed in the decisions vault
> (`vault/20-Decisions/` in the Retailexpansion workspace, outside this repo) as **ADR-003**,
> accepted 2026-12-08.

## Context and problem statement

D19 (ADR-001, 2026-10-15) gave every client the same Mantine UI with a **theme preset** chosen by us:
palette, neutrals and radius (in code, `PresetOverrides` held only `gray`, `dark`, `radius` and
`headingsFontWeight`), plus per-user light/dark/auto and an accent. There were two presets, `quartz`
and `warm`.

That keeps every client on one codebase, but every client also gets the same grey app. There is no
way to give a café chain the warm, dark "espresso" feel of the retailexpansion.in admin, or a finance
client a crisp navy look, without writing code. The product plan always meant theme packs to carry
type, colour, spacing, radius and motion (`vault/10-Plans/z-matrix-product.md`, UI); D19 narrowed it
further than it needed to.

## Decision drivers

- One codebase, one set of components and layouts for every client (D19's core, and D14's).
- A client's look changes with a publish, never a deploy.
- WCAG AA in every look and scheme, proven by tests, not by eye.
- The client app's initial JS budget (310 kB gzip since S3-46): a look must not ship every font.
- An older shell must still draw a release made for a newer one (D14).

## Considered options

1. **Keep D19 as is**: presets change neutrals, radius and heading weight only.
2. **Presets become complete looks**: a preset may set palette, display font, surface, background,
   default scheme, density and motion level; still no per-client components or layouts.
3. **Client-made themes**: each client edits tokens (colours, fonts) in the console or the agent.

## Decision outcome

Chosen option 2: **"a preset may set palette, display font, surface, background, default scheme,
density and motion level; still no per-client components or layouts."**

- **Palette:** the neutrals (Mantine's `gray` and `dark`), whether the page canvas sits a step off
  the panels, and the default accent (from the curated `ACCENTS`, which grow additively).
- **Display font:** page titles, the hero greeting and panel titles, from a fixed list of
  self-hosted Fontsource fonts (SIL OFL 1.1). Each loads lazily, only for the look that picks it.
  Every stack, and the number font's, continues with Inter so ₹ never comes from a system font.
- **Surface:** every `Paper` and card is `flat`, `layered` or `glass`.
- **Background:** the page canvas is `plain`, `grid`, `dots`, `grain` or `glow`, drawn in CSS and
  inline SVG from the look's own colours (no image assets, nothing third-party).
- **Default scheme:** `light`, `dark` or `auto`, until the person picks one.
- **Density:** `comfortable` or `compact` (spacing and table rows; the type scale is shared).
- **Motion level:** `none`, `subtle` or `expressive`, for the motion system (S3-37).

Unchanged from D19: we choose the preset per client in the owner console; people still pick only
light/dark/auto and an accent; components, layouts and blocks are the same for every client, and
block manifests carry no styling props.

### Consequences

- **Good:** a client gets a look that fits its brand with a publish; a catalogue of ready looks
  (`packages/zm-ui/presets/<key>/DESIGN.md`) replaces one-off styling requests.
- **Good:** the tokens are a closed list in `PresetOverrides`; `theme.test.ts` fails when a preset
  moves anything else, and proves AA for every preset × accent × scheme on page, panel, hovered-row
  and each look's own surfaces.
- **Bad:** more to keep accessible: each new look, accent or surface multiplies the contrast matrix
  and the design QA run (`e2e/design/qa.spec.ts`).
- **Bad:** a look's data ships in the client app's initial JS (about 4 kB gzip for the catalogue's
  ten looks); fonts don't (lazy).
- **Neutral:** keys and tokens are additive only (D14). An older shell draws an unknown preset as
  `quartz` with a warning, and an unknown font, surface or background as the default.

### Confirmation

`packages/zm-ui/src/theme.test.ts` (the token list, the catalogue, AA per preset × accent ×
scheme), `fonts.test.ts` (Inter before the generic family in every stack; only the picked font
loads), and the real-browser design QA of every look in light and dark.

## Pros and cons of the options

### 1. Keep D19

- **Good**, because the smallest surface to keep accessible.
- **Bad**, because every client looks the same; the brand shows only through one accent.

### 2. Presets become complete looks (chosen)

- **Good**, because looks are pre-built, reviewed and tested by us, so quality stays ours.
- **Good**, because no new per-client data or schema: `workflow.json` keeps a preset key and an accent.
- **Bad**, because the look tokens grow the theme code and its tests.

### 3. Client-made themes

- **Good**, because the most freedom for clients.
- **Bad**, because contrast, fonts and bundle size are no longer ours to guarantee; it needs a theme
  editor, validation and storage. Out of scope (S3-38); revisit only with a client asking for it.

## More information

- Product spec: `platform/docs/PRODUCT.md` → "UI".
- Code: `platform/packages/zm-ui/src/theme.ts` (tokens, presets, accents, type scale), `fonts.ts`,
  `looks.css`, `ZmProvider.tsx`, `AppFrame.tsx`, `PresetPicker.tsx`.
- Plan: S3-38 (Looks v2), S3-37 (motion), epic S3-35.

## Addendum, 2026-12-15 (proposed; accepted when Adi merges its PR)

**Palette** also covers a look's own **menu colour** and **highlight** (`menu`, `highlight` in
`PresetOverrides`), both optional. With them the side menu is drawn in the menu colour, its current
item and count pills take the highlight, and the welcome hero is a gradient from the menu colour
toward the accent. A look without them draws the menu and hero as before, so the twelve looks of
S3-38 are unchanged. Why: the seven looks taken from the Coolors palettes
(`vault/40-Research/palette-preview.html`: `black_gold`, `midnight_sky`, `orange_sunset`, `summer`,
`harmony`, `minty`, `earthy_tones`) carry their character in a deep menu and a second colour, which
the tokens above could not say. Still colours only: no component or layout changes, and
`theme.test.ts` proves the menu's links, current item, count pills and hero text AA in every accent
and scheme.
