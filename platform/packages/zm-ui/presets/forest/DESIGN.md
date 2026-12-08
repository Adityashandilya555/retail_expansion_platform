# Forest (preset notes)

Design context for the `forest` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.forest` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Deep green and brass for hospitality and premium brands: a hotel lobby at night, with Playfair Display titles.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.forest.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `brass` (catalogue seed #C9A227, darkened to an olive brass so it is AA as a link in light).
- **Display font:** Playfair Display (variable, serif), weight 600.
- **Surface:** `layered`.
- **Background:** `grain`.
- **Default scheme:** dark; people can still pick light, dark or auto.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for hotels, restaurants and premium retail.
- Pair it with `brass`, `green` or `copper`.

## Don't
- Pair it with `pink` or `orchid`.
- Expect a bright brass in light mode: AA asks for a deeper tone.
- Choose it to get another layout or component: those are the same in every preset.
