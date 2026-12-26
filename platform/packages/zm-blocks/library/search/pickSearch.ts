// Which search a page gets. The agent proposes one by its "use when" note (library.json); this is the same rule in code,
// so the choice can be made, or checked, without it. A person can overrule it.
import type { SearchLayout } from "../settings";
import { cityOf } from "../photos/photos";
import type { SearchSource } from "./finder";

export type PageFacts = {
  /** The page has a list of its own to search (sites, leases, vendors). */
  list: boolean;
  /** People come to open one thing they know, not to compare many. */
  jump?: boolean;
  /** People start from the city: "what do we have in Pune?" */
  byCity?: boolean;
  /** How many cities the list covers that we have photos of. */
  cities?: number;
  /** How many filters it offers. */
  filters?: number;
  /** One of them is a range: rent, months left, a score. */
  range?: boolean;
};

const ENOUGH_CITIES = 4;
/** The first that fits, and why in a sentence. */
export function pickSearch({ list, jump, byCity, cities = 0, filters = 0, range = false }: PageFacts): { layout: SearchLayout; why: string } {
  if (!list) return { layout: "top_bar", why: "The page has no list of its own, so the search stays in the top bar." };
  if (jump) return { layout: "one_line", why: "People come to open one thing: a single line is quickest." };
  if (byCity && cities >= ENOUGH_CITIES) return { layout: "photo_search", why: `People start from the city, and there are ${cities} with photos.` };
  if (filters >= 3 || range) return { layout: "filter_rail", why: "A long list with several filters: they stay in view beside the results." };
  return { layout: "one_line", why: "A short list with few filters." };
}
/** The facts a source gives by itself; the page's purpose (`jump`, `byCity`) is for whoever plans the page. */
export const factsOf = (source: SearchSource, filters: string[], range?: string): PageFacts => ({
  list: source.rows.length > 0,
  cities: source.fields.flatMap((f) => (f.kind === "choice" && f.place ? f.options.filter(cityOf) : [])).length,
  filters: filters.length,
  range: !!range,
});
