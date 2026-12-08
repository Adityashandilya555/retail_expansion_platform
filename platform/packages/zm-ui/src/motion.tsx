// The motion system's script side (S3-37). Everything that moves does so in CSS (motion.css) from
// the --zm-* tokens ZmProvider sets; script only decides *whether* to move (the level, reduced
// motion) for the two things CSS can't do: count a number up and start a View Transition.
import {
  createContext,
  startTransition,
  useCallback,
  useContext,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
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

/** The longest the browser holds the old page's snapshot waiting for the new one (a route that
 * suspends): rendering is paused meanwhile, so past this the transition shows whatever is there. */
const MAX_UPDATE_MS = 500;

/**
 * Runs a state change (a navigation, a row opening a page) inside a View Transition, so the old
 * page cross-fades into the new one (`::view-transition-*` in motion.css). Browsers without the API,
 * the `none` level and reduced motion just run it.
 *
 * The browser takes the "new" snapshot when the update callback's promise settles, so that promise
 * waits for React to commit the update. react-router renders a navigation in a transition
 * (`startTransition`), which `flushSync` doesn't flush: the update and a counter bump run in one
 * transition here, and the commit that applies the counter is the one that put the new page in the
 * DOM. If this component unmounts (a row click leaving its table's page), that commit did too.
 */
export function useViewTransition(): (update: () => void) => void {
  const level = useMotionLevel();
  const [commits, setCommits] = useState(0);
  const waiting = useRef<(() => void)[]>([]);
  const settle = useCallback(() => {
    const done = waiting.current;
    waiting.current = [];
    for (const resolve of done) resolve();
  }, []);
  useLayoutEffect(settle, [commits, settle]);
  useLayoutEffect(() => settle, [settle]);

  return useCallback(
    (update: () => void) => {
      if (typeof document.startViewTransition !== "function" || motionOff(level)) {
        update();
        return;
      }
      const transition = document.startViewTransition(
        () =>
          new Promise<void>((resolve) => {
            waiting.current.push(resolve);
            setTimeout(resolve, MAX_UPDATE_MS);
            startTransition(() => {
              update();
              setCommits((c) => c + 1);
            });
          }),
      );
      // a transition another one interrupts is skipped, and its promises reject: the page still changed
      transition.ready.catch(() => {});
      transition.finished.catch(() => {});
    },
    [level],
  );
}
