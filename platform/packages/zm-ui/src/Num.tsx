import { Text } from "@mantine/core";
import { useEffect, useRef } from "react";
import { motionOff, useMotionLevel } from "./motion";
import { MOTION } from "./theme";

/** Indian grouping (12,34,567); `currency` adds ₹. Empty values render as an em dash. */
export function formatNum(value: number | null | undefined, { currency = false, decimals = 0 } = {}): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return new Intl.NumberFormat("en-IN", {
    style: currency ? "currency" : "decimal",
    currency: "INR",
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(value);
}

const isNumber = (value: number | null | undefined): value is number => typeof value === "number" && !Number.isNaN(value);
const easeOut = (k: number) => 1 - (1 - k) ** 3;

/**
 * Every number and code in mono with tabular figures (Z-Matrix kit). `animate` counts it up (from 0
 * on mount, from the old value on change) over --zm-dur-slow (S3-37). Only the drawn digits move:
 * the text is the final value from the first render, so screen readers and tests read that.
 */
export function Num({
  value,
  currency,
  decimals,
  animate = false,
}: {
  value: number | null | undefined;
  currency?: boolean;
  decimals?: number;
  animate?: boolean;
}) {
  const text = formatNum(value, { currency, decimals });
  const ref = useRef<HTMLElement>(null);
  const level = useMotionLevel();
  // the number drawn last: where the next count starts (null: nothing yet, so count from 0)
  const shown = useRef<number | null>(null);

  useEffect(() => {
    const el = ref.current;
    const from = shown.current ?? 0;
    if (!animate || !el || !isNumber(value) || from === value || motionOff(level) || typeof requestAnimationFrame !== "function") {
      shown.current = isNumber(value) ? value : null;
      return;
    }
    const draw = (n: number) => {
      shown.current = n;
      el.dataset.count = formatNum(n, { currency, decimals });
    };
    const start = performance.now();
    let frame = 0;
    const tick = (now: number) => {
      const k = Math.min(1, (now - start) / MOTION.durSlow);
      if (k >= 1) {
        shown.current = value;
        delete el.dataset.count;
        return;
      }
      draw(from + (value - from) * easeOut(k));
      frame = requestAnimationFrame(tick);
    };
    draw(from);
    frame = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(frame);
      delete el.dataset.count;
    };
  }, [value, animate, level, currency, decimals]);

  return (
    <Text component="span" ref={ref} ff="monospace" data-num="" className={animate ? "zm-num" : undefined} style={{ fontVariantNumeric: "tabular-nums" }}>
      {animate ? <span className="zm-num-value">{text}</span> : text}
    </Text>
  );
}
