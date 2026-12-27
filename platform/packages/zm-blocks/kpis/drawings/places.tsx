// Drawings about places: what is around a site, which markets are live, how much of a city is covered, a street of stores.
import { clamp, marks, ms, r1, share, vars, type DrawingProps } from "./shared";

const polar = (cx: number, cy: number, r: number, deg: number): [number, number] => {
  const a = ((deg - 90) * Math.PI) / 180;
  return [r1(cx + r * Math.cos(a)), r1(cy + r * Math.sin(a))];
};

const SWEEP = 6; // seconds a turn takes; kpis.css's k-radar loop
const WEDGE = 32;
/** Rivals around a site: each group a blip as far out as its value; a sweep lights each as it passes, and the nearest
 * stays lit, tied to the site. Without groups, as many blips as fit. */
export function Radar({ data }: DrawingProps) {
  const [cx, cy, R] = [80, 58, 54];
  const near = data.groups?.filter((g) => g.value !== null).map((g) => g.value as number) ?? [];
  const far = Math.max(...near, 1);
  const blips = (near.length ? near : Array.from({ length: 13 }, (_, i) => ((i * 7) % 13) + 2)).slice(0, 18).map((v, i, all) => {
    const top = near.length ? far : Math.max(...all);
    const deg = (i * 137.5 + 24) % 360; // the golden angle: scattered, never in a line
    return { deg, r: 12 + (clamp(v / top) * (R - 17)), v };
  });
  const nearest = blips.reduce((a, b) => (b.v < a.v ? b : a), blips[0] ?? { deg: 0, r: 12, v: 0 });
  const [nx, ny] = polar(cx, cy, nearest.r, nearest.deg);
  return (
    <svg viewBox="0 0 160 116">
      {[R, R * 0.68, R * 0.36].map((r, i) => (
        <circle key={r} cx={cx} cy={cy} r={r1(r)} className="k-line-mid k-fade" strokeWidth={1} style={vars({ "--d": ms(i * 90) })} />
      ))}
      <path d={`M${cx} ${cy - R}V${cy + R}M${cx - R} ${cy}H${cx + R}`} className="k-line-faint" strokeWidth={1} strokeDasharray="2 4" />
      <g className="k-radar" style={vars({ transformOrigin: `${cx}px ${cy}px` })}>
        {Array.from({ length: WEDGE }, (_, i) => {
          const [a, b] = [polar(cx, cy, R, -(i + 1) * 2.5), polar(cx, cy, R, -i * 2.5 + 0.1)];
          return <path key={i} d={`M${cx} ${cy}L${a[0]} ${a[1]}A${R} ${R} 0 0 1 ${b[0]} ${b[1]}Z`} className="k-mark" opacity={Math.round(34 * (1 - i / WEDGE) ** 1.5) / 100} />;
        })}
        <path d={`M${cx} ${cy}V${cy - R}`} className="k-line" strokeWidth={1.25} />
      </g>
      <path d={`M${cx} ${cy}L${nx} ${ny}`} className="k-line k-fade" strokeWidth={1.4} strokeDasharray="0.5 3" style={vars({ "--d": "700ms" })} />
      {blips.map((b, i) => {
        const [x, y] = polar(cx, cy, b.r, b.deg);
        const lit = b === nearest;
        return (
          <g key={i} className="k-pop" style={vars({ "--d": ms(200 + i * 45) })}>
            {lit && <circle cx={x} cy={y} r={7} className="k-halo" />}
            <circle cx={x} cy={y} r={lit ? 3.6 : 2.4 + (i % 3) * 0.4} className={lit ? "k-mark" : "k-mid"} />
            {!lit && <circle cx={x} cy={y} r={2.4 + (i % 3) * 0.4} className="k-mark k-blip" style={vars({ "--p": `${r1((b.deg / 360) * SWEEP - SWEEP)}s` })} />}
          </g>
        );
      })}
      <circle cx={cx} cy={cy} r={8} className="k-halo" />
      <circle cx={cx} cy={cy} r={4.5} className="k-mark" />
    </svg>
  );
}

