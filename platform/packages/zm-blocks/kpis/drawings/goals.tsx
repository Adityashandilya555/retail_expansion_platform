// Drawings against a goal: a score out of its best, days against a target, rent against sales, launches against the plan,
// and which stage takes the days.
import { useId } from "react";
import { clamp, ms, r1, share, vars, type DrawingProps } from "./shared";

/** A five-pointed star around 0,0, its corners a little soft (the stroke rounds them). */
const star = (r: number) =>
  Array.from({ length: 10 }, (_, i) => {
    const a = (Math.PI / 5) * i - Math.PI / 2;
    const d = i % 2 ? r * 0.48 : r;
    return `${i ? "L" : "M"}${r1(d * Math.cos(a))} ${r1(d * Math.sin(a))}`;
  }).join("") + "Z";
const STARS = [
  { x: 19, y: 62, r: 13 },
  { x: 46, y: 38, r: 15.5 },
  { x: 80, y: 27, r: 18.5 },
  { x: 114, y: 38, r: 15.5 },
  { x: 141, y: 62, r: 13 },
] as const;
/** How good the sites are: five stars over a store, filled as far as the score goes. */
export function Stars({ data }: DrawingProps) {
  const id = useId();
  const score = share(data) * STARS.length;
  return (
    <svg viewBox="0 0 160 116">
      {STARS.map(({ x, y, r }, i) => {
        const part = clamp(score - i);
        return (
          <g key={i} transform={`translate(${x} ${y})`}>
            <g className="k-pop" style={vars({ "--d": ms(260 + i * 120) })}>
              <path d={star(r)} className="k-star-off" strokeWidth={1.4} strokeLinejoin="round" />
              {part > 0 && (
                <g clipPath={`url(#${id}${i})`}>
                  <clipPath id={`${id}${i}`}>
                    <rect x={-r - 2} y={-r - 2} width={r1((r * 2 + 4) * part)} height={r * 2 + 4} />
                  </clipPath>
                  <path d={star(r)} className="k-star" strokeWidth={2.4} strokeLinejoin="round" />
                  <clipPath id={`${id}s${i}`}>
                    <path d={star(r)} />
                  </clipPath>
                  <g clipPath={`url(#${id}s${i})`}>
                    <path d={`M-3 ${-r - 3}h7l-12 ${r * 2 + 6}h-7z`} className="k-bg k-glint" style={vars({ "--p": `${r1(i * 0.4)}s`, "--in": `${r1(-r - 7)}px`, "--out": `${r1(r + 15)}px` })} />
                  </g>
                </g>
              )}
            </g>
          </g>
        );
      })}
      <g className="k-rise">
        <path d="M59 108.5V79h42v29.5" className="k-ship" strokeWidth={2} strokeLinejoin="round" />
        <path d="M58.5 66h43l5.5 13H53z" className="k-mark" />
        <path d="M53 79h54v2.5a5.4 5.4 0 0 1-10.8 0 5.4 5.4 0 0 1-10.8 0 5.4 5.4 0 0 1-10.8 0 5.4 5.4 0 0 1-10.8 0 5.4 5.4 0 0 1-10.8 0z" className="k-mark" />
        <path d="M65 91.5h15v9.5H65z" className="k-faint" />
        <path d="M86 108.5V91.5h9v17" className="k-mark" />
        <path d="M44 108.5h72" className="k-line-mid" strokeWidth={1.8} />
      </g>
    </svg>
  );
}

