import { screen, within } from "@testing-library/react";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { UiPage } from "../../src";
import { sampleCase, sampleCases, sampleUi } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";
import { arrows, layout } from "./Block";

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
  expect([at.get("a")?.x, at.get("b")?.x, at.get("c")?.x, at.get("d")?.x]).toEqual([0, 280, 280, 560]);
  expect(at.get("b")?.y).toBeLessThan(at.get("c")?.y ?? 0);
});

test("on a department page each stage counts its open cases", async () => {
  drawPage(home, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("1 open", { exact: false });
  expect(await stages()).toEqual(["BD qualification: 1 open", "Legal, after BD qualification completed: 1 open", "Design, after Sign LOI in Legal approved and DD checklist in Legal done: 1 open"]);
});

test("on a case page each stage says the case's state there", async () => {
  drawPage(casePage({ overview: [{ block: "flow_map", props: {} }] }), { path: "/app/cases/MX-0001", routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findAllByText("Done");
  expect(await stages()).toEqual(["BD qualification: Done", "Legal, after BD qualification completed: In progress", "Design, after Sign LOI in Legal approved (done) and DD checklist in Legal done (waiting): Not started"]);
});

test("on a phone the map keeps a readable size and scrolls sideways, by keys too", async () => {
  drawPage(home, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("1 open", { exact: false });
  const scroller = screen.getByRole("group", { name: "Store launch map" });
  expect(scroller.tabIndex).toBe(0);
  expect(scroller.style.overflowX).toBe("auto");
  // 3 columns, 870 px wide: fitView (padding 0.1) zooms 1 / 1.1 × the box over the flow, so 0.8 needs 766 px
  const drawing = scroller.querySelector<HTMLElement>("[data-zm-flow-map]");
  expect(drawing?.style.minWidth).toBe(`${Math.ceil(870 * 1.1 * 0.8) + 4}px`);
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
    flows: [{ ...flow, stages: [{ key: "a", name: "A", department: "bd", after: [] }, { key: "b", name: "B", department: "bd", after: ["a"], triggers: [{ needs: "completed", waits_for: "A", full: "A completed", stages: ["a"], any: [] }], via: "kyc_step", via_name: "KYC" }] }],
  };
  drawPage(home, { path: "/app/home", ui, routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("0 open", { exact: false });
  expect(await stages()).toEqual(["A: 0 open", "KYC: B, after A completed: 0 open"]);
});

test("issue 549: an arrow per trigger, saying what it needs, and ticked once it is met", () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("no flow");
  const [bd, legal, design] = flow.stages;
  if (!bd || !legal || !design) throw new Error("no stages");
  const [loi, dd] = design.triggers ?? [];
  if (!loi || !dd) throw new Error("no triggers");
  const drawn = (triggers: typeof design.triggers) => arrows({ ...flow, stages: [bd, legal, { ...design, triggers }] }).slice(1);
  // two steps of one stage: two arrows, apart from each other
  expect(drawn([{ ...loi, state: "met" }, { ...dd, state: "open" }])).toEqual([
    { from: "legal", to: "design", label: "Sign LOI approved", state: "met", shift: -18 },
    { from: "legal", to: "design", label: "DD checklist done", state: "open", shift: 18 },
  ]);
  // issue 547: of several some are enough; a sub-flow among them has an arrow from each of its last stages
  const some = { needs: "any of 2", waits_for: "any of (Sign LOI in Legal, KYC)", full: "any of 2", stages: [], any: [loi, { needs: "completed", waits_for: "KYC", full: "KYC completed", stages: ["bd_qualification", "legal"], any: [] }] };
  expect(drawn([some]).map((a) => [a.from, a.label])).toEqual([
    ["legal", "any of 2: Sign LOI approved"],
    ["bd_qualification", "any of 2: completed"],
    ["legal", "any of 2: completed"],
  ]);
});

test("issue 549: a trigger that can't be met any more says so", async () => {
  const sample = sampleCase();
  const stages549 = sample.stages.map((s) => ({ ...s, triggers: s.triggers?.map((t) => ({ ...t, state: "failed" as const })) }));
  drawPage(casePage({ overview: [{ block: "flow_map", props: {} }] }), { path: "/app/cases/MX-0001", routes: { "GET /app/cases/MX-0001": () => ({ ...sample, stages: stages549 }) } });
  await screen.findAllByText("Done");
  expect((await stages()).at(-1)).toBe("Design, after Sign LOI in Legal approved (can't happen any more) and DD checklist in Legal done (can't happen any more): Not started");
});

test("PR 629's review: a screen reader hears what each of several triggers needs", async () => {
  const [flow] = sampleUi.flows;
  const [bd, legal, design] = flow?.stages ?? [];
  if (!flow || !bd || !legal || !design) throw new Error("no stages");
  const one = { needs: "", waits_for: "", stages: ["legal"], any: [] };
  const some = { ...one, full: "any of 2", stages: [], any: [{ ...one, full: 'Title check in Legal answered "Clear"' }, { ...one, full: "Legal over, however it ends" }] };
  const ui = { ...sampleUi, flows: [{ ...flow, stages: [bd, legal, { ...design, triggers: [some] }] }] };
  drawPage(home, { path: "/app/home", ui, routes: { "GET /app/cases": () => sampleCases } });
  await screen.findAllByText("1 open", { exact: false });
  expect((await stages()).at(-1)).toBe('Design, after any of 2 (Title check in Legal answered "Clear", Legal over, however it ends): 1 open');
});
