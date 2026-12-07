// The motion system's script side (S3-37). Everything that moves does so in CSS (motion.css) from
// the --zm-* tokens ZmProvider sets; script only decides *whether* to move (the level, reduced
// motion) for the two things CSS can't do: count a number up and start a View Transition.
import { createContext, useCallback, useContext, useMemo, type CSSProperties, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { DEFAULT_MOTION, motionCssVariables, type MotionLevel } from "./theme";

const MotionContext = createContext<MotionLevel>(DEFAULT_MOTION);

/** Gives `ZmProvider`'s level to scripts (Num, view transitions). */
export const MotionProvider = MotionContext.Provider;

/** The level for what's inside: the dev gallery shows each one side by side. */
export function MotionScope({ level, children }: { level: MotionLevel; children: ReactNode }) {
  const style = useMemo(() => motionCssVariables(level) as CSSProperties, [level]);
  return (
    <MotionContext.Provider value={level}>
      <div data-zm-motion={level} style={style}>
        {children}
      </div>
    </MotionContext.Provider>
  );
}

/** The level ZmProvider (or the nearest MotionScope) set; `prefers-reduced-motion` isn't applied here. */
export function useMotionLevel(): MotionLevel {
  return useContext(MotionContext);
}

export function prefersReducedMotion(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** True when nothing may move: the `none` level, or the person asked their system for less motion. */
export function motionOff(level: MotionLevel): boolean {
  return level === "none" || prefersReducedMotion();
}

/**
 * Runs a state change (a navigation, a row opening a page) inside a View Transition, so the old
 * page cross-fades into the new one (`::view-transition-*` in motion.css). Browsers without the API,
 * the `none` level and reduced motion just run it.
 */
export function useViewTransition(): (update: () => void) => void {
  const level = useMotionLevel();
  return useCallback(
    (update: () => void) => {
      if (typeof document.startViewTransition !== "function" || motionOff(level)) {
        update();
        return;
      }
      // the new page must be in the DOM when the callback returns: React renders it synchronously
      const transition = document.startViewTransition(() => flushSync(update));
      // a transition another one interrupts is skipped, and its promise rejects: the page still changed
      transition.ready.catch(() => {});
    },
    [level],
  );
}
