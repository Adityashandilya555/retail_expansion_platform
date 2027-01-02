import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createApiClient, type components } from "@zm/api-client";
import { dayText } from "@zm/ui";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { BlocksApi, PageRenderer, type UiPage } from "../../src";
import { sampleCases, sampleUi } from "../../src/test";
import { drawPage } from "../../src/test/render";

type TaskItem = components["schemas"]["TaskItem"];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number) =>
  json({ type: "about:blank", title: "x", status, detail: "x", request_id: "r", errors: null }, status);

const task = (over: Partial<TaskItem> = {}): TaskItem => ({
  id: "t1",
  name: "DD checklist",
  flow: "store_launch",
  case_code: "MX-0001",
  stage: "legal",
  created: "2026-10-20T09:00:00Z",
  assignee: null,
  form_key: "zm:dd_checklist",
  priority: 50,
  kind: "step",
  decision: false,
  on_hold: false,
  held: false,
  ...over,
});

/** Stubs `GET /app/tasks`; returns the query strings it was called with. */
function tasksApi(answer: (query: URLSearchParams) => Response | Promise<Response>, taken: unknown[] = []): string[] {
  const queries: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (url.pathname === "/app/tasks/taken") return json(taken); // issue 500
      if (`${request.method} ${url.pathname}` !== "GET /app/tasks") return problem(404);
      queries.push(url.searchParams.toString());
      return answer(url.searchParams);
    }),
  );
  return queries;
}

function Location() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{pathname + search}</output>;
}

/** Home with one task_inbox, drawn by the real registry, as the shell draws it. */
function draw(props: Record<string, unknown>, { scheme, api = true }: { scheme?: "light" | "dark"; api?: boolean } = {}) {
  const page: UiPage = { key: "home", layout: "standard", regions: { main: [{ block: "task_inbox", props }] } };
  const tree = (
    <MemoryRouter initialEntries={["/app"]}>
      <PageRenderer page={page} ui={sampleUi} />
      <Location />
    </MemoryRouter>
  );
  return renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      {api ? <BlocksApi value={createApiClient("http://api.test")}>{tree}</BlocksApi> : tree}
    </QueryClientProvider>,
    { scheme },
  );
}

const cells = (table: HTMLElement) =>
  [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
const headers = (table: HTMLElement) => within(table).getAllByRole("columnheader").map((h) => h.textContent);

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

test("Legal L1's Home lists MX-0001 › DD checklist, and a click opens it on the case page", async () => {
  const queries = tasksApi(() => json([task()]));
  draw({ scope: "mine" });
  expect(await screen.findByRole("heading", { name: "My work" })).toBeDefined();
  await screen.findByText("DD checklist");
  const site = screen.getByRole("table", { name: "My work" });
  expect(headers(site)).toEqual(["Case", "Task", "Stage", "Created"]);
  expect(cells(site)[0]?.slice(0, 3)).toEqual(["MX-0001", "DD checklist", "Legal"]); // the stage by its name in the release
  await userEvent.setup().click(within(site).getByText("DD checklist"));
  expect(screen.getByTestId("location").textContent).toBe("/app/cases/MX-0001?tab=tasks&task=t1");
  expect(queries).toEqual(["scope=mine"]);
});

test("a for-each step's three tasks each show their store (issue 218)", async () => {
  tasksApi(() =>
    json(["Pune", "Goa", "Delhi"].map((item, i) => task({ id: `t${i}`, name: "Fit-out review", item }))),
  );
  draw({ scope: "mine" });
  await screen.findByText("Fit-out review · Pune");
  const site = screen.getByRole("table");
  expect(cells(site).map((row) => row[1])).toEqual(["Fit-out review · Pune", "Fit-out review · Goa", "Fit-out review · Delhi"]);
});

test("Legal L2's team queue lists every site's tasks in one table, a site's together", async () => {
  const queries = tasksApi(() =>
    json([task({ assignee: "legal-l1" }), task({ id: "t2", name: "Legal approval", case_code: "MX-0002" }), task({ id: "t3", name: "Title report" })]),
  );
  draw({ scope: "team" });
  expect(await screen.findByRole("heading", { name: "Team queue" })).toBeDefined();
  await screen.findByText("Legal approval");
  expect(cells(screen.getByRole("table")).map((row) => row.slice(0, 2))).toEqual([
    ["MX-0001", "DD checklist"],
    ["MX-0001", "Title report"],
    ["MX-0002", "Legal approval"],
  ]);
  expect(queries).toEqual(["scope=team"]);
});

test("below level 2 a team-scoped inbox shows the user's own work, not an error (team tasks are L2+)", async () => {
  const queries = tasksApi((q) => (q.get("scope") === "team" ? problem(403) : json([task()])));
  draw({ scope: "team" });
  expect(await screen.findByRole("heading", { name: "My work" })).toBeDefined();
  await screen.findByText("DD checklist");
  expect(cells(screen.getByRole("table")).map((row) => row[1])).toEqual(["DD checklist"]);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(queries).toEqual(["scope=team", "scope=mine"]);
});

test('props {"scope": "everyone"} fail the manifest: the placeholder shows and the API is never called', () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const queries = tasksApi(() => json([]));
  draw({ scope: "everyone" });
  expect(screen.getByRole("alert").textContent).toContain("task_inbox: props/scope must be equal to one of the allowed values");
  expect(queries).toEqual([]);
});

