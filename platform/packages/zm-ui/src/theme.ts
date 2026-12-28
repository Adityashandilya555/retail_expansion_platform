// The one Z-Matrix look (D19 / ADR-001, widened by D19a, S3-38): Mantine theme, curated accents and
// client presets, each preset a complete look. This is the only file in packages/*/src allowed to
// hold colour literals (no-hex.test.ts).
import {
  DEFAULT_THEME,
  createTheme,
  defaultCssVariablesResolver,
  mergeMantineTheme,
  type CSSVariablesResolver,
  type MantineColorsTuple,
  type MantineTheme,
  type MantineThemeOverride,
} from "@mantine/core";
import { MONO_FONT_STACK, TEXT_FONT_STACK, displayFontStack, type DisplayFontKey } from "./fonts";

/** Meaning → palette for states that aren't the accent. Components take these through @zm/ui
 * (StatusPill, StageTracker, Notice, …); colour never carries meaning alone. */
export const TONE_COLORS = { success: "green", error: "red", warning: "orange", neutral: "gray" } as const;

/** Accents a user (or a client default) can pick. The first one is the default. Additive only (D14):
 * a released id is never removed or renamed, and new ones go at the end. */
export const ACCENTS = [
  "slate",
  "blue",
  "indigo",
  "teal",
  "green",
  "copper",
  "plum",
  "pink",
  "caramel",
  "terracotta",
  "brass",
  "saffron",
  "orchid",
  "ocean",
  "electric",
  "navy",
  "cyan",
  "charcoal",
] as const;
export type Accent = (typeof ACCENTS)[number];

// OKLCH → sRGB (Björn Ottosson's matrices), for the ramps below.
const linear = (c: number) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
const gamma = (c: number) => (c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055);
const rgbOf = (hex: string) => [1, 3, 5].map((i) => linear(Number.parseInt(hex.slice(i, i + 2), 16) / 255)) as [number, number, number];

/** `#rrggbb` → OKLCH [lightness, chroma, hue°]. */
function toOklch(hex: string): [number, number, number] {
  const [r, g, b] = rgbOf(hex);
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  const a = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s;
  const z = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s;
  return [0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s, Math.hypot(a, z), (Math.atan2(z, a) * 180) / Math.PI];
}

/** OKLCH → `#rrggbb`, its chroma eased off until the colour is inside sRGB. */
function oklch(L: number, C: number, H: number): string {
  const [ca, sa] = [Math.cos((H * Math.PI) / 180), Math.sin((H * Math.PI) / 180)];
  for (let c = C; ; c -= 0.0005) {
    const [a, b] = [c * ca, c * sa];
    const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
    const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
    const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
    const rgb = [4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s, -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s, -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s];
    if (c <= 0 || rgb.every((v) => v >= -1e-4 && v <= 1 + 1e-4)) {
      return `#${rgb.map((v) => Math.round(Math.min(1, Math.max(0, gamma(Math.min(1, Math.max(0, v))))) * 255).toString(16).padStart(2, "0")).join("")}`;
    }
  }
}

const tuple = (shades: string[]) => shades as unknown as MantineColorsTuple;
const luminance = (hex: string) => rgbOf(hex).reduce((sum, c, i) => sum + c * ([0.2126, 0.7152, 0.0722][i] ?? 0), 0);

/** An accent's 10 shades from its seed, the way the committed ones were made (see PALETTES): the seed
 * darkened (lightness only, never hue) in .005 steps until shade 6 is AA as a link on a hovered row. */
export function accentRamp(seed: string): MantineColorsTuple {
  const [L, C, H] = toOklch(seed);
  const ramp = (L6: number) =>
    [0.97, 0.93, 0.87, 0.8, 0.74, (0.74 + L6) / 2, L6, L6 - 0.06, L6 - 0.12, L6 - 0.18].map((l, i) =>
      oklch(l, C * ([0.1, 0.22, 0.42, 0.62, 0.8, 0.92, 1, 0.95, 0.88, 0.8][i] ?? 1), H),
    );
  let L6 = L;
  let shades = ramp(L6);
  while (luminance(shades[6] ?? "") > 0.15) shades = ramp((L6 -= 0.005));
  return tuple(shades);
}

/** A look's neutrals from the palette catalogue's colours. Light (Mantine's `gray`): its page (shade 0)
 * and border (3), the other shades at Mantine's own lightness per shade in the page's hue, at `chroma`.
 * Dark (`dark`): its page (8), panel (7) and border (4); 5 and 6 step from the panel to the border, the
 * text shades 0–3 at Mantine's lightness, 9 below the page; all in the panel's hue and chroma. */
export function neutralRamps(
  [page, border, chroma]: [page: string, border: string, chroma: number],
  [night, panel, edge]: [page: string, panel: string, border: string],
): { gray: MantineColorsTuple; dark: MantineColorsTuple } {
  const [, pc, ph] = toOklch(page);
  const gray = [0.982, 0.969, 0.942, 0.911, 0.867, 0.769, 0.643, 0.428, 0.345, 0.262].map((L, i) =>
    i === 0 ? page : i === 3 ? border : oklch(L, i < 5 ? Math.max(pc, chroma * 0.6) : chroma, ph),
  );
  const [Lp, c, H] = toOklch(panel);
  const [Lb] = toOklch(edge);
  const [Lg] = toOklch(night);
  const dark = [
    ...[0.836, 0.783, 0.607, 0.521].map((L, i) => oklch(L, c * (0.6 + 0.1 * i), H)),
    edge,
    oklch(Lp + (Lb - Lp) * 0.62, c, H),
    oklch(Lp + (Lb - Lp) * 0.3, c, H),
    panel,
    night,
    oklch(Lg - 0.04, c, H),
  ];
  return { gray: tuple(gray), dark: tuple(dark) };
}

