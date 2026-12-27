import { useCallback, useEffect, useRef, useState } from "react";
import { motionOff, useMotionLevel } from "../motion";

/** A light that runs once around the edge of its (positioned) parent. `run` counts the rounds: none at 0. */
export function Beam({ run }: { run: number }) {
  return run > 0 ? <span key={run} className="zk-beam" aria-hidden /> : null;
}

/** Counts a round when the element first comes into view and on each `again()`; never when nothing may move. */
export function useRounds<T extends Element>(onArrival = true) {
  const level = useMotionLevel();
  const ref = useRef<T>(null);
  const [run, setRun] = useState(0);
  const again = useCallback(() => {
    if (!motionOff(level)) setRun((n) => n + 1);
  }, [level]);
  useEffect(() => {
    const el = ref.current;
    if (!el || !onArrival || typeof IntersectionObserver !== "function") return;
    const watch = new IntersectionObserver(([entry]) => {
      if (!entry?.isIntersecting) return;
      watch.disconnect();
      again();
    });
    watch.observe(el);
    return () => watch.disconnect();
  }, [onArrival, again]);
  return { ref, run, again };
}
