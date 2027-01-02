// Drawings about time: a launch on its way, openings on a calendar, milestones climbed, days running out.
import { useId } from "react";
import { clamp, marks, ms, r1, share, vars, type DrawingProps } from "./shared";

const FLIGHT = "M10 100C34 100 40 62 64 62S92 72 108 56S128 28 140 16";
// where the flight's milestones sit, and how far along it that is
const STOPS = [
  { x: 10, y: 100, t: 0 },
  { x: 64, y: 62, t: 0.38 },
  { x: 108, y: 56, t: 0.68 },
] as const;
/** What is coming up: a rocket on its flight path past the milestones, one per group (30, 60, 90 days), each as large
 * as what opens then. It lands at the end, then sets off again. */
export function Launch({ data }: DrawingProps) {
  const groups = data.groups?.slice(0, 3) ?? [];
  const most = Math.max(...groups.map((g) => g.value ?? 0), 1);
  return (
    <svg viewBox="0 0 160 116">
      <path d={FLIGHT} className="k-line-wash k-draw" strokeWidth={5} pathLength={1} />
      <path d={FLIGHT} className="k-line k-dashes k-fade" strokeWidth={1.7} strokeDasharray="1 6" />
      {STOPS.map(({ x, y, t }, i) => {
        const r = 3.2 + 2.6 * (groups[i] ? (groups[i].value ?? 0) / most : 0.4);
        return (
          <g key={t} className="k-pop" style={vars({ "--d": ms(180 + t * 1100) })}>
            <circle cx={x} cy={y} r={r1(r + 2.6)} className="k-halo" />
            <circle cx={x} cy={y} r={r1(r)} className="k-mark k-pass" style={vars({ "--p": `${r1(4.6 + t * 2.4)}s` })} />
          </g>
        );
      })}
      <g className="k-flight" style={vars({ offsetPath: `path("${FLIGHT}")` })}>
        <g className="k-bob">
          <path d="M-9-2.6L-22 0l13 2.6z" className="k-mid k-flame" />
          <path d="M-7-3.2l-6-5.4 1.2 7.2zM-7 3.2l-6 5.4 1.2-7.2z" className="k-mark" />
          <path d="M-10-4.4H3C10-4.4 15-1.8 17 0 15 1.8 10 4.4 3 4.4H-10z" className="k-ship" strokeWidth={1.7} strokeLinejoin="round" />
          <circle cx={5} r={2} className="k-mark" />
        </g>
      </g>
    </svg>
  );
}

/** Openings on a calendar: a day per opening, filled when it was on time, hollow when it slipped. */
export function Calendar({ data }: DrawingProps) {
  const { filled, total } = marks(data, 25, 5);
  const cols = 5;
  const rows = Math.ceil(total / cols);
  const [w, h, gap] = [13, rows > 4 ? 8.4 : 10.5, 6];
  const x0 = 80 - (cols * w + (cols - 1) * gap) / 2;
  return (
    <svg viewBox="0 0 160 116">
      <g className="k-rise">
        <rect x={26} y={14} width={108} height={98} rx={12} className="k-page" strokeWidth={1.4} />
        <path d="M26 34V26a12 12 0 0 1 12-12h84a12 12 0 0 1 12 12v8z" className="k-faint" />
        <path d="M26 34H134" className="k-line" strokeWidth={1.4} />
        {[52, 108].map((x) => (
          <g key={x}>
            <rect x={x - 3.5} y={5} width={7} height={18} rx={3.5} className="k-bg" />
            <rect x={x - 1.6} y={7} width={3.2} height={14} rx={1.6} className="k-mark" />
          </g>
        ))}
      </g>
      {Array.from({ length: total }, (_, i) => {
        const [x, y] = [r1(x0 + (i % cols) * (w + gap)), r1(43 + Math.floor(i / cols) * (h + (rows > 4 ? 4.6 : 6)))];
        const met = i < filled;
        return (
          <g key={i} className="k-pop" style={vars({ "--d": ms(240 + i * 32) })}>
            <rect x={x} y={y} width={w} height={h} rx={2.6} className={met ? "k-mark k-day" : "k-bud"} strokeWidth={1.2} style={vars({ "--p": `${r1(i * 0.09)}s` })} />
            {!met && <path d={`M${r1(x + 4)} ${r1(y + h / 2)}h${w - 8}`} className="k-line k-missed" strokeWidth={1.8} style={vars({ "--p": `${r1((i - filled) * 0.25)}s` })} />}
          </g>
        );
      })}
    </svg>
  );
}

