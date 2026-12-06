import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import type { AppUi, UiPage } from "../../src";
import { problem, sampleCases, sampleUi, startableUi } from "../../src/test";
import { daysSince } from "../../src/cases";
import { drawPage, location } from "../../src/test/render";

const sitesPage = (props: Record<string, unknown>): UiPage => ({
  key: "sites",
  layout: "standard",
  regions: { main: [{ block: "case_table", props }] },
});
const SITES = { flow: "store_launch", columns: ["code", "site_name", "city", "stage", "status"] };
const routes = { "GET /app/cases": () => sampleCases };

const cells = (table: HTMLElement) =>
  [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
const codes = (table: HTMLElement) => cells(table).map((row) => row[0]);
const headers = (table: HTMLElement) => within(table).getAllByRole("columnheader").map((h) => h.textContent);

afterEach(() => vi.restoreAllMocks());

test("Sites lists the 3 demo sites: code, site name, city, current stage and status", async () => {
  const calls = drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(headers(table)).toEqual(["Code", "Site name", "City", "Stage", "Status"]);
  // the stage cell is the current stage's name, then a mini tracker (its labels are for screen readers)
  expect(cells(table)).toEqual([
    ["MX-0001", "Indiranagar", "Bengaluru", expect.stringMatching(/^Legal/), "Open"],
    ["MX-0002", "Koramangala", "Bengaluru", expect.stringMatching(/^BD qualification/), "Open"],
    ["MX-0003", "Bandra West", "Mumbai", expect.stringMatching(/^Design/), "Open"],
  ]);
  expect(new URL(calls[0]?.url ?? "").search).toBe("?flow=store_launch");
});

test("filtering by stage updates the URL and the rows", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  const user = userEvent.setup();
  await user.click(screen.getByRole("checkbox", { name: "Legal" }));
  expect(location()).toBe("/app/sites?stage=legal");
  expect(codes(table)).toEqual(["MX-0001"]);
  await user.click(screen.getByRole("checkbox", { name: "Design" }));
  expect(location()).toBe("/app/sites?stage=legal&stage=design");
  expect(codes(table)).toEqual(["MX-0001", "MX-0003"]);
});

test("a stage filter in the URL applies on arrival; search narrows by code or name", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites?stage=bd_qualification&stage=design", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Koramangala");
  expect(codes(table)).toEqual(["MX-0002", "MX-0003"]);
  await userEvent.setup().type(screen.getByRole("searchbox", { name: "Search sites" }), "bandra");
  expect(codes(table)).toEqual(["MX-0003"]);
});

test("a row opens the case page", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await userEvent.setup().click(await within(table).findByText("Bandra West"));
  expect(location()).toBe("/app/cases/MX-0003");
});

test("on a department page `stages` keeps the cases in those stages; defaults fill flow and columns", async () => {
  drawPage(sitesPage({ stages: ["legal"] }), { path: "/app/legal", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(headers(table)).toEqual(["Code", "Site", "Stage", "Status", "Open tasks"]);
  expect(codes(table)).toEqual(["MX-0001"]);
  expect(screen.queryByRole("checkbox")).toBeNull(); // one stage: nothing to filter
});

test("days in stage, my tasks and a closed case", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-25T09:00:00Z"), toFake: ["Date"] });
  const [first, , third] = sampleCases;
  if (!first || !third) throw new Error("the fixtures have three sites");
  drawPage(sitesPage({ columns: ["code", "age", "my_tasks", "status"] }), {
    routes: { "GET /app/cases": () => [first, { ...third, status: "closed" }] },
  });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(headers(table)).toEqual(["Code", "Days in stage", "My tasks", "Status"]);
  expect(cells(table)).toEqual([
    ["MX-0001", "5", "1", "Open"],
    ["MX-0003", "5", "0", "Closed"],
  ]);
  vi.useRealTimers();
});

const legalSla5: AppUi = {
  ...sampleUi,
  flows: sampleUi.flows.map((f) => ({ ...f, stages: f.stages.map((s) => (s.key === "legal" ? { ...s, sla_days: 5 } : s)) })),
};

test("sla_days 5 on Legal: a case 6 days in Legal shows an overdue pill", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-26T09:00:01Z"), toFake: ["Date"] }); // 6 days after the fixtures' stage start
  drawPage(sitesPage(SITES), { path: "/app/sites", routes, ui: legalSla5 });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(cells(table).map((row) => row[4])).toEqual(["OpenOverdue in Legal", "Open", "Open"]); // MX-0001 only: Design has no SLA
  vi.useRealTimers();
});

