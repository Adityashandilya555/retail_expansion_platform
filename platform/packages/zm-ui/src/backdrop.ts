// The app's one moving background (D19c), behind every page: its names, and which one is on.
import { createContext, useContext } from "react";

export const BACKDROPS = ["flickering_grid", "dither", "light_rays", "ripple", "animated_grid", "interactive_grid"] as const;
export type BackdropKind = (typeof BACKDROPS)[number];
/** What a person picks: one of them, or none though the client has one. */
export type BackdropChoice = BackdropKind | "none";

export const isBackdropChoice = (value: unknown): value is BackdropChoice => value === "none" || (BACKDROPS as readonly unknown[]).includes(value);
/** "Light rays" */
export const backdropLabel = (kind: BackdropChoice) => (kind.charAt(0).toUpperCase() + kind.slice(1)).replaceAll("_", " ");

const Behind = createContext<BackdropKind | null>(null);
export const BackdropProvider = Behind.Provider;
/** The background behind the app's pages; null when it has none. With one, nothing on a page draws its own. */
export const useAppBackdrop = () => useContext(Behind);
