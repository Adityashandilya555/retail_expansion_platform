import { DEFAULT_THEME, mergeMantineTheme } from "@mantine/core";
import { describe, expect, test, vi } from "vitest";
import { displayFontStack } from "./fonts";
import focusCss from "./focus.css?raw";
import looksCss from "./looks.css?raw";
import { PRESET_DESCRIPTIONS } from "./presetCopy";
import {
  ACCENTS,
  CATALOGUE_NEUTRALS,
  KPI_TONES,
  MOTION_LEVELS,
  PRESETS,
  TYPE_SCALE,
  type Accent,
  type Preset,
  type PresetOverrides,
  createZmTheme,
  isAccent,
  kpiToneColors,
  lookSurfaces,
  mixHex,
  presetCssVariables,
  presetMotion,
  presetScheme,
  resolveAccent,
  resolvePreset,
} from "./theme";

type Scheme = "light" | "dark";
const SCHEMES = ["light", "dark"] as const;

/** Mantine's own CSS variables for a preset × accent × scheme, with var() references resolved. */
function cssVariables(presetKey: string, accent: Accent, scheme: Scheme) {
  const vars: Record<string, string> = presetCssVariables(resolvePreset(presetKey), accent, scheme);
  const resolve = (value: string, depth = 0): string => {
    const ref = /^var\((--[\w-]+)\)$/.exec(value.trim());
    if (!ref) return value.trim();
    const next = vars[ref[1] as string];
    if (next === undefined) throw new Error(`unknown CSS variable ${ref[1]}`);
    if (depth > 10) throw new Error(`var() loop at ${value}`);
    return resolve(next, depth + 1);
  };
  return (name: string) => {
    const value = vars[name];
    if (value === undefined) throw new Error(`missing CSS variable ${name}`);
    return resolve(value);
  };
}

