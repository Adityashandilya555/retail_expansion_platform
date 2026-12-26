// Drawings about parts: what a total is made of, by city, by reason, by kind of cost, by status. The largest stands out.
import { clamp, marks, ms, r1, vars, type DrawingProps, type KpiData } from "./shared";

/** The groups that have a figure, the largest first, the whole value as one part when it isn't split. More than `max`:
 * the smallest ones together in the last place (parts of a whole), or left out (side by side, they would tower over the rest). */
function partsOf(data: KpiData, max: number, rest: "together" | "out"): number[] {
  const groups = (data.groups ?? []).map((g) => g.value ?? 0).filter((v) => v > 0);
  const all = (groups.length ? groups : [Math.max(data.value ?? 0, 0)]).filter((v) => v > 0).sort((a, b) => b - a);
  if (all.length <= max) return all;
  if (rest === "out") return all.slice(0, max);
  return [...all.slice(0, max - 1), all.slice(max - 1).reduce((a, b) => a + b, 0)];
}
/** How strong a part is drawn, by its place: 1 for the first, down to 0.36. */
const tint = (i: number, n: number) => r1((1 - (0.64 * i) / Math.max(n - 1, 1)) * 100) / 100;

const TOWER = 20;
/** Where the work is: a building per city, as tall as its count, the tallest in the middle of town. */
export function Skyline({ data }: DrawingProps) {
  const parts = partsOf(data, 7, "out");
  const most = parts[0] ?? 1;
  const gap = 3;
  const x0 = 80 - (parts.length * TOWER + (parts.length - 1) * gap) / 2;
  // 1st in the middle, 2nd to its right, 3rd to its left, and so on outwards
  const middle = Math.floor((parts.length - 1) / 2);
  const place = (i: number) => (i % 2 ? middle + (i + 1) / 2 : middle - i / 2);
  return (
    <svg viewBox="0 0 160 116">
      <path d="M80 106.6H4M80 106.6H156" className="k-line-mid k-draw" strokeWidth={1.6} pathLength={1} style={vars({ "--dur": "450ms" })} />
      {!parts.length && [34.5, 57.5, 80.5, 103.5].map((x, i) => <path key={x} d={`M${x} 106V${[84, 62, 74, 90][i] ?? 84}h${TOWER}V106`} className="k-plot k-fade" strokeWidth={1.1} strokeDasharray="2.5 2.5" style={vars({ "--d": ms(300 + i * 90) })} />)}
      {parts.map((v, i) => {
        const h = 22 + Math.round(clamp(v / most) * 6) * 10;
        const [x, y] = [r1(x0 + place(i) * (TOWER + gap)), 106 - h];
        const rows = Math.floor((h - 12) / 10);
        return (
          <g key={i} transform={`translate(${x} 0)`}>
            <g className="k-grow" style={vars({ "--d": ms(180 + i * 90), transformOrigin: "50% 100%" })}>
              {i === 0 && <path d={`M10 ${y}v-11`} className="k-line" strokeWidth={1.8} />}
              {i % 3 === 1 && <rect x={4} y={y - 4} width={8} height={6} rx={1} className="k-mark" opacity={tint(i, parts.length)} />}
              <path d={`M0 106V${y + 2.5}a2.5 2.5 0 0 1 2.5-2.5h${TOWER - 5}a2.5 2.5 0 0 1 2.5 2.5V106z`} className="k-bg" />
              <path d={`M0 106V${y + 2.5}a2.5 2.5 0 0 1 2.5-2.5h${TOWER - 5}a2.5 2.5 0 0 1 2.5 2.5V106z`} className="k-mark" opacity={tint(i, parts.length)} />
            </g>
            <g className="k-fade" style={vars({ "--d": ms(640 + i * 90) })}>
              {Array.from({ length: rows * 2 }, (_, k) => {
                const seed = (k * 7 + i * 5) % 11;
                return (
                  <rect
                    key={k}
                    x={k % 2 ? 11.5 : 4.5}
                    y={y + 7 + Math.floor(k / 2) * 10}
                    width={4}
                    height={5}
                    rx={0.8}
                    className={seed < 4 ? "k-bg k-window" : "k-bg"}
                    opacity={seed < 4 ? undefined : 0.8}
                    style={seed < 4 ? vars({ "--p": `${r1(seed * 0.9 + i * 0.35)}s` }) : undefined}
                  />
                );
              })}
            </g>
            {i === 0 && (
              <g className="k-fade" style={vars({ "--d": "700ms" })}>
                <circle cx={10} cy={y - 13} r={2.6} className="k-mark k-beacon" />
              </g>
            )}
          </g>
        );
      })}
    </svg>
  );
}

