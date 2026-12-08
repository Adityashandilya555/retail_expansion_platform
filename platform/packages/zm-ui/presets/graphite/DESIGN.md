# Graphite (preset notes)

Design context for the `graphite` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.graphite` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
Crisp zinc neutrals, an electric blue and compact spacing for corporate and finance: dense tables, no decoration.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.graphite.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `electric` (catalogue seed #2F6FED).
- **Display font:** Inter, weight 600 (the text font, so no extra font loads).
- **Surface:** `flat`.
- **Background:** `plain`.
- **Default scheme:** auto (the device's); people can still pick light, dark or auto.
- **Also:** Density `compact`: spacing xs–xl 8/10/12/16/24 px and 6 px table rows.
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for finance, audit and corporate clients with long tables.
- Pair it with `electric`, `blue`, `indigo` or `slate`.

## Don't
- Use it where people work on phones all day: compact rows are tighter to tap.
- Pair it with warm accents unless the brand asks.
- Choose it to get another layout or component: those are the same in every preset.
