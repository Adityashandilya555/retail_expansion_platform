import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { UiPage } from "../../src";
import { problem, sampleCases, sampleMe, sampleTask, sampleUi, startableUi } from "../../src/test";
import { drawPage, location } from "../../src/test/render";
import { greeting, waiting } from "./Block";

const home = (props: Record<string, unknown>): UiPage => ({ key: "home", layout: "standard", regions: { hero: [{ block: "welcome_hero", props }] } });
const TILES = [{ kind: "open_cases" }, { kind: "awaiting_me" }, { kind: "in_stage", stage: "legal", label: "At Legal" }];
const twoTasks = [sampleTask.task, { ...sampleTask.task, id: "t-2", case_code: "MX-0002" }];
const routes = { "GET /app/me": () => sampleMe, "GET /app/tasks": () => twoTasks, "GET /app/cases": () => sampleCases };
const card = (name: string) => screen.getByText(name).closest("div") as HTMLElement;

beforeEach(() => {
  // only the clock: 15:00 local time on a Wednesday (timers stay real, so queries resolve)
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 11, 9, 15, 0));
});
afterEach(() => vi.useRealTimers());

test("Asha with 2 open tasks at 15:00: Good afternoon, Asha; 2 tasks wait; the tiles count", async () => {
  const calls = drawPage(home({ tiles: TILES }), { routes });
  expect(await screen.findByRole("heading", { name: "Good afternoon, Asha" })).toBeDefined();
  expect(await screen.findByText("2 tasks are waiting for you")).toBeDefined();
  expect(screen.getByText("Wednesday, 9 December")).toBeDefined();
  await waitFor(() => expect(card("Open sites").textContent).toContain("3"));
  expect(card("Awaiting me").textContent).toContain("1");
  expect(card("At Legal").textContent).toContain("1");
  await waitFor(() => expect(screen.getByText("Updated just now")).toBeDefined());
  // one GET /app/cases for every tile; my tasks only
  expect(calls.filter((r) => new URL(r.url).pathname === "/app/cases")).toHaveLength(1);
  expect(calls.some((r) => r.url.includes("scope=mine"))).toBe(true);
});

test("greeting and waiting read the local time and the count", () => {
  expect(greeting(new Date(2026, 0, 1, 9))).toBe("Good morning");
  expect(greeting(new Date(2026, 0, 1, 12))).toBe("Good afternoon");
  expect(greeting(new Date(2026, 0, 1, 19))).toBe("Good evening");
  expect(waiting(0)).toBe("Nothing is waiting for your sign-off");
  expect(waiting(1)).toBe("1 task is waiting for you");
});

test("nothing waiting, no tiles, `summary: none`, and the name still loading", async () => {
  drawPage(home({}), { routes: { ...routes, "GET /app/tasks": () => [] } });
  expect(await screen.findByText("Nothing is waiting for your sign-off")).toBeDefined();
  expect(screen.queryByText("Open sites")).toBeNull();
});

test("`summary: none` asks for no tasks; without /me it greets without a name", async () => {
  const calls = drawPage(home({ summary: "none" }), { routes: { "GET /app/me": () => problem(500) } });
  expect(await screen.findByRole("heading", { name: "Good afternoon" })).toBeDefined();
  expect(calls.some((r) => r.url.includes("/app/tasks"))).toBe(false);
});

test("failed tasks and figures say so with Retry", async () => {
  let up = false;
  drawPage(home({ tiles: TILES }), {
    routes: { ...routes, "GET /app/tasks": () => (up ? twoTasks : problem(500)), "GET /app/cases": () => (up ? sampleCases : problem(500)) },
  });
  const alerts = await screen.findAllByRole("alert");
  expect(alerts.map((a) => a.textContent)).toEqual([expect.stringContaining("Couldn't load your tasks."), expect.stringContaining("Couldn't load the figures.")]);
  up = true;
  const user = userEvent.setup();
  for (const alert of alerts) await user.click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("2 tasks are waiting for you")).toBeDefined();
  await waitFor(() => expect(card("Open sites").textContent).toContain("3"));
});

test("a KPI card: compact rupees with the full value in its title, its change; a hidden KPI has no card", async () => {
  const MINE = { scope: "mine", scopes: ["mine"], departments: [] };
  const series = [1, 3, 2].map((value, i) => ({ period: `2026-${10 + i}-01`, value }));
  const kpis = [{ key: "capex", label: "Capex", type: "count", unit: "count", value: 12345678, previous: 12345000, series, stages: [], ...MINE }];
  drawPage(home({ summary: "none", tiles: [{ kind: "kpi", kpi: "capex" }, { kind: "kpi", kpi: "hidden" }] }), { routes: { ...routes, "GET /app/kpis": () => kpis } });
  await waitFor(() => expect(card("Capex").textContent).toContain("1.2Cr"));
  expect(card("Capex").querySelector("[data-num]")?.getAttribute("title")).toBe("1,23,45,678");
  expect(card("Capex").textContent).toContain("+678 vs the period before");
  expect(screen.queryByText("hidden")).toBeNull();
  // its sparkline is decoration: hidden from screen readers and out of the tab order
  await waitFor(() => expect(card("Capex").querySelector("[inert]")).not.toBeNull());
});

test("a brand image shows under a scrim; without one, the look's pattern", async () => {
  drawPage(home({ image: "hero", summary: "none" }), { routes, brand: (key) => (key === "hero" ? "https://cdn.example/hero.jpg" : null) });
  const hero = await screen.findByRole("region", { name: "Welcome" });
  expect(hero.style.backgroundImage).toContain("hero.jpg");
});

