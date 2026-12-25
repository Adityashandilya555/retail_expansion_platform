// trend_chart's numbers (S3-40), counted in the browser from GET /app/cases: cases per month that
// reached the measure, and those planned to (a date start field ahead) in the months to come.
import type { CaseRow, KpiValue } from "../../src/cases";
import { dateFormat } from "@zm/ui";

export type Measure = { stage_done: string } | { started: true } | { kpi: string };
/** One month: `done` up to the current month, `planned` from it on (null where not drawn, or a KPI has no figure). */
export type TrendPoint = { month: string; done: number | null; planned: number | null };
/** `total`: null when a KPI has no figure in any month (an average of nothing). */
export type Trend = { points: TrendPoint[]; total: number | null; planned: number; today: string };

/** Months from `now`'s month to `at`'s: 0 this month, -1 last month, 1 next. */
const offset = (now: Date, at: Date) => (at.getFullYear() - now.getFullYear()) * 12 + at.getMonth() - now.getMonth();
// in the client's number format (@zm/ui locale.ts), read when drawn: the shell sets it after this module loads
// a month is named, not an instant: mid-month in UTC, so no timezone moves it into the next or last one
const monthLabel = (now: Date, k: number) =>
  dateFormat({ month: "short", year: "2-digit", timeZone: "UTC" }).format(new Date(Date.UTC(now.getFullYear(), now.getMonth() + k, 15)));

/** When the case reached the measure, or null if it hasn't. */
function reached(c: CaseRow, measure: Measure): Date | null {
  if ("started" in measure) return new Date(c.created_at);
  if ("stage_done" in measure) {
    const ended = c.stages.find((s) => s.key === measure.stage_done && s.state === "done")?.ended_at;
    return ended ? new Date(ended) : null;
  }
  return null;
}

/** A date field's value (YYYY-MM-DD, or a date-time) as a local date, else null. */
function dateOf(value: unknown): Date | null {
  if (typeof value !== "string") return null;
  const day = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  const at = day ? new Date(Number(day[1]), Number(day[2]) - 1, Number(day[3])) : new Date(value);
  return Number.isNaN(at.getTime()) ? null : at;
}

/** Cases per month over the last `months` (this one included) that reached the measure; with
 * `plannedField`, the cases that haven't yet whose date is today or later, per month up to
 * `months` ahead. Closed and withdrawn cases plan nothing. */
export function caseTrend(cases: CaseRow[], measure: Measure, plannedField: string | undefined, months: number, now: Date): Trend {
  const done = new Map<number, number>();
  const ahead = new Map<number, number>();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  for (const c of cases) {
    const at = reached(c, measure);
    if (at) {
      const k = offset(now, at);
      if (k > -months && k <= 0) done.set(k, (done.get(k) ?? 0) + 1);
      continue;
    }
    const due = plannedField && c.status === "open" ? dateOf(c.fields[plannedField]) : null;
    if (due && due >= today) {
      const k = offset(now, due);
      if (k <= months) ahead.set(k, (ahead.get(k) ?? 0) + 1);
    }
  }
  const last = Math.max(0, ...ahead.keys());
  const points: TrendPoint[] = [];
  for (let k = 1 - months; k <= last; k++) {
    points.push({ month: monthLabel(now, k), done: k <= 0 ? (done.get(k) ?? 0) : null, planned: plannedField && k >= 0 ? (ahead.get(k) ?? 0) : null });
  }
  const sum = (m: Map<number, number>) => [...m.values()].reduce((a, b) => a + b, 0);
  return { points, total: sum(done), planned: sum(ahead), today: monthLabel(now, 0) };
}

/** A KPI's monthly series (S3-41) over the last `months` up to now. */
export function kpiTrend(kpi: KpiValue | undefined, months: number, now: Date): Trend {
  const inRange = (k: number) => k <= 0 && k > -months;
  const series = (kpi?.series ?? []).filter((p) => inRange(offset(now, dateOf(p.period) ?? now)));
  const points = series.map((p) => ({
    month: monthLabel(now, offset(now, dateOf(p.period) ?? now)),
    done: p.value,
    planned: null,
  }));
  return {
    points,
    total: series.length && series.every((p) => p.value === null) ? null : series.reduce((a, p) => a + (p.value ?? 0), 0),
    planned: 0,
    today: monthLabel(now, 0),
  };
}
