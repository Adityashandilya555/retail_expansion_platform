# Midnight (preset notes)

Design context for the `midnight` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.midnight` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
A deep navy control room for logistics and tech: glass panels over a soft accent glow, Space Grotesk titles and a little more motion.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.midnight.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `teal` (the catalogue's #2BB3A3 is close to the existing `teal` ramp, so it reuses it).
- **Display font:** Space Grotesk (variable, sans), weight 600.
- **Surface:** `glass`: panels at 78% over the page (80% in light), blurred, with an inner hairline.
- **Background:** `glow`: a radial haze of the accent at the top right (18% in dark; a pale tint in light).
- **Default scheme:** dark; people can still pick light, dark or auto.
- **Also:** Motion level `expressive`.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for logistics, fleet and tech clients.
- Pair it with `teal`, `ocean`, `electric` or `indigo`.

## Don't
- Pair it with `brass` or `caramel`: warm accents muddy the navy.
- Put long reading on it: glass panels suit dashboards more than forms.
- Choose it to get another layout or component: those are the same in every preset.
