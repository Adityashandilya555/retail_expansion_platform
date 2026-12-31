import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { AppUi, UiPage } from "../../src";
import { problem, sampleCases, sampleUi, startableUi } from "../../src/test";
import { back, drawPage, follow, location } from "../../src/test/render";
import type { CaseRow } from "../../src/cases";

const page = (props: Record<string, unknown>): UiPage => ({ key: "find", layout: "standard", regions: { main: [{ block: "case_search", props }] } });
const [first] = sampleCases as CaseRow[];
if (!first) throw new Error("no sample case");
type State = CaseRow["stages"][number]["state"];
const site = (code: string, title: string, city: string, states: State[], over: Partial<CaseRow> = {}): CaseRow => ({
  ...first,
  code,
  title,
  fields: { site_name: title, city },
  stages: first.stages.map((s, i) => ({ ...s, state: states[i] ?? "queued" })),
  ...over,
});
const SITES = [
  site("MX-0001", "Indiranagar", "Bengaluru", ["done", "open", "open"]), // Legal and Design at once
  site("MX-0002", "Bandra West", "Mumbai", ["done", "done", "open"]),
  site("MX-0003", "Koramangala", "Bengaluru", ["open"]),
  site("MX-0004", "Juhu", "Mumbai", ["done", "done", "done"], { status: "completed" }),
];
const routes = { "GET /app/cases": () => SITES };
const titles = () => screen.queryAllByRole("heading", { level: 3 }).map((h) => h.textContent);
const chip = (name: string) => screen.getByRole("button", { name: new RegExp(`^${name} ?\\d`) });

test("filters beside the cards: a site in two stages counts under both, a finished one under none", async () => {
  drawPage(page({ layout: "filter_rail", filters: ["stage", "city"] }), { routes });
  await waitFor(() => expect(titles()).toHaveLength(4));
  expect(chip("Legal").textContent).toBe("Legal 1");
  expect(chip("Design").textContent).toBe("Design 2");
  await userEvent.click(chip("Design"));
  expect(titles()).toEqual(["Indiranagar", "Bandra West"]);
  await userEvent.click(chip("Bengaluru"));
  expect(titles()).toEqual(["Indiranagar"]);
  expect(screen.getByRole("link", { name: "Open MX-0001" }).getAttribute("href")).toBe("/app/cases/MX-0001");
  await expectNoAxeViolations(document.body);
});

test("`stages` keeps to the sites open in one of them", async () => {
  drawPage(page({ layout: "filter_rail", filters: ["city"], stages: ["design"] }), { routes });
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Bandra West"]));
});

test("none of the newest 500 is in the stage: says so, not that there are none", async () => {
  const cut = () => new Response(JSON.stringify([SITES[3]]), { headers: { "Content-Type": "application/json", "X-Truncated": "true" } });
  drawPage(page({ layout: "filter_rail", filters: ["city"], stages: ["design"] }), { routes: { "GET /app/cases": cut } });
  expect(await screen.findByRole("heading", { name: "No sites here among the newest 1" })).toBeDefined();
});

test("one line: words find a site and Enter opens it", async () => {
  drawPage(page({ layout: "one_line", filters: ["stage"] }), { routes });
  const bar = await screen.findByRole("combobox", { name: "Search the sites" });
  await userEvent.type(bar, "koram");
  await userEvent.click(within(await screen.findByRole("listbox")).getByRole("option", { name: /Koramangala/ }));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0003"));
});

test("a first day: no sites, and the button to start one for whoever may", async () => {
  drawPage(page({ layout: "photo_search", filters: ["city"] }), { routes: { "GET /app/cases": () => [] }, ui: startableUi });
  expect(await screen.findByRole("heading", { name: "No sites yet" })).toBeDefined();
  await userEvent.click(screen.getByRole("button", { name: "New Site" }));
  expect(await screen.findByRole("dialog", { name: "New Site" })).toBeDefined();
});

