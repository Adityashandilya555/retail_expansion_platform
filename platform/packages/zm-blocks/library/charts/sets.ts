// A colour of its own for every chart of a page. The colour is written into each chart's settings, so it stays with that
// chart when others come, go or move.
import { BLENDS, CHART_SETS, type Blend, type ChartSet, type ChartSettings } from "../settings";

/** The name of a chart's own colour: an accent or a blend. */
export const chartColour = ({ fill, accent, blend }: Pick<ChartSettings, "fill" | "accent" | "blend">) => (fill === "blend" ? (blend ?? "lagoon") : accent);
const isBlend = (name: string): name is Blend => name in BLENDS;

/** The charts, each without a colour of its own given the next one of the set that no other chart has. A page with more
 * charts than the set has colours starts over. `keep: false` gives every chart a new one, to change to another set. */
export function colourCharts<T extends ChartSettings>(charts: readonly T[], set: ChartSet, { keep = true } = {}): T[] {
  const taken = new Set(keep ? charts.map(chartColour) : []);
  const free = CHART_SETS[set].filter((name) => !taken.has(name));
  const from = free.length > 0 ? free : CHART_SETS[set];
  let next = 0;
  return charts.map((chart) => {
    if (keep && chartColour(chart)) return chart;
    const name = from[next++ % from.length] ?? CHART_SETS[set][0];
    const own = { ...chart };
    delete own.accent;
    delete own.blend;
    if (isBlend(name)) return { ...own, fill: "blend", blend: name };
    if (own.fill === "blend") delete own.fill;
    return { ...own, accent: name };
  });
}
