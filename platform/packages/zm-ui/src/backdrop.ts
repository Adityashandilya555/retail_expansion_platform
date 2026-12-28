// The app's one moving background (D19c), behind every page: the names of what may be chosen, and which one is on.
import { createContext, useContext } from "react";

export const BACKDROPS = ["flickering_grid", "dither", "light_rays", "ripple", "animated_grid", "interactive_grid"] as const;
export type BackdropKind = (typeof BACKDROPS)[number];
/** What the dithered one shows. The first nine fill any area, the last eight are pictures that want an empty one. */
export const DITHER_PATTERNS = [
  "dunes", "waves", "clouds", "ridgeline", "contour", "glow", "aurora", "horizon", "veil",
  "sunset", "planet", "moonrise", "orbit", "meridian", "eclipse", "corona", "orb",
] as const;
export type DitherPattern = (typeof DITHER_PATTERNS)[number];

/** Every name for each setting, as `Backdrop` in the workflow's schema. */
export const BACKDROP_NAMES = {
  kind: BACKDROPS,
  scene: DITHER_PATTERNS,
  speed: ["still", "slow", "lively"],
  strength: ["soft", "medium", "strong"],
  size: ["small", "medium", "large"],
} as const;
type Names = typeof BACKDROP_NAMES;
/** One of them and how it is drawn; what isn't said is as `BACKDROP_DEFAULTS`. */
export type BackdropPick = { kind: BackdropKind } & { [K in Exclude<keyof Names, "kind">]?: Names[K][number] };
/** What a person picks: one of them, or none though the client has one. */
export type BackdropChoice = BackdropPick | "none";
export const BACKDROP_DEFAULTS = { scene: "dunes", speed: "slow", strength: "medium", size: "large" } as const satisfies Partial<BackdropPick>;

/** The choice in what was saved; null for none made or a background this build doesn't know. Other names it doesn't know are left out. */
export function backdropOf(value: unknown): BackdropChoice | null {
  if (value === "none") return value;
  const said = (value ?? {}) as Record<string, unknown>;
  const known = Object.entries(BACKDROP_NAMES).filter(([key, names]) => (names as readonly unknown[]).includes(said[key]));
  const pick = Object.fromEntries(known.map(([key]) => [key, said[key]])) as BackdropPick;
  return pick.kind ? pick : null;
}
/** The choice kept in this browser, as JSON. */
export function storedBackdrop(raw: string | null): BackdropChoice | null {
  try {
    return backdropOf(JSON.parse(raw ?? "null"));
  } catch {
    return null;
  }
}
/** "Light rays" */
export const nameLabel = (name: string) => (name.charAt(0).toUpperCase() + name.slice(1)).replaceAll("_", " ");

const Behind = createContext<BackdropPick | null>(null);
export const BackdropProvider = Behind.Provider;
/** The background behind the app's pages; null when it has none. With one, nothing on a page draws its own. */
export const useAppBackdrop = () => useContext(Behind);
