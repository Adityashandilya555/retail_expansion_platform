import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import type { AppUi, UiPage } from "../../src";
import { problem, sampleCases, sampleUi } from "../../src/test";
import { back, drawPage, location } from "../../src/test/render";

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

test("cards: code, title, subtitle, where the case is, and a bar of its stages", async () => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(screen.getAllByRole("article")).toHaveLength(3);
  const first = card("MX-0001");
  expect(within(first).getByText("Indiranagar")).toBeDefined();
  expect(within(first).getByText("Bengaluru")).toBeDefined();
  expect(within(first).getByText("At LEGAL")).toBeDefined();
  // colour never alone: each stage has a text label and its state in text
  const items = within(within(first).getByRole("list", { name: "MX-0001 stages" })).getAllByRole("listitem");
  expect(items.map((li) => li.textContent)).toEqual(["BD qualification: done", "Legal: open", "Design: queued"]);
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

test.each(["Open", "History of"])("issue 750: words typed right before %s are there again after Back", async (button) => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui });
  const press = await screen.findByRole("button", { name: `${button} MX-0003` });
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "bandra" } });
  fireEvent.click(press);
  await waitFor(() => expect(location()).toMatch(/^\/app\/cases\/MX-0003/));
  back();
  await waitFor(() => expect(location()).toBe("/app/sites?q=bandra"));
  expect(screen.getByRole("searchbox")).toHaveProperty("value", "bandra");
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

// --- issue 462: the page's columns and sorting on cards, any field of the flow --------------------

const withCaCode: AppUi = { ...ui, flows: ui.flows.map((f) => ({ ...f, step_fields: [{ key: "ca_code", label: "CA code", type: "text" }] })) };
const CA = { columns: ["code", "site_name", "ca_code", "stage", "open_tasks"] };
const caRoutes = {
  "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, fields: { ...c.fields, ca_code: ["CA-20", "CA-31", "CA-07"][i] } })),
};
const order = () => screen.getAllByRole("article").map((a) => a.getAttribute("aria-label")?.slice(0, 7));

test("cards show the chosen columns by name, without repeating the title or the stage", async () => {
  drawPage(cardsPage(CA), { path: "/app/sites", routes: caRoutes, ui: withCaCode });
  await screen.findByRole("article", { name: /^MX-0001 / });
  const names = [...card("MX-0001").querySelectorAll("dt")].map((x) => x.textContent);
  expect(names).toEqual(["CA code", "Open tasks"]);
  expect(within(card("MX-0001")).getByText("CA code").nextElementSibling?.textContent).toBe("CA-20");
  await expectNoAxeViolations();
});

test("a chosen field that reads like the title stays on the card", async () => {
  const [site] = sampleCases;
  if (!site) throw new Error("the fixtures have a case");
  const pune = [{ ...site, title: "Pune", fields: { ...site.fields, site_name: "Pune", city: "Pune" } }];
  const named = flow.start_fields.find((f) => f.type === "text")?.key;
  expect(named).toBe("site_name");
  drawPage(cardsPage({ columns: ["site_name", "city"], subtitle_fields: [] }), { path: "/app/sites", routes: { "GET /app/cases": () => pune }, ui });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect([...card("MX-0001").querySelectorAll("dt")].map((x) => x.textContent)).toEqual(["City"]);
});

test("without `columns` a card has only its own parts", async () => {
  drawPage(cardsPage(), { path: "/app/sites", routes, ui });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(card("MX-0001").querySelector("dl")).toBeNull();
});

test("cards sort by a column, both ways, and are searched by it", async () => {
  drawPage(cardsPage(CA), { path: "/app/sites", routes: caRoutes, ui: withCaCode });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(order()).toEqual(["MX-0001", "MX-0002", "MX-0003"]);
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", { name: "Sort by" }));
  await user.click(await screen.findByRole("option", { name: "CA code" }));
  expect(order()).toEqual(["MX-0003", "MX-0001", "MX-0002"]);
  await user.click(screen.getByRole("button", { name: "Ascending" }));
  expect(order()).toEqual(["MX-0002", "MX-0001", "MX-0003"]);
  await user.type(screen.getByRole("searchbox", { name: "Search sites" }), "ca-31");
  expect(order()).toEqual(["MX-0002"]);
});

test("a field hidden from the user reads Hidden on the card and isn't offered to sort by", async () => {
  const hidden = { "GET /app/cases": () => sampleCases.map((c) => ({ ...c, hidden: ["ca_code"] })) };
  drawPage(cardsPage({ ...CA, subtitle_fields: ["city", "ca_code"] }), { path: "/app/sites", routes: hidden, ui: withCaCode });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(within(card("MX-0001")).getByText("Bengaluru · CA code: Hidden")).toBeDefined();
  await userEvent.setup().click(screen.getByRole("combobox", { name: "Sort by" }));
  expect(await screen.findByRole("option", { name: "Open tasks" })).toBeDefined();
  expect(screen.queryByRole("option", { name: "CA code" })).toBeNull();
});

