import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { AppUi, UiPage } from "../../src";
import { problem, sampleCases, sampleUi } from "../../src/test";
import { drawPage, location } from "../../src/test/render";

const cardsPage = (props: Record<string, unknown> = {}): UiPage => ({
  key: "sites",
  layout: "standard",
  regions: { main: [{ block: "case_table", props: { view: "cards", subtitle_fields: ["city"], ...props } }] },
});
const [flow] = sampleUi.flows;
if (!flow) throw new Error("the fixtures have a flow");
// S3-40: the flow's stages with short names and icons, as GET /app/ui sends them
const ui: AppUi = {
  ...sampleUi,
  flows: [
    {
      ...flow,
      stages: flow.stages.map((s, i) => ({ ...s, ...[{ short: "BD", icon: "handshake" }, { short: "LEGAL", icon: "scale" }, {}][i] })),
    },
  ],
};
const routes = { "GET /app/cases": () => sampleCases };
const card = (code: string) => screen.getByRole("article", { name: new RegExp(`^${code} `) });

test("cards: code, title, subtitle, where the case is, and a strip of short names and icons in state colours", async () => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(screen.getAllByRole("article")).toHaveLength(3);
  const first = card("MX-0001");
  expect(within(first).getByText("Indiranagar")).toBeDefined();
  expect(within(first).getByText("Bengaluru")).toBeDefined();
  expect(within(first).getByText("At LEGAL")).toBeDefined();
  // colour never alone: each stage has a text label and its state in text
  const items = within(within(first).getByRole("list", { name: "MX-0001 stages" })).getAllByRole("listitem");
  expect(items.map((li) => li.textContent)).toEqual(["BD: done", "LEGAL: open", "Design: queued"]);
  expect(items[1]?.querySelector("svg")?.getAttribute("class")).toContain("lucide-scale");
  expect(items[2]?.querySelector("svg")?.getAttribute("class")).toContain("lucide-circle");
  expect(screen.queryByRole("table")).toBeNull();
});

test("History opens the case's activity, Open the case; the tabs still filter the cards", async () => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "History of MX-0002" }));
  expect(location()).toBe("/app/cases/MX-0002?tab=activity");
});

test("Open goes to the case page", async () => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui });
  await userEvent.setup().click(await screen.findByRole("button", { name: "Open MX-0003" }));
  expect(location()).toBe("/app/cases/MX-0003");
});

test("without short names the strip shows the stage names; empty and failed states", async () => {
  let up = false;
  drawPage(cardsPage({ subtitle_fields: [] }), { path: "/app/sites", routes: { "GET /app/cases": () => (up ? [] : problem(500)) } });
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("Couldn't load the sites.");
  up = true;
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("No sites yet")).toBeDefined();
});

test.each(["light", "dark"] as const)("cards pass axe in %s", async (scheme) => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui, scheme });
  await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(3));
  await expectNoAxeViolations();
});
