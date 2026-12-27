// What an agent (or a person) writes to get a piece: words from closed lists, never a colour, a size or CSS. The same
// words mean the same everywhere: `tone` is the part of the look a piece sits on, `style` how loud it is, `photos` where
// its pictures come from. Checked by library.schema.json; what each piece is for is in library.json.
import type { Accent, KpiTone } from "@zm/ui";
import type { BackdropKind, BackdropSettings, DitherPattern } from "@zm/ui/kit";
import type { PhotoKind } from "./photos/photos";

export const SEARCH_LAYOUTS = ["one_line", "photo_search", "filter_rail", "top_bar"] as const;
export type SearchLayout = (typeof SEARCH_LAYOUTS)[number];
export type SearchSettings = {
  block: "search";
  layout: SearchLayout;
  /** Its heading; "Find a site" unless given. */
  title?: string;
  /** What the empty field says. */
  hint?: string;
  /** The fields to filter by, the main one first. */
  filters: string[];
  /** A number field, as a range. */
  range?: string;
  photos: "city" | "none";
  style: "bold" | "light";
  /** `one_line` only: what moves behind it. */
  background?: BackdropKind;
  /** With `background: "dither"`. */
  pattern?: DitherPattern;
};

export const CHART_DESIGNS = ["skyline", "steps", "line", "terrace", "ranked", "map"] as const;
export type ChartDesign = (typeof CHART_DESIGNS)[number];
export const CHART_FILLS = ["solid", "fade", "blend", "focus"] as const;
export type ChartFill = (typeof CHART_FILLS)[number];
/** Two accents that go together, by name. */
export const BLENDS = {
  sunset: ["terracotta", "brass"],
  lagoon: ["ocean", "teal"],
  berry: ["plum", "pink"],
  orchard: ["green", "brass"],
  dusk: ["indigo", "orchid"],
  ember: ["pink", "saffron"],
  tide: ["navy", "cyan"],
  clay: ["charcoal", "copper"],
  peacock: ["green", "ocean"],
  iris: ["electric", "orchid"],
  rosewood: ["terracotta", "plum"],
  candy: ["orchid", "pink"],
  canyon: ["pink", "copper"],
  storm: ["slate", "indigo"],
  spruce: ["charcoal", "teal"],
  wine: ["navy", "pink"],
} as const satisfies Record<string, readonly [Accent, Accent]>;
export type Blend = keyof typeof BLENDS;
/** Six colours for the charts of one page, by name: accents, or blends. Any two differ in every look, and neighbours in a
 * grid of two or three columns most (library.test.tsx), so their order counts. */
export const CHART_SETS = {
  market: ["ocean", "terracotta", "orchid", "green", "slate", "brass"],
  jewel: ["electric", "green", "plum", "pink", "brass", "cyan"],
  harvest: ["terracotta", "green", "plum", "pink", "brass", "charcoal"],
  garden: ["green", "navy", "pink", "orchid", "brass", "cyan"],
  evening: ["indigo", "cyan", "saffron", "pink", "orchid", "charcoal"],
  coast: ["cyan", "indigo", "orchid", "green", "slate", "ocean"],
  calm: ["slate", "green", "plum", "copper", "charcoal", "teal"],
  festive: ["lagoon", "sunset", "iris", "orchard", "wine", "tide"],
} as const satisfies Record<string, readonly (Accent | Blend)[]>;
export type ChartSet = keyof typeof CHART_SETS;
export type ChartSettings = {
  block: "chart";
  design: ChartDesign;
  title: string;
  /** The words for what is counted and what it is held against: "Opened", "Planned". */
  value_label?: string;
  plan_label?: string;
  tone?: KpiTone;
  fill?: ChartFill;
  /** One accent, instead of the person's own. */
  accent?: Accent;
  /** With `fill: "blend"`. */
  blend?: Blend;
  format?: { currency?: boolean; decimals?: number; compact?: boolean };
  unit?: string;
  /** Whether more is good news, less is, or neither. */
  better?: "more" | "less";
};

export type SiteCardSettings = {
  block: "site_cards";
  /** The city's photo (or a kind of it), or none: then the card opens with its code. */
  photos: "city" | PhotoKind | "none";
  /** Fields under the title, in one line. */
  subtitle?: string[];
  /** Fields by name, below the stages. */
  details?: string[];
  /** The stage strip. */
  stages?: boolean;
  /** The person's next task on the card, with its own button. */
  task?: boolean;
  /** At most this many, then "Show all". */
  most?: number;
};

export type TaskListSettings = { block: "task_list"; title?: string; /** `rows` in a list, `cards` side by side. */ view: "rows" | "cards"; /** At most this many, then "Show all". */ most?: number };
export type BackgroundSettings = { block: "background" } & BackdropSettings;
export type PieceSettings = SearchSettings | ChartSettings | SiteCardSettings | TaskListSettings | BackgroundSettings;
