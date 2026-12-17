import { Text } from "@mantine/core";
import { useEffect, useRef } from "react";
import { motionOff, useMotionLevel } from "./motion";
import { MOTION } from "./theme";

/** Indian grouping (12,34,567); `currency` adds ₹; `compact` shortens for cards (S3-40): ₹1.2Cr,
 * ₹12.5L, one decimal at most. Empty values render as an em dash. */
export function formatNum(value: number | null | undefined, { currency = false, decimals = 0, compact = false } = {}): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return new Intl.NumberFormat("en-IN", {
    style: currency ? "currency" : "decimal",
    currency: "INR",
    ...(compact
      ? { notation: "compact", maximumFractionDigits: 1 }
      : { minimumFractionDigits: decimals, maximumFractionDigits: decimals }),
  }).format(value);
}

const isNumber = (value: number | null | undefined): value is number => typeof value === "number" && !Number.isNaN(value);
const easeOut = (k: number) => 1 - (1 - k) ** 3;

/**
 * Every number and code in mono with tabular figures (Z-Matrix kit). `animate` counts it up (from 0
 * on mount, from the old value on change) over --zm-dur-slow (S3-37). Only the drawn digits move:
 * the text is the final value from the first render, so screen readers and tests read that.
 * It takes the size and weight of the text around it (a metric card's figure is a heading's size).
 * `compact` draws ₹1.2Cr for ₹1,23,45,678, with the full value in its `title` (S3-40).
 */
export function Num({
  value,
  currency,
  decimals,
  compact = false,
  animate = false,
  ff = "monospace",
}: {
  value: number | null | undefined;
  currency?: boolean;
  decimals?: number;
  compact?: boolean;
  animate?: boolean;
  /** A headline figure takes the look's heading font. */
  ff?: "monospace" | "heading";
}) {
  const text = formatNum(value, { currency, decimals, compact });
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
      el.dataset.count = formatNum(n, { currency, decimals, compact });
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
  }, [value, animate, level, currency, decimals, compact]);

  return (
    <Text component="span" inherit ref={ref} ff={ff} data-num="" title={compact && isNumber(value) ? formatNum(value, { currency, decimals }) : undefined} className={animate ? "zm-num" : undefined} style={{ fontVariantNumeric: "tabular-nums" }}>
      {animate ? <span className="zm-num-value">{text}</span> : text}
    </Text>
  );
}
