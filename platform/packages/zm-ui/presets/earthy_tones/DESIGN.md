# Earthy Tones (preset notes)

Design context for the `earthy_tones` preset, read with Impeccable (#32). It describes `PRESETS.earthy_tones` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`, with its 2026-12-15 addendum). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A charcoal menu with taupe highlights, Fraunces titles and layered panels on warm paper. From the Coolors palette "Earthy Tones" (`vault/40-Research/palette-preview.html`).

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.earthy_tones.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from `CATALOGUE_NEUTRALS.earthy_tones`: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Menu and highlight:** `overrides.menu` and `overrides.highlight` (the palette's #252323 and #A99985). The side menu is drawn in the menu colour (dark: the dark page, deeper), its current item and count pills in the highlight, and the welcome hero is a gradient from the menu colour toward the accent (`looks.css`, `theme.ts` `look()`).
- **Default accent:** `slate` (the palette's #70798C is close to the existing `slate` ramp, so it reuses it).
- **Display font:** Fraunces (variable, serif), weight 600.
- **Surface:** `layered`.
- **Background:** plain (Linen's grain is left out: on this page it took dimmed text under 4.5:1).
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 12 px (Linen's type and panels).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for home, furniture, décor and craft clients.
- Pair it with `slate`, `caramel` or `copper`.

## Don't
- Pair it with `electric` or `cyan`: they are too cold for its paper.
- Choose it to get another layout or component: those are the same in every preset.
