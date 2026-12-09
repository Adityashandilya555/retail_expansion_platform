// The client's brand in the shell (S3-39): its logo, or until it sends one a generated mark (its
// initials on a pattern seeded by its slug, in the look's accent and neutrals), and its photos, or
// the look's own pattern where one is missing. Inline SVG and CSS only: the filler makes no request.
import { Box } from "@mantine/core";
import { useState, type CSSProperties, type ReactNode } from "react";

/** How many patterns the owner can cycle through in the console (`brand.filler_seed`). */
export const FILLER_SEEDS = 6;

/** FNV-1a: the same seed draws the same mark on every load and every machine. */
function hash(text: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

/** Up to two initials: the first letters of the first two words, else a one-word name's first two. */
export function initials(name: string): string {
  const [first = "", second] = name.match(/[\p{L}\p{N}]+/gu) ?? [];
  const letters = second ? first.charAt(0) + second.charAt(0) : first.slice(0, 2);
  return letters.toUpperCase() || "?";
}

// the look's colours, set by ZmProvider's theme (theme.ts): no colour lives here
const ACCENT = "var(--mantine-primary-color-filled)";
const SOFT = "var(--mantine-primary-color-light)";
const NEUTRAL = "var(--mantine-color-default-border)";
const INK = "var(--mantine-primary-color-contrast)";

type Pattern = (h: number) => ReactNode;

/** Six patterns on a 40 × 40 box, each varied by the seed's hash. */
const PATTERNS: Pattern[] = [
  // rings
  (h) => (
    <>
      <circle cx={8 + (h % 24)} cy={8 + ((h >> 5) % 24)} r={18} style={{ fill: "none", stroke: SOFT, strokeWidth: 6 }} />
      <circle cx={40 - (h % 16)} cy={40 - ((h >> 9) % 16)} r={10} style={{ fill: "none", stroke: NEUTRAL, strokeWidth: 3 }} />
    </>
  ),
  // stripes
  (h) => (
    <g transform={`rotate(${(h % 4) * 45} 20 20)`}>
      {[-20, -4, 12, 28, 44].map((x) => (
        <rect key={x} x={x} y={-20} width={7} height={80} style={{ fill: SOFT }} />
      ))}
    </g>
  ),
  // bauhaus quarters
  (h) => (
    <>
      <path d="M0 40 A40 40 0 0 1 40 0 L40 40 Z" transform={`rotate(${(h % 4) * 90} 20 20)`} style={{ fill: SOFT }} />
      <circle cx={10 + ((h >> 3) % 20)} cy={10} r={6} style={{ fill: NEUTRAL }} />
    </>
  ),
  // dots
  (h) => (
    <>
      {Array.from({ length: 16 }, (_, i) => (
        <circle key={i} cx={5 + (i % 4) * 10} cy={5 + Math.floor(i / 4) * 10} r={(h >> i) & 1 ? 3 : 1.5} style={{ fill: SOFT }} />
      ))}
    </>
  ),
  // sunset bands
  (h) => (
    <>
      <rect x={0} y={20 + (h % 8)} width={40} height={20} style={{ fill: SOFT }} />
      <circle cx={20} cy={20 + (h % 8)} r={11} style={{ fill: NEUTRAL }} />
    </>
  ),
  // marble blobs
  (h) => (
    <>
      <ellipse cx={h % 40} cy={(h >> 6) % 40} rx={22} ry={12} transform={`rotate(${h % 180} 20 20)`} style={{ fill: SOFT }} />
      <ellipse cx={(h >> 12) % 40} cy={(h >> 18) % 40} rx={14} ry={8} style={{ fill: NEUTRAL }} />
    </>
  ),
];

/** The generated mark: `name`'s initials on one of six patterns picked by `seed` (the client's slug)
 * and `fillerSeed`. Decorative unless given a `label`. */
export function Monogram({
  name,
  seed,
  fillerSeed = 0,
  size = 32,
  radius = 6,
  label,
}: {
  name: string;
  seed: string;
  fillerSeed?: number;
  size?: number;
  radius?: number;
  label?: string;
}) {
  const h = hash(`${seed}:${fillerSeed}`);
  const pattern = (hash(seed) + fillerSeed) % FILLER_SEEDS;
  const clip = `zm-monogram-${hash(seed) % 100000}-${fillerSeed}`;
  const letters = initials(name);
  const a11y = label ? { role: "img", "aria-label": label } : { "aria-hidden": true };
  return (
    <svg viewBox="0 0 40 40" width={size} height={size} data-pattern={pattern} {...a11y} style={{ flex: "none", display: "block" }}>
      <clipPath id={clip}>
        <rect width={40} height={40} rx={(radius * 40) / size} />
      </clipPath>
      <g clipPath={`url(#${clip})`}>
        <rect width={40} height={40} style={{ fill: ACCENT }} />
        <g opacity={0.55}>{PATTERNS[pattern]?.(h)}</g>
        <text
          x={20}
          y={21}
          textAnchor="middle"
          dominantBaseline="central"
          fontSize={letters.length > 1 ? 16 : 20}
          fontWeight={700}
          style={{ fill: INK, fontFamily: "inherit" }}
        >
          {letters}
        </text>
      </g>
    </svg>
  );
}

export type BrandLook = {
  /** The generated mark's seed: the client's slug. */
  seed: string;
  fillerSeed?: number;
  logoUrl?: string | null;
  markUrl?: string | null;
};

/** The client's logo (`variant="logo"`, wide) or square mark; the generated mark when there is
 * none or it fails to load (an expired link, say). `name` is the image's text unless `decorative`. */
export function BrandMark({
  name,
  brand,
  variant = "mark",
  size = 32,
  decorative = false,
}: {
  name: string;
  brand?: BrandLook;
  variant?: "logo" | "mark";
  size?: number;
  /** Beside the name in text: hidden from screen readers. */
  decorative?: boolean;
}) {
  const src = (variant === "logo" ? (brand?.logoUrl ?? brand?.markUrl) : brand?.markUrl) ?? null;
  const [failed, setFailed] = useState<string | null>(null);
  if (src && failed !== src) {
    const box: CSSProperties = variant === "logo" ? { height: size, maxWidth: size * 5 } : { width: size, height: size };
    return <img src={src} alt={decorative ? "" : name} onError={() => setFailed(src)} style={{ ...box, objectFit: "contain", display: "block", flex: "none" }} />;
  }
  return <Monogram name={name} seed={brand?.seed ?? name} fillerSeed={brand?.fillerSeed} size={size} label={decorative ? undefined : name} />;
}

/** A brand photo, cropped around its focal point; the look's background pattern (looks.css) when
 * it is missing or fails to load, never a broken-image icon. */
export function BrandImage({
  src,
  srcSmall,
  alt,
  focal,
  height = 240,
  radius = "md",
}: {
  src?: string | null;
  srcSmall?: string | null;
  alt: string;
  focal?: { x: number; y: number } | null;
  height?: number | string;
  radius?: string;
}) {
  const [failed, setFailed] = useState<string | null>(null);
  const shape = { height, borderRadius: `var(--mantine-radius-${radius})`, overflow: "hidden" } as const;
  if (!src || failed === src) return <Box className="zm-canvas" data-filler style={shape} aria-hidden />;
  const at = focal ? `${focal.x * 100}% ${focal.y * 100}%` : "50% 50%";
  return (
    <Box style={shape}>
      <img
        src={src}
        srcSet={srcSmall ? `${srcSmall} 800w, ${src} 1600w` : undefined}
        sizes={srcSmall ? "(max-width: 48em) 100vw, 1600px" : undefined}
        alt={alt}
        loading="lazy"
        onError={() => setFailed(src)}
        style={{ width: "100%", height: "100%", objectFit: "cover", objectPosition: at, display: "block" }}
      />
    </Box>
  );
}