test("nobody else gets the button, and a failed load can be tried again", async () => {
  drawPage(page({ layout: "one_line", filters: ["city"] }), { routes });
  await screen.findByRole("heading", { name: "Find a site" });
  expect(screen.queryByRole("button", { name: "New Site" })).toBeNull();
  drawPage(page({ layout: "one_line", filters: ["city"] }), { routes: { "GET /app/cases": () => problem(500) } });
  expect(await screen.findByRole("button", { name: "Retry" })).toBeDefined();
});

// --- issue 734: what is picked is in the address ---------------------------------------------------

const rail = { layout: "filter_rail", filters: ["stage", "city", "status"] };
const bar = () => screen.findByRole("combobox", { name: "Search the sites" });

test("words and filters are in the address, by a stage's key; a link, or Back from a site, brings them back", async () => {
  drawPage(page(rail), { path: "/app/find?note=1", routes });
  await waitFor(() => expect(titles()).toHaveLength(4));
  await userEvent.click(chip("Design"));
  await userEvent.click(chip("Mumbai"));
  await waitFor(() => expect(location()).toBe("/app/find?note=1&stage=design&f_city=Mumbai"));
  await userEvent.type(await bar(), "bandra");
  await waitFor(() => expect(location()).toBe("/app/find?note=1&stage=design&f_city=Mumbai&q=bandra"));
  await userEvent.click(screen.getByRole("link", { name: "Open MX-0002" }));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0002"));
  back();
  await waitFor(() => expect(titles()).toEqual(["Bandra West"]));
  expect(await bar()).toHaveProperty("value", "bandra");
  await userEvent.click(screen.getByRole("button", { name: "Clear" }));
  await waitFor(() => expect(location()).toBe("/app/find?note=1"));
  expect(titles()).toHaveLength(4);
});

test("a link followed while the page is open is read again; typing goes on where it was", async () => {
  drawPage(page(rail), { path: "/app/find?q=koram", routes });
  await waitFor(() => expect(titles()).toEqual(["Koramangala"]));
  follow("/app/find?state=completed");
  await waitFor(() => expect(titles()).toEqual(["Juhu"]));
  expect(await bar()).toHaveProperty("value", "");
  await userEvent.type(await bar(), "ju");
  await waitFor(() => expect(location()).toBe("/app/find?state=completed&q=ju"));
  await userEvent.type(await bar(), "hu");
  await waitFor(() => expect(location()).toBe("/app/find?state=completed&q=juhu"));
  expect(await bar()).toHaveProperty("value", "juhu");
});

test("two stages with one short name are two filters", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("the fixtures have a flow");
  const same = { ...sampleUi, flows: [{ ...flow, stages: flow.stages.map((s) => (s.key === "legal" || s.key === "design" ? { ...s, short: "Check" } : s)) }] } as AppUi;
  drawPage(page(rail), { path: "/app/find?stage=legal", routes, ui: same });
  await waitFor(() => expect(titles()).toEqual(["Indiranagar"])); // not Bandra West, in Design
  cleanup();
  // the name Legal falls back to is another stage's short one
  const crossed = { ...same, flows: same.flows.map((f) => ({ ...f, stages: f.stages.map((s) => (s.key === "legal" ? { ...s, name: "Title check" } : s === f.stages[0] ? { ...s, short: "Title check" } : s)) })) } as AppUi;
  drawPage(page(rail), { path: "/app/find?stage=legal", routes, ui: crossed });
  await waitFor(() => expect(titles()).toEqual(["Indiranagar"])); // not Koramangala, in BD
});