function relativeLuminance(colour: string): number {
  const m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(colour);
  if (!m) throw new Error(`expected a hex colour, got ${colour}`);
  const hex = (m[1] as string).length === 3 ? [...(m[1] as string)].map((c) => c + c).join("") : (m[1] as string);
  const [r, g, b] = [0, 2, 4].map((i) => {
    const s = parseInt(hex.slice(i, i + 2), 16) / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  }) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [relativeLuminance(a), relativeLuminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

const matrix = Object.keys(PRESETS).flatMap((preset) => ACCENTS.flatMap((accent) => SCHEMES.map((scheme) => ({ preset, accent, scheme }))));
const presetsBySchemes = Object.keys(PRESETS).flatMap((preset) => SCHEMES.map((scheme) => ({ preset, scheme })));

/** The colours focus.css draws focus in: outline rings, and the input border on focus (WCAG asks
 * 3:1 against the page). */
const FOCUS_COLOURS = [
  ...focusCss.matchAll(/(?:outline(?:-color)?|--input-bd-focus):[^;]*var\((--[\w-]+)\)/g),
].map((m) => m[1] as string);

describe("contrast (WCAG AA: 4.5:1 text, 3:1 focus ring) for every preset × accent × scheme", () => {
  test.each(matrix)("$preset · $accent · $scheme: filled button text", ({ preset, accent, scheme }) => {
    const v = cssVariables(preset, accent, scheme);
    expect(contrast(v("--mantine-primary-color-contrast"), v("--mantine-primary-color-filled"))).toBeGreaterThanOrEqual(4.5);
  });

  test.each(matrix)("$preset · $accent · $scheme: link on page, panel, hovered row and the look's surfaces", ({ preset, accent, scheme }) => {
    const v = cssVariables(preset, accent, scheme);
    expect(contrast(v("--mantine-color-anchor"), v("--mantine-color-body"))).toBeGreaterThanOrEqual(4.5);
    for (const [where, surface] of Object.entries(lookSurfaces(resolvePreset(preset), accent, scheme))) {
      expect([where, contrast(v("--mantine-color-anchor"), surface)]).toEqual([where, expect.toSatisfy((c: number) => c >= 4.5)]);
    }
  });

  test.each(matrix)("$preset · $accent · $scheme: focus ring on page", ({ preset, accent, scheme }) => {
    const v = cssVariables(preset, accent, scheme);
    expect(FOCUS_COLOURS).toHaveLength(2); // the outline ring and the input border
    for (const ring of FOCUS_COLOURS) {
      for (const page of [v("--mantine-color-body"), lookSurfaces(resolvePreset(preset), accent, scheme).canvas]) {
        expect(contrast(v(ring), page)).toBeGreaterThanOrEqual(3);
      }
    }
  });

  test.each(matrix)("$preset · $accent · $scheme: a focused input's border against its unfocused one and its fill", ({ preset, accent, scheme }) => {
    const v = cssVariables(preset, accent, scheme);
    const [border, fill] = scheme === "dark" ? ["--mantine-color-dark-4", "--mantine-color-dark-6"] : ["--mantine-color-gray-4", "--mantine-color-white"];
    expect(contrast(v("--mantine-color-anchor"), v(border))).toBeGreaterThanOrEqual(3);
    expect(contrast(v("--mantine-color-anchor"), v(fill))).toBeGreaterThanOrEqual(3);
  });
});

describe("palettes", () => {
  test.each([...ACCENTS])("%s has 10 shades in the theme", (accent) => {
    const theme = createZmTheme({ preset: resolvePreset("quartz"), accent });
    expect(theme.colors?.[accent]).toHaveLength(10);
    expect(theme.primaryColor).toBe(accent);
  });

  test("the slate accent is the default; quartz and warm (copper) are registered presets", () => {
    expect(ACCENTS[0]).toBe("slate");
    expect(PRESETS.quartz?.defaultAccent).toBe("slate");
    expect(PRESETS.warm?.defaultAccent).toBe("copper");
    expect(Object.values(PRESETS).map((p) => p.key)).toEqual(Object.keys(PRESETS));
  });

  test("accents and presets only grow (D14): the released ones keep their place", () => {
    expect(ACCENTS.slice(0, 8)).toEqual(["slate", "blue", "indigo", "teal", "green", "copper", "plum", "pink"]);
    expect(Object.keys(PRESETS).slice(0, 2)).toEqual(["quartz", "warm"]);
  });
});

// The palette catalogue (S3-38): each look's accent, default scheme, display font, surface and
// background. Its neutrals are checked by colour below; its seeds became the ramps in theme.ts.
const CATALOGUE: [string, Accent, string, string, string, string][] = [
  ["quartz", "slate", "auto", "plus-jakarta-sans", "flat", "plain"],
  ["warm", "copper", "auto", "plus-jakarta-sans", "flat", "plain"],
  ["espresso", "caramel", "dark", "fraunces", "layered", "grid"],
  ["linen", "terracotta", "light", "fraunces", "layered", "grain"],
  ["midnight", "teal", "dark", "space-grotesk", "glass", "glow"],
  ["forest", "brass", "dark", "playfair-display", "layered", "grain"],
  ["saffron", "saffron", "light", "figtree", "flat", "dots"],
  ["graphite", "electric", "auto", "inter", "flat", "plain"],
  ["sage", "green", "light", "manrope", "flat", "grain"],
  ["plum_noir", "orchid", "dark", "dm-serif-display", "glass", "glow"],
  ["harbor", "ocean", "light", "plus-jakarta-sans", "layered", "plain"],
  ["rose", "pink", "light", "instrument-serif", "flat", "plain"],
  ["black_gold", "navy", "light", "plus-jakarta-sans", "layered", "plain"],
  ["midnight_sky", "ocean", "light", "plus-jakarta-sans", "layered", "plain"],
  ["orange_sunset", "slate", "auto", "inter", "flat", "plain"],
  ["summer", "cyan", "light", "figtree", "flat", "plain"],
  ["harmony", "charcoal", "auto", "plus-jakarta-sans", "flat", "plain"],
  ["minty", "slate", "light", "manrope", "flat", "grain"],
  ["earthy_tones", "slate", "light", "fraunces", "layered", "plain"],
];

describe("the palette catalogue", () => {
  test("every look is registered, in the catalogue's order, with a line for the look picker", () => {
    expect(Object.keys(PRESETS)).toEqual(CATALOGUE.map(([key]) => key));
    expect(Object.keys(PRESET_DESCRIPTIONS)).toEqual(Object.keys(PRESETS));
  });

  test.each(CATALOGUE)("%s: %s accent, %s scheme, %s titles, %s surface, %s background", (key, accent, scheme, font, surface, background) => {
    const preset = resolvePreset(key);
    const { displayFont = "plus-jakarta-sans", surface: s = "flat", background: b = "plain" } = preset.overrides;
    expect([preset.defaultAccent, presetScheme(preset), displayFont, s, b]).toEqual([accent, scheme, font, surface, background]);
    expect(createZmTheme({ preset, accent }).headings?.fontFamily).toBe(displayFontStack(font));
  });

  // the catalogue's page / panel / border: light gray.0 / white / gray.3, dark dark.8 / dark.7 / dark.4
  const neutrals = Object.entries(CATALOGUE_NEUTRALS).flatMap(([key, schemes]) =>
    SCHEMES.flatMap((scheme) => (schemes[scheme] ? [{ key, scheme, colours: schemes[scheme] }] : [])),
  );
  test("every new look is in the catalogue's neutrals", () => {
    expect(Object.keys(CATALOGUE_NEUTRALS)).toEqual(Object.keys(PRESETS).slice(2));
  });
  test.each(neutrals)("$key $scheme: the catalogue's page, panel and border", ({ key, scheme, colours: [page, panel, border] }) => {
    const preset = resolvePreset(key);
    const surfaces = lookSurfaces(preset, preset.defaultAccent, scheme);
    expect([surfaces.canvas, surfaces.panel]).toEqual([page, panel]);
    expect(scheme === "light" ? preset.overrides.gray?.[3] : preset.overrides.dark?.[4]).toBe(border);
  });

  test("quartz and warm keep Mantine's canvas: the page is the panels' colour", () => {
    for (const key of ["quartz", "warm"]) {
      for (const scheme of SCHEMES) {
        const { canvas, panel } = lookSurfaces(resolvePreset(key), "slate", scheme);
        expect(canvas).toBe(panel);
      }
    }
  });
});

// D19a (S3-38): a preset changes its palette (neutrals, the page canvas, the default accent, and a
// menu and highlight colour), its radius, display font and heading weight, its surface and background,
// its default scheme, density and motion level. Nothing else: no components or layout.
const OVERRIDE_KEYS = [
  "gray",
  "dark",
  "radius",
  "headingsFontWeight",
  "displayFont",
  "canvas",
  "surface",
  "background",
  "scheme",
  "density",
  "motion",
  "menu",
  "highlight",
] satisfies (keyof PresetOverrides)[];
const THEME_PATHS =
  /^(colors\.(gray|dark)\.\d|radius\.md|headings\.(fontWeight|fontFamily)|spacing\.\w+|components\.Table\.defaultProps\.verticalSpacing|other\.(motion|look\.\w+))$/;

function leaves(value: unknown, path = ""): [string, unknown][] {
  if (value === null || typeof value !== "object") return [[path, value]];
  return Object.entries(value).flatMap(([k, v]) => leaves(v, path ? `${path}.${k}` : k));
}

/** The theme paths `preset`'s overrides move, against the same preset without them. */
function moved(preset: Preset): string[] {
  const bare = new Map(leaves(createZmTheme({ preset: { ...preset, overrides: {} }, accent: preset.defaultAccent })));
  const themed = new Map(leaves(createZmTheme({ preset, accent: preset.defaultAccent })));
  return [...new Set([...bare.keys(), ...themed.keys()])].filter((p) => bare.get(p) !== themed.get(p));
}

/** What `preset` changes beyond what a preset may: unknown override keys and theme paths it moves. */
function strayOverrides(preset: Preset): string[] {
  return [
    ...Object.keys(preset.overrides).filter((k) => !(OVERRIDE_KEYS as string[]).includes(k)),
    ...moved(preset).filter((p) => !THEME_PATHS.test(p)),
  ];
}

describe("presets change only the look's tokens (D19a), never components or layout", () => {
  test.each(Object.values(PRESETS))("$key", (preset) => {
    expect(strayOverrides(preset)).toEqual([]);
  });

  test("warm changes neutrals, radius and heading weight", () => {
    const paths = moved(PRESETS.warm as Preset).map((p) => p.replace(/\.\d$/, ""));
    expect(new Set(paths)).toEqual(new Set(["colors.gray", "colors.dark", "radius.md", "headings.fontWeight"]));
  });

  test("espresso changes its display font, canvas, surface and background too", () => {
    const paths = new Set(moved(PRESETS.espresso as Preset));
    for (const path of ["headings.fontFamily", "other.look.canvas", "other.look.surface", "other.look.background"]) expect(paths).toContain(path);
  });

  test("graphite's compact density tightens spacing and table rows; the type scale is every preset's", () => {
    const compact = mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset: PRESETS.graphite as Preset, accent: "electric" }));
    const comfortable = mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset: PRESETS.quartz as Preset, accent: "slate" }));
    expect(compact.spacing.md).toBe("0.75rem");
    expect(comfortable.spacing.md).toBe(DEFAULT_THEME.spacing.md);
    expect(compact.components["Table"]?.defaultProps?.["verticalSpacing"]).toBe("0.375rem");
    expect(comfortable.components["Table"]?.defaultProps?.["verticalSpacing"]).toBe("xs");
    for (const theme of [compact, comfortable]) {
      expect(theme.fontSizes).toMatchObject(TYPE_SCALE.fontSizes);
      expect(theme.headings.sizes.h1.fontSize).toBe(TYPE_SCALE.headings.h1);
    }
  });

  test("the type scale is fluid and steps by 1.2", () => {
    const ends = (clamp: string) => (/^clamp\(([\d.]+)rem, [^,]+, ([\d.]+)rem\)$/.exec(clamp) ?? []).slice(1).map(Number);
    const { fontSizes: f, headings: h } = TYPE_SCALE;
    const steps = [f.xs, f.sm, f.md, f.lg, f.xl, h.h2, h.h1].map(ends);
    expect(steps[2]).toEqual([1, 1.0625]); // body: 16 px on a phone, 17 px on a wide screen
    expect([h.h6, h.h5, h.h4, h.h3]).toEqual([f.sm, f.md, f.lg, f.xl]);
    for (let i = 1; i < steps.length; i++) {
      const [a = 0, b = 0] = steps[i - 1] ?? [];
      const [c = 0, d = 0] = steps[i] ?? [];
      expect(c / a).toBeCloseTo(1.2, 2);
      expect(d / b).toBeCloseTo(1.2, 2);
    }
  });

  test("the motion level travels on the theme, for the motion system (S3-37)", () => {
    expect(MOTION_LEVELS).toEqual(["none", "subtle", "expressive"]);
    expect(createZmTheme({ preset: PRESETS.midnight as Preset, accent: "teal" }).other?.["motion"]).toBe("expressive");
    expect(presetMotion(PRESETS.quartz as Preset)).toBe("subtle");
  });

  test("an override outside that list fails the check, and the type refuses it", () => {
    // @ts-expect-error fontFamily is not a preset override
    const font: PresetOverrides = { fontFamily: "Comic Sans MS" };
    expect(strayOverrides({ ...(PRESETS.quartz as Preset), overrides: font })).toEqual(["fontFamily"]);
  });

  test("an older shell still draws a look from a newer release (D14)", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    // a preset key it doesn't know falls back to quartz…
    expect(resolvePreset("aurora").key).toBe("quartz");
    expect(warn).toHaveBeenCalledOnce();
    // …and tokens a newer release might add (a font or surface it doesn't know) draw the defaults
    const newer = { ...(PRESETS.quartz as Preset), overrides: { displayFont: "geist", surface: "neon", background: "waves" } as unknown as PresetOverrides };
    const css = presetCssVariables(newer, "slate", "dark");
    expect(css["--mantine-font-family-headings"]).toBe(displayFontStack("plus-jakarta-sans"));
    expect(css["--zm-panel-image"]).toBe("none");
    expect(css["--zm-canvas-image"]).toBe("none");
    warn.mockRestore();
  });
});

