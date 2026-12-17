# Orange Sunset (preset notes)

Design context for the `orange_sunset` preset, read with Impeccable (#32). It describes `PRESETS.orange_sunset` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A slate menu with orange highlights: serious, with some warmth. From the Coolors palette "Orange Sunset Sky" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.orange_sunset.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.orange_sunset`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #2D3142 and #EF8354). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `slate` (the palette's #4F5D75 is close to the existing `slate` ramp, so it reuses it).
- **Display font:** Inter (variable, sans), weight 600.
- **Surface:** `flat`.
- **Background:** `plain`.
- **Default scheme:** auto (the device's); people can still pick light, dark or auto.
- **Also:** Radius 6 px and compact density (Graphite's type and spacing).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for corporate retail, finance and B2B clients.
- Pair it with `slate`, `terracotta` or `electric`.

## Don't
- Read its orange as a warning: warnings keep `TONE_COLORS.warning`, which is the same in every look.
- Choose it to get another layout or component: those are the same in every preset.
