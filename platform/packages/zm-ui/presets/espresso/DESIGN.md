# Espresso (preset notes)

Design context for the `espresso` preset (S3-38), read with Impeccable (#32). It describes `PRESETS.espresso` in `src/theme.ts` and binds nothing: the rules are in `platform/AGENTS.md` ("Code conventions", "Design tooling: Impeccable"), `platform/docs/PRODUCT.md` → "UI" and D19a (`platform/docs/decisions/D19a-looks-v2.md`). Colours are named by their token in `theme.ts`, never copied here.

## Intent
The retailexpansion.in look for cafés and QSR: a warm, dark roast that feels like the counter after hours. Dark by default, with Fraunces titles and a fine grid on the page, so dashboards read like a well-kept menu board.

## Palette and tokens (in `src/theme.ts`)
- **Neutrals:** `PRESETS.espresso.overrides.gray` (light) and `.dark` (dark), made by `neutralRamps` from the palette catalogue's page, panel and border: light page `gray.0` under white panels with `gray.3` borders; dark page `dark.8` under `dark.7` panels with `dark.4` borders. The other shades keep Mantine's lightness per shade, so text and dimmed text keep quartz's contrast.
- **Default accent:** `caramel` (catalogue seed #C08552, darkened in lightness only until it is AA as a link).
- **Display font:** Fraunces (variable, serif), weight 600; ₹ from Fraunces or Inter.
- **Surface:** `layered`: a hairline and a soft gradient lifting each panel off the page.
- **Background:** `grid`: 32 px lines a little lighter than the page, from `dark.4` (or `gray.4` in light).
- **Default scheme:** dark; people can still pick light, dark or auto.
- **Also:** Its light scheme is a warm paper twin (close to `linen`).
- **States:** `TONE_COLORS`, the same in every preset.

## Do
- Use it for food, coffee and QSR clients whose brand is warm or dark.
- Pair it with `caramel` (its default), `copper` or `terracotta`.

## Don't
- Pair it with `blue`, `indigo` or `electric`: cold accents fight the roast.
- Choose it for a client whose people work mostly in bright stores on phones: `linen` is its light twin.
- Choose it to get another layout or component: those are the same in every preset.