/** Milestones climbed: a stair per step, solid as far as the share reached, dashed above; a marker climbs them. */
export function Steps({ data }: DrawingProps) {
  const n = 5;
  const reached = Math.max(share(data) > 0 ? 1 : 0, Math.round(share(data) * n));
  const [w, rise, x0, y0] = [30, 18, 5, 102];
  const at = (i: number) => ({ x: x0 + i * w, y: y0 - i * rise });
  const climb = (from: number, to: number) =>
    Array.from({ length: to - from }, (_, k) => {
      const { x, y } = at(from + k);
      return `${k ? `V${y}` : `M${x} ${from ? `${y + rise}V${y}` : y}`}H${x + w}`;
    }).join("");
  const done = climb(0, reached);
  // from the first marker to the last one reached (or, with only one, a hop on the spot)
  const leaps = Array.from({ length: Math.max(reached, 2) }, (_, i) => {
    const { x, y } = at(reached > 1 ? i : 0);
    return i ? `Q${x} ${y - 13} ${x + w / 2} ${y}` : `M${x + w / 2} ${y}`;
  }).join("");
  return (
    <svg viewBox="0 0 160 116">
      {Array.from({ length: n }, (_, i) => {
        const { x, y } = at(i);
        return (
          <rect key={i} x={x} y={y} width={w} height={y0 - y + 10} className={`${i < reached ? "k-faint" : "k-wash"} k-fade`} style={vars({ "--d": ms(120 + i * 190) })} />
        );
      })}
      {reached < n && <path d={climb(reached, n)} className="k-line-mid k-fade" strokeWidth={1.4} strokeDasharray="2 4" style={vars({ "--d": "700ms" })} />}
      {done && <path d={done} className="k-line k-draw" strokeWidth={2.4} strokeLinejoin="round" pathLength={1} />}
      {Array.from({ length: n }, (_, i) => {
        const { x, y } = at(i);
        const on = i < reached;
        return (
          <g key={i} className="k-pop" style={vars({ "--d": ms(280 + i * (on ? 170 : 200)) })}>
            {on && <circle cx={x + w / 2} cy={y} r={7.6} className="k-halo" />}
            <circle cx={x + w / 2} cy={y} r={on ? 4 : 3.2} className={on ? "k-mark" : "k-bud"} strokeWidth={1.3} />
          </g>
        );
      })}
      {reached > 0 && <circle r={5} className="k-ship k-climb" strokeWidth={2.2} style={vars({ offsetPath: `path("${leaps}")`, "--t": `${r1(2.6 + reached * 0.6)}s` })} />}
    </svg>
  );
}

const TURN = 9; // seconds: the sand runs, then the glass turns (kpis.css's k-glass)
/** How far the sand has sunk for each eighth that has run out: by what the bulb holds, not by height, as it narrows to
 * the neck. kpis.css's k-sand-top and k-sand-low pass through the same eight levels. */
const SUNK = [0, 3.8, 7.7, 11.6, 15.7, 20, 24.7, 30.5, 42] as const;
const sunk = (part: number) => {
  const at = clamp(part) * 8;
  const i = Math.min(Math.floor(at), 7);
  return (SUNK[i] ?? 0) + ((SUNK[i + 1] ?? 42) - (SUNK[i] ?? 0)) * (at - i);
};

/** Days running out: sand as far through as the days are through their target, then the glass turns over. Days without
 * a target have no such share: nothing is drawn, as one glass for 3 days and 101 says nothing (issue 731). */
export function Hourglass({ data }: DrawingProps) {
  const id = useId();
  if (!data.of) return null;
  const spent = share(data);
  const p = `${r1(-spent * TURN * 0.8)}s`;
  return (
    <svg viewBox="0 0 160 116">
      <defs>
        {/* a bulb each, or the upper one's sand would show in the lower one */}
        <clipPath id={`${id}t`}>
          <path d="M57 16H103C103 36 97 44 82.4 57.4V58H77.6V57.4C63 44 57 36 57 16Z" />
        </clipPath>
        <clipPath id={`${id}b`}>
          <path d="M82.4 58V58.6C97 72 103 80 103 100H57C57 80 63 72 77.6 58.6V58Z" />
        </clipPath>
      </defs>
      <g transform="translate(-6 0)">
        <g className="k-set-down" style={vars({ transformOrigin: "80px 58px" })}>
          <g className="k-glass" style={vars({ "--p": p, transformOrigin: "80px 58px" })}>
            <path d="M57 16H103C103 36 97 44 82.4 57.4V58.6C97 72 103 80 103 100H57C57 80 63 72 77.6 58.6V57.4C63 44 57 36 57 16Z" className="k-wash" />
            <g clipPath={`url(#${id}t)`}>
              <rect x={50} y={16} width={60} height={42} className="k-mark k-sand-top" style={vars({ "--p": p, "--at": `${r1(sunk(spent))}px` })} />
            </g>
            <g clipPath={`url(#${id}b)`}>
              <rect x={50} y={58} width={60} height={42} className="k-mark k-sand-low" style={vars({ "--p": p, "--at": `${r1(42 - sunk(spent))}px` })} />
              <path d="M80 57V100" className="k-line k-stream" strokeWidth={1.8} strokeDasharray="3 3" style={vars({ "--p": p })} />
            </g>
            <path d="M57 16C57 36 63 44 77.6 57.4V58.6C63 72 57 80 57 100M103 16C103 36 97 44 82.4 57.4V58.6C97 72 103 80 103 100" className="k-line" strokeWidth={1.8} />
            <path d="M50 13H110M50 103H110" className="k-line" strokeWidth={5} />
          </g>
        </g>
      </g>
      {/* the target: ticks beside the glass, lit as far as the days have gone */}
      {Array.from({ length: 8 }, (_, i) => (
        <path key={i} d={`M133 ${100 - i * 12}h${i % 2 ? 7 : 13}`} className={`${i / 7 <= clamp(spent) ? "k-line" : "k-line-faint"} k-fade`} strokeWidth={2} style={vars({ "--d": ms(300 + i * 50) })} />
      ))}
    </svg>
  );
}