const [WX, WY, WR] = [80, 65, 42];
const TICKS = [0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500];
/** How long it takes: a stopwatch with a tick per day (or per few), stopped at the days, its target marked on the dial. */
export function Stopwatch({ data }: DrawingProps) {
  const value = Math.max(data.value ?? 0, 0);
  const goal = data.of || value || 1;
  const full = Math.max(goal * 1.3, value * 1.08); // once around the dial
  const turn = (v: number) => (v / full) * 360;
  const at = (deg: number, r: number) => {
    const a = ((deg - 90) * Math.PI) / 180;
    return `${r1(WX + r * Math.cos(a))} ${r1(WY + r * Math.sin(a))}`;
  };
  const arc = (from: number, to: number) => `M${at(from, 25.5)}A25.5 25.5 0 ${to - from > 180 ? 1 : 0} 1 ${at(Math.min(to, 359.5), 25.5)}`;
  const [hand, target] = [turn(value), turn(goal)];
  const over = !!data.of && value > data.of;
  const late = over ? "k-over" : undefined;
  const every = TICKS.find((n) => full / n <= 20) ?? full / 12;
  return (
    <svg viewBox="0 0 160 116">
      <g className={late}>
        <g className="k-rise">
          <g className="k-press">
            <rect x={WX - 7} y={6} width={14} height={7} rx={2.5} className="k-mark" />
            <path d={`M${WX} 13v8`} className="k-line" strokeWidth={5} strokeLinecap="butt" />
          </g>
          <path d="M109.5 35.5l7.5-7.5" className="k-line" strokeWidth={5} />
          <circle cx={WX} cy={WY} r={WR} className="k-ship" strokeWidth={5} />
        </g>
      </g>
      <circle cx={WX} cy={WY} r={WR - 5.5} className="k-wash k-rise" />
      {/* the days so far, and those past the target */}
      {hand > 0.5 && <path d={arc(0, over ? target : hand)} className="k-line-mid k-draw" strokeWidth={9} strokeLinecap="butt" pathLength={1} style={vars({ "--d": "200ms", "--dur": "750ms" })} />}
      {over && (
        <g className={late}>
          <path d={arc(target, hand)} className="k-line k-draw" strokeWidth={9} strokeLinecap="butt" pathLength={1} style={vars({ "--d": "800ms", "--dur": "300ms" })} />
        </g>
      )}
      {Array.from({ length: Math.floor(full / every) + 1 }, (_, i) => i * every)
        .filter((v) => turn(v) < 352 && Math.abs(turn(v) - target) > 6)
        .map((v, i) => (
          <path key={v} d={`M${at(turn(v), 35)}L${at(turn(v), i % 5 ? 32.5 : 30.5)}`} className="k-line-mid k-fade" strokeWidth={1.6} style={vars({ "--d": ms(i * 35) })} />
        ))}
      {!!data.of && <path d={`M${at(target, 35.5)}L${at(target, 19)}`} className="k-line k-fade" strokeWidth={3} style={vars({ "--d": "700ms" })} />}
      {!!data.of && Math.abs(Math.sin((target * Math.PI) / 180)) > 0.6 && (
        <text x={r1(WX + Math.sin((target * Math.PI) / 180) * 49)} y={r1(WY - Math.cos((target * Math.PI) / 180) * 52 + 4)} className="k-num-dim k-fade" fontSize={11} style={vars({ textAnchor: target > 180 ? "end" : "start", "--d": "800ms" })}>
          {Math.round(data.of)}
        </text>
      )}
      <g className={late}>
        {/* the seconds, running round the dial */}
        <g className="k-fade" style={vars({ "--d": "700ms" })}>
          <path d={`M${WX} ${WY}V${WY - 34}`} className="k-line-bud k-seconds" strokeWidth={1.2} style={vars({ transformOrigin: `${WX}px ${WY}px` })} />
        </g>
        <g className="k-swing" style={vars({ "--from": `${r1(-hand)}deg`, transformOrigin: `${WX}px ${WY}px` })}>
          <g transform={`rotate(${r1(hand)} ${WX} ${WY})`}>
            <path d={`M${WX - 2.2} ${WY}L${WX - 1.5} ${WY - 34}h3L${WX + 2.2} ${WY}z`} className="k-mark" />
          </g>
          <circle cx={WX} cy={WY} r={4.5} className="k-ship" strokeWidth={2.4} />
        </g>
      </g>
    </svg>
  );
}

const ARM = 50;
/** Rent weighed against its limit: coins on one pan, a weight marked with the limit on the other. Too much rent sinks. */
export function Balance({ data, options }: DrawingProps) {
  const ratio = data.of ? (data.value ?? 0) / data.of : 1;
  const tilt = r1(clamp((ratio - 1) * 26, -12, 12));
  const late = !!data.of && ratio > 1;
  const coins = clamp(Math.round(ratio * 4), 1, 6);
  const pan = (side: -1 | 1) => (
    <g transform={`translate(${80 + side * ARM} 28)`}>
      <g className="k-settle" style={vars({ "--from": `${-tilt}deg` })}>
        <g className="k-pan">
          <path d="M0 0L-19 40M0 0L19 40" className="k-line-mid" strokeWidth={1.3} />
          {side < 0 ? (
            Array.from({ length: coins }, (_, k) => (
              <g key={k} transform={`translate(${k % 2 ? 0.7 : -0.7} ${r1(36 - k * 4)})`}>
                <path d="M-9.5 0v2.4a9.5 2.8 0 0 0 19 0V0" className="k-coin-side" strokeWidth={0.9} />
                <ellipse rx={9.5} ry={2.8} className="k-coin" strokeWidth={0.9} />
              </g>
            ))
          ) : (
            <>
              <circle cy={15.5} r={3} className="k-line" strokeWidth={2.2} />
              <path d="M-11 18.5h22a2 2 0 0 1 2 1.7L16 38.5h-32L-13 20.2a2 2 0 0 1 2-1.7z" className="k-ship" strokeWidth={1.8} strokeLinejoin="round" />
              <text y={33} className="k-num" fontSize={options?.sign ? 9.5 : 12}>
                {data.of ? `${Math.round(data.of)}${options?.sign ?? ""}` : ""}
              </text>
            </>
          )}
          <path d="M-22 40H22C19 49 9 52 0 52S-19 49-22 40Z" className="k-mark" />
        </g>
      </g>
    </g>
  );
  return (
    <svg viewBox="0 0 160 116" className={late ? "k-over" : undefined}>
      <path d="M80 104V28" className="k-line k-draw" strokeWidth={3} pathLength={1} style={vars({ "--dur": "380ms", "--d": "160ms" })} />
      <path d="M58 108.5c0-5 9-7 22-7s22 2 22 7z" className="k-mark k-rise" />
      <g className="k-fade" style={vars({ "--d": "560ms" })}>
        <g className="k-settle" style={vars({ "--from": `${tilt}deg`, transformOrigin: "80px 28px" })}>
          <g className="k-beam" style={vars({ "--tilt": `${-tilt}deg`, transformOrigin: "80px 28px" })}>
            <path d={`M${80 - ARM} 28H${80 + ARM}`} className="k-line" strokeWidth={3} />
            {pan(-1)}
            {pan(1)}
            {[-1, 1].map((s) => (
              <circle key={s} cx={80 + s * ARM} cy={28} r={2.6} className="k-ship" strokeWidth={1.5} />
            ))}
          </g>
        </g>
      </g>
      <circle cx={80} cy={28} r={5} className="k-ship k-pop" strokeWidth={2.4} style={vars({ "--d": "480ms" })} />
    </svg>
  );
}