// 10-shade palettes as OKLCH ramps around a seed (shade 6 = seed): shades 0–4 at OKLCH lightness
// .97/.93/.87/.80/.74, shade 5 halfway to the seed, 7–9 the seed's lightness less .06/.12/.18, chroma
// rising to the seed's and easing off, hue the seed's. The first eight were generated once and
// committed as literals; slate, copper and plum are seeded from the Z-Matrix kit (#496580, #9A6321,
// #6B4789). The looks' accents (S3-38) are generated from the palette catalogue's seeds by
// accentRamp, which keeps the client app's bundle small.
// Each keeps WCAG AA 4.5:1 for filled buttons and links in light and dark (theme.test.ts).
const PALETTES: Record<Accent, MantineColorsTuple> = {
  slate: ["#f2f5f9", "#e2e9f0", "#c9d6e3", "#adc0d3", "#96aec6", "#6e89a3", "#496580", "#3a546d", "#2c445a", "#1f3447"],
  blue: ["#f0f5ff", "#dce9fe", "#bed5ff", "#9bbefc", "#7faaf9", "#5383da", "#2b5cb8", "#1e4ba0", "#123b87", "#072b6f"],
  indigo: ["#f3f5fe", "#e2e6ff", "#c9d1ff", "#aeb9fa", "#97a3f7", "#6e78d5", "#4a4fb0", "#3c3f99", "#2e2f80", "#212068"],
  teal: ["#eff7f6", "#dbeceb", "#bcdcda", "#99c8c6", "#7ab8b5", "#49938f", "#0f6e6b", "#045c59", "#024947", "#013836"],
  green: ["#f0f7f2", "#dcede1", "#beddc7", "#9dcbab", "#7fbb93", "#569c70", "#2e7d4f", "#1e6b40", "#105832", "#034725"],
  copper: ["#faf4ee", "#f3e5d8", "#e9cfb6", "#dbb691", "#d0a070", "#b58149", "#9a6321", "#855311", "#714303", "#5b3501"],
  plum: ["#f7f3fb", "#ece4f5", "#dccdec", "#cab3e0", "#ba9cd6", "#9270b0", "#6b4789", "#593875", "#482960", "#371c4c"],
  pink: ["#fff1f5", "#fddfe8", "#fac2d5", "#f2a3bf", "#ea87ac", "#cf608c", "#b03a6e", "#992b5d", "#821d4c", "#6a103c"],
  caramel: accentRamp("#c08552"),
  terracotta: accentRamp("#b4532a"),
  brass: accentRamp("#c9a227"),
  saffron: accentRamp("#d9731a"),
  orchid: accentRamp("#b57edc"),
  ocean: accentRamp("#1f5fa8"),
  electric: accentRamp("#2f6fed"),
  // the Coolors looks' accents (Black & Gold, Summer, Harmony)
  navy: accentRamp("#2b3f6e"),
  cyan: accentRamp("#219ebc"),
  charcoal: accentRamp("#333533"),
};

/** How much the app moves (S3-37). A look sets its level (S3-38, `presetMotion`), `subtle` by
 * default; `prefers-reduced-motion: reduce` forces `none` (motion.css for CSS, motionOff() in
 * motion.tsx for script). */
export const MOTION_LEVELS = ["none", "subtle", "expressive"] as const;
export type MotionLevel = (typeof MOTION_LEVELS)[number];
export const DEFAULT_MOTION: MotionLevel = "subtle";

/** The motion tokens at `subtle`. The curve is a quick start and a long settle (an ease-out). */
export const MOTION = { durFast: 120, dur: 220, durSlow: 400, ease: "cubic-bezier(.2,.8,.2,1)", rise: 8, stagger: 40 } as const;

/** The `--zm-*` motion variables for a level: `expressive` doubles rise and stagger, `none` stills everything. */
export function motionCssVariables(level: MotionLevel): Record<string, string> {
  const on = level === "none" ? 0 : 1;
  const travel = level === "expressive" ? 2 : on;
  return {
    "--zm-dur-fast": `${MOTION.durFast * on}ms`,
    "--zm-dur": `${MOTION.dur * on}ms`,
    "--zm-dur-slow": `${MOTION.durSlow * on}ms`,
    "--zm-ease": MOTION.ease,
    "--zm-rise": `${MOTION.rise * travel}px`,
    "--zm-stagger": `${MOTION.stagger * travel}ms`,
  };
}

/** Every `Paper` and card: `flat` (as Mantine draws it), `layered` (a hairline and a soft inner
 * gradient), `glass` (translucent over the page canvas, which it blurs). */
export const SURFACES = ["flat", "layered", "glass"] as const;
export type Surface = (typeof SURFACES)[number];
/** The page canvas behind the app's content, drawn in CSS from the theme's own colours. */
export const BACKGROUNDS = ["plain", "grid", "dots", "grain", "glow"] as const;
export type Background = (typeof BACKGROUNDS)[number];
export type SchemeDefault = "light" | "dark" | "auto";
export type Density = "comfortable" | "compact";

/** What a client preset may change (D19a, S3-38): its palette, display font, surface, background,
 * default scheme, density and motion level. Never components or layout. The neutrals are Mantine's
 * `gray` (light scheme) and `dark` (dark scheme) palettes; theme.test.ts enforces the list. */
export type PresetOverrides = {
  gray?: MantineColorsTuple;
  dark?: MantineColorsTuple;
  /** The `md` radius: every component's default, and what `radius="md"` asks for. */
  radius?: string;
  headingsFontWeight?: string;
  /** Page titles, the hero greeting and panel titles (every Mantine heading). Default Plus Jakarta Sans. */
  displayFont?: DisplayFontKey;
  /** `tinted`: the page canvas sits a step off the panels (light: gray.0 under white panels; dark:
   * dark.8 under dark.7 panels). Default `body`: canvas and panels alike, as Mantine draws them. */
  canvas?: "body" | "tinted";
  surface?: Surface;
  background?: Background;
  /** The colour scheme until the user picks one. Default `auto` (the device's). */
  scheme?: SchemeDefault;
  /** `compact` tightens the spacing scale and table rows; the type scale stays. */
  density?: Density;
  motion?: MotionLevel;
  /** The side menu's own colour in light (dark: the dark page, deeper). The welcome hero takes it too, as a
   * gradient toward the accent. Without it the menu and hero are as Mantine and the canvas draw them. */
  menu?: string;
  /** The look's second colour, with `menu`: the menu's current item and its count pills. */
  highlight?: string;
};

export type Preset = {
  key: string;
  label: string;
  defaultAccent: Accent;
  overrides: PresetOverrides;
};

export const DEFAULT_PRESET = "quartz";

