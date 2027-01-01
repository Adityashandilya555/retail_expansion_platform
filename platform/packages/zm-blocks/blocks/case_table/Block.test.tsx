import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import type { AppUi, UiPage } from "../../src";
import { legalIn5Days, problem, sampleCases, sampleUi, startableUi } from "../../src/test";
import { daysSince } from "../../src/cases";
import { back, drawPage, location } from "../../src/test/render";

const sitesPage = (props: Record<string, unknown>): UiPage => ({
  key: "sites",
  layout: "standard",
  regions: { main: [{ block: "case_table", props }] },
});
const SITES = { flow: "store_launch", columns: ["code", "site_name", "city", "stage", "status"] };
const routes = { "GET /app/cases": () => sampleCases };

const cells = (table: HTMLElement) =>
  [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
const codes = (table: HTMLElement) => cells(table).map((row) => row[0]);
const headers = (table: HTMLElement) => within(table).getAllByRole("columnheader").map((h) => h.textContent);

afterEach(() => vi.restoreAllMocks());

test("Sites lists the 3 demo sites: code, site name, city, current stage and status", async () => {
  const calls = drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(headers(table)).toEqual(["Code", "Site name", "City", "Stage", "Status"]);
  // the stage cell is the current stage's name, then a mini tracker (its labels are for screen readers)
  expect(cells(table)).toEqual([
    ["MX-0001", "Indiranagar", "Bengaluru", expect.stringMatching(/^Legal/), "Open"],
    ["MX-0002", "Koramangala", "Bengaluru", expect.stringMatching(/^BD qualification/), "Open"],
    ["MX-0003", "Bandra West", "Mumbai", expect.stringMatching(/^Design/), "Open"],
  ]);
  expect(new URL(calls[0]?.url ?? "").search).toBe("?flow=store_launch");
});

test("filtering by stage updates the URL and the rows", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  const user = userEvent.setup();
  await user.click(screen.getByRole("checkbox", { name: "Legal (1)" }));
  expect(location()).toBe("/app/sites?stage=legal");
  expect(codes(table)).toEqual(["MX-0001"]);
  await user.click(screen.getByRole("checkbox", { name: "Design (1)" }));
  expect(location()).toBe("/app/sites?stage=legal&stage=design");
  expect(codes(table)).toEqual(["MX-0001", "MX-0003"]);
});

test("a stage filter in the URL applies on arrival; search narrows by code or name", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites?stage=bd_qualification&stage=design", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Koramangala");
  expect(codes(table)).toEqual(["MX-0002", "MX-0003"]);
  await userEvent.setup().type(screen.getByRole("searchbox", { name: "Search sites" }), "bandra");
  expect(codes(table)).toEqual(["MX-0003"]);
});

test("a row opens the case page", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await userEvent.setup().click(await within(table).findByText("Bandra West"));
  expect(location()).toBe("/app/cases/MX-0003");
});

test("issue 750: the words of the search box are there again after Back from a site opened at once", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Bandra West");
  const box = () => screen.getByRole("searchbox", { name: "Search sites" });
  fireEvent.change(box(), { target: { value: "bandra" } });
  fireEvent.click(within(table).getByText("Bandra West"));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0003"));
  back();
  await waitFor(() => expect(location()).toBe("/app/sites?q=bandra"));
  expect(codes(await screen.findByRole("table", { name: "Sites" }))).toEqual(["MX-0003"]);
  await userEvent.clear(box());
  await waitFor(() => expect(location()).toBe("/app/sites"));
});

test("on a department page `stages` keeps the cases in those stages; defaults fill flow and columns", async () => {
  drawPage(sitesPage({ stages: ["legal"] }), { path: "/app/legal", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(headers(table)).toEqual(["Code", "Site", "Stage", "Status", "Open tasks"]);
  expect(codes(table)).toEqual(["MX-0001"]);
  expect(screen.queryByRole("checkbox")).toBeNull(); // one stage: nothing to filter
});

test("days in stage, my tasks and a closed case", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-25T09:00:00Z"), toFake: ["Date"] });
  const [first, , third] = sampleCases;
  if (!first || !third) throw new Error("the fixtures have three sites");
  drawPage(sitesPage({ columns: ["code", "age", "my_tasks", "status"] }), {
    routes: { "GET /app/cases": () => [first, { ...third, status: "closed" }] },
  });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(headers(table)).toEqual(["Code", "Days in stage", "My tasks", "Status"]);
  expect(cells(table)).toEqual([["MX-0001", "5", "1", "Open"]]); // the Active tab
  await userEvent.setup().click(screen.getByRole("tab", { name: "Closed 1" }));
  expect(cells(table)).toEqual([["MX-0003", "5", "0", "Closed"]]);
  vi.useRealTimers();
});

const lateRoutes = { "GET /app/cases": () => legalIn5Days(sampleCases) };

test("a target of 5 days on Legal: a case 6 days in Legal shows an overdue pill", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-26T09:00:01Z"), toFake: ["Date"] }); // 6 days after the fixtures' stage start
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: lateRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(cells(table).map((row) => row[4])).toEqual(["Overdue in Legal", "Open", "Open"]); // MX-0001 only: Design has no target
  vi.useRealTimers();
});

test("five days in Legal is not overdue", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-25T09:00:00Z"), toFake: ["Date"] });
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: lateRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(within(table).queryByText(/Overdue/)).toBeNull();
  vi.useRealTimers();
});