test("a 500 shows an inline error with Retry, and Retry loads the tasks", async () => {
  let up = false;
  tasksApi(() => (up ? json([task()]) : problem(500)));
  draw({});
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("Couldn't load your tasks.");
  up = true;
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("DD checklist")).toBeDefined();
});

test("while loading it says so; with no tasks it says Nothing waiting for you", async () => {
  let land: (r: Response) => void = () => {};
  tasksApi(() => new Promise<Response>((resolve) => (land = resolve)));
  draw({});
  expect(within(await screen.findByRole("table", { name: "My work" })).getByRole("status").textContent).toBe("Loading…");
  land(json([]));
  expect(await screen.findByText("Nothing waiting for you")).toBeDefined();
});

test("group_by none is one table with the columns asked for, and flow filters the query", async () => {
  const queries = tasksApi(() =>
    json([
      task(),
      task({ id: "t2", name: "Legal approval", case_code: "MX-0002", assignee: "legal-l2" }),
      task({ id: "t3", name: "Site survey", case_code: "MX-0003", held: true }), // by someone I may not know
    ]),
  );
  draw({ group_by: "none", columns: ["case", "task", "assignee"], flow: "store_launch" });
  const table = await screen.findByRole("table", { name: "My work" });
  await within(table).findByText("Legal approval");
  expect(headers(table)).toEqual(["Case", "Task", "Assignee"]);
  expect(cells(table)).toEqual([
    ["MX-0001", "DD checklist", "Unassigned"],
    ["MX-0002", "Legal approval", "Assigned"],
    ["MX-0003", "Site survey", "Assigned"],
  ]);
  expect(queries).toEqual(["scope=mine&flow=store_launch"]);
});

test("issue 747: a step on its way says so, and leaves the list by itself once it was sent", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let sending: "waiting" | null = "waiting";
  const queries = tasksApi(() => json(sending ? [task({ sending })] : []));
  draw({});
  expect(await screen.findByText("Sending…")).toBeDefined();
  sending = null;
  await vi.advanceTimersByTimeAsync(5000);
  expect(await screen.findByText("Nothing waiting for you")).toBeDefined();
  const asked = queries.length;
  await vi.advanceTimersByTimeAsync(20000);
  expect(queries.length).toBe(asked); // and the list is left alone again
});

test("without the shell's API the block becomes a placeholder; the rest of the page keeps working", () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  tasksApi(() => json([]));
  draw({}, { api: false });
  expect(screen.getByRole("alert").textContent).toContain("task_inbox:");
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  tasksApi(() => json([task(), task({ id: "t2", name: "Legal approval", case_code: "MX-0002", stage: null })]));
  draw({}, { scheme });
  await screen.findByText("Legal approval");
  await expectNoAxeViolations();
});

