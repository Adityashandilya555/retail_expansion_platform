import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { UiPage } from "../../src";
import { problem } from "../../src/test";
import { drawPage } from "../../src/test/render";

const page = (props: Record<string, unknown> = {}): UiPage => ({ key: "home", layout: "standard", regions: { aside: [{ block: "activity_feed", props }] } });
const row = { case_code: "MX-0001", flow: "store_launch", stage: null, task_name: null, outcome: null, by_name: null };
const FEED = [
  { ...row, kind: "stage_done", stage: "Legal", at: "2026-12-13T09:00:00Z" },
  { ...row, kind: "submitted", task_name: "Finalise DD verdict", outcome: "Send back", by_name: "Priya", at: "2026-12-13T08:59:00Z" },
  { ...row, case_code: "MX-0002", kind: "submitted", task_name: "Upload LOI", by_name: "Asha", at: "2026-12-12T09:00:00Z" },
  { ...row, case_code: "MX-0003", kind: "created", by_name: "Asha", at: "2026-12-11T09:00:00Z" },
];

test("the newest events across cases: what, which case, who; each opens its case", async () => {
  const calls = drawPage(page({ flow: "store_launch", limit: 4 }), { routes: { "GET /app/activity": () => FEED } });
  const lines = await within(await screen.findByRole("list", { name: "Recent activity" })).findAllByRole("listitem");
  expect(lines.map((l) => l.textContent)).toEqual([
    expect.stringMatching(/^Legal doneMX-0001 · /),
    expect.stringMatching(/^Finalise DD verdict: Send backMX-0001 · Priya · /),
    expect.stringMatching(/^Upload LOI submittedMX-0002 · Asha · /),
    expect.stringMatching(/^StartedMX-0003 · Asha · /),
  ]);
  expect(within(lines[2] as HTMLElement).getByRole("link", { name: "MX-0002" }).getAttribute("href")).toBe("/app/cases/MX-0002");
  expect(calls[0]?.url).toContain("flow=store_launch&limit=4");
});

test("nothing yet, and an error with Retry", async () => {
  let up = false;
  drawPage(page(), { routes: { "GET /app/activity": () => (up ? [] : problem(502)) } });
  const retry = await screen.findByRole("button", { name: "Retry" });
  up = true;
  await userEvent.setup().click(retry);
  expect(await screen.findByText("Nothing has happened yet")).toBeDefined();
});

test.each(["light", "dark"] as const)("no axe violations in %s", async (scheme) => {
  drawPage(page(), { scheme, routes: { "GET /app/activity": () => FEED } });
  await screen.findByRole("list", { name: "Recent activity" });
  await expectNoAxeViolations();
});
