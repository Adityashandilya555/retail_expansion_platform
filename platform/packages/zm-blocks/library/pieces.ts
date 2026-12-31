// The list an agent chooses from (library.json) and what goes where. What doesn't go together on a page is checked on the
// draft: zm_schema.semantics.page_warnings.
import library from "./library.json";
import type { DitherPattern } from "@zm/ui/kit";
import type { ChartSet, PieceSettings } from "./settings";

export type Place = keyof typeof library.places;
export type Piece = { key: string; family: string; name: string; /** When to choose it, for the agent. */ use_when: string; places: Place[]; /** The part of library.schema.json its settings follow. */ settings?: string; note?: string };

export const PLACES: Record<Place, string> = library.places;
export const PIECES = library.pieces as Piece[];
/** When to choose each dither pattern and each set of chart colours, for the agent. */
export const PATTERN_USES: Record<DitherPattern, string> = library.dither_patterns;
export const CHART_SET_USES: Record<ChartSet, string> = library.chart_sets;
export const FAMILIES = [...new Set(PIECES.map((p) => p.family))];

const keyOf = (s: PieceSettings) =>
  s.block === "search" ? `search.${s.layout}` : s.block === "chart" ? `chart.${s.design}` : s.block === "task_list" ? `task_list.${s.view}` : s.block === "background" ? `background.${s.kind}` : s.block;
export const piece = (s: PieceSettings): Piece | undefined => PIECES.find((p) => p.key === keyOf(s));
