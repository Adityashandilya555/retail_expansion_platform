import type { ReactNode } from "react";
import "./library.css";

/** Where the pieces of a page go, top to bottom: `band` (one search or hero across the page), `tiles` (KPI cards in equal
 * columns), then `main` beside `side` (8 and 4 of 12 columns, as the `standard` layout). One gap between everything. */
export function Board({ band, tiles, main, side }: { band?: ReactNode; tiles?: ReactNode[]; main?: ReactNode; side?: ReactNode }) {
  return (
    <div className="zl-board">
      {band}
      {tiles && tiles.length > 0 && (
        <ul className="zl-tiles" data-n={Math.min(tiles.length, 4)}>
          {tiles.map((t, i) => (
            <li key={i}>{t}</li>
          ))}
        </ul>
      )}
      {(main || side) && (
        <div className="zl-cols" data-side={main && side ? "" : undefined}>
          {main && <div className="zl-col">{main}</div>}
          {side && <div className="zl-col">{side}</div>}
        </div>
      )}
    </div>
  );
}