test("SLA: a task with an SLA shows its Due date, and an Overdue badge once it has passed", async () => {
  const future = new Date(Date.now() + 2 * 86_400_000).toISOString();
  const past = new Date(Date.now() - 2 * 86_400_000).toISOString();
  tasksApi(() => json([task({ due: future }), task({ id: "t2", name: "Late one", due: past }), task({ id: "t3", name: "No SLA" })]));
  draw({});
  await screen.findByText("Late one");
  const site = screen.getByRole("table");
  expect(headers(site)).toEqual(["Case", "Task", "Stage", "Created", "Due"]);
  const rows = [...site.querySelectorAll("tbody tr")];
  expect(rows.map((r) => r.textContent?.includes("Overdue"))).toEqual([true, false, false]); // the overdue one is the earliest due, so first
  expect(cells(site).map((r) => r[4]).at(-1)).toBe("—");
  expect(within(site).getAllByText("Overdue")).toHaveLength(1);
});

test("S3-52: urgent first, Later holds followed-up tasks", async () => {
  const ahead = new Date(Date.now() + 3 * 86_400_000).toISOString();
  tasksApi(() =>
    json([
      task({ id: "n", name: "Normal one", created: "2026-10-20T09:00:00Z" }),
      task({ id: "u", name: "Urgent one", priority: 100, created: "2026-10-21T09:00:00Z" }),
      task({ id: "l", name: "Aside one", priority: 75, follow_up: ahead }),
      task({ id: "p", name: "Past follow-up", follow_up: "2026-10-01T09:00:00Z", created: "2026-10-22T09:00:00Z" }),
    ]),
  );
  draw({ scope: "mine", group_by: "none" });
  await screen.findByText("Urgent one");
  const table = screen.getByRole("table");
  // most urgent first; a follow-up that has come is Now again; the priority column shows once any isn't normal
  expect(headers(table)).toEqual(["Case", "Task", "Stage", "Created", "Priority"]);
  expect(cells(table).map((r) => [r[1], r[4]])).toEqual([
    ["Urgent one", "Urgent"],
    ["Normal one", "Normal"],
    ["Past follow-up", "Normal"],
  ]);
  const user = userEvent.setup();
  await user.click(screen.getByRole("radio", { name: "Later (1)" }));
  await screen.findByText("Aside one");
  expect(cells(screen.getByRole("table")).map((r) => [r[1], r[4]])).toEqual([["Aside one", "High"]]);
});

test("S3-52: the assignee sets a follow-up and the task moves to Later", async () => {
  let aside: string | null = null;
  const puts: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      if (`${request.method} ${url.pathname}` === "PUT /app/tasks/t1/follow-up") {
        const body = (await request.json()) as { at: string | null };
        puts.push(body);
        aside = body.at;
        return json(task({ id: "t1", assignee: "me", follow_up: aside }));
      }
      if (`${request.method} ${url.pathname}` === "GET /app/tasks") return json([task({ id: "t1", assignee: "me", follow_up: aside })]);
      return problem(404);
    }),
  );
  draw({ scope: "mine" });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Actions for DD checklist" }));
  expect(screen.queryByRole("menuitem", { name: "Clear follow-up" })).toBeNull();
  await user.click(await screen.findByRole("menuitem", { name: "Follow up…" }));
  const next = new Date(Date.now() + 3 * 86_400_000).toLocaleDateString("en-CA");
  await user.type(await screen.findByLabelText("Bring it back on"), next);
  await user.click(screen.getByRole("button", { name: "Confirm" }));
  await screen.findByRole("radio", { name: "Later (1)" });
  expect(puts).toEqual([{ at: new Date(`${next}T09:00:00`).toISOString() }]);
  expect(screen.queryByText("DD checklist")).toBeNull(); // no longer under Now
  await user.click(screen.getByRole("radio", { name: "Later (1)" }));
  await user.click(await screen.findByRole("button", { name: "Actions for DD checklist" }));
  await user.click(await screen.findByRole("menuitem", { name: "Clear follow-up" }));
  await screen.findByRole("radio", { name: "Later" });
  expect(puts.at(-1)).toEqual({ at: null });
});

