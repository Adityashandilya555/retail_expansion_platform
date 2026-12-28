import { BRAND } from "@zm/ui/kit";
import { useId } from "react";
import { FACET, FOLD, NAME } from "./shapes";

const { warm, warmFold, cool, coolFold } = BRAND;
const FILLS = { warm, warmFold, cool, coolFold };

/** The folded ribbon on its own; the tile it sits on is the parent's background. */
export function Mark() {
  const id = useId();
  return (
    <svg className="su-mark" viewBox="0 0 400 400" aria-hidden>
      <defs>
        {Object.entries(FILLS).map(([key, colours]) => (
          <linearGradient key={key} id={id + key} x1="0" y1="0" x2="1" y2="1">
            {colours.map((colour, i) => (
              <stop key={colour} offset={i / (colours.length - 1)} stopColor={colour} />
            ))}
          </linearGradient>
        ))}
      </defs>
      {[0, 1, 2, 3].map((i) => (
        <g key={i} transform={`rotate(${i * 90} 200 200)`}>
          <g className="su-facet" style={{ animationDelay: `${i * 22}ms` }}>
            <path d={FACET} fill={`url(#${id}${i % 2 ? "cool" : "warm"})`} />
            <path d={FOLD} fill={`url(#${id}${i % 2 ? "coolFold" : "warmFold"})`} />
          </g>
        </g>
      ))}
    </svg>
  );
}

/** "Retail Expansion" in the logo's own lettering. */
export function Name() {
  return (
    <svg className="su-name" viewBox="466 156 722 96" role="img" aria-label="Retail Expansion">
      <path d={NAME} fill="currentColor" />
    </svg>
  );
}