test("issue 555: the days a site was archived while it ran are not in its days in stage, nor overdue", async () => {
  vi.useFakeTimers({ now: new Date("2026-11-01T09:00:00Z"), toFake: ["Date"] }); // 12 days in Legal, 10 of them away
  const away = sampleCases.map((c) => ({ ...c, stages: c.stages.map((s) => (s.state === "open" ? { ...s, paused_seconds: 10 * 86_400 } : s)) }));
  drawPage(sitesPage({ columns: ["code", "age", "status"], stages: ["legal"] }), { routes: { "GET /app/cases": () => legalIn5Days(away) } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(cells(table)).toEqual([["MX-0001", "2+ 10 paused", "Open"]]);
  vi.useRealTimers();
});

test("parallel stages: a late second open stage is overdue, named in the pill, and Days in stage counts it", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-26T09:00:01Z"), toFake: ["Date"] });
  const [first] = sampleCases;
  if (!first) throw new Error("the fixtures have three sites");
  // BD qualification reopened a day ago, while Legal (target 5 days) has run for 6 days alongside it
  const parallel = {
    ...first,
    stages: first.stages.map((s) =>
      s.key === "bd_qualification" ? { ...s, state: "open" as const, started_at: "2026-10-25T09:00:00Z", ended_at: null } : s,
    ),
  };
  drawPage(sitesPage({ columns: ["code", "stage", "age", "status"] }), { routes: { "GET /app/cases": () => legalIn5Days([parallel]) } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(cells(table)).toEqual([["MX-0001", expect.stringMatching(/^BD qualification/), "6", "Overdue in Legal"]]);
  vi.useRealTimers();
});

test("issue 521: a stage's time on hold is no day in it, and shows beside them", async () => {
  vi.useFakeTimers({ now: new Date("2026-10-26T09:00:01Z"), toFake: ["Date"] });
  const [first] = sampleCases;
  if (!first) throw new Error("the fixtures have three sites");
  // Legal (target 5 days) has run for 6 days, 4 of them on hold
  const held = { ...first, stages: first.stages.map((s) => (s.state === "open" ? { ...s, paused_seconds: 4 * 86_400 } : s)) };
  drawPage(sitesPage({ columns: ["code", "age", "status"] }), { routes: { "GET /app/cases": () => legalIn5Days([held]) } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(cells(table)).toEqual([["MX-0001", "2+ 4 paused", "Open"]]);
  vi.useRealTimers();
});

test("daysSince reads the API's ISO times (`Z` or `+00:00`), as every browser parses them", () => {
  vi.useFakeTimers({ now: new Date("2026-10-25T09:00:00Z"), toFake: ["Date"] });
  expect(daysSince("2026-10-18T09:00:00Z")).toBe(7);
  expect(daysSince("2026-10-18T09:00:00.000+00:00")).toBe(7);
  expect(daysSince("2026-10-18T14:30:00+05:30")).toBe(7);
  vi.useRealTimers();
});

test("New Site shows when the flow has a start form, with the props of a release published before it (S3-02)", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes, ui: startableUi });
  expect(await screen.findByRole("button", { name: "New Site" })).toBeDefined();
  cleanup();
  // a department page's table: no `flow` prop, the release's flow
  drawPage(sitesPage({ stages: ["legal"] }), { path: "/app/legal", routes, ui: startableUi });
  expect(await screen.findByRole("button", { name: "New Site" })).toBeDefined();
});

test("no start form (the user may not start a site): no New Site", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  await within(await screen.findByRole("table", { name: "Sites" })).findByText("Indiranagar");
  expect(screen.queryByRole("button", { name: /^New/ })).toBeNull();
});

test("no cases says so; an error shows Retry, and Retry loads them", async () => {
  let up = false;
  drawPage(sitesPage(SITES), { routes: { "GET /app/cases": () => (up ? [] : problem(500)) } });
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("Couldn't load the sites.");
  up = true;
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("No sites yet")).toBeDefined();
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes, scheme });
  await within(await screen.findByRole("table", { name: "Sites" })).findByText("Indiranagar");
  await expectNoAxeViolations();
});

const withStatuses: AppUi = {
  ...sampleUi,
  flows: sampleUi.flows.map((f) => ({
    ...f,
    statuses: [
      { key: "vendor_changes", label: "Vendor requested changes" },
      { key: "signed", label: "Signed" },
    ],
  })),
};

test("S3-33: the status filter asks the API for that status, options from the flow's statuses", async () => {
  const labelled = sampleCases.map((c) => ({ ...c, status_key: "vendor_changes", status_label: "Vendor requested changes" }));
  const calls = drawPage(sitesPage({ ...SITES, columns: ["code", "status_label"] }), {
    path: "/app/sites",
    ui: withStatuses,
    routes: {
      "GET /app/cases": (req) => (new URL(req.url).searchParams.get("status_key") === "vendor_changes" ? [labelled[0]] : labelled),
    },
  });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0003");
  expect(headers(table)).toEqual(["Code", "Business status"]);
  expect(new URL(calls[0]?.url ?? "").searchParams.has("status_key")).toBe(false);
  await userEvent.setup().click(screen.getAllByLabelText("Filter by business status")[0] as HTMLElement);
  await userEvent.setup().click(await screen.findByRole("option", { name: "Vendor requested changes" }));
  expect(location()).toBe("/app/sites?status=vendor_changes");
  await vi.waitFor(() => expect(codes(table)).toEqual(["MX-0001"]));
  expect(new URL(calls.at(-1)?.url ?? "").searchParams.get("status_key")).toBe("vendor_changes");
});