/** Pre-built looks a client can choose in the owner console. Additive only (D14): a released key is
 * never removed or renamed. Each has its intent in packages/zm-ui/presets/<key>/DESIGN.md.
 *
 * The looks from the palette catalogue (S3-38) take their neutrals from the catalogue's page, panel
 * and border colours: light gray.0 / white / gray.3, dark dark.8 / dark.7 / dark.4. The other shades
 * are Mantine's own lightness per shade in the look's hue, so text and dimmed text keep quartz's
 * contrast; a dark-first look's light scheme (and a light-first look's dark scheme) is a tinted twin. */
/** The palette catalogue's page / panel / border per look and scheme (S3-38), as the neutrals below
 * carry them; theme.test.ts checks each against what the look draws. */
export const CATALOGUE_NEUTRALS: Record<string, Partial<Record<"light" | "dark", [page: string, panel: string, border: string]>>> = {
  espresso: { dark: ["#16110e", "#211a16", "#3a2e27"] },
  linen: { light: ["#faf6f0", "#ffffff", "#e8dfd3"] },
  midnight: { dark: ["#0b1220", "#121b2f", "#22304a"] },
  forest: { dark: ["#0f1a14", "#17251d", "#2a3d31"] },
  saffron: { light: ["#fffbf2", "#ffffff", "#f0e4cc"] },
  graphite: { light: ["#f4f4f5", "#ffffff", "#e4e4e7"], dark: ["#18181b", "#27272a", "#3f3f46"] },
  sage: { light: ["#f5f8f5", "#ffffff", "#dce5dc"] },
  plum_noir: { dark: ["#151018", "#1f1724", "#35283d"] },
  harbor: { light: ["#f4f7fb", "#ffffff", "#dce4ee"] },
  rose: { light: ["#fff6f7", "#ffffff", "#f1dde2"] },
  // the Coolors looks: page lightened from the palette's page, border 13% toward its menu; dark from its darkest
  black_gold: { light: ["#f4f4f4", "#ffffff", "#d7d9dc"], dark: ["#0d1528", "#111b33", "#30394e"] },
  midnight_sky: { light: ["#f0f4fa", "#ffffff", "#d1dae7"], dark: ["#001435", "#001f50", "#213c67"] },
  orange_sunset: { light: ["#f4f4f4", "#ffffff", "#dadbdd"], dark: ["#13151c", "#20232f", "#3d404a"] },
  summer: { light: ["#ecf5fa", "#ffffff", "#cedbe3"], dark: ["#011824", "#022436", "#234050"] },
  harmony: { light: ["#f2f5ec", "#ffffff", "#d7dad2"], dark: ["#161615", "#1d1d1c", "#3a3a3a"] },
  minty: { light: ["#f4f9e9", "#ffffff", "#d7dfd3"], dark: ["#0a171f", "#102531", "#2f414c"] },
  earthy_tones: { light: ["#f7f3f0", "#ffffff", "#dcd8d5"], dark: ["#171515", "#1e1c1c", "#3b3a3a"] },
};

