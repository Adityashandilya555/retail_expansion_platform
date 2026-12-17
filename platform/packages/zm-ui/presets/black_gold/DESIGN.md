# Black & Gold (preset notes)

Design context for the `black_gold` preset, read with Impeccable (#32). It describes `PRESETS.black_gold` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Gold on a near-black navy menu over cool greys and layered panels: the most premium look of the set. From the Coolors palette "Black & Gold Elegance" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.black_gold.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.black_gold`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #14213D and #FCA311). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `navy` (a new ramp from the palette's #2B3F6E).
- **Display font:** Plus Jakarta Sans (variable, sans), weight 650: the default display font, already loaded.
- **Surface:** `layered`.
- **Background:** `plain`.
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 8 px (Harbor's type and panels).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for jewellery, luxury and premium fashion clients.
- Pair it with `navy`, `slate` or `ocean`.

## Don't
- `pink`, `orchid` or `copper`: they fight the gold.
- Choose it to get another layout or component: those are the same in every preset.
