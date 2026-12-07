import { screen, within } from "@testing-library/react";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { AppUi, UiPage } from "../../src";
import { problem, sampleCases, sampleUi } from "../../src/test";
import { drawPage } from "../../src/test/render";

// S2-12: where the work sits, from the cases the page's case table reads anyway.
const page: UiPage = { key: "home", layout: "standard", regions: { main: [{ block: "stage_pipeline", props: {} }] } };

test("each stage shows the cases open in it now, then the completed ones", async () => {
  drawPage(page, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases } });
  const list = await screen.findByRole("list", { name: "Store launch pipeline" });
  const items = within(list).getAllByRole("listitem").map((li) => li.textContent);
  // MX-0001 and MX-0002 are open at the second and first stage, MX-0003 at the third
  expect(items).toEqual(["BD qualification1", "→Legal1", "→Design1", "→Completed0"]);
});

test("issue 216: under a stage, the cases that skipped it or ended it rejected", async () => {
  const rejected = sampleCases.map((c, i) => (i === 0 ? { ...c, stages: c.stages.map((s, j) => (j === 1 ? { ...s, state: "rejected" as const } : s)) } : c));
  drawPage(page, { path: "/app/home", routes: { "GET /app/cases": () => rejected } });
  const list = await screen.findByRole("list", { name: "Store launch pipeline" });
  expect(within(list).getByText("Legal").closest("li")?.textContent).toContain("1 rejected");
  expect(within(list).queryByText(/skipped/)).toBeNull();
});

test("a cut-off list shows its counts as at least", async () => {
  drawPage(page, {
    path: "/app/home",
    routes: { "GET /app/cases": () => new Response(JSON.stringify(sampleCases), { headers: { "Content-Type": "application/json", "X-Truncated": "true" } }) },
  });
  const list = await screen.findByRole("list", { name: "Store launch pipeline" });
  expect(within(list).getAllByText("+").length).toBe(4);
});

test("a failed read offers Retry", async () => {
  drawPage(page, { path: "/app/home", routes: { "GET /app/cases": () => problem(500) } });
  expect(await screen.findByRole("button", { name: "Retry" })).toBeDefined();
});

test.each(["light", "dark"] as const)("axe passes (%s)", async (scheme) => {
  drawPage(page, { path: "/app/home", routes: { "GET /app/cases": () => sampleCases }, scheme });
  await screen.findByRole("list", { name: "Store launch pipeline" });
  await expectNoAxeViolations();
});

test("S3-54: inner stages show under the sub-flow's name", async () => {
  const flow = sampleUi.flows[0];
  if (!flow) throw new Error("no sample flow");
  const ui: AppUi = {
    ...sampleUi,
    flows: [
      {
        ...flow,
        stages: [
          { key: "bd_qualification", name: "BD qualification", department: "bd", after: [] },
          { key: "id_check", name: "ID check", department: "legal", after: ["bd_qualification"], via: "kyc_step", via_name: "KYC" },
          { key: "aml", name: "AML screen", department: "legal", after: ["id_check"], via: "kyc_step", via_name: "KYC" },
          { key: "design", name: "Design", department: "design", after: ["aml"] },
        ],
      },
    ],
  };
  drawPage(page, { path: "/app/home", ui, routes: { "GET /app/cases": () => sampleCases } });
  const list = await screen.findByRole("list", { name: "Store launch pipeline" });
  // the group label once, over its two stages, then the flow's own stages as before
  const group = within(list).getByText("KYC").closest("li");
  expect(group).not.toBeNull();
  expect(within(group as HTMLElement).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["ID check0", "→AML screen0"]);
  expect(within(list).getAllByText("KYC")).toHaveLength(1);
  expect(within(list).getByText("Design").closest("li")?.textContent).toBe("→Design1");
});