/** Why cases ended: a file pocket per reason with its papers, the one at the back pulled up and put back in turn. */
export function Trays({ data }: DrawingProps) {
  const parts = partsOf(data, 4, "out");
  const pockets = parts.length ? parts : [0, 0, 0]; // nothing filed yet: empty pockets
  const most = parts[0] ?? 1;
  const gap = 6;
  const w = Math.min((152 - (pockets.length - 1) * gap) / pockets.length, 44);
  const step = clamp(52 / Math.min(most, 7), 7.4, 13); // how far each sheet shows above the one in front of it
  const x0 = 80 - (pockets.length * w + (pockets.length - 1) * gap) / 2;
  const front = `M${r1(-w / 2)} 83.5a3 3 0 0 1 3-3H-7l2 3.6H5l2-3.6h${r1(w / 2 - 10)}a3 3 0 0 1 3 3V105a4 4 0 0 1-4 4h${r1(8 - w)}a4 4 0 0 1-4-4z`;
  return (
    <svg viewBox="0 0 160 116">
      {pockets.map((v, i) => {
        // a sheet each while they fit, else in proportion
        const sheets = v > 0 ? Math.max(Math.round(most <= 7 ? v : (v / most) * 7), 1) : 0;
        const cx = r1(x0 + i * (w + gap) + w / 2);
        const line = i === 0 ? "k-line-mid" : "k-line-faint";
        return (
          <g key={i} transform={`translate(${cx} 0)`}>
            {Array.from({ length: sheets }, (_, n) => sheets - 1 - n).map((k) => {
              const [x, y] = [r1(4 - w / 2 + (k % 2 ? 1.6 : -1.6)), r1(77.4 - (k + 1) * step)];
              const back = k === sheets - 1;
              return (
                <g key={k} className="k-out" style={vars({ "--from": `${r1(Math.min(k * step, 9))}px`, "--d": ms(340 + i * 90) })}>
                  <g className={back ? "k-pull" : undefined} style={back ? vars({ "--p": `${r1(i * 1.1)}s` }) : undefined}>
                    <rect x={x} y={y} width={r1(w - 8)} height={r1(99 - y)} rx={2.5} className={i === 0 ? "k-ship" : "k-hollow"} strokeWidth={1.3} />
                    {k % 2 === 1 && <rect x={x + 0.7} y={r1(y + 0.7)} width={r1(w - 9.4)} height={r1(97.6 - y)} rx={1.8} className="k-wash" />}
                    {(step > 9 || back) && <path d={`M${r1(x + 5)} ${r1(y + 4.4)}h${r1(w * 0.42)}M${r1(x + 5)} ${r1(y + 9.4)}h${r1(w * 0.3)}`} className={line} strokeWidth={1.5} />}
                  </g>
                </g>
              );
            })}
            <g className="k-rise" style={vars({ "--d": ms(i * 90) })}>
              <path d={front} className="k-bg" />
              <path d={front} className="k-mark" opacity={i === 0 && v > 0 ? 1 : 0.5} />
              <rect x={-7.5} y={93} width={15} height={5.5} rx={1.6} className="k-bg" />
            </g>
          </g>
        );
      })}
    </svg>
  );
}