const several = sampleCases.map((c, i) => ({
  ...c,
  status_key: "token",
  status_label: "Token paid",
  statuses:
    i === 0
      ? [
          { department: "design", name: "Design", key: "drawings", label: "Drawings" },
          { department: "finance", name: "Finance", key: "token", label: "Token paid" },
        ]
      : [],
}));

test.each([
  // the flow's status_from, the block's status_of, the header, the first case's cell, whose status the filter asks for
  ["per_department", undefined, "Business status", "Design: DrawingsFinance: Token paid", "*"],
  ["highest_rank", undefined, "Business status", "Token paid", null],
  ["highest_rank", "design", "Design status", "Drawings", "design"],
] as const)("issue 465: %s with status_of %s", async (status_from, status_of, header, cell, asked) => {
  const ui: AppUi = { ...withStatuses, flows: withStatuses.flows.map((f) => ({ ...f, status_from })) };
  const calls = drawPage(sitesPage({ ...SITES, columns: ["code", "status_label"], ...(status_of && { status_of }) }), {
    path: "/app/sites?status=signed",
    ui,
    routes: { "GET /app/cases": () => several },
  });
  const table = await screen.findByRole("table", { name: "Sites" });
  const row = (await within(table).findByText("MX-0001")).closest("tr") as HTMLElement;
  expect(headers(table)).toEqual(["Code", header]);
  expect(within(row).getAllByRole("cell")[1]?.textContent).toBe(cell);
  expect(new URL(calls[0]?.url ?? "").searchParams.get("status_of")).toBe(asked);
});

test("S3-33: no Business status filter while the flow has no statuses", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(screen.queryAllByLabelText("Filter by business status")).toEqual([]);
});

// --- S3-36: status tabs with counts, and a stage filter that scales ---------------------------------

type Row = (typeof sampleCases)[number];
type State = Row["stages"][number]["state"];
const [MX1, MX2, MX3] = sampleCases as [Row, Row, Row];
/** `c` with its stages in these states (queued after them) and this case status. */
const as = (c: Row, status: Row["status"], ...states: State[]): Row => ({
  ...c,
  status,
  stages: c.stages.map((s, i) => ({ ...s, state: states[i] ?? "queued" })),
});
const finished = { ...as(MX3, "completed", "done", "done", "done"), code: "MX-0004", title: "Whitefield" };
// Design was skipped: the case counts where it last ran, not at the skipped stage
const skippedDesign = { ...as(MX3, "completed", "done", "done", "skipped"), code: "MX-0005", title: "Jayanagar" };
const closedAtLegal = { ...as(MX1, "closed", "done", "closed"), code: "MX-0006", title: "Malleshwaram" };
const mixed = [...sampleCases, finished, skippedDesign, closedAtLegal];
// each tab's name is its own text, label and count ("Active 3"): what it shows is what it's called
const tabs = () => screen.getAllByRole("tab").map((t) => [t.textContent?.replace(/\s+/g, " ").trim(), t.getAttribute("aria-selected")]);

test("S3-36: default tabs Active, Completed, Rejected and Closed carry their counts; Active is picked", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: { "GET /app/cases": () => mixed } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(tabs()).toEqual([
    ["Active 3", "true"],
    ["Completed 2", "false"],
    ["Rejected 0", "false"],
    ["Closed 1", "false"],
  ]);
  expect(codes(table)).toEqual(["MX-0001", "MX-0002", "MX-0003"]);
  // a flow of 5 stages or fewer keeps chips, now with the picked tab's counts
  expect(screen.getAllByRole("checkbox")).toHaveLength(3);
  expect(screen.getByRole("checkbox", { name: "BD qualification (1)" })).toBeDefined();
  expect(screen.getByRole("checkbox", { name: "Legal (1)" })).toBeDefined();
  expect(screen.getByRole("checkbox", { name: "Design (1)" })).toBeDefined();
  expect(screen.queryAllByLabelText("Stage")).toEqual([]);
});

test("S3-36: a tab and its stages round-trip through the URL", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: { "GET /app/cases": () => mixed } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  const user = userEvent.setup();
  await user.click(screen.getByRole("tab", { name: "Completed 2" }));
  expect(location()).toBe("/app/sites?tab=done");
  expect(codes(table)).toEqual(["MX-0004", "MX-0005"]);
  // the skipped Design isn't where MX-0005 is: it last ran at Legal
  expect(screen.getByRole("checkbox", { name: "Legal (1)" })).toBeDefined();
  expect(screen.getByRole("checkbox", { name: "Design (1)" })).toBeDefined();
  expect(screen.getByRole("checkbox", { name: "BD qualification (0)" })).toBeDefined();
  await user.click(screen.getByRole("checkbox", { name: "Legal (1)" }));
  expect(location()).toBe("/app/sites?tab=done&stage=legal");
  expect(codes(table)).toEqual(["MX-0005"]);
  // the first tab needs no `tab`, and a new tab starts with every stage
  await user.click(screen.getByRole("tab", { name: "Active 3" }));
  expect(location()).toBe("/app/sites");
  expect(codes(table)).toEqual(["MX-0001", "MX-0002", "MX-0003"]);
  cleanup();

  // the shared link opens the same view
  drawPage(sitesPage(SITES), { path: "/app/sites?tab=done&stage=legal", routes: { "GET /app/cases": () => mixed } });
  const shared = await screen.findByRole("table", { name: "Sites" });
  await within(shared).findByText("MX-0005");
  expect(codes(shared)).toEqual(["MX-0005"]);
  expect(screen.getByRole("tab", { name: "Completed 2" }).getAttribute("aria-selected")).toBe("true");
  expect((screen.getByRole("checkbox", { name: "Legal (1)" }) as HTMLInputElement).checked).toBe(true);
});

