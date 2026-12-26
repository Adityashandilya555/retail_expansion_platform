// What the dithered background can show: 17 patterns after Magic UI's Dither (MIT), worked out again for a small canvas.
// Each gives the shade of a dot, 0 (none) to 1 (as dense as it gets), for a place and a time; Backdrop.tsx draws the dots
// in the ground's own colour. The first nine fill any area, the last eight are pictures that want an empty one.
export const DITHER_PATTERNS = [
  "dunes", "waves", "clouds", "ridgeline", "contour", "glow", "aurora", "horizon", "veil",
  "sunset", "planet", "moonrise", "orbit", "meridian", "eclipse", "corona", "orb",
] as const;
export type DitherPattern = (typeof DITHER_PATTERNS)[number];

/** The area in pixels and the distance between two dots. */
export type DitherView = { w: number; h: number; cell: number };
/** The shade at a place, from the top left in pixels. */
type Shade = (x: number, y: number) => number;
type Pattern = (view: DitherView, t: number) => Shade;

const { abs, cos, exp, floor, hypot, max, min, sin } = Math;
const TURN = Math.PI * 2;

/** A value from 0 to 1 that looks random and is the same every time for the same `n`. */
export const noise = (n: number) => {
  const v = sin(n * 127.1 + 311.7) * 43758.5453;
  return v - floor(v);
};
const RANDOM = Float32Array.from({ length: 256 }, (_, i) => noise(i));
/** 0 to 255 shuffled, by other numbers than `RANDOM`: by its own, neighbours would come out alike. */
const ORDER = Uint8Array.from([...RANDOM.keys()].sort((a, b) => noise(a + 500) - noise(b + 500)));
const corner = (x: number, y: number) => RANDOM[ORDER[((ORDER[x & 255] ?? 0) + y) & 255] ?? 0] ?? 0;
const ease = (t: number) => t * t * (3 - 2 * t);
/** 0 before `a`, 1 after `b`, smooth between; `a` may be the larger. */
const step = (a: number, b: number, x: number) => ease(min(1, max(0, (x - a) / (b - a))));
/** Soft hills between 0 and 1, `octaves` finer ones on top of each other. */
function hills(x: number, y: number, octaves = 4): number {
  let [sum, size, all] = [0, 1, 0];
  for (let o = 0; o < octaves; o++) {
    const [ix, iy] = [floor(x), floor(y)];
    const [fx, fy] = [ease(x - ix), ease(y - iy)];
    const top = corner(ix, iy) + (corner(ix + 1, iy) - corner(ix, iy)) * fx;
    const low = corner(ix, iy + 1) + (corner(ix + 1, iy + 1) - corner(ix, iy + 1)) * fx;
    sum += (top + (low - top) * fy) * size;
    all += size;
    size /= 2;
    x = x * 2 + 17.3;
    y = y * 2 + 9.1;
  }
  return sum / all;
}
/** A slow function worked out every `gap` pixels and drawn out between: hills for each dot would be too much work. */
function sparse({ w, h }: DitherView, gap: number, of: Shade): Shade {
  const cols = Math.ceil(w / gap) + 3;
  const at = Float32Array.from({ length: cols * (Math.ceil(h / gap) + 3) }, (_, i) => of((i % cols) * gap, floor(i / cols) * gap));
  return (x, y) => {
    const [ix, iy] = [floor(x / gap), floor(y / gap)];
    const [fx, fy] = [x / gap - ix, y / gap - iy];
    const i = iy * cols + ix;
    const [a = 0, b = 0, c = 0, d = 0] = [at[i], at[i + 1], at[i + cols], at[i + cols + 1]];
    const top = a + (b - a) * fx;
    return top + (c + (d - c) * fx - top) * fy;
  };
}
/** The side pictures are drawn to: a wide band is measured by its height. */
const side = ({ w, h }: DitherView) => min(w, h * 1.35);
const swing = (t: number, seconds: number) => sin((TURN * t) / seconds);

