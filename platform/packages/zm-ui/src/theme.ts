// The one Z-Matrix look (D19 / ADR-001): Mantine theme, curated accents and client presets.
// This is the only file in packages/*/src allowed to hold colour literals (no-hex.test.ts).
import {
  DEFAULT_THEME,
  createTheme,
  defaultCssVariablesResolver,
  mergeMantineTheme,
  type CSSVariablesResolver,
  type MantineColorsTuple,
  type MantineThemeOverride,
} from "@mantine/core";

/** Meaning → palette for states that aren't the accent. Components take these through @zm/ui
 * (StatusPill, StageTracker, Notice, …); colour never carries meaning alone. */
export const TONE_COLORS = { success: "green", error: "red", warning: "orange", neutral: "gray" } as const;

/** Accents a user (or a client default) can pick. The first one is the default. */
export const ACCENTS = ["slate", "blue", "indigo", "teal", "green", "copper", "plum", "pink"] as const;
export type Accent = (typeof ACCENTS)[number];

// 10-shade palettes generated once as OKLCH ramps around a seed (shade 6 = seed) and committed as
// literals. slate, copper and plum are seeded from the Z-Matrix kit (#496580, #9A6321, #6B4789).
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
};

/** What a client preset may change: never components or layout, only these (D19). The neutrals
 * are Mantine's `gray` (light scheme) and `dark` (dark scheme) palettes; theme.test.ts enforces it. */
export type PresetOverrides = {
  gray?: MantineColorsTuple;
  dark?: MantineColorsTuple;
  /** The `md` radius: every component's default, and what `radius="md"` asks for. */
  radius?: string;
  headingsFontWeight?: string;
};

export type Preset = {
  key: string;
  label: string;
  description: string;
  defaultAccent: Accent;
  overrides: PresetOverrides;
};

export const DEFAULT_PRESET = "quartz";

/** Pre-built looks a client can choose in the owner console. Additive only (D14): a released key is
 * never removed or renamed. Each has its intent in packages/zm-ui/presets/<key>/DESIGN.md. */
export const PRESETS: Record<string, Preset> = {
  quartz: {
    key: "quartz",
    label: "Quartz",
    description: "Cool slate neutrals and 10 px corners: the Z-Matrix default.",
    defaultAccent: "slate",
    overrides: {},
  },
  warm: {
    key: "warm",
    label: "Warm",
    description: "Stone neutrals, a copper accent and softer 14 px corners.",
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

/** How much the app moves (S3-37). `subtle` until the preset carries it (S3-38); `prefers-reduced-motion:
 * reduce` forces `none` (motion.css for CSS, motionOff() in motion.tsx for script). */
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

const DIALOG = { closeButtonProps: { "aria-label": "Close" }, attributes: { header: { role: "presentation" } } };

export function createZmTheme({
  preset,
  accent,
  motion = DEFAULT_MOTION,
}: {
  preset: Preset;
  accent: Accent;
  motion?: MotionLevel;
}): MantineThemeOverride {
  const { gray, dark, radius, headingsFontWeight } = preset.overrides;
  return createTheme({
    other: { motion },
    // Mantine's own transitions stop for prefers-reduced-motion through motion.css (its `*` rule
    // zeroes every transition), not `respectReducedMotion`: that flag reads matchMedia in a hook
    // after the first render, which remounted the appearance menu mid-open in tests (S3-37)
    primaryColor: accent,
    primaryShade: { light: 6, dark: 8 },
    autoContrast: true,
    colors: { ...PALETTES, ...(gray && { gray }), ...(dark && { dark }) },
    fontFamily: "'Inter Variable', system-ui, sans-serif",
    fontFamilyMonospace: "'JetBrains Mono Variable', ui-monospace, monospace",
    headings: {
      fontFamily: "'Plus Jakarta Sans Variable', 'Inter Variable', system-ui, sans-serif",
      fontWeight: headingsFontWeight ?? "650",
    },
    radius: { md: radius ?? "10px" },
    defaultRadius: "md",
    cursorType: "pointer",
    components: {
      Table: { defaultProps: { verticalSpacing: "xs", highlightOnHover: true } },
      Badge: { defaultProps: { radius: "sm" } },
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

/** Mantine's CSS variables, with the text it draws too faint for WCAG AA 4.5:1 made darker (design
 * QA, S2-19): `dimmed` (descriptions, captions, field labels, secondary lines) sits halfway between
 * the neutrals' shades 6 and 7 in light, and 70% of the way from dark's 2 to 1 in dark: ≥ 4.5:1 on
 * every page, panel and hovered-row background of both presets (theme.test.ts); the warning tone's text on its light fill is orange 9 taken 30% toward
 * the darkest neutral (5.5:1). Taken from the preset's own palettes, so a preset keeps its hue. */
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
    },
    dark: { ...base.dark, "--mantine-color-dimmed": mixHex(at(dark, 2), at(dark, 1), 0.7) },
  };
};

/** Mantine's CSS variables for a preset × accent × scheme, as ZmProvider would set them on :root.
 * Scoped to an element, they draw Mantine components in that look (PresetPicker's live previews). */
export function presetCssVariables(preset: Preset, accent: Accent, scheme: "light" | "dark"): Record<string, string> {
  const { variables, light, dark } = zmCssVariablesResolver(mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent })));
  return { ...variables, ...(scheme === "light" ? light : dark) };
}