test("S3-36: an in_stage tab counts the cases open in its stage; a closed tab with a stage counts closed cases closed there", async () => {
  // `on_reject: end_stage`: Legal ended rejected and the case goes on, open in Design
  const rejectedLegal = { ...as(MX2, "open", "done", "rejected", "open"), code: "MX-0007", title: "HSR Layout" };
  // Legal ended rejected, then the case was closed in Design: closed, but not in Legal
  const closedAtDesign = { ...as(MX2, "closed", "done", "rejected", "closed"), code: "MX-0008", title: "Hebbal" };
  const page = sitesPage({
    ...SITES,
    tabs: [
      { kind: "in_stage", stage: "design", label: "Launching" },
      { kind: "closed", stage: "legal", label: "Stopped at Legal" },
    ],
  });
  drawPage(page, { path: "/app/sites", routes: { "GET /app/cases": () => [...mixed, rejectedLegal, closedAtDesign] } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0003");
  expect(tabs()).toEqual([
    ["Launching 2", "true"],
    ["Stopped at Legal 1", "false"],
  ]);
  expect(codes(table)).toEqual(["MX-0003", "MX-0007"]);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Stopped at Legal 1" }));
  expect(location()).toBe("/app/sites?tab=closed.legal");
  expect(codes(table)).toEqual(["MX-0006"]);
});

test("issue 552: a rejected case has its own tab and status; a page without that tab keeps it under Closed", async () => {
  const rejectedAtLegal = { ...as(MX1, "rejected", "done", "rejected", "closed"), code: "MX-0010", title: "Hennur" };
  const rows = [...mixed, rejectedAtLegal];
  drawPage(sitesPage(SITES), { path: "/app/sites?tab=rejected", routes: { "GET /app/cases": () => rows } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0010");
  expect(codes(table)).toEqual(["MX-0010"]);
  expect(cells(table)[0]?.at(-1)).toBe("Rejected");
  expect(cells(table)[0]?.at(3)).toMatch(/^Legal/); // the stage that rejected it, not Design, which closed with it
  expect(screen.getByRole("tab", { name: "Closed 1" })).toBeDefined();
  cleanup();

  // Design ended rejected earlier, alone (`end_stage`); Legal then rejected the case
  const ended = ["2026-12-01T09:00:00Z", "2026-12-05T09:00:00Z", "2026-12-03T09:00:00Z"];
  const both = as(MX1, "rejected", "done", "rejected", "rejected");
  const beside = { ...both, stages: both.stages.map((s, i) => ({ ...s, ended_at: ended[i] ?? null })) };
  drawPage(sitesPage(SITES), { path: "/app/sites?tab=rejected", routes: { "GET /app/cases": () => [beside] } });
  const two = await screen.findByRole("table", { name: "Sites" });
  await within(two).findByText("Indiranagar");
  expect(cells(two)[0]?.at(3)).toMatch(/^Legal/);
  cleanup();

  const tabsBefore = [{ kind: "open_cases" }, { kind: "closed" }];
  drawPage(sitesPage({ ...SITES, tabs: tabsBefore }), { path: "/app/sites?tab=closed", routes: { "GET /app/cases": () => rows } });
  const old = await screen.findByRole("table", { name: "Sites" });
  await within(old).findByText("MX-0010");
  expect(codes(old)).toEqual(["MX-0006", "MX-0010"]);
});

test("issue 709: a closing case is under the tab of how it ends; withdrawn ones have a tab where people may withdraw, else Closed's", async () => {
  const closing = (code: string, closing_to: "rejected" | "closed" | "withdrawn") => ({ ...as(MX1, "closing", "done", "closed"), code, title: code, closing_to });
  const rows = [...sampleCases, closing("MX-0011", "rejected"), closing("MX-0012", "closed"), closing("MX-0013", "withdrawn"), { ...as(MX1, "withdrawn", "done", "closed"), code: "MX-0014", title: "MX-0014" }];
  const page = sitesPage({ ...SITES, tabs: [{ kind: "open_cases" }, { kind: "rejected" }, { kind: "closed" }] }); // from before the tab
  const ui = { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, withdraw: true })) };
  drawPage(page, { ui, path: "/app/sites?tab=withdrawn", routes: { "GET /app/cases": () => rows } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0014");
  expect(codes(table)).toEqual(["MX-0013", "MX-0014"]);
  expect(cells(table).map((row) => row.at(-1))).toEqual(["Closing (cleanup)", "Withdrawn"]);
  expect(tabs().map(([name]) => name)).toEqual(["Active 3", "Rejected 1", "Closed 1", "Withdrawn 2"]);
  cleanup();

  drawPage(page, { path: "/app/sites?tab=closed", routes: { "GET /app/cases": () => rows } });
  const old = await screen.findByRole("table", { name: "Sites" });
  await within(old).findByText("MX-0012");
  expect(codes(old)).toEqual(["MX-0012", "MX-0013", "MX-0014"]);
  expect(screen.queryByRole("tab", { name: /Withdrawn/ })).toBeNull();
});

test("S3-36: a case open in two parallel stages counts and filters under both chips", async () => {
  const parallel = { ...as(MX1, "open", "done", "open", "open"), code: "MX-0009", title: "Yelahanka" };
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: { "GET /app/cases": () => [...sampleCases, parallel] } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0009");
  expect(screen.getByRole("tab", { name: "Active 4" })).toBeDefined();
  // stage counts add up past the tab's: MX-0009 is in Legal and in Design
  expect(screen.getAllByRole("checkbox")).toHaveLength(3);
  expect(screen.getByRole("checkbox", { name: "BD qualification (1)" })).toBeDefined();
  const user = userEvent.setup();
  await user.click(screen.getByRole("checkbox", { name: "Design (2)" }));
  expect(codes(table)).toEqual(["MX-0003", "MX-0009"]);
  await user.click(screen.getByRole("checkbox", { name: "Design (2)" }));
  await user.click(screen.getByRole("checkbox", { name: "Legal (2)" }));
  expect(location()).toBe("/app/sites?stage=legal");
  expect(codes(table)).toEqual(["MX-0001", "MX-0009"]);
});

test("S3-36: a picked kpi_strip tile takes over from the tabs; a tab takes back over", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites?kpi=done", routes: { "GET /app/cases": () => mixed } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0004");
  expect(codes(table)).toEqual(["MX-0004", "MX-0005"]);
  expect(tabs().map(([, on]) => on)).toEqual(["false", "false", "false", "false"]);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Closed 1" }));
  expect(location()).toBe("/app/sites?tab=closed");
  expect(codes(table)).toEqual(["MX-0006"]);
});

// 14 stages, 30 open cases in 6 of them
const LONG = Array.from({ length: 14 }, (_, i) => ({ key: `s${i + 1}`, name: `Stage ${i + 1}`, department: "bd", after: i ? [`s${i}`] : [] }));
const longUi: AppUi = { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, stages: LONG })) };
const HELD: [number, number][] = [
  [2, 4],
  [3, 6],
  [5, 5],
  [8, 5],
  [10, 5],
  [13, 5],
];
const longCases: Row[] = HELD.flatMap(([at, n]) =>
  Array.from({ length: n }, (_, j) => ({
    ...MX1,
    code: `MX-${at}-${j}`,
    title: `Site ${at}.${j}`,
    stages: LONG.map((s, i) => ({ ...s, state: (i + 1 < at ? "done" : i + 1 === at ? "open" : "queued") as State, started_at: null, ended_at: null, paused_seconds: 0 })),
  })),
);

