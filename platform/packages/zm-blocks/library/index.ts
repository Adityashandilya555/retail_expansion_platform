// @zm/blocks/library: the design library's pieces. Client pages get them through the blocks in blocks/ (welcome_hero,
// kpi_strip, case_search, case_chart), which load them lazily; the rest wait for a block. What each piece is for, where
// it goes and what may be set: library.json (settings checked by library.schema.json). The platform's own sign-up page is
// @zm/blocks/signup, apart: no client page has it.
export { Board } from "./Board";
export { SiteCard, SiteCards } from "./cards/SiteCard";
export { mainAction, TASK_ACTIONS, TaskButton, TaskCard, TaskCards, TaskList, TaskMenu, TaskRow, type Task, type TaskAction } from "./cards/tasks";
export { Chart } from "./charts/Chart";
export { chartColors, chartVariables } from "./charts/colours";
export { chartColour, colourCharts } from "./charts/sets";
export { headline, type ChartData, type ChartDelta, type ChartPoint } from "./charts/data";
export { placeOf } from "./charts/drawings";
export { CHART_SET_USES, FAMILIES, PATTERN_USES, PIECES, PLACES, piece, placementProblems, type PagePlan, type Piece, type Place } from "./pieces";
export { photoUrl } from "./photos/files";
export { CITIES, cityOf, CityPhoto, PHOTO_KINDS, photoFor, PhotoFiles, type City, type Photo, type PhotoKind } from "./photos/photos";
export { casesSource, countText, found, NOTHING_PICKED, tally, useFinder, type Finder, type SearchField, type SearchRow, type SearchSource, type SearchState } from "./search/finder";
export { factsOf, pickSearch, type PageFacts } from "./search/pickSearch";
export { Bar, FoundRows, SearchBlock } from "./search/SearchBlock";
export * from "./settings";
/** What a site card draws: a row of `GET /app/cases`. */
export type { CaseRow } from "../src/cases";
