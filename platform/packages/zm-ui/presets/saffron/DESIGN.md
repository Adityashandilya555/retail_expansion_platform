# Saffron (preset notes)

Design context for the `saffron` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.saffron` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Cream, saffron and a dot pattern for Indian retail, QSR and festive brands: bright, warm and welcoming, with bold Figtree titles and expressive motion.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.saffron.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `saffron` (catalogue seed #D9731A, darkened until AA).
- **Display font:** Figtree (variable, sans), weight 700. Figtree replaces Outfit, which has no ₹.
- **Surface:** `flat`.
- **Background:** `dots`: an 18 px dot grid from `gray.5` (light) or `dark.3` (dark).
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Motion level `expressive`.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for Indian retail, QSR, sweets and festive brands.
- Pair it with `saffron`, `terracotta` or `pink`.

## Don't
- Pair it with `slate`: the look loses its warmth.
- Use it for a finance or corporate client: `graphite` is the sober one.
- Choose it to get another layout or component: those are the same in every preset.
