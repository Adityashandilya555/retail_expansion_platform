import { Paper } from "@mantine/core";
import type { CSSProperties, ReactNode } from "react";
import "./workbench.css";

/** A wide working area with a panel beside it (the workflow canvas and its assistant), from `top` px below the top of
 * the window to its bottom. On a narrow screen the panel goes under it. */
export function Workbench({ top, side, sideLabel, children }: { top: number; side?: ReactNode; sideLabel: string; children: ReactNode }) {
  return (
    <Paper withBorder radius="lg" className="zm-bench" style={{ "--zm-bench-top": `${top}px` } as CSSProperties}>
      <div className="zm-bench-main">{children}</div>
      {side && (
        <aside className="zm-bench-side" aria-label={sideLabel}>
          {side}
        </aside>
      )}
    </Paper>
  );
}