// where each twig leaves the stem (0 to 1 along it), which way, and how long it grows
const TWIGS = [
  { t: 0.17, up: true, len: 40 },
  { t: 0.36, up: false, len: 34 },
  { t: 0.55, up: true, len: 36 },
  { t: 0.73, up: false, len: 36 },
  { t: 0.9, up: true, len: 27 },
] as const;
const STEM = [
  [8, 92],
  [44, 58],
  [104, 74],
  [154, 34],
] as const;
/** A point on the stem's curve. */
const onStem = (t: number) => {
  const u = 1 - t;
  const w = [u ** 3, 3 * u * u * t, 3 * u * t * t, t ** 3];
  return [0, 1].map((k) => STEM.reduce((sum, p, i) => sum + (p[k] ?? 0) * (w[i] ?? 0), 0)) as [number, number];
};
const STEM_PATH = `M${STEM[0].join(" ")}C${STEM.slice(1).map((p) => p.join(" ")).join(" ")}`;

/** A growing branch: a fruit per market (task, lead…), ripe where the value counts it, a bud where it doesn't. `spread`
 * ripens one on each twig first. The twigs sway, each at its own pace. */
export function Branch({ data, options }: DrawingProps) {
  const { filled, total } = marks(data, 15, 3);
  const twigs = TWIGS.slice(0, clamp(Math.ceil(total / 2), 2, 5));
  // fruits are shared out evenly: 10 on 5 twigs are 2 each, 11 give the first twig a third
  const sizes = twigs.map((_, i) => Math.floor(total / twigs.length) + (i < total % twigs.length ? 1 : 0));
  const order = sizes.flatMap((n, twig) => Array.from({ length: n }, (_, k) => ({ twig, k })));
  if (options?.spread) order.sort((a, b) => a.k - b.k || a.twig - b.twig);
  const ripe = new Set(order.slice(0, filled).map((f) => `${f.twig}.${f.k}`));
  return (
    <svg viewBox="0 0 160 116">
      <path d={STEM_PATH} className="k-line-wash k-draw" strokeWidth={8} pathLength={1} />
      <path d={STEM_PATH} className="k-line k-draw" strokeWidth={1.6} pathLength={1} />
      {twigs.map(({ t, up, len }, i) => {
        const [x, y] = onStem(t).map(r1) as [number, number];
        const dir = up ? -1 : 1;
        const n = sizes[i] ?? 0;
        return (
          <g key={t} className="k-sway" style={vars({ transformOrigin: `${x}px ${y}px`, "--turn": `${up ? 4 : -4.4}deg`, "--t": `${3.4 + i * 0.55}s` })}>
            {Array.from({ length: n }, (_, k) => {
              const off = k - (n - 1) / 2;
              const [fx, fy] = [r1(x + 5 + off * 13), r1(y + dir * (len - Math.abs(off) * 4 - (k % 2) * 3))];
              const isRipe = ripe.has(`${i}.${k}`);
              const at = 260 + t * 620 + k * 70;
              return (
                <g key={k}>
                  <path
                    d={`M${x} ${y}C${x + 1} ${r1(y + dir * len * 0.5)} ${fx} ${r1(y + dir * len * 0.38)} ${fx} ${r1(fy - dir * 4)}`}
                    className={`${isRipe ? "k-line" : "k-line-bud"} k-draw`}
                    strokeWidth={1.2}
                    pathLength={1}
                    style={vars({ "--d": ms(at), "--dur": "420ms" })}
                  />
                  <g className="k-pop" style={vars({ "--d": ms(at + 330) })}>
                    {isRipe && <circle cx={fx} cy={fy} r={7.4} className="k-halo k-breathe" style={vars({ "--p": `${-(i + k * 0.7)}s` })} />}
                    <circle cx={fx} cy={fy} r={isRipe ? 4.6 : 3.4} className={isRipe ? "k-mark" : "k-bud"} strokeWidth={1.3} />
                  </g>
                </g>
              );
            })}
            <circle cx={x} cy={y} r={1.9} className="k-mark k-pop" style={vars({ "--d": ms(200 + t * 700) })} />
          </g>
        );
      })}
      <circle r={2.6} className="k-mark k-travel" style={vars({ offsetPath: `path("${STEM_PATH}")`, "--t": "5s" })} />
      <path d="M5 92l3.4-3.4 3.4 3.4-3.4 3.4z" className="k-mark" />
    </svg>
  );
}

