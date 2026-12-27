// Drawings about work: a store being fitted out, a lease being signed, a paper going round for approval.
import { useId } from "react";
import { clamp, marks, ms, r1, share, vars, type DrawingProps } from "./shared";

// the store's rooms, in the order they are fitted out
const ROOMS = [
  { x: 11, y: 63, w: 40, h: 42 },
  { x: 11, y: 13, w: 40, h: 46 },
  { x: 55, y: 13, w: 34, h: 28 },
  { x: 93, y: 13, w: 56, h: 28 },
  { x: 55, y: 45, w: 94, h: 60 },
] as const;
/** Fit-out progress: a store's plan, its rooms filled in as the work goes on; the room under way is hatched. */
export function FloorPlan({ data }: DrawingProps) {
  const part = share(data);
  const done = Math.floor(part * ROOMS.length + 1e-6);
  const id = useId();
  return (
    <svg viewBox="0 0 160 116">
      <defs>
        <pattern id={`${id}h`} width={7} height={7} patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
          <path d="M0 3.5H7" className="k-line" strokeWidth={1.8} />
        </pattern>
        <clipPath id={`${id}r`}>{ROOMS[done] && <rect x={ROOMS[done].x} y={ROOMS[done].y} width={ROOMS[done].w} height={ROOMS[done].h} />}</clipPath>
      </defs>
      {ROOMS.map((r, i) => (
        <rect key={i} x={r.x} y={r.y} width={r.w} height={r.h} rx={1.5} className={`${i < done ? "k-mid" : "k-wash"} k-fade`} style={vars({ "--d": ms(500 + i * 130) })} />
      ))}
      {ROOMS[done] && (
        <g clipPath={`url(#${id}r)`} className="k-fade" style={vars({ "--d": ms(500 + done * 130) })}>
          <rect x={ROOMS[done].x - 40} y={ROOMS[done].y - 40} width={ROOMS[done].w + 80} height={ROOMS[done].h + 80} fill={`url(#${id}h)`} className="k-hatch" />
        </g>
      )}
      {/* what stands in the finished rooms: shelves, a counter, a sink, a display, tables with their chairs */}
      <g className="k-fade" style={vars({ "--d": "900ms" })}>
        {done > 0 && <path d="M18 74h26M18 84h26M18 94h26" className="k-line" strokeWidth={1.6} />}
        {done > 1 && <rect x={18} y={20} width={9} height={32} rx={2} className="k-mark" />}
        {done > 2 && <circle cx={72} cy={27} r={5} className="k-mark" />}
        {done > 3 && <rect x={100} y={19} width={42} height={6} rx={2} className="k-mark" />}
        {[73, 99, 125].map((x) => (
          <g key={x} className={done > 4 ? "k-mark" : "k-mid"}>
            <rect x={x - 5.5} y={62} width={11} height={11} rx={2} />
            <rect x={x - 10.5} y={64} width={3} height={7} rx={1.5} />
            <rect x={x + 7.5} y={64} width={3} height={7} rx={1.5} />
          </g>
        ))}
      </g>
      {/* the walls, and the door swinging */}
      <path d="M118 107H151V11H9V107H94" className="k-line k-draw" strokeWidth={3} strokeLinejoin="miter" pathLength={1} />
      <path d="M53 11V43M53 58V107M9 61H36M53 43H78M91 11V43M91 43H120M136 43H151" className="k-line k-fade" strokeWidth={1.6} style={vars({ "--d": "640ms" })} />
      <g className="k-fade" style={vars({ "--d": "900ms" })}>
        <g className="k-door" style={vars({ transformOrigin: "118px 107px" })}>
          <path d="M118 107L101 90" className="k-line" strokeWidth={2} />
        </g>
        <path d="M94 107A24 24 0 0 1 101 90" className="k-line-mid" strokeWidth={1} strokeDasharray="2 3" />
      </g>
    </svg>
  );
}

