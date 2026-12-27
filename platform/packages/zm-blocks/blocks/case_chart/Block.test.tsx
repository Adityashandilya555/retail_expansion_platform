import { cleanup, screen, waitFor } from "@testing-library/react";
import { expect, test } from "vitest";
import type { UiPage } from "../../src";
import type { CaseRow } from "../../src/cases";
import { sampleCases, sampleUi } from "../../src/test";
import { drawPage } from "../../src/test/render";
import { countBy } from "./Block";

const page = (props: Record<string, unknown>): UiPage => ({ key: "home", layout: "standard", regions: { main: [{ block: "case_chart", props }] } });
const [first] = sampleCases as CaseRow[];
const [flow] = sampleUi.flows;
if (!first || !flow) throw new Error("no sample case");
const site = (city: unknown, over: Partial<CaseRow> = {}): CaseRow => ({ ...first, fields: { site_name: "x", city }, ...over });
const both = first.stages.map((s, i) => ({ ...s, state: i === 0 ? ("done" as const) : ("open" as const) }));

test("cases by name: the most first, a hidden or empty value under none, two open stages under both, a finished one under what became of it", () => {
  const rows = [site("Pune"), site("Mumbai"), site("Mumbai"), site(null), site("Delhi", { hidden: ["city"] })];
  expect(countBy(rows, "city", flow, false).map((p) => [p.label, p.value])).toEqual([["Mumbai", 2], ["Pune", 1]]);
  expect(countBy([site("Pune", { stages: both }), site("Pune", { stages: both, status: "completed" })], "stage", flow, false).map((p) => [p.label, p.value])).toEqual([["Legal", 1], ["Design", 1], ["Completed", 1]]);
});

test("past eight the rest are one bar; a map keeps them all, one point per city whatever it is called", () => {
  const rows = Array.from({ length: 10 }, (_, i) => site(`Town ${i}`));
  const points = countBy(rows, "city", flow, false);
  expect(points).toHaveLength(8);
  expect(points.at(-1)).toMatchObject({ label: "3 others", value: 3 });
  expect(countBy(rows, "city", flow, true)).toHaveLength(10);
  expect(countBy([site("Bangalore"), site("Bengaluru")], "city", flow, true)).toEqual([{ key: "Bengaluru", label: "Bengaluru", value: 2 }]);
});

test("draws open cases by a field, named after what it counts", async () => {
  drawPage(page({ design: "ranked", by: "city" }), { routes: { "GET /app/cases": () => [site("Pune"), site("Pune"), site("Goa", { status: "completed" })] } });
  expect(await screen.findByRole("heading", { name: "Open sites by city" })).toBeDefined();
  expect(screen.getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["Pune2"]);
});

test("cases per month, and a KPI the user may not see draws nothing", async () => {
  const now = new Date().toISOString();
  drawPage(page({ design: "skyline", measure: { started: true }, months: 6 }), { routes: { "GET /app/cases": () => [site("Pune", { created_at: now }), site("Goa", { created_at: now })] } });
  expect(await screen.findByRole("heading", { name: "Sites opened" })).toBeDefined();
  expect(screen.getAllByRole("row")).toHaveLength(7);
  cleanup();
  const calls = drawPage(page({ design: "line", measure: { kpi: "secret" } }), { routes: { "GET /app/kpis": () => [] } });
  await waitFor(() => expect(calls).toHaveLength(1));
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  expect(screen.queryByText("secret")).toBeNull();
});

test("a chart over time takes a measure, a count what it is by; never both", async () => {
  drawPage(page({ design: "skyline", by: "city" }));
  expect(await screen.findByText("This part of the page can't be shown")).toBeDefined();
});