const HEX = 11.4;
const PANELS = [4, 55, 106] as const; // the left edge of each of the map's three folds
/** Markets on a folded map: a pin each, solid where there is something live, hollow where there is nothing yet. */
export function Markets({ data }: DrawingProps) {
  const { filled, total } = marks(data, 10);
  const PIN = "M0 0C-2.3-4-6.5-7.6-6.5-12.9a6.5 6.5 0 1 1 13 0C6.5-7.6 2.3-4 0 0Z";
  return (
    <svg viewBox="0 0 160 116">
      {PANELS.map((x, i) => {
        const [a, b] = i % 2 ? [40, 30] : [30, 40]; // the top edge falls, then rises, then falls
        return (
          <g key={x} className="k-fade" style={vars({ "--d": ms(i * 110) })}>
            <path d={`M${x} ${a}L${x + 51} ${b}V${b + 70}L${x} ${a + 70}Z`} className={i % 2 ? "k-faint" : "k-wash"} />
            <path d={`M${x} ${a + 24}L${x + 51} ${b + 30}M${x} ${a + 52}L${x + 51} ${b + 46}M${x + (i === 1 ? 30 : 18)} ${r1(a + (b - a) * (i === 1 ? 0.59 : 0.35))}v70`} className="k-line-bg" strokeWidth={2.2} />
            <path d={`M${x} ${a}L${x + 51} ${b}V${b + 70}L${x} ${a + 70}Z`} className="k-line-mid" strokeWidth={1.2} strokeLinejoin="round" />
          </g>
        );
      })}
      {/* back row first, so a pin in front covers the one behind it */}
      {Array.from({ length: total }, (_, i) => i)
        .sort((a, b) => (a % 2) - (b % 2))
        .map((i) => {
          const x = r1(80 + (i - (total - 1) / 2) * Math.min(14.2, 128 / Math.max(total - 1, 1)));
          const y = (i % 2 ? 92 : 62) + (((i * 5) % 4) - 1.5) * 2;
          const live = i < filled;
          const p = `${r1(i * 0.5)}s`;
          return (
            <g key={i}>
              <g className="k-fade" style={vars({ "--d": ms(480 + i * 70) })}>
                <ellipse cx={x} cy={y} rx={4.6} ry={1.7} className={live ? "k-mid k-pin-shade" : "k-mid"} style={vars({ "--p": p })} />
              </g>
              <g className="k-drop" style={vars({ "--d": ms(360 + i * 70) })}>
                <g transform={`translate(${x} ${y})`}>
                  <g className={live ? "k-pin" : undefined} style={vars({ "--p": p })}>
                    <path d={PIN} className={live ? "k-mark" : "k-bud k-vacant"} strokeWidth={live ? 0 : 1.5} />
                    <circle cy={-12.9} r={2.4} className={live ? "k-bg" : "k-mid"} />
                  </g>
                </g>
              </g>
            </g>
          );
        })}
    </svg>
  );
}

/** A city in cells, centre out: covered cells filled, the strongest darkest; a ripple runs outward. */
export function Catchment({ data }: DrawingProps) {
  const cells = [-2, -1, 0, 1, 2].flatMap((r) =>
    [-3, -2, -1, 0, 1, 2, 3].map((q) => ({ x: (q + (Math.abs(r) % 2) / 2) * HEX * Math.sqrt(3), y: r * HEX * 1.5 })),
  );
  const placed = cells
    .map((c, i) => ({ ...c, far: Math.hypot(c.x * 0.72, c.y) + ((i * 7) % 5) * 1.6 }))
    .filter((c) => c.far < 48 && Math.abs(c.x) < 66)
    .sort((a, b) => a.far - b.far);
  const covered = Math.round(share(data) * placed.length);
  const points = Array.from({ length: 6 }, (_, i) => polar(0, 0, HEX - 1.1, i * 60).join(",")).join(" ");
  return (
    <svg viewBox="0 0 160 116">
      <g transform="translate(80 58)">
        {placed.map(({ x, y, far }, i) => (
          <g key={i} transform={`translate(${r1(x)} ${r1(y)})`}>
            <g className="k-pop" style={vars({ "--d": ms(far * 11) })}>
              <polygon points={points} className={i < covered ? "k-cell k-ripple" : "k-empty"} strokeWidth={1} strokeLinejoin="round" style={vars({ "--p": `${r1(far / 30)}s`, "--full": r1(1 - (i / placed.length) * 0.62) })} />
            </g>
          </g>
        ))}
        <circle r={3.2} className="k-bg" />
      </g>
    </svg>
  );
}