const STAGES = 10;
/** Which stage takes the days: a bar per stage, each from where the last one ended, the longest marked. */
export function Timeline({ data }: DrawingProps) {
  const groups = data.groups?.length ? data.groups : [{ key: "all", label: "", value: data.value }];
  const each = groups.map((g) => Math.max(g.value ?? 0, 0));
  // more stages than fit: the longest ones, still in the order of the flow
  const least = [...each].sort((a, b) => b - a)[STAGES - 1] ?? 0;
  const days = each.length > STAGES ? each.filter((d) => d >= least).slice(0, STAGES) : each;
  const all = days.reduce((a, b) => a + b, 0) || 1;
  const most = Math.max(...days);
  const [step, h] = [Math.min(100 / days.length, 22), Math.min(74 / days.length, 13)];
  const y0 = 58 - (days.length * step) / 2 + (step - h) / 2;
  const bar = (i: number) => ({
    x: r1(4 + (days.slice(0, i).reduce((a, b) => a + b, 0) / all) * 152),
    y: r1(y0 + i * step),
    w: r1(Math.max(((days[i] ?? 0) / all) * 152, 4)),
    turn: Math.min(5, Math.max(((days[i + 1] ?? 0) / all) * 76, 2.5)), // over the next bar, then down onto it
  });
  return (
    <svg viewBox="0 0 160 116">
      {[4, 156].map((x, i) => (
        <path key={x} d={`M${x} 6V110`} className="k-line-faint k-fade" strokeWidth={1} strokeDasharray="2 4" style={vars({ "--d": ms(i * 60) })} />
      ))}
      {days.map((d, i) => {
        const { x, y, w, turn } = bar(i);
        const slow = d === most && d > 0;
        const next = i < days.length - 1;
        return (
          <g key={i}>
            {next && <path d={`M${r1(x + w - 1)} ${r1(y + h / 2)}h${r1(turn)}V${r1(y + step + 1)}`} className="k-line-mid k-fade" strokeWidth={1.3} strokeLinejoin="round" style={vars({ "--d": ms(260 + i * 170) })} />}
            <g className="k-reach" style={vars({ "--d": ms(150 + i * 170), transformOrigin: `${x}px 0` })}>
              <rect x={x} y={y} width={w} height={r1(h)} rx={r1(Math.min(h / 2, 4.5))} className={slow ? "k-mark" : "k-mid"} />
              {/* the days running through the bar */}
              <rect x={x} y={y} width={w} height={r1(h)} rx={r1(Math.min(h / 2, 4.5))} className={`${slow ? "k-lit" : "k-mark"} k-through`} style={vars({ "--p": `${r1(((x - 4) / 152) * 4.5)}s`, "--full": slow ? 0.4 : 0.7 })} />
            </g>
          </g>
        );
      })}
      <path d="M4 4V112" className="k-line k-today" strokeWidth={1.8} />
      {days.map((d, i) => {
        const { x, y, w, turn } = bar(i);
        const room = x + w < 134; // for its days after the bar, else before it
        const slow = d === most && d > 0;
        return (
          <text key={i} x={r1(room ? x + w + turn + 5 : x - 5)} y={r1(y + h / 2 + 3.5)} className={`${slow ? "k-num" : "k-num-dim"} k-over-lines k-fade`} fontSize={r1(Math.min(10, step * 0.95))} style={vars({ textAnchor: room ? "start" : "end", "--d": ms(300 + i * 170) })}>
            {Math.round(d)}
          </text>
        );
      })}
    </svg>
  );
}

