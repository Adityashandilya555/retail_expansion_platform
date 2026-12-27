// What every KPI drawing is given and the few sums they share. A drawing is a picture of its figures: how much of it
// is filled, how tall, how many. It holds no colour (the card's --k-* variables) and no clock (kpis.css).
import { useLayoutEffect, useRef, useState, type ComponentType, type CSSProperties } from "react";

/** A KPI's figures, as `GET /app/kpis` sends them, and the whole a value is part of. */
export type KpiData = {
  /** Null: there is none (an average of nothing). */
  value: number | null;
  /** The whole it is part of: 7 of 10 markets; a budget, a target in days. */
  of?: number | null;
  /** One point per month or week, oldest first. */
  series?: (number | null)[];
  /** The figure per department, stage, region or option. */
  groups?: { key: string; label: string; value: number | null }[];
  /** The group the card is about. */
  at?: string;
};
/** `spread`: filled marks are shared out over the drawing rather than filled from one end. `sign`: what follows a figure in it. */
export type DrawingOptions = { spread?: boolean; sign?: string };
export type DrawingProps = { data: KpiData; options?: DrawingOptions };
export type Drawing = ComponentType<DrawingProps>;

/** Inline `--d` (when it enters, ms), `--p` (its phase in a loop, s) and any other variable. */
export const vars = (v: Record<string, string | number>) => v as CSSProperties;
export const ms = (n: number) => `${Math.round(n)}ms`;
/** Coordinates to a tenth, so the markup stays short. */
export const r1 = (n: number) => Math.round(n * 10) / 10;

export const clamp = (n: number, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, n));
/** How much of the whole, 0 to 1; without a whole, all of it (a value) or nothing. */
export const share = ({ value, of }: KpiData) => (value === null ? 0 : of ? clamp(value / of) : value > 0 ? 1 : 0);

/** `value` of `of` as `filled` of `total` marks, one mark each while they fit in `max`; past that in proportion,
 * and never "none" or "all" when it isn't. */
export function marks(data: KpiData, max: number, min = 1): { filled: number; total: number } {
  const whole = Math.round(data.of ?? Math.max(data.value ?? 0, 0));
  const total = clamp(whole, min, max);
  const part = share(data);
  if (whole <= max && data.of) return { filled: clamp(Math.round(data.value ?? 0), 0, total), total };
  const filled = Math.round(part * total);
  return { filled: part > 0 && filled === 0 ? 1 : part < 1 && filled === total ? total - 1 : filled, total };
}

/** The points of a series that have a figure, scaled to 0 to 1 from the lowest to the highest. */
export function scaled(series: (number | null)[] | undefined): number[] {
  const n = (series ?? []).filter((v): v is number => v !== null);
  const [lo, hi] = [Math.min(...n), Math.max(...n)];
  return n.map((v) => (hi === lo ? 0.5 : (v - lo) / (hi - lo)));
}

/** A smooth curve through points that never overshoots them (monotone cubic: Fritsch and Carlson). */
export function smooth(p: [number, number][]): string {
  if (p.length < 2) return "";
  const slope = p.slice(1).map(([x, y], i) => (y - (p[i]?.[1] ?? y)) / (x - (p[i]?.[0] ?? 0) || 1));
  const tangent = p.map((_, i) => {
    const [a, b] = [slope[i - 1] ?? slope[i] ?? 0, slope[i] ?? slope[i - 1] ?? 0];
    return a * b <= 0 ? 0 : (2 * a * b) / (a + b);
  });
  return p.reduce((d, [x, y], i) => {
    const before = p[i - 1];
    if (!before) return `M${r1(x)} ${r1(y)}`;
    const h = (x - before[0]) / 3;
    return `${d}C${r1(before[0] + h)} ${r1(before[1] + h * (tangent[i - 1] ?? 0))} ${r1(x - h)} ${r1(y - h * (tangent[i] ?? 0))} ${r1(x)} ${r1(y)}`;
  }, "");
}

/** The same curve from its last point back to its first, to close an outline after an `L` or `V` to that last point. */
export const smoothBack = (p: [number, number][]) => smooth(p.map(([x, y]) => [-x, y] as [number, number]).reverse()).replace(/^M[^C]*/, "").replace(/C[^C]+/g, (c) =>
  `C${c.slice(1).split(" ").map((v, i) => (i % 2 ? v : String(r1(-Number(v))))).join(" ")}`);

/** The drawn width of a drawing that fills its card, so its strokes and dots are never stretched. */
export function useWidth(fallback = 300) {
  const ref = useRef<HTMLSpanElement>(null);
  const [width, setWidth] = useState(fallback);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const read = () => setWidth(el.clientWidth || fallback);
    read();
    const watch = new ResizeObserver(read);
    watch.observe(el);
    return () => watch.disconnect();
  }, [fallback]);
  return { ref, width };
}