test("S3-36: 14 stages and 30 cases in 6: tabs Active 30, the others 0, and a Stage dropdown of those 6, no chips", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: { "GET /app/cases": () => longCases }, ui: longUi });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-2-0");
  expect(tabs()).toEqual([
    ["Active 30", "true"],
    ["Completed 0", "false"],
    ["Rejected 0", "false"],
    ["Closed 0", "false"],
  ]);
  expect(screen.queryAllByRole("checkbox")).toEqual([]);
  const user = userEvent.setup();
  await user.click(screen.getAllByLabelText("Stage")[0] as HTMLElement);
  const options = await screen.findAllByRole("option");
  expect(options.map((o) => o.textContent)).toEqual(["Stage 2 (4)", "Stage 3 (6)", "Stage 5 (5)", "Stage 8 (5)", "Stage 10 (5)", "Stage 13 (5)"]);
  await user.click(screen.getByRole("option", { name: "Stage 3 (6)" }));
  expect(location()).toBe("/app/sites?stage=s3");
  expect(codes(table)).toHaveLength(6);
});

test.each(["table", "cards"])("issue 716: a site open in two departments is on both their lists, each naming its own stage (%s)", async (view) => {
  vi.useFakeTimers({ now: new Date("2026-10-26T09:00:01Z"), toFake: ["Date"] });
  const both = { ...as(MX1, "open", "done", "open", "open"), code: "MX-0009", title: "Yelahanka" };
  // Legal has run for 3 days, Design for 1
  both.stages = both.stages.map((s) => ({ ...s, due_at: null, started_at: s.key === "legal" ? "2026-10-23T09:00:00Z" : "2026-10-25T09:00:00Z" }));
  const ended = { ...as(MX1, "rejected", "done", "rejected", "queued"), code: "MX-0010", title: "Hebbal" };
  for (const [stage, name, days, codesThere] of [
    ["legal", "Legal", "3", ["MX-0009", "MX-0010"]],
    ["design", "Design", "1", ["MX-0009"]],
  ] as const) {
    const tabs = [{ kind: "open_cases" }, { kind: "rejected" }];
    drawPage(sitesPage({ columns: ["code", "stage", "age"], stages: [stage], tabs, view }), { routes: { "GET /app/cases": () => [both, ended] } });
    expect(await screen.findByRole("tab", { name: "Active 1" })).toBeDefined();
    expect(screen.getByRole("tab", { name: `Rejected ${codesThere.length - 1}` })).toBeDefined(); // over: only where it was
    if (view === "table") {
      const table = await screen.findByRole("table", { name: "Sites" });
      expect(cells(table)).toEqual([["MX-0009", expect.stringMatching(new RegExp(`^${name}`)), days]]);
    } else expect(await screen.findByText(`At ${name}`)).toBeDefined();
    cleanup();
  }
  vi.useRealTimers();
});