export const PRESETS: Record<string, Preset> = {
  quartz: {
    key: "quartz",
    label: "Quartz",
    defaultAccent: "slate",
    overrides: {},
  },
  warm: {
    key: "warm",
    label: "Warm",
    defaultAccent: "copper",
    overrides: {
      // Mantine's gray and dark ramps re-hued to stone (OKLCH hue 70°, chroma ≤ 0.014) at the same
      // lightness per shade, so text and borders keep quartz's contrast.
      gray: ["#fbf8f6", "#f5f2ef", "#efebe6", "#e6e1db", "#d9d2cb", "#bab3ab", "#938c84", "#544e47", "#3d3833", "#28241f"],
      dark: ["#cdc8c2", "#bcb7b1", "#86817c", "#6d6863", "#45413e", "#3e3a37", "#312d2a", "#272320", "#221e1b", "#161411"],
      radius: "14px",
      headingsFontWeight: "600",
    },
  },
  espresso: {
    key: "espresso",
    label: "Espresso",
    defaultAccent: "caramel",
    overrides: {
      // dark: page #16110E, panel #211A16, border #3A2E27; light: its warm paper twin
      ...neutralRamps(["#fbf6f1", "#eaddd3", 0.016], ["#16110e", "#211a16", "#3a2e27"]),
      radius: "12px",
      headingsFontWeight: "600",
      displayFont: "fraunces",
      canvas: "tinted",
      surface: "layered",
      background: "grid",
      scheme: "dark",
    },
  },
  linen: {
    key: "linen",
    label: "Linen",
    defaultAccent: "terracotta",
    overrides: {
      // light: page #FAF6F0, panel white, border #E8DFD3; dark: Espresso's roast
      ...neutralRamps(["#faf6f0", "#e8dfd3", 0.016], ["#16110e", "#211a16", "#3a2e27"]),
      radius: "12px",
      headingsFontWeight: "600",
      displayFont: "fraunces",
      canvas: "tinted",
      surface: "layered",
      background: "grain",
      scheme: "light",
    },
  },
  midnight: {
    key: "midnight",
    label: "Midnight",
    defaultAccent: "teal",
    overrides: {
      // dark: page #0B1220, panel #121B2F, border #22304A; light: page #F4F7FB, border #DCE4EE
      ...neutralRamps(["#f4f7fb", "#dce4ee", 0.02], ["#0b1220", "#121b2f", "#22304a"]),
      radius: "10px",
      headingsFontWeight: "600",
      displayFont: "space-grotesk",
      canvas: "tinted",
      surface: "glass",
      background: "glow",
      scheme: "dark",
      motion: "expressive",
    },
  },
  forest: {
    key: "forest",
    label: "Forest",
    defaultAccent: "brass",
    overrides: {
      // dark: page #0F1A14, panel #17251D, border #2A3D31; light: its pale green twin
      ...neutralRamps(["#f4f9f5", "#d8e3d9", 0.016], ["#0f1a14", "#17251d", "#2a3d31"]),
      radius: "12px",
      headingsFontWeight: "600",
      displayFont: "playfair-display",
      canvas: "tinted",
      surface: "layered",
      background: "grain",
      scheme: "dark",
    },
  },
  saffron: {
    key: "saffron",
    label: "Saffron",
    defaultAccent: "saffron",
    overrides: {
      // light: page #FFFBF2, panel white, border #F0E4CC; dark: a warm roast in the same hue
      ...neutralRamps(["#fffbf2", "#f0e4cc", 0.02], ["#130f0a", "#1e1812", "#3a3128"]),
      radius: "14px",
      headingsFontWeight: "700",
      displayFont: "figtree",
      canvas: "tinted",
      background: "dots",
      scheme: "light",
      motion: "expressive",
    },
  },
  graphite: {
    key: "graphite",
    label: "Graphite",
    defaultAccent: "electric",
    overrides: {
      // light: page #F4F4F5, panel white, border #E4E4E7; dark: page #18181B, panel #27272A, border #3F3F46
      ...neutralRamps(["#f4f4f5", "#e4e4e7", 0.005], ["#18181b", "#27272a", "#3f3f46"]),
      radius: "6px",
      headingsFontWeight: "600",
      displayFont: "inter",
      canvas: "tinted",
      scheme: "auto",
      density: "compact",
    },
  },
  sage: {
    key: "sage",
    label: "Sage",
    defaultAccent: "green",
    overrides: {
      // light: page #F5F8F5, panel white, border #DCE5DC; dark: a green-grey night
      ...neutralRamps(["#f5f8f5", "#dce5dc", 0.014], ["#0c110d", "#161b17", "#2d362e"]),
      radius: "12px",
      headingsFontWeight: "650",
      displayFont: "manrope",
      canvas: "tinted",
      background: "grain",
      scheme: "light",
    },
  },
  plum_noir: {
    key: "plum_noir",
    label: "Plum noir",
    defaultAccent: "orchid",
    overrides: {
      // dark: page #151018, panel #1F1724, border #35283D; light: its pale plum twin
      ...neutralRamps(["#faf6fb", "#e6dce8", 0.018], ["#151018", "#1f1724", "#35283d"]),
      radius: "14px",
      headingsFontWeight: "400",
      displayFont: "dm-serif-display",
      canvas: "tinted",
      surface: "glass",
      background: "glow",
      scheme: "dark",
      motion: "expressive",
    },
  },
  harbor: {
    key: "harbor",
    label: "Harbor",
    defaultAccent: "ocean",
    overrides: {
      // light: page #F4F7FB, panel white, border #DCE4EE; dark: a blue-grey night
      ...neutralRamps(["#f4f7fb", "#dce4ee", 0.018], ["#0a1017", "#131a24", "#293442"]),
      radius: "8px",
      headingsFontWeight: "650",
      displayFont: "plus-jakarta-sans",
      canvas: "tinted",
      surface: "layered",
      scheme: "light",
    },
  },
  rose: {
    key: "rose",
    label: "Rosé",
    defaultAccent: "pink",
    overrides: {
      // light: page #FFF6F7, panel white, border #F1DDE2; dark: a rosewood night
      ...neutralRamps(["#fff6f7", "#f1dde2", 0.016], ["#140d0f", "#1f1719", "#3c2f32"]),
      radius: "16px",
      headingsFontWeight: "400",
      displayFont: "instrument-serif",
      canvas: "tinted",
      scheme: "light",
    },
  },
  // The Coolors looks (vault 40-Research/palette-preview.html): each a released look's type and surface
  // (Harbor, Graphite, Saffron, Quartz, Sage, Linen) with the palette's neutrals, menu and second colour.
  black_gold: {
    key: "black_gold",
    label: "Black & Gold",
    defaultAccent: "navy",
    overrides: {
      // Coolors "Black & Gold Elegance": near-black navy menu, gold highlight; Harbor's type and panels
      ...neutralRamps(["#f4f4f4", "#d7d9dc", 0.014], ["#0d1528", "#111b33", "#30394e"]),
      radius: "8px",
      headingsFontWeight: "650",
      displayFont: "plus-jakarta-sans",
      canvas: "tinted",
      surface: "layered",
      scheme: "light",
      menu: "#14213d",
      highlight: "#fca311",
    },
  },
  midnight_sky: {
    key: "midnight_sky",
    label: "Midnight Sky",
    defaultAccent: "ocean",
    overrides: {
      // Coolors "Midnight Sky": royal blue menu, yellow highlight; Harbor's type and panels
      ...neutralRamps(["#f0f4fa", "#d1dae7", 0.014], ["#001435", "#001f50", "#213c67"]),
      radius: "8px",
      headingsFontWeight: "650",
      displayFont: "plus-jakarta-sans",
      canvas: "tinted",
      surface: "layered",
      scheme: "light",
      menu: "#00296b",
      highlight: "#fdc500",
    },
  },
  orange_sunset: {
    key: "orange_sunset",
    label: "Orange Sunset",
    defaultAccent: "slate",
    overrides: {
      // Coolors "Orange Sunset Sky": slate menu, orange highlight; Graphite's type and density
      ...neutralRamps(["#f4f4f4", "#dadbdd", 0.014], ["#13151c", "#20232f", "#3d404a"]),
      radius: "6px",
      headingsFontWeight: "600",
      displayFont: "inter",
      canvas: "tinted",
      scheme: "auto",
      density: "compact",
      menu: "#2d3142",
      highlight: "#ef8354",
    },
  },
  summer: {
    key: "summer",
    label: "Summer",
    defaultAccent: "cyan",
    overrides: {
      // Coolors "Refreshing Summer Fun": deep sea menu, orange highlight; Saffron's type and motion, no dots
      ...neutralRamps(["#ecf5fa", "#cedbe3", 0.014], ["#011824", "#022436", "#234050"]),
      radius: "14px",
      headingsFontWeight: "700",
      displayFont: "figtree",
      canvas: "tinted",
      scheme: "light",
      motion: "expressive",
      menu: "#023047",
      highlight: "#fb8500",
    },
  },
  harmony: {
    key: "harmony",
    label: "Harmony",
    defaultAccent: "charcoal",
    overrides: {
      // Coolors "Monochrome Harmony": black menu, soft yellow highlight; Quartz's type
      ...neutralRamps(["#f2f5ec", "#d7dad2", 0.014], ["#161615", "#1d1d1c", "#3a3a3a"]),
      canvas: "tinted",
      menu: "#242423",
      highlight: "#f5cb5c",
    },
  },
  minty: {
    key: "minty",
    label: "Minty Serenity",
    defaultAccent: "slate",
    overrides: {
      // Coolors "Minty Serenity": navy menu on a pale green page, sage highlight; Sage's type and grain
      ...neutralRamps(["#f4f9e9", "#d7dfd3", 0.014], ["#0a171f", "#102531", "#2f414c"]),
      radius: "12px",
      headingsFontWeight: "650",
      displayFont: "manrope",
      canvas: "tinted",
      background: "grain",
      scheme: "light",
      menu: "#153243",
      highlight: "#b4b8ab",
    },
  },
  earthy_tones: {
    key: "earthy_tones",
    label: "Earthy Tones",
    defaultAccent: "slate",
    overrides: {
      // Coolors "Earthy Tones": charcoal menu, taupe highlight; Linen's type and panels (no grain: on this
      // page it takes dimmed text under 4.5:1)
      ...neutralRamps(["#f7f3f0", "#dcd8d5", 0.014], ["#171515", "#1e1c1c", "#3b3a3a"]),
      radius: "12px",
      headingsFontWeight: "600",
      displayFont: "fraunces",
      canvas: "tinted",
      surface: "layered",
      scheme: "light",
      menu: "#252323",
      highlight: "#a99985",
    },
  },
};

