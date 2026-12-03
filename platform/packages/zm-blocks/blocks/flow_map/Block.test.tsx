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

test.each(["light", "dark"] as const)("axe passes (%s)", async (scheme) => {
  drawPage(home, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases }, scheme });
  await screen.findAllByText("1 open", { exact: false });
  await expectNoAxeViolations();
});
