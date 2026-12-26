// The list an agent chooses from (library.json) and the rules of a page: what goes where, and what doesn't go together.
import library from "./library.json";
import type { DitherPattern } from "@zm/ui/kit";
import type { BackgroundSettings, ChartSet, PieceSettings, SearchSettings } from "./settings";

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

/** A page before it is drawn: the pieces in each place. */
export type PagePlan = { top_bar?: SearchSettings; behind?: BackgroundSettings; band?: PieceSettings; /** How many KPI cards. */ tiles?: number; main?: PieceSettings[]; side?: PieceSettings[] };

const MOST_TILES = 8;
const FILLED = ["solid", "deep", "bright"];
/** What is wrong with a page's plan, each in a sentence; empty when it may be drawn. */
export function placementProblems(plan: PagePlan): string[] {
  const placed: [Place, PieceSettings][] = [
    ...(plan.top_bar ? [["top_bar", plan.top_bar] as [Place, PieceSettings]] : []),
    ...(plan.behind ? [["behind", plan.behind] as [Place, PieceSettings]] : []),
    ...(plan.band ? [["band", plan.band] as [Place, PieceSettings]] : []),
    ...(plan.main ?? []).map((s): [Place, PieceSettings] => ["main", s]),
    ...(plan.side ?? []).map((s): [Place, PieceSettings] => ["side", s]),
  ];
  const problems = placed.flatMap(([place, s]) => {
    const p = piece(s);
    if (!p) return [`${keyOf(s)} isn't in the library.`];
    return p.places.includes(place) ? [] : [`${p.name} doesn't go in "${place}": it goes in ${p.places.map((x) => `"${x}"`).join(" or ")}.`];
  });
  const all = placed.map(([, s]) => s);
  const searches = all.filter((s): s is SearchSettings => s.block === "search");
  if (searches.filter((s) => s.layout !== "top_bar").length > 1) problems.push("A page has one search of its own, not two.");
  if (searches.some((s) => s.layout === "photo_search" && s.photos === "none")) problems.push('Photo search needs photos: "city". Without them, use a filter rail.');
  const strong = searches.filter((s) => s.layout !== "top_bar" && s.style === "bold").length + all.filter((s) => s.block === "chart" && FILLED.includes(s.tone ?? (s.design === "map" ? "deep" : "plain"))).length;
  if (strong > 2) problems.push("At most two pieces in a strong colour: make the others light or plain.");
  if ((plan.behind ? 1 : 0) + searches.filter((s) => s.layout === "one_line").length > 1) problems.push("One moving background per page: the one-line search brings its own.");
  if ((plan.tiles ?? 0) > MOST_TILES) problems.push(`At most ${MOST_TILES} KPI cards: ${plan.tiles} can't be taken in at a glance.`);
  return problems;
}
