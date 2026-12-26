// Six moving backgrounds in the ground's own colour, each filling its positioned parent behind the content. They follow
// Magic UI's patterns of the same names (MIT), redrawn small: two canvases, the rest CSS. Out of sight, at the look's
// `none` level, with reduced motion or at `still` they hold one frame.
import { useMantineTheme } from "@mantine/core";
import { useEffect, useRef, useState, type CSSProperties, type RefObject } from "react";
import { motionOff, useMotionLevel } from "../motion";
import { useGround } from "./Ground";

export const BACKDROPS = ["flickering_grid", "dither", "light_rays", "ripple", "animated_grid", "interactive_grid"] as const;
export type BackdropKind = (typeof BACKDROPS)[number];
export type BackdropSettings = { kind: BackdropKind; strength?: "soft" | "medium" | "strong"; size?: "small" | "medium" | "large"; speed?: "still" | "slow" | "lively" };

const STRENGTH = { soft: 0.6, medium: 1, strong: 1.5 };
const SIZE = { small: 0.75, medium: 1, large: 1.5 };
const SPEED = { still: 0, slow: 0.6, lively: 1.4 };
type Draw = { strength: number; size: number; speed: number; still: boolean };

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

/** A value from 0 to 1 that looks random and is the same every time for the same `n`. */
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
      const own = spread(i + Math.floor(i / cols) * 7.3);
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

const BAYER = [0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5];
/** Printed dots (ordered dithering) over slow dunes. */
const ditherPaint = ({ strength, size, speed }: Draw): Paint => {
  const cell = Math.max(3, Math.round(4 * size));
  return (c, w, h, t) => {
    const go = t * speed * 0.35;
    for (let y = 0; y * cell < h; y++)
      for (let x = 0; x * cell < w; x++) {
        const [u, v] = [(x * cell) / 260, (y * cell) / 260];
        const dune = 0.5 + 0.5 * Math.sin(v * 5.2 + Math.sin(u * 1.7 + go) * 1.6 + go * 0.7);
        const shade = dune * dune * (0.25 + 0.75 * ((y * cell) / h));
        if (shade * 16 <= (BAYER[(y % 4) * 4 + (x % 4)] ?? 0) + 0.5) continue;
        c.globalAlpha = Math.min(1, (0.16 + 0.34 * shade) * strength);
        c.fillRect(x * cell, y * cell, cell / 2, cell / 2);
      }
  };
};
function Dither(draw: Draw) {
  const [paint] = useState(() => ditherPaint(draw));
  return <Canvas paint={paint} fps={14} still={draw.still} />;
}

const style = (values: Record<string, string | number>) => values as CSSProperties;

const LightRays = ({ size }: Draw) => (
  <>
    {Array.from({ length: 7 }, (_, i) => (
      <i key={i} className="zk-ray" style={style({ left: `${6 + i * 14 + spread(i) * 6}%`, "--turn": `${-18 + spread(i, 0.569) * 36}deg`, "--wide": `${(90 + spread(i, 0.4) * 120) * size}px`, "--at": spread(i) })} />
    ))}
  </>
);
const Ripple = ({ size }: Draw) => (
  <>
    {Array.from({ length: 7 }, (_, i) => (
      <i key={i} className="zk-ring" style={style({ "--wide": `${(190 + i * 110) * size}px`, "--i": i })} />
    ))}
  </>
);
const AnimatedGrid = ({ size }: Draw) => (
  <>
    <i className="zk-lines" />
    {Array.from({ length: 22 }, (_, i) => (
      <i key={i} className="zk-square" style={style({ left: `${Math.floor(spread(i) * 32) * 46 * size}px`, top: `${Math.floor(spread(i, 0.5698) * 14) * 46 * size}px`, "--at": spread(i, 0.37) })} />
    ))}
  </>
);
/** Squares light under the pointer as it crosses the parent, and fade behind it. */
function InteractiveGrid({ size, still }: Draw) {
  const ref = useRef<HTMLElement>(null);
  const [lit, setLit] = useState<{ id: string; x: number; y: number }[]>([]);
  useEffect(() => {
    const ground = ref.current?.closest(".zk-back")?.parentElement;
    if (!ground || still) return;
    const side = 46 * size;
    const move = (e: globalThis.PointerEvent) => {
      const box = ground.getBoundingClientRect();
      const [x, y] = [Math.floor((e.clientX - box.left) / side) * side, Math.floor((e.clientY - box.top) / side) * side];
      const id = `${x}.${y}`;
      setLit((all) => (all.at(-1)?.id === id ? all : [...all.filter((s) => s.id !== id), { id, x, y }].slice(-9)));
    };
    ground.addEventListener("pointermove", move);
    return () => ground.removeEventListener("pointermove", move);
  }, [size, still]);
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

export function Backdrop({ kind, strength = "medium", size = "medium", speed = "slow" }: BackdropSettings) {
  const level = useMotionLevel();
  const ref = useRef<HTMLDivElement>(null);
  const seen = useSeen(ref);
  const still = !seen || speed === "still" || motionOff(level);
  const Drawing = DRAW[kind];
  const set = { strength: STRENGTH[strength], size: SIZE[size], speed: SPEED[speed], still };
  return (
    <div ref={ref} className="zk-back" data-kind={kind} data-still={still || undefined} style={style({ "--s": set.strength, "--cell": `${46 * set.size}px`, "--pace": `${6 / (set.speed || 1)}s` })} aria-hidden>
      {/* a changed setting starts the drawing over */}
      <Drawing key={`${kind}:${strength}:${size}:${speed}`} {...set} />
    </div>
  );
}