test("S3-36: the Stage dropdown lists a parallel stage held only by cases open in an earlier one too, and is searchable", async () => {
  // MX-P is open in Stage 2 and, in a parallel lane, Stage 7: no other case is in Stage 7
  const parallel: Row = {
    ...MX1,
    code: "MX-P",
    title: "Parallel",
    stages: LONG.map((s, i) => ({ ...s, state: (i === 0 ? "done" : i === 1 || i === 6 ? "open" : "queued") as State, started_at: null, ended_at: null, paused_seconds: 0 })),
  };
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: { "GET /app/cases": () => [...longCases, parallel] }, ui: longUi });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-P");
  const user = userEvent.setup();
  const input = screen.getAllByLabelText("Stage")[0] as HTMLElement;
  await user.click(input);
  const options = await screen.findAllByRole("option");
  expect(options.map((o) => o.textContent)).toEqual([
    "Stage 2 (5)",
    "Stage 3 (6)",
    "Stage 5 (5)",
    "Stage 7 (1)",
    "Stage 8 (5)",
    "Stage 10 (5)",
    "Stage 13 (5)",
  ]);
  // searchable: typing narrows the options
  await user.type(input, "Stage 7");
  expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual(["Stage 7 (1)"]);
  await user.click(screen.getByRole("option", { name: "Stage 7 (1)" }));
  expect(location()).toBe("/app/sites?stage=s7");
  expect(codes(table)).toEqual(["MX-P"]);
});

test("S3-55: a percent column sorts by number and a date range by its start, not by the text shown", async () => {
  const [flow] = sampleUi.flows;
  if (!flow) throw new Error("no sample flow");
  const ui = { ...sampleUi, flows: [{ ...flow, start_fields: [...flow.start_fields, { key: "esc", label: "Escalation", type: "percent" }, { key: "lock", label: "Lock-in", type: "date_range" }] }] };
  const values = [
    { esc: 12, lock: { from: "2030-04-01", to: "2031-03-31" } },
    { esc: 5, lock: { from: "2027-01-03", to: "2028-01-02" } },
    {},
  ];
  const cases = sampleCases.map((c, i) => ({ ...c, fields: { ...c.fields, ...values[i] } }));
  drawPage(sitesPage({ flow: "store_launch", columns: ["code", "esc", "lock"] }), { path: "/app/sites", routes: { "GET /app/cases": () => cases }, ui });
  const table = await screen.findByRole("table", { name: "Sites" });
  const user = userEvent.setup();
  await user.click(within(table).getByRole("button", { name: /Escalation/ }));
  expect(codes(table)).toEqual(["MX-0003", "MX-0002", "MX-0001"]); // none, 5 %, 12 %
  await user.click(within(table).getByRole("button", { name: /Lock-in/ }));
  expect(codes(table)).toEqual(["MX-0003", "MX-0002", "MX-0001"]); // none, 3 Jan 2027, 1 Apr 2030
});

test("filters (v4, issue 256): a City dropdown of the cities its sites hold; picking one keeps it in the URL and lists only its sites", async () => {
  drawPage(sitesPage({ ...SITES, filters: ["city", "not_a_start_field"] }), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  const user = userEvent.setup();
  await user.click(screen.getByPlaceholderText("Any city"));
  expect((await screen.findAllByRole("option")).map((o) => o.textContent)).toEqual(["Bengaluru", "Mumbai"]);
  await user.click(screen.getByRole("option", { name: "Mumbai" }));
  expect(location()).toBe("/app/sites?f_city=Mumbai");
  expect(codes(table)).toEqual(["MX-0003"]);
  expect(screen.queryByPlaceholderText("Any not_a_start_field")).toBeNull();
  await expectNoAxeViolations();
});

test("a filter in the URL applies on arrival, with the stage filter", async () => {
  drawPage(sitesPage({ ...SITES, filters: ["city"] }), { path: "/app/sites?f_city=Bengaluru&stage=legal", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(codes(table)).toEqual(["MX-0001"]);
});

test("without filters there is no field dropdown (v1 to v3 pages draw as before)", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  await within(await screen.findByRole("table", { name: "Sites" })).findByText("Indiranagar");
  expect(screen.queryByPlaceholderText("Any city")).toBeNull();
});

// --- any field of the flow (issue 462): the CA code Finance fills in a later step ---------------

const withCaCode = (): AppUi => ({
  ...sampleUi,
  flows: sampleUi.flows.map((f) => ({
    ...f,
    step_fields: [
      { key: "ca_code", label: "CA code", type: "text" },
      { key: "ca_amount", label: "CA amount", type: "currency" },
    ],
  })),
});
const CA = { ...SITES, columns: ["code", "ca_code", "ca_amount"], filters: ["ca_code"] };
const filled = [
  { ca_code: "CA-20", ca_amount: 120000 },
  {},
  { ca_code: "CA-07", ca_amount: 90000 },
];
const caRoutes = { "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, fields: { ...c.fields, ...filled[i] } })) };
/** What the API answers someone below the level that may see the CA code: no value, only that it is hidden. */
const hiddenRoutes = { "GET /app/cases": () => sampleCases.map((c) => ({ ...c, hidden: ["ca_code"] })) };

test("issue 462: a later step's field is a column with its label, sorts by its value and is searched", async () => {
  drawPage(sitesPage(CA), { path: "/app/sites", routes: caRoutes, ui: withCaCode() });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("CA-20");
  expect(headers(table)).toEqual(["Code", "CA code", "CA amount"]);
  expect(cells(table)[1]).toEqual(["MX-0002", "—", "—"]); // Finance hasn't filled it yet
  const user = userEvent.setup();
  await user.click(within(table).getByRole("button", { name: "CA amount" }));
  expect(codes(table)).toEqual(["MX-0002", "MX-0003", "MX-0001"]); // by number: none, 90,000, 1,20,000
  const search = screen.getByRole("searchbox", { name: "Search sites" });
  await user.type(search, "ca-07");
  expect(codes(table)).toEqual(["MX-0003"]);
  await user.clear(search);
  await user.type(search, "120000"); // as typed, though it reads 1,20,000
  expect(codes(table)).toEqual(["MX-0001"]);
  await user.clear(search);
  await user.type(search, "—"); // an empty value matches nothing
  expect(table.textContent).toContain("No sites here");
});

test("issue 462: the search doesn't look in a field the page doesn't show", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: caRoutes, ui: withCaCode() });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  await userEvent.setup().type(screen.getByRole("searchbox", { name: "Search sites" }), "ca-07");
  expect(table.textContent).toContain("No sites here");
});