type Box = { x: number; y: number; w: number; h: number };
/** Each part takes its slice off the longer side of what is left, so the areas are the amounts. */
function pack(parts: number[], { x, y, w, h }: Box): Box[] {
  const [first, ...rest] = parts;
  if (first === undefined) return [];
  if (!rest.length) return [{ x, y, w, h }];
  const f = first / (first + rest.reduce((a, b) => a + b, 0));
  return w >= h
    ? [{ x, y, w: w * f, h }, ...pack(rest, { x: x + w * f, y, w: w * (1 - f), h })]
    : [{ x, y, w, h: h * f }, ...pack(rest, { x, y: y + h * f, w, h: h * (1 - f) })];
}
/** What the money goes on: a crate per kind of cost, as large as its amount, its share on the label. */
export function Crates({ data }: DrawingProps) {
  const parts = partsOf(data, 6, "together");
  const all = parts.reduce((a, b) => a + b, 0) || 1;
  const boxes = pack(parts, { x: 4, y: 8, w: 152, h: 102 });
  return (
    <svg viewBox="0 0 160 116">
      {!boxes.length && <rect x={5.5} y={9.5} width={149} height={99} rx={3.5} className="k-plot k-fade" strokeWidth={1.1} strokeDasharray="3 3" />}
      {boxes.map((b, i) => {
        const [x, y, w, h] = [r1(b.x + 1.5), r1(b.y + 1.5), r1(Math.max(b.w - 3, 1)), r1(Math.max(b.h - 3, 1))];
        const says = `${Math.round(((parts[i] ?? 0) / all) * 100)}%`;
        const label = says.length * 6.4 + 8;
        const ly = r1(Math.max(y + h - 18, y + (h - 14) / 2)); // at the foot of a tall crate, midway up a low one
        return (
          <g key={i} className="k-drop" style={vars({ "--d": ms((boxes.length - 1 - i) * 90) })}>
            <rect x={x} y={y} width={w} height={h} rx={3.5} className="k-bg" />
            <rect x={x} y={y} width={w} height={h} rx={3.5} className="k-mark" opacity={tint(i, boxes.length)} />
            {/* its tape */}
            {w > 24 && h > 34 && <path d={`M${r1(x + w / 2 - 4)} ${y}h8v9l-2-1.6-2 1.6-2-1.6-2 1.6z`} className="k-bg" opacity={0.5} />}
            {w > label + 6 && h > 17 && (
              <g className="k-tag" style={vars({ "--p": `${r1(i * 0.55)}s` })}>
                <rect x={r1(x + 4)} y={ly} width={r1(label)} height={14} rx={2.5} className="k-bg" />
                <text x={r1(x + 4 + label / 2)} y={r1(ly + 10.6)} className="k-num" fontSize={10}>
                  {says}
                </text>
              </g>
            )}
          </g>
        );
      })}
    </svg>
  );
}

