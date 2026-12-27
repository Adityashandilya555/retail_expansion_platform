// Drawings about amounts: a trend, columns, a run of ticks, stacks of coins, a budget's gauge, a funnel.
import { useId } from "react";
import { marks, ms, r1, scaled, share, smooth, smoothBack, useWidth, vars, type DrawingProps } from "./shared";

/** A series as a line over its area, the last point marked. */
function Line({ data, width, height, grid }: DrawingProps & { width: number; height: number; grid: boolean }) {
  const id = useId();
  const n = scaled(data.series);
  const [x0, x1, top, low] = grid ? [2, width - 8, 12, height - 12] : [1, width - 4, 7, height - 10];
  const p = n.map((v, i) => [x0 + (i / Math.max(n.length - 1, 1)) * (x1 - x0), low - v * (low - top)] as [number, number]);
  const d = smooth(p);
  const [ex, ey] = p.at(-1) ?? [x1, low];
  if (!d) return null;
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`}>
      <defs>
        <linearGradient id={id} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="var(--k-mark)" stopOpacity={0.42} />
          <stop offset="1" stopColor="var(--k-mark)" stopOpacity={grid ? 0.02 : 0.14} />
        </linearGradient>
      </defs>
      {grid &&
        [0, 1, 2, 3].map((i) => (
          <path key={i} d={`M${x0} ${r1(top + (i * (low + 6 - top)) / 3)}H${r1(x1)}`} className="k-line-faint" strokeWidth={1} strokeDasharray="2 5" />
        ))}
      <path d={`${d}V${height}H${x0}Z`} fill={`url(#${id})`} className="k-wipe" />
      <path d={d} className="k-line k-draw" strokeWidth={grid ? 2.2 : 2} strokeLinejoin="round" pathLength={1} />
      <circle r={grid ? 4 : 3.6} className="k-ship k-ride" strokeWidth={2.2} style={vars({ offsetPath: `path("${d}")` })} />
      <g className="k-pop" style={vars({ "--d": "900ms" })}>
        <circle cx={r1(ex)} cy={r1(ey)} r={7.5} className="k-halo k-breathe" />
        <circle cx={r1(ex)} cy={r1(ey)} r={4} className="k-mark" />
      </g>
    </svg>
  );
}
/** A trend beside its figure. */
export const Trail = ({ data }: DrawingProps) => <Line data={data} width={160} height={116} grid />;
/** A trend across the card's base. */
export function Slope({ data }: DrawingProps) {
  const { ref, width } = useWidth();
  return (
    <span ref={ref} className="k-wide">
      <Line data={data} width={width} height={64} grid={false} />
    </span>
  );
}

/** Columns, one per month or per group: the one the card is about (`at`, else the last) in full colour. */
export function Columns({ data }: DrawingProps) {
  const bars = data.groups?.length ? data.groups.map((g) => ({ key: g.key, v: g.value ?? 0 })) : (data.series ?? []).map((v, i) => ({ key: String(i), v: v ?? 0 }));
  const most = Math.max(...bars.map((b) => b.v), 1);
  const about = data.at ? bars.findIndex((b) => b.key === data.at) : bars.length - 1;
  return (
    <span className="k-wide k-columns">
      {bars.map(({ key, v }, i) => (
        <span key={key} className="k-grow" style={vars({ height: `${r1(Math.max(v / most, 0.04) * 100)}%`, "--d": ms(i * 45) })}>
          <span className={i === about ? "k-column k-about" : "k-column"} style={vars({ "--p": `${r1(i * 0.12)}s` })} />
        </span>
      ))}
    </span>
  );
}

/** Late among all: a tick each, the late ones in full colour, stirring in turn. */
export function Ticks({ data }: DrawingProps) {
  const { filled, total } = marks(data, 36, 8);
  return (
    <span className="k-wide k-ticks">
      {Array.from({ length: total }, (_, i) => (
        <span key={i} className="k-grow" style={vars({ "--d": ms(i * 16) })}>
          <span className={i < filled ? "k-tick k-about" : "k-tick"} style={vars({ "--p": `${r1(i * (i < filled ? 0.16 : 0.04) * 10) / 10}s` })} />
        </span>
      ))}
    </span>
  );
}

const COIN = { w: 31, ry: 5.2, h: 7.6, step: 13.2 };
/** Stacks of five: a coin (ticket, payment…) each, the counted ones solid; a lift runs up each stack in turn. */
export function Tokens({ data }: DrawingProps) {
  const { filled, total } = marks(data, 20, 4);
  const cols = Math.ceil(total / 5);
  const gap = 5;
  const x0 = 80 - (cols * COIN.w + (cols - 1) * gap) / 2;
  const { w, ry, h, step } = COIN;
  const rx = w / 2;
  const side = `M${-rx} 0V${h}A${rx} ${ry} 0 0 0 ${rx} ${h}V0`;
  return (
    <svg viewBox="0 0 160 116">
      <path d={`M${r1(x0 - 6)} 106.5H${r1(160 - x0 + 6)}`} className="k-line-faint k-draw" strokeWidth={1.4} pathLength={1} />
      {Array.from({ length: total }, (_, i) => {
        const [col, row] = [Math.floor(i / 5), i % 5];
        const on = i < filled;
        return (
          <g key={i} transform={`translate(${r1(x0 + rx + col * (w + gap))} ${r1(92 - row * step)})`}>
            <g className="k-drop" style={vars({ "--d": ms(col * 120 + row * 70) })}>
              <g className={on ? "k-lift" : undefined} style={vars({ "--p": `${r1(col * 0.5 + row * 0.12)}s` })}>
                <path d={side} className={on ? "k-coin-side" : "k-hollow"} transform={on ? undefined : "scale(0.965 1)"} strokeWidth={1.1} />
                <ellipse rx={on ? rx : rx * 0.965} ry={ry} className={on ? "k-coin" : "k-hollow"} strokeWidth={1.1} />
                {on && (row === 4 || i === filled - 1) && <ellipse rx={rx - 5} ry={ry - 1.9} className="k-coin-face" strokeWidth={0.9} />}
              </g>
            </g>
          </g>
        );
      })}
    </svg>
  );
}

