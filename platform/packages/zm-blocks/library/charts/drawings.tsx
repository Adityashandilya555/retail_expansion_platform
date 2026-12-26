// The chart drawings: columns that touch, a line, rows that touch, and India in dots. Drawn at their real width in plain
// SVG and HTML, so nothing is loaded for them. Every one is read by pointer, touch and arrow keys alike (`usePick`), and
// its figures are also a table for assistive tech (Chart.tsx).
import { clamp, r1, smooth, useWidth } from "../../kpis/drawings/shared";
import { useId, useLayoutEffect, useState, type CSSProperties, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import type { ChartFill, ChartSettings } from "../settings";
import { barFill } from "./colours";
import { nameOf, num, percent, sayer, type ChartData, type ChartPoint } from "./data";
import INDIA from "./india.json";

type Props = { data: ChartData; settings: ChartSettings };
type Fact = [name: string, value: string];

/** The item a key moves to from item `at` of `n`; undefined for any other key. */
const moved = (key: string, along: "x" | "y", at: number, n: number) => {
  const step = { ArrowRight: 1, ArrowDown: along === "y" ? 1 : -1, ArrowLeft: -1, ArrowUp: along === "y" ? -1 : 1 }[key];
  const to = key === "Home" ? 0 : key === "End" ? n - 1 : step === undefined ? undefined : at + step;
  return to === undefined ? undefined : clamp(to, 0, Math.max(0, n - 1));
};

/** Which item is looked at: by pointer, touch or arrow keys. `along`: which way the items run. */
function usePick(points: ChartPoint[], start: number, along: "x" | "y", text: (p: ChartPoint) => string, label: string) {
  const [key, setKey] = useState<string | null>(null);
  const [reading, setReading] = useState(false);
  const found = points.findIndex((p) => p.key === key);
  const pick = found >= 0 ? found : clamp(start, 0, Math.max(0, points.length - 1));
  const go = (i: number) => {
    setKey(points[clamp(i, 0, points.length - 1)]?.key ?? null);
    setReading(true);
  };
  /** Back to what the headline is about. */
  const rest = () => {
    setKey(null);
    setReading(false);
  };
  const now = points[pick];
  const reader = {
    role: "slider",
    tabIndex: 0,
    "aria-label": `${label}: look at each with the arrow keys`,
    "aria-orientation": along === "x" ? ("horizontal" as const) : ("vertical" as const),
    "aria-valuemin": 1,
    "aria-valuemax": Math.max(1, points.length),
    "aria-valuenow": pick + 1,
    "aria-valuetext": now ? text(now) : undefined,
    onKeyDown: (e: KeyboardEvent) => {
      const to = moved(e.key, along, pick, points.length);
      if (to === undefined) return;
      e.preventDefault();
      go(to);
    },
  };
  return { pick, go, rest, reading, now, reader };
}

function Note({ title, facts, left, bottom, width }: { title: string; facts: Fact[]; left: number; bottom: number; width: number }) {
  return (
    <span className="zl-glass zl-note" style={{ width, transform: `translate(${r1(left)}px, ${r1(-bottom)}px)` }} aria-hidden>
      <strong>{title}</strong>
      {facts.map(([n, v]) => (
        <span key={n}>
          {n}
          <b>{v}</b>
        </span>
      ))}
    </span>
  );
}

const roof = (x: number, y: number, w: number, h: number, r: number) => {
  const c = clamp(r, 0, Math.min(w / 2, h));
  return `M${r1(x)} ${r1(y + h)}V${r1(y + c)}Q${r1(x)} ${r1(y)} ${r1(x + c)} ${r1(y)}H${r1(x + w - c)}Q${r1(x + w)} ${r1(y)} ${r1(x + w)} ${r1(y + c)}V${r1(y + h)}Z`;
};
const NOTE = 164;
/** Columns this wide spare the room for a note when nobody is reading; narrower ones would be hidden by it (a last
 * step is low, so there it needs a column of its own width). */
const ROOMY = 80;
/** Names under columns: every how many there is room for one, and where one stands so the edge never cuts it. */
function names(points: ChartPoint[], band: number, width: number) {
  const half = (p: ChartPoint) => p.label.length * 3.6 + 5;
  return { every: Math.ceil((2 * Math.max(0, ...points.map(half))) / band), at: (p: ChartPoint, x: number) => clamp(x, half(p), Math.max(half(p), width - half(p))) };
}

/** Which callouts show: the picked one's, then the others where neither its words nor each other's are in the way. */
function callouts(texts: (string | undefined)[], at: (i: number) => number, width: number, pick: number, apart: number): { seen: Set<number>; end: (i: number) => boolean } {
  const wide = (i: number) => (texts[i]?.length ?? 0) * (i === pick ? 9.2 : 7.4) + 14;
  const end = (i: number) => at(i) + wide(i) > width;
  const span = (i: number): [number, number] => (end(i) ? [at(i) - wide(i), at(i)] : [at(i), at(i) + wide(i)]);
  const seen = new Set<number>(texts[pick] ? [pick] : []);
  // from the picked one outward by even steps, so they stay evenly spaced
  const step = Math.max(1, Math.ceil(apart / Math.max(1, at(1) - at(0))));
  for (let i = pick % step; i < texts.length; i += step) {
    const [a, b] = span(i);
    if (texts[i] && [...seen].every((j) => b < span(j)[0] || a > span(j)[1])) seen.add(i);
  }
  return { seen, end };
}
/** Where the note sits: over the picked item, inside the plot. */
const noteLeft = (centre: number, width: number, w: number) => clamp(centre - w / 2, 10, Math.max(10, width - w - 10));

/** `skyline`: a value per month over a paler plan. `steps`: each step over the one before it, with the share that went on. */
export function Columns({ data: { points }, settings }: Props) {
  const steps = settings.design === "steps";
  const fill = settings.fill ?? "solid";
  const { ref, width } = useWidth(640);
  const fade = useId();
  const say = sayer(settings);
  const ghostOf = (p: ChartPoint, i: number) => (steps ? num(points[i - 1]?.value ?? p.value) : num(p.plan));
  const best = points.reduce((b, p, i) => (num(p.value) > num(points[b]?.value) ? i : b), 0);
  const last = points.findLastIndex((p) => p.value !== null);
  const words = (p: ChartPoint) => factsOf(p).map(([n, v]) => `${n} ${v}`).join(", ");
  const factsOf = (p: ChartPoint): Fact[] => {
    const i = points.indexOf(p);
    if (steps) return i > 0 ? [["Reached", say(p.value)], ["Went on", `${percent(num(p.value), ghostOf(p, i))}%`]] : [["Started", say(p.value)]];
    const gap = num(p.value) - num(p.plan);
    return [
      [settings.value_label ?? "Value", say(p.value)],
      ...(p.plan != null && p.value !== null ? ([[settings.plan_label ?? "Plan", say(p.plan)], ["Result", gap === 0 ? "On plan" : `${say(Math.abs(gap))} ${gap > 0 ? "over" : "under"}`]] as Fact[]) : []),
    ];
  };
  const { pick, go, rest, reading, now, reader } = usePick(points, steps ? last : Math.max(best, 0), "x", (p) => `${nameOf(p)}: ${words(p)}`, settings.title);
  const n = Math.max(1, points.length);
  const H = 300;
  const band = width / n;
  const top = Math.max(1, ...points.flatMap((p, i) => [num(p.value), ghostOf(p, i)])) * 1.3;
  const high = (v: number) => (Math.max(0, v) / top) * H;
  // names stand inside the bars when every bar has the height for one; else in a row under them
  const inside = points.every((p) => high(num(p.value)) > (steps ? 74 : 34));
  const { every, at: stand } = names(points, band, width);
  const share = (p: ChartPoint, i: number) => (ghostOf(p, i) > 0 && p.value !== null && !(steps && i === 0) ? `${percent(num(p.value), ghostOf(p, i))}%` : undefined);
  const said = points.map((p, i) => share(p, i));
  const { seen, end } = callouts(said, (i) => i * band, width, pick, 64);
  const facts = now ? factsOf(now) : [];
  const noteH = 34 + facts.length * 21;
  const barH = high(num(now?.value));
  const w = Math.min(NOTE, width - 20);
  const radius = Math.min(16, band * 0.3);
  // over the bar's body where it is tall enough to spare it, else just above the bar, below the callouts
  const bottom = barH > noteH + (steps ? 92 : 56) ? (inside ? 40 : 14) : Math.min(barH + 12, H - noteH - 34);
  return (
    <span ref={ref} className="zl-plot" {...reader} onPointerLeave={rest} onBlur={rest} onPointerMove={(e: PointerEvent) => go(Math.floor((e.clientX - e.currentTarget.getBoundingClientRect().left) / band))} onPointerDown={(e: PointerEvent) => go(Math.floor((e.clientX - e.currentTarget.getBoundingClientRect().left) / band))}>
      <svg width={width} height={H} viewBox={`0 0 ${width} ${H}`} aria-hidden>
        <defs>
          <linearGradient id={fade} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="var(--k-mark)" />
            <stop offset="1" stopColor="var(--k-deep)" />
          </linearGradient>
        </defs>
        {points.map((p, i) => {
          const x = i * band;
          return (
            <g key={p.key} className="zl-call" data-on={i === pick || undefined} opacity={seen.has(i) ? 1 : 0}>
              <path d={`M${r1(x + 0.5)} 2V${r1(H - Math.max(high(num(p.value)), high(ghostOf(p, i))) + radius)}`} />
              <text x={r1(x + (end(i) ? -8 : 9))} y={16} textAnchor={end(i) ? "end" : "start"}>
                {said[i]}
              </text>
            </g>
          );
        })}
        {points.map((p, i) => ghostOf(p, i) > 0 && <path key={p.key} d={roof(i * band, H - high(ghostOf(p, i)), band + 0.5, high(ghostOf(p, i)), radius)} fill="var(--k-ghost)" />)}
        {points.map((p, i) => {
          const h = high(num(p.value));
          const strong = i === pick;
          const ghost = ghostOf(p, i);
          const ink = fill === "focus" && !strong ? "var(--k-ink)" : "var(--k-on)";
          return (
            <g key={p.key} className="zl-rise" style={{ "--i": Math.min(i, 12) } as CSSProperties}>
              {h > 0 && <path d={roof(i * band, H - h, band + 0.5, h, radius)} fill={fill === "fade" ? `url(#${fade})` : barFill(fill, i, n, strong)} />}
              {num(p.value) > ghost && ghost > 0 && <path className="zl-plan" d={`M${r1(i * band + 6)} ${r1(H - high(ghost))}H${r1((i + 1) * band - 6)}`} />}
              {steps && inside && (
                <text className="zl-count" x={r1((i + 0.5) * band)} y={r1(H - h + 30)} textAnchor="middle" fill={ink}>
                  {say(p.value)}
                </text>
              )}
              {inside && i % every === (n - 1) % every && (
                <text className="zl-tick" x={r1(stand(p, (i + 0.5) * band))} y={H - 14} textAnchor="middle" fill={ink}>
                  {p.label}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      {!inside && (
        <span className="zl-axis" aria-hidden>
          {points.map((p, i) => (
            <span key={p.key} style={{ width: band }}>
              {i % every === (n - 1) % every && p.label}
            </span>
          ))}
        </span>
      )}
      {now && now.value !== null && (reading || band >= (steps ? NOTE : ROOMY)) && <Note title={nameOf(now)} facts={facts} width={w} left={noteLeft(band * (pick + 0.5), width, w)} bottom={bottom + (inside ? 0 : 26)} />}
    </span>
  );
}

/** `line`: one line in front, thinner ones beside it. */
export function Line({ data: { points, beside = [] }, settings }: Props) {
  const { ref, width } = useWidth(640);
  const paint = useId();
  const say = sayer(settings);
  const last = points.findLastIndex((p) => p.value !== null);
  const main = settings.value_label ?? "Value";
  const factsAt = (i: number): Fact[] => [[main, say(points[i]?.value)], ...beside.map((b): Fact => [b.label, say(b.values[i])])];
  const { pick, go, rest, reading, now, reader } = usePick(points, last, "x", (p) => `${nameOf(p)}: ${factsAt(points.indexOf(p)).map(([n, v]) => `${n} ${v}`).join(", ")}`, settings.title);
  const n = Math.max(1, points.length);
  const H = 300;
  const FOOT = 34;
  const top = Math.max(1, ...points.map((p) => num(p.value)), ...beside.flatMap((b) => b.values.map(num))) * 1.34;
  const x = (i: number) => ((i + 0.5) * width) / n;
  const y = (v: number) => H - FOOT - (Math.max(0, v) / top) * (H - FOOT);
  const trace = (values: (number | null)[]) => {
    const seen = values.flatMap((v, i) => (v === null ? [] : [[x(i), y(v)] as [number, number]]));
    const [a, b] = [seen[0], seen.at(-1)];
    // the line runs on to both edges, level; one known value is a level line through it
    return a && b ? { d: `M0 ${r1(a[1])}L${smooth(seen).slice(1) || `${r1(a[0])} ${r1(a[1])}`}L${r1(width)} ${r1(b[1])}`, end: b } : undefined;
  };
  const front = trace(points.map((p) => p.value));
  const band = width / n;
  const { every, at: stand } = names(points, band, width);
  const blend = settings.fill === "blend";
  const { seen, end } = callouts(points.map((p) => (p.value === null ? undefined : say(p.value))), x, width, pick, Math.max(80, band * 3));
  const w = Math.min(NOTE, width - 20);
  return (
    <span ref={ref} className="zl-plot" {...reader} onPointerLeave={rest} onBlur={rest} onPointerMove={(e: PointerEvent) => go(Math.floor((e.clientX - e.currentTarget.getBoundingClientRect().left) / band))} onPointerDown={(e: PointerEvent) => go(Math.floor((e.clientX - e.currentTarget.getBoundingClientRect().left) / band))}>
      <svg width={width} height={H} viewBox={`0 0 ${width} ${H}`} aria-hidden>
        <defs>
          <linearGradient id={`${paint}a`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="var(--k-mark)" stopOpacity="0.2" />
            <stop offset="1" stopColor="var(--k-mark)" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={`${paint}b`} gradientUnits="userSpaceOnUse" x1="0" y1="0" x2={width} y2="0">
            <stop offset="0" stopColor="var(--k-mark)" />
            <stop offset="1" stopColor="var(--k-second)" />
          </linearGradient>
        </defs>
        {front && settings.fill !== "focus" && <path className="zm-enter" d={`${front.d}V${H}H0Z`} fill={`url(#${paint}a)`} />}
        {beside.map((b) => {
          const t = trace(b.values);
          const start = b.values.find((v) => v !== null);
          return (
            t && (
              <g key={b.key}>
                <path d={t.d} className="zl-thin" />
                <text className="zl-tick" x={10} y={r1(y(num(start)) - 8)} fill="var(--k-dim)">
                  {b.label}
                </text>
              </g>
            )
          );
        })}
        {front && <path d={front.d} pathLength={1} className="zl-front" stroke={blend ? `url(#${paint}b)` : "var(--k-mark)"} />}
        {points.map((p, i) => {
          const on = i === pick;
          return (
            <g key={p.key}>
              <g className="zl-call" data-on={on || undefined} opacity={seen.has(i) ? 1 : 0}>
                <path d={`M${r1(x(i))} 2V${r1(y(num(p.value)))}`} />
                <text x={r1(x(i) + (end(i) ? -8 : 9))} y={16} textAnchor={end(i) ? "end" : "start"}>
                  {say(p.value)}
                </text>
                {on && <circle cx={r1(x(i))} cy={r1(y(num(p.value)))} r={5} fill="var(--k-bg)" stroke="var(--k-mark)" strokeWidth={2.5} />}
              </g>
              {i % every === (n - 1) % every && (
                <text className="zl-tick" x={r1(stand(p, x(i)))} y={H - 12} textAnchor="middle" fill="var(--k-dim)">
                  {p.label}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      {now && now.value !== null && beside.length > 0 && (reading || band >= ROOMY) && <Note title={nameOf(now)} facts={factsAt(pick)} width={w} left={noteLeft(x(pick), width, w)} bottom={FOOT + 8} />}
    </span>
  );
}

const letters = (s: string) => s.length * 8.4;
/** Rows that touch, widest first or in their own order. `inside`: names on the bars (`ranked`), else in a column with the
 * plan behind each bar (`terrace`). `picked` and `onPick` tie it to a map. */
export function Rows({ points, settings, fill = "solid", inside = false, tall = true, picked, onPick, label }: { points: ChartPoint[]; settings: ChartSettings; fill?: ChartFill; inside?: boolean; tall?: boolean; picked?: string; onPick?: (key: string) => void; label: string }) {
  const { ref, width } = useWidth(480);
  const say = sayer(settings);
  const column = inside ? 0 : Math.min(148, width * 0.42, Math.max(0, ...points.map((p) => letters(p.label))) + 14);
  const end = 74;
  const top = Math.max(1, ...points.flatMap((p) => [num(p.value), num(p.plan)]));
  const room = Math.max(40, width - column - end);
  const wide = (v: number | null | undefined) => (Math.max(0, num(v)) / top) * room;
  const text = (p: ChartPoint) => (p.plan ? `${say(p.value)} of ${say(p.plan)}` : say(p.value));
  const { pick, go, reader } = usePick(points, 0, "y", (p) => `${nameOf(p)}: ${text(p)}`, label);
  const chosen = picked === undefined ? pick : points.findIndex((p) => p.key === picked);
  const choose = (i: number) => {
    go(i);
    const p = points[i];
    if (p) onPick?.(p.key);
  };
  const onKeyDown = (e: KeyboardEvent) => {
    const to = moved(e.key, "y", chosen, points.length);
    if (to === undefined) return;
    e.preventDefault();
    choose(to);
  };
  // moving, not entering: when the keys scroll the list under a resting pointer, the row that arrives there isn't chosen
  const point = (e: PointerEvent) => {
    const i = [...e.currentTarget.children].findIndex((row) => row.contains(e.target as Node));
    if (i >= 0 && i !== chosen) choose(i);
  };
  // a list longer than its box (a map's) keeps the chosen row in view, moving only itself, never the page
  useLayoutEffect(() => {
    const box = ref.current;
    const row = box?.children[chosen];
    if (!box || !row || box.scrollHeight <= box.clientHeight) return;
    const [b, r] = [box.getBoundingClientRect(), row.getBoundingClientRect()];
    if (r.top < b.top) box.scrollTop -= b.top - r.top;
    else if (r.bottom > b.bottom) box.scrollTop += r.bottom - b.bottom;
  }, [ref, chosen]);
  return (
    <span ref={ref} className="zl-terrace" data-tall={tall || undefined} {...reader} onKeyDown={onKeyDown} onPointerMove={point} onPointerDown={point} aria-valuenow={chosen + 1} aria-valuetext={points[chosen] && `${nameOf(points[chosen])}: ${text(points[chosen])}`}>
      {points.map((p, i) => {
        const over = p.plan != null && num(p.value) > num(p.plan);
        const strong = inside ? i === chosen : fill === "focus" ? over : true;
        const bar = wide(p.value);
        const fits = inside && letters(p.label) + 26 < bar;
        return (
          <span key={p.key} className="zl-shelf" data-on={(inside && i === chosen) || undefined} aria-hidden>
            {!inside && (
              <span className="zl-shelf-name" style={{ width: column }} title={nameOf(p)}>
                {p.label}
              </span>
            )}
            <span className="zl-shelf-bars" style={{ width: Math.max(bar, wide(p.plan)) }}>
              {p.plan != null && <i className="zl-shelf-plan" style={{ width: wide(p.plan) }} />}
              <i className="zl-shelf-bar" style={{ width: bar, background: fill === "fade" ? "linear-gradient(to right, var(--k-deep), var(--k-mark))" : inside && !strong && fill !== "blend" ? "var(--k-rest)" : barFill(fill, i, points.length, strong) }} />
              {over && <i className="zl-shelf-line" style={{ left: wide(p.plan) }} />}
              {fits && (
                <span className="zl-shelf-in" style={{ color: strong || fill === "blend" || fill === "fade" ? "var(--k-on)" : "var(--k-ink)" }}>
                  {p.label}
                </span>
              )}
            </span>
            <span className="zl-shelf-end">
              {inside && !fits && <span>{p.label}</span>}
              <b>
                {over && <span className="zl-over">▲</span>}
                {p.plan != null ? `${percent(num(p.value), num(p.plan))}%` : say(p.value)}
              </b>
            </span>
          </span>
        );
      })}
    </span>
  );
}

const DOTS = INDIA.rows.flatMap((runs, row) => {
  const dots: [number, number][] = [];
  for (let i = 0; i + 1 < runs.length; i += 2)
    for (let c = runs[i] ?? 0; c <= (runs[i + 1] ?? -1); c++) dots.push([r1(INDIA.x0 + (c + (row % 2 ? 0.5 : 0)) * INDIA.step), r1(INDIA.y0 + row * INDIA.rise)]);
  return dots;
});
const DOT_PATH = DOTS.map(([x, y]) => `M${x} ${y}h0`).join("");
const PLACES = new Map(Object.entries(INDIA.places as unknown as Record<string, [number, number]>).map(([name, at]) => [name.toLowerCase(), at]));
/** Where a city is on the map; undefined for one it doesn't know (it stays in the list). */
export const placeOf = (city: string) => PLACES.get(city.toLowerCase());

export function India({ points, picked, onPick, nameOfCity }: { points: ChartPoint[]; picked: string; onPick: (key: string) => void; nameOfCity: (p: ChartPoint) => string }): ReactNode {
  const top = Math.max(1, ...points.map((p) => num(p.value)));
  // the largest first, so a small city beside it stays on top
  const known = points.flatMap((p) => {
    const at = placeOf(nameOfCity(p));
    return at ? [{ p, at, r: 0.7 + Math.sqrt(num(p.value) / top) * 1.05 }] : [];
  });
  return (
    <svg className="zl-india" viewBox="0 2 64 64" aria-hidden>
      <path d={DOT_PATH} className="zl-india-dots" />
      {known.map(({ p, at: [x, y], r }) => {
        const on = p.key === picked;
        return (
          <g key={p.key} data-on={on || undefined} onPointerEnter={() => onPick(p.key)} onPointerDown={() => onPick(p.key)}>
            <circle cx={x} cy={y} r={2.6} fill="transparent" />
            <circle cx={x} cy={y} r={r * 2.3} className="zl-india-halo" />
            <circle cx={x} cy={y} r={r} className="zl-india-city" />
          </g>
        );
      })}
    </svg>
  );
}