const GROUND = 96;
/** A street of stores: trading ones with the shutter up and the lights on, the rest shuttered. */
export function Street({ data }: DrawingProps) {
  const { filled, total } = marks(data, 4, 3);
  const w = total === 3 ? 48 : 36;
  const gap = (156 - total * w) / (total - 1 || 1);
  const s = w / 4; // an awning of four stripes
  const [pane, door] = [r1(w * 0.5), r1(w * 0.24)];
  return (
    <svg viewBox="0 0 160 116">
      {Array.from({ length: total }, (_, i) => {
        const open = i < filled;
        const top = [32, 38, 28, 35][i] ?? 34;
        const shade = top + 12; // where the awning hangs from
        const lintel = shade + 14;
        return (
          <g key={i} transform={`translate(${r1(2 + i * (w + gap))} 0)`}>
            <g className="k-rise" style={vars({ "--d": ms(i * 110) })}>
              <rect x={0} y={top} width={w} height={GROUND - top} rx={3} className={open ? "k-shop" : "k-shut"} strokeWidth={1.3} />
              {/* the fascia and its sign */}
              <path d={`M0 ${shade}V${top + 3}a3 3 0 0 1 3-3h${w - 6}a3 3 0 0 1 3 3V${shade}z`} className={open ? "k-mark" : "k-faint"} />
              <rect x={r1(w * 0.24)} y={top + 4.4} width={r1(w * 0.52)} height={3.2} rx={1.6} className="k-bg" />
              {open && (
                <>
                  <rect x={4} y={lintel} width={pane} height={GROUND - lintel - 7} rx={1.5} className="k-faint" />
                  <rect x={4} y={lintel} width={pane} height={GROUND - lintel - 7} rx={1.5} className="k-mid k-glow" style={vars({ "--p": `${-i * 1.3}s` })} />
                  <path d={`M${r1(4 + pane * 0.3)} ${GROUND - 7}v-9M${r1(4 + pane * 0.7)} ${GROUND - 7}v-14`} className="k-line" strokeWidth={3.4} strokeLinecap="butt" />
                  <rect x={r1(w - 4 - door)} y={lintel} width={door} height={GROUND - lintel} rx={1.5} className="k-mark" />
                  <rect x={r1(w - 4 - door + 2)} y={lintel + 2.4} width={r1(door - 4)} height={13} rx={1} className="k-bg" />
                </>
              )}
              <g className={open ? "k-shutter" : undefined} style={vars({ "--d": ms(420 + i * 160) })}>
                <rect x={3} y={lintel - 2} width={w - 6} height={GROUND - lintel + 1.4} className="k-slats" />
                {Array.from({ length: 5 }, (_, k) => (
                  <path key={k} d={`M4 ${lintel + 4 + k * 6}h${w - 8}`} className="k-line-faint" strokeWidth={1} />
                ))}
              </g>
              <g className={open ? "k-awning" : undefined} style={vars({ "--p": `${-i * 0.8}s` })}>
                {Array.from({ length: 4 }, (_, k) => (
                  <path key={k} d={`M${r1(k * s)} ${shade}h${s}v7a${s / 2} ${s / 2} 0 0 1-${s} 0z`} className={k % 2 ? "k-bg" : open ? "k-mark" : "k-faint"} />
                ))}
                <path d={`M0 ${shade}h${w}v7${`a${s / 2} ${s / 2} 0 0 1-${s} 0`.repeat(4)}z`} className={open ? "k-line" : "k-line-faint"} strokeWidth={1.2} strokeLinejoin="round" />
              </g>
            </g>
          </g>
        );
      })}
      <path d={`M0 ${GROUND}H160`} className="k-line-mid k-draw" strokeWidth={1.6} pathLength={1} />
      {/* a visitor on the way to the last open store's door */}
      {filled > 0 && (
        <g className="k-walk" style={vars({ "--to": `${r1(2 + (filled - 1) * (w + gap) + w - 4 - door / 2)}px` })}>
          <g className="k-stride">
            <circle cy={GROUND - 18.6} r={4} className="k-mark k-person" strokeWidth={1.6} />
            <path d={`M-4.6 ${GROUND}v-8.2a4.6 4.6 0 0 1 9.2 0v8.2z`} className="k-mark k-person" strokeWidth={1.6} strokeLinejoin="round" />
          </g>
        </g>
      )}
    </svg>
  );
}
