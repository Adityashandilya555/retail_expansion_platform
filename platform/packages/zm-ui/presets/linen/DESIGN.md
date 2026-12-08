# Linen (preset notes)

Design context for the `linen` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.linen` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Espresso's light twin for lifestyle retail: warm paper, terracotta and serif titles, calm and tactile.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.linen.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `terracotta` (catalogue seed #B4532A).
- **Display font:** Fraunces (variable, serif), weight 600.
- **Surface:** `layered`.
- **Background:** `grain`: a faint SVG noise over the page (at most 3% in light, 6% in dark).
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Its dark scheme is Espresso's roast.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for homeware, apparel and lifestyle retail.
- Pair it with `terracotta`, `copper`, `caramel` or `green`.

## Don't
- Pair it with `electric` or `indigo`.
- Expect the grain to show on low-quality screens: it is deliberately faint so text stays AA.
- Choose it to get another layout or component: those are the same in every preset.
