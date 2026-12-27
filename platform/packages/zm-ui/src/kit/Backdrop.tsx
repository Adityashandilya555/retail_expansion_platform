// Six moving backgrounds in the ground's own colour, each filling its positioned parent behind the content. They follow
// Magic UI's patterns of the same names (MIT), redrawn small: two canvases, the rest CSS. Out of sight, at the look's
// `none` level, with reduced motion or at `still` they hold one frame. Fine parts (dots, lines) are in the ground's dot
// colour; wide ones (rays, rings, squares) in its wash, which words read on however many lie over each other.
import { useMantineTheme } from "@mantine/core";
import { useEffect, useRef, useState, type CSSProperties, type RefObject } from "react";
import { useAppBackdrop, type BackdropKind, type DitherPattern } from "../backdrop";
import { motionOff, useMotionLevel } from "../motion";
import { ditherShade, DOT_MOST, dotAt, noise } from "./dither";
import { useGround } from "./Ground";

export type BackdropSettings = { kind: BackdropKind; /** `dither` only: what its dots show. */ pattern?: DitherPattern; strength?: "soft" | "medium" | "strong"; size?: "small" | "medium" | "large"; speed?: "still" | "slow" | "lively" };

const STRENGTH = { soft: 0.6, medium: 1, strong: 1.5 };
const ON_BOLD = 1.6; // a band swallows faint lines
const SIZE = { small: 0.75, medium: 1, large: 1.5 };
const SPEED = { still: 0, slow: 0.6, lively: 1.4 };
type Draw = { pattern: DitherPattern; strength: number; size: number; speed: number; still: boolean; w: number; h: number };
const CELL = 46;

/** Whether the element is on screen. */
function useSeen(ref: RefObject<Element | null>) {
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver !== "function") return;
    const watch = new IntersectionObserver(([entry]) => setSeen(!!entry?.isIntersecting));
    watch.observe(ref.current);
    return () => watch.disconnect();
  }, [ref]);
  return seen;
}

/** The element's size, again whenever it changes. */
function useSize(ref: RefObject<HTMLElement | null>) {
  const [size, setSize] = useState({ w: 0, h: 0 });
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const read = () => setSize((was) => (was.w === el.clientWidth && was.h === el.clientHeight ? was : { w: el.clientWidth, h: el.clientHeight }));
    read();
    const watch = new ResizeObserver(read);
    watch.observe(el);
    return () => watch.disconnect();
  }, [ref]);
  return size;
}