export function isAccent(value: unknown): value is Accent {
  return typeof value === "string" && (ACCENTS as readonly string[]).includes(value);
}

/** The client's preset, or the default; an unknown key (e.g. a newer release) warns and falls back. */
export function resolvePreset(key: string | null | undefined): Preset {
  const preset = key ? PRESETS[key] : undefined;
  if (preset) return preset;
  if (key) console.warn(`[zm-ui] unknown theme preset "${key}", using "${DEFAULT_PRESET}"`);
  return PRESETS[DEFAULT_PRESET] as Preset;
}

/** User choice beats the client default, which beats the preset default; unknown ids are skipped. */
export function resolveAccent(options: { user?: string | null; client?: string | null; preset: Preset }): Accent {
  if (isAccent(options.user)) return options.user;
  if (isAccent(options.client)) return options.client;
  return options.preset.defaultAccent;
}

/** The colour scheme a preset starts in, until the user picks one. */
export function presetScheme(preset: Preset): SchemeDefault {
  return preset.overrides.scheme ?? "auto";
}

/** The motion level a preset sets. */
export function presetMotion(preset: Preset): MotionLevel {
  return preset.overrides.motion ?? DEFAULT_MOTION;
}

/** One modular scale (ratio 1.2) for text and headings, the same in every preset: Utopia's fluid
 * type calculation from 16 px at a 360 px viewport to 17 px at 1280 px, both at ratio 1.2. Steps
 * −2 to 4: xs, sm, md (body), lg, xl; h6 −1 up to h1 4. */
const fluid = (step: number) => {
  const [min, max] = [16 * 1.2 ** step, 17 * 1.2 ** step]; // px at 360 px and 1280 px viewports
  const slope = (max - min) / 920;
  const rem = (px: number) => +(px / 16).toFixed(4);
  return `clamp(${rem(min)}rem, ${rem(min - slope * 360)}rem + ${+(slope * 100).toFixed(4)}vw, ${rem(max)}rem)`;
};
export const TYPE_SCALE = {
  fontSizes: { xs: fluid(-2), sm: fluid(-1), md: fluid(0), lg: fluid(1), xl: fluid(2) },
  headings: { h1: fluid(4), h2: fluid(3), h3: fluid(2), h4: fluid(1), h5: fluid(0), h6: fluid(-1) },
} as const;

/** `compact` density: Mantine's spacing scale tightened (comfortable is Mantine's own), and table rows. */
const COMPACT_SPACING = { xs: "0.5rem", sm: "0.625rem", md: "0.75rem", lg: "1rem", xl: "1.5rem" };
const ROW_SPACING: Record<Density, string> = { comfortable: "xs", compact: "0.375rem" };

/** The strong and second colours of the looks without a `menu` and `highlight` of their own, from the palette catalogue
 * (vault 40-Research/palette-preview.html). Only the kit and the KPI cards draw with them: the app's menu and hero stay
 * as they are in these looks. */
const PAIRS: Record<string, [strong: string, second: string]> = {
  quartz: ["#1b263b", "#778da9"],
  warm: ["#22333b", "#c6ac8f"],
  espresso: ["#463f3a", "#e0afa0"],
  linen: ["#3b2a22", "#e0a458"],
  midnight: ["#0b132b", "#5bc0be"],
  forest: ["#2f3e46", "#84a98c"],
  saffron: ["#3a2412", "#f5b33c"],
  graphite: ["#34373a", "#6fc3d8"],
  sage: ["#1e3a2b", "#a3c9a8"],
  plum_noir: ["#2e1c38", "#d7a6ee"],
  harbor: ["#022b3a", "#bfdbf7"],
  rose: ["#43172a", "#f2a3bf"],
};

/** The look's own tokens beyond Mantine's, carried on the theme for `zmCssVariablesResolver`. */
type Look = { canvas: "body" | "tinted"; surface: Surface; background: Background; menu?: string; highlight?: string; pair?: [strong: string, second: string] };

function lookOf(preset: Preset): Look {
  const { canvas = "body", surface = "flat", background = "plain", menu, highlight } = preset.overrides;
  const pair = PAIRS[preset.key];
  return { canvas, surface, background, ...(menu && highlight ? { menu, highlight } : pair && { pair }) };
}

/** The look's strong colour (its menu's, where it has one) and its second colour. */
export function lookPair(theme: MantineTheme): [strong: string, second: string] {
  const own = theme.other["look"] as Look | undefined;
  return own?.menu && own.highlight ? [own.menu, own.highlight] : (own?.pair ?? (PAIRS[DEFAULT_PRESET] as [string, string]));
}

/** Whether the theme's look has its own menu colour: AppFrame marks the side menu for looks.css. */
export const lookHasMenu = (theme: MantineTheme) => Boolean((theme.other["look"] as Look | undefined)?.menu);

const DIALOG = { closeButtonProps: { "aria-label": "Close" }, attributes: { header: { role: "presentation" } } };

const tabsVars = (_: MantineTheme, { variant }: { variant?: string }) => ({
  root: variant === "pills" ? {} : { "--tabs-color": "var(--mantine-color-anchor)" },
});

