import { formatNum } from "@zm/ui";
import type { ChartSettings } from "../settings";

/** One column, row or point. `GET /app/kpis`' groups fit as they are; `plan` is what it is held against. */
export type ChartPoint = { key: string; label: string; /** In full, where there is room: "December". */ long?: string; value: number | null; plan?: number | null };
export type ChartData = {
  points: ChartPoint[];
  /** `line` only: thinner lines beside the main one, a figure per point. */
  beside?: { key: string; label: string; values: (number | null)[] }[];
};
/** The key of the bar that sums the small ones, which never leads. No group can have it: Postgres stores no NUL. */
export const REST = "\0rest";
/** A change in words, as on a KPI card. */
export type ChartDelta = { text: string; up: boolean | null; good: boolean | null };

export const nameOf = (p: ChartPoint) => p.long ?? p.label;
export const num = (n: number | null | undefined) => n ?? 0;
export const sum = (points: ChartPoint[], of: "value" | "plan" = "value") => points.reduce((n, p) => n + num(p[of]), 0);
export const percent = (part: number, whole: number) => (whole ? Math.round((part / whole) * 100) : 0);

type Say = Pick<ChartSettings, "format" | "unit" | "better" | "plan_label">;
export const sayer = ({ format, unit }: Say) => (n: number | null | undefined) => `${formatNum(n, format)}${unit && n != null ? ` ${n === 1 ? unit.replace(/(\w{2})s$/, "$1") : unit}` : ""}`;
const good = (up: boolean, better: Say["better"]) => (better ? (better === "more") === up : null);

export type Headline = { value: number | null; unit?: string; delta?: ChartDelta; /** One sentence worked out from the figures, so it is never out of date. */ note?: string };

/** The figure a chart opens with, how it stands, and one sentence. */
export function headline(design: ChartSettings["design"], { points }: ChartData, settings: Say): Headline {
  const say = sayer(settings);
  const seen = points.filter((p) => p.value !== null);
  const [first, last] = [seen[0], seen.at(-1)];
  if (!first || !last) return { value: null };
  const top = seen.reduce((a, b) => (num(b.value) > num(a.value) ? b : a), first);
  const planned = points.some((p) => p.plan != null);
  const plan = (settings.plan_label ?? "plan").toLowerCase();
  if (design === "steps") {
    const kept = seen.slice(1).map((p, i) => ({ p, before: seen[i] as ChartPoint, share: percent(num(p.value), num(seen[i]?.value)) }));
    const least = kept.reduce<(typeof kept)[number] | undefined>((a, b) => (!a || b.share < a.share ? b : a), undefined);
    return { value: percent(num(last.value), num(first.value)), unit: "%", note: least && `The fewest go on from ${nameOf(least.before)} to ${nameOf(least.p)}: ${least.share}%.` };
  }
  if (design === "line") {
    const change = num(last.value) - num(first.value);
    const lowest = seen.every((p) => num(p.value) >= num(last.value));
    const highest = seen.every((p) => num(p.value) <= num(last.value));
    return {
      value: last.value,
      unit: settings.unit,
      ...(change !== 0 && { delta: { text: `${say(Math.abs(change))} since ${nameOf(first)}`, up: change > 0, good: good(change > 0, settings.better) } }),
      note: seen.length < 2 ? undefined : lowest ? `${nameOf(last)} is the lowest so far.` : highest ? `${nameOf(last)} is the highest so far.` : `The highest was ${nameOf(top)}, at ${say(top.value)}.`,
    };
  }
  const total = sum(points);
  const gap = total - sum(points, "plan");
  const delta = planned ? { text: gap === 0 ? `On ${plan}` : `${say(Math.abs(gap))} ${gap > 0 ? "over" : "under"} ${plan}`, up: gap === 0 ? null : gap > 0, good: gap === 0 ? null : good(gap > 0, settings.better) } : undefined;
  const base = { value: total, unit: settings.unit, ...(delta && { delta }) };
  if (design === "terrace") {
    const over = points.filter((p) => p.plan != null && num(p.value) > num(p.plan)).map(nameOf);
    const names = over.length > 1 ? `${over.slice(0, -1).join(", ")} and ${over.at(-1)}` : over[0];
    return { ...base, note: !planned ? undefined : over.length === 0 ? `Everything is within ${plan}.` : over.length > 3 ? `${over.length} of ${points.length} went over ${plan}.` : `${names} went over ${plan}.` };
  }
  if (design === "skyline") {
    const ahead = num(top.value) - num(top.plan);
    const how = top.plan == null ? "" : ahead === 0 ? `, exactly on ${plan}` : `, ${say(Math.abs(ahead))} ${ahead > 0 ? "over" : "under"} ${plan}`;
    return { ...base, note: `${nameOf(top)} was the highest at ${say(top.value)}${how}.` };
  }
  const [lead, next] = seen.filter((p) => p.key !== REST).sort((a, b) => num(b.value) - num(a.value));
  // level at the top: nobody leads
  return { ...base, note: lead && seen.length > 1 && num(lead.value) > num(next?.value) ? `${nameOf(lead)} leads with ${percent(num(lead.value), total)}% of all.` : undefined };
}
