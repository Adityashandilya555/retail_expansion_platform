// A chart's colours: its tone's (the same as a KPI card's in that tone), then one accent or a blend of two by name. Worked
// out so that words read on every bar, whichever colour was chosen (library.test.tsx: all looks, tones and blends).
import type { MantineTheme } from "@mantine/core";
import type { Accent, KpiTone } from "@zm/ui";
import { contrastRatio, inkOn, kpiToneColors, mixHex, readable, type KpiToneColors } from "@zm/ui/kit";
import { BLENDS, type ChartFill, type ChartSettings } from "../settings";

/** `on`: words on a bar. `second`: the far end of a blend. `fade`: the deep end of a fade. `rest`: a bar not picked. */
export type ChartColors = KpiToneColors & Record<"on" | "second" | "deep" | "rest" | "ghost", string>;
type Paint = Pick<ChartSettings, "accent" | "blend" | "fill">;

export function chartColors(theme: MantineTheme, scheme: "light" | "dark", tone: KpiTone, { accent, blend, fill }: Paint = {}): ChartColors {
  const pair = fill === "blend" ? BLENDS[blend ?? "lagoon"] : undefined;
  const own = pair?.[0] ?? accent;
  const base = kpiToneColors(theme, scheme, tone, own ?? (theme.primaryColor as Accent));
  const filled = tone === "solid" || tone === "deep";
  /** An accent as it is drawn on this tone: its light end on a filled card. */
  const drawn = (a: Accent) => {
    const ramp = theme.colors[a];
    return ramp?.[filled ? 3 : scheme === "light" ? 6 : 4] ?? base.mark;
  };
  const [first, last] = [own ? drawn(own) : base.mark, pair ? drawn(pair[1]) : own ? drawn(own) : base.mark].map((c) => readable(c, base.bg, 3)) as [string, string];
  const worst = (ink: string) => Math.min(contrastRatio(ink, first), contrastRatio(ink, last));
  const on = worst(base.bg) >= 4.6 ? base.bg : [base.ink, inkOn(first), inkOn(last)].reduce((a, b) => (worst(b) > worst(a) ? b : a), base.ink);
  const [mark, second] = [readable(first, on, 4.6), readable(last, on, 4.6)];
  const away = contrastRatio(on, mixHex(theme.black, theme.black, 0)) > contrastRatio(on, mixHex(theme.white, theme.white, 0)) ? theme.black : theme.white;
  // a bar at rest: a step toward the words' colour, smaller where they would drown in it, else a step away from it
  const step = (t: number) => mixHex(base.bg, base.ink, t);
  const rest = [filled ? 0.2 : 0.13, 0.1].map(step).find((c) => contrastRatio(base.ink, c) >= 4.6) ?? mixHex(base.bg, inkOn(base.ink), 0.22);
  return {
    ...base,
    mark,
    on,
    second,
    deep: mixHex(mark, mixHex(away, away, 0), 0.3),
    rest,
    ghost: mixHex(base.bg, mark, scheme === "light" && !filled ? 0.16 : 0.24),
  };
}
/** As `--k-*` variables for both schemes: a chart and a KPI card of one tone share every rule of kpis.css. */
export function chartVariables(theme: MantineTheme, tone: KpiTone, paint: Paint): Record<string, string> {
  const [light, dark] = [chartColors(theme, "light", tone, paint), chartColors(theme, "dark", tone, paint)];
  return Object.fromEntries((Object.keys(light) as (keyof ChartColors)[]).map((k) => [`--k-${k}`, `light-dark(${light[k]}, ${dark[k]})`]));
}
/** The fill of bar `i` of `n`. */
export const barFill = (fill: ChartFill, i: number, n: number, strong: boolean): string =>
  fill === "blend" ? `color-mix(in oklab, var(--k-mark), var(--k-second) ${Math.round((i / Math.max(1, n - 1)) * 100)}%)` : fill === "focus" && !strong ? "var(--k-rest)" : "var(--k-mark)";
