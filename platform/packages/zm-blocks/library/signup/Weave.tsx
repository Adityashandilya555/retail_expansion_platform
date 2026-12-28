import { BRAND, mixHex } from "@zm/ui/kit";
import { useEffect, useRef } from "react";

const LINES = 15; // in one ribbon
const SPREAD = 0.78; // how far around the column one ribbon reaches, in radians
const STEP = 7;

/** Four ribbons, warm and cool in turn, each of fine lines that go through its colours. */
const STRANDS = [0, 1, 2, 3].flatMap((ribbon) =>
  Array.from({ length: LINES }, (_, i) => {
    const at = i / (LINES - 1);
    const [a, b, c] = ribbon % 2 ? BRAND.cool : BRAND.warm;
    return { turn: ribbon % 2 ? -1 : 1, start: (ribbon * Math.PI) / 2 + at * SPREAD, colour: at < 0.5 ? mixHex(a, b, at * 2) : mixHex(b, c, at * 2 - 1) };
  }),
);

function paint(c: CanvasRenderingContext2D, w: number, h: number, seconds: number) {
  c.clearRect(0, 0, w, h);
  const globe = Math.min(w * 0.3, h * 0.285);
  const column = globe * 0.52;
  const [x, y] = [w / 2, h / 2];
  const front: [string, Path2D][] = [];
  c.lineWidth = 1.15;
  c.globalAlpha = 0.34;
  for (const { turn, start, colour } of STRANDS) {
    const paths = [new Path2D(), new Path2D()] as const;
    let last = -1;
    for (let at = -STEP; at <= h + STEP; at += STEP) {
      const up = (at - y) / globe;
      // the column's width, opening into the globe with no corner where they meet
      const reach = column + (globe - column) * Math.exp(-(Math.abs(up / 0.92) ** 2.7));
      // warm and cool twist against each other, but all go round together, as one body
      const angle = start + turn * up * 1.5 + seconds * 0.24;
      const side = Math.cos(angle) > 0 ? 1 : 0;
      const px = x + Math.sin(angle) * reach;
      const path = paths[side];
      if (side === last) path.lineTo(px, at);
      else {
        if (last >= 0) paths[last as 0 | 1].lineTo(px, at);
        path.moveTo(px, at);
      }
      last = side;
    }
    c.strokeStyle = colour;
    c.stroke(paths[0]);
    front.push([colour, paths[1]]);
  }
  c.globalAlpha = 0.95;
  for (const [colour, path] of front) {
    c.strokeStyle = colour;
    c.stroke(path);
  }
  // a clearing for the mark and the inner circle
  const clear = c.createRadialGradient(x, y, globe * 0.6, x, y, globe);
  clear.addColorStop(0, "black");
  clear.addColorStop(1, "transparent");
  c.globalAlpha = 1;
  c.globalCompositeOperation = "destination-out";
  c.fillStyle = clear;
  c.fillRect(x - globe, y - globe, globe * 2, globe * 2);
  c.globalCompositeOperation = "source-over";
}

/** Ribbons of fine lines that run up the panel and open into a globe in its middle; one picture when `still`. */
export function Weave({ still }: { still: boolean }) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const el = ref.current;
    const c = el?.getContext("2d");
    if (!el || !c) return;
    let frame = 0;
    const draw = (now: number) => {
      paint(c, el.clientWidth, el.clientHeight, still ? 0 : now / 1000);
      if (!still) frame = requestAnimationFrame(draw);
    };
    const size = new ResizeObserver(() => {
      const scale = Math.min(window.devicePixelRatio || 1, 2);
      el.width = el.clientWidth * scale;
      el.height = el.clientHeight * scale;
      c.setTransform(scale, 0, 0, scale, 0, 0);
      cancelAnimationFrame(frame);
      draw(performance.now());
    });
    size.observe(el);
    return () => {
      size.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [still]);
  return <canvas ref={ref} className="su-weave" />;
}
