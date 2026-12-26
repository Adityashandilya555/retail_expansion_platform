// The design library: what may be written (schema, places), what is chosen by rule (search, photos), and that every
// piece shows the truth: no hidden value, no figure that isn't there, no action a person may not take.
import { DEFAULT_THEME, MantineProvider, mergeMantineTheme } from "@mantine/core";
import { act, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { ajv } from "@zm/forms";
import { ACCENTS, createZmTheme, KPI_TONES, PRESETS } from "@zm/ui";
import { BACKDROPS, BUTTON_KINDS, contrastRatio } from "@zm/ui/kit";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router";
import { describe, expect, test, vi } from "vitest";
import type { CaseRow } from "../src/cases";
import { sampleCases, sampleUi } from "../src/test";
import {
  BLENDS,
  Board,
  casesSource,
  Chart,
  CHART_DESIGNS,
  CHART_FILLS,
  chartColors,
  CITIES,
  cityOf,
  factsOf,
  found,
  headline,
  NOTHING_PICKED,
  PHOTO_KINDS,
  photoFor,
  PIECES,
  pickSearch,
  placementProblems,
  placeOf,
  PLACES,
  SEARCH_LAYOUTS,
  SearchBlock,
  SiteCard,
  SiteCards,
  tally,
  TASK_ACTIONS,
  TaskButton,
  TaskList,
  TaskMenu,
  useFinder,
  type Blend,
  type ChartData,
  type ChartSettings,
  type PieceSettings,
  type SearchSettings,
  type SiteCardSettings,
  type Task,
} from "./index";
import library from "./library.json";
import schema from "./library.schema.json";
import credits from "./photos/CREDITS.md?raw";

const draw = (ui: ReactElement) =>
  render(ui, {
    wrapper: ({ children }) => (
      <MantineProvider env="test">
        <MemoryRouter>{children}</MemoryRouter>
      </MantineProvider>
    ),
  });
const base = sampleUi.flows[0];
if (!base) throw new Error("no sample flow");
const flow = { ...base, start_fields: [...base.start_fields, { key: "rent", label: "Rent", type: "currency" as const }, { key: "trade", label: "Type", type: "text" as const }] };
const [first] = sampleCases;
if (!first) throw new Error("no sample case");
const site = (code: string, title: string, fields: Record<string, unknown>, over: Partial<CaseRow> = {}): CaseRow => ({ ...first, code, title, fields: { site_name: title, ...fields }, my_tasks: 0, ...over });
const SITES: CaseRow[] = [
  site("MX-0001", "Indiranagar", { city: "Bengaluru", rent: 210, trade: "Mall" }),
  site("MX-0002", "Koramangala", { city: "Bengaluru", rent: 260, trade: "High street" }),
  site("MX-0003", "Bandra West", { city: "Mumbai", rent: 390, trade: "High street" }),
  site("MX-0004", "Baner", { city: null, rent: null, trade: "Mall" }, { hidden: ["city", "rent"] }),
];
const source = casesSource(SITES, flow, ["city", "rent", "trade"]);

describe("what an agent may write", () => {
  const defs = schema.$defs as Record<string, { properties: Record<string, { enum?: string[] }> }>;
  const words = (def: string, name: string) => defs[def]?.properties[name]?.enum;
  const valid = ajv.compile(schema);

  test("the schema and the code hold the same words", () => {
    expect(words("search", "layout")).toEqual([...SEARCH_LAYOUTS]);
    expect(words("search", "background")).toEqual([...BACKDROPS]);
    expect(words("chart", "design")).toEqual([...CHART_DESIGNS]);
    expect(words("chart", "fill")).toEqual([...CHART_FILLS]);
    expect(words("chart", "tone")).toEqual([...KPI_TONES]);
    expect(words("chart", "accent")).toEqual([...ACCENTS]);
    expect(words("chart", "blend")).toEqual(Object.keys(BLENDS));
    expect(words("site_cards", "photos")).toEqual(["city", ...PHOTO_KINDS, "none"]);
    expect(words("background", "kind")).toEqual([...BACKDROPS]);
  });

  test("library.json lists every piece once, in places that exist, with settings that exist", () => {
    const keys = PIECES.map((p) => p.key);
    expect(new Set(keys).size).toBe(keys.length);
    expect(keys).toEqual(
      expect.arrayContaining([...SEARCH_LAYOUTS.map((l) => `search.${l}`), ...CHART_DESIGNS.map((d) => `chart.${d}`), ...BACKDROPS.map((b) => `background.${b}`), "site_cards", "task_list.rows", "task_list.cards", "kpi"]),
    );
    for (const p of PIECES) {
      expect(p.use_when, p.key).toMatch(/\.$/);
      for (const place of p.places) expect(Object.keys(PLACES), p.key).toContain(place);
      if (p.settings) expect(Object.keys(defs), p.key).toContain(p.settings);
      else expect(p.note, p.key).toBeTruthy();
    }
    for (const kind of BUTTON_KINDS) expect(Object.keys(library.controls)).toContain(`button.${kind}`);
  });

  test("a colour, a size or anything else that styles is refused", () => {
    const ok: PieceSettings[] = [
      { block: "chart", design: "skyline", title: "Stores opened", tone: "deep", fill: "blend", blend: "sunset" },
      { block: "search", layout: "filter_rail", filters: ["city", "stage"], range: "rent", photos: "city", style: "bold" },
      { block: "site_cards", photos: "city", subtitle: ["city"], details: ["rent"], task: true, most: 12 },
      { block: "task_list", view: "rows", most: 5 },
      { block: "background", kind: "light_rays", strength: "soft" },
    ];
    for (const s of ok) expect(valid(s), `${s.block}: ${ajv.errorsText(valid.errors)}`).toBe(true);
    for (const extra of [{ color: "red" }, { style: "bold" }, { className: "x" }, { accent: "#" + "ff0000" }, { tone: "gradient" }, { blend: "neon" }]) expect(valid({ ...ok[0], ...extra }), JSON.stringify(extra)).toBe(false);
  });
});

describe("where things go", () => {
  const chart = (over: Partial<ChartSettings> = {}): ChartSettings => ({ block: "chart", design: "skyline", title: "Opened", ...over });
  const search = (over: Partial<SearchSettings> = {}): SearchSettings => ({ block: "search", layout: "one_line", filters: ["city"], photos: "city", style: "light", ...over });

  test("a page made of the library's own places passes", () => {
    expect(placementProblems({ top_bar: search({ layout: "top_bar" }), band: search({ layout: "photo_search", style: "bold" }), tiles: 4, main: [chart({ design: "map" }), { block: "task_list", view: "rows" }], side: [chart({ design: "line" })] })).toEqual([]);
  });

  test("what doesn't go together is said in a sentence", () => {
    expect(placementProblems({ side: [chart({ design: "map" })] })).toEqual(['Map behind glass doesn\'t go in "side": it goes in "main".']);
    expect(placementProblems({ band: search(), main: [search({ layout: "filter_rail" })] })).toContain("A page has one search of its own, not two.");
    expect(placementProblems({ band: search({ layout: "photo_search", photos: "none" }) })).toHaveLength(1);
    expect(placementProblems({ band: search({ style: "bold" }), main: [chart({ tone: "deep" }), chart({ tone: "solid" })] })).toHaveLength(1);
    expect(placementProblems({ behind: { block: "background", kind: "ripple" }, band: search() })).toHaveLength(1);
    expect(placementProblems({ tiles: 9 })).toHaveLength(1);
  });

  test.each([
    [{ list: false }, "top_bar"],
    [{ list: true, jump: true, filters: 5 }, "one_line"],
    [{ list: true, byCity: true, cities: 4, filters: 5 }, "photo_search"],
    [{ list: true, byCity: true, cities: 3, filters: 3 }, "filter_rail"],
    [{ list: true, range: true }, "filter_rail"],
    [{ list: true, filters: 2 }, "one_line"],
  ] as const)("the search for %o is %s", (facts, layout) => {
    expect(pickSearch(facts).layout).toBe(layout);
    expect(pickSearch(facts).why).toMatch(/\.$/);
  });

  test("the facts come from the list itself", () => {
    expect(factsOf(source, ["city", "trade"], "rent")).toEqual({ list: true, cities: 2, filters: 2, range: true });
  });
});

describe("finding", () => {
  const titles = (state: Partial<typeof NOTHING_PICKED>) => found(source, { ...NOTHING_PICKED, ...state }).map((r) => r.title);

  test("by name, code, a city's other name or its state, in any order of words", () => {
    expect(titles({ words: "bandra" })).toEqual(["Bandra West"]);
    expect(titles({ words: "mx-0002" })).toEqual(["Koramangala"]);
    expect(titles({ words: "bangalore malls" })).toEqual(["Indiranagar"]);
    expect(titles({ words: "sites in maharashtra" })).toEqual([]); // "sites" is no word of theirs
    expect(titles({ words: "in maharashtra" })).toEqual(["Bandra West"]);
  });

  test("filters and ranges narrow together, and an option's count leaves out its own filter", () => {
    expect(titles({ picked: { city: "Bengaluru" }, ranges: { rent: [200, 220] } })).toEqual(["Indiranagar"]);
    expect(tally(source, { ...NOTHING_PICKED, picked: { city: "Mumbai" } }, "city")).toEqual({ Bengaluru: 2, Mumbai: 1 });
  });

  test("a value the person may not see is neither found, counted nor pictured", () => {
    const hidden = casesSource([site("MX-0009", "Baner", { city: "Pune", rent: 150 }, { hidden: ["city", "rent"] })], flow, ["city", "rent"]);
    expect(found(hidden, { ...NOTHING_PICKED, words: "pune" })).toEqual([]);
    expect(hidden.rows[0]).toMatchObject({ city: undefined, values: { city: undefined, rent: undefined } });
    expect(JSON.stringify(hidden)).not.toMatch(/pune|150/i);
  });

  test("a suggestion taken turns the words into a filter; clearing goes back to everything", () => {
    const { result } = renderHook(() => useFinder(source));
    act(() => result.current.type("beng"));
    expect(result.current.rows).toHaveLength(2);
    act(() => result.current.take("city", "Bengaluru"));
    expect(result.current.state).toMatchObject({ words: "", picked: { city: "Bengaluru" } });
    act(() => result.current.clear());
    expect(result.current.rows).toHaveLength(SITES.length);
    expect(result.current.any).toBe(false);
  });

  test.each(SEARCH_LAYOUTS)("%s: a filter chosen in it changes what it shows", (layout) => {
    const settings: SearchSettings = { block: "search", layout, filters: ["city", "trade"], range: "rent", photos: "city", style: "bold" };
    const Page = () => <SearchBlock settings={settings} finder={useFinder(source)} onOpen={() => {}} />;
    draw(<Page />);
    const field = screen.getByRole("combobox", { name: "Search the sites" });
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "mumb" } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(screen.getAllByText(/^1 site$|^1$/).length).toBeGreaterThan(0);
    if (layout !== "top_bar") expect(screen.queryByText("Indiranagar")).toBeNull();
  });
});