const PATTERNS: Record<DitherPattern, Pattern> = {
  /** Crests that travel along the wind. */
  dunes: (v, t) => {
    const unit = max(v.h, 380);
    const wave = sparse(v, 16, (x, y) => ((x * 0.38 + y * 0.92) / unit + hills((x * 0.9) / unit, (y * 0.9) / unit + 2) * 1.1) * 6.2 + t * 0.16);
    const amount = sparse(v, 24, (x, y) => (0.55 + 0.45 * step(0.3, 0.7, hills((x * 0.8) / unit + 30, (y * 0.8) / unit, 3))) * (0.45 + 0.55 * (y / v.h)));
    return (x, y) => {
      const f = wave(x, y) % 1;
      return amount(x, y) * (0.08 + 0.72 * step(0, 0.78, f) * step(1, 0.8, f) + 0.35 * step(0.6, 0.8, f) * step(0.88, 0.8, f));
    };
  },
  /** Slow slanted swells. */
  waves: (v, t) =>
    sparse(v, 8, (x, y) => {
      const warp = hills(x / 360 + t * 0.05, y / 360 + t * 0.03);
      return (0.5 + 0.5 * sin(x / 36 + y / 54 + warp * 6 - t * 0.7)) ** 3 * (0.4 + 0.6 * (1 - y / v.h)) + 0.12 * warp;
    }),
  /** Clouds that drift over the whole area. */
  clouds: (v, t) => sparse(v, 10, (x, y) => step(0.3, 0.76, hills(x / 210 + t * 0.12, y / 210 + t * 0.04)) * (0.35 + 0.85 * hills(x / 80 - t * 0.06, y / 80))),
  /** Four mountain ridges, the near ones faster, under a pale sky. */
  ridgeline: (v, t) => {
    const cols = Math.ceil(v.w / v.cell) + 2;
    const ridges = [0.42, 0.56, 0.71, 0.86].map((base, i) =>
      Float32Array.from({ length: cols }, (_, c) => (base - (0.24 - i * 0.03) * (hills(((c * v.cell) / v.h) * (1.5 + i * 0.5) + t * 0.05 * (i + 1) + 7.7 * i, 3.1 * i, 5) - 0.5) * 2) * v.h),
    );
    return (x, y) => {
      const c = Math.round(x / v.cell);
      for (let i = 3; i >= 0; i--) {
        const under = y - (ridges[i]?.[c] ?? 0);
        if (under >= 0) return under < v.cell * 1.5 ? 0.95 : (0.62 - i * 0.15) * (1 - 0.75 * step(0, v.h * 0.26, under));
      }
      return 0.04 + 0.3 * step(0.1, 0.5, y / v.h);
    };
  },
  /** The lines of a height map, creeping uphill. */
  contour: (v, t) => {
    const unit = max(v.h, 320);
    const height = sparse(v, 12, (x, y) => {
      const [q, r] = [(x * 1.1) / unit, (y * 1.1) / unit];
      return hills(q * 1.1 + hills(q + 4, r, 3) * 0.9, r * 1.1 + hills(q, r + 9, 3) * 0.9) * 15 + t * 0.22;
    });
    return (x, y) => {
      const level = floor(height(x, y));
      const line = level !== floor(height(x + v.cell, y)) || level !== floor(height(x, y + v.cell));
      return line ? 0.95 : 0.05 + 0.055 * (((level % 6) + 6) % 6);
    };
  },
  /** One soft light that breathes and wanders a little. */
  glow: (v, t) => {
    const [cx, cy, r] = [v.w * (0.5 + 0.06 * sin(t * 0.4)), v.h * (0.5 + 0.08 * cos(t * 0.33)), min(v.w, v.h) * (0.6 + 0.1 * sin(t * 0.9))];
    return sparse(v, 10, (x, y) => {
      const d = hypot(x - cx, y - cy) / r;
      return exp(-1.7 * d * d) * (0.55 + 0.5 * hills(x / 170 + t * 0.1, y / 170 - t * 0.08)) + 0.1 * exp(-d);
    });
  },
  /** Curtains of light hanging from the top. */
  aurora: (v, t) =>
    sparse(v, 6, (x, y) => {
      const sway = hills(x / 600, t * 0.16);
      const over = 1 - y / v.h - (0.42 + 0.7 * (sway - 0.5));
      const rays = step(0.3, 0.75, hills(x / 70 + sway * 6, y / 900 + t * 0.24));
      return (over > 0 ? exp(-over * 3) : exp(over * 18)) * (0.2 + 0.8 * rays) * (0.55 + 0.5 * hills(x / 40 - t * 0.3, 3));
    }),
  /** A low sun on the bottom edge, haze rising from it. */
  horizon: (v, t) => {
    const r = max(min(v.w * 0.42, v.h * 0.8), 90);
    return sparse(v, 6, (x, y) => {
      const up = v.h - y;
      const [dx, dy] = [(x - v.w / 2) / (1.25 * r), (up + 0.15 * r) / r];
      const rim = hypot(dx, dy) * (1 + 0.14 * (hills(Math.atan2(dy, dx) * 1.8, t * 0.08) - 0.5));
      const haze = step(0.25, 0.95, 0.5 + 0.5 * sin(Math.log(1 + (7 * up) / r) * 8 - t * 0.9 + hills(x / 320, t * 0.06) * 2.4)) * exp((-1.9 * up) / r) * 0.5;
      return (exp(-3.4 * max(rim - 0.42, 0)) * 0.78 * (1 + haze) + haze * 0.35) * step(0, 0.2, x / v.w) * step(1, 0.8, x / v.w);
    });
  },
  /** Slanted shafts of light, sliding past each other. */
  veil: (v, t) => {
    const shafts = [[0.12, 0.045, 0.5, 1], [0.34, 0.1, 0.42, -1], [0.55, 0.035, 0.7, 2], [0.74, 0.075, 0.45, -1.4], [0.93, 0.05, 0.6, 1.2]] as const;
    return sparse(v, 8, (x, y) => {
      const along = (x + y * 0.36) / (v.w + v.h * 0.36);
      const dark = shafts.reduce((all, [at, wide, strong, way]) => all * (1 - strong * exp(-(((along - at - 0.05 * way * swing(t, 12)) / wide) ** 2))), 1);
      return (1 - dark) * (1 - 0.6 * (y / v.h));
    });
  },

  /** A slatted sun going down over still water. */
  sunset: (v, t) => {
    const m = side(v);
    const [cx, sea, r] = [v.w / 2, v.h * 0.78, m * 0.34];
    const cy = sea - r * (0.4 + 0.12 * swing(t, 14));
    return (x, y) => {
      const d = hypot(x - cx, y - cy);
      if (y >= sea) {
        const down = (y - sea) / (v.h - sea);
        const glint = abs(x - cx) < r * (1 - down * 0.5) && sin((y - sea) / 5 + (y - sea) ** 1.2 * 0.02 - t * 1.4) > 0.35;
        return (0.22 + (glint ? 0.5 : 0)) * (1 - 0.75 * down);
      }
      const sky = 0.42 * step(sea * 0.25, sea, y) ** 2 + 0.16 * exp(-max(d - r, 0) / (r * 0.7));
      if (d >= r) return sky;
      const low = (y - cy) / r;
      return low > 0 && (low * 9 + t * 0.25) % 1 < 0.2 + low * 0.35 ? 0.06 : 0.98 - 0.36 * step(-1, 0.6, low);
    };
  },
  /** The lit edge of a huge planet. */
  planet: (v, t) => {
    const m = side(v);
    const r = max(v.w, m) * 1.1;
    const [cx, cy] = [v.w * 0.62, v.h * (0.6 - 0.035 * swing(t, 14)) + r];
    const sun = -Math.PI / 2 - 0.35 + 0.5 * swing(t, 18);
    return (x, y) => {
      const edge = hypot(x - cx, y - cy) - r;
      if (edge >= 0) return 0.5 * exp(-edge / (v.h * 0.13)) + 0.12 * step(0, 1, y / v.h);
      const light = 0.5 + 0.5 * cos((Math.atan2(y - cy, x - cx) - sun) * 2.4);
      return 0.03 + light * (0.95 * exp(edge / (v.h * 0.03)) + 0.22 * exp(edge / (v.h * 0.25)));
    };
  },
  /** A crescent over a sea that glitters. */
  moonrise: (v, t) => {
    const [r, sea] = [side(v) * 0.17, v.h * 0.8];
    const [cx, cy] = [v.w * 0.62 + r * 0.4 * swing(t, 24), v.h * (0.4 + 0.02 * swing(t, 10))];
    return (x, y) => {
      if (y >= sea) {
        const down = (y - sea) / (v.h - sea);
        const path = abs(x - cx) < r * (0.7 + down * 0.8) * (1 - 0.3 * sin(down * 22 + t * 1.6) ** 2);
        return (0.3 + (path && sin((y - sea) / 5 + t * 1.6 + sin(x / 60) * 0.6) > 0.1 ? 0.6 : 0)) * (1 - 0.7 * down);
      }
      const d = hypot(x - cx, y - cy);
      const sky = 0.3 * step(v.h * 0.2, sea, y) ** 2 + 0.24 * exp(-max(d - r, 0) / (r * 1.4));
      return d < r && hypot(x - cx + r * 0.42, y - cy + r * 0.22) >= r * 0.92 ? 0.98 : sky;
    };
  },
  /** A wide ring that breathes. */
  orbit: (v, t) => {
    const [cx, cy, m] = [v.w / 2, v.h * 1.12, max(v.w * 0.5, v.h)];
    const r = m * (0.86 + 0.05 * swing(t, 10));
    return (x, y) => {
      const off = (hypot(x - cx, y - cy) - r) / m;
      return 0.42 * exp(-((off / 0.2) ** 2)) + 0.55 * exp(-((off / 0.03) ** 2));
    };
  },
  /** Three slanted bars, swaying. */
  meridian: (v, t) => {
    const unit = side(v) * 0.2;
    const first = v.w * 0.55 + unit * 0.8 * swing(t, 9);
    return (x, y) => {
      const u = x * 0.87 + y * 0.5;
      const bar = max(...[0.9, 0.6, 0.36].map((lit, k) => lit * (1 - step(unit * 0.42, unit * 0.52, abs(u - first - k * unit * 1.5)))));
      return bar * (0.25 + 0.75 * step(0, 1, y / v.h));
    };
  },
  /** A disc and the shadow that crosses it. */
  eclipse: (v, t) => {
    const r = side(v) * 0.32;
    const [cx, cy, ox] = [v.w * 0.62, v.h * 0.52, r * (0.3 + 0.36 * swing(t, 10))];
    return (x, y) => {
      const d = hypot(x - cx, y - cy);
      const disc = 1 - step(r * 0.98, r * 1.02, d);
      return disc * (0.1 + 0.86 * step(r * 0.8, r * 1.08, hypot(x - cx - ox, y - cy + r * 0.12)) * (0.55 + 0.45 * step(cy + r, cy - r, y))) + (1 - disc) * 0.4 * exp(-(((d - r) / (r * 0.55)) ** 2));
    };
  },
  /** Light around a dark disc. */
  corona: (v, t) => {
    const r = side(v) * 0.24;
    const [cx, cy, wide] = [v.w / 2, v.h * 0.5, r * (0.62 + 0.24 * swing(t, 7))];
    // by direction, taken round a circle so that it meets itself
    const rays = sparse(v, 8, (x, y) => {
      const d = hypot(x - cx, y - cy) + 1;
      return 0.35 + 1.4 * hills(((x - cx) / d) * 2.2 + 20 + t * 0.12, ((y - cy) / d) * 2.2 + 20 + t * 0.3, 3);
    });
    return (x, y) => {
      const off = hypot(x - cx, y - cy) - r;
      return off > 0 ? 0.92 * exp(-off / (wide * rays(x, y))) : 0.8 * exp(off / (r * 0.04));
    };
  },
  /** A ball lit from a side that slowly changes. */
  orb: (v, t) => {
    const r = side(v) * 0.4;
    const [cx, cy, a] = [v.w * 0.64, v.h * 0.55, (TURN * t) / 12];
    const [lx, ly, lz] = [-0.55 + 0.3 * cos(a), -0.5 + 0.25 * sin(a), 0.62];
    const long = hypot(lx, ly, lz);
    return (x, y) => {
      const [dx, dy] = [(x - cx) / r, (y - cy) / r];
      const far = dx * dx + dy * dy;
      if (far >= 1) return 0;
      const light = max(0, (dx * lx + dy * ly + Math.sqrt(1 - far) * lz) / long);
      const back = max(0, -(dx * lx + dy * ly) / Math.sqrt(far + 1e-9));
      return min(1, max(0.03 + 0.95 * light ** 1.6, 0.6 * back * exp((Math.sqrt(far) - 1) / 0.05)));
    };
  },
};

/** The shade of every place at time `t`, never below 0 or above 1. */
export function ditherShade(pattern: DitherPattern, view: DitherView, t: number): Shade {
  const shade = PATTERNS[pattern](view, t);
  return (x, y) => min(1, max(0, shade(x, y)));
}

/** The strongest a dot is drawn. A dot fills a quarter of its place, so words read on the densest part of any look (kit.test.tsx). */
export const DOT_MOST = 0.72;

const HALF = [0, 2, 3, 1];
/** Each place of an 8 by 8 tile and the shade from which it has a dot: spread out evenly, so a shade looks even. */
const TILE = Float32Array.from({ length: 64 }, (_, i) => {
  const [x, y] = [i % 8, i >> 3];
  let v = 0;
  for (const bit of [0, 1, 2]) v = v * 4 + (HALF[((y >> bit) & 1) * 2 + ((x >> bit) & 1)] ?? 0);
  return (v + 0.5) / 64;
});
/** Whether the dot at column `col`, row `row` is there at this shade. */
export const dotAt = (shade: number, col: number, row: number) => shade > (TILE[(row & 7) * 8 + (col & 7)] ?? 1);
