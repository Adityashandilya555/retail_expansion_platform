import { Backdrop, Ground, type BackdropSettings, type KitGround } from "@zm/ui/kit";
import type { ReactNode } from "react";

/** The hero on one of the design library's moving backgrounds: loaded lazily, only for a hero that asks for one. */
export default function Moving({ kind, pattern, on, children }: Pick<BackdropSettings, "kind" | "pattern"> & { on: KitGround; children: ReactNode }) {
  return (
    <Ground on={on} role="region" aria-label="Welcome" style={{ padding: "clamp(1rem, 3vw, 2rem)" }}>
      <Backdrop kind={kind} pattern={pattern} />
      {children}
    </Ground>
  );
}
