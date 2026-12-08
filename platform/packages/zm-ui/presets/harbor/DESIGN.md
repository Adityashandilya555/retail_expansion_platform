# Harbor (preset notes)

Design context for the `harbor` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.harbor` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Cool harbour greys and ocean blue with layered panels for real estate and logistics: trustworthy and structured.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.harbor.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `ocean` (catalogue seed #1F5FA8, AA as it is).
- **Display font:** Plus Jakarta Sans (variable, sans), weight 650: the default display font, already loaded.
- **Surface:** `layered`.
- **Background:** `plain`.
- **Default scheme:** light; people can still pick light, dark or auto.
- **Also:** Radius 8 px.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for real estate, facilities and logistics clients.
- Pair it with `ocean`, `blue`, `teal` or `slate`.

## Don't
- Pair it with `pink` or `orchid`.
- Expect it to differ much from quartz on a phone: its character is in the panels.
- Choose it to get another layout or component: those are the same in every preset.