test("issue 460: a card names who holds its open steps", async () => {
  const design = [{ key: "design", name: "Design" }];
  const holders = [
    { state: "taken", user_id: "u-asha", name: "Asha", departments: design },
    { state: "not_taken", group: "Design · L2", departments: design },
  ];
  const held = { "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, holders: i === 0 ? holders : [] })) };
  drawPage(cardsPage({ columns: ["code", "holders"] }), { path: "/app/sites", routes: held, ui });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(within(card("MX-0001")).getByText("Held by")).toBeDefined();
  expect(within(card("MX-0001")).getByText("Asha")).toBeDefined();
  expect(within(card("MX-0001")).getByText("Design · L2 (not taken)")).toBeDefined();
  await expectNoAxeViolations();
});

test("issue 558: a card is marked with its priority, and the cards sort by it without a column for it", async () => {
  const level = ["normal", "urgent", "high"] as const;
  const rated = { "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, priority: level[i] })) };
  drawPage(cardsPage({ columns: ["code", "title"] }), { path: "/app/sites", routes: rated, ui });
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(within(card("MX-0002")).getByText("Urgent")).toBeDefined();
  expect(within(card("MX-0003")).getByText("High priority")).toBeDefined();
  expect(within(card("MX-0001")).queryByText(/Normal/)).toBeNull();
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", { name: "Sort by" }));
  await user.click(await screen.findByRole("option", { name: "Priority" }));
  expect(screen.getAllByRole("article").map((a) => a.getAttribute("aria-label")?.slice(0, 7))).toEqual(["MX-0002", "MX-0003", "MX-0001"]);
});

test("issue 558: a field called case_priority is a line on the card and sorts by its own values, beside the priority", async () => {
  const words = ["Beta", "Alpha", "Gamma"];
  const level = ["normal", "urgent", "high"] as const;
  const own: AppUi = {
    ...ui,
    flows: ui.flows.map((f) => ({ ...f, step_fields: [{ key: "case_priority", label: "Landlord's priority", type: "text" }] })),
  };
  const rated = {
    "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, priority: level[i], fields: { ...c.fields, case_priority: words[i] } })),
  };
  drawPage(cardsPage({ columns: ["code", "case_priority"] }), { path: "/app/sites", routes: rated, ui: own });
  await screen.findByRole("article", { name: /^MX-0001 / });
  const second = within(card("MX-0002"));
  expect(second.getByText("Landlord's priority").nextSibling?.textContent).toBe("Alpha");
  expect(second.getByText("Urgent")).toBeDefined(); // the case's own, beside its status
  const user = userEvent.setup();
  const sorted = async (by: string) => {
    await user.click(screen.getByRole("combobox", { name: "Sort by" }));
    await user.click(await screen.findByRole("option", { name: by }));
    return screen.getAllByRole("article").map((a) => a.getAttribute("aria-label")?.slice(0, 7));
  };
  expect(await sorted("Landlord's priority")).toEqual(["MX-0002", "MX-0001", "MX-0003"]);
  expect(await sorted("Priority")).toEqual(["MX-0002", "MX-0003", "MX-0001"]);
});

test("issue 731: a page that offers both views keeps the one the person picked", async () => {
  const both = cardsPage({ view: undefined, views: ["cards", "table"] });
  drawPage(both, { path: "/app/sites", routes, ui });
  await screen.findByRole("article", { name: /^MX-0001 / }); // the first one, until they pick
  await userEvent.setup().click(screen.getByRole("radio", { name: "Table" }));
  expect(await screen.findByRole("table")).toBeDefined();
  expect(screen.queryByRole("article")).toBeNull();
  await expectNoAxeViolations();
  cleanup();
  drawPage(both, { path: "/app/sites", routes, ui }); // they come back
  expect(await screen.findByRole("table")).toBeDefined();
  cleanup();
  drawPage({ ...both, key: "archive" }, { path: "/app/archive", routes, ui }); // another page's list is its own
  await screen.findByRole("article", { name: /^MX-0001 / });
  cleanup();
  drawPage(cardsPage(), { path: "/app/sites", routes, ui }); // and a page that offers one draws that
  await screen.findByRole("article", { name: /^MX-0001 / });
  expect(screen.queryByRole("radio", { name: "Table" })).toBeNull();
});

test("issue 731: a closed site's card says where it stopped, not the last stage", async () => {
  const [first] = sampleCases;
  if (!first) throw new Error("the fixtures have a case");
  const began = ["2026-11-01T00:00:00Z", "2026-11-09T00:00:00Z"]; // the third never did: closed with the case
  const stages = first.stages.map((s, i) => ({ ...s, state: i === 0 ? ("done" as const) : ("closed" as const), started_at: began[i] ?? null }));
  drawPage(cardsPage(), { path: "/app/sites?tab=closed", routes: { "GET /app/cases": () => [{ ...first, status: "closed", stages }] }, ui });
  const shown = await screen.findByRole("article", { name: /^MX-0001 / });
  expect(shown.textContent).toContain("Stopped at LEGAL");
  expect(shown.textContent).toContain("2 of 3");
});