test.each(["one_line", "filter_rail", "photo_search"] as const)("%s: a page's own rows are drawn, before and after a city is chosen", (layout) => {
  const settings: SearchSettings = { block: "search", layout, filters: ["city", "trade"], photos: "city", style: "bold" };
  const Page = () => <SearchBlock settings={settings} finder={useFinder(source)} show={(rows) => <p data-testid="own">{rows.map((r) => r.title).join(", ")}</p>} />;
  draw(<Page />);
  expect(screen.getByTestId("own").textContent).toContain("Bandra West");
  const field = screen.getByRole("combobox");
  fireEvent.change(field, { target: { value: "beng" } });
  fireEvent.keyDown(field, { key: "Enter" });
  expect(screen.getByTestId("own").textContent).toBe("Indiranagar, Koramangala");
  fireEvent.change(field, { target: { value: "nowhere" } });
  expect(screen.queryByTestId("own")).toBeNull();
  expect(screen.getAllByText("Nothing matches.")).toHaveLength(1);
});

describe("photos", () => {
  const files = Object.keys(import.meta.glob("./photos/*.webp")).map((path) => path.replace("./photos/", ""));
  const all = CITIES.flatMap((c) => c.photos);

  test("every photo has its file and its credit, and no file is left over", () => {
    expect(files.sort()).toEqual(all.map((p) => p.file).sort());
    for (const p of all) expect(credits, p.key).toContain(p.key);
  });

  test("the same site keeps its photo, a café shows only when asked for, and no city borrows another's", () => {
    expect(photoFor("Mumbai", { of: "MX-0001" })).toBe(photoFor("Bombay", { of: "MX-0001" }));
    for (const c of CITIES) {
      for (let i = 0; i < 20; i++) {
        const p = photoFor(c.name, { of: `MX-${i}` });
        expect(p?.key.startsWith(`${c.key}/`), c.name).toBe(true);
        expect(p?.kind, c.name).not.toBe("cafe");
      }
    }
    expect(photoFor("Mumbai", { kind: "cafe" })?.kind).toBe("cafe");
    expect(photoFor("Atlantis")).toBeUndefined();
    expect(cityOf(null)).toBeUndefined();
  });

  test("neighbouring sites of a city share its photos out", () => {
    const used = new Set(Array.from({ length: 12 }, (_, i) => photoFor("Delhi", { of: `MX-${100 + i * 12}` })?.key));
    expect(used.size).toBe(3);
  });

  test("every city is on the map", () => {
    expect(CITIES.filter((c) => !placeOf(c.name)).map((c) => c.name)).toEqual([]);
  });
});

