# Minty Serenity (preset notes)

Design context for the `minty` preset, read with Impeccable (#32). It describes `PRESETS.minty` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A navy menu with sage highlights on a pale green page: calm. From the Coolors palette "Minty Serenity" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.minty.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.minty`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #153243 and #B4B8AB). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `slate` (the palette's #284B63 is close to the existing `slate` ramp, so it reuses it).
- **Display font:** Manrope (variable, sans), weight 650.
- **Surface:** `flat`.
- **Background:** `grain`.
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 12 px (Sage's type and grain).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for clinics, pharmacies, wellness and organic food clients.
- Pair it with `slate`, `teal` or `green`.

## Don't
- Pick it for a lively brand: it is the quietest of the set.
- Choose it to get another layout or component: those are the same in every preset.