const [PLAN, GROUND] = [16, 107]; // the plan's height on the pole, and nothing launched
const [WAVE, CLOTH] = [44, 40]; // the length of a wave in the cloth, and the cloth's height
/** An edge of the cloth: whole waves from left to right (or back). */
const edge = (waves: number, back = false) => Array.from({ length: waves * 2 }, (_, i) => `q${back ? -WAVE / 4 : WAVE / 4} ${(i % 2 ? -1 : 1) * (back ? 6 : -6)} ${back ? -WAVE / 2 : WAVE / 2} 0`).join("");
/** Launches against the plan: a tick up the pole for each planned, and the store's flag as high as those that opened. */
export function FlagUp({ data }: DrawingProps) {
  const id = useId();
  const up = share(data);
  const size = r1(clamp((up * (GROUND - PLAN) - 3) / CLOTH, 0.25, 1) * 100) / 100; // a small flag while it is low
  const y = r1(GROUND - up * (GROUND - PLAN));
  const plan = data.of ?? 0;
  const ticks = plan >= 2 && plan <= 24 ? Math.round(plan) : 10;
  return (
    <svg viewBox="0 0 160 116">
      <path d={`M30 ${GROUND}V8`} className="k-line-faint k-draw" strokeWidth={3} pathLength={1} style={vars({ "--dur": "500ms" })} />
      <path d={`M30 ${GROUND}V${y}`} className="k-line k-draw" strokeWidth={3} pathLength={1} style={vars({ "--d": "250ms" })} />
      <circle cx={30} cy={7} r={3.8} className="k-mark k-pop" style={vars({ "--d": "480ms" })} />
      {/* the plan */}
      <path d={`M38 ${PLAN}H154`} className="k-line-bud k-fade" strokeWidth={1.5} strokeDasharray="3 4.5" style={vars({ "--d": "300ms" })} />
      {plan > 0 && (
        <text x={154} y={11} className="k-num-dim k-fade" fontSize={11} style={vars({ textAnchor: "end", "--d": "400ms" })}>
          {Math.round(plan)}
        </text>
      )}
      {Array.from({ length: ticks }, (_, i) => (
        <path
          key={i}
          d={`M24 ${r1(GROUND - ((i + 1) / ticks) * (GROUND - PLAN))}h${(i + 1) % 5 ? -5 : -10}`}
          className={`${(i + 1) / ticks <= up + 0.001 ? "k-line" : "k-line-faint"} k-fade`}
          strokeWidth={ticks > 14 ? 1.6 : 2}
          style={vars({ "--d": ms(300 + i * 40) })}
        />
      ))}
      {up > 0 && (
        <g transform={`translate(30 ${y}) scale(${size}) translate(-30 ${-y})`}>
          <g className="k-hoist" style={vars({ "--from": `${r1(Math.max((GROUND - 3 - y) / size - CLOTH - 6, 0))}px`, transformOrigin: "30px 0" })}>
            <clipPath id={id}>
              <path d={`M31.5 ${y - 8}H136L123 ${r1(y + CLOTH / 2)}L136 ${r1(y + CLOTH + 8)}H31.5Z`} />
            </clipPath>
            <g clipPath={`url(#${id})`}>
              <g className="k-wave" style={vars({ "--wave": `${WAVE}px` })}>
                <path d={`M${32 - WAVE} ${y}${edge(4)}v${CLOTH}${edge(4, true)}z`} className="k-mark" />
                {[0, 1, 2, 3].map((n) => (
                  <path key={n} d={`M${32 - WAVE / 2 + n * WAVE} ${y}q${WAVE / 4} 6 ${WAVE / 2} 0v${CLOTH}q${-WAVE / 4} 6 ${-WAVE / 2} 0z`} className="k-bg" opacity={0.16} />
                ))}
              </g>
            </g>
            {/* the store on it, riding the cloth */}
            <g transform={`translate(76 ${r1(y + CLOTH / 2)})`}>
              <g className="k-ride-cloth">
                <path d="M-13-10h26l3 7.5a4 4 0 0 1-8 0 4 4 0 0 1-8 0 4 4 0 0 1-8 0 4 4 0 0 1-8 0z" className="k-bg" />
                <path d="M-12 3.5V12h24V3.5" className="k-line-bg" strokeWidth={2.2} strokeLinejoin="round" />
                <path d="M2 12V5.5h6V12" className="k-line-bg" strokeWidth={1.8} strokeLinejoin="round" />
              </g>
            </g>
          </g>
        </g>
      )}
      <path d="M10 108.5H156" className="k-line-mid" strokeWidth={1.6} />
    </svg>
  );
}