test("S3-52: the priority column stays hidden while every task is normal", async () => {
  tasksApi(() => json([task()]));
  draw({ scope: "mine", group_by: "none" });
  await screen.findByText("DD checklist");
  expect(headers(screen.getByRole("table"))).toEqual(["Case", "Task", "Stage", "Created"]);
});

test("S3-40: `view: panel` lists tasks by case, with overdue, due and urgent in words; each opens its task", async () => {
  const soon = `${new Date(Date.now() + 3 * 86_400_000).toISOString().slice(0, 10)}T20:00:00Z`; // the next day in India
  tasksApi(() =>
    json([
      task({ due: "2026-10-21T09:00:00Z", priority: 100 }),
      task({ id: "t2", name: "Finalise DD verdict", due: soon }),
      task({ id: "t3", case_code: "MX-0002", name: "Upload LOI" }),
    ]),
  );
  draw({ view: "panel" });
  const first = await screen.findByRole("list", { name: "Tasks of MX-0001" });
  const lines = within(first).getAllByRole("listitem").map((l) => l.textContent);
  expect(lines[0]).toBe("DD checklistUrgentOverdueLegal");
  expect(lines[1]).toContain(`Due ${dayText(soon)}`); // in the client's timezone (issue 515)
  expect(within(screen.getByRole("list", { name: "Tasks of MX-0002" })).getByText("Upload LOI")).toBeDefined();
  await expectNoAxeViolations();
  await userEvent.setup().click(within(first).getByRole("link", { name: /DD checklist/ }));
  expect(screen.getByTestId("location").textContent).toBe("/app/cases/MX-0001?tab=tasks&task=t1");
});

test("S3-40: an empty panel says you're all caught up, with its picture", async () => {
  tasksApi(() => json([]));
  draw({ view: "panel" });
  expect((await screen.findByText("You're all caught up")).previousElementSibling?.tagName).toBe("svg");
});

test("issue 424: missing details sit beside the steps, marked apart, and open the request's own page", async () => {
  const request = task({ id: "md-1", name: "Fire NOC number", kind: "missing_details", release_version: 2, form_key: null, stage: "legal" });
  tasksApi(() => json([task(), request]));
  draw({ scope: "mine" });
  await screen.findByText("Fire NOC number");
  const site = screen.getByRole("table", { name: "My work" });
  const rows = cells(site).map((r) => r.slice(0, 3));
  expect(rows).toContainEqual(["MX-0001", "Missing detailsAsked by release v2Fire NOC number", "Legal"]);
  expect(rows).toContainEqual(["MX-0001", "DD checklist", "Legal"]); // a step has no badge
  await expectNoAxeViolations();
  await userEvent.setup().click(within(site).getByText("Fire NOC number"));
  expect(screen.getByTestId("location").textContent).toBe("/app/missing-details/md-1");
});

test("issue 500: steps taken from me are listed under my work with who has them, as text and not as links", async () => {
  const lost = { task_id: "t9", name: "Vendor visit", item: "Store 2", case_code: "MX-0002", flow: "store_launch", stage: "legal", by_name: "Ravi" };
  tasksApi(() => json([task()]), [lost, { ...lost, task_id: "t8", item: null, by_name: null }]);
  draw({ scope: "mine" });
  const list = await screen.findByRole("list", { name: "Taken by others" });
  expect(within(list).getAllByRole("listitem").map((i) => i.textContent)).toEqual([
    "MX-0002 · Vendor visit · Store 2Taken by Ravi",
    "MX-0002 · Vendor visitTaken by someone else",
  ]);
  expect(within(list).queryByRole("link")).toBeNull();
  expect(within(list).queryByRole("button")).toBeNull();
  await expectNoAxeViolations(document.body);
});

test("issue 500: an inbox with nothing taken shows no list", async () => {
  tasksApi(() => json([task()]), []);
  draw({ scope: "mine" });
  await screen.findByRole("table");
  expect(screen.queryByRole("list", { name: "Taken by others" })).toBeNull();
});

