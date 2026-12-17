# Summer (preset notes)

Design context for the `summer` preset, read with Impeccable (#32). It describes `PRESETS.summer` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A deep sea menu with orange highlights, a cyan accent and lively motion: the liveliest look of the set. From the Coolors palette "Refreshing Summer Fun" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.summer.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.summer`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #023047 and #FB8500). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `cyan` (a new ramp from the palette's #219EBC).
- **Display font:** Figtree (variable, sans), weight 700.
- **Surface:** `flat`.
- **Background:** plain (Saffron's dots are left out: behind tables they are hard to read).
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 14 px and expressive motion (Saffron's type and motion).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for food, QSR, beverage and kids' retail clients.
- Pair it with `cyan`, `ocean` or `teal`.

## Don't
- `pink` or `plum`.
- Choose it to get another layout or component: those are the same in every preset.
