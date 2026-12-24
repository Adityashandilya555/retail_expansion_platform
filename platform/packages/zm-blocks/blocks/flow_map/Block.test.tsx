import { screen, within } from "@testing-library/react";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { UiPage } from "../../src";
import { sampleCase, sampleCases, sampleUi } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";
import { layout } from "./Block";

// S2-12: a flow's stages as a map; the hidden list says the same for screen readers.
const home: UiPage = { key: "home", layout: "standard", regions: { main: [{ block: "flow_map", props: {} }] } };
const stages = async () => within(await screen.findByRole("list", { name: "Store launch stages" })).getAllByRole("listitem").map((li) => li.textContent);

test("columns follow `after`: parallel stages share one, in flow order", () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("no flow");
  const fork = {
    ...flow,
    stages: [
      { key: "a", name: "A", department: "bd", after: [] },
      { key: "b", name: "B", department: "bd", after: ["a"] },
      { key: "c", name: "C", department: "bd", after: ["a"] },
      { key: "d", name: "D", department: "bd", after: ["b", "c"] },
    ],
  };
  const at = layout(fork);
  expect([at.get("a")?.x, at.get("b")?.x, at.get("c")?.x, at.get("d")?.x]).toEqual([0, 260, 260, 520]);
  expect(at.get("b")?.y).toBeLessThan(at.get("c")?.y ?? 0);
});

test("on a department page each stage counts its open cases", async () => {
  drawPage(home, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("1 open", { exact: false });
  expect(await stages()).toEqual(["BD qualification: 1 open", "Legal, after BD qualification: 1 open", "Design, after Legal: 1 open"]);
});

test("on a case page each stage says the case's state there", async () => {
  drawPage(casePage({ overview: [{ block: "flow_map", props: {} }] }), { path: "/app/cases/MX-0001", routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findAllByText("Done");
  expect(await stages()).toEqual(["BD qualification: Done", "Legal, after BD qualification: In progress", "Design, after Legal: Not started"]);
});

test("on a phone the map keeps a readable size and scrolls sideways, by keys too", async () => {
  drawPage(home, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("1 open", { exact: false });
  const scroller = screen.getByRole("group", { name: "Store launch map" });
  expect(scroller.tabIndex).toBe(0);
  expect(scroller.style.overflowX).toBe("auto");
  // 3 columns, 710 px wide: fitView (padding 0.1) zooms 1 / 1.1 × the box over the flow, so 0.8 needs 625 px
  const drawing = scroller.querySelector<HTMLElement>("[data-zm-flow-map]");
  expect(drawing?.style.minWidth).toBe(`${Math.ceil(710 * 1.1 * 0.8) + 4}px`);
});

test.each(["light", "dark"] as const)("axe passes (%s)", async (scheme) => {
  drawPage(home, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases }, scheme });
  await screen.findAllByText("1 open", { exact: false });
  await expectNoAxeViolations();
});

test("S3-54: a sub-flow's stages carry its name", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("no flow");
  const ui = {
    ...sampleUi,
    flows: [{ ...flow, stages: [{ key: "a", name: "A", department: "bd", after: [] }, { key: "b", name: "B", department: "bd", after: ["a"], via: "kyc_step", via_name: "KYC" }] }],
  };
  drawPage(home, { path: "/app/home", ui, routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("0 open", { exact: false });
  expect(await stages()).toEqual(["A: 0 open", "KYC: B, after A: 0 open"]);
});

test("issue 409: a stage waiting for one step of another names that step", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("no flow");
  const ui = {
    ...sampleUi,
    flows: [{ ...flow, stages: [{ key: "a", name: "Legal", department: "bd", after: [] }, { key: "b", name: "Fit-out", department: "bd", after: ["a"], milestones: { a: "Sign LOI" } }] }],
  };
  drawPage(home, { path: "/app/home", ui, routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("0 open", { exact: false });
  expect(await stages()).toEqual(["Legal: 0 open", "Fit-out, after Legal's Sign LOI: 0 open"]);
});

test("issue 547: a stage that needs only some of the ones before it says how many", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("no flow");
  const stage = (key: string, name: string) => ({ key, name, department: "bd", after: [] as string[] });
  const fit = { ...stage("d", "Fit-out"), after: ["a", "b", "c"], any_of: [{ at_least: 2, any: [{ stage: "a", step: "Sign LOI" }, { stage: "b" }, { stage: "c" }] }] };
  const ui = { ...sampleUi, flows: [{ ...flow, stages: [stage("a", "Legal"), stage("b", "Design"), stage("c", "Tax"), fit] }] };
  drawPage(home, { path: "/app/home", ui, routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("0 open", { exact: false });
  expect((await stages()).at(-1)).toBe("Fit-out, after at least 2 of (Legal's Sign LOI, Design, Tax): 0 open");
});