export function createZmTheme({
  preset,
  accent,
  motion = presetMotion(preset),
}: {
  preset: Preset;
  accent: Accent;
  /** Overrides the look's own level (S3-38), e.g. for a preview. */
  motion?: MotionLevel;
}): MantineThemeOverride {
  const { gray, dark, radius, headingsFontWeight, displayFont, density = "comfortable" } = preset.overrides;
  const headingSizes = Object.fromEntries(Object.entries(TYPE_SCALE.headings).map(([h, fontSize]) => [h, { fontSize }]));
  return createTheme({
    // Mantine's own transitions stop for prefers-reduced-motion through motion.css (its `*` rule
    // zeroes every transition), not `respectReducedMotion`: that flag reads matchMedia in a hook
    // after the first render, which remounted the appearance menu mid-open in tests (S3-37)
    primaryColor: accent,
    primaryShade: { light: 6, dark: 8 },
    autoContrast: true,
    colors: { ...PALETTES, ...(gray && { gray }), ...(dark && { dark }) },
    fontFamily: TEXT_FONT_STACK,
    fontFamilyMonospace: MONO_FONT_STACK,
    fontSizes: TYPE_SCALE.fontSizes,
    headings: {
      fontFamily: displayFontStack(displayFont),
      fontWeight: headingsFontWeight ?? "650",
      sizes: headingSizes,
    },
    ...(density === "compact" && { spacing: COMPACT_SPACING }),
    radius: { md: radius ?? "10px" },
    defaultRadius: "md",
    cursorType: "pointer",
    other: { motion, look: lookOf(preset) },
    components: {
      Table: { defaultProps: { verticalSpacing: ROW_SPACING[density], highlightOnHover: true } },
      // the line under the picked tab: the link colour, which shows in dark too
      Tabs: { vars: tabsVars },
      // as written, not in capitals; looks.css keeps its width
      Badge: { defaultProps: { radius: "sm", tt: "none" } },
      // Mantine draws a dialog's header as <header>, which reads as a second page banner, and its
      // close button has no name
      Modal: { defaultProps: DIALOG },
      Drawer: { defaultProps: DIALOG },
      // motion.css (S3-37): a card that opens something lifts on hover, a button presses, a
      // skeleton shimmers
      Paper: { classNames: { root: "zm-surface" } },
      Card: { classNames: { root: "zm-surface" } },
      Button: { classNames: { root: "zm-press" } },
      Skeleton: { classNames: { root: "zm-skeleton" } },
    },
  });
}

/** `a` moved `t` (0–1) of the way to `b`, in sRGB: a shade between two of a palette's. Both must
 * be `#rgb` or `#rrggbb`, as Mantine's and our palettes are; anything else throws rather than
 * yield an invalid colour that would silently drop the variable. */
export function mixHex(a: string, b: string, t: number): string {
  const channels = (hex: string) => {
    if (!/^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(hex)) throw new Error(`mixHex: not a #rgb or #rrggbb colour: "${hex}"`);
    const six = hex.length === 4 ? [...hex.slice(1)].map((c) => c + c).join("") : hex.slice(1); // #fff → ffffff
    return [0, 2, 4].map((i) => Number.parseInt(six.slice(i, i + 2), 16));
  };
  const [from, to] = [channels(a), channels(b)];
  const k = Math.min(1, Math.max(0, t));
  return `#${from.map((c, i) => Math.round(c + ((to[i] ?? c) - c) * k).toString(16).padStart(2, "0")).join("")}`;
}

/** `#rrggbb` plus an alpha (0–1) as `#rrggbbaa`. */
const withAlpha = (hex: string, alpha: number) => `${mixHex(hex, hex, 0)}${Math.round(alpha * 255).toString(16).padStart(2, "0")}`;

// The page canvas's patterns. Grain is SVG fractal noise (no colour of its own: a grey whose alpha is
// at most GRAIN_ALPHA, half that on average) that darkens a light canvas and lightens a dark one.
const GRAIN_ALPHA = { light: 0.03, dark: 0.06 };
const grain = (tone: number, alpha: number) =>
  `url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='180' height='180'%3E%3Cfilter id='g'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='3' stitchTiles='stitch'/%3E%3CfeColorMatrix values='0 0 0 0 ${tone} 0 0 0 0 ${tone} 0 0 0 0 ${tone} 0 0 0 ${alpha} 0'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23g)'/%3E%3C/svg%3E")`;
const GLOW_ALPHA = { light: 0.3, dark: 0.18 };
const GLASS_ALPHA = { light: 0.8, dark: 0.78 };

/** The solid colours text sits on in a look × accent × scheme, by where: the page canvas, panels,
 * a hovered table row, and what the surface and background add (a layered panel's gradient ends,
 * the grain and glow at their average and peak over the canvas, a glass panel over that). Grid lines
 * and dots are 1 px decoration, not a background text sits on. theme.test.ts checks text, dimmed
 * text and links on each. */
export type LookSurfaces = { canvas: string; panel: string; hoveredRow: string } & Record<string, string>;

