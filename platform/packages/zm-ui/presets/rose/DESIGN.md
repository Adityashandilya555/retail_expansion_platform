# Rosé (preset notes)

Design context for the `rose` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.rose` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Blush neutrals, rose and Instrument Serif titles with round corners for beauty and lifestyle: soft and elegant.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.rose.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `pink` (the catalogue's rose #B83A62 is close to the existing `pink` ramp, so it reuses it).
- **Display font:** Instrument Serif (static, weight 400 only); it has no ₹, so ₹ comes from Inter.
- **Surface:** `flat`.
- **Background:** `plain`.
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 16 px.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for beauty, salons and lifestyle clients.
- Pair it with `pink`, `plum` or `orchid`.

## Don't
- Bold the titles: the font has only weight 400.
- Pair it with `brass` or `electric`.
- Choose it to get another layout or component: those are the same in every preset.