describe("chart colours", () => {
  test.each(Object.values(PRESETS))("$key: words and bars read on every tone, accent and blend", (preset) => {
    const theme = mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent: preset.defaultAccent }));
    const weak: string[] = [];
    const paints = [{}, ...ACCENTS.map((accent) => ({ accent })), ...(Object.keys(BLENDS) as Blend[]).map((blend) => ({ fill: "blend" as const, blend }))];
    for (const scheme of ["light", "dark"] as const)
      for (const tone of KPI_TONES)
        for (const paint of paints) {
          const c = chartColors(theme, scheme, tone, paint);
          const need: [string, string, string, number][] = [
            ["words on a bar", c.on, c.mark, 4.5],
            ["words at a blend's end", c.on, c.second, 4.5],
            ["words on a bar at rest", c.ink, c.rest, 4.5],
            ["a bar at rest", c.rest, c.bg, 1.12],
            ["a bar", c.mark, c.bg, 3],
            ["a blend's end", c.second, c.bg, 3],
            ["quiet words", c.dim, c.bg, 4.5],
          ];
          for (const [what, ink, on, min] of need) if (contrastRatio(ink, on) < min) weak.push(`${scheme} ${tone} ${JSON.stringify(paint)}: ${what} ${contrastRatio(ink, on).toFixed(2)}`);
        }
    expect(weak).toEqual([]);
  });
});

