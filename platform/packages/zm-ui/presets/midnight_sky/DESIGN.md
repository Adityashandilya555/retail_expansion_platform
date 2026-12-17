# Midnight Sky (preset notes)

Design context for the `midnight_sky` preset, read with Impeccable (#32). It describes `PRESETS.midnight_sky` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A royal blue menu with yellow highlights: the strongest brand feel of the set. From the Coolors palette "Midnight Sky" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.midnight_sky.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.midnight_sky`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #00296B and #FDC500). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `ocean` (the palette's #00509D is close to the existing `ocean` ramp, so it reuses it).
- **Display font:** Plus Jakarta Sans (variable, sans), weight 650: the default display font, already loaded.
- **Surface:** `layered`.
- **Background:** `plain`.
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 8 px (Harbor's type and panels).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for electronics, telecom and value retail clients.
- Pair it with `ocean`, `blue` or `navy`.

## Don't
- `saffron` or `brass`: next to the yellow they read as a mistake.
- Choose it to get another layout or component: those are the same in every preset.
