import { screen, within } from "@testing-library/react";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { UiPage } from "../../src";
import { problem, sampleCases } from "../../src/test";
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