const [DIAL_FROM, DIAL] = [-115, 230];
const onDial = (r: number, k: number) => {
  const a = ((DIAL_FROM + k * DIAL - 90) * Math.PI) / 180;
  return [r1(80 + r * Math.cos(a)), r1(68 + r * Math.sin(a))] as const;
};
const dialArc = (r: number, k: number) => {
  const [x, y] = onDial(r, 0);
  const [ex, ey] = onDial(r, k);
  return `M${x} ${y}A${r} ${r} 0 ${k * DIAL > 180 ? 1 : 0} 1 ${ex} ${ey}`;
};
/** Spent of a budget: the dial filled as far, its needle never quite still; past the whole, it stops at the end and
 * the dial turns to the late colour. */
export function Gauge({ data }: DrawingProps) {
  const part = share(data);
  const over = !!data.of && (data.value ?? 0) > data.of;
  return (
    <svg viewBox="0 0 160 116" className={over ? "k-over" : undefined}>
      <path d={dialArc(50, 1)} className="k-line-faint" strokeWidth={9} />
      {part > 0 && <path d={dialArc(50, part)} className="k-line k-draw" strokeWidth={9} pathLength={1} />}
      {part > 0 && <path d={dialArc(50, part)} className="k-shine" strokeWidth={9} pathLength={1} />}
      {Array.from({ length: 24 }, (_, i) => {
        const k = i / 23;
        const [a, b] = [onDial(39, k), onDial(i % 4 ? 36 : 33.5, k)];
        return <path key={i} d={`M${a.join(" ")}L${b.join(" ")}`} className={`${k <= part ? "k-line" : "k-line-mid"} k-fade`} strokeWidth={1.3} style={vars({ "--d": ms(i * 26) })} />;
      })}
      <g style={vars({ transform: `rotate(${r1(DIAL_FROM + part * DIAL)}deg)`, transformOrigin: "80px 68px" })}>
        <g className="k-swing" style={vars({ "--from": `${r1(-part * DIAL)}deg`, transformOrigin: "80px 68px" })}>
          <path d="M77.6 68L80 26 82.4 68z" className="k-mark k-tremble" strokeWidth={1} strokeLinejoin="round" style={vars({ transformOrigin: "80px 68px" })} />
        </g>
      </g>
      <circle cx={80} cy={68} r={7} className="k-ship" strokeWidth={2.4} />
    </svg>
  );
}

/** From many to few: one funnel cut into a band per step, as tall as what is left there; what flows through thins out. */
export function Funnel({ data }: DrawingProps) {
  const id = useId();
  const steps = (data.groups?.length ? data.groups.map((g) => g.value ?? 0) : [data.of ?? 0, data.value ?? 0]).slice(0, 5);
  const n = steps.length;
  const most = Math.max(...steps, 1);
  const w = 156 / n;
  const half = (i: number) => Math.max(((steps[Math.min(i, n - 1)] ?? 0) / most) * 50, 3.5);
  const edge = (dir: number) => smooth(Array.from({ length: n + 1 }, (_, i) => [2 + i * w, 58 + dir * half(i)]));
  // down the right side, then back along the lower edge
  const shape = `${edge(-1)}V${r1(58 + half(n))}${smoothBack(Array.from({ length: n + 1 }, (_, i) => [2 + i * w, 58 + half(i)]))}Z`;
  const tint = (i: number) => r1((0.24 + (0.76 * i) / Math.max(n - 1, 1)) * 10) / 10;
  return (
    <svg viewBox="0 0 160 116">
      <defs>
        <clipPath id={id}>
          <path d={shape} />
        </clipPath>
      </defs>
      <g clipPath={`url(#${id})`}>
        {steps.map((_, i) => (
          <rect key={i} x={r1(2 + i * w)} y={0} width={r1(w - (i < n - 1 ? 2.5 : 0))} height={116} className="k-mark k-slide" opacity={tint(i)} style={vars({ "--d": ms(i * 130) })} />
        ))}
        {[-0.78, -0.4, 0.06, 0.44, 0.8].map((f, i) => {
          // each sets out across the first band; only the inner ones fit through the last
          const through = Math.abs(f) <= Math.max(half(n - 1) / 50, 0.2) + 0.06;
          const stop = through ? n : 1 + (i % Math.max(n - 1, 1));
          const x = 2 + stop * w - 7;
          const y = 58 + f * (half(stop) - 7);
          return (
            <circle key={f} r={3.4} className="k-bg k-float" style={vars({ offsetPath: `path("M9 ${r1(58 + f * 42)}C${r1(x * 0.5)} ${r1(58 + f * 38)} ${r1(x * 0.55)} ${r1(y)} ${r1(x)} ${r1(y)}")`, "--p": `${r1(i * 0.85)}s` })} />
          );
        })}
      </g>
    </svg>
  );
}