const SIGNATURE = "M58 89C62 74 68 70 69 77S61 93 66 92 76 78 79 80 75 92 80 91 88 80 91 82 89 91 94 90 104 83 110 86";
/** Leases signed: papers in a pile, one behind the other, the top one being signed. */
export function Signing({ data }: DrawingProps) {
  const { filled } = marks({ ...data, of: null }, 2, 1);
  return (
    <svg viewBox="0 0 160 116">
      {Array.from({ length: Math.max(filled, 1) }, (_, i) => Math.max(filled, 1) - 1 - i).map((back) => (
        <g key={back} className="k-rise" style={vars({ "--d": ms((2 - back) * 110) })}>
          <g transform={`rotate(${back * 6} 80 60)`}>
            <path d="M40 14a5 5 0 0 1 5-5h55l20 20v75a5 5 0 0 1-5 5H45a5 5 0 0 1-5-5z" className={back ? "k-sheet-back" : "k-page"} strokeWidth={1.4} strokeLinejoin="round" />
            {!back && <path d="M100 9v15a5 5 0 0 0 5 5h15z" className="k-faint" />}
          </g>
        </g>
      ))}
      <g className="k-fade" style={vars({ "--d": "420ms" })}>
        <path d="M52 26h34" className="k-line" strokeWidth={4} />
        <path d="M52 40h56M52 49h56M52 58h38" className="k-line-faint" strokeWidth={3} />
        <path d="M52 97h56" className="k-line-mid" strokeWidth={1.2} strokeDasharray="2 3" />
      </g>
      <path d={SIGNATURE} className="k-line k-sign" strokeWidth={2.2} strokeLinejoin="round" pathLength={1} />
      <g className="k-fade" style={vars({ "--d": "300ms" })}>
        <g className="k-pen" style={vars({ offsetPath: `path("${SIGNATURE}")` })}>
          <path d="M0 0l3.4-9.6L24-30l6 6L9.6-3.4z" className="k-ship" strokeWidth={1.6} strokeLinejoin="round" />
          <path d="M0 0l3.4-9.6 6.2 6.2z" className="k-mark" />
        </g>
      </g>
    </svg>
  );
}

const DESKS = [18, 59, 101, 142];
/** What waits for a decision: a desk per department with its pile, and a paper going from one to the next; the desk it
 * is on lights up, and the one with the tallest pile is ringed. */
export function Desks({ data }: DrawingProps) {
  const groups = (data.groups ?? []).slice(0, 4);
  const piles = DESKS.map((_, i) => groups[i]?.value ?? (groups.length ? 0 : (data.value ?? 0) > i ? 1 : 0));
  const most = Math.max(...piles, 1);
  const fullest = data.at ? groups.findIndex((g) => g.key === data.at) : piles.indexOf(most);
  return (
    <svg viewBox="0 0 160 116">
      <path d="M18 96H142" className="k-line-mid k-draw" strokeWidth={1.6} pathLength={1} />
      {/* leaves one desk, over the line, to the next; the desks themselves are drawn over it */}
      <rect x={-6} y={-4.5} width={12} height={9} rx={2} className="k-mark k-errand" style={vars({ offsetPath: `path("M${DESKS[0]} 96${DESKS.slice(1).map((x, i) => `C${(DESKS[i] ?? 0) + 8} 78 ${x - 8} 78 ${x} 96`).join("")}")` })} />
      {DESKS.map((x, i) => {
        const pile = Math.max(Math.round(clamp((piles[i] ?? 0) / Math.max(most, 5)) * 5), (piles[i] ?? 0) > 0 ? 1 : 0);
        const about = i === fullest;
        return (
          <g key={x}>
            {Array.from({ length: pile }, (_, k) => (
              <g key={k} className="k-drop" style={vars({ "--d": ms(260 + i * 90 + k * 70) })}>
                <rect x={x - 13} y={r1(69 - k * 11.4)} width={26} height={8} rx={2} className={about ? "k-mark" : "k-mid"} />
              </g>
            ))}
            <g className="k-pop" style={vars({ "--d": ms(i * 110) })}>
              <circle cx={x} cy={96} r={10} className={about ? "k-ship" : "k-bud"} strokeWidth={about ? 2.4 : 1.6} />
              <circle cx={x} cy={96} r={5} className={about ? "k-mark" : "k-faint"} />
              <circle cx={x} cy={96} r={5} className="k-mark k-desk" style={vars({ "--p": `${r1(i * 1.6)}s` })} />
            </g>
          </g>
        );
      })}
    </svg>
  );
}