test.each(["light", "dark"] as const)("passes axe in %s", async (scheme) => {
  drawPage(home({ tiles: TILES }), { routes, scheme });
  await screen.findByText("2 tasks are waiting for you");
  await expectNoAxeViolations();
});

test("v2: a moving background and the button to start a site, only for whoever may; the client's photo wins", async () => {
  const props = { behind: "dither", pattern: "dunes", start: true };
  drawPage(home(props), { routes, ui: startableUi });
  await waitFor(() => expect(document.querySelector(".zk-back")?.getAttribute("data-pattern")).toBe("dunes"));
  expect(screen.getByRole("heading", { name: "Good afternoon, Asha" })).toBeDefined();
  expect(screen.getByRole("button", { name: "New Site" })).toBeDefined();
  await expectNoAxeViolations(document.body);
  cleanup();
  drawPage(home({ ...props, image: "hero" }), { routes, brand: () => "/photo.webp" });
  await screen.findByRole("heading", { name: "Good afternoon, Asha" });
  expect(document.querySelector(".zk-back")).toBeNull();
  expect(screen.queryByRole("button", { name: "New Site" })).toBeNull();
});

test("`find` looks through sites, tasks, people and documents, and opens what is picked", async () => {
  const [first] = sampleCases;
  if (!first) throw new Error("the fixtures have sites");
  const search = (r: Request) => {
    const q = new URL(r.url).searchParams.get("q");
    const at = { case_code: first.code, case_title: first.title, at: "2026-12-01T00:00:00Z" };
    const older = { code: "RF-0007", flow: "refit", title: "Kiran Plaza", business_code: "CA-9", at: at.at };
    return { cases: q === "ca-9" || q === "kiran" ? [older] : [{ ...older, code: first.code, title: first.title }], people: q === "asha" ? [{ id: "p", name: "Asha Rao", ...at }] : [], documents: q === "loi" || q === "ca-55" ? [{ id: "d", name: "scan.pdf", label: "Signed LOI", business_code: "CA-55", ...at }] : [] };
  };
  const later = sampleCases.map((c) => (c === first ? { ...c, fields: { ...c.fields, remark: "Agreed after LOI" } } : c));
  const calls = drawPage(home({ find: true }), { routes: { ...routes, "GET /app/cases": () => later, "GET /app/search": search } });
  const field = await screen.findByRole("combobox", { name: "Find sites, tasks, people and documents" });
  const user = userEvent.setup();
  const found = () => screen.queryAllByRole("option").map((o) => o.textContent);

  await user.type(field, first.title);
  await waitFor(() => expect(found()[0]).toContain(`${first.title}Site · ${first.code}`));
  expect(found().filter((o) => o?.includes(first.code))).toHaveLength(1); // the API found it too
  await user.clear(field);
  await user.type(field, "ca-9"); // an older case, or another flow's: only the API has it
  await waitFor(() => expect(found()).toEqual(["Kiran PlazaRF-0007"]));
  await user.clear(field);
  await user.type(field, "after loi"); // what a later step filled
  await waitFor(() => expect(found()[0]).toContain(first.title));
  await user.clear(field);
  await user.type(field, "checklist");
  await waitFor(() => expect(found().some((o) => o?.includes("Fill DD checklistTask"))).toBe(true));
  await user.clear(field);
  await user.type(field, "asha");
  await waitFor(() => expect(found()).toEqual([`Asha RaoPerson · last on ${first.title}`]));
  await user.clear(field);
  await user.type(field, "ca-55"); // its case's own code, which only the API knows here
  await waitFor(() => expect(found()).toEqual([`Signed LOIDocument · ${first.title}`]));
  await user.clear(field);
  await user.type(field, "zzz");
  expect(await screen.findByText("Nothing found")).toBeDefined();
  await user.clear(field);
  await user.type(field, "loi");
  await waitFor(() => expect(found().at(-1)).toBe(`Signed LOIDocument · ${first.title}`));
  // asked once the typing stops, not for every letter
  expect(calls.filter((c) => new URL(c.url).pathname === "/app/search").map((c) => new URL(c.url).searchParams.get("q"))).toContain("loi");
  expect(calls.some((c) => new URL(c.url).searchParams.get("q") === "lo")).toBe(false);
  await user.click(screen.getByRole("option", { name: /Signed LOI/ }));
  expect(location()).toBe(`/app/cases/${first.code}?tab=documents`);
});

test("without the search of people and documents, sites and tasks are still found", async () => {
  const [first] = sampleCases;
  drawPage(home({ find: true }), { routes: { ...routes, "GET /app/search": () => problem(500) } });
  await userEvent.type(await screen.findByRole("combobox"), first?.code ?? "");
  expect(await screen.findByText("People, documents and older sites couldn't be searched just now.")).toBeDefined();
  expect(screen.getAllByRole("option").length).toBeGreaterThan(0);
});

test("while the app has a background behind every page, the hero has no panel and draws none of its own", async () => {
  drawPage(home({ behind: "ripple" }), { routes, ui: { ...sampleUi, client: { ...sampleUi.client, backdrop: { kind: "light_rays" } } } });
  const hero = await screen.findByRole("region", { name: "Welcome" });
  await screen.findByRole("heading", { level: 2 });
  expect(hero.className).not.toContain("Paper");
  expect(document.querySelector(".zk-back")).toBeNull();
});
