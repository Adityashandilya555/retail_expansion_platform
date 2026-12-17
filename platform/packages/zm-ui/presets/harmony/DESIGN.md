# Harmony (preset notes)

Design context for the `harmony` preset, read with Impeccable (#32). It describes `PRESETS.harmony` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A black menu with one soft yellow on off-white: modern and minimal. From the Coolors palette "Monochrome Harmony" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.harmony.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.harmony`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #242423 and #F5CB5C). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `charcoal` (a new near-neutral ramp from the palette's #333533).
- **Display font:** Plus Jakarta Sans (variable, sans), weight 650: the default display font, already loaded.
- **Surface:** `flat`.
- **Background:** `plain`.
- **Default scheme:** auto (the device's); people can still pick light, dark or auto.
- **Also:** Quartz's radius and type.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for design-led, streetwear and modern lifestyle clients.
- Pair it with `charcoal`, `slate` or `brass`.

## Don't
- Expect colour on the page: its colour is in the menu and the yellow highlight.
- Choose it to get another layout or component: those are the same in every preset.