function look(theme: MantineTheme, scheme: "light" | "dark") {
  const { gray, dark } = theme.colors;
  const at = (tuple: MantineColorsTuple | undefined, i: number) => tuple?.[i] ?? "#000";
  const accent = theme.colors[theme.primaryColor];
  const { canvas: canvasKind, surface, background, menu, highlight } = (theme.other["look"] as Look | undefined) ?? lookOf(PRESETS[DEFAULT_PRESET] as Preset);
  const light = scheme === "light";
  const white = mixHex(theme.white, theme.white, 0);
  const panel = light ? white : at(dark, 7);
  const tinted = canvasKind === "tinted";
  const canvas = light ? (tinted ? at(gray, 0) : white) : tinted ? at(dark, 8) : at(dark, 7);
  const surfaces: LookSurfaces = { canvas, panel, hoveredRow: light ? at(gray, 1) : at(dark, 5) };
  const css: Record<string, string> = {
    "--zm-canvas": canvas,
    "--zm-canvas-image": "none",
    "--zm-canvas-size": "auto",
    "--zm-panel": panel,
    "--zm-panel-image": "none",
    "--zm-panel-ring": "0 0 transparent",
    "--zm-panel-filter": "none",
  };

  let behind = canvas; // what a glass panel shows through, at its brightest
  if (background === "grid" || background === "dots") {
    const ink = background === "grid" ? (light ? at(gray, 4) : at(dark, 4)) : light ? at(gray, 5) : at(dark, 3);
    const line = mixHex(canvas, ink, background === "grid" ? 0.55 : 0.7);
    css["--zm-canvas-image"] =
      background === "grid"
        ? `linear-gradient(${line} 1px, transparent 1px), linear-gradient(90deg, ${line} 1px, transparent 1px)`
        : `radial-gradient(${line} 1px, transparent 1.5px)`;
    css["--zm-canvas-size"] = background === "grid" ? "32px 32px" : "18px 18px";
  } else if (background === "grain") {
    const tone = light ? 0 : 1;
    css["--zm-canvas-image"] = grain(tone, GRAIN_ALPHA[scheme]);
    css["--zm-canvas-size"] = "180px 180px";
    surfaces["grain"] = mixHex(canvas, light ? "#000" : "#fff", GRAIN_ALPHA[scheme] / 2);
  } else if (background === "glow") {
    const haze = light ? at(accent, 1) : at(accent, 6); // light: a pale tint, never darker than a hovered row
    const alpha = GLOW_ALPHA[scheme];
    css["--zm-canvas-image"] = `radial-gradient(64rem 36rem at 85% -10%, ${withAlpha(haze, alpha)}, ${withAlpha(haze, 0)} 72%)`;
    css["--zm-canvas-size"] = "100% 100%";
    behind = mixHex(canvas, haze, alpha);
    surfaces["glow"] = behind;
  }

  if (surface === "layered") {
    const [top, bottom] = light ? [white, mixHex(white, at(gray, 1), 0.6)] : [mixHex(panel, at(dark, 5), 0.5), panel];
    css["--zm-panel-image"] = `linear-gradient(180deg, ${top}, ${bottom} 70%)`;
    css["--zm-panel-ring"] = `inset 0 0 0 1px ${light ? at(gray, 3) : at(dark, 4)}`;
    Object.assign(surfaces, { panelTop: top, panelBottom: bottom });
  } else if (surface === "glass") {
    const alpha = GLASS_ALPHA[scheme];
    css["--zm-panel"] = withAlpha(panel, alpha);
    css["--zm-panel-ring"] = `inset 0 0 0 1px ${light ? at(gray, 3) : mixHex(at(dark, 4), at(dark, 3), 0.3)}`;
    css["--zm-panel-filter"] = "blur(14px) saturate(1.15)";
    surfaces["glass"] = mixHex(behind, panel, alpha);
  }
  // A Card on a flat look keeps the shade Mantine gives it (dark: a step above the panels); on a
  // layered or glass look it is a panel like every other Paper.
  css["--zm-card"] = surface === "layered" || surface === "glass" ? (css["--zm-panel"] as string) : light ? white : at(dark, 6);

  // The welcome hero without a brand image: the canvas pattern over the accent's tint; with a look's own
  // menu colour, a gradient from it toward the accent (dark: toward the highlight), in the ink that reads on it.
  css["--zm-hero-image"] = css["--zm-canvas-image"] as string;
  css["--zm-hero-size"] = css["--zm-canvas-size"] as string;
  css["--zm-hero-ink"] = "currentColor";
  if (menu && highlight) {
    const night = at(dark, 8);
    const bar = light ? menu : mixHex(night, "#000", 0.35);
    const ink = inkOn(bar);
    Object.assign(css, {
      "--zm-menu": bar,
      "--zm-menu-ink": ink,
      "--zm-menu-link": mixHex(ink, bar, 0.12),
      "--zm-menu-hover": mixHex(bar, ink, 0.07),
      "--zm-menu-current": mixHex(bar, ink, 0.13),
      "--zm-highlight": highlight,
      "--zm-highlight-ink": inkOn(highlight),
    });
    const deep = light ? menu : mixHex(night, "#000", 0.2);
    css["--zm-hero-image"] = `linear-gradient(120deg, ${deep} 35%, ${light ? mixHex(deep, at(accent, 6), 0.75) : mixHex(night, highlight, 0.28)})`;
    css["--zm-hero-size"] = "100% 100%";
    css["--zm-hero-ink"] = inkOn(deep);
  }
  return { css, surfaces };
}

/** WCAG 2 contrast ratio of two `#rrggbb` colours. */
export const contrastRatio = (a: string, b: string) => {
  const [hi = 0, lo = 0] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

/** White or black, whichever reads better on `bg`. */
export const inkOn = (bg: string) => (contrastRatio(bg, "#ffffff") >= contrastRatio(bg, "#000000") ? "#ffffff" : "#000000");

/** The colours text sits on in this look (see LookSurfaces). */
export function lookSurfaces(preset: Preset, accent: Accent, scheme: "light" | "dark"): LookSurfaces {
  return look(mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent })), scheme).surfaces;
}

/** The `light` variant (a pill, the menu's current item, the hero) in dark: shade 4 laid thinly over the panel, with
 * shade 1 for its text. Mantine's own is shade 9 at half strength, darker than the panel, so a pill sank into it. */
const darkTints = (theme: MantineTheme) =>
  Object.fromEntries(
    Object.entries(theme.colors).flatMap(([name, shades]) => {
      const over = (t: number) => mixHex(theme.colors.dark[7], shades[4], t);
      return [
        [`--mantine-color-${name}-light`, over(0.2)],
        [`--mantine-color-${name}-light-hover`, over(0.28)],
        [`--mantine-color-${name}-light-color`, shades[1]],
      ];
    }),
  );

/** Mantine's CSS variables, with the text it draws too faint for WCAG AA 4.5:1 made darker (design
 * QA, S2-19): `dimmed` (descriptions, captions, field labels, secondary lines) sits halfway between
 * the neutrals' shades 6 and 7 in light, and 70% of the way from dark's 2 to 1 in dark: ≥ 4.5:1 on
 * every page, panel and hovered-row background of every preset (theme.test.ts); the warning tone's
 * text on its light fill is orange 9 taken 30% toward the darkest neutral (5.5:1). Taken from the
 * preset's own palettes, so a preset keeps its hue. Plus the look's `--zm-*` variables (S3-38):
 * the page canvas (AppFrame) and every panel (looks.css). */