describe("charts", () => {
  const points = (...values: (number | null)[]) => values.map((value, i) => ({ key: `k${i}`, label: `P${i}`, value }));
  const chart = (design: ChartSettings["design"], over: Partial<ChartSettings> = {}): ChartSettings => ({ block: "chart", design, title: "Stores", ...over });

  test("the headline is worked out from the figures", () => {
    const months = [{ key: "a", label: "Nov", value: 7, plan: 8 }, { key: "b", label: "Dec", value: 9, plan: 8 }];
    expect(headline("skyline", { points: months }, { better: "more" })).toEqual({ value: 16, unit: undefined, delta: { text: "On plan", up: null, good: null }, note: "Dec was the highest at 9, 1 over plan." });
    expect(headline("line", { points: points(58, 50, 41) }, { unit: "days", better: "less" })).toMatchObject({ value: 41, delta: { text: "17 days since P0", up: false, good: true }, note: "P2 is the lowest so far." });
    expect(headline("steps", { points: points(40, 20, 15) }, {})).toMatchObject({ value: 38, unit: "%", note: "The fewest go on from P0 to P1: 50%." });
    expect(headline("terrace", { points: [{ key: "a", label: "Rent", value: 5, plan: 4 }, { key: "b", label: "Fees", value: 1, plan: 2 }] }, { plan_label: "Budget" }).note).toBe("Rent went over budget.");
    expect(headline("ranked", { points: points(6, 2) }, {}).note).toBe("P0 leads with 75% of all.");
    expect(headline("line", { points: [] }, {})).toEqual({ value: null });
  });

  const awkward: Record<string, ChartData> = {
    "no points": { points: [] },
    "one point": { points: points(4) },
    "only zeros": { points: points(0, 0, 0) },
    "gaps": { points: points(null, 3, null, 5, null) },
    "nothing known": { points: points(null, null) },
    "a plan of zero": { points: points(3, 4).map((p) => ({ ...p, plan: 0 })) },
    "many": { points: points(...Array.from({ length: 60 }, (_, i) => i)) },
  };
  test.each(CHART_DESIGNS.flatMap((d) => Object.keys(awkward).map((name) => [d, name] as const)))("%s draws %s without a broken number", (design, name) => {
    const { container } = draw(<Chart settings={chart(design)} data={awkward[name] ?? { points: [] }} />);
    expect(container.innerHTML).not.toMatch(/NaN|Infinity|undefined/);
    expect(screen.getByRole("region", { name: "Stores" })).toBeTruthy();
  });

  test("one known value is a level line through it", () => {
    for (const values of [[4], [null, 4, null]]) {
      const { container, unmount } = draw(<Chart settings={chart("line")} data={{ points: points(...values) }} />);
      const d = container.querySelector(".zl-front")?.getAttribute("d") ?? "";
      expect(d).toMatch(/^M[\d.]+ [\d.]+(L[\d.]+ [\d.]+){2}$/);
      expect(new Set([...d.matchAll(/ ([\d.]+)/g)].map((m) => m[1])).size).toBe(1);
      unmount();
    }
  });

  test("every city of a map can be reached by keyboard, however many there are", () => {
    draw(<Chart settings={chart("map")} data={{ points: points(...Array.from({ length: 14 }, (_, i) => 20 - i)) }} />);
    const reader = screen.getByRole("slider");
    const says = () => [reader.getAttribute("aria-valuenow"), reader.getAttribute("aria-valuemax"), reader.getAttribute("aria-valuetext")];
    expect(says()).toEqual(["1", "14", "P0: 20"]);
    fireEvent.keyDown(reader, { key: "End" });
    expect(says()).toEqual(["14", "14", "P13: 7"]);
    fireEvent.keyDown(reader, { key: "ArrowUp" });
    expect(says()).toEqual(["13", "14", "P12: 8"]);
    fireEvent.keyDown(reader, { key: "Home" });
    expect(says()).toEqual(["1", "14", "P0: 20"]);
    // a pointer that moves over a row chooses it; a row that scrolls under a resting one is left alone
    const row = within(reader).getByText("P3");
    fireEvent.pointerEnter(row);
    expect(says()[2]).toBe("P0: 20");
    fireEvent.pointerMove(row);
    expect(says()[2]).toBe("P3: 17");
  });

  test("the arrow keys read each figure, and the figures are a table too", () => {
    draw(<Chart settings={chart("skyline", { value_label: "Opened", unit: "stores" })} data={{ points: points(2, 5, 1) }} />);
    const reader = screen.getByRole("slider");
    expect(reader.getAttribute("aria-valuetext")).toBe("P1: Opened 5 stores");
    fireEvent.keyDown(reader, { key: "ArrowRight" });
    expect(reader.getAttribute("aria-valuetext")).toBe("P2: Opened 1 store");
    fireEvent.keyDown(reader, { key: "Home" });
    expect(reader.getAttribute("aria-valuetext")).toBe("P0: Opened 2 stores");
    fireEvent.blur(reader);
    expect(reader.getAttribute("aria-valuetext")).toBe("P1: Opened 5 stores");
    expect(within(screen.getByRole("table", { name: "Stores" })).getAllByRole("row")).toHaveLength(4);
  });
});

