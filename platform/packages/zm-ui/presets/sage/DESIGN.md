# Sage (preset notes)

Design context for the `sage` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.sage` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Soft green-grey and a quiet grain for healthcare and wellness: calm, clean and friendly, with Manrope titles.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.sage.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `green` (the catalogue's sage green #4F7A58 is close to the existing `green` ramp, so it reuses it).
- **Display font:** Manrope (variable, sans), weight 650.
- **Surface:** `flat`.
- **Background:** `grain`.
- **Default scheme:** light; people can still pick light, dark or auto.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for clinics, pharmacies and wellness brands.
- Pair it with `green`, `teal` or `ocean`.

## Don't
- Pair it with `saffron` or `terracotta`.
- Use it to signal success: status colours are `TONE_COLORS`, the same in every look.
- Choose it to get another layout or component: those are the same in every preset.
