# Plum noir (preset notes)

Design context for the `plum_noir` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.plum_noir` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Near-black plum, orchid and DM Serif Display titles on glass for fashion and beauty: editorial and dramatic.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.plum_noir.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `orchid` (catalogue seed #B57EDC, darkened until AA).
- **Display font:** DM Serif Display (static, weight 400 only, so titles are 400); it has no ₹, so ₹ comes from Inter.
- **Surface:** `glass`.
- **Background:** `glow`.
- **Default scheme:** dark; people can still pick light, dark or auto.
- **Also:** Motion level `expressive`.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for fashion, beauty and luxury clients.
- Pair it with `orchid`, `plum` or `pink`.

## Don't
- Bold the titles: the font has only weight 400.
- Use it for operations-heavy clients: glass and glow suit showcase pages more than long forms.
- Choose it to get another layout or component: those are the same in every preset.