test("issue 558: the inbox filters by priority once its tasks differ", async () => {
  tasksApi(() => json([task({ id: "n", name: "Normal one" }), task({ id: "u", name: "Urgent one", priority: 100 })]));
  draw({ scope: "mine", group_by: "none" });
  await screen.findByText("Urgent one");
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", { name: "Filter by priority" }));
  expect((await screen.findAllByRole("option")).map((o) => o.textContent)).toEqual(["Urgent", "Normal"]);
  await user.click(screen.getByRole("option", { name: "Normal" }));
  expect(cells(screen.getByRole("table")).map((r) => r[1])).toEqual(["Normal one"]);
  await user.click(screen.getByRole("radio", { name: "Later" }));
  expect(screen.getByText("Nothing of this priority")).toBeDefined();
});

test("issue 482: a task's case shows its business code", async () => {
  tasksApi(() => json([task({ business_code: "CA-101" })]));
  draw({ scope: "mine", group_by: "none" });
  expect((await screen.findByText("CA-101")).parentElement?.textContent).toMatch(/^MX-\d+CA-101$/);
  cleanup();
  draw({ scope: "mine", view: "panel" }); // grouped by case: in the case's heading
  expect((await screen.findByText(/CA-101/, { selector: "span" })).parentElement?.textContent).toMatch(/^MX-\d+ CA-101$/);
});

test("`view: cards`: a card per site, under Next, Approvals, Blocked and Later", async () => {
  const [first, second, third] = sampleCases;
  if (!first || !second || !third) throw new Error("the fixtures have three sites");
  const day = (n: number) => new Date(Date.now() + n * 86_400_000).toISOString();
  const tasks = [
    task({ id: "late", name: "Upload LOI", case_code: first.code, due: day(-2) }),
    ...["b", "c", "d"].map((id) => task({ id, name: `Step ${id}`, case_code: first.code })),
    task({ id: "ok", name: "Approve budget", case_code: first.code, decision: true }),
    task({ id: "gap", name: "Lease end", case_code: first.code, kind: "missing_details" }),
    task({ id: "held", name: "Visit site", case_code: second.code }),
    task({ id: "aside", name: "Call landlord", case_code: third.code, follow_up: day(3) }),
    task({ id: "old", name: "Hand over", case_code: "RF-0007", flow: "refit", on_hold: true }), // no list here has its case
  ];
  const cases = sampleCases.map((c) => ({ ...c, on_hold: c.code === second.code }));
  drawPage({ key: "home", layout: "standard", regions: { main: [{ block: "task_inbox", props: { view: "cards" } }] } }, { routes: { "GET /app/tasks": () => tasks, "GET /app/cases": () => cases, "GET /app/tasks/taken": () => [] } });
  const tab = (name: string) => screen.findByRole("tab", { name });
  const links = () => screen.getAllByRole("article").map((a) => within(a).getAllByRole("link").map((l) => l.getAttribute("href")));
  expect((await tab("Next 1")).getAttribute("aria-selected")).toBe("true");
  const card = await screen.findByRole("article", { name: `${first.title}, ${first.code}` });
  expect(card.textContent).toContain("Overdue");
  expect(card.textContent).toContain("1 more here"); // three lines, then the case
  expect(links()[0]?.[0]).toBe(`/app/cases/${first.code}?tab=tasks&task=late`);
  await expectNoAxeViolations();

  const user = userEvent.setup();
  await user.click(await tab("Approvals 1"));
  expect(screen.getByRole("article").textContent).toContain("Approve budget");
  await user.click(await tab("Blocked 3")); // details are missing on one, the others are on hold
  expect(screen.getAllByRole("article").map((a) => a.getAttribute("aria-label"))).toEqual([`${first.title}, ${first.code}`, `${second.title}, ${second.code}`, "RF-0007"]);
  expect(links()[0]?.[0]).toBe("/app/missing-details/gap");
  expect(screen.getAllByText("On hold")).toHaveLength(2);
  await user.click(await tab("Later 1"));
  expect(screen.getByRole("article").textContent).toContain("Call landlord");
});
