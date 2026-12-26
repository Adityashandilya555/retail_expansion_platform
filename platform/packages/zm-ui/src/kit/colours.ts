// The kit's colours, worked out from the look: nobody picks one by hand. A part sits on one of two grounds, `light` (a
// panel of the look) or `bold` (a band in its strong colour), and reads on both in every look, accent and scheme
// (colours.test.ts). One meaning per colour: the accent acts (buttons), the strong colour is what is chosen (chips,
// tabs), the second colour does both on a band.
import type { MantineTheme } from "@mantine/core";
import { contrastRatio, inkOn, kpiToneColors, lookPair, mixHex, readable, type Accent } from "../theme";

export const KIT_GROUNDS = ["light", "bold"] as const;
export type KitGround = (typeof KIT_GROUNDS)[number];

export type KitColors = Record<
  // the ground, from one side to the other, its words and its hairline
  | "from" | "to" | "ink" | "quiet" | "line"
  // a resting chip, tab or quiet button; what is chosen; the main action
  | "chip" | "chip-ink" | "on" | "on-ink" | "act" | "act-ink"
  // what a drawing is about (3:1), a pattern's dots and lines, and the strongest a wide part of a pattern gets: words read on it
  | "mark" | "dot" | "wash"
  // the search field, the same shape on both grounds
  | "field" | "field-ink" | "field-quiet" | "field-line"
  // glass over a photo, top and bottom (solid colours; kit.css makes them see-through)
  | "glass" | "glass-end",
  string
>;

/** `colour` moved toward `goal`, just far enough to reach `ratio` on `ground`. */
function toward(colour: string, goal: string, ground: string, ratio: number): string {
  for (let t = 0; t < 1; t += 0.03) {
    const c = mixHex(colour, goal, t);
    if (contrastRatio(c, ground) >= ratio) return c;
  }
  return mixHex(goal, goal, 0);
}

/** `dot` on `ground`, as strong as `most` and as `ink` allows. Anything between the two reads too, so overlapping layers do. */
function washOf(ground: string, dot: string, ink: string, most: number): string {
  for (let t = most; t > 0; t -= 0.02) {
    const c = mixHex(ground, dot, t);
    if (contrastRatio(ink, c) >= 4.6) return c;
  }
  return mixHex(ground, ground, 0);
}

export function kitColors(theme: MantineTheme, scheme: "light" | "dark", ground: KitGround): KitColors {
  const light = scheme === "light";
  const [strong, second] = lookPair(theme);
  const [white, black] = [mixHex(theme.white, theme.white, 0), mixHex(theme.black, theme.black, 0)];
  const ramp = theme.colors[theme.primaryColor];
  const accent = ramp?.[6] ?? strong;
  const panel = kpiToneColors(theme, scheme, "plain", theme.primaryColor as Accent);
  const deep = mixHex(strong, black, 0.35);
  /** Words on a filled part: white, or the look's own dark. */
  const wordsOn = (c: string) => (contrastRatio(white, c) >= contrastRatio(deep, c) ? white : toward(deep, black, c, 6));
  const quietOn = (ink: string, bg: string) => toward(mixHex(ink, bg, 0.34), ink, bg, 5);

  const field = light ? white : mixHex(panel.bg, white, 0.06);
  const fieldInk = panel.ink;
  const box = { field, "field-ink": fieldInk, "field-quiet": quietOn(fieldInk, field) };

  if (ground === "light") {
    const chip = mixHex(panel.bg, light ? accent : white, light ? 0.1 : 0.09);
    const on = light ? toward(strong, black, white, 7) : readable(second, panel.bg, 5);
    const act = ramp?.[light ? 6 : 8] ?? accent; // Mantine's own filled button, so old and new agree
    return {
      from: panel.bg,
      to: panel.bg,
      ink: panel.ink,
      quiet: quietOn(panel.ink, chip),
      line: panel.edge,
      chip,
      "chip-ink": panel.ink,
      on,
      "on-ink": wordsOn(on),
      act,
      "act-ink": inkOn(act),
      mark: panel.mark,
      dot: light ? accent : second,
      wash: washOf(panel.bg, light ? accent : second, panel.ink, 0.36),
      ...box,
      "field-line": mixHex(field, light ? strong : white, 0.24),
      glass: mixHex(panel.bg, accent, light ? 0.05 : 0.08),
      "glass-end": mixHex(panel.bg, accent, light ? 0.13 : 0.16),
    };
  }
  const from = toward(light ? strong : mixHex(strong, black, 0.3), black, white, 9);
  const to = toward(mixHex(strong, accent, light ? 0.6 : 0.42), black, white, 6.4);
  const on = readable(second, to, 3.4);
  return {
    from,
    to,
    ink: white,
    quiet: toward(mixHex(white, from, 0.18), white, to, 5),
    line: mixHex(to, white, 0.22),
    chip: toward(mixHex(to, white, 0.14), to, white, 4.8),
    "chip-ink": white,
    on,
    "on-ink": wordsOn(on),
    act: on,
    "act-ink": wordsOn(on),
    mark: on,
    dot: second,
    // light, with a touch of the second colour: the colour itself turns muddy where the two are opposites (yellow on blue)
    wash: washOf(to, mixHex(second, white, 0.72), white, 0.6),
    ...box,
    "field-line": light ? white : mixHex(field, white, 0.2),
    glass: mixHex(from, to, 0.45),
    "glass-end": from,
  };
}

/** The same as `--zk-*` variables for both schemes at once: the browser picks by the element's `color-scheme`. */
export function kitVariables(theme: MantineTheme, ground: KitGround): Record<string, string> {
  const [light, dark] = [kitColors(theme, "light", ground), kitColors(theme, "dark", ground)];
  return Object.fromEntries((Object.keys(light) as (keyof KitColors)[]).map((k) => [`--zk-${k}`, `light-dark(${light[k]}, ${dark[k]})`]));
}