const task = (over: Partial<Task> = {}): Task => ({ id: "t1", name: "Check the title", to: "/app/cases/MX-0001?task=t1", code: "MX-0001", can: {}, ...over });

describe("site cards", () => {
  const settings: SiteCardSettings = { block: "site_cards", photos: "city", subtitle: ["city", "trade"], details: ["rent"], task: true };
  const at = (i: number) => SITES[i] as CaseRow;

  test("keep what today's cards have: code, title, stages, History and Open", () => {
    draw(<SiteCard row={at(0)} flow={flow} settings={settings} />);
    expect(screen.getByText("MX-0001")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Indiranagar" })).toBeTruthy();
    expect(screen.getByText("Bengaluru, Mall")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open MX-0001" }).getAttribute("href")).toBe("/app/cases/MX-0001");
    expect(screen.getByRole("link", { name: "History of MX-0001" }).getAttribute("href")).toBe("/app/cases/MX-0001?tab=activity");
  });

  test("a hidden value says so and lends the card no photo", () => {
    const { container } = draw(<SiteCard row={{ ...at(3), fields: { ...at(3).fields, city: "Mumbai" } }} flow={flow} settings={settings} />);
    expect(screen.getAllByText(/Hidden/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Mumbai/)).toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });

  test("the person's untaken task can be taken from the card, and past `most` the rest wait", () => {
    const take = vi.fn();
    draw(<SiteCards rows={SITES} flow={flow} settings={{ ...settings, most: 2 }} taskOf={(r) => (r.code === "MX-0001" ? task({ can: { take } }) : undefined)} />);
    fireEvent.click(screen.getByRole("button", { name: "Take Check the title, MX-0001" }));
    expect(take).toHaveBeenCalledOnce();
    expect(screen.queryByText("Bandra West")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show all 4" }));
    expect(screen.getByText("Bandra West")).toBeTruthy();
  });
});

describe("tasks", () => {
  test("only what the person may do is offered, in one order", async () => {
    const all = Object.fromEntries(TASK_ACTIONS.map((a) => [a, vi.fn()]));
    const { unmount } = draw(<TaskMenu task={task({ mine: true, holder: "You", can: { release: all["release"], ask: all["ask"], escalate: all["escalate"] } })} />);
    fireEvent.click(screen.getByRole("button", { name: "More for Check the title, MX-0001" }));
    expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual(["Ask a colleague", "Escalate", "Release"]);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Escalate" }));
    expect(all["escalate"]).toHaveBeenCalledOnce();
    unmount();
    draw(<TaskMenu task={task({ holder: "Ravi" })} />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  test("an action from the menu that fails says so", async () => {
    const fail = vi.fn(() => Promise.reject(new Error("Only the holder can release it.")));
    renderWithZm(<MemoryRouter><TaskMenu task={task({ mine: true, holder: "You", can: { release: fail } })} /></MemoryRouter>);
    fireEvent.click(screen.getByRole("button", { name: "More for Check the title, MX-0001" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Release" }));
    expect(await screen.findByText("Only the holder can release it.")).toBeTruthy();
    expect(fail).toHaveBeenCalledOnce();
  });

  test("Take shows it worked, or gives the button back when it didn't", async () => {
    const { unmount } = draw(<TaskButton task={task({ can: { take: () => Promise.resolve() } })} />);
    fireEvent.click(screen.getByRole("button"));
    expect(await screen.findByText("Taken")).toBeTruthy();
    unmount();
    draw(<TaskButton task={task({ can: { take: () => Promise.reject(new Error("Someone else took it.")) } })} />);
    fireEvent.click(screen.getByRole("button"));
    await vi.waitFor(() => expect((screen.getByRole("button", { name: /^Take/ }) as HTMLButtonElement).disabled).toBe(false));
    expect(screen.queryByText("Taken")).toBeNull();
  });

  test("a task someone holds is opened, never taken", () => {
    draw(<TaskButton task={task({ holder: "Ravi", can: { take: vi.fn() } })} />);
    expect(screen.getByRole("link", { name: "Open Check the title, MX-0001" })).toBeTruthy();
  });

  test("the most urgent first, and what was put aside under Later", () => {
    const now = Date.parse("2026-12-01T00:00:00Z");
    const list = [task({ id: "a", name: "Normal, soon", due: "2026-12-02T00:00:00Z" }), task({ id: "b", name: "Urgent", priority: "urgent" }), task({ id: "c", name: "Normal, no date" }), task({ id: "d", name: "Put aside", later: "2026-12-20T00:00:00Z" })];
    const { container } = draw(<TaskList tasks={list} settings={{ block: "task_list", view: "rows" }} now={now} />);
    const names = () => [...container.querySelectorAll(".zl-task strong")].map((x) => x.textContent);
    expect(names()).toEqual(["Urgent", "Normal, soon", "Normal, no date"]);
    fireEvent.click(screen.getByRole("tab", { name: "Later 1" }));
    expect(names()).toEqual(["Put aside"]);
  });
});

test("a whole page of pieces has no accessibility fault", async () => {
  const Page = () => (
    <main>
      <h1>Sites</h1>
      <Board
        band={<SearchBlock settings={{ block: "search", layout: "filter_rail", filters: ["city", "trade"], range: "rent", photos: "city", style: "bold" }} finder={useFinder(source)} onOpen={() => {}} />}
        main={<TaskList tasks={[task({ can: { take: vi.fn(), ask: vi.fn() } })]} settings={{ block: "task_list", view: "cards" }} now={0} />}
        side={<Chart settings={{ block: "chart", design: "map", title: "Sites by city" }} data={{ points: [{ key: "a", label: "Mumbai", value: 3 }, { key: "b", label: "Pune", value: 1 }] }} />}
      />
      <SiteCards rows={SITES} flow={flow} settings={{ block: "site_cards", photos: "none", details: ["rent"] }} />
    </main>
  );
  draw(<Page />);
  for (const name of ["Search the sites", "Sites by city: look at each with the arrow keys"]) expect(screen.getByLabelText(name)).toBeTruthy();
  await expectNoAxeViolations();
});