export const zmCssVariablesResolver: CSSVariablesResolver = (theme) => {
  const base = defaultCssVariablesResolver(theme);
  const { gray, dark, orange } = theme.colors;
  const at = (tuple: MantineColorsTuple | undefined, i: number) => tuple?.[i] ?? "";
  const motion = MOTION_LEVELS.find((level) => level === theme.other["motion"]) ?? DEFAULT_MOTION;
  return {
    variables: { ...base.variables, ...motionCssVariables(motion) },
    light: {
      ...base.light,
      "--mantine-color-dimmed": mixHex(at(gray, 6), at(gray, 7), 0.5),
      "--mantine-color-orange-light-color": mixHex(at(orange, 9), at(gray, 9), 0.3),
      ...look(theme, "light").css,
    },
    dark: { ...base.dark, ...darkTints(theme), "--mantine-color-dimmed": mixHex(at(dark, 2), at(dark, 1), 0.7), ...look(theme, "dark").css },
  };
};

/** Mantine's CSS variables for a preset × accent × scheme, as ZmProvider would set them on :root.
 * Scoped to an element, they draw Mantine components in that look (PresetPicker's live previews). */
export function presetCssVariables(preset: Preset, accent: Accent, scheme: "light" | "dark"): Record<string, string> {
  const { variables, light, dark } = zmCssVariablesResolver(mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent })));
  return { ...variables, ...(scheme === "light" ? light : dark) };
}

/** What a KPI card may sit on, by its part in the look (never a colour): `plain` a panel, `soft` a tint of the accent,
 * `solid` the accent, `deep` the look's strong colour (its menu's), `bright` its second colour (`lookPair`). */
export const KPI_TONES = ["plain", "soft", "solid", "deep", "bright"] as const;
export type KpiTone = (typeof KPI_TONES)[number];

/** `colour` moved toward the ink that reads on `bg`, just far enough to reach `ratio`. */
export function readable(colour: string, bg: string, ratio: number): string {
  const ink = inkOn(bg);
  for (let t = 0; t < 1; t += 0.04) {
    const c = mixHex(colour, ink, t);
    if (contrastRatio(c, bg) >= ratio) return c;
  }
  return ink;
}

export type KpiToneColors = Record<"bg" | "edge" | "rule" | "ink" | "dim" | "mark" | "mid" | "faint" | "wash" | "pill" | "even" | "good" | "bad" | "late", string>;

/** A KPI card's colours in one scheme: `ink` the figure, `dim` its words (both AA), `mark` what a drawing is about
 * (3:1), `mid`, `faint` and `wash` its quieter parts; `good`, `bad` and `even` (neither) read on `pill`, `late` on the card. */
export function kpiToneColors(theme: MantineTheme, scheme: "light" | "dark", tone: KpiTone, accent: Accent): KpiToneColors {
  const { gray, dark, green, orange } = theme.colors;
  const at = (tuple: MantineColorsTuple | undefined, i: number) => tuple?.[i] ?? "#000";
  const a = theme.colors[accent];
  const { surface } = (theme.other["look"] as Look | undefined) ?? lookOf(PRESETS[DEFAULT_PRESET] as Preset);
  const [menu, highlight] = lookPair(theme);
  const light = scheme === "light";
  const card = light ? "#ffffff" : at(dark, surface === "flat" ? 6 : 7);
  const night = mixHex(at(a, 9), "#000000", 0.35);
  const [bg, ink, mark] = {
    plain: [card, light ? at(gray, 9) : mixHex(at(dark, 0), "#ffffff", 0.6), at(a, light ? 6 : 4)],
    soft: [light ? mixHex(card, at(a, 6), 0.11) : mixHex(card, at(a, 8), 0.5), light ? night : mixHex(at(a, 0), "#ffffff", 0.5), at(a, light ? 6 : 4)],
    solid: [at(a, light ? 6 : 8), "#ffffff", highlight],
    deep: [menu, "#ffffff", highlight],
    bright: [mixHex(highlight, "#000000", light ? 0 : 0.2), mixHex(menu, "#000000", 0.25), menu],
  }[tone] as [string, string, string];
  const text = readable(ink, bg, 7);
  const line = readable(mark, bg, 3);
  const filled = tone === "solid" || tone === "deep" || tone === "bright";
  const pill = filled || (light && tone === "soft") ? "#ffffff" : mixHex(bg, text, light ? 0.06 : 0.12);
  return {
    bg,
    edge: tone === "plain" ? (light ? at(gray, 3) : at(dark, 4)) : light && filled ? bg : mixHex(bg, filled ? "#ffffff" : line, 0.16),
    rule: mixHex(bg, text, 0.13),
    ink: text,
    dim: readable(mixHex(text, bg, 0.36), bg, 4.6),
    mark: line,
    mid: mixHex(bg, line, 0.56),
    faint: mixHex(bg, line, 0.24),
    wash: mixHex(bg, line, light ? 0.11 : 0.16),
    pill,
    even: readable(filled || light ? at(gray, 7) : at(dark, 1), pill, 4.6),
    good: readable(at(green, filled || light ? 7 : 4), pill, 4.6),
    bad: readable(at(orange, filled || light ? 9 : 4), pill, 4.6),
    late: readable(at(orange, light ? 7 : 5), bg, 3),
  };
}

/** The same as `--k-*` variables for both schemes at once: the browser picks by the element's `color-scheme`. */
export function kpiToneVariables(theme: MantineTheme, tone: KpiTone, accent: Accent = theme.primaryColor as Accent): Record<string, string> {
  const [light, dark] = [kpiToneColors(theme, "light", tone, accent), kpiToneColors(theme, "dark", tone, accent)];
  return Object.fromEntries(Object.keys(light).map((k) => [`--k-${k}`, `light-dark(${light[k as keyof KpiToneColors]}, ${dark[k as keyof KpiToneColors]})`]));
}

/** Retail Expansion's own colours, from its logo: the platform's own pages (its sign-up page) wear them in every look. */
export const BRAND = {
  tile: "#1C0740",
  deep: "#12042E",
  warm: ["#FFBD3E", "#FF5388", "#E622B8"],
  cool: ["#36E4F2", "#278BF4", "#7C35E8"],
  warmFold: ["#E81AA9", "#FFAA3B"],
  coolFold: ["#5820D3", "#35D8F3"],
  /** A page of its own, in light and in dark. */
  page: {
    ground: ["#ffffff", "#0d0818"],
    box: ["#f7f6fb", "#1a1229"],
    line: ["#dfdbe9", "#35294c"],
    text: ["#000000", "#f3f0fa"],
    quiet: ["#686f77", "#a79dbb"],
    hint: ["#6d747d", "#8a7fa5"],
  },
} as const;