describe("resolution order", () => {
  const quartz = resolvePreset("quartz");

  test("user beats client beats preset default", () => {
    expect(resolveAccent({ user: "copper", client: "teal", preset: quartz })).toBe("copper");
    expect(resolveAccent({ user: null, client: "teal", preset: quartz })).toBe("teal");
    expect(resolveAccent({ preset: quartz })).toBe("slate");
  });

  test("unknown accents are ignored", () => {
    expect(isAccent("teal")).toBe(true);
    expect(isAccent("neon")).toBe(false);
    expect(resolveAccent({ user: "neon", client: "chartreuse", preset: quartz })).toBe("slate");
  });

  test("an unknown preset falls back to quartz with a warning", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(resolvePreset("neon").key).toBe("quartz");
    expect(warn).toHaveBeenCalledOnce();
    expect(resolvePreset(undefined).key).toBe("quartz");
    expect(warn).toHaveBeenCalledOnce();
    warn.mockRestore();
  });
});

describe("text is AA in every preset, on page, panel and hovered row (design QA, S2-19; S3-38)", () => {
  // Mantine's page (body), panels and table stripes, and the hovered row, plus the look's own
  // surfaces (its canvas, a layered panel's gradient, grain, glow and glass): where text sits
  const SURFACES = {
    light: ["--mantine-color-white", "--mantine-color-gray-0", "--mantine-color-gray-1"],
    dark: ["--mantine-color-dark-8", "--mantine-color-dark-7", "--mantine-color-dark-6", "--mantine-color-dark-5"], // dark-5: a hovered table row
  };
  const everywhere = (preset: string, scheme: Scheme, accent: Accent = "slate") => {
    const css = cssVariables(preset, accent, scheme);
    return { css, surfaces: [...SURFACES[scheme].map(css), ...Object.values(lookSurfaces(resolvePreset(preset), accent, scheme))] };
  };

  // every accent, not only the look's default: a person can pick any, and the glow is the accent's
  test.each(matrix)("$preset · $accent · $scheme: body text and dimmed text are ≥ 4.5:1 on every surface", ({ preset, accent, scheme }) => {
    const { css, surfaces } = everywhere(preset, scheme, accent);
    for (const surface of surfaces) {
      expect(contrast(css("--mantine-color-text"), surface), `text on ${surface}`).toBeGreaterThanOrEqual(4.5);
      expect(contrast(css("--mantine-color-dimmed"), surface), `dimmed on ${surface}`).toBeGreaterThanOrEqual(4.5);
    }
  });

  test.each(Object.keys(PRESETS))("%s light: the warning tone's text is ≥ 4.5:1 on its light fill", (preset) => {
    const css = cssVariables(preset, "slate", "light");
    // the light variant's own fill, as Mantine 9 draws it
    expect(contrast(css("--mantine-color-orange-light-color"), css("--mantine-color-orange-light"))).toBeGreaterThanOrEqual(4.5);
  });

  test.each(Object.keys(PRESETS))("%s dark: every colour's pill stands out from the panel and its text is ≥ 4.5:1", (preset) => {
    const vars = presetCssVariables(resolvePreset(preset), "slate", "dark");
    const css = cssVariables(preset, "slate", "dark");
    const names = Object.keys(vars).flatMap((v) => /^--mantine-color-(\w+)-light$/.exec(v)?.[1] ?? []).filter((n) => n !== "dark"); // the panel's own palette
    expect(names.length).toBeGreaterThan(10);
    for (const name of names) {
      const fill = css(`--mantine-color-${name}-light`);
      expect(contrast(css(`--mantine-color-${name}-light-color`), fill), name).toBeGreaterThanOrEqual(4.5);
      expect(relativeLuminance(fill), name).toBeGreaterThan(relativeLuminance(css("--mantine-color-dark-7")) * 1.5);
    }
  });

  test("mixHex goes the given way between two colours", () => {
    const css = cssVariables("quartz", "slate", "light");
    const [white, black] = [css("--mantine-color-white"), css("--mantine-color-black")];
    expect(relativeLuminance(mixHex(white, black, 0))).toBe(relativeLuminance(white));
    expect(relativeLuminance(mixHex(white, black, 1))).toBe(relativeLuminance(black));
    // halfway in sRGB: channel 128 of 255, so its luminance is 128/255 linearised
    const half = relativeLuminance(mixHex(white, black, 0.5));
    expect(half).toBeCloseTo(((128 / 255 + 0.055) / 1.055) ** 2.4, 6);
    // t is kept to 0–1, and anything but #rgb / #rrggbb is refused, never turned into "#NaNNaNNaN"
    expect(mixHex(white, black, 2)).toBe(mixHex(white, black, 1));
    expect(() => mixHex("", black, 0.5)).toThrow(/not a #rgb or #rrggbb/);
    expect(() => mixHex("teal", black, 0.5)).toThrow(/not a #rgb or #rrggbb/);
  });
});

describe("the look's CSS variables", () => {
  test.each(["quartz", "warm"])("%s: a Card keeps Mantine's own shade (white; dark.6 in dark), as before looks v2", (preset) => {
    const light = cssVariables(preset, "slate", "light");
    const dark = cssVariables(preset, "slate", "dark");
    expect(relativeLuminance(light("--zm-card"))).toBe(relativeLuminance(light("--mantine-color-white")));
    expect(relativeLuminance(dark("--zm-card"))).toBe(relativeLuminance(dark("--mantine-color-dark-6")));
    // looks.css draws every Card in --zm-card, after (so over) its rule for every Paper
    const cardRule = looksCss.indexOf(".mantine-Card-root {");
    expect(cardRule).toBeGreaterThan(looksCss.indexOf(".mantine-Paper-root {"));
    expect(looksCss.slice(cardRule)).toMatch(/^\.mantine-Card-root \{\s*background-color: var\(--zm-card\b/);
  });

  test.each(["espresso", "midnight"])("%s: a Card on a layered or glass look is a panel like every other Paper", (preset) => {
    const css = presetCssVariables(resolvePreset(preset), resolvePreset(preset).defaultAccent, "dark");
    expect(css["--zm-card"]).toBe(css["--zm-panel"]);
  });

  test.each(presetsBySchemes)("$preset $scheme: every --zm-* variable is set, so a preview never inherits the page's", ({ preset, scheme }) => {
    const css = presetCssVariables(resolvePreset(preset), resolvePreset(preset).defaultAccent, scheme);
    for (const name of ["--zm-canvas", "--zm-canvas-image", "--zm-canvas-size", "--zm-panel", "--zm-panel-image", "--zm-panel-ring", "--zm-panel-filter", "--zm-card", "--zm-hero-image", "--zm-hero-size", "--zm-hero-ink"]) {
      expect(css[name], name).toBeTruthy();
    }
  });

  test("each background and surface draws from the theme's colours", () => {
    const vars = (key: string, scheme: Scheme) => presetCssVariables(resolvePreset(key), resolvePreset(key).defaultAccent, scheme);
    expect(vars("espresso", "dark")["--zm-canvas-image"]).toMatch(/^linear-gradient\(#[0-9a-f]{6} 1px, transparent 1px\)/);
    expect(vars("saffron", "light")["--zm-canvas-image"]).toMatch(/^radial-gradient\(#[0-9a-f]{6} 1px/);
    expect(vars("linen", "light")["--zm-canvas-image"]).toMatch(/^url\("data:image\/svg\+xml,.*feTurbulence/);
    expect(vars("midnight", "dark")["--zm-canvas-image"]).toMatch(/^radial-gradient\(64rem 36rem/);
    expect(vars("quartz", "light")["--zm-canvas-image"]).toBe("none");
    expect(vars("espresso", "dark")["--zm-panel-image"]).toMatch(/^linear-gradient\(180deg/);
    expect(vars("midnight", "dark")["--zm-panel"]).toMatch(/^#[0-9a-f]{8}$/); // translucent
    expect(vars("midnight", "dark")["--zm-panel-filter"]).toContain("blur(");
    expect(vars("quartz", "dark")["--zm-panel-ring"]).toBe("0 0 transparent");
  });
});

// The Coolors looks (`menu`, `highlight`): a deep side menu whose current item and count pills take the
// highlight, and a welcome hero in the menu's colour. Their text reads AA; the current item's marker 3:1.
const MENU_LOOKS = ["black_gold", "midnight_sky", "orange_sunset", "summer", "harmony", "minty", "earthy_tones"];

describe("a look's own menu colour", () => {
  test("the seven Coolors looks have one; the twelve before them keep Mantine's menu and their canvas hero", () => {
    expect(Object.values(PRESETS).filter((p) => p.overrides.menu).map((p) => p.key)).toEqual(MENU_LOOKS);
    for (const { preset, scheme } of presetsBySchemes.filter(({ preset }) => !MENU_LOOKS.includes(preset))) {
      const css = presetCssVariables(resolvePreset(preset), resolvePreset(preset).defaultAccent, scheme);
      expect(css["--zm-menu"]).toBeUndefined();
      expect([css["--zm-hero-image"], css["--zm-hero-size"], css["--zm-hero-ink"]]).toEqual([css["--zm-canvas-image"], css["--zm-canvas-size"], "currentColor"]);
    }
  });

  test.each(matrix.filter(({ preset }) => MENU_LOOKS.includes(preset)))(
    "$preset · $accent · $scheme: menu links, the current item, count pills and hero text",
    ({ preset, accent, scheme }) => {
      const css = presetCssVariables(resolvePreset(preset), accent, scheme);
      const at = (name: string) => css[name] as string;
      for (const bg of [at("--zm-menu"), at("--zm-menu-hover"), at("--zm-menu-current")]) {
        expect(contrast(at("--zm-menu-link"), bg)).toBeGreaterThanOrEqual(4.5);
        expect(contrast(at("--zm-menu-ink"), bg)).toBeGreaterThanOrEqual(4.5);
      }
      expect(contrast(at("--zm-highlight-ink"), at("--zm-highlight"))).toBeGreaterThanOrEqual(4.5);
      expect(contrast(at("--zm-highlight"), at("--zm-menu-current"))).toBeGreaterThanOrEqual(3);
      const ends = [...at("--zm-hero-image").matchAll(/#[0-9a-f]{6}/g)].map((m) => m[0]);
      expect(ends).toHaveLength(2);
      for (const end of ends) expect(contrast(at("--zm-hero-ink"), end)).toBeGreaterThanOrEqual(4.5);
    },
  );
});

describe("KPI card tones", () => {
  test.each(Object.values(PRESETS))("$key: every tone reads in every accent and scheme", (preset) => {
    const theme = mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent: preset.defaultAccent }));
    const weak: string[] = [];
    for (const accent of ACCENTS)
      for (const scheme of SCHEMES)
        for (const tone of KPI_TONES) {
          const c = kpiToneColors(theme, scheme, tone, accent);
          const need: [string, string, string, number][] = [
            ["figure", c.ink, c.bg, 4.5],
            ["words", c.dim, c.bg, 4.5],
            ["drawing", c.mark, c.bg, 3],
            ["late", c.late, c.bg, 3],
            ["even", c.even, c.pill, 4.5],
            ["good", c.good, c.pill, 4.5],
            ["bad", c.bad, c.pill, 4.5],
          ];
          for (const [what, ink, bg, min] of need) if (contrast(ink, bg) < min) weak.push(`${accent} ${scheme} ${tone} ${what} ${contrast(ink, bg).toFixed(2)}`);
        }
    expect(weak).toEqual([]);
  });
});