test("issue 462: a unique field is searched though the page doesn't show it, by the text people read", async () => {
  const unique_fields = [
    { key: "ca_code", label: "CA code", type: "text" },
    { key: "vendor", label: "Vendor", type: "select", options: [{ id: "v9", label: "Acme Power" }] },
  ];
  const ui = { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, unique_fields })) };
  const rows = sampleCases.map((c, i) => ({ ...c, fields: { ...c.fields, ...filled[i], ...(i === 1 && { vendor: "v9" }) } }));
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: { "GET /app/cases": () => rows }, ui });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(headers(table)).toEqual(["Code", "Site name", "City", "Stage", "Status"]);
  const user = userEvent.setup();
  const search = screen.getByRole("searchbox", { name: "Search sites" });
  await user.type(search, "ca-07");
  expect(codes(table)).toEqual(["MX-0003"]);
  await user.clear(search);
  await user.type(search, "acme");
  expect(codes(table)).toEqual(["MX-0002"]);
});

test("issue 482: a business code shows beside the case code, in the table and on the cards", async () => {
  const rows = sampleCases.map((c, i) => ({ ...c, business_code: i === 0 ? "CA-101" : null }));
  const routes = { "GET /app/cases": () => rows };
  drawPage(sitesPage(SITES), { path: "/app/sites", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(within(table).getByText("CA-101").parentElement?.textContent).toBe("MX-0001CA-101");
  expect(within(table).getByText("MX-0002").parentElement?.textContent).toBe("MX-0002");
  cleanup();
  drawPage(sitesPage({ ...SITES, view: "cards" }), { path: "/app/sites", routes });
  expect(within(await screen.findByRole("article", { name: /^MX-0001 / })).getByText("CA-101")).toBeDefined();
});

test("issue 462: a field hidden from the user reads Hidden, and can't be sorted, searched or filtered by", async () => {
  // a link with a filter on it is ignored: an empty list would answer "is it this one?"
  drawPage(sitesPage(CA), { path: "/app/sites?f_ca_code=CA-20", routes: hiddenRoutes, ui: withCaCode() });
  const table = await screen.findByRole("table", { name: "Sites" });
  expect(await within(table).findAllByText("Hidden")).toHaveLength(3);
  expect(codes(table)).toEqual(["MX-0001", "MX-0002", "MX-0003"]);
  expect(screen.queryByRole("combobox", { name: "CA code" })).toBeNull();
  expect(within(table).queryByRole("button", { name: "CA code" })).toBeNull();
  expect(within(table).getByRole("columnheader", { name: "CA code" })).toBeDefined();
  for (const term of ["ca-20", "hidden"]) {
    const search = screen.getByRole("searchbox", { name: "Search sites" });
    await userEvent.setup().clear(search);
    await userEvent.setup().type(search, term);
    expect(table.textContent).toContain("No sites here");
  }
});

// --- who holds each open step (issue 460) ----------------------------------------------------------

const design = { key: "design", name: "Design" };
const finance = { key: "finance", name: "Finance" };
const taken = (id: string, name: string, department: typeof design) => ({ state: "taken" as const, user_id: id, name, departments: [department] });
const waiting = (group: string, department: typeof design) => ({ state: "not_taken" as const, group, departments: [department] });
const WHO = [
  [taken("u-asha", "Asha", design), waiting("Finance · L1", finance)],
  [waiting("Design · L1", design), taken("u-bina", "Bina", finance)],
  [{ state: "hidden" as const, departments: [design] }],
];
const heldRoutes = { "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, holders: WHO[i] ?? [] })) };
const WITH = { ...SITES, columns: ["code", "holders"] };
const choose = async (label: string, option: string) => {
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", { name: label }));
  await user.click(await screen.findByRole("option", { name: option }));
};

test("issue 460: the holders column names who has each open step, or the group while nobody has", async () => {
  drawPage(sitesPage(WITH), { path: "/app/sites", routes: heldRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  expect(await within(table).findByText("Asha")).toBeDefined();
  expect(within(table).getByText("Finance · L1 (not taken)")).toBeDefined();
  expect(within(table).getByText("Hidden")).toBeDefined();
  expect(headers(table)).toEqual(["Code", "Held by"]);
  await expectNoAxeViolations();
});

test("issue 460: Design and Not taken lists only the sites with an untaken Design step", async () => {
  drawPage(sitesPage(WITH), { path: "/app/sites", routes: heldRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Asha");
  await choose("Department", "Design");
  expect(codes(table)).toEqual(["MX-0001", "MX-0002", "MX-0003"]);
  await choose("Held by", "Not taken");
  // not MX-0001: its Design step is Asha's, though its Finance step waits; not MX-0003: that one is hidden
  expect(codes(table)).toEqual(["MX-0002"]);
  expect(location()).toBe("/app/sites?department=design&holder=none");
});

test("issue 460: by person, from the URL; a hidden holder is no option and matches nobody", async () => {
  drawPage(sitesPage(WITH), { path: "/app/sites?holder=u-bina", routes: heldRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Bina");
  expect(codes(table)).toEqual(["MX-0002"]);
  await userEvent.setup().click(screen.getByRole("combobox", { name: "Held by" }));
  expect((await screen.findAllByRole("option")).map((o) => o.textContent)).toEqual(["Not taken", "Asha", "Bina"]);
});

test("issue 460: without the column there are no holder filters, and the URL's are ignored", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites?department=design&holder=none", routes: heldRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(codes(table)).toHaveLength(3);
  expect(screen.queryByRole("combobox", { name: "Held by" })).toBeNull();
});

// --- a case's priority (issue 558) -----------------------------------------------------------------

const LEVEL = ["normal", "urgent", "low"] as const;
const ratedRoutes = { "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, priority: LEVEL[i] })) };

test("issue 558: an urgent site is marked beside its status, whatever the columns; the filter keeps it in the URL", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites", routes: ratedRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(cells(table).map((r) => r.at(-1))).toEqual(["Open", "OpenUrgent", "OpenLow priority"]);
  await expectNoAxeViolations();
  await choose("Priority", "Urgent");
  expect(codes(table)).toEqual(["MX-0002"]);
  expect(location()).toBe("/app/sites?priority=urgent");
});

test("the priority filter offers the levels of the sites a picked tile shows, not the tab's (Greptile on 618)", async () => {
  const rated = mixed.map((c) => ({ ...c, priority: ["MX-0004", "MX-0005"].includes(c.code) ? "urgent" : "normal" }));
  drawPage(sitesPage(SITES), { path: "/app/sites?kpi=done", routes: { "GET /app/cases": () => rated } });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0004");
  await choose("Priority", "Urgent");
  expect(codes(table)).toEqual(["MX-0004", "MX-0005"]);
});

test.each([
  [["code", "title"], 0],
  [["stage", "title"], 1],
  [["stage", "open_tasks"], 0],
])("issue 558: of the columns %s, number %i carries the mark", async (columns, at) => {
  drawPage(sitesPage({ columns }), { path: "/app/sites", routes: ratedRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  const mark = await within(table).findByText("Urgent");
  expect(mark.closest("td")?.cellIndex).toBe(at);
});

test("issue 558: the priority column sorts the most urgent first; by default it shows once a site isn't normal", async () => {
  drawPage(sitesPage({}), { path: "/app/sites", routes: ratedRoutes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(headers(table)).toEqual(["Code", "Site", "Stage", "Status", "Priority", "Open tasks"]);
  await userEvent.setup().click(within(table).getByRole("button", { name: "Priority" }));
  expect(cells(table).map((r) => [r[0], r[3], r[4]])).toEqual([
    ["MX-0002", "Open", "Urgent"],
    ["MX-0001", "Open", "Normal"],
    ["MX-0003", "Open", "Low"],
  ]);
});

test("issue 558: a flow without priorities has no filter, and the URL's is ignored", async () => {
  drawPage(sitesPage(SITES), { path: "/app/sites?priority=urgent", routes });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("Indiranagar");
  expect(codes(table)).toHaveLength(3);
  expect(screen.queryByRole("combobox", { name: "Priority" })).toBeNull();
});

/** A flow with a field of its own called `case_priority`, as a release from before the built-in column may have. */
const ownField: AppUi = {
  ...sampleUi,
  flows: sampleUi.flows.map((f) => ({ ...f, step_fields: [{ key: "case_priority", label: "Landlord's priority", type: "text" as const }] })),
};
const WORDS = ["Beta", "Alpha", "Gamma"];
const own = (levels: readonly (string | null)[]) => ({
  "GET /app/cases": () => sampleCases.map((c, i) => ({ ...c, priority: levels[i], fields: { ...c.fields, case_priority: WORDS[i] } })),
});

test.each([
  ["with priorities", LEVEL, ["Open", "OpenUrgent", "OpenLow priority"]],
  ["without", [null, null, null], ["Open", "Open", "Open"]],
])("issue 558: a field called case_priority keeps its column, %s in the flow", async (_, levels, status) => {
  drawPage(sitesPage({ columns: ["code", "status", "case_priority"] }), { path: "/app/sites", routes: own(levels), ui: ownField });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(headers(table)).toEqual(["Code", "Status", "Landlord's priority"]);
  // the priority is marked beside the status instead
  expect(cells(table).map((r) => r.slice(1))).toEqual(status.map((s, i) => [s, WORDS[i]]));
  const user = userEvent.setup();
  await user.click(within(table).getByRole("button", { name: "Landlord's priority" }));
  expect(cells(table).map((r) => r[2])).toEqual(["Alpha", "Beta", "Gamma"]);
  await user.type(screen.getByRole("searchbox"), "gamma");
  expect(codes(table)).toEqual(["MX-0003"]);
});

test("issue 558: beside such a field, the columns by default still show the priority", async () => {
  drawPage(sitesPage({}), { path: "/app/sites", routes: own(LEVEL), ui: ownField });
  const table = await screen.findByRole("table", { name: "Sites" });
  await within(table).findByText("MX-0001");
  expect(headers(table)).toEqual(["Code", "Site", "Stage", "Status", "Priority", "Open tasks"]);
  expect(cells(table).map((r) => r[4])).toEqual(["Normal", "Urgent", "Low"]);
});