const RACK = [6, 128] as const; // the shelf's uprights
/** What state everything is in: a shop shelf per status with one item on it for each case, and its count beside it. */
export function Shelf({ data }: DrawingProps) {
  const parts = partsOf(data, 5, "together");
  const rows = parts.length ? parts : [0, 0, 0];
  const most = Math.max(...rows);
  const each = most > 20 ? most / 20 : 1; // more than fit: an item stands for a few
  const [high, left] = [Math.min(102 / rows.length, 30), RACK[0] + 4];
  const slot = Math.min((RACK[1] - RACK[0] - 7) / Math.max(most / each, 1), 13);
  const top = 109 - rows.length * high;
  return (
    <svg viewBox="0 0 160 116">
      <path d={RACK.map((x) => `M${x} 112V${r1(top)}`).join("")} className="k-line k-draw" strokeWidth={2.4} pathLength={1} style={vars({ "--dur": "400ms" })} />
      {rows.map((v, i) => {
        const board = r1(top + (i + 1) * high - 2);
        const items = v > 0 ? Math.max(Math.round(v / each), 1) : 0;
        const tall = Math.min(high - 8, 17);
        return (
          <g key={i}>
            <path d={`M${RACK[0]} ${board + 1.3}H${RACK[1]}`} className="k-line k-draw" strokeWidth={2.6} strokeLinecap="butt" pathLength={1} style={vars({ "--dur": "350ms", "--d": ms(180 + i * 80) })} />
            {Array.from({ length: items }, (_, k) => {
              const h = r1(tall * ([1, 0.8, 0.92, 0.72][(k * 3 + i) % 4] ?? 1));
              return (
                <g key={k} className="k-grow" style={vars({ "--d": ms(420 + i * 110 + k * 22) })}>
                  <rect
                    x={r1(left + k * slot)}
                    y={r1(board - h)}
                    width={r1(slot - 1.4)}
                    height={h}
                    rx={Math.min(slot / 5, 2)}
                    className={`k-mark${k % 2 ? "" : " k-hop"}`}
                    opacity={1 - (0.5 * i) / Math.max(rows.length - 1, 1)}
                    style={k % 2 ? undefined : vars({ "--p": `${Math.round((i * 0.9 + k * 0.06) * 100) / 100}s` })}
                  />
                </g>
              );
            })}
            <text x={146} y={r1(board - tall / 2 + 4)} className={`${i === 0 ? "k-num" : "k-num-dim"} k-fade`} fontSize={12} style={vars({ "--d": ms(600 + i * 110) })}>
              {Math.round(v)}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

/** Stores being built: a block each, solid while it is under way. The crane sets the last of them in its place. */
export function Crane({ data }: DrawingProps) {
  const { filled, total } = marks(data, 16);
  const [cols, bw, bh] = [4, 21, 13.5];
  const cell = (i: number) => ({ x: r1(69 + (i % cols) * bw), y: r1(107 - (Math.floor(i / cols) + 1) * bh) });
  const last = cell(Math.max(filled - 1, 0));
  // from the jib at 24: the cable is 8 long, then the sling, then the block, its top at 37
  const low = (top: number) => ({ px: `${r1(top + 1 - 37)}px`, long: Math.round(((top + 1 - 37 + 8) / 8) * 100) / 100 });
  const [set, ground] = [low(last.y), low(107 - bh)];
  const ribs = (x: number, y: number) => <path d={[6, 10.5, 15].map((n) => `M${r1(x + n)} ${r1(y + 4)}v5.5`).join("")} className="k-line-bg" strokeWidth={1.4} opacity={0.85} />;
  return (
    <svg viewBox="0 0 160 116">
      <path d="M4 108.2H156" className="k-line-mid" strokeWidth={1.6} />
      {/* the mast and its bracing, then the jib out both ways, the peak and its ties, the weight behind, the cab */}
      <path d="M22 108V22M32 108V22" className="k-line k-draw" strokeWidth={1.8} pathLength={1} style={vars({ "--dur": "400ms" })} />
      <path d={`M22 108${Array.from({ length: 8 }, (_, i) => `l${i % 2 ? -10 : 10} -10.75`).join("")}`} className="k-line-mid k-draw" strokeWidth={1.2} strokeLinejoin="round" pathLength={1} style={vars({ "--dur": "450ms", "--d": "60ms" })} />
      <path d="M27 22H4M27 22H156" className="k-line k-draw" strokeWidth={2.4} pathLength={1} style={vars({ "--dur": "350ms", "--d": "330ms" })} />
      <path d="M22 22L27 7l5 15" className="k-line k-fade" strokeWidth={1.8} strokeLinejoin="round" style={vars({ "--d": "360ms" })} />
      <path d="M27 7L9 22M27 7L116 22" className="k-line-mid k-draw" strokeWidth={1.2} pathLength={1} style={vars({ "--dur": "300ms", "--d": "480ms" })} />
      <g className="k-fade" style={vars({ "--d": "480ms" })}>
        <rect x={4} y={22} width={11} height={12} rx={1.5} className="k-mark" />
        <rect x={33} y={23} width={10} height={12} rx={2} className="k-mark" />
        <rect x={36.5} y={25.5} width={4.5} height={4.5} rx={0.8} className="k-bg" />
      </g>
      {Array.from({ length: total }, (_, i) => {
        const { x, y } = cell(i);
        const on = i < filled - 1;
        if (i === filled - 1) return null; // on the crane
        return (
          <g key={i} className="k-grow" style={vars({ "--d": ms(560 + i * 28) })}>
            <rect x={x + 1} y={y + 1} width={bw - 2} height={bh - 2} rx={2} className={on ? "k-mark" : "k-plot"} strokeWidth={1.1} strokeDasharray={on ? undefined : "2.5 2.5"} />
            {on && ribs(x, y)}
          </g>
        );
      })}
      {/* it takes the last block down to the ground by the mast, and back up into its place: every block is always there */}
      <g className="k-trolley" style={vars({ "--to": `${r1(last.x + bw / 2 - 56)}px`, "--set": set.px, "--set-long": set.long, "--ground": ground.px, "--ground-long": ground.long })}>
        <g className="k-fade" style={vars({ "--d": "760ms" })}>
          <rect x={51} y={20.6} width={10} height={4} rx={1.5} className="k-mark" />
          <path d="M56 24V32" className="k-line k-cable" strokeWidth={1.3} />
          <g className="k-lower">
            <path d="M48 37.5L56 31.6l8 5.9" className="k-line" strokeWidth={1.2} strokeLinejoin="round" />
            {filled > 0 && (
              <>
                <rect x={46.5} y={37} width={bw - 2} height={bh - 2} rx={2} className="k-mark" />
                {ribs(45.5, 36)}
              </>
            )}
          </g>
        </g>
      </g>
    </svg>
  );
}
