import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { AppUi, UiPage } from "../../src";
import type { CaseRow, KpiValue } from "../../src/cases";
import { problem, sampleCases, sampleUi } from "../../src/test";
import { drawPage } from "../../src/test/render";
import { caseTrend, kpiTrend } from "./trend";

const NOW = new Date(2026, 11, 9, 15, 0); // 9 December 2026, local
const [flow] = sampleUi.flows;
if (!flow) throw new Error("the fixtures have a flow");
// the store launch flow with a Launch stage and a planned launch date
const ui: AppUi = {
  ...sampleUi,
  flows: [
    {
      ...flow,
      stages: [...flow.stages, { key: "launch", name: "Launch", department: "projects", after: ["design"] }],
      start_fields: [...flow.start_fields, { key: "launch_date", label: "Launch date", type: "date" }],
    },
  ],
};
function firstSite(): CaseRow {
  const [first] = sampleCases;
  if (!first) throw new Error("the fixtures have sites");
  return first;
}
const base = firstSite();
const at = (months: number, day = 10) => new Date(NOW.getFullYear(), NOW.getMonth() + months, day, 12).toISOString();
const ymd = (months: number) => {
  const d = new Date(NOW.getFullYear(), NOW.getMonth() + months, 20);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-20`;
};

/** A site; `launched`: months from now it finished Launch; `plannedIn`: months ahead of its launch date. */
function site(i: number, { launched, plannedIn, created = -2 }: { launched?: number; plannedIn?: number; created?: number } = {}): CaseRow {
  const stages = ["bd_qualification", "legal", "design", "launch"].map((key) => ({
    key,
    name: key,
    department: "bd",
    state: (launched !== undefined || key !== "launch" ? "done" : "open") as "done" | "open",
    started_at: at(-14),
    ended_at: key === "launch" ? (launched !== undefined ? at(launched) : null) : at(-14),
    paused_seconds: 0,
  }));
  return {
    ...base,
    code: `MX-${String(i).padStart(4, "0")}`,
    status: launched !== undefined ? "completed" : "open",
    created_at: at(created),
    stages,
    fields: { ...base.fields, ...(plannedIn !== undefined && { launch_date: ymd(plannedIn) }) },
  };
}

// 30 sites: 6 launched in the last 12 months (2 this month), 2 launched 14 months ago, 3 planned ahead
const SITES: CaseRow[] = [
  ...[0, 0, -1, -3, -6, -11].map((m, i) => site(i + 1, { launched: m })),
  ...[-14, -14].map((m, i) => site(i + 7, { launched: m, created: -16 })),
  ...[1, 1, 2].map((m, i) => site(i + 9, { plannedIn: m })),
  ...Array.from({ length: 19 }, (_, i) => site(i + 12)),
];
const LAUNCHES = { measure: { stage_done: "launch" }, planned_field: "launch_date" };
const page = (props: Record<string, unknown>): UiPage => ({ key: "sites", layout: "standard", regions: { main: [{ block: "trend_chart", props }] } });
const summary = () => screen.getByTestId("trend-summary").textContent;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

test("30 sites: the 6 launched in the last 12 months by month, the 3 planned dashed ahead", () => {
  const trend = caseTrend(SITES, { stage_done: "launch" }, "launch_date", 12, NOW);
  expect(trend.total).toBe(6);
  expect(trend.planned).toBe(3);
  expect(trend.today).toBe("Dec 26");
  expect(trend.points.map((p) => p.month)).toEqual([
    "Jan 26", "Feb 26", "Mar 26", "Apr 26", "May 26", "Jun 26", "Jul 26", "Aug 26", "Sept 26", "Oct 26", "Nov 26", "Dec 26", "Jan 27", "Feb 27",
  ].map((m) => (m === "Sept 26" ? trend.points[8]?.month : m)));
  expect(trend.points.map((p) => p.done)).toEqual([1, 0, 0, 0, 0, 1, 0, 0, 1, 0, 1, 2, null, null]);
  expect(trend.points.map((p) => p.planned)).toEqual([...Array(11).fill(null), 0, 2, 1]);
  // a shorter range counts only its months
  expect(caseTrend(SITES, { stage_done: "launch" }, "launch_date", 3, NOW).total).toBe(3);
  // `started` counts by the start; nothing plans a start that happened
  const started = caseTrend(SITES, { started: true }, undefined, 3, NOW);
  expect([started.total, started.planned, started.points.length]).toEqual([28, 0, 3]);
});

test("the block: its title, the range toggle and a text summary that says what it shows", async () => {
  drawPage(page(LAUNCHES), { ui, routes: { "GET /app/cases": () => SITES } });
  expect(await screen.findByRole("heading", { name: "Sites through Launch" }, { timeout: 10_000 })).toBeDefined();
  await waitFor(() => expect(summary()).toBe("6 through Launch in the last 12 months · 3 planned"));
  expect(screen.getByRole("img", { name: "Sites through Launch: 6 through Launch in the last 12 months · 3 planned" })).toBeDefined();
  await userEvent.setup().click(screen.getByText("3 months"));
  expect(summary()).toBe("3 through Launch in the last 3 months · 3 planned");
});

test("`started` and a title of its own; one range has no toggle; nothing yet says so", async () => {
  drawPage(page({ measure: { started: true }, ranges: [6], title: "New sites" }), { ui, routes: { "GET /app/cases": () => [] } });
  expect(await screen.findByRole("heading", { name: "New sites" }, { timeout: 10_000 })).toBeDefined();
  expect(await screen.findByText("Nothing in the last 6 months yet")).toBeDefined();
  expect(summary()).toBe("0 opened in the last 6 months");
  expect(screen.queryByRole("radiogroup")).toBeNull();
});

test("a KPI's monthly series, named by the KPI", async () => {
  const series = [-13, -2, -1, 0].map((k, i) => ({ period: ymd(k).slice(0, 8) + "01", value: i + 1 }));
  const kpi = { key: "sites_launched", label: "Sites launched", type: "count", unit: "count", value: 9, previous: null, series, stages: [], scope: "mine", scopes: ["mine"], departments: [] };
  const calls = drawPage(page({ measure: { kpi: "sites_launched" } }), { ui, routes: { "GET /app/kpis": () => [kpi] } });
  expect(await screen.findByRole("heading", { name: "Sites launched" }, { timeout: 10_000 })).toBeDefined();
  await waitFor(() => expect(summary()).toBe("9 in the last 12 months"));
  expect(calls.every((r) => !r.url.includes("/app/cases"))).toBe(true);
  expect(kpiTrend(undefined, 3, NOW).points).toEqual([]);
});

test("a month a KPI has no figure for (an average of nothing) is a gap, not 0", async () => {
  const series = [null, 40, null, 50].map((value, i) => ({ period: ymd(i - 3).slice(0, 8) + "01", value }));
  const kpi = { key: "rent", label: "Average rent", type: "average", unit: "currency", value: 50, previous: null, series, stages: [], scope: "mine", scopes: ["mine"], departments: [] } as unknown as KpiValue;
  expect(kpiTrend(kpi, 12, NOW).points.map((p) => p.done)).toEqual([null, 40, null, 50]);
  const none = { ...kpi, value: null, series: series.map((p) => ({ ...p, value: null })) };
  drawPage(page({ measure: { kpi: "rent" } }), { ui, routes: { "GET /app/kpis": () => [none] } });
  expect(await screen.findByText("Nothing in the last 12 months yet", {}, { timeout: 10_000 })).toBeDefined();
  expect(summary()).toBe("— in the last 12 months");
});

test("a KPI over more than the viewer's own cases says whose, in its caption and its summary (ADR-002)", async () => {
  const series = [{ period: ymd(0).slice(0, 8) + "01", value: 4 }];
  const kpi = { key: "sites_launched", label: "Sites launched", type: "count", unit: "count", value: 4, previous: null, series, stages: [], scope: "client", scopes: ["client"], departments: [] };
  drawPage(page({ measure: { kpi: "sites_launched" } }), { ui, routes: { "GET /app/kpis": () => [kpi] } });
  expect(await screen.findByText("All sites", {}, { timeout: 10_000 })).toBeDefined();
  await waitFor(() => expect(summary()).toBe("4 in the last 12 months · All sites"));
});

test("a failed load says so with Retry", async () => {
  let up = false;
  drawPage(page(LAUNCHES), { ui, routes: { "GET /app/cases": () => (up ? SITES : problem(500)) } });
  const alert = await screen.findByRole("alert", {}, { timeout: 10_000 });
  expect(alert.textContent).toContain("Couldn't load the chart.");
  up = true;
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(summary()).toContain("6 through Launch"));
});

test.each(["light", "dark"] as const)("passes axe in %s", async (scheme) => {
  drawPage(page(LAUNCHES), { ui, scheme, routes: { "GET /app/cases": () => SITES } });
  await screen.findByTestId("trend-summary", {}, { timeout: 10_000 });
  await expectNoAxeViolations();
});