/** Longer than the search waits to write its words. */
const longer = () => act(() => new Promise((done) => setTimeout(done, 400)));
test("a site opened right after typing: Back has the words", async () => {
  drawPage(page(rail), { path: "/app/find", routes });
  await waitFor(() => expect(titles()).toHaveLength(4));
  fireEvent.change(await bar(), { target: { value: "bandra" } });
  fireEvent.click(screen.getByRole("link", { name: "Open MX-0002" })); // at once: the pause isn't over
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0002"));
  await longer();
  expect(location()).toBe("/app/cases/MX-0002"); // nothing is written on another page
  back();
  await waitFor(() => expect(location()).toBe("/app/find?q=bandra"));
  cleanup();
  drawPage(page({ layout: "one_line", filters: ["stage"] }), { path: "/app/find", routes });
  const line = await bar();
  await userEvent.click(line);
  fireEvent.change(line, { target: { value: "koram" } });
  fireEvent.click(screen.getByRole("button", { name: /Koramangala/ }));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0003"));
  await longer();
  expect(location()).toBe("/app/cases/MX-0003"); // nothing is written on another page
  back();
  await waitFor(() => expect(location()).toBe("/app/find?q=koram"));
});

test("a link's filter that no site has any more still filters, shows and clears; one this search doesn't offer is nothing", async () => {
  drawPage(page(rail), { path: "/app/find?f_city=Pune", routes: { "GET /app/cases": () => [SITES[0], SITES[2]] } }); // both in Bengaluru
  expect(await screen.findByText(/Nothing matches/)).toBeDefined();
  await userEvent.click(screen.getByRole("button", { name: "Remove Pune" }));
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Koramangala"]));
  expect(location()).toBe("/app/find");
  cleanup();
  drawPage(page({ layout: "filter_rail", filters: ["city"] }), { path: "/app/find?stage=legal", routes });
  await waitFor(() => expect(titles()).toHaveLength(4));
});

test("a filter picked keeps its options as they were: Yes, not its stored value too", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("the fixtures have a flow");
  const corner = { ...sampleUi, flows: [{ ...flow, start_fields: [...flow.start_fields, { key: "corner", label: "Corner site", type: "yes_no" }] }] } as AppUi;
  const rows = SITES.map((c, i) => ({ ...c, fields: { ...c.fields, corner: i < 3 } }));
  drawPage(page({ layout: "filter_rail", filters: ["corner"] }), { path: "/app/find", routes: { "GET /app/cases": () => rows }, ui: corner });
  await waitFor(() => expect(titles()).toHaveLength(4));
  const chips = () => within(screen.getByRole("group", { name: "Corner site" })).getAllByRole("button").map((b) => b.textContent);
  const before = chips();
  await userEvent.click(chip("Yes"));
  await waitFor(() => expect(location()).toBe("/app/find?f_corner=true"));
  expect(titles()).toHaveLength(3);
  expect(chips().sort()).toEqual(before.sort());
});

test("two records of one name are two filters, kept by their ids; typing keeps the one a link picked", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("the fixtures have a flow");
  const owned = { ...sampleUi, flows: [{ ...flow, start_fields: [...flow.start_fields, { key: "vendor", label: "Vendor", type: "lookup" }] }] } as AppUi;
  const vendor = (id: string, label = "Acme") => ({ source: "vendors", id, label });
  const picks = [vendor("7"), vendor("8"), vendor("9", "Bricks"), vendor("9", "Bricks & Co")]; // the last was renamed
  const rows = SITES.map((c, i) => ({ ...c, fields: { ...c.fields, vendor: picks[i] } }));
  drawPage(page({ layout: "filter_rail", filters: ["vendor"] }), { path: "/app/find?f_vendor=8", routes: { "GET /app/cases": () => rows }, ui: owned });
  await waitFor(() => expect(titles()).toEqual(["Bandra West"]));
  await userEvent.type(await bar(), "ban");
  await waitFor(() => expect(location()).toBe("/app/find?f_vendor=8&q=ban"));
  expect(titles()).toEqual(["Bandra West"]);
  await userEvent.click(screen.getByRole("button", { name: "Clear" }));
  const chips = within(screen.getByRole("group", { name: "Vendor" })).getAllByRole("button").map((b) => b.textContent);
  expect(chips).toEqual(["Acme (7) 1", "Acme (8) 1", "Bricks & Co 2"]);
});