/** A value from 0 to 1 for each `n`, evenly spread; `noise` has no order in it, for many side by side. */
const spread = (n: number, seed = 0.754877) => (n * seed + 0.31) % 1;
type Paint = (c: CanvasRenderingContext2D, w: number, h: number, t: number) => void;
/** A canvas its parent's size, painted in the ground's dot colour: once, then `fps` times a second unless `still`. */
function Canvas({ paint, fps, still }: { paint: Paint; fps: number; still: boolean }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const [theme, ground] = [useMantineTheme(), useGround()];
  useEffect(() => {
    const el = ref.current;
    const c = el?.getContext("2d");
    if (!el || !c) return;
    let [frame, last, w, h] = [0, 0, 0, 0];
    const draw = (t: number) => {
      c.clearRect(0, 0, w, h);
      paint(c, w, h, t / 1000);
    };
    const fit = () => {
      const scale = window.devicePixelRatio || 1;
      [w, h] = [el.clientWidth, el.clientHeight];
      [el.width, el.height] = [w * scale, h * scale];
      c.scale(scale, scale);
      c.fillStyle = getComputedStyle(el).color;
      draw(last);
    };
    const watch = new ResizeObserver(fit);
    watch.observe(el);
    // the scheme changed: read the colour again (a new look, accent or ground starts this effect again)
    const looks = new MutationObserver(() => requestAnimationFrame(fit));
    looks.observe(document.documentElement, { attributes: true, attributeFilter: ["data-mantine-color-scheme"] });
    const step = (t: number) => {
      frame = requestAnimationFrame(step);
      if (t - last < 1000 / fps) return;
      last = t;
      draw(t);
    };
    if (!still) frame = requestAnimationFrame(step);
    return () => {
      watch.disconnect();
      looks.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [paint, fps, still, theme, ground]);
  return <canvas ref={ref} className="zk-fill" />;
}

/** Squares that breathe, each at its own pace, most of them faint. */
const gridPaint = ({ strength, size, speed }: Draw): Paint => {
  const [side, gap] = [Math.round(4 * size), Math.round(6 * size)];
  return (c, w, h, t) => {
    const cols = Math.ceil(w / (side + gap));
    for (let i = 0; i < cols * Math.ceil(h / (side + gap)); i++) {
      const own = noise(i);
      const lit = (0.5 + 0.5 * Math.sin(t * speed * (0.5 + own * 1.6) + own * 40)) ** 2;
      c.globalAlpha = Math.min(1, (0.05 + 0.4 * lit * own) * strength);
      c.fillRect((i % cols) * (side + gap), Math.floor(i / cols) * (side + gap), side, side);
    }
  };
};
function FlickeringGrid(draw: Draw) {
  const [paint] = useState(() => gridPaint(draw));
  return <Canvas paint={paint} fps={12} still={draw.still} />;
}

/** Printed dots (ordered dithering), more of them where the pattern is denser: never more than a quarter of the area. */
const ditherPaint = ({ strength, size, speed, pattern }: Draw): Paint => {
  const cell = Math.max(3, Math.round(4 * size));
  return (c, w, h, t) => {
    const shadeAt = ditherShade(pattern, { w, h, cell }, t * speed * 1.6);
    for (let y = 0; y * cell < h; y++)
      for (let x = 0; x * cell < w; x++) {
        const shade = shadeAt(x * cell, y * cell);
        if (!dotAt(shade, x, y)) continue;
        c.globalAlpha = Math.min(DOT_MOST, (0.2 + 0.4 * shade) * strength);
        c.fillRect(x * cell, y * cell, cell / 2, cell / 2);
      }
  };
};
function Dither(draw: Draw) {
  const [paint] = useState(() => ditherPaint(draw));
  return <Canvas paint={paint} fps={14} still={draw.still} />;
}

const style = (values: Record<string, string | number>) => values as CSSProperties;

/** Beams from above, each brightening, fading and swaying at its own pace. */
const LightRays = ({ size, w }: Draw) => {
  const n = Math.min(16, Math.max(6, Math.round(w / (90 * size))));
  return (
    <>
      {Array.from({ length: n }, (_, i) => (
        <i key={i} className="zk-ray" style={style({ left: `${((i + 0.2 + spread(i) * 0.6) / n) * 100}%`, "--turn": `${24 - (i / Math.max(1, n - 1)) * 48}deg`, "--wide": `${(70 + spread(i, 0.4) * 130) * size}px`, "--at": spread(i, 0.569) })} />
      ))}
    </>
  );
};
const Ripple = ({ size }: Draw) => (
  <>
    {Array.from({ length: 8 }, (_, i) => (
      <i key={i} className="zk-ring" style={style({ "--wide": `${(190 + i * 100) * size}px`, "--i": i })} />
    ))}
  </>
);

/** A square that lights and fades, then comes back somewhere else. */
function Square({ i, cols, rows, cell }: { i: number; cols: number; rows: number; cell: number }) {
  const [round, setRound] = useState(0);
  const at = i + round * 23;
  return <i className="zk-square" onAnimationIteration={() => setRound((n) => n + 1)} style={style({ left: Math.floor(noise(at) * cols) * cell, top: Math.floor(noise(at + 0.5) * rows) * cell, "--at": spread(i, 0.37) })} />;
}
function AnimatedGrid({ size, w, h }: Draw) {
  const cell = CELL * size;
  const [cols, rows] = [Math.ceil(w / cell), Math.ceil(h / cell)];
  const n = cols * rows === 0 ? 0 : Math.min(44, Math.max(5, Math.round((cols * rows) / 8)));
  return (
    <>
      <i className="zk-lines" />
      {Array.from({ length: n }, (_, i) => (
        <Square key={i} i={i} cols={cols} rows={rows} cell={cell} />
      ))}
    </>
  );
}

const TRAIL = 10;
/** Squares light under the pointer as it crosses the parent and fade behind it. Left alone, a light wanders by itself. */
function InteractiveGrid({ size, speed, still }: Draw) {
  const ref = useRef<HTMLElement>(null);
  const [lit, setLit] = useState<{ id: string; x: number; y: number }[]>([]);
  useEffect(() => {
    const ground = ref.current?.closest(".zk-back")?.parentElement;
    if (!ground || still) return;
    const cell = CELL * size;
    let [col, row, steps, touched] = [2, 1, 0, -Infinity];
    const light = () => {
      const [x, y] = [col * cell, row * cell];
      const id = `${x}.${y}`;
      setLit((all) => (all.at(-1)?.id === id ? all : [...all.filter((s) => s.id !== id), { id, x, y }].slice(-TRAIL)));
    };
    // on the window: behind a whole page, the pointer is always over something in front of it
    const move = (e: globalThis.PointerEvent) => {
      const box = ground.getBoundingClientRect();
      if (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom) return;
      [col, row, touched] = [Math.floor((e.clientX - box.left) / cell), Math.floor((e.clientY - box.top) / cell), performance.now()];
      light();
    };
    const wander = () => {
      const [cols, rows] = [Math.floor(ground.clientWidth / cell), Math.floor(ground.clientHeight / cell)];
      if (cols < 1 || rows < 1 || performance.now() - touched < 1500) return;
      steps += 1;
      const turn = spread(steps, 0.618);
      // mostly along, now and then up or down, and back in from the other side
      if (turn < 0.62) col += 1;
      else if (turn < 0.81) row += 1;
      else row -= 1;
      [col, row] = [(col + cols) % cols, (row + rows) % rows];
      light();
    };
    const timer = setInterval(wander, 210 / Math.max(speed, 0.1));
    window.addEventListener("pointermove", move);
    return () => {
      clearInterval(timer);
      window.removeEventListener("pointermove", move);
    };
  }, [size, speed, still]);
  return (
    <>
      <i ref={ref} className="zk-lines" />
      {lit.map((s) => (
        <i key={s.id} className="zk-square" data-touch="" style={{ left: s.x, top: s.y }} />
      ))}
    </>
  );
}

const DRAW = { flickering_grid: FlickeringGrid, dither: Dither, light_rays: LightRays, ripple: Ripple, animated_grid: AnimatedGrid, interactive_grid: InteractiveGrid };

/** A piece's own moving background; nothing while the app has one behind every page. */
export function Backdrop(settings: BackdropSettings) {
  return useAppBackdrop() ? null : <Drawn {...settings} />;
}

function Drawn({ kind, pattern = "dunes", strength = "medium", size = "medium", speed = "slow" }: BackdropSettings) {
  const level = useMotionLevel();
  const ref = useRef<HTMLDivElement>(null);
  const seen = useSeen(ref);
  const { w, h } = useSize(ref);
  const bold = useGround() === "bold";
  const still = !seen || speed === "still" || motionOff(level);
  const Drawing = DRAW[kind];
  const set = { pattern, strength: STRENGTH[strength] * (bold ? ON_BOLD : 1), size: SIZE[size], speed: SPEED[speed], still, w, h };
  return (
    <div ref={ref} className="zk-back" data-kind={kind} data-pattern={kind === "dither" ? pattern : undefined} data-still={still || undefined} style={style({ "--s": set.strength, "--cell": `${CELL * set.size}px`, "--pace": `${3.6 / (set.speed || 1)}s` })} aria-hidden>
      {/* a changed setting starts the drawing over */}
      <Drawing key={`${kind}:${pattern}:${strength}:${size}:${speed}:${bold}`} {...set} />
    </div>
  );
}
