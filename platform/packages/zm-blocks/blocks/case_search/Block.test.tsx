import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { UiPage } from "../../src";
import { problem, sampleCases, startableUi } from "../../src/test";
import { drawPage, location } from "../../src/test/render";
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