test("the chip has the name its own flow's strip gives, not another flow's", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("the fixtures have a flow");
  const two = { ...sampleUi, flows: [flow, { ...flow, key: "vendor", name: "Vendor", case_label: "Vendor", case_label_plural: "Vendors" }] } as AppUi;
  const named = (of: string, label: string) => ({ block: "kpi_strip", props: { flow: of, tiles: [{ kind: "open_cases", label }, { kind: "done" }] } });
  const both: UiPage = { key: "find", layout: "standard", regions: { main: [named("vendor", "Vendors we work with"), named(flow.key, "Live sites"), { block: "case_search", props: { ...rail, flow: flow.key } }] } };
  drawPage(both, { path: "/app/find?kpi=open_cases", routes, ui: two });
  expect(await screen.findByRole("button", { name: "Remove Live sites" })).toBeDefined();
});

const strip = { block: "kpi_strip", props: { tiles: [{ kind: "in_stage", stage: "design", label: "On the board" }, { kind: "kpi", kpi: "late" }, { kind: "done" }] } };
const LATE = { key: "late", label: "Late", type: "overdue", unit: "count", field_unit: null, flow: "store_launch", value: 3, previous: null, series: [], stages: [], groups: [], scope: "client", scopes: ["client"], departments: [], definition: "", cases: ["MX-0001", "MX-0003"], others: 1 };
const withStrip = (props: Record<string, unknown> = rail): UiPage => ({ key: "find", layout: "standard", regions: { hero: [strip], main: [{ block: "case_search", props }] } });
const counted = { ...routes, "GET /app/kpis": () => [LATE] };

test("a number pressed filters the search: a chip says which, the filters narrow it, and Back undoes the press", async () => {
  drawPage(withStrip(), { path: "/app/find", routes: counted });
  await waitFor(() => expect(titles()).toHaveLength(4));
  await userEvent.click(await screen.findByRole("button", { name: /On the board/, pressed: false }));
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Bandra West"]));
  expect(location()).toBe("/app/find?kpi=in_stage.design");
  expect(screen.queryByRole("dialog")).toBeNull();
  await userEvent.click(chip("Mumbai"));
  await waitFor(() => expect(titles()).toEqual(["Bandra West"]));
  await userEvent.click(screen.getByRole("button", { name: "Remove On the board" }));
  await waitFor(() => expect(titles()).toEqual(["Bandra West", "Juhu"]));
  back();
  await waitFor(() => expect(titles()).toEqual(["Bandra West"]));
  back();
  await waitFor(() => expect(titles()).toHaveLength(4));
  await expectNoAxeViolations(document.body);
});

test("a second KPI pressed waits for its own answer, not every site meanwhile", async () => {
  let answer = () => {};
  const held = new Promise<void>((done) => (answer = done));
  const two = { ...strip, props: { tiles: [{ kind: "kpi", kpi: "late" }, { kind: "kpi", kpi: "slow" }] } };
  const both: UiPage = { key: "find", layout: "standard", regions: { hero: [two], main: [{ block: "case_search", props: rail }] } };
  const SLOW = { ...LATE, key: "slow", label: "Slow", cases: ["MX-0002"], others: 0 };
  const kpis = async (r: Request) => {
    const asked = new URL(r.url).searchParams;
    if (asked.get("keys") === "slow") await held;
    return [LATE, SLOW].filter((k) => asked.get("keys")?.split(",").includes(k.key));
  };
  drawPage(both, { path: "/app/find?kpi=kpi.late", routes: { ...routes, "GET /app/kpis": kpis } });
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Koramangala"]));
  await userEvent.click(await screen.findByRole("button", { name: /Slow/, pressed: false }));
  await waitFor(() => expect(location()).toBe("/app/find?kpi=kpi.slow"));
  expect(titles()).toEqual([]);
  answer();
  await waitFor(() => expect(titles()).toEqual(["Bandra West"]));
});