test("five days in Legal is not overdue", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-25T09:00:00Z"), toFake: ["Date"] });
  drawPage(sitesPage(SITES), { path: "/app/sites", routes, ui: legalSla5 });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(within(table).queryByText(/Overdue/)).toBeNull();
  vi.useRealTimers();
});

test("parallel stages: a late second open stage is overdue, named in the pill, and Days in stage counts it", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-26T09:00:01Z"), toFake: ["Date"] });
  const [first] = sampleCases;
  if (!first) throw new Error("the fixtures have three sites");
  // BD qualification reopened a day ago, while Legal (sla_days 5) has run for 6 days alongside it
  const parallel = {
    ...first,
    stages: first.stages.map((s) =>
      s.key === "bd_qualification" ? { ...s, state: "open" as const, started_at: "2026-10-25T09:00:00Z", ended_at: null } : s,
    ),
  };
  drawPage(sitesPage({ columns: ["code", "stage", "age", "status"] }), { routes: { "GET /app/cases": () => [parallel] }, ui: legalSla5 });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(cells(table)).toEqual([["MX-0001", expect.stringMatching(/^BD qualification/), "6", "OpenOverdue in Legal"]]);
  vi.useRealTimers();
});

test("daysSince reads the API's ISO times (`Z` or `+00:00`), as every browser parses them", () => {
  vi.useFakeTimers({ now: new Date("2026-10-25T09:00:00Z"), toFake: ["Date"] });
  expect(daysSince("2026-10-18T09:00:00Z")).toBe(7);
  expect(daysSince("2026-10-18T09:00:00.000+00:00")).toBe(7);
  expect(daysSince("2026-10-18T14:30:00+05:30")).toBe(7);
  vi.useRealTimers();
});

test("New Site shows when the flow has a start form, with the props of a release published before it (S3-02)", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes, ui: startableUi });
  expect(await screen.findByRole("button", { name: "New Site" })).toBeDefined();
  cleanup();
  // a department page's table: no `flow` prop, the release's flow
  drawPage(sitesPage({ stages: ["legal"] }), { path: "/app/legal", routes, ui: startableUi });
  expect(await screen.findByRole("button", { name: "New Site" })).toBeDefined();
});

test("no start form (the user may not start a site): no New Site", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  await within(await screen.findByRole("table", { name: "Sites" })).findByText("Indiranagar");
  expect(screen.queryByRole("button", { name: /^New/ })).toBeNull();
});

test("no cases says so; an error shows Retry, and Retry loads them", async () => {
  let up = false;
  drawPage(sitesPage(SITES), { routes: { "GET /app/cases": () => (up ? [] : problem(500)) } });
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("Couldn't load the sites.");
  up = true;
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("No sites yet")).toBeDefined();
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes, scheme });
  await within(await screen.findByRole("table", { name: "Sites" })).findByText("Indiranagar");
  await expectNoAxeViolations();
});

const withStatuses: AppUi = {
  ...sampleUi,
  flows: sampleUi.flows.map((f) => ({
    ...f,
    statuses: [
      { key: "vendor_changes", label: "Vendor requested changes" },
      { key: "signed", label: "Signed" },
    ],
  })),
};

test("S3-33: the status filter asks the API for that status, options from the flow's statuses", async () => {
  const labelled = sampleCases.map((c) => ({ ...c, status_key: "vendor_changes", status_label: "Vendor requested changes" }));
  const calls = drawPage(sitesPage({ ...SITES, columns: ["code", "status_label"] }), {
    path: "/app/sites",
    ui: withStatuses,
    routes: {
      "GET /app/cases": (req) => (new URL(req.url).searchParams.get("status_key") === "vendor_changes" ? [labelled[0]] : labelled),
    },
  });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0003");
  expect(headers(table)).toEqual(["Code", "Business status"]);
  expect(new URL(calls[0]?.url ?? "").searchParams.has("status_key")).toBe(false);
  await userEvent.setup().click(screen.getAllByLabelText("Filter by business status")[0] as HTMLElement);
  await userEvent.setup().click(await screen.findByRole("option", { name: "Vendor requested changes" }));
  expect(location()).toBe("/app/sites?status=vendor_changes");
  await vi.waitFor(() => expect(codes(table)).toEqual(["MX-0001"]));
  expect(new URL(calls.at(-1)?.url ?? "").searchParams.get("status_key")).toBe("vendor_changes");
});

test("S3-33: no Business status filter while the flow has no statuses", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(screen.queryAllByLabelText("Filter by business status")).toEqual([]);
});
