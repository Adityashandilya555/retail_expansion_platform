// The display fonts a look may use (S3-38): page titles, the hero greeting and panel titles. Inter
// (text), Plus Jakarta Sans (the default display font) and JetBrains Mono (numbers) load with the app
// (ZmProvider); every other display font is a lazy chunk, loaded only for the preset that picks it.
//
// ₹ renders in every font: a stack whose font has no ₹ glyph (DM Serif Display, Instrument Serif,
// JetBrains Mono) continues with 'Inter Variable', which is always loaded and has one, so the browser
// draws ₹ from Inter rather than from a system font. fonts.test.ts checks every stack.

export const TEXT_FONT_STACK = "'Inter Variable', system-ui, sans-serif";
export const MONO_FONT_STACK = "'JetBrains Mono Variable', 'Inter Variable', ui-monospace, monospace";

type DisplayFont = {
  /** The family name its Fontsource package declares. */
  family: string;
  generic: "sans-serif" | "serif";
  /** Absent: already loaded with the app. */
  load?: () => Promise<unknown>;
};

/** Fontsource packages, SIL OFL 1.1 each. `@fontsource-variable/*` where a variable version exists;
 * DM Serif Display and Instrument Serif have none, so they come from `@fontsource/*` at weight 400. */
export const DISPLAY_FONTS = {
  "plus-jakarta-sans": { family: "'Plus Jakarta Sans Variable'", generic: "sans-serif" },
  inter: { family: "'Inter Variable'", generic: "sans-serif" },
  fraunces: { family: "'Fraunces Variable'", generic: "serif", load: () => import("@fontsource-variable/fraunces") },
  "playfair-display": { family: "'Playfair Display Variable'", generic: "serif", load: () => import("@fontsource-variable/playfair-display") },
  "space-grotesk": { family: "'Space Grotesk Variable'", generic: "sans-serif", load: () => import("@fontsource-variable/space-grotesk") },
  figtree: { family: "'Figtree Variable'", generic: "sans-serif", load: () => import("@fontsource-variable/figtree") },
  manrope: { family: "'Manrope Variable'", generic: "sans-serif", load: () => import("@fontsource-variable/manrope") },
  "dm-serif-display": { family: "'DM Serif Display'", generic: "serif", load: () => import("@fontsource/dm-serif-display") },
  "instrument-serif": { family: "'Instrument Serif'", generic: "serif", load: () => import("@fontsource/instrument-serif") },
} satisfies Record<string, DisplayFont>;

export type DisplayFontKey = keyof typeof DISPLAY_FONTS;
export const DEFAULT_DISPLAY_FONT: DisplayFontKey = "plus-jakarta-sans";

function displayFont(key: string | undefined): DisplayFont {
  return (DISPLAY_FONTS as Record<string, DisplayFont>)[key ?? ""] ?? DISPLAY_FONTS[DEFAULT_DISPLAY_FONT];
}

/** The CSS font stack for a display font: the font, then Inter (₹ and anything else it lacks), then
 * the generic family. An unknown key (a newer release's font) draws in the default display font. */
export function displayFontStack(key: string | undefined): string {
  const font = displayFont(key);
  if (font.family === "'Inter Variable'") return TEXT_FONT_STACK;
  return `${font.family}, 'Inter Variable', ${font.generic === "serif" ? "serif" : "system-ui, sans-serif"}`;
}

const loading = new Map<string, Promise<void>>();

/** Loads a display font's files (once): only the picked preset's font reaches the browser. Resolves
 * whether or not it loaded: until it does, and if it can't, the stack falls back to Inter. */
export function loadDisplayFont(key: string | undefined): Promise<void> {
  const font = displayFont(key);
  if (!font.load) return Promise.resolve();
  let pending = loading.get(font.family);
  if (!pending) {
    pending = font.load().then(
      () => undefined,
      (error: unknown) => console.warn(`[zm-ui] couldn't load the display font ${font.family}`, error),
    );
    loading.set(font.family, pending);
  }
  return pending;
}