test.each([["a KPI, whose answer takes a while", /Late/, "kpi.late", ["Koramangala"]], ["a count, with a stage picked", /On the board/, "in_stage.design", []]])("words typed right before pressing %s stay, also after Back", async (_, tile, kpi, left) => {
  const slowly = { ...routes, "GET /app/kpis": async () => (await new Promise((done) => setTimeout(done, 50)), [LATE]) };
  drawPage(withStrip(), { path: "/app/find?stage=bd_qualification", routes: slowly });
  const press = await screen.findByRole("button", { name: tile, pressed: false });
  await waitFor(() => expect(titles()).toEqual(["Koramangala"]));
  fireEvent.change(await bar(), { target: { value: "koram" } });
  fireEvent.click(press); // at once: the pause isn't over
  await waitFor(() => expect(location()).toMatch(new RegExp(`kpi=${kpi}`)));
  await longer();
  expect(new URLSearchParams(location()?.split("?")[1]).get("q")).toBe("koram");
  expect(await bar()).toHaveProperty("value", "koram");
  expect(titles()).toEqual(left);
  back();
  await waitFor(() => expect(location()).toBe("/app/find?stage=bd_qualification&q=koram"));
});

test("a number pressed takes over from open or finished", async () => {
  drawPage(withStrip(), { path: "/app/find?state=completed", routes: counted });
  await waitFor(() => expect(titles()).toEqual(["Juhu"]));
  await userEvent.click(await screen.findByRole("button", { name: /On the board/, pressed: false }));
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Bandra West"]));
  expect(location()).toBe("/app/find?kpi=in_stage.design");
});

test("a chip pressed stays where it is", async () => {
  drawPage(page({ layout: "filter_rail", filters: ["status"] }), { path: "/app/find", routes });
  await waitFor(() => expect(titles()).toHaveLength(4));
  const chips = () => within(screen.getByRole("group", { name: "Status" })).getAllByRole("button").map((b) => b.textContent);
  const before = chips();
  await userEvent.click(chip("Completed"));
  await waitFor(() => expect(location()).toBe("/app/find?state=completed"));
  expect(chips()).toEqual(before);
});

test("a range is written when the sliding pauses, not at each step", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("the fixtures have a flow");
  const sized = { ...sampleUi, flows: [{ ...flow, start_fields: [...flow.start_fields, { key: "area", label: "Area", type: "number" }] }] } as AppUi;
  const rows = SITES.map((c, i) => ({ ...c, fields: { ...c.fields, area: 100 * (i + 1) } }));
  drawPage(page({ layout: "filter_rail", filters: ["city"], range: "area" }), { path: "/app/find", routes: { "GET /app/cases": () => rows }, ui: sized });
  await waitFor(() => expect(titles()).toHaveLength(4));
  const [low] = screen.getAllByRole("slider");
  if (!low) throw new Error("no slider");
  for (const value of ["150", "200", "250"]) fireEvent.change(low, { target: { value } });
  expect(location()).toBe("/app/find");
  await waitFor(() => expect(location()).toBe("/app/find?f_area=250..400"));
  expect(titles()).toEqual(["Koramangala", "Juhu"]);
});

test("a KPI pressed lists the sites it counts, and says how many aren't here", async () => {
  drawPage(withStrip(), { path: "/app/find?kpi=kpi.late", routes: counted });
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Koramangala"]));
  expect(screen.getByRole("button", { name: "Remove Late" })).toBeDefined();
  expect(screen.getByText("1 more site is counted, but isn't in this list.")).toBeDefined();
});

test("a number counts within the search's `stages`, and lists as many", async () => {
  drawPage(withStrip({ ...rail, stages: ["design"] }), { path: "/app/find", routes: counted });
  await waitFor(() => expect(titles()).toEqual(["Indiranagar", "Bandra West"]));
  const done = screen.getByRole("button", { name: /Completed/, pressed: false });
  const n = Number(/\d+/.exec(done.textContent ?? "")?.[0]);
  expect(n).toBe(1);
  await userEvent.click(done);
  await waitFor(() => expect(location()).toBe("/app/find?kpi=done"));
  await waitFor(() => expect(titles()).toHaveLength(n));
});
