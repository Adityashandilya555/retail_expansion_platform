import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { blocks, senderOf, type AppUi, type UiPage } from "@zm/blocks";
import { sampleCase, sampleCases, sampleTask, sampleUi, startableUi, testBlocks } from "@zm/blocks/test";
import { accentStorageKey, DEFAULT_SCHEME_KEY, PRESETS, schemeStorageKey } from "@zm/ui";
import { expectNoAxeViolations } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, beforeAll, beforeEach, describe, expect, test, vi } from "vitest";
import { ClientApp } from "./App";
import { api as client, forget, refresh, signedIn, signOut } from "./session";

type Handler = (request: Request) => Response | Promise<Response>;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail: string) =>
  json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);

const WORKSPACE = { client_name: "Matrix Retail", theme: "quartz", accent: "teal" };
const TOKEN = { access_token: "t1", token_type: "bearer", expires_in: 900 };
const ME = {
  id: "0b4c6f2e-1111-4a2b-9c3d-000000000001",
  email: "legal.l1@pilot.demo",
  name: "Legal Executive",
  is_client_admin: false,
  client: { slug: "pilot-local", name: "Matrix Retail" },
  memberships: [{ department: "legal", level: 1, scope: "own" }],
  preferences: { color_scheme: null, accent: null },
};

/** Stubs the API by "METHOD /path"; returns the calls it saw. */
function api(routes: Record<string, Handler>): string[] {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      calls.push(key);
      return routes[key]?.(request) ?? problem(404, "Not found");
    }),
  );
  return calls;
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <ClientApp />
    </MemoryRouter>,
  );
}

// The shell draws stand-ins with the real manifests (#92's blocks don't exist yet; task_inbox's own
// tests live with it). Vitest isolates modules per test file, so the registry is only changed here.
const realBlocks = { ...blocks };
beforeAll(() => Object.assign(blocks, testBlocks));

afterEach(() => {
  forget();
  sessionStorage.clear();
  localStorage.clear();
  vi.unstubAllGlobals();
});

test("a revoked workspace says it is paused", async () => {
  api({ "POST /auth/workspace": () => problem(403, "This workspace is paused. Ask your administrator.") });
  renderAt("/");
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/Workspace code/), "PILOT{Enter}");
  expect(await screen.findByText("This workspace is paused. Ask your administrator.")).toBeDefined();
});

test("an unknown workspace code shows a generic error and stays on the landing page", async () => {
  api({ "POST /auth/workspace": () => problem(404, "Workspace not found") });
  renderAt("/");
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/Workspace code/), "NOPE{Enter}");
  expect(await screen.findByText("We couldn't find that workspace. Check the code and try again.")).toBeDefined();
  expect(screen.getByLabelText(/Workspace code/)).toBeDefined();
});

test("keyboard only: workspace code, then email and password, then the app", async () => {
  const calls = api({
    "POST /auth/workspace": () => json(WORKSPACE),
    "POST /auth/login": () => json(TOKEN),
    "GET /app/me": (r) => (r.headers.get("authorization") === "Bearer t1" ? json(ME) : problem(401, "Sign in again")),
    "GET /app/ui": (r) => (r.headers.get("authorization") === "Bearer t1" ? json(sampleUi) : problem(401, "Sign in again")),
  });
  renderAt("/");
  const user = userEvent.setup();
  expect(document.activeElement).toBe(screen.getByLabelText(/Workspace code/)); // focused on arrival
  await user.keyboard("PILOT{Enter}");

  expect(await screen.findByRole("heading", { level: 1, name: "Matrix Retail" })).toBeDefined();
  // the sign-in page already wears the client's accent (D19)
  const css = [...document.querySelectorAll("style")].map((s) => s.textContent).join("");
  expect(css).toContain("--mantine-primary-color-filled: var(--mantine-color-teal-filled)");

  expect(document.activeElement).toBe(screen.getByLabelText(/Email/)); // focus follows the step
  await user.keyboard("legal.l1@pilot.demo");
  await user.tab();
  await user.keyboard("s3cret{Enter}");

  expect(await screen.findByRole("region", { name: "task_inbox" })).toBeDefined(); // Home, the first nav item
  await waitFor(() => expect(calls).toEqual(["POST /auth/workspace", "POST /auth/login", "GET /app/me", "GET /app/ui", "GET /app/notifications/count", "GET /app/tasks", "GET /app/attention/count"]));
});

test("the console's Open the app as link (#359) lands on the sign-in with the member's email filled in", async () => {
  const sent: unknown[] = [];
  api({
    "POST /auth/workspace": async (r) => {
      sent.push(await r.json());
      return json(WORKSPACE);
    },
  });
  renderAt("/?workspace=PILOT&email=legal.l1%40pilot.rehearsal.test");
  expect(await screen.findByRole("heading", { level: 1, name: "Matrix Retail" })).toBeDefined();
  expect((screen.getByLabelText(/Email/) as HTMLInputElement).value).toBe("legal.l1@pilot.rehearsal.test");
  expect(document.activeElement).toBe(screen.getByLabelText(/Password/)); // only the test password to type
  expect(sent).toEqual([{ workspace_code: "PILOT" }]);
});

test("a wrong password shows the same generic error", async () => {
  api({
    "POST /auth/workspace": () => json(WORKSPACE),
    "POST /auth/login": () => problem(401, "Wrong workspace code, email or password"),
  });
  renderAt("/");
  const user = userEvent.setup();
  await user.keyboard("PILOT{Enter}");
  await screen.findByRole("heading", { level: 1, name: "Matrix Retail" });
  await user.type(screen.getByLabelText(/Email/), "legal.l1@pilot.demo");
  await user.type(screen.getByLabelText(/Password/), "nope{Enter}");
  expect(await screen.findByText("Wrong email or password.")).toBeDefined();
});

test.each([
  [429, "Too many attempts. Wait a few minutes and try again."],
  [503, "Z-Matrix is busy. Try again in a moment."],
])("a limited sign-in says to wait (%i)", async (status, said) => {
  api({
    "POST /auth/workspace": () => json(WORKSPACE),
    "POST /auth/login": () => problem(status, "No"),
  });
  renderAt("/");
  const user = userEvent.setup();
  await user.keyboard("PILOT{Enter}");
  await screen.findByRole("heading", { level: 1, name: "Matrix Retail" });
  await user.type(screen.getByLabelText(/Email/), "someone@zm.demo");
  await user.type(screen.getByLabelText(/Password/), "right{Enter}");
  expect(await screen.findByText(said)).toBeDefined();
});

test("the shell hands the signed-in API to the blocks: Home's task_inbox loads the user's tasks (#30)", async () => {
  Object.assign(blocks, { task_inbox: realBlocks.task_inbox });
  try {
    const task = { id: "t1", name: "DD checklist", flow: "store_launch", case_code: "MX-0001", stage: "legal" };
    signedInApi(sampleUi, {
      "GET /app/tasks": (r) =>
        r.headers.get("authorization") === "Bearer t1"
          ? json([{ ...task, created: "2026-10-20T09:00:00Z", assignee: null, form_key: "zm:dd" }])
          : problem(401, "Sign in again"),
    });
    renderAt("/app");
    const work = await screen.findByRole("table", { name: "My work" });
    expect(await within(work).findByText("DD checklist")).toBeDefined();
  } finally {
    Object.assign(blocks, { task_inbox: testBlocks.task_inbox });
  }
});

const busy = () => json({ type: "about:blank", title: "x", status: 503, detail: "Busy, try again", request_id: "r", errors: null, code: "busy" }, 503);

test("a list the busy API didn't answer says so, once for the whole page (#749)", async () => {
  Object.assign(blocks, { task_inbox: realBlocks.task_inbox });
  try {
    signedInApi(sampleUi, { "GET /app/tasks": busy, "GET /app/notifications/count": busy });
    renderAt("/app");
    expect(await screen.findByText("Couldn't load your tasks.")).toBeDefined();
    expect(await screen.findAllByText("Busy, try again")).toHaveLength(1);
  } finally {
    Object.assign(blocks, { task_inbox: testBlocks.task_inbox });
  }
});

test("a busy API doesn't sign anyone out, and the renewal is tried again (#749)", async () => {
  signedInApi(sampleUi, { "GET /app/me": busy });
  const { unmount } = renderAt("/app");
  expect(await screen.findByText("Can't reach Z-Matrix right now.")).toBeDefined();
  unmount();

  vi.useFakeTimers();
  try {
    let answer = busy;
    const calls = api({ "POST /auth/refresh": () => answer() });
    await refresh();
    expect(signedIn()).toBe(true);
    await vi.advanceTimersByTimeAsync(20_000); // still busy
    expect(calls.length).toBe(2);
    answer = () => json(TOKEN);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(calls.length).toBe(3);
    await vi.advanceTimersByTimeAsync(60_000); // renewed: the next one is due before the token ends
    expect(calls.length).toBe(3);
  } finally {
    vi.useRealTimers();
  }
});

test("a reload while the API is busy offers Retry, not the sign-in page (#749)", async () => {
  let answer = busy;
  signedInApi(sampleUi, { "POST /auth/refresh": () => answer() });
  renderAt("/app");
  expect(await screen.findByText("Can't reach Z-Matrix right now.")).toBeDefined();
  answer = () => json(TOKEN);
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "Account: Legal Executive" })).toBeDefined();
});

test("the app signs in silently with the refresh cookie", async () => {
  signedInApi(sampleUi);
  renderAt("/app");
  expect(await screen.findByRole("button", { name: "Account: Legal Executive" })).toBeDefined();
});

test("without a session the app goes back to the landing page", async () => {
  api({ "POST /auth/refresh": () => problem(401, "Sign in again") });
  renderAt("/app");
  expect(await screen.findByLabelText(/Workspace code/)).toBeDefined();
});

test("signing in after a signed-out visit to /app opens the shell", async () => {
  api({
    "POST /auth/refresh": () => problem(401, "Sign in again"),
    "POST /auth/workspace": () => json(WORKSPACE),
    "POST /auth/login": () => json(TOKEN),
    "GET /app/me": () => json(ME),
    "GET /app/ui": () => json(sampleUi),
  });
  renderAt("/app");
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText(/Workspace code/), "PILOT{Enter}");
  await user.type(await screen.findByLabelText(/Email/), "legal.l1@pilot.demo");
  await user.type(screen.getByLabelText(/Password/), "s3cret{Enter}");
  expect(await screen.findByRole("region", { name: "task_inbox" })).toBeDefined();
});

test("two refreshes at once send one request (a second would look like token reuse)", async () => {
  const calls = api({ "POST /auth/refresh": () => json(TOKEN) });
  const [a, b] = await Promise.all([refresh(), refresh()]);
  expect([a, b]).toEqual([true, true]);
  expect(calls).toEqual(["POST /auth/refresh"]);
});

test("the sign-in page without a workspace goes back to the landing page", async () => {
  api({});
  renderAt("/login");
  expect(await screen.findByLabelText(/Workspace code/)).toBeDefined();
});

test("a refresh that lands after sign-out doesn't sign the user back in (Codex, #108)", async () => {
  let land: (r: Response) => void = () => {};
  api({
    "POST /auth/refresh": () => new Promise<Response>((resolve) => (land = resolve)),
    "POST /auth/logout": () => new Response(null, { status: 204 }),
  });
  const late = refresh(); // e.g. the scheduled one, already on its way
  await signOut();
  land(json(TOKEN)); // the server did rotate, but the person has signed out since
  expect(await late).toBe(false);
  expect(signedIn()).toBe(false);
});

// --- the shell (#27) ------------------------------------------------------------------------------

/** A signed-in session (refresh cookie) whose `GET /app/ui` answers `ui`, read at request time. */
function signedInApi(ui: AppUi | (() => AppUi), routes: Record<string, Handler> = {}): string[] {
  return api({
    "POST /auth/refresh": () => json(TOKEN),
    "GET /app/me": () => json(ME),
    "GET /app/ui": () => json(typeof ui === "function" ? ui() : ui),
    ...routes,
  });
}

const nav = () => within(screen.getByRole("navigation", { name: "Main" }));
const blockNames = () => screen.queryAllByRole("region").map((r) => r.getAttribute("aria-label"));

test("Legal L1 opens /app/legal: the nav comes from the release, the layout and its blocks render", async () => {
  const calls = signedInApi(sampleUi);
  renderAt("/app/legal");
  expect(await screen.findByRole("region", { name: "task_inbox" })).toBeDefined();
  expect(blockNames()).toEqual(["task_inbox", "case_table"]);
  expect(nav().getAllByRole("button").map((b) => b.textContent)).toEqual(["Home", "Legal", "Needs attention"]);
  expect(nav().getByRole("button", { name: "Legal" }).getAttribute("aria-current")).toBe("page");
  // the user's tasks, once, for the nav's count badges
  await waitFor(() => expect(calls).toEqual(["POST /auth/refresh", "GET /app/me", "GET /app/ui", "GET /app/notifications/count", "GET /app/tasks", "GET /app/attention/count"]));

  await userEvent.setup().click(nav().getByRole("button", { name: "Home" }));
  expect(screen.getByRole("region", { name: "task_inbox" }).textContent).toContain('"scope":"mine"');
  expect(nav().getByRole("button", { name: "Home" }).getAttribute("aria-current")).toBe("page");
});

test("v2 published with another block order: a reload draws the new order, with no frontend deploy", async () => {
  let ui = sampleUi;
  signedInApi(() => ui);
  renderAt("/app/legal");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(blockNames()).toEqual(["task_inbox", "case_table"]);

  cleanup();
  forget();
  const reorder = (p: UiPage) => (p.key === "legal" ? { ...p, regions: { main: [...(p.regions.main ?? [])].reverse() } } : p);
  ui = { ...sampleUi, release: { version: 2 }, pages: sampleUi.pages.map(reorder) };
  renderAt("/app/legal");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(blockNames()).toEqual(["case_table", "task_inbox"]);
});

test("2 open Legal tasks: the Legal nav item shows 2, or a dot when the sidebar is collapsed", async () => {
  const task = (id: string, stage: string) => ({
    id,
    name: id,
    flow: "store_launch",
    case_code: "MX-0001",
    stage,
    created: "2026-10-20T09:00:00Z",
    assignee: null,
    form_key: null,
  });
  const calls = signedInApi(sampleUi, {
    "GET /app/tasks": () => json([task("t1", "legal"), task("t2", "legal"), task("t3", "bd_qualification")]),
  });
  renderAt("/app/legal");
  await waitFor(() => expect(nav().getByRole("button", { name: /Legal/ }).textContent).toBe("Legal2"));
  expect(nav().getByRole("button", { name: "Home" }).textContent).toBe("Home"); // not a department page
  const dot = (name: string) => nav().getByRole("button", { name }).querySelector(".mantine-Indicator-indicator");
  await userEvent.setup().click(screen.getByRole("button", { name: "Collapse sidebar" }));
  expect(dot("Legal, 2 open")).not.toBeNull();
  expect(dot("Home")).toBeNull();
  expect(calls.filter((c) => c === "GET /app/tasks")).toHaveLength(1); // one request for every item
});

const bellRow = (id: number, title: string, read: boolean) => ({
  id,
  title,
  link: "/app/cases/MX-0001",
  case_code: "MX-0001",
  at: "2026-12-05T10:00:00Z",
  read,
});

test("S3-33: bell shows the unread count", async () => {
  signedInApi(sampleUi, {
    "GET /app/notifications/count": () => json({ unread: 3 }),
    "GET /app/notifications": () => json([bellRow(2, "MX-0001 was approved", false), bellRow(1, "New task: Check (MX-0001)", true)]),
  });
  renderAt("/app/legal");
  await userEvent.setup().click(await screen.findByRole("button", { name: "Notifications, 3 unread" }));
  // jsdom has no layout, so the popover hides itself once it has been looked at: read it by text
  const link = await screen.findByText("MX-0001 was approved");
  expect(link.closest("a")?.getAttribute("href")).toBe("/app/cases/MX-0001");
  expect(screen.getByText("New task: Check (MX-0001)").closest("a")?.getAttribute("href")).toBe("/app/cases/MX-0001");
});

test("S3-33: Mark all read sends no ids and the count goes", async () => {
  let unread = 3;
  const read: unknown[] = [];
  signedInApi(sampleUi, {
    "GET /app/notifications/count": () => json({ unread }),
    "GET /app/notifications": () => json([bellRow(2, "MX-0001 was approved", false)]),
    "POST /app/notifications/read": async (r) => {
      read.push(await r.json());
      unread = 0;
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/legal");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Notifications, 3 unread" }));
  await user.click(await screen.findByRole("button", { name: "Mark all read" }));
  expect(read).toEqual([{ ids: null }]);
  expect(await screen.findByRole("button", { name: "Notifications" })).toBeDefined();
});

test("a BD-only user has no Legal nav item, and /app/legal is not found (the API never sent it)", async () => {
  signedInApi({
    ...sampleUi,
    nav: [...sampleUi.nav.filter((n) => n.page !== "legal"), { page: "bd", label: "Business development", visible_to: ["bd"] }],
    pages: sampleUi.pages.map((p) => (p.key === "legal" ? { ...p, key: "bd", department: "bd" } : p)),
  });
  renderAt("/app/legal");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  expect(nav().getAllByRole("button").map((b) => b.textContent)).toEqual(["Home", "Business development", "Needs attention"]);
});

test("an unknown block or invalid props show a placeholder; the rest of the page works", async () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  signedInApi({
    ...sampleUi,
    pages: [
      {
        key: "home",
        layout: "standard",
        regions: {
          main: [
            { block: "sales_chart", props: {} },
            { block: "task_inbox", props: { scope: "everyone" } },
            { block: "case_table", props: {} },
          ],
        },
      },
    ],
  });
  renderAt("/app");
  expect(await screen.findByRole("region", { name: "case_table" })).toBeDefined();
  expect(screen.getAllByRole("alert").map((a) => a.textContent)).toEqual([
    expect.stringContaining("sales_chart: unknown block"),
    expect.stringContaining("props/scope must be equal to one of the allowed values"),
  ]);
  await userEvent.setup().click(nav().getByRole("button", { name: "Legal" })); // the shell still works
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  vi.mocked(console.error).mockRestore();
});

test("#56: a page for BD L2 and above is in BD L2's nav; BD L1's /app/ui leaves it out, so it's not found", async () => {
  // the API applies `visible_to: ["bd:2"]`: what each level gets is all the shell knows
  const forL2: AppUi = {
    ...sampleUi,
    nav: [...sampleUi.nav, { page: "bd_review", label: "BD review", visible_to: ["bd:2"] }],
    pages: [...sampleUi.pages, { key: "bd_review", layout: "standard", regions: { main: [{ block: "case_table", props: {} }] } }],
  };
  signedInApi(forL2);
  renderAt("/app/bd_review");
  expect(await screen.findByRole("region", { name: "case_table" })).toBeDefined();
  expect(nav().getAllByRole("button").map((b) => b.textContent)).toContain("BD review");

  cleanup();
  forget();
  signedInApi(sampleUi); // BD L1: neither the item nor its page
  renderAt("/app/bd_review");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  expect(nav().getAllByRole("button").map((b) => b.textContent)).not.toContain("BD review");
});

test("/app/cases/MX-0001 draws the flow's case page on the tab from ?tab=", async () => {
  signedInApi(sampleUi);
  renderAt("/app/cases/MX-0001?tab=tasks");
  expect(await screen.findByRole("region", { name: "case_tasks" })).toBeDefined();
  expect(screen.getByRole("region", { name: "case_header" }).textContent).toContain('"title_field":"site_name"');
  expect(screen.getByRole("tab", { name: "Tasks" }).getAttribute("aria-selected")).toBe("true");
});

test("a link by the business code goes to the case's own link, and an unknown one to no page", async () => {
  const calls = signedInApi(sampleUi, {
    "GET /app/cases/CA-101": () => json({ code: "MX-0001", business_code: "CA-101" }),
    "GET /app/cases/CA-9": () => json({ detail: "No such case" }, 404),
    // it reads like a case code of the flow, but is another case's business code
    "GET /app/cases/MX-9999": () => json({ code: "MX-0001", business_code: "MX-9999" }),
  });
  renderAt("/app/cases/CA-101?tab=tasks");
  expect(await screen.findByRole("region", { name: "case_tasks" })).toBeDefined();
  expect(screen.getByRole("tab", { name: "Tasks" }).getAttribute("aria-selected")).toBe("true");
  cleanup();
  renderAt("/app/cases/MX-9999");
  calls.length = 0;
  await waitFor(() => expect(calls).toContain("GET /app/cases/MX-0001"));
  cleanup();
  renderAt("/app/cases/CA-9");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
});

test("a link by a business code with a slash asks for its case by the code alone", async () => {
  const asked: (string | null)[] = [];
  const calls = signedInApi(sampleUi, {
    "GET /app/case-code": (r: Request) => {
      const code = new URL(r.url).searchParams.get("code");
      asked.push(code);
      return code === "MH/2026/014" ? json({ code: "MX-0001" }) : json({ detail: "No such case" }, 404);
    },
  });
  renderAt("/app/cases/MH%2F2026%2F014?tab=tasks");
  expect(await screen.findByRole("region", { name: "case_tasks" })).toBeDefined();
  expect(asked).toEqual(["MH/2026/014"]);
  expect(calls.filter((c) => c.includes("MH"))).toEqual([]);
  cleanup();
  renderAt("/app/cases/CA%2F9");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
});

test("without a case page for the flow, /app/cases/:code draws the built-in one", async () => {
  signedInApi({ ...sampleUi, pages: sampleUi.pages.filter((p) => p.layout !== "case") });
  renderAt("/app/cases/MX-0001");
  expect(await screen.findByRole("region", { name: "case_fields" })).toBeDefined();
  expect(screen.getByRole("region", { name: "case_header" }).textContent).toContain("{}");
  expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Overview", "Tasks", "Activity"]);
});

test("BD L1 on Sites: New Site, the four start fields, and the new site's page opens (#170)", async () => {
  Object.assign(blocks, { case_table: realBlocks.case_table });
  try {
    const sites: UiPage = { key: "sites", layout: "standard", regions: { main: [{ block: "case_table", props: { flow: "store_launch" } }] } };
    const ui: AppUi = { ...startableUi, nav: [...startableUi.nav, { page: "sites", label: "Sites", visible_to: ["*"] }], pages: [...startableUi.pages, sites] };
    const bd = { ...ME, email: "bd.l1@pilot.demo", name: "BD Executive", memberships: [{ department: "bd", level: 1, scope: "own" }] };
    const created = { id: "c-1", code: "MX-0001", flow: "store_launch", release_version: 1, process_instance_id: "pi-1", created_at: "2026-10-25T09:00:00Z" };
    let posted: unknown;
    const calls = signedInApi(ui, {
      "GET /app/me": () => json(bd),
      "GET /app/tasks": () => json([]),
      "GET /app/cases": () => json([]),
      "POST /app/cases": async (r) => {
        posted = await r.json();
        return json(created, 201);
      },
    });
    renderAt("/app/sites");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "New Site" }));
    const dialog = within(await screen.findByRole("dialog", { name: "New Site" }));
    await dialog.findByLabelText(/Site name/); // the form loads with the first one a page shows
    for (const [label, value] of [[/Site name/, "Indiranagar"], [/City/, "Bengaluru"], [/Address/, "12th Main"]] as const) {
      await user.click(dialog.getByLabelText(label));
      await user.paste(value);
    }
    await user.click(dialog.getByLabelText(/Store model/, { selector: "input" }));
    // jsdom has no layout, so outside Mantine's test env the dropdown hides itself as "detached"
    await user.click(await screen.findByRole("option", { name: "Kiosk", hidden: true }));
    await user.click(dialog.getByRole("button", { name: "Submit" }));

    expect(await screen.findByRole("region", { name: "case_header" })).toBeDefined(); // /app/cases/MX-0001
    expect(posted).toEqual({ flow: "store_launch", values: { site_name: "Indiranagar", city: "Bengaluru", address: "12th Main", store_model: "kiosk" } });
    // the nav's task counts are asked again: the site's first task is in an inbox now
    await waitFor(() => expect(calls.filter((c) => c === "GET /app/tasks")).toHaveLength(2));
  } finally {
    Object.assign(blocks, { case_table: testBlocks.case_table });
  }
});

test("a case code no flow uses is not found", async () => {
  signedInApi(sampleUi);
  renderAt("/app/cases/QSR-0001");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
});

const primary = () =>
  [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("")
    .match(/--mantine-primary-color-filled: var\(--mantine-color-(\w+)-filled\)/)?.[1];

test("the shell wears the client's accent (teal) unless the user picked another", async () => {
  signedInApi({ ...sampleUi, client: { name: "Matrix Retail", theme: "quartz", accent: "teal" } });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(primary()).toBe("teal");

  cleanup();
  forget();
  localStorage.setItem(accentStorageKey(ME.id), "copper");
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(primary()).toBe("copper");
});

// --- the client's theme preset (#34) ------------------------------------------------------------

/** A CSS variable Mantine set on :root for the current look. */
const rootVar = (name: string) =>
  [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("")
    .match(new RegExp(`${name}: ([^;]+);`))?.[1];
/** The look on screen: the preset (by its first neutral and heading weight) and the accent. */
const look = () => [rootVar("--mantine-color-gray-0"), rootVar("--mantine-heading-font-weight"), primary()];
const WARM = [PRESETS.warm?.overrides.gray?.[0], PRESETS.warm?.overrides.headingsFontWeight, "copper"];

test("a published warm look dresses the sign-in page and the shell, with no frontend deploy", async () => {
  const warm = { theme: "warm", accent: null };
  api({
    "POST /auth/workspace": () => json({ ...WORKSPACE, ...warm }),
    "POST /auth/login": () => json(TOKEN),
    "GET /app/me": () => json(ME),
    "GET /app/ui": () => json({ ...sampleUi, client: { name: "Matrix Retail", ...warm } }),
  });
  renderAt("/");
  const user = userEvent.setup();
  await user.keyboard("PILOT{Enter}");
  await screen.findByRole("heading", { level: 1, name: "Matrix Retail" });
  expect(look()).toEqual(WARM); // the sign-in page, from /auth/workspace

  await user.type(screen.getByLabelText(/Email/), "legal.l1@pilot.demo");
  await user.type(screen.getByLabelText(/Password/), "s3cret{Enter}");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(look()).toEqual(WARM); // every screen of the shell, from /app/ui
});

test("a user's own accent still wins over the warm preset and the client's default (#93)", async () => {
  signedInApi({ ...sampleUi, client: { name: "Matrix Retail", theme: "warm", accent: "teal" } }, saved({ color_scheme: null, accent: "plum" }));
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(look()).toEqual([...WARM.slice(0, 2), "plum"]);
});

test("someone a release moved out of every department still signs in and is told their access is being set up (#332)", async () => {
  signedInApi(sampleUi, { "GET /app/me": () => json({ ...ME, memberships: [{ department: "audit", level: 1, scope: "own" }], access_pending: true }) });
  renderAt("/app");
  expect(await screen.findByText("Your access is being set up, ask your admin")).toBeDefined();
  expect(screen.queryByRole("region", { name: "task_inbox" })).toBeNull();
  await expectNoAxeViolations();
});

test("before the first publish the shell says so, and the user can still sign out", async () => {
  const calls = signedInApi(sampleUi, {
    "GET /app/ui": () => problem(404, "Nothing has been published yet"),
    "POST /auth/logout": () => new Response(null, { status: 204 }),
  });
  renderAt("/app");
  expect(await screen.findByText("Nothing has been published for this workspace yet.")).toBeDefined();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Account: Legal Executive" }));
  await user.click(await screen.findByRole("menuitem", { name: "Sign out" }));
  expect(await screen.findByLabelText(/Workspace code/)).toBeDefined();
  expect(calls).toEqual(["POST /auth/refresh", "GET /app/me", "GET /app/ui", "GET /app/notifications/count", "POST /auth/logout"]); // no silent re-sign-in
});

test("issue 693: signing out stops what was still being sent", async () => {
  signedInApi(sampleUi, { "POST /auth/logout": () => new Response(null, { status: 204 }) });
  renderAt("/app");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Account: Legal Executive" }));
  const sender = senderOf(client);
  await user.click(await screen.findByRole("menuitem", { name: "Sign out" }));
  await waitFor(() => expect(sender.ended.aborted).toBe(true));
});

test.each(["no answer", "502"])("issue 693: the app stays when only reading it again fails: %s", async (how) => {
  let down = false;
  const calls = signedInApi(sampleUi, {
    "GET /app/me": () => {
      if (down && how === "502") return problem(502, "Bad gateway");
      if (down) throw new TypeError("Failed to fetch");
      return json(ME);
    },
    "GET /app/ui": () => (down ? problem(502, "Bad gateway") : json(sampleUi)),
  });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  down = true;
  const before = calls.length;
  window.dispatchEvent(new Event("visibilitychange"));
  await waitFor(() => expect(calls.slice(before)).toEqual(expect.arrayContaining(["GET /app/me", "GET /app/ui"])));
  await new Promise((done) => setTimeout(done, 50));
  expect(screen.getByRole("region", { name: "task_inbox" })).toBeDefined();
});

test("a failing GET /app/ui shows an error with Retry", async () => {
  let fail = true;
  signedInApi(sampleUi, { "GET /app/ui": () => (fail ? problem(500, "Boom") : json(sampleUi)) });
  renderAt("/app");
  expect(await screen.findByText("Couldn't load this workspace.")).toBeDefined();
  fail = false;
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("region", { name: "task_inbox" })).toBeDefined();
});

// --- people (S2-23) -------------------------------------------------------------------------------

const ADMIN = { ...ME, name: "Client Admin", is_client_admin: true, memberships: [] };
const PRIYA = {
  id: "0b4c6f2e-1111-4a2b-9c3d-0000000000bb",
  email: "priya@pilot.demo",
  name: "Priya",
  status: "active",
  is_client_admin: false,
  memberships: [{ department: "legal", level: 1, scope: "own" }],
  roles: [],
  created_at: "2026-11-01T09:00:00Z",
};
const DEPARTMENTS = [
  { key: "bd", name: "Business development", levels: [{ n: 1, name: "BD Manager" }] },
  { key: "legal", name: "Legal", levels: [{ n: 1, name: "Legal Executive" }, { n: 2, name: "Legal Supervisor" }] },
];

/** A signed-in client admin with the people API; returns the people requests it saw. */
function adminApi(routes: Record<string, Handler> = {}): Request[] {
  const seen: Request[] = [];
  const people: Record<string, Handler> = { "GET /app/admin/users": () => json([PRIYA]), ...routes };
  api({
    "POST /auth/refresh": () => json(TOKEN),
    "GET /app/me": () => json(ADMIN),
    "GET /app/ui": () => json(sampleUi),
    "GET /app/admin/departments": () => json(DEPARTMENTS),
    ...Object.fromEntries(Object.entries(people).map(([key, handler]) => [key, (r: Request) => (seen.push(r.clone()), handler(r))])),
  });
  return seen;
}

const bodies = (seen: Request[], method: string) => Promise.all(seen.filter((r) => r.method === method).map((r) => r.json()));

test("a client admin's People nav item opens /app/admin/people; other users have none", async () => {
  adminApi();
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await userEvent.setup().click(nav().getByRole("button", { name: "People" }));
  const people = await screen.findByRole("table", { name: "People" });
  expect(await within(people).findByText("Legal L1")).toBeDefined();
  expect(nav().getByRole("button", { name: "People" }).getAttribute("aria-current")).toBe("page");

  cleanup();
  forget();
  signedInApi(sampleUi);
  renderAt("/app/admin/people");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  expect(nav().queryByRole("button", { name: "People" })).toBeNull();
});

test("the status filter asks the API for that status", async () => {
  const seen = adminApi();
  renderAt("/app/admin/people");
  await screen.findByRole("table", { name: "People" });
  await userEvent.setup().click(screen.getByText("Deactivated"));
  await vi.waitFor(() => expect(seen.map((r) => new URL(r.url).search)).toEqual(["", "?status=deactivated"]));
});

/** What inviting `person` answers: them plus their one-time link (#169). */
const invited = (person: typeof PRIYA, token = "abc123") => ({
  ...person,
  status: "invited",
  invite_path: `/invite/pilot-local.${token}`,
  invite_expires_at: "2026-11-08T09:00:00Z",
  emailed: true,
});
const inviteLink = (scope: Pick<typeof screen, "findByRole">) =>
  scope.findByRole<HTMLInputElement>("textbox", { name: "Invite link", description: /^Works once, until .+\. We'll email it too; if it doesn't arrive, send them this link\.$/ });

test("inviting Priya, Legal L1, sends her department and level; a taken email shows under the field", async () => {
  let taken = true;
  const seen = adminApi({
    "POST /app/admin/users": () =>
      taken
        ? json(
            {
              type: "about:blank",
              title: "Conflict",
              status: 409,
              detail: "Email taken",
              request_id: "r",
              errors: [{ path: "/email", message: "Someone here already uses this email" }],
            },
            409,
          )
        : json(invited(PRIYA), 201),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Invite person" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Invite person" }));
  await user.type(dialog.getByLabelText(/Email/), "priya@pilot.demo");
  await user.type(dialog.getByLabelText(/Name/), "Priya");
  await user.click(dialog.getByRole("button", { name: "Add department" }));
  await user.selectOptions(dialog.getByLabelText("Department 1"), "legal");
  await user.click(dialog.getByRole("button", { name: "Send invite" }));
  expect(await dialog.findByText("Someone here already uses this email")).toBeDefined();

  taken = false;
  await user.click(dialog.getByRole("button", { name: "Send invite" }));
  const link = await inviteLink(dialog);
  expect(link.value).toBe(`${location.origin}/invite/pilot-local.abc123`);
  expect(screen.queryByText(/gets an email/)).toBeNull(); // no claim an email went out: it may not have
  await user.click(dialog.getByRole("button", { name: "Copy link" }));
  expect(await navigator.clipboard.readText()).toBe(link.value);
  await expectNoAxeViolations();
  const posted = await bodies(seen, "POST");
  expect(posted[1]).toEqual({ email: "priya@pilot.demo", name: "Priya", memberships: [{ department: "legal", level: 1, scope: "own" }] });

  await user.click(dialog.getByRole("button", { name: "Done" }));
  await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Invite person" })).toBeNull());
  await user.click(screen.getByRole("button", { name: "Invite person" })); // a fresh form, not the old link
  expect(within(await screen.findByRole("dialog", { name: "Invite person" })).queryByRole("textbox", { name: "Invite link" })).toBeNull();
});

test("issue 472: with email not set up, inviting someone says the email wasn't sent and offers the link", async () => {
  adminApi({ "POST /app/admin/users": () => json({ ...invited(PRIYA), emailed: false }, 201) });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Invite person" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Invite person" }));
  await user.type(dialog.getByLabelText(/Email/), "priya@pilot.demo");
  await user.type(dialog.getByLabelText(/Name/), "Priya");
  await user.click(dialog.getByRole("button", { name: "Send invite" }));
  expect(await dialog.findByRole("alert", { name: "The email wasn't sent" })).toBeDefined();
  await user.click(dialog.getByRole("button", { name: "Copy link" }));
  expect(await navigator.clipboard.readText()).toBe(`${location.origin}/invite/pilot-local.abc123`);
});

test("People flags whoever needs a department and who a release moved, and never sends `retired` back (#332)", async () => {
  const moved = { ...PRIYA, memberships: [{ department: "legal", level: 2, scope: "own", retired: false }], moved_in: 3 };
  const retired = {
    ...PRIYA,
    id: "0b4c6f2e-1111-4a2b-9c3d-0000000000cc",
    name: "Ravi",
    memberships: [{ department: "audit", level: 1, scope: "own", retired: true }],
    unassigned: true,
  };
  const seen = adminApi({
    "GET /app/admin/users": () => json([moved, retired]),
    [`PATCH /app/admin/users/${retired.id}`]: () => json(retired),
  });
  renderAt("/app/admin/people");
  const table = within(await screen.findByRole("table", { name: "People" }));
  expect(await table.findByText("Moved by release v3")).toBeDefined();
  expect(table.getAllByText("Needs a department")).toHaveLength(1);
  const user = userEvent.setup();
  await user.click(table.getByText("Ravi"));
  const drawer = within(await screen.findByRole("dialog", { name: "Ravi" }));
  expect(drawer.getByText(/audit L1 isn't in the live release/)).toBeDefined();
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "audit", level: 1, scope: "own" }] }]);
});

test("issue 333: Unassigned lists who has no live membership; a retired one is kept on save or removed", async () => {
  const asha = {
    ...PRIYA,
    id: "0b4c6f2e-1111-4a2b-9c3d-0000000000dd",
    name: "Asha",
    memberships: [{ department: "bd", level: 1, scope: "own", retired: true }],
    unassigned: true,
  };
  const gone = { ...asha, id: "0b4c6f2e-1111-4a2b-9c3d-0000000000ee", name: "Gita", status: "deactivated" };
  const seen = adminApi({
    "GET /app/admin/users": () => json([asha, gone, PRIYA]),
    "GET /app/admin/departments": () => json(DEPARTMENTS.filter((d) => d.key !== "bd")), // v2 has no bd
    [`PATCH /app/admin/users/${asha.id}`]: () => json(asha),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await within(await screen.findByRole("table", { name: "People" })).findByText("Priya");
  await user.click(screen.getByRole("radio", { name: "Unassigned" }));
  await vi.waitFor(() => expect(within(screen.getByRole("table", { name: "People" })).queryByText("Priya")).toBeNull());
  const table = within(screen.getByRole("table", { name: "People" }));
  expect(table.getByText("Asha")).toBeDefined();
  expect(table.queryByText("Gita")).toBeNull(); // deactivated: nobody to reassign
  await user.click(table.getByText("Asha"));
  const drawer = within(await screen.findByRole("dialog", { name: "Asha" }));
  expect(drawer.getByText("Not in the live release")).toBeDefined();
  expect(drawer.getByRole("button", { name: "Remove bd" })).toBeDefined();
  await expectNoAxeViolations();
  await user.click(drawer.getByRole("button", { name: "Add department" }));
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([
    {
      memberships: [
        { department: "bd", level: 1, scope: "own" },
        { department: "legal", level: 1, scope: "own" },
      ],
    },
  ]);
});

test("issue 333: removing a retired membership drops it from the save", async () => {
  const asha = {
    ...PRIYA,
    id: "0b4c6f2e-1111-4a2b-9c3d-0000000000dd",
    name: "Asha",
    memberships: [
      { department: "bd", level: 1, scope: "own", retired: true },
      { department: "legal", level: 1, scope: "own", retired: false },
    ],
  };
  const seen = adminApi({
    "GET /app/admin/users": () => json([asha]),
    "GET /app/admin/departments": () => json(DEPARTMENTS.filter((d) => d.key !== "bd")),
    [`PATCH /app/admin/users/${asha.id}`]: () => json(asha),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await within(await screen.findByRole("table", { name: "People" })).findByText("Asha"));
  const drawer = within(await screen.findByRole("dialog", { name: "Asha" }));
  expect(drawer.getAllByText("Not in the live release")).toHaveLength(1);
  await user.click(drawer.getByRole("button", { name: "Remove bd" }));
  expect(drawer.queryByText("Not in the live release")).toBeNull();
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own" }] }]);
});

test("moving Priya to L2, and deactivating her after a confirmation, PATCH her", async () => {
  const seen = adminApi({ [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA) });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await user.selectOptions(drawer.getByLabelText("Level in Legal"), "2");
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Priya" })).toBeNull());

  await user.click(await screen.findByText("Priya"));
  await user.click(within(await screen.findByRole("dialog", { name: "Priya" })).getByRole("button", { name: "Deactivate" }));
  const confirm = within(await screen.findByRole("dialog", { name: "Deactivate Priya?" }));
  await user.click(confirm.getByRole("button", { name: "Deactivate" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(2));
  expect(await bodies(seen, "PATCH")).toEqual([
    { memberships: [{ department: "legal", level: 2, scope: "own" }] },
    { status: "deactivated" },
  ]);
});

test("People assigns roles from GET /roles in the same PATCH, and hides them when the release has none (#230)", async () => {
  const seen = adminApi({
    "GET /app/admin/roles": () => json([{ key: "cfo", name: "CFO", department: null }]),
    [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await user.click(await drawer.findByLabelText("Roles", {}, { timeout: 4000 }));
  await user.click(await screen.findByRole("option", { name: "CFO", hidden: true }));
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own" }], roles: ["cfo"] }]);
});

test("a held role the release no longer has shows as removed and can be cleared, even with no roles left (#230)", async () => {
  const seen = adminApi({
    "GET /app/admin/users": () => json([{ ...PRIYA, roles: ["old"] }]),
    "GET /app/admin/roles": () => json([]),
    [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  expect(await drawer.findByText("old (removed)")).toBeDefined();
  await user.click(await drawer.findByLabelText("Roles"));
  await user.keyboard("{Backspace}");
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own" }], roles: [] }]);
});

// --- reporting managers and opt-in regions (issue 256) --------------------------------------------

const RAVI = { ...PRIYA, id: "0b4c6f2e-1111-4a2b-9c3d-0000000000cc", email: "ravi@pilot.demo", name: "Ravi", memberships: [] };
const NO_REGIONS = { regions: [], uses_managers: false, without_manager: 0 };

test("People has a Manager column and sets Priya's manager in her PATCH, with no Region column without regions", async () => {
  const seen = adminApi({
    "GET /app/admin/users": () => json([PRIYA, { ...RAVI, reports_to: PRIYA.id }]),
    "GET /app/admin/people-settings": () => json(NO_REGIONS),
    [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA),
  });
  renderAt("/app/admin/people");
  const table = await screen.findByRole("table", { name: "People" });
  expect(within(table).getByRole("columnheader", { name: /Manager/ })).toBeDefined();
  expect(within(table).queryByRole("columnheader", { name: /Region/ })).toBeNull();
  expect(screen.queryByText(/no manager$/)).toBeNull();
  const user = userEvent.setup();
  const named = await within(table).findAllByText("Priya"); // her row, and Ravi's manager
  expect(named).toHaveLength(2);
  await user.click(named[0] as HTMLElement);
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  expect(drawer.queryByLabelText(/Region in/)).toBeNull();
  await user.click(drawer.getByLabelText("Manager"));
  await user.click(await screen.findByRole("option", { name: "Ravi", hidden: true }));
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own" }], reports_to: RAVI.id }]);
});

test("with regions, People shows a Region column and per-membership region, and warns of people with no manager", async () => {
  const seen = adminApi({
    "GET /app/admin/users": () => json([{ ...PRIYA, memberships: [{ department: "legal", level: 1, scope: "own", region: "west" }] }]),
    "GET /app/admin/people-settings": () => json({ regions: [{ key: "west", name: "West" }, { key: "east", name: "East" }], uses_managers: true, without_manager: 3 }),
    [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA),
  });
  renderAt("/app/admin/people");
  expect(await screen.findByText("3 people have no manager")).toBeDefined();
  const table = await screen.findByRole("table", { name: "People" });
  expect(await within(table).findByRole("columnheader", { name: /Region/ })).toBeDefined();
  expect(within(table).getByText("West")).toBeDefined();
  const user = userEvent.setup();
  await user.click(within(table).getByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await user.selectOptions(drawer.getByLabelText("Region in Legal"), "east");
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own", region: "east" }] }]);
});

test("People gives a role that sees by region the region its holder has it for, in the same PATCH", async () => {
  const seen = adminApi({
    "GET /app/admin/users": () => json([{ ...PRIYA, roles: ["biz"], role_regions: {} }]),
    "GET /app/admin/people-settings": () => json({ regions: [{ key: "west", name: "West" }, { key: "east", name: "East" }], uses_managers: false, without_manager: 0 }),
    "GET /app/admin/roles": () => json([{ key: "biz", name: "Business admin", department: null, sees: { region_from: "zone" }, may: [], read_only: false }]),
    [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await user.selectOptions(await drawer.findByLabelText("Business admin: region", {}, { timeout: 4000 }), "west");
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own" }], roles: ["biz"], role_regions: { biz: "west" } }]);
});

test("People leaves out the region of a role that no longer sees by region, so the person can be saved", async () => {
  const biz = { key: "biz", name: "Business admin", department: null, sees: { region_from: "zone" }, may: [], read_only: false };
  const seen = adminApi({
    "GET /app/admin/users": () => json([{ ...PRIYA, roles: ["biz", "cfo"], role_regions: { biz: "west", cfo: "west" } }]),
    "GET /app/admin/people-settings": () => json({ regions: [{ key: "west", name: "West" }], uses_managers: false, without_manager: 0 }),
    "GET /app/admin/roles": () => json([biz, { ...biz, key: "cfo", name: "CFO", sees: null }]),
    [`PATCH /app/admin/users/${PRIYA.id}`]: () => json(PRIYA),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await drawer.findByLabelText("Business admin: region", {}, { timeout: 4000 });
  await user.click(drawer.getByRole("button", { name: "Save" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "PATCH")).toHaveLength(1));
  expect(await bodies(seen, "PATCH")).toEqual([{ memberships: [{ department: "legal", level: 1, scope: "own" }], roles: ["biz", "cfo"], role_regions: { biz: "west" } }]);
});

test("without roles in the release, the person editor has no Roles field", async () => {
  adminApi({ "GET /app/admin/roles": () => json([]) });
  renderAt("/app/admin/people");
  await userEvent.setup().click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await drawer.findByLabelText("Level in Legal");
  expect(drawer.queryByRole("textbox", { name: "Roles" })).toBeNull();
});

test("resending an invite POSTs only the email and name, so an unsaved level stays unsaved, and shows the new link", async () => {
  const seen = adminApi({
    "GET /app/admin/users": () => json([{ ...PRIYA, status: "invited" }]),
    "POST /app/admin/users": () => json(invited(PRIYA, "new456"), 201),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await user.selectOptions(drawer.getByLabelText("Level in Legal"), "2"); // not saved
  await user.click(drawer.getByRole("button", { name: "Resend invite" }));
  expect((await inviteLink(drawer)).value).toBe(`${location.origin}/invite/pilot-local.new456`);
  expect(screen.queryByText(/gets a new email/)).toBeNull();
  expect(await bodies(seen, "POST")).toEqual([{ email: PRIYA.email, name: "Priya" }]); // the API keeps her saved L1
  expect(seen.filter((r) => r.method === "PATCH")).toEqual([]);
  await expectNoAxeViolations();
});

test("a resend the API refuses says why; a pending client admin has no Resend invite here", async () => {
  const deputy = { ...PRIYA, id: "0b4c6f2e-1111-4a2b-9c3d-0000000000cc", email: "deputy@pilot.demo", name: "Deputy", is_client_admin: true, memberships: [] };
  adminApi({
    "GET /app/admin/users": () => json([{ ...PRIYA, status: "invited" }, { ...deputy, status: "invited" }]),
    "POST /app/admin/users": () =>
      json(
        { type: "about:blank", title: "Conflict", status: 409, detail: "Email taken", request_id: "r", errors: [{ path: "/email", message: "Someone here already uses this email" }] },
        409,
      ),
  });
  renderAt("/app/admin/people");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Priya"));
  const drawer = within(await screen.findByRole("dialog", { name: "Priya" }));
  await user.click(drawer.getByRole("button", { name: "Resend invite" })); // she accepted meanwhile
  expect(await screen.findByText("Someone here already uses this email")).toBeDefined();
  expect(drawer.queryByRole("textbox", { name: "Invite link" })).toBeNull();

  await user.click(drawer.getByRole("button", { name: "Close" }));
  await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Priya" })).toBeNull());
  await user.click(screen.getByText("Deputy"));
  const admin = within(await screen.findByRole("dialog", { name: "Deputy" }));
  expect(admin.queryByRole("button", { name: "Resend invite" })).toBeNull(); // the owner renews it
});

// --- change requests (S2-24a) ---------------------------------------------------------------------

const TARGETS = {
  forms: [
    {
      id: "start",
      title: "Site",
      fields: [
        { key: "city", label: "City", type: "text" },
        { key: "store_model", label: "Store model", type: "select" },
      ],
    },
    { id: "bd_upload_loi", title: "Upload LOI", fields: [{ key: "loi_file", label: "LOI", type: "document" }] },
  ],
  field_types: ["text", "number", "select", "document"],
};
const STATE_AND_DISTRICT = {
  kind: "add_field",
  form: "start",
  fields: [
    { label: "State", type: "text", options: [] },
    { label: "District", type: "text", options: [] },
  ],
};
const REQUESTED = { note: null, review_note: null, shipped_in_version: null, created_at: "2026-11-02T09:00:00Z", updated_at: "2026-11-02T09:00:00Z" };
const REQUESTS = [
  { ...REQUESTED, id: "c2", kind: "add_field", payload: STATE_AND_DISTRICT, status: "submitted" },
  { ...REQUESTED, id: "c1", kind: "rename_field_label", payload: { kind: "rename_field_label", field: "city", label: "Town" }, status: "rejected", review_note: "Reports group by City" },
  { ...REQUESTED, id: "c0", kind: "add_field", payload: { kind: "add_field", form: "start" }, status: "shipped", shipped_in_version: 2 }, // stored under older rules
];

/** A client admin with the change-request API; returns the change-request calls it saw. */
function changesApi(routes: Record<string, Handler> = {}): Request[] {
  return adminApi({
    "GET /app/admin/change-requests": () => json(REQUESTS),
    "GET /app/admin/change-requests/targets": () => json(TARGETS),
    ...routes,
  });
}

async function openRequestForm() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Request a change" }));
  return { user, dialog: within(await screen.findByRole("dialog", { name: "Request a change" })) };
}

test("a client admin's Change requests page lists each request with its status and review note", async () => {
  changesApi();
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await userEvent.setup().click(nav().getByRole("button", { name: "Change requests" }));
  const table = await screen.findByRole("table", { name: "Change requests" });
  expect(await within(table).findByText("Site: add State (text), District (text)")).toBeDefined();
  expect(within(table).getByText("Rename City to Town")).toBeDefined();
  expect(within(table).getByText("Rejected")).toBeDefined();
  expect(within(table).getByText("Reports group by City")).toBeDefined();
  expect(within(table).getByText("Add fields to a form")).toBeDefined();
  expect(within(table).getByText("Shipped in v2")).toBeDefined(); // the release that carries it (#46)

  cleanup();
  forget();
  signedInApi(sampleUi);
  renderAt("/app/admin/change-requests");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  expect(nav().queryByRole("button", { name: "Change requests" })).toBeNull();
});

test("older change requests load a page at a time", async () => {
  const page = (offset: number, n: number) =>
    Array.from({ length: n }, (_, i) => ({ ...REQUESTS[1], id: `r${offset + i}` }));
  const seen = changesApi({
    "GET /app/admin/change-requests": (req) => {
      const offset = Number(new URL(req.url).searchParams.get("offset") ?? 0);
      return json(offset === 0 ? page(0, 100) : page(99, 4)); // a new request shifted r99 down
    },
  });
  renderAt("/app/admin/change-requests");
  const table = await screen.findByRole("table", { name: "Change requests" });
  await vi.waitFor(() => expect(within(table).getAllByText("Rename City to Town")).toHaveLength(100));
  await userEvent.setup().click(screen.getByRole("button", { name: "Load older requests" }));
  await vi.waitFor(() => expect(within(table).getAllByText("Rename City to Town")).toHaveLength(103));
  expect(screen.queryByRole("button", { name: "Load older requests" })).toBeNull(); // a short page is the end
  const lists = seen.filter((r) => r.method === "GET" && new URL(r.url).pathname === "/app/admin/change-requests");
  expect(lists.map((r) => new URL(r.url).search)).toEqual(["?limit=100&offset=0", "?limit=100&offset=100"]);
});

test("asking for State and District on the site form POSTs one add_field request with both", async () => {
  const seen = changesApi({ "POST /app/admin/change-requests": () => json(REQUESTS[0], 201) });
  renderAt("/app/admin/change-requests");
  const { user, dialog } = await openRequestForm();
  await user.selectOptions(dialog.getByLabelText(/^Form/), "start");
  await user.type(dialog.getByLabelText(/^Field 1/), "State");
  await user.click(dialog.getByRole("button", { name: "Add another field" }));
  await user.type(dialog.getByLabelText(/^Field 2/), "District");
  await user.type(dialog.getByLabelText(/^Note/), "For the GST registration");
  await user.click(dialog.getByRole("button", { name: "Send request" }));
  await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Request a change" })).toBeNull());
  expect(await bodies(seen, "POST")).toEqual([{ payload: STATE_AND_DISTRICT, note: "For the GST registration" }]);
});

test("renaming City sends its field key; a target the release lacks shows under the selector", async () => {
  const refused = {
    type: "about:blank",
    title: "Unprocessable Content",
    status: 422,
    detail: "The request names something the published release doesn't have",
    request_id: "r",
    errors: [{ path: "/payload/field", message: "city isn't a field in the published release" }],
  };
  const seen = changesApi({ "POST /app/admin/change-requests": () => json(refused, 422) });
  renderAt("/app/admin/change-requests");
  const { user, dialog } = await openRequestForm();
  await user.selectOptions(dialog.getByLabelText(/^What do you need/), "add_select_option");
  const choices = (dialog.getByLabelText(/^Field/) as HTMLSelectElement).options;
  expect([...choices].map((o) => o.value)).toEqual(["", "store_model"]); // only lists take choices

  await user.selectOptions(dialog.getByLabelText(/^What do you need/), "rename_field_label");
  await user.selectOptions(dialog.getByLabelText(/^Field/), "city");
  await user.type(dialog.getByLabelText(/^New name/), "Town");
  await user.click(dialog.getByRole("button", { name: "Send request" }));
  expect(await dialog.findByText("city isn't a field in the published release")).toBeDefined();
  await user.click(dialog.getByRole("button", { name: "Send request" }));
  await vi.waitFor(() => expect(seen.filter((r) => r.method === "POST")).toHaveLength(2));
  const sent = { payload: { kind: "rename_field_label", field: "city", label: "Town" }, note: null };
  expect(await bodies(seen, "POST")).toEqual([sent, sent]);
  const keys = seen.filter((r) => r.method === "POST").map((r) => r.headers.get("Idempotency-Key"));
  expect(keys[0]).toMatch(/^[0-9a-f-]{36}$/);
  expect(keys[1]).toBe(keys[0]); // a resend from the same form can't store the request twice
});

test("the assistant drafts requests from a description and the admin sends each one (#63)", async () => {
  const required = { kind: "set_required", field: "city", required: true };
  const drafts = [
    { payload: STATE_AND_DISTRICT, note: "For the GST registration" },
    { payload: required, note: null },
  ];
  const seen = changesApi({
    "POST /app/admin/change-requests/draft": () => json({ drafts, reply: "Two requests." }),
    "POST /app/admin/change-requests": () => json(REQUESTS[0], 201),
  });
  renderAt("/app/admin/change-requests");
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText(/^Describe what you need/), "State and District on sites; City always");
  await user.click(screen.getByRole("button", { name: "Draft requests" }));

  const drafted = within(await screen.findByRole("region", { name: "Drafted requests" }));
  expect(drafted.getByText("Two requests.")).toBeDefined();
  expect(drafted.getByText("Site: add State (text), District (text)")).toBeDefined();
  expect(drafted.getByText("For the GST registration")).toBeDefined();
  expect(drafted.getByText("Make City required")).toBeDefined();
  expect(seen.filter((r) => r.method === "POST")).toHaveLength(1); // nothing is sent until the admin says so

  await user.click(drafted.getByRole("button", { name: "Send: Make City required" }));
  await vi.waitFor(() => expect(drafted.queryByText("Make City required")).toBeNull());
  expect(drafted.getByText("Site: add State (text), District (text)")).toBeDefined(); // still to check
  const [, sent] = seen.filter((r) => r.method === "POST");
  expect(sent?.headers.get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/);
  expect(await bodies(seen, "POST")).toEqual([
    { text: "State and District on sites; City always" },
    { payload: required, note: null },
  ]);
});

test("/invite/:token sets the password and opens the app", async () => {
  const sent: unknown[] = [];
  api({
    "POST /auth/invite/accept": async (r) => {
      sent.push(await r.json());
      return json(TOKEN);
    },
    "GET /app/me": (r) => (r.headers.get("authorization") === "Bearer t1" ? json(ME) : problem(401, "Sign in again")),
    "GET /app/ui": () => json(sampleUi),
  });
  renderAt("/invite/pilot-local.abc123");
  await userEvent.setup().type(await screen.findByLabelText(/New password/), "a-long-enough-password{Enter}");
  expect(await screen.findByRole("region", { name: "task_inbox" })).toBeDefined();
  expect(sent).toEqual([{ token: "pilot-local.abc123", password: "a-long-enough-password" }]);
});

test("an expired invite link says so", async () => {
  api({ "POST /auth/invite/accept": () => problem(404, "This invite link is invalid or has expired") });
  renderAt("/invite/pilot-local.old");
  await userEvent.setup().type(await screen.findByLabelText(/New password/), "a-long-enough-password{Enter}");
  expect(await screen.findByText(/invalid or has expired/)).toBeDefined();
});

test("an accept failure blames the password only when the API refused the password", async () => {
  let refused = false;
  api({
    "POST /auth/invite/accept": () =>
      refused
        ? json(
            {
              type: "about:blank",
              title: "Unprocessable Content",
              status: 422,
              detail: "Some values are not valid",
              request_id: "r",
              errors: [{ path: "/password", message: "String should have at least 12 characters" }],
            },
            422,
          )
        : problem(502, "The process engine could not handle the request"),
  });
  renderAt("/invite/pilot-local.abc123");
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText(/New password/), "a-long-enough-password{Enter}");
  expect(await screen.findByText(/Try again, or ask your administrator/)).toBeDefined();
  expect(screen.queryByText(/Choose a password/)).toBeNull();

  refused = true;
  await user.click(screen.getByRole("button", { name: "Set password" }));
  expect(await screen.findByText("Choose a password of at least 12 characters.")).toBeDefined();
});

// --- appearance follows the user (#93) ------------------------------------------------------------

const scheme = () => document.documentElement.getAttribute("data-mantine-color-scheme");
const saved = (preferences: object) => ({ "GET /app/me": () => json({ ...ME, preferences }) });

test("dark + copper picked in another browser apply here, over this browser's older choice", async () => {
  localStorage.setItem(schemeStorageKey(ME.id), "light");
  localStorage.setItem(accentStorageKey(ME.id), "plum");
  signedInApi(sampleUi, saved({ color_scheme: "dark", accent: "copper" }));
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  expect([scheme(), primary()]).toEqual(["dark", "copper"]);
  // and the next load's pre-paint script starts from them
  expect(localStorage.getItem(schemeStorageKey(ME.id))).toBe("dark");
  expect(localStorage.getItem(accentStorageKey(ME.id))).toBe("copper");
});

/** One pick per render: jsdom has no layout, so the popover hides itself after the first. */
async function pick(name: string) {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Appearance" }));
  await user.click(await screen.findByRole("button", { name }));
}

test("a pick in the appearance menu is saved to the server", async () => {
  const sent: unknown[] = [];
  signedInApi(sampleUi, {
    "PUT /app/me/preferences": async (r) => {
      sent.push(await r.json());
      return json({ color_scheme: null, accent: "copper" });
    },
  });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await pick("Accent: Copper");
  await vi.waitFor(() => expect(sent).toEqual([{ accent: "copper" }]));
  expect(primary()).toBe("copper");
});

test("the background behind every page is the client's until a person picks theirs, which is saved", async () => {
  const sent: unknown[] = [];
  signedInApi(
    { ...sampleUi, client: { ...sampleUi.client, backdrop: { kind: "light_rays", speed: "lively" } } },
    {
      "PUT /app/me/preferences": async (r) => {
        sent.push(await r.json());
        return json({});
      },
    },
  );
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  const drawn = async () => (await screen.findByTestId("app-backdrop")).querySelector(".zk-back")?.getAttribute("data-kind");
  expect(await drawn()).toBe("light_rays");
  await pick("Background: Ripple");
  await vi.waitFor(() => expect(sent).toEqual([{ backdrop: { kind: "ripple", speed: "lively" } }]));
  expect(await drawn()).toBe("ripple");
});

test("a person who picked no background has none, though the client does", async () => {
  signedInApi({ ...sampleUi, client: { ...sampleUi.client, backdrop: { kind: "light_rays" } } }, saved({ backdrop: "none" }));
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(screen.queryByTestId("app-backdrop")).toBeNull();
});

test("a pick the server refuses still applies here, and says it wasn't saved", async () => {
  signedInApi(sampleUi, { "PUT /app/me/preferences": () => problem(500, "Boom") });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await pick("Accent: Plum");
  expect(await screen.findByText(/couldn't save your appearance to your account yet/)).toBeDefined();
  expect(primary()).toBe("plum");
});

const UNSYNCED = `zm:appearance-unsynced:${ME.id}`;
const refocus = () => window.dispatchEvent(new Event("visibilitychange")); // TanStack refetches /app/me

test("a pick that couldn't be saved survives the next /app/me, and a later retry saves it", async () => {
  const server = { color_scheme: null, accent: "copper" }; // saved from another device
  let up = false;
  const sent: unknown[] = [];
  signedInApi(sampleUi, {
    "GET /app/me": () => json({ ...ME, preferences: server }),
    "PUT /app/me/preferences": async (r) => {
      const body = (await r.json()) as object;
      sent.push(body);
      if (!up) return problem(503, "Down");
      Object.assign(server, body);
      return json(server);
    },
  });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await pick("Accent: Plum");
  await screen.findByText(/couldn't save your appearance/);

  refocus(); // still down: the server's copper must not replace plum here
  await vi.waitFor(() => expect(sent).toHaveLength(2));
  expect(localStorage.getItem(accentStorageKey(ME.id))).toBe("plum");
  expect(localStorage.getItem(UNSYNCED)).toBe("accent");

  up = true;
  refocus();
  await vi.waitFor(() => expect(localStorage.getItem(UNSYNCED)).toBeNull());
  expect(sent).toEqual([{ accent: "plum" }, { accent: "plum" }, { accent: "plum" }]);
  expect(server.accent).toBe("plum");
});

test("a pick made on another device, or in another tab, reaches a page that is already open", async () => {
  const server: Record<string, unknown> = { accent: "copper", backdrop: { kind: "ripple" } };
  signedInApi(sampleUi, { "GET /app/me": () => json({ ...ME, preferences: server }) });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  const drawn = () => screen.queryByTestId("app-backdrop")?.querySelector(".zk-back")?.getAttribute("data-kind");
  await vi.waitFor(() => expect(drawn()).toBe("ripple"));
  Object.assign(server, { accent: "plum", backdrop: { kind: "light_rays" } });
  refocus();
  await vi.waitFor(() => expect([primary(), drawn()]).toEqual(["plum", "light_rays"]));
  // the browser tells this tab of another's pick itself
  const key = accentStorageKey(ME.id);
  localStorage.setItem(key, "teal");
  window.dispatchEvent(new StorageEvent("storage", { key, newValue: "teal", storageArea: localStorage }));
  await vi.waitFor(() => expect(primary()).toBe("teal"));
});

test("a choice this browser kept from before #93 is uploaded when the server has none", async () => {
  localStorage.setItem(accentStorageKey(ME.id), "plum");
  const sent: unknown[] = [];
  signedInApi(sampleUi, {
    "PUT /app/me/preferences": async (r) => {
      sent.push(await r.json());
      return json({ color_scheme: null, accent: "plum" });
    },
  });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await vi.waitFor(() => expect(sent).toEqual([{ accent: "plum" }])); // no scheme: none was picked here
  expect(primary()).toBe("plum");
});

test("a saved accent this shell doesn't know (neon) falls back to the client's, with a warning", async () => {
  const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  signedInApi(sampleUi, saved({ color_scheme: null, accent: "neon" })); // the client's accent is teal
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  expect(primary()).toBe("teal");
  expect(warn).toHaveBeenCalledWith(expect.stringContaining('unknown accent "neon"'));
  warn.mockRestore();
});

const STUDIO = {
  persona: "legal:1",
  role: "Legal L1",
  personas: [
    { key: "legal:1", label: "Legal L1" },
    { key: "management:2", label: "Management L2" },
    { key: "initiator", label: "Initiator only" },
  ],
  release: "draft",
  seed: 0,
  placeholder_brand: true,
};

test("/preview#<token> shows the draft as Legal L1 under a banner; Sites and a Site page draw from fixture cases (#42)", async () => {
  Object.assign(blocks, { case_table: realBlocks.case_table, case_header: realBlocks.case_header });
  try {
    const asPreview = (body: unknown) => (r: Request) =>
      r.headers.get("authorization") === "Bearer p1" ? json(body) : problem(401, "Sign in again");
    const calls = api({
      "GET /app/me": asPreview({ ...ME, id: "00000000-0000-0000-0000-000000000000", email: "", name: "Legal L1", preview: true, preview_as: STUDIO }),
      "GET /app/ui": asPreview(sampleUi),
      "GET /app/tasks": asPreview([]),
      "GET /app/cases": asPreview(sampleCases),
      "GET /app/cases/MX-0001": asPreview(sampleCase()),
    });
    const banner = "Preview — draft of Matrix Retail as Legal L1";
    localStorage.setItem(accentStorageKey(ME.id), "copper"); // an earlier user's pick is not uploaded as the preview's

    renderAt("/preview#p1");
    expect(await screen.findByText(banner)).toBeDefined();
    expect(nav().getByText("Legal")).toBeDefined();

    cleanup();
    renderAt("/app/legal");
    const table = await screen.findByRole("table", { name: "Sites" });
    expect(await within(table).findByText("Indiranagar")).toBeDefined();
    expect(screen.getByText(banner)).toBeDefined();

    cleanup();
    renderAt("/app/cases/MX-0001");
    expect(await screen.findByRole("heading", { level: 1, name: "Indiranagar" })).toBeDefined();
    expect(screen.getByText(banner)).toBeDefined();

    // leaving forgets the preview token only: no /auth/logout, which would revoke the refresh
    // cookie of a real client user signed in in this browser
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Account: Legal L1" }));
    expect(screen.queryByRole("menuitem", { name: "Sign out" })).toBeNull();
    await user.click(await screen.findByRole("menuitem", { name: "Exit preview" }));
    expect(await screen.findByLabelText(/Workspace code/)).toBeDefined();

    // the token is the whole session: no refresh cookie is used, and nothing is written
    expect(calls).not.toContain("POST /auth/refresh");
    expect(calls.filter((c) => !c.startsWith("GET "))).toEqual([]);
  } finally {
    Object.assign(blocks, { case_table: testBlocks.case_table, case_header: testBlocks.case_header });
  }
});

test("S3-42: the banner switches the persona with no new link, and the look applies to the preview only", async () => {
  const asked: (string | null)[] = [];
  const me = (r: Request) => {
    asked.push(r.headers.get("x-preview-as"));
    const persona = r.headers.get("x-preview-as") ?? "legal:1";
    const role = persona === "management:2" ? "Management L2" : "Legal L1";
    return json({ ...ME, email: "", name: "Asha Rao", preview: true, preview_as: { ...STUDIO, persona, role } });
  };
  api({ "GET /app/me": me, "GET /app/ui": () => json(sampleUi), "GET /app/tasks": () => json([]), "GET /app/cases": () => json(sampleCases) });
  renderAt("/preview?theme=espresso&scheme=dark#p1");
  expect(await screen.findByText("Preview — draft of Matrix Retail as Legal L1")).toBeDefined();
  expect(document.documentElement.getAttribute("data-mantine-color-scheme")).toBe("dark");
  expect((screen.getByLabelText("Look") as HTMLSelectElement).value).toBe("espresso");
  expect(screen.getByText(/Logo: placeholder/)).toBeDefined();

  const user = userEvent.setup();
  await user.selectOptions(screen.getByLabelText("Persona"), "management:2");
  expect(await screen.findByText("Preview — draft of Matrix Retail as Management L2")).toBeDefined();
  expect(asked).toContain("management:2");
  await user.selectOptions(screen.getByLabelText("Look"), "quartz");
  expect((screen.getByLabelText("Look") as HTMLSelectElement).value).toBe("quartz");
  expect(localStorage.getItem(DEFAULT_SCHEME_KEY)).toBeNull(); // nothing of the preview's look is kept
});

test("S3-42: /preview reads the compare grid's persona, seed, release and look; anything malformed is left out", async () => {
  const { previewAskFrom } = await import("./session");
  expect(previewAskFrom("?as=legal:2&seed=3&release=live&theme=espresso&accent=blue&scheme=light")).toEqual({
    as: "legal:2",
    seed: 3,
    release: "live",
    look: { theme: "espresso", accent: "blue", scheme: "light" },
  });
  expect(previewAskFrom("?as=initiator")).toEqual({ as: "initiator" });
  expect(previewAskFrom("?as=legal:2%40west%2Blegal_head")).toEqual({ as: "legal:2@west+legal_head" });
  // a persona holding several department levels and roles, or only a role
  expect(previewAskFrom(`?as=${encodeURIComponent("legal:2,design:2@west+cfo+audit")}`)).toEqual({ as: "legal:2,design:2@west+cfo+audit" });
  expect(previewAskFrom(`?as=${encodeURIComponent("+cfo")}`)).toEqual({ as: "+cfo" });
  expect(previewAskFrom(`?as=${encodeURIComponent("legal:2,")}`)).toEqual({});
  expect(previewAskFrom("?as=Legal%20L1&seed=-1&release=v2&scheme=sepia")).toEqual({});
});

test("S3-42: only the owner console may frame the client app", () => {
  const [config] = Object.values(import.meta.glob<string>("../vercel.json", { query: "?raw", import: "default", eager: true }));
  const headers = (JSON.parse(config ?? "{}") as { headers: { source: string; headers: { key: string; value: string }[] }[] }).headers;
  const csp = headers.find((h) => h.source === "/(.*)")?.headers.find((h) => h.key === "Content-Security-Policy")?.value;
  expect(csp).toBe("frame-ancestors https://test-console.retailexpansion.in https://console.retailexpansion.in");
});

/** A draft served to a preview: `ui()` is its app now, or why it can't be drawn. */
function drafted(ui: () => AppUi | string, more: Record<string, Handler> = {}) {
  const read = (body: unknown) => (r: Request) => {
    if (r.headers.get("authorization") !== `Bearer ${held.token}`) return problem(401, "Sign in again");
    const now = ui();
    return typeof now === "string" ? problem(422, now) : json(body === "ui" ? now : body);
  };
  const held = { token: "p1" };
  const calls = api({
    "GET /app/me": read({ ...ME, email: "", name: "Legal L1", preview: true, preview_as: STUDIO }),
    "GET /app/ui": read("ui"),
    "GET /app/tasks": read([]),
    "GET /app/cases": read(sampleCases),
    "GET /app/cases/MX-0001": read(sampleCase()),
    ...more,
  });
  return { calls, held };
}
const digested = (digest: string, over: Partial<AppUi> = {}): AppUi => ({ ...sampleUi, ...over, release: { ...sampleUi.release, digest } });
const without = (key: string): AppUi => digested("d2", { pages: sampleUi.pages.filter((p) => p.key !== key), nav: sampleUi.nav.filter((n) => n.page !== key) });
const lettime = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
/** A message as the console's frame would send it. */
const told = (data: unknown, origin = "http://localhost:5174", source: Window | null = window.parent) => act(() => void window.dispatchEvent(new MessageEvent("message", { data, origin, source })));

describe("issue 740: a live preview", () => {
  beforeEach(() => void vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => void vi.useRealTimers());

  test("follows an edit on the same page, and asks for nothing else while the draft is the same", async () => {
    let now = digested("d1");
    const { calls } = drafted(() => now);
    renderAt("/preview?open=page:legal#p1");
    await screen.findByText("Preview — draft of Matrix Retail as Legal L1");
    expect(nav().getByText("Legal").closest("[aria-current]")).not.toBeNull();
    calls.length = 0;
    await lettime(9000);
    expect(new Set(calls)).toEqual(new Set(["GET /app/ui"]));
    now = digested("d2", { nav: sampleUi.nav.map((n) => (n.page === "legal" ? { ...n, label: "Law" } : n)) });
    await lettime(3500);
    expect(nav().getByText("Law").closest("[aria-current]")).not.toBeNull();
    expect(calls).toContain("GET /app/tasks"); // an edit may change those too
  });

  test("takes the newly signed logo links of the same draft before the old ones end", async () => {
    let n = 0;
    drafted(() => digested("d1", { client: { ...sampleUi.client, brand: { ...sampleUi.client.brand, mark_url: `https://files.example/mark.png?signed=${++n}` } as AppUi["client"]["brand"] } }));
    renderAt("/preview?open=page:legal#p1");
    await screen.findByText("Preview — draft of Matrix Retail as Legal L1");
    const icon = () => document.head.querySelector<HTMLLinkElement>('link[rel="icon"][href*="signed="]')?.href;
    const first = icon();
    expect(first).toBeDefined();
    await lettime(60_000);
    expect(icon()).toBe(first); // not drawn again for nothing
    await lettime(31 * 60_000);
    expect(icon()).not.toBe(first);
  });

  test("keeps the last good page and says why while the draft can't be drawn", async () => {
    let now: AppUi | string = digested("d1");
    drafted(() => now);
    renderAt("/preview?open=page:legal#p1");
    await screen.findByText("Preview — draft of Matrix Retail as Legal L1");
    now = "stage 'empty_one' has no steps: add at least one";
    await lettime(3500);
    expect(screen.getByText(/this is how it last was: stage 'empty_one' has no steps/)).toBeDefined();
    expect(nav().getByText("Legal")).toBeDefined();
    now = digested("d3");
    await lettime(3500);
    expect(screen.queryByText(/how it last was/)).toBeNull();
  });

  test("opened on a draft that can't be drawn yet, it says why and opens by itself after the next good edit", async () => {
    let now: AppUi | string = "stage 'empty_one' has no steps: add at least one";
    const { calls } = drafted(() => now);
    renderAt("/preview#p1");
    expect(await screen.findByText(/stage 'empty_one' has no steps/)).toBeDefined();
    now = digested("d1");
    await lettime(3500);
    expect(await screen.findByText("Preview — draft of Matrix Retail as Legal L1")).toBeDefined();
    expect(calls).not.toContain("POST /auth/refresh");
  });

  test("goes to the first page and says so when an edit takes its page away", async () => {
    let now = digested("d1");
    drafted(() => now);
    renderAt("/preview?open=page:legal#p1");
    await screen.findByText("Preview — draft of Matrix Retail as Legal L1");
    now = without("legal");
    await lettime(3500);
    expect(await screen.findByText('"Legal" was taken out of the draft, so this is its first page.')).toBeDefined();
    expect(screen.queryByText("Page not found")).toBeNull();
  });

  test("ends with its token, says so, and goes on with the next one from the console alone", async () => {
    const { calls, held } = drafted(() => digested("d1"));
    renderAt("/preview?open=page:legal#p1");
    await screen.findByText("Preview — draft of Matrix Retail as Legal L1");
    held.token = "p2"; // the old one is refused from here on
    await lettime(3500);
    expect(await screen.findByRole("heading", { name: "This preview has ended" })).toBeDefined();
    await expectNoAxeViolations();
    const next = { type: "zm:preview-token", token: "p2" };
    told(next, "https://elsewhere.example"); // another address
    told(next, undefined, null); // another window
    told({ type: "something", token: "p2" });
    await lettime(500);
    expect(screen.getByRole("heading", { name: "This preview has ended" })).toBeDefined();
    told(next);
    await lettime(500);
    expect(await screen.findByText("Preview — draft of Matrix Retail as Legal L1")).toBeDefined();
    expect(nav().getByText("Legal").closest("[aria-current]")).not.toBeNull();
    expect(calls).not.toContain("POST /auth/refresh");
  });

  test("a reload is an ended preview, never the session of whoever is signed in here", async () => {
    const { calls } = drafted(() => digested("d1"));
    sessionStorage.setItem("zm:preview", "{}"); // what a reload leaves
    renderAt("/app/legal");
    expect(await screen.findByRole("heading", { name: "This preview has ended" })).toBeDefined();
    expect(calls).toEqual([]);
  });

  test("shows each block's name and place, and a press copies it and opens nothing", async () => {
    drafted(() => digested("d1"));
    const copied = vi.fn(async () => undefined);
    renderAt("/preview?open=page:legal#p1");
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    vi.spyOn(navigator.clipboard, "writeText").mockImplementation(copied);
    await user.click(await screen.findByRole("switch", { name: "Show block names" }));
    const [first] = await screen.findAllByRole("button", { name: /^Copy the name of / });
    expect((first as HTMLElement).parentElement?.querySelector("[inert]")).not.toBeNull(); // what it covers takes no key either
    await expectNoAxeViolations();
    await user.click(first as HTMLElement);
    expect(copied).toHaveBeenCalledWith(expect.stringMatching(/^Legal page, (top|main|side), 1st: /));
  });
});

test("issue 740: a link opens a step's form on a sample case where it is open, and a start form", async () => {
  const task = { ...sampleTask.task, id: "dd~MX-0001", case_code: "MX-0001" };
  const steps: (string | null)[] = [];
  const { calls } = drafted(() => digested("d1"), {
    "GET /app/tasks": (r) => {
      steps.push(r.headers.get("x-preview-step"));
      return json(r.headers.get("x-preview-step") === "dd" ? [task] : []); // the sample data has one case for it
    },
    "GET /app/tasks/dd~MX-0001": () => json(sampleTask),
  });
  renderAt("/preview?as=legal:1&open=step:dd#p1");
  await waitFor(() => expect(calls).toContain("GET /app/cases/MX-0001"));
  expect(steps.at(-1)).toBe("dd"); // and every later read, the case's page too, has that case
  cleanup();
  drafted(() => digested("d1", { flows: startableUi.flows }));
  renderAt("/preview?open=start:store_launch#p1");
  expect(await screen.findByRole("dialog", { name: "New Site" })).toBeDefined();
  cleanup();
  const { screenPath } = await import("./screens");
  expect(["page:legal", "case:a", "//evil.example", "page:../x", null].map(screenPath)).toEqual(["/app/legal", "/app/open/case/a", "/app", "/app", "/app"]);
});

test("issue 740: an address says which screen a preview shows", async () => {
  const { shownAt } = await import("./PreviewAt");
  const of = (address: string) => {
    const url = new URL(address, "http://x");
    return shownAt(url.pathname, url.search, "home");
  };
  expect(of("/app")).toEqual({ screen: "page:home" });
  expect(of("/app/legal")).toEqual({ screen: "page:legal" });
  expect(of("/app/open/start/store_launch")).toEqual({ screen: "start:store_launch" });
  expect(of("/app/open/step/dd")).toEqual({ screen: null }); // still looking for a sample
  expect(of("/app/cases/MX-0001?tab=tasks&task=dd~MX-0001")).toEqual({ screen: "step:dd" });
  expect(of("/app/cases/MX-0001?tab=overview")).toEqual({ code: "MX-0001" });
});

test("issue 740: a preview in the console's frame says what it shows, once it is drawn", async () => {
  const post = vi.fn();
  const parent = vi.spyOn(window, "parent", "get").mockReturnValue({ postMessage: post } as unknown as Window);
  drafted(() => digested("d1"));
  renderAt("/preview?open=page:legal#p1");
  await waitFor(() => expect(post).toHaveBeenLastCalledWith({ type: "zm:preview-at", screen: "page:legal", as: expect.any(String) as string, draft: "d1" }, "http://localhost:5174"));
  cleanup();
  parent.mockRestore();
});

test("issue 740: a link opened while the draft can't be read says so, and opens once it can", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const task = { ...sampleTask.task, id: "dd~MX-0001", case_code: "MX-0001" };
    let broken = true;
    const { calls } = drafted(() => digested("d1"), {
      "GET /app/tasks": () => (broken ? json({ type: "about:blank", title: "x", status: 422, detail: "stage 'empty_one' has no steps", request_id: "r", errors: null }, 422) : json([task])),
      "GET /app/tasks/dd~MX-0001": () => json(sampleTask),
    });
    renderAt("/preview?as=legal:1&open=step:dd#p1");
    expect(await screen.findByText(/It opens here once the draft can be drawn: stage 'empty_one' has no steps/)).toBeDefined();
    expect(screen.queryByText(/doesn't do this step/)).toBeNull();
    broken = false; // undone: the same draft as before, so nothing else asks again
    await lettime(3500);
    await waitFor(() => expect(calls).toContain("GET /app/cases/MX-0001"));
  } finally {
    vi.useRealTimers();
  }
});

test("issue 740: a mistyped console address is no address, and the app starts all the same", async () => {
  const { originOf } = await import("./session");
  expect(["console.example.com", "", " ", "localhost:5174", "ftp://x.example"].map(originOf)).toEqual([null, null, null, null, null]);
  expect(originOf(" https://console.example.com/clients ")).toBe("https://console.example.com");
});

test("issue 740: a live client's page asks no more often than before", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const calls = api({ "POST /auth/refresh": () => json(TOKEN), "GET /app/me": () => json(ME), "GET /app/ui": () => json(sampleUi), "GET /app/tasks": () => json([]), "GET /app/cases": () => json(sampleCases) });
    renderAt("/app/legal");
    await screen.findByRole("navigation");
    calls.length = 0;
    await lettime(20_000);
    expect(calls).not.toContain("GET /app/ui");
  } finally {
    vi.useRealTimers();
  }
});

test("/preview without a token goes to the landing page", async () => {
  api({});
  renderAt("/preview");
  expect(await screen.findByLabelText(/Workspace code/)).toBeDefined();
});

// --- S3-34: the lead's Team page ------------------------------------------------------------------

const LEAD = { ...ME, leads: true, memberships: [{ department: "legal", level: 2, scope: "department" }] };
const teamRow = (changes: Record<string, unknown>) => ({
  id: "t1",
  name: "Check invoice",
  flow: "store_launch",
  case_code: "MX-0001",
  stage: "legal",
  created: "2026-10-20T09:00:00Z",
  assignee: "u-asha",
  assignee_name: "Asha Rao",
  form_key: "zm:check",
  age_hours: 80,
  ...changes,
});

test("issue 712: Team names the several people a step was given to", async () => {
  signedInApi(sampleUi, {
    "GET /app/me": () => json(LEAD),
    "GET /app/team/tasks": () => json([teamRow({ assignee: null, assignee_name: null, offered_to: ["Dev", "Meera"] })]),
  });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  await userEvent.setup().click(nav().getByRole("button", { name: "Team" }));
  expect(await screen.findByText("Dev or Meera (not taken)")).toBeDefined();
});

test("S3-34: Team lists open steps with reassign", async () => {
  let rows = [teamRow({}), teamRow({ id: "t2", name: "Sign off", assignee: null, assignee_name: null, age_hours: 5 })];
  const sent: unknown[] = [];
  signedInApi(sampleUi, {
    "GET /app/me": () => json(LEAD),
    "GET /app/team/tasks": () => json(rows),
    "GET /app/tasks/t1/assignee/candidates": () =>
      json({
        department: "Legal",
        people: [{ id: "u-ravi", name: "Ravi Kumar", email: "ravi@x.demo" }],
        holder_name: "Asha Rao",
        moves_field: false,
        reason_required: true,
        has_group: true,
      }),
    "POST /app/tasks/t1/assignee": async (r) => {
      sent.push(await r.json());
      rows = [teamRow({ assignee: "u-ravi", assignee_name: "Ravi Kumar" }), teamRow({ id: "t2", name: "Sign off", assignee: null, assignee_name: null, age_hours: 5 })];
      return json({ task_id: "t1", assignee: "u-ravi", assignee_name: "Ravi Kumar", moved: ["t1"], not_moved: [] });
    },
    "POST /app/tasks/t1/unclaim": () => json({ task_id: "t1", assignee: null, assignee_name: null }),
  });
  renderAt("/app");
  await screen.findByRole("region", { name: "task_inbox" });
  const user = userEvent.setup();
  await user.click(nav().getByRole("button", { name: "Team" }));
  const table = await screen.findByRole("table", { name: "Team steps" });
  expect(await within(table).findByText("Asha Rao")).toBeDefined();
  expect(within(table).getByText("Unassigned")).toBeDefined();
  expect(within(table).getByText("3d")).toBeDefined(); // 80 hours
  expect(within(table).getByText("5h")).toBeDefined();
  expect(within(table).getAllByRole("button", { name: /^Release/ })).toHaveLength(1); // only a held step
  expect(nav().getByRole("button", { name: "Team" }).getAttribute("aria-current")).toBe("page");

  await user.click(within(table).getByRole("button", { name: "Give to someone: Check invoice" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Check invoice" });
  expect(await within(dialog).findByText("Now with Asha Rao.")).toBeDefined();
  await user.click(within(dialog).getByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Ravi Kumar/, hidden: true })); // the shell's own regions hide it from the tree
  await user.type(within(dialog).getByRole("textbox", { name: "Why" }), "Asha is out");
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toEqual([{ user_id: "u-ravi", reason: "Asha is out" }]));
  expect(await within(await screen.findByRole("table", { name: "Team steps" })).findByText("Ravi Kumar")).toBeDefined();

  await user.click(screen.getByRole("button", { name: "Release Check invoice" }));
  expect(await screen.findByText("Check invoice can be taken again.")).toBeDefined();
});

test("Team: nothing open, and the page is for leads only", async () => {
  signedInApi(sampleUi, { "GET /app/me": () => json(LEAD), "GET /app/team/tasks": () => json([]) });
  renderAt("/app/team");
  expect(await screen.findByText("No open steps to take over or reassign.")).toBeDefined();

  cleanup();
  forget();
  signedInApi(sampleUi);
  renderAt("/app/team");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  expect(nav().queryByRole("button", { name: "Team" })).toBeNull();
});

test("#501: someone a policy names has the Team page, and takes a free step there", async () => {
  let rows = [teamRow({ id: "t2", name: "Approve capex", assignee: null, assignee_name: null, can_take: true }), teamRow({ can_take: false })];
  signedInApi(sampleUi, {
    "GET /app/me": () => json({ ...ME, leads: true, memberships: [] }), // a role only, no department
    "GET /app/team/tasks": () => json(rows),
    "POST /app/tasks/t2/claim": () => {
      rows = [teamRow({ id: "t2", name: "Approve capex", assignee: "u-me", assignee_name: "Me Myself" })];
      return json({ task_id: "t2", assignee: "u-me", assignee_name: "Me Myself" });
    },
  });
  renderAt("/app/team");
  const user = userEvent.setup();
  const take = await screen.findByRole("button", { name: "Take Approve capex" });
  expect(screen.queryByRole("button", { name: "Take Check invoice" })).toBeNull(); // someone holds it
  await user.click(take);
  expect(await screen.findByText("Approve capex is yours, under My work.")).toBeDefined();
  expect(await screen.findByRole("button", { name: "Release Approve capex" })).toBeDefined();
});

test("Team: a failed load retries, and a refused release says why", async () => {
  let fail = true;
  signedInApi(sampleUi, {
    "GET /app/me": () => json(LEAD),
    "GET /app/team/tasks": () => (fail ? problem(500, "down") : json([teamRow({})])),
    "POST /app/tasks/t1/unclaim": () => problem(403, "Only whoever holds this step, or a supervisor, can release it"),
  });
  renderAt("/app/team");
  expect(await screen.findByText("Couldn't load the team's steps.")).toBeDefined();
  fail = false;
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await user.click(await screen.findByRole("button", { name: "Release Check invoice" }));
  expect(await screen.findByText("Only whoever holds this step, or a supervisor, can release it")).toBeDefined();
});

// S3-56: the client admin's Lists page
const CITIES = { key: "cities", label: "Cities", columns: [{ key: "name", label: "Name", type: "text" }, { key: "pop", label: "Population", type: "number" }], active_rows: 53 };
const cityRow = (i: number, active = true) => ({ id: `row-${i}`, values: { name: `Town ${i}`, pop: i }, active, updated_at: "2026-12-01T00:00:00Z" });

function listsApi(routes: Record<string, Handler> = {}): Request[] {
  return adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "GET /app/admin/lists/cities/rows": (r) => {
      const page = Number(new URL(r.url).searchParams.get("page") ?? 1);
      const rows = Array.from({ length: page === 1 ? 50 : 3 }, (_, i) => cityRow((page - 1) * 50 + i));
      return json({ rows, total: 53, page, per_page: 50 });
    },
    ...routes,
  });
}

test("Lists shows 50 rows a page, and deactivates the rows picked", async () => {
  const seen = listsApi({ "POST /app/admin/lists/cities/deactivate": () => json({ count: 3 }) });
  renderAt("/app/admin/lists");
  const table = await screen.findByRole("table", { name: "Cities" });
  expect(await within(table).findByText("Town 0")).toBeDefined();
  expect(within(table).getAllByRole("row")).toHaveLength(51);
  expect(screen.getByText("1–50 of 53")).toBeDefined();
  const user = userEvent.setup();
  for (const name of ["Town 1", "Town 2", "Town 3"]) await user.click(within(table).getByRole("checkbox", { name: `Select ${name}` }));
  await user.click(screen.getByRole("button", { name: "Deactivate 3" }));
  await vi.waitFor(async () => expect(await bodies(seen, "POST")).toEqual([{ ids: ["row-1", "row-2", "row-3"], active: false }]));
  await user.click(screen.getByRole("button", { name: "Next page" }));
  expect(await within(screen.getByRole("table", { name: "Cities" })).findByText("Town 52")).toBeDefined();
});

test("adding a row sends its values; a value the API refuses shows on its field", async () => {
  let refused = true;
  const seen = listsApi({
    "POST /app/admin/lists/cities/rows": () =>
      refused
        ? json({ type: "about:blank", title: "Unprocessable", status: 422, detail: "Invalid", request_id: "r", errors: [{ path: "/values/pop", message: "Enter a number" }] }, 422)
        : json(cityRow(99), 201),
  });
  renderAt("/app/admin/lists");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Add row" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Add to Cities" }));
  await user.type(dialog.getByLabelText("Name"), "Mysuru");
  await user.type(dialog.getByLabelText("Population"), "920550");
  await user.click(dialog.getByRole("button", { name: "Add row" }));
  expect(await dialog.findByText("Enter a number")).toBeDefined();
  refused = false;
  await user.click(dialog.getByRole("button", { name: "Add row" }));
  await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Add to Cities" })).toBeNull());
  expect((await bodies(seen, "POST")).at(-1)).toEqual({ values: { name: "Mysuru", pop: 920550 } });
});

test("a row opens to edit, and deactivated rows can be shown and brought back", async () => {
  const seen = listsApi({
    "PATCH /app/admin/lists/cities/rows/row-0": () => json(cityRow(0)),
    "POST /app/admin/lists/cities/deactivate": () => json({ count: 1 }),
  });
  renderAt("/app/admin/lists");
  const user = userEvent.setup();
  await user.click(await screen.findByText("Town 0"));
  const dialog = within(await screen.findByRole("dialog", { name: "Edit row of Cities" }));
  await user.clear(dialog.getByLabelText("Name"));
  await user.type(dialog.getByLabelText("Name"), "Hubli");
  await user.click(dialog.getByRole("button", { name: "Save" }));
  await vi.waitFor(async () => expect(await bodies(seen, "PATCH")).toEqual([{ values: { name: "Hubli", pop: 0 } }]));
  await user.click(screen.getByLabelText("Show deactivated rows"));
  await vi.waitFor(() => expect(seen.some((r) => new URL(r.url).searchParams.get("inactive") === "true")).toBe(true));
  await user.click(await screen.findByRole("checkbox", { name: "Select Town 4" }));
  await user.click(screen.getByRole("button", { name: "Reactivate 1" }));
  await vi.waitFor(async () => expect((await bodies(seen, "POST")).at(-1)).toEqual({ ids: ["row-4"], active: true }));
});

test("issue 248: Bulk actions holds every Bengaluru case in Legal with a reason, and sends a broadcast step to them", async () => {
  const seen = adminApi({
    "GET /app/admin/broadcasts": () => json([{ flow: "store_launch", key: "fssai", label: "Re-check FSSAI", stages: ["legal"] }]),
    "POST /app/admin/bulk/select": () => json({ cases: ["MX-0001", "MX-0002"] }),
    "POST /app/admin/bulk/hold": () => json({ action: "hold", cases: ["MX-0001", "MX-0002"], skipped: [] }),
    "POST /app/admin/broadcasts/fssai": () => json({ broadcast: "fssai", cases: ["MX-0001"] }),
  });
  renderAt("/app/admin/bulk");
  const user = userEvent.setup();
  expect(await screen.findByRole("heading", { name: "Bulk actions" })).toBeDefined();
  await user.click(screen.getByRole("combobox", { name: "Stage (optional)" }));
  await user.click(await screen.findByRole("option", { name: "Legal", hidden: true }));
  await user.type(screen.getByRole("textbox", { name: "City (optional)" }), "Bengaluru");
  await user.click(screen.getByRole("button", { name: "Show matching cases" }));
  expect(await screen.findByText(/2 cases match/)).toBeDefined();
  await user.type(screen.getByRole("textbox", { name: /Why/ }), "City launch freeze");
  await user.click(screen.getByRole("button", { name: "Put on hold" }));
  expect(await screen.findByText("2 cases put on hold")).toBeDefined();
  await user.click(screen.getByRole("combobox", { name: "Step" }));
  await user.click(await screen.findByRole("option", { name: "Re-check FSSAI", hidden: true }));
  await user.click(screen.getByRole("button", { name: "Send to the matching cases" }));
  expect(await screen.findByText("The step opened in MX-0001.")).toBeDefined();
  const filter = { flow: "store_launch", stage: "legal", fields: { city: "Bengaluru" } };
  const posts = await bodies(seen, "POST");
  expect(posts).toEqual([filter, { filter, reason: "City launch freeze" }, filter]);
});

// S3-59: the client admin's Import wizard
const SHEET = {
  id: "imp-1",
  kind: "cases",
  target: "store_launch",
  file_name: "sites.xlsx",
  status: "ready",
  total: 2,
  imported: 0,
  skipped: 0,
  failed: 0,
  headers: ["Site ID", "Site", "Status"],
  sample: [{ "Site ID": "S-01", Site: "Indiranagar", Status: "LOI signed" }],
  values: { Status: ["LOI signed", "Launched"] },
  fields: [{ key: "site_name", label: "Site name", type: "text", required: false }],
  stages: [
    { key: "bd_qualification", name: "BD qualification" },
    { key: "legal", name: "Legal" },
  ],
  mapping: {
    columns: { Site: "site_name" },
    id_column: "Site ID",
    status_column: "Status",
    statuses: { "LOI signed": { outcome: "open", stages: ["legal"] }, Launched: { outcome: "completed", stages: [] } },
    dates: {},
  },
  created_at: "2026-12-01T00:00:00Z",
};
const DRY = {
  rows: [
    { row: 2, ref: "S-01", action: "import", outcome: "open", stages: ["legal"], errors: [] },
    { row: 3, ref: "S-02", action: "refuse", outcome: null, stages: [], errors: ["The status 'On hold' isn't mapped to a stage"] },
  ],
  ready: 1,
  skipped: 0,
  refused: 1,
  warnings: ["1 row lacks Monthly rent, which a rule uses"],
};
const progress = (position: number, done: boolean) => ({
  status: done ? "done" : "running",
  total: 2,
  position,
  imported: position - 1,
  skipped: 0,
  failed: 1,
  errors: ["Row 3: no status"],
  done,
});

test("S3-59: Import uploads a sheet, dry-runs the mapping, imports in batches and undoes", { timeout: 20_000 }, async () => {
  let runs = 0;
  let undone = false;
  const seen = adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "POST /app/admin/imports": () => json(SHEET, 201),
    "POST /app/admin/imports/imp-1/values": () => json([]),
    "POST /app/admin/imports/imp-1/dry-run": () => json(DRY),
    "POST /app/admin/imports/imp-1/run": () => json(++runs === 1 ? progress(1, false) : progress(2, true)),
    "GET /app/admin/imports": () => json([{ ...PAST[0], id: "imp-1", file_name: "sites.xlsx", status: undone ? "undone" : "done" }]),
    "POST /app/admin/imports/imp-1/undo": () => ((undone = true), json({ count: 1 })),
  });
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: "What to import" }));
  await user.click(await screen.findByRole("option", { name: "Sites (Store launch)", hidden: true }));
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["a,b\n1,2\n"], "sites.csv", { type: "text/csv" }));
  expect(await screen.findByText("sites.xlsx: 2 rows.")).toBeDefined();
  await toStatuses(user);
  await user.click(screen.getByRole("button", { name: "Next" })); // Dates
  await user.click(screen.getByRole("button", { name: "Next" })); // the dry run, run on arrival
  expect(await screen.findByText("1 to import, 0 imported before, 1 refused.")).toBeDefined();
  expect(screen.getByText("1 in a stage · 0 completed · 0 closed")).toBeDefined(); // issue 346
  expect(screen.getByText("The status 'On hold' isn't mapped to a stage")).toBeDefined();
  expect(screen.getByText("1 row lacks Monthly rent, which a rule uses")).toBeDefined();
  const [upload, , mapping] = (await bodies(seen, "POST")) as [{ kind: string; target: string; content: string }, unknown, unknown];
  expect([upload.kind, upload.target, atob(upload.content)]).toEqual(["cases", "store_launch", "a,b\n1,2\n"]);
  expect(mapping).toEqual(SHEET.mapping);
  await user.click(screen.getByRole("button", { name: "Import 1 rows" }));
  expect(await screen.findByText("1 imported, 0 skipped, 1 failed of 2.")).toBeDefined();
  expect(runs).toBe(2);
  const past = await screen.findByRole("table", { name: "Past imports" }); // #357: afterwards, the past imports
  await user.click(within(past).getByRole("button", { name: "Undo sites.xlsx" }));
  await user.click(await screen.findByRole("button", { name: "Undo import" }));
  expect(await within(past).findByText("Undone")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Start over" }));
  expect(await screen.findByLabelText(/^Sheet/)).toBeDefined();
});

test("PR 379 review: while the first batch is on its way the steps stay put, so its progress and Undo show", { timeout: 20_000 }, async () => {
  let release = (): void => undefined;
  const first = new Promise<Response>((resolve) => (release = () => resolve(json(progress(2, true)))));
  adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "POST /app/admin/imports": () => json(SHEET, 201),
    "POST /app/admin/imports/imp-1/values": () => json([]),
    "POST /app/admin/imports/imp-1/dry-run": () => json(DRY),
    "POST /app/admin/imports/imp-1/run": () => first,
    "GET /app/admin/imports": () => json([]),
  });
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: "What to import" }));
  await user.click(await screen.findByRole("option", { name: "Sites (Store launch)", hidden: true }));
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["a,b\n1,2\n"], "sites.csv", { type: "text/csv" }));
  expect(await screen.findByText("sites.xlsx: 2 rows.")).toBeDefined();
  await toStatuses(user);
  await user.click(screen.getByRole("button", { name: "Next" })); // Dates
  await user.click(screen.getByRole("button", { name: "Next" })); // the dry run
  expect(await screen.findByText("1 to import, 0 imported before, 1 refused.")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Import 1 rows" }));
  expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
  await user.click(screen.getByRole("button", { name: /Dry run/ })); // the step: nothing happens
  expect(screen.queryByText("1 to import, 0 imported before, 1 refused.")).toBeNull();
  release();
  expect(await screen.findByText("1 imported, 0 skipped, 1 failed of 2.")).toBeDefined();
});

test("issue 346: the dry run counts the rows to import by where they land", async () => {
  const { outcomeCounts } = await import("./Import");
  const row = (n: number, action: "import" | "refuse", outcome: "open" | "completed" | "closed" | null) => ({ row: n, ref: `S-${n}`, action, outcome, stages: [], errors: [] });
  const closed = Array.from({ length: 8 }, (_, i) => row(i + 2, "import", "closed"));
  expect(outcomeCounts(closed)).toBe("0 in a stage · 0 completed · 8 closed");
  const mixed = [row(2, "import", "open"), row(3, "import", "completed"), row(4, "import", "closed"), row(5, "refuse", null)];
  expect(outcomeCounts(mixed)).toBe("1 in a stage · 1 completed · 1 closed");
});

const PAST = [
  { id: "imp-9", kind: "cases", target: "store_launch", file_name: "4-sites-import.csv", status: "done", total: 8, imported: 8, skipped: 0, failed: 0, created_at: "2026-12-15T18:26:00Z", by: "Kiran" },
  { id: "imp-8", kind: "cases", target: "store_launch", file_name: "worked.xlsx", status: "done", total: 2, imported: 2, skipped: 0, failed: 0, created_at: "2026-12-14T10:00:00Z", by: "Kiran" },
  { id: "imp-7", kind: "people", target: null, file_name: "people.xlsx", status: "done", total: 3, imported: 3, skipped: 0, failed: 0, created_at: "2026-12-13T10:00:00Z", by: "Kiran" },
];

test("issue 346: Import lists past imports with Undo; a refusal shows the API's message and removes nothing", async () => {
  let undone = false;
  const seen = adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "GET /app/admin/imports": () => json(undone ? [{ ...PAST[0], status: "undone" }, ...PAST.slice(1)] : PAST),
    "POST /app/admin/imports/imp-9/undo": () => ((undone = true), json({ count: 8 })),
    "POST /app/admin/imports/imp-8/undo": () => problem(409, "2 of its cases have had steps done since: it can't be undone"),
  });
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  const past = await screen.findByRole("table", { name: "Past imports" });
  expect(within(past).getByText("4-sites-import.csv")).toBeDefined();
  expect(within(past).getAllByText("Sites").length).toBe(2);
  expect(within(past).getByText("People")).toBeDefined();
  expect(within(past).getByText("8 imported · 0 skipped · 0 failed")).toBeDefined();
  expect(within(past).queryByRole("button", { name: "Undo people.xlsx" })).toBeNull(); // people: deactivate instead
  await user.click(within(past).getByRole("button", { name: "Undo worked.xlsx" }));
  await user.click(await screen.findByRole("button", { name: "Undo import" }));
  expect(await screen.findByText("2 of its cases have had steps done since: it can't be undone")).toBeDefined();
  expect(within(past).getByRole("button", { name: "Undo worked.xlsx" })).toBeDefined();
  await user.click(within(past).getByRole("button", { name: "Undo 4-sites-import.csv" }));
  const asked = await screen.findByRole("dialog", { name: "Undo 4-sites-import.csv?" });
  expect(within(asked).getByText(/Its 8 sites are deleted/)).toBeDefined();
  await user.click(within(asked).getByRole("button", { name: "Undo import" }));
  expect(await within(past).findByText("Undone")).toBeDefined();
  expect(seen.filter((r) => r.method === "POST").map((r) => new URL(r.url).pathname)).toEqual(["/app/admin/imports/imp-8/undo", "/app/admin/imports/imp-9/undo"]);
});

test("#357: a status's one choice becomes where the case is; several stages only those that run at once", async () => {
  const { whereOf, statusFor, canJoin } = await import("./Import");
  expect(statusFor("open:legal")).toEqual({ outcome: "open", stages: ["legal"] });
  expect(statusFor("completed")).toEqual({ outcome: "completed", stages: [] });
  expect(statusFor("closed:lease")).toEqual({ outcome: "closed", stages: ["lease"] });
  expect(statusFor("several", { outcome: "open", stages: ["legal"] })).toEqual({ outcome: "open", stages: ["legal"] });
  expect(statusFor("several", { outcome: "completed", stages: [] })).toEqual({ outcome: "open", stages: [] });
  expect([whereOf(undefined), whereOf({ outcome: "open", stages: ["legal", "finance"] }), whereOf({ outcome: "closed", stages: ["lease"] })]).toEqual([null, "several", "closed:lease"]);
  const stages = [
    { key: "bd", name: "BD", parallel: [] },
    { key: "legal", name: "Legal", parallel: ["finance"] },
    { key: "finance", name: "Finance", parallel: ["legal"] },
  ];
  expect(canJoin(stages, []).map((s) => s.key)).toEqual(["bd", "legal", "finance"]);
  expect(canJoin(stages, ["legal"]).map((s) => s.key)).toEqual(["legal", "finance"]);
  expect(canJoin(stages, ["bd"]).map((s) => s.key)).toEqual(["bd"]);
});

const TEN = Array.from({ length: 10 }, (_, n) => ({ key: `s${n}`, name: n === 9 ? "Lease" : `Stage ${n}`, parallel: [] as string[] }));

test("#357: each status is one Select, not a box per stage; Closed in Lease shows as closed before the import", async () => {
  const seen = adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "POST /app/admin/imports": () =>
      json({ ...SHEET, stages: TEN, values: { Status: ["Lease"] }, counts: { Status: { Lease: 1 } }, mapping: { ...SHEET.mapping, statuses: {} } }, 201),
    "POST /app/admin/imports/imp-1/values": () => json([]),
    "POST /app/admin/imports/imp-1/dry-run": () =>
      json({ ...DRY, rows: [{ row: 2, ref: "S-01", action: "import", outcome: "closed", stages: ["s9"], errors: [] }], ready: 1, refused: 0, warnings: [] }),
  });
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: "What to import" }));
  await user.click(await screen.findByRole("option", { name: "Sites (Store launch)", hidden: true }));
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["a\n"], "sites.csv", { type: "text/csv" }));
  await screen.findByText("sites.xlsx: 2 rows.");
  await toStatuses(user);
  const statuses = within(await screen.findByRole("table", { name: "Statuses" }));
  expect(statuses.queryAllByRole("checkbox")).toEqual([]);
  expect(statuses.getAllByRole("combobox")).toHaveLength(1);
  const lease = statuses.getByRole("combobox", { name: "Lease is" });
  await user.click(lease);
  const list = document.getElementById(lease.getAttribute("aria-controls") ?? "") as HTMLElement;
  expect(within(list).getAllByRole("option", { hidden: true })).toHaveLength(21 + 1); // one list, not 21 boxes
  await user.click(within(list).getByRole("option", { name: "Closed in Lease", hidden: true }));
  await user.click(screen.getByRole("button", { name: "Next" }));
  await user.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByText("0 in a stage · 0 completed · 1 closed")).toBeDefined();
  const dry = (await bodies(seen, "POST")).at(-1) as { statuses: Record<string, unknown> };
  expect(dry.statuses.Lease).toEqual({ outcome: "closed", stages: ["s9"] });
});

test("#357: the dry run lists the problems by kind with a download of the sheet marked", async () => {
  const seen = adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "POST /app/admin/imports": () => json(SHEET, 201),
    "POST /app/admin/imports/imp-1/values": () => json([]),
    "POST /app/admin/imports/imp-1/dry-run": () =>
      json({ ...DRY, refused: 30, problems: [{ kind: "required_missing", message: "No Site name", count: 30, rows: Array.from({ length: 20 }, (_, n) => n + 2) }] }),
    "GET /app/admin/imports/imp-1/problems.xlsx": () => new Response(new Blob(["x"]), { status: 200, headers: { "Content-Type": "application/octet-stream" } }),
  });
  URL.createObjectURL = vi.fn(() => "blob:x");
  URL.revokeObjectURL = vi.fn();
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: "What to import" }));
  await user.click(await screen.findByRole("option", { name: "Sites (Store launch)", hidden: true }));
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["a\n"], "sites.csv", { type: "text/csv" }));
  await screen.findByText("sites.xlsx: 2 rows.");
  await toStatuses(user);
  await user.click(screen.getByRole("button", { name: "Next" }));
  await user.click(screen.getByRole("button", { name: "Next" }));
  const problems = within(await screen.findByRole("table", { name: "Problems" }));
  expect(problems.getByText("No Site name")).toBeDefined();
  expect(problems.getByText("30")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Download with problems" }));
  await vi.waitFor(() => expect(seen.some((r) => new URL(r.url).pathname.endsWith("/problems.xlsx"))).toBe(true));
});

/** From the columns step to the statuses step of the Import wizard (#356, #357): Next, values, Next. */
async function toStatuses(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByText(/nothing to match|Values of/);
  await user.click(screen.getByRole("button", { name: "Next" }));
}

test("#356: a required field with no column holds Next and names it", async () => {
  adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "POST /app/admin/imports": () =>
      json({ ...SHEET, fields: [{ key: "site_name", label: "Site name", type: "text", required: true }], mapping: { ...SHEET.mapping, columns: {} } }, 201),
  });
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: "What to import" }));
  await user.click(await screen.findByRole("option", { name: "Sites (Store launch)", hidden: true }));
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["a\n"], "sites.csv", { type: "text/csv" }));
  expect(await screen.findByText("Site name needs a column")).toBeDefined();
  expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText("Not imported: Site")).toBeDefined();
  const box = screen.getByRole("combobox", { name: "Site name comes from" });
  await user.click(box);
  const list = document.getElementById(box.getAttribute("aria-controls") ?? "") as HTMLElement;
  await user.click(within(list).getByRole("option", { name: "Site", hidden: true }));
  expect(screen.queryByText("Site name needs a column")).toBeNull();
  expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(false);
});

const CITY_VALUES = [
  {
    column: "City",
    field: "city",
    label: "City",
    options: [
      { id: "bengaluru", label: "Bengaluru" },
      { id: "mumbai", label: "Mumbai" },
    ],
    values: [
      { value: "Bangalore", rows: 3, suggested: "bengaluru", exact: false },
      { value: "Mumbai", rows: 5, suggested: "mumbai", exact: true },
    ],
  },
];

test("#356: a value that isn't an option shows matched to its likely option, and the dry run sends the match", async () => {
  const seen = adminApi({
    "GET /app/admin/lists": () => json([CITIES]),
    "POST /app/admin/imports": () => json({ ...SHEET, headers: [...SHEET.headers, "City"], mapping: { ...SHEET.mapping, columns: { Site: "site_name", City: "city" } } }, 201),
    "POST /app/admin/imports/imp-1/values": () => json(CITY_VALUES),
    "POST /app/admin/imports/imp-1/dry-run": () => json(DRY),
  });
  renderAt("/app/admin/import");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("combobox", { name: "What to import" }));
  await user.click(await screen.findByRole("option", { name: "Sites (Store launch)", hidden: true }));
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["a\n"], "sites.csv", { type: "text/csv" }));
  await screen.findByText("sites.xlsx: 2 rows.");
  await user.click(screen.getByRole("button", { name: "Next" }));
  const city = within(await screen.findByRole("table", { name: "Values of City" }));
  expect((city.getByRole("combobox", { name: "Bangalore becomes" }) as HTMLInputElement).value).toBe("Bengaluru");
  expect(city.getAllByRole("row")[1]?.textContent).toContain("Not an option"); // unmatched first
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(await screen.findByRole("table", { name: "Columns" })).toBeDefined(); // Back keeps the columns
  await user.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByRole("table", { name: "Values of City" });
  await user.click(screen.getByRole("button", { name: "Next" })); // Statuses
  await user.click(screen.getByRole("button", { name: "Next" })); // Dates
  await user.click(screen.getByRole("button", { name: "Next" })); // the dry run
  await screen.findByText("1 to import, 0 imported before, 1 refused.");
  const dry = (await bodies(seen, "POST")).at(-1) as { values: Record<string, Record<string, string | null>> };
  expect(dry.values).toEqual({ city: { Bangalore: "bengaluru", Mumbai: "mumbai" } }); // an exact label match too
});

test("#356 review: an exact match that isn't the option's id is sent, so the level shown is the level imported", async () => {
  const { withSuggestions } = await import("./Import");
  const m = { columns: { Level: "level" }, dates: {}, statuses: {}, values: {} };
  const level = { column: "Level", field: "level", label: "Level", options: [{ id: "1", label: "Level 1" }], values: [{ value: "Level 1", rows: 2, suggested: "1", exact: true }, { value: "1", rows: 1, suggested: "1", exact: true }] };
  expect(withSuggestions(m, [level]).values).toEqual({ level: { "Level 1": "1" } });
});

test("#356: a column feeds one field; picking it for another moves it", async () => {
  const { withColumn, columnOf, withValue } = await import("./Import");
  const m = { columns: { City: "city" }, id_column: "ID", status_column: "Status", dates: {}, statuses: {}, values: {} };
  const moved = withColumn(m, "town", "City");
  expect([columnOf(moved, "city"), columnOf(moved, "town")]).toEqual([null, "City"]);
  expect(withColumn(m, "city", "ID").id_column).toBeNull(); // the ID column became a field's
  expect(withColumn(m, "city", null).columns).toEqual({});
  expect(withValue(m, "city", "Bangalore", "\u0000empty").values).toEqual({ city: { Bangalore: null } }); // leave empty
  expect(withValue(withValue(m, "city", "Bangalore", "bengaluru"), "city", "Bangalore", null).values).toEqual({});
});

// S3-58: the client admin's Holidays page
const DIWALI = { id: 1, date: "2026-11-08", name: "Diwali", region: null };
const RAJYOTSAVA = { id: 2, date: "2026-11-01", name: "Rajyotsava", region: "ka" };

test("S3-58: with no regions the Holidays page has no region column; a holiday is added and removed", async () => {
  let refused = true;
  const seen = adminApi({
    "GET /app/admin/holidays": () => json({ holidays: [DIWALI], regions: [], timezone: "Asia/Kolkata" }),
    "POST /app/admin/holidays": () =>
      refused
        ? json({ type: "about:blank", title: "Unprocessable", status: 422, detail: "Invalid", request_id: "r", errors: [{ path: "/date", message: "There is already a holiday that day" }] }, 422)
        : json({ id: 3, date: "2026-08-15", name: "Independence Day", region: null }, 201),
    "DELETE /app/admin/holidays/1": () => new Response(null, { status: 204 }),
  });
  renderAt("/app/admin/holidays");
  const table = await screen.findByRole("table", { name: "Holidays" });
  expect(await within(table).findByText("Diwali")).toBeDefined();
  expect(within(table).getByText("Sun, 8 Nov, 2026")).toBeDefined();
  expect(within(table).queryByRole("columnheader", { name: /Region/ })).toBeNull();
  expect(screen.queryByLabelText("Region")).toBeNull();
  expect(screen.getByText(/in Asia\/Kolkata time/)).toBeDefined();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/^Date/), "2026-08-15");
  await user.type(screen.getByLabelText(/^Name/), "Independence Day");
  await user.click(screen.getByRole("button", { name: "Add holiday" }));
  expect(await screen.findByText("There is already a holiday that day")).toBeDefined();
  refused = false;
  await user.click(screen.getByRole("button", { name: "Add holiday" }));
  await vi.waitFor(async () => expect((await bodies(seen, "POST")).at(-1)).toEqual({ date: "2026-08-15", name: "Independence Day", region: null }));
  await user.click(within(table).getByRole("button", { name: "Remove Diwali" }));
  await vi.waitFor(() => expect(seen.some((r) => r.method === "DELETE")).toBe(true));
});

// issue 494: the client admin's Limits page
const CFO = { key: "cfo_above", label: "CFO approves above", help: "The amount of a lease", type: "currency", value: 1000000, published: 1000000, changed: false, min: 100000, max: 5000000 };

test("issue 494: a client admin changes a limit within its bounds, with a reason, and the change is listed", async () => {
  let changed = false;
  let refused = true;
  const seen = adminApi({
    "GET /app/admin/limits": () =>
      json({
        limits: [{ ...CFO, value: changed ? 2000000 : 1000000, changed }],
        changes: changed ? [{ id: 1, key: "cfo_above", label: CFO.label, old: 1000000, new: 2000000, reason: "New policy", by_name: "Priya", at: "2026-12-27T09:00:00Z" }] : [],
      }),
    "PUT /app/admin/limits/cfo_above": () => {
      if (refused) return json({ type: "about:blank", title: "Unprocessable", status: 422, detail: "Invalid", request_id: "r", errors: [{ path: "/value", message: "At most 5000000" }] }, 422);
      changed = true;
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/admin/limits");
  const table = await screen.findByRole("table", { name: "Limits" });
  expect(await within(table).findByText("₹1,00,000 to ₹50,00,000")).toBeDefined();
  expect(screen.queryByRole("table", { name: "Changes" })).toBeNull();
  const user = userEvent.setup();
  await user.click(within(table).getByRole("button", { name: "Change CFO approves above" }));
  const dialog = await screen.findByRole("dialog", { name: "Change CFO approves above" });
  expect(within(dialog).queryByRole("button", { name: /^Back to/ })).toBeNull();
  const box = within(dialog).getByLabelText(/^New limit/);
  await user.clear(box);
  await user.type(box, "2000000");
  await user.type(within(dialog).getByLabelText("Why"), "New policy");
  await user.click(within(dialog).getByRole("button", { name: "Change limit" }));
  expect(await within(dialog).findByText("At most 5000000")).toBeDefined();
  refused = false;
  await user.click(within(dialog).getByRole("button", { name: "Change limit" }));
  const changes = await screen.findByRole("table", { name: "Changes" });
  expect(within(changes).getByText("New policy")).toBeDefined();
  const sent = () => seen.filter((r) => r.method === "PUT").at(-1)?.clone().json();
  expect(await sent()).toEqual({ value: 2000000, seen: 1000000, reason: "New policy" });
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await user.click(within(table).getByRole("button", { name: "Change CFO approves above" }));
  await user.click(await screen.findByRole("button", { name: "Back to ₹10,00,000" }));
  await vi.waitFor(async () => expect(await sent()).toEqual({ value: null, seen: 2000000, reason: null }));
});

test("issue 494: an admin's own value that a publish caught up with can still be given up", async () => {
  const seen = adminApi({
    "GET /app/admin/limits": () => json({ limits: [{ ...CFO, changed: true }], changes: [] }),
    "PUT /app/admin/limits/cfo_above": () => new Response(null, { status: 204 }),
  });
  renderAt("/app/admin/limits");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Change CFO approves above" }));
  await user.click(await screen.findByRole("button", { name: "Follow the published value" }));
  await vi.waitFor(async () => expect(await seen.filter((r) => r.method === "PUT").at(-1)?.clone().json()).toEqual({ value: null, seen: 1000000, reason: null }));
});

test("S3-58: with regions the Holidays page shows a region column and picks a region", async () => {
  const seen = adminApi({
    "GET /app/admin/holidays": () => json({ holidays: [RAJYOTSAVA, DIWALI], regions: [{ key: "ka", name: "Karnataka" }], timezone: "Asia/Kolkata" }),
    "POST /app/admin/holidays": () => json({ ...RAJYOTSAVA, id: 4, date: "2027-11-01" }, 201),
  });
  renderAt("/app/admin/holidays");
  const table = await screen.findByRole("table", { name: "Holidays" });
  expect(await within(table).findByRole("columnheader", { name: /Region/ })).toBeDefined();
  expect(within(table).getByText("Karnataka")).toBeDefined();
  expect(within(table).getByText("All")).toBeDefined();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/^Date/), "2027-11-01");
  await user.type(screen.getByLabelText(/^Name/), "Rajyotsava");
  await user.click(screen.getByLabelText("Region", { selector: "input" }));
  await user.click(await screen.findByRole("option", { name: "Karnataka", hidden: true }));
  await user.click(screen.getByRole("button", { name: "Add holiday" }));
  await vi.waitFor(async () => expect((await bodies(seen, "POST")).at(-1)).toEqual({ date: "2027-11-01", name: "Rajyotsava", region: "ka" }));
});

test("issue 720: everyone's Needs attention lists what waits for them, and a request is answered there", async () => {
  let items = [
    { kind: "decide", task_id: "t1", name: "Sign lease", item: null, case_code: "MX-0007", flow: "store_launch", stage: "legal", mine: false, due: "2026-12-18T18:29:00Z", ending: "2099-12-20T18:29:00Z", request: { id: "r1", by_name: "Omar", mine: false, reason: "landlord is travelling", due: "2026-12-23T18:29:00Z", days: 5, answer_by: "2099-12-18T09:00:00Z", may_answer: true } },
    { kind: "late", task_id: "t2", name: "Recce", item: null, case_code: "MX-0008", flow: "store_launch", stage: "bd", mine: true, due: "2026-12-10T18:29:00Z", ending: null, request: null },
    { kind: "ending", task_id: "t4", name: "Permits", item: null, case_code: "MX-0010", flow: "store_launch", stage: "bd", mine: true, due: "2026-12-10T18:29:00Z", ending: "2026-12-11T18:29:00Z", request: null },
    { kind: "asked", task_id: "t3", name: "Budget", item: null, case_code: "MX-0009", flow: "store_launch", stage: "bd", mine: true, due: "2026-12-10T18:29:00Z", ending: null, request: { id: "r3", by_name: "Me", mine: true, reason: "x", due: "2026-12-23T18:29:00Z", days: 5, answer_by: null, may_answer: false } },
  ];
  const sent: unknown[] = [];
  signedInApi(sampleUi, {
    "GET /app/attention": () => json(items),
    "GET /app/attention/count": () => json({ decide: items.filter((i) => i.kind === "decide").length }),
    "GET /app/tasks/t2/more-time": () => json({ due: "2026-12-10T18:29:00Z", ending: null, why_not: null, may: false, left: null, skip_days_off: false, on_hold: false, agreed: null, request: null }),
    "GET /app/tasks/t1/more-time": () => json({ due: "2026-12-18T18:29:00Z", ending: null, why_not: null, may: true, left: null, skip_days_off: false, on_hold: false, agreed: null, request: items[0]?.request }),
    "POST /app/more-time/r1/answer": async (r) => {
      sent.push(await r.json());
      items = items.slice(1);
      return json({ state: "done", due: "2026-12-23T18:29:00Z", deciders: [] });
    },
  });
  renderAt("/app");
  const user = userEvent.setup();
  await screen.findByRole("navigation", { name: "Main" });
  await user.click(await nav().findByRole("button", { name: /Needs attention.*1/ })); // only what I decide
  const table = await screen.findByRole("table", { name: "Waiting for you" });
  expect(await within(table).findByText(/Omar asks for more time, until .*: landlord is travelling/)).toBeDefined();
  expect(within(table).getByText(/Waits for an answer until .*18 Dec.*\. Without more time it ends by itself .*20 Dec/)).toBeDefined();
  expect(within(table).getByText("Late · Yours")).toBeDefined();
  expect(within(table).getByText("Ends by itself soon · Yours")).toBeDefined(); // its time has come: not a date gone by
  // who may do nothing about a step's time is told so, without a form
  await user.click(within(table).getByRole("button", { name: "More time for Recce" }));
  expect(await screen.findByText("You can't ask for more time on this step.")).toBeDefined();
  await user.keyboard("{Escape}");
  await user.click(within(table).getByRole("button", { name: "Answer about more time for Sign lease" }));
  await user.click(await screen.findByRole("button", { name: "Send answer" }));
  await vi.waitFor(() => expect(sent).toEqual([{ yes: true }]));
  await vi.waitFor(() => expect(within(table).queryByText("Sign lease")).toBeNull()); // it leaves the list
  await vi.waitFor(() => expect(nav().getByRole("button", { name: "Needs attention" })).toBeDefined()); // and the count
});

test("issue 720: a request that arrives while Needs attention is open shows by itself", async () => {
  let items: unknown[] = [];
  signedInApi(sampleUi, { "GET /app/attention": () => json(items), "GET /app/attention/count": () => json({ decide: items.length }) });
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    renderAt("/app/needs-attention");
    expect(await screen.findByText("Nothing waits for you")).toBeDefined();
    items = [{ kind: "late", task_id: "t2", name: "Recce", item: null, case_code: "MX-0008", flow: "store_launch", stage: "bd", mine: true, due: null, ending: null, request: null }];
    await vi.advanceTimersByTimeAsync(61_000);
    expect(await screen.findByText("Recce")).toBeDefined();
  } finally {
    vi.useRealTimers();
  }
});

test("#245: an admin's nav counts the stuck cases; the page says where each stopped, and Retry tries it again", async () => {
  let stuck = [
    { id: "i1", case_code: "MX-0007", flow: "store_launch", stage: "Legal", step: null, since: "2026-12-13T08:00:00Z", message: null },
    { id: "i2", case_code: "MX-0009", flow: "store_launch", stage: "BD", step: "Open the vendor", since: "2026-12-13T09:00:00Z", message: "No such flow" },
  ];
  const seen = adminApi({
    "GET /app/admin/attention": () => json(stuck),
    "POST /app/admin/attention/i1/retry": () => {
      stuck = stuck.slice(1);
      return new Response(null, { status: 204 });
    },
    "POST /app/admin/attention/i2/retry": () => json({ detail: "The engine didn't answer" }, 502),
  });
  renderAt("/app");
  const user = userEvent.setup();
  await screen.findByRole("navigation", { name: "Main" });
  await user.click(await nav().findByRole("button", { name: /Needs attention.*2/ }));
  const table = await screen.findByRole("table", { name: "Stuck cases" });
  expect(await within(table).findByText("Couldn't start")).toBeDefined();
  expect(within(table).getByText("Open the vendor didn't finish")).toBeDefined();
  expect(within(table).getByText("No such flow")).toBeDefined();
  expect(within(table).getByRole("link", { name: "MX-0007" }).getAttribute("href")).toBe("/app/cases/MX-0007");

  await user.click(within(table).getByRole("button", { name: "Retry MX-0007" }));
  expect(await screen.findByText(/MX-0007 moves on if it works/)).toBeDefined();
  await vi.waitFor(() => expect(within(table).queryByText("MX-0007")).toBeNull());
  await user.click(within(table).getByRole("button", { name: "Retry MX-0009" }));
  expect(await screen.findByText("The engine didn't answer")).toBeDefined();
  expect(seen.filter((r) => r.method === "POST").length).toBe(2);
});

test("a step the engine refused is listed without Retry (issue 756)", async () => {
  adminApi({
    "GET /app/admin/attention": () => json([{ id: "s1", kind: "refused", case_code: "MX-0007", flow: "f", stage: "Legal", step: "Sign", since: "2026-12-13T08:00:00Z", message: "Someone sent this step and the system refused it.", by_hand: null, start: null }]),
  });
  renderAt("/app/admin/attention");
  expect(await screen.findByText("Sign couldn't be sent")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Retry MX-0007" })).toBeNull();
});

test("issue 644: Needs attention lists an answer that replaced another's, with both, to accept", async () => {
  const overwrite = { id: 7, field: "area", label: "Area", hidden: false, had: 1, value: 5, had_by_name: "Asha", by_name: "Finn", reason: "Measured again", at: "2026-12-13T08:00:00Z", rules: [], property: null, type: "number", unit: null };
  let left = [{ id: "7", kind: "replaced", case_code: "MX-0007", flow: "f", stage: "Legal", step: "Survey", since: "2026-12-13T08:00:00Z", message: "Measured again", by_hand: null, start: null, overwrite }];
  const calls = signedInApi(sampleUi, {
    "GET /app/me": () => json({ ...ME, is_client_admin: true }),
    "GET /app/admin/attention": () => json(left),
    "POST /app/cases/MX-0007/overwrites/7/accept": () => {
      left = [];
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/admin/attention");
  const row = within(await screen.findByRole("group", { name: "Area: one answer replaced another" }));
  expect(screen.getByText("Area: one answer replaced another")).toBeDefined();
  expect(row.getByText(/^Asha: 1$/)).toBeDefined();
  expect(screen.queryByRole("button", { name: /^Retry MX-0007/ })).toBeNull(); // nothing is stuck
  await expectNoAxeViolations();
  await userEvent.setup().click(row.getByRole("button", { name: "Accept Area" }));
  expect(await screen.findByText("Nothing is stuck")).toBeDefined();
  expect(calls).toContain("POST /app/cases/MX-0007/overwrites/7/accept");
});

test("a case that can't go on after the one it waited for is listed without Retry (issue 724)", async () => {
  adminApi({
    "GET /app/admin/attention": () => json([{ id: "7", kind: "unheard", case_code: "MX-0007", flow: "f", stage: "Legal", step: "Contract", since: "2026-12-13T08:00:00Z", message: "It keeps trying.", by_hand: null, start: null }]),
  });
  renderAt("/app/admin/attention");
  expect(await screen.findByText("Contract: its case ended, but this one can't go on")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Retry MX-0007" })).toBeNull();
});

test("#546: a stage waiting for a step that can't be done any more is started by hand", async () => {
  let stuck = [{ id: "p1", kind: "waiting", case_code: "MX-0007", flow: "f", stage: "Design", step: null, since: "2026-12-13T08:00:00Z", message: "It waits for Title check in Legal, which can't happen any more", start: "design" }];
  const seen = adminApi({
    "GET /app/admin/attention": () => json(stuck),
    "POST /app/admin/attention/p1/start": () => {
      stuck = [];
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/admin/attention");
  expect(await screen.findByText(/It waits for Title check in Legal/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Retry MX-0007" })).toBeNull();
  await userEvent.setup().click(screen.getByRole("button", { name: "Start Design anyway: MX-0007" }));
  expect(await screen.findByText("Design starts for MX-0007.")).toBeDefined();
  expect((await bodies(seen, "POST")).at(-1)).toEqual({ stage: "design" });
});

test("#548: a step waiting for its own trigger is named, and started by hand", async () => {
  let stuck = [{ id: "p1", kind: "waiting", case_code: "MX-0007", flow: "f", stage: "Design", step: "Draw plan", since: "2026-12-13T08:00:00Z", message: "It waits for Title check in Legal, which can't happen any more", start: "draw_plan" }];
  const seen = adminApi({
    "GET /app/admin/attention": () => json(stuck),
    "POST /app/admin/attention/p1/start": () => {
      stuck = [];
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/admin/attention");
  expect(await screen.findByText(/It waits for Title check in Legal/)).toBeDefined();
  expect(screen.getByText(/Draw plan waits for someone to start it/)).toBeDefined();
  await userEvent.setup().click(screen.getByRole("button", { name: "Start Draw plan anyway: MX-0007" }));
  expect(await screen.findByText("Draw plan starts for MX-0007.")).toBeDefined();
  expect((await bodies(seen, "POST")).at(-1)).toEqual({ stage: "draw_plan" });
});

test("#245: a connector's failed step is done by hand with the values it would have filled", async () => {
  const by_hand = [
    { key: "vendor_code", label: "Vendor code", type: "text", options: [] },
    { key: "active", label: "Active", type: "yes_no", options: [] },
  ];
  let stuck = [{ id: "i1", case_code: "MX-0007", flow: "f", stage: "Legal", step: "Create vendor", since: "2026-12-13T08:00:00Z", message: "erp answered 503", by_hand }];
  let refuse = true;
  const seen = adminApi({
    "GET /app/admin/attention": () => json(stuck),
    "POST /app/admin/attention/i1/by-hand": () => {
      if (refuse) return json({ detail: "The form isn't valid", errors: [{ path: "/vendor_code", message: "Vendor code is too short" }] }, 422);
      stuck = [];
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/admin/attention");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Do it by hand: MX-0007" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Create vendor: MX-0007" }));
  const done = dialog.getByRole("button", { name: "Mark done" });
  expect((done as HTMLButtonElement).disabled).toBe(true); // the code is missing
  await user.type(dialog.getByRole("textbox", { name: "Vendor code" }), "V");
  await user.click(done);
  expect((await dialog.findByRole("alert")).textContent).toBe("Vendor code is too short");
  refuse = false;
  await user.click(done);
  expect(await screen.findByText("MX-0007 moves on.")).toBeDefined();
  expect((await bodies(seen, "POST")).at(-1)).toEqual({ values: { vendor_code: "V", active: false } });
});

test("#245: every admin page is the current one in the nav", async () => {
  adminApi({ "GET /app/admin/holidays": () => json({ holidays: [], regions: [], timezone: "Asia/Kolkata" }), "GET /app/admin/attention": () => json([]) });
  renderAt("/app/admin/holidays");
  await screen.findByRole("table", { name: "Holidays" });
  expect(nav().getByRole("button", { name: "Holidays" }).getAttribute("aria-current")).toBe("page");
  expect(nav().getByRole("button", { name: "Needs attention" })).toBeDefined(); // nothing stuck: no count
});

// --- steps no one can take (issue 423) ----------------------------------------------------------------

const unreachableStep = (task_id: string, case_code: string, step: string) => ({
  task_id,
  case_code,
  flow: "store_launch",
  stage: "Legal",
  step,
  since: "2026-12-13T08:00:00Z",
});
const LEGAL_L2 = {
  key: "group:legal__L2",
  label: "Legal · L2",
  kind: "group",
  department: "legal",
  level: 2,
  sites: 2,
  since: "2026-12-13T08:00:00Z",
  steps: [unreachableStep("t1", "MX-0007", "Approve the lease"), unreachableStep("t2", "MX-0009", "Approve the lease")],
};

test("issue 423: steps no one can take are listed by cause, and Fix in People opens that level's department", async () => {
  adminApi({ "GET /app/admin/attention": () => json([]), "GET /app/admin/attention/unreachable": () => json([LEGAL_L2]) });
  renderAt("/app/admin/attention");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Legal · L2.*2 steps at 2 sites/ }));
  expect(await screen.findAllByText(/Approve the lease/)).toHaveLength(2);
  expect(screen.getByRole("link", { name: "MX-0009" }).getAttribute("href")).toBe("/app/cases/MX-0009");
  await user.click(screen.getByRole("link", { name: "Fix in People" }));
  expect(await screen.findByText("Steps for Legal · L2 wait for someone")).toBeDefined();
  expect(await within(await screen.findByRole("table", { name: "People" })).findByText("Priya")).toBeDefined(); // Legal's people
});

test("issue 423: nothing out of reach says so", async () => {
  adminApi({ "GET /app/admin/attention": () => json([]), "GET /app/admin/attention/unreachable": () => json([]) });
  renderAt("/app/admin/attention");
  expect(await screen.findByText("Every open step has someone who can take it.")).toBeDefined();
});

test("issue 423: Give to a person sends the steps with a reason and names the one refused", async () => {
  const seen = adminApi({
    "GET /app/admin/attention": () => json([]),
    "GET /app/admin/attention/unreachable": () => json([LEGAL_L2]),
    "POST /app/admin/attention/unreachable/give": () =>
      json({ done: ["t1"], refused: [{ task_id: "t2", reason: "Priya filled in, helped with or corrected this, or approved an earlier step; someone else must approve" }] }),
  });
  renderAt("/app/admin/attention");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Legal · L2/ }));
  await user.click(screen.getByRole("button", { name: "Give to a person: Legal · L2" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Give to a person: Legal · L2" }));
  const give = dialog.getByRole("button", { name: "Give" });
  expect((give as HTMLButtonElement).disabled).toBe(true); // nobody chosen, no reason
  await user.click(dialog.getByLabelText("Person", { selector: "input" }));
  await user.click(await screen.findByRole("option", { name: "Priya", hidden: true }));
  await user.type(dialog.getByRole("textbox", { name: /Reason/ }), "Covering for Asha");
  await user.click(give);
  expect(await dialog.findByText(/MX-0009: Approve the lease: Priya filled in, helped with or corrected this/)).toBeDefined();
  const posted = seen.filter((r) => r.method === "POST");
  expect(await Promise.all(posted.map((r) => r.json()))).toEqual([{ task_ids: ["t1", "t2"], user_id: PRIYA.id, reason: "Covering for Asha" }]);
});

test("issue 423: Offer to a team sends the chosen steps to a department and level", async () => {
  let causes = [LEGAL_L2];
  const seen = adminApi({
    "GET /app/admin/attention": () => json([]),
    "GET /app/admin/attention/unreachable": () => json(causes),
    "POST /app/admin/attention/unreachable/offer": () => {
      causes = [];
      return json({ done: ["t2"], refused: [] });
    },
  });
  renderAt("/app/admin/attention");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Legal · L2/ }));
  await user.click(screen.getByRole("button", { name: "Offer to a team: Legal · L2" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Offer to a team: Legal · L2" }));
  await user.click(dialog.getByRole("checkbox", { name: "MX-0007: Approve the lease" })); // only the other one
  await user.click(dialog.getByLabelText("Team", { selector: "input" }));
  await user.click(await screen.findByRole("option", { name: "Legal · L1", hidden: true }));
  await user.click(dialog.getByRole("button", { name: "Offer" }));
  expect(await screen.findByText("Every open step has someone who can take it.")).toBeDefined();
  const posted = seen.filter((r) => r.method === "POST");
  expect(await Promise.all(posted.map((r) => r.json()))).toEqual([{ task_ids: ["t2"], department: "legal", level: 1 }]);
});

// --- missing details (#424) ------------------------------------------------------------------------

const FIRE_NOC = {
  id: "md-1",
  case_code: "MX-0007",
  flow: "store_launch",
  step: "legal_dd",
  step_name: "Fill DD checklist",
  release_version: 2,
  status: "open",
  fields: [{ key: "fire_noc", label: "Fire NOC number" }],
  asked: "Legal · L1",
  form: {
    schema: { type: "object", properties: { fire_noc: { type: "string", title: "Fire NOC number" } }, required: ["fire_noc"] },
    layout: [{ key: "s", title: "Fire safety", rows: [[{ field: "fire_noc" }]] }],
  },
  prefill: {},
  reason: null,
  since: "2026-12-01T09:00:00Z",
};

test("#424: the request's page asks only its fields, shows the API's field errors, and saves", async () => {
  let tries = 0;
  const calls = signedInApi(sampleUi, {
    "GET /app/missing-details/md-1": () => json(FIRE_NOC),
    "POST /app/missing-details/md-1": () =>
      ++tries === 1
        ? json({ type: "about:blank", title: "x", status: 422, detail: "x", request_id: "r", errors: [{ path: "/fire_noc", message: "Not a NOC number" }] }, 422)
        : new Response(null, { status: 204 }),
  });
  renderAt("/app/missing-details/md-1");
  expect(await screen.findByRole("heading", { name: "Missing details · MX-0007" })).toBeDefined();
  expect(screen.getByText(/Release v2 needs Fire NOC number for this site/)).toBeDefined();
  const user = userEvent.setup();
  await user.type(screen.getByRole("textbox", { name: /Fire NOC number/ }), "N-1");
  await user.click(screen.getByRole("button", { name: "Save details" }));
  expect(await screen.findByText("Not a NOC number")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Save details" }));
  await waitFor(() => expect(calls.filter((c) => c === "POST /app/missing-details/md-1")).toHaveLength(2));
});

test("issue 475: a missing detail locked to an earlier field opens filled and read-only", async () => {
  const locked = structuredClone(FIRE_NOC);
  Object.assign(locked.form.schema.properties.fire_noc, { readOnly: true });
  signedInApi(sampleUi, { "GET /app/missing-details/md-1": () => json({ ...locked, prefill: { fire_noc: "N-7" } }) });
  renderAt("/app/missing-details/md-1");
  const input = (await screen.findByRole("textbox", { name: /Fire NOC number/ })) as HTMLInputElement;
  expect([input.value, input.readOnly]).toEqual(["N-7", true]);
});

test("#622 review: a missing detail over an earlier field's limit is said before it is sent", async () => {
  const limited = structuredClone(FIRE_NOC);
  Object.assign(limited.form.schema.properties.fire_noc, { type: "number", "x-zm-type": "number", "x-zm-validate": { max: { field: "budget" } } });
  const calls = signedInApi(sampleUi, {
    "GET /app/missing-details/md-1": () => json({ ...limited, given: { budget: 10 } }),
    "POST /app/missing-details/md-1": () => new Response(null, { status: 204 }),
  });
  renderAt("/app/missing-details/md-1");
  const user = userEvent.setup();
  await user.type(await screen.findByRole("textbox", { name: /Fire NOC number/ }), "11");
  await user.click(screen.getByRole("button", { name: "Save details" }));
  expect(await screen.findByText("At most 10")).toBeDefined();
  expect(calls).not.toContain("POST /app/missing-details/md-1");
});

test("#424: Needs attention lists stuck missing details; Waive sends a reason", async () => {
  let listed = [{ request: FIRE_NOC, why: "nobody", working_days: 3 }];
  const seen = adminApi({
    "GET /app/admin/attention": () => json([]),
    "GET /app/admin/attention/unreachable": () => json([]),
    "GET /app/admin/attention/missing-details": () => json(listed),
    "POST /app/missing-details/md-1/waive": () => {
      listed = [];
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/app/admin/attention");
  const list = within(await screen.findByRole("list", { name: "Missing details" }));
  expect(list.getByText(/Nobody can fill them in · Fill DD checklist · asked of Legal · L1/)).toBeDefined();
  expect(list.getByRole("link", { name: "Fill in: MX-0007" }).getAttribute("href")).toBe("/app/missing-details/md-1");
  const user = userEvent.setup();
  await user.click(list.getByRole("button", { name: "Waive for this site: MX-0007" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Waive for this site: MX-0007" }));
  const waive = dialog.getByRole("button", { name: "Waive" });
  expect((waive as HTMLButtonElement).disabled).toBe(true); // no reason yet
  await user.type(dialog.getByRole("textbox", { name: /Reason/ }), "No NOC needed in this state");
  await user.click(waive);
  expect(await screen.findByText("No missing details are stuck.")).toBeDefined();
  expect(await bodies(seen, "POST")).toEqual([{ reason: "No NOC needed in this state" }]);
});

// --- workflow canvas and the admin's own Claude ----------------------------------------------------

const FLOW = {
  org: { departments: [{ key: "legal", name: "Legal", levels: [{ level: 1, name: "Executive" }] }] },
  flows: [{ key: "launch", name: "Site launch", case_label: "Site", stages: [{ key: "legal", name: "Legal", after: [], tasks: [{ id: "dd", name: "Due diligence", performer: { department: "legal", level: 1 }, form: "dd" }] }] }],
  fields: {},
  forms: {},
};
const DRAWN = { ...FLOW, flows: FLOW.flows.map((f) => ({ ...f, stages: [...f.stages, { key: "env", name: "Environment check", after: ["legal"], tasks: [] }] })) };
const RUNNING = { version: 3, published_at: "2026-12-12T09:00:00Z", workflow: FLOW, changed: null };
const CHANGED = { ...RUNNING, changed: { workflow: DRAWN, changes: ["Add stage env (Environment check)"], problems: [] } };

test("a client admin asks for a change, sees it drawn, and sends it for review", async () => {
  let now: object = RUNNING;
  const seen = adminApi({
    "GET /app/admin/workflow": () => json(now),
    "POST /app/admin/workflow/ask": () => ((now = CHANGED), json({ ...CHANGED, reply: "Environment check now starts after Legal." })),
    "POST /app/admin/workflow/send": () => ((now = RUNNING), json({ ...REQUESTED, id: "c9", kind: "change_flow", payload: {}, status: "submitted" }, 201)),
  });
  renderAt("/app/admin/workflow");
  const user = userEvent.setup();
  expect(await screen.findByText(/Version 3, live since/)).toBeDefined();
  expect(nav().getByRole("button", { name: "Workflow" }).getAttribute("aria-current")).toBe("page");
  expect(screen.queryByRole("button", { name: "Send for review" })).toBeNull(); // nothing to send yet

  await user.type(screen.getByRole("textbox", { name: "What should change?" }), "Add an environment check after Legal{Enter}");
  expect(await screen.findByText("Environment check now starts after Legal.")).toBeDefined();
  expect(await screen.findByRole("region", { name: "Changes not sent yet" })).toBeDefined();
  await user.type(screen.getByRole("textbox", { name: "Note for the reviewer" }), "The municipality asks for it");
  await user.click(screen.getByRole("button", { name: "Send for review" }));
  expect(await screen.findByText(/We have your change/)).toBeDefined();
  await vi.waitFor(() => expect(screen.queryByRole("region", { name: "Changes not sent yet" })).toBeNull());
  expect(await bodies(seen, "POST")).toEqual([{ messages: [{ who: "me", text: "Add an environment check after Legal" }] }, { note: "The municipality asks for it" }]);
});

test("an assistant that can't answer leaves the message in the box; a change that no longer fits can't be sent", async () => {
  const stuck = { ...CHANGED, changed: { ...CHANGED.changed, problems: [{ path: "", message: "The live workflow changed in the same place. Start over." }] } };
  const seen = adminApi({
    "GET /app/admin/workflow": () => json(stuck),
    "POST /app/admin/workflow/ask": () => problem(503, "The assistant can't answer right now"),
    "DELETE /app/admin/workflow/changes": () => new Response(null, { status: 204 }),
  });
  renderAt("/app/admin/workflow");
  const user = userEvent.setup();
  expect(await screen.findByText("The live workflow changed in the same place. Start over.")).toBeDefined();
  expect(screen.getByRole("button", { name: "Send for review" })).toHaveProperty("disabled", true);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "What should change?" });
  await user.type(box, "Rename Legal{Enter}");
  expect(await screen.findByText("The assistant can't answer right now")).toBeDefined();
  await vi.waitFor(() => expect(box.value).toBe("Rename Legal"));

  await user.click(screen.getByRole("button", { name: "Start over" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Throw these changes away?" })).getByRole("button", { name: "Throw away" }));
  await vi.waitFor(() => expect(seen.some((r) => r.method === "DELETE")).toBe(true));
});

test("a sent workflow change opens on the canvas from Change requests, with our answer", async () => {
  const flow = { ...REQUESTED, id: "c9", kind: "change_flow", payload: { kind: "change_flow", base_version: 3, changes: ["Add stage env (Environment check)"] }, status: "rejected", review_note: "Legal already checks this" };
  changesApi({
    "GET /app/admin/change-requests": () => json([flow]),
    "GET /app/admin/change-requests/c9": () => json(flow),
    "GET /app/admin/change-requests/c9/workflow": () => json({ version: 3, before: FLOW, after: DRAWN }),
  });
  renderAt("/app/admin/change-requests");
  await userEvent.setup().click(await screen.findByRole("link", { name: "Workflow: Add stage env (Environment check)" }));
  expect(await screen.findByRole("heading", { name: "Requested change" })).toBeDefined();
  expect(screen.getByText("Legal already checks this")).toBeDefined();
  expect(await screen.findByRole("region", { name: "Changes asked for" })).toBeDefined();
  expect(screen.queryByRole("textbox")).toBeNull(); // to look at only
});

test("a client admin connects their own Claude: the token shows once, in the command, for /app/mcp", async () => {
  const made = { id: "t9", name: "Claude", created_at: "2026-12-14T09:00:00Z", last_used_at: null };
  let tokens: object[] = [];
  adminApi({
    "GET /app/admin/assistant-tokens": () => json(tokens),
    "POST /app/admin/assistant-tokens": () => ((tokens = [made]), json({ ...made, token: "zmcat_s3cret" }, 201)),
    "DELETE /app/admin/assistant-tokens/t9": () => ((tokens = []), new Response(null, { status: 204 })),
  });
  renderAt("/app/admin/assistants");
  const user = userEvent.setup();
  expect(await screen.findByText("Change the live workflow")).toBeDefined(); // under "It can't"
  await user.type(screen.getByRole("textbox", { name: /Token name/ }), "Claude");
  await user.click(screen.getByRole("button", { name: "Create token" }));
  expect(await screen.findByDisplayValue("zmcat_s3cret")).toBeDefined();
  expect(screen.getByText(/^claude mcp add --transport http .+\/app\/mcp --header "Authorization: Bearer zmcat_s3cret"$/)).toBeDefined();
  await user.click(await screen.findByRole("button", { name: "Revoke Claude" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Revoke Claude?" })).getByRole("button", { name: "Revoke" }));
  await vi.waitFor(() => expect(screen.queryByDisplayValue("zmcat_s3cret")).toBeNull());
  expect(screen.queryByText(/zmcat_s3cret/)).toBeNull(); // a dead token isn't offered
});

// issue 555: the Archive page
test("issue 555: whoever may archive finds the Archive page, with who, when and why, and restores a case", async () => {
  const gone = { code: "MX-0009", flow: "store_launch", title: "Whitefield", status: "completed", archived_at: "2026-12-01T09:00:00Z", by_name: "Priya", reason: "Opened twice" };
  let rows = [
    { ...gone, can_restore: true },
    { ...gone, code: "MX-0008", title: "Hebbal", by_name: null, reason: "Ended more than 90 days ago", can_restore: false },
  ];
  const calls = signedInApi({ ...sampleUi, archive: true }, {
    "GET /app/archive": () => json(rows),
    "POST /app/cases/MX-0009/restore": () => {
      rows = rows.slice(1);
      return json({ code: "MX-0009", archived: false });
    },
  });
  renderAt("/app");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Archive" }));
  const table = await screen.findByRole("table", { name: "Archived cases" });
  const row = (await within(table).findByRole("link", { name: "MX-0009" })).closest("tr");
  expect(row?.textContent).toMatch(/Whitefield.*Completed.*Priya.*2026.*Opened twice/);
  expect(within(table).getByText("By itself")).toBeDefined();
  expect(within(table).queryByRole("button", { name: "Restore MX-0008" })).toBeNull();
  await user.click(within(table).getByRole("button", { name: "Restore MX-0009" }));
  await waitFor(() => expect(within(table).queryByText("MX-0009")).toBeNull());
  expect(calls).toContain("POST /app/cases/MX-0009/restore");
});

test("issue 555: older archived cases than the first page load from the last one's date", async () => {
  const page = (code: string, day: string) => [{ code, flow: "store_launch", title: code, status: "completed", archived_at: `2026-12-${day}T09:00:00Z`, by_name: null, reason: null, can_restore: true }];
  const asked: (string | null)[] = [];
  signedInApi({ ...sampleUi, archive: true }, {
    "GET /app/archive": (r: Request) => {
      const before = new URL(r.url).searchParams.get("before");
      asked.push(before);
      return before ? json(page("MX-0001", "01")) : new Response(JSON.stringify(page("MX-0009", "09")), { headers: { "Content-Type": "application/json", "X-Truncated": "true" } });
    },
  });
  renderAt("/app/admin/archive");
  expect(await screen.findByRole("link", { name: "MX-0009" })).toBeDefined();
  await userEvent.setup().click(screen.getByRole("button", { name: "Load older ones" }));
  expect(await screen.findByRole("link", { name: "MX-0001" })).toBeDefined();
  expect(screen.getByRole("link", { name: "MX-0009" })).toBeDefined();
  expect(asked).toEqual([null, "2026-12-09T09:00:00Z"]);
  expect(screen.queryByRole("button", { name: "Load older ones" })).toBeNull();
});

test("issue 555: nobody else sees the Archive page", async () => {
  signedInApi(sampleUi);
  renderAt("/app/admin/archive");
  expect(await screen.findByRole("heading", { name: "Page not found" })).toBeDefined();
  expect(screen.queryByRole("button", { name: "Archive" })).toBeNull();
});

// issue 556: Junk, and deleting for good
const inJunk = { code: "MX-0009", flow: "store_launch", title: "Whitefield", status: "completed", junked_at: "2026-12-01T09:00:00Z", by_name: "Priya", reason: "A test", can_take_out: true, can_delete: true, can_agree: false, asked: null };

test("issue 556: deleting a case is asked for once its code is typed, and waits for someone else", async () => {
  let asked = false;
  const calls = signedInApi({ ...sampleUi, archive: true }, {
    "GET /app/archive": () => json([]),
    "GET /app/junk": () => json([asked ? { ...inJunk, can_delete: false, asked: { by_name: "Priya", at: "2026-12-02T09:00:00Z", reason: "A test" } } : inJunk, { ...inJunk, code: "MX-0010", can_delete: false }]),
    "GET /app/cases/MX-0009/junk/delete": () =>
      json({ steps: 4, files: 1, comments: 0, parent: { code: "PA-0001", waiting: true }, children: ["VN-0002"], hidden_children: 1 }),
    "POST /app/cases/MX-0009/junk/delete": () => {
      asked = true;
      return json({ code: "MX-0009", state: "asked" });
    },
  });
  renderAt("/app/admin/archive");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("radio", { name: "Junk" }));
  const table = await screen.findByRole("table", { name: "Cases in Junk" });
  expect(await within(table).findByRole("button", { name: "Take out MX-0010" })).toBeDefined();
  expect(within(table).queryByRole("button", { name: "Delete MX-0010" })).toBeNull();
  await user.click(within(table).getByRole("button", { name: "Delete MX-0009" }));
  const dialog = await screen.findByRole("dialog", { name: "Delete MX-0009 for good" });
  expect(await within(dialog).findByText(/4 steps, 1 file and 0 comments go.*backups keep the data until they expire/)).toBeDefined();
  expect(within(dialog).getByText(/PA-0001 opened this case and waits for it/)).toBeDefined();
  expect(within(dialog).getByText(/aren't deleted: VN-0002, 1 case you can't see/)).toBeDefined();
  expect(within(dialog).getByText(/don't write names/)).toBeDefined();
  expect(within(dialog).getByText(/one asks, another agrees/)).toBeDefined();
  const send = within(dialog).getByRole<HTMLButtonElement>("button", { name: "Ask to delete" });
  await user.type(within(dialog).getByRole("textbox", { name: "Reason" }), "A test");
  await user.type(within(dialog).getByRole("textbox", { name: "Type MX-0009 to confirm" }), "MX-000");
  expect(send.disabled).toBe(true);
  await user.type(within(dialog).getByRole("textbox", { name: "Type MX-0009 to confirm" }), "9");
  await user.click(send);
  expect(await within(table).findByText(/Priya asked to delete it: someone else has to agree/)).toBeDefined();
  expect(within(table).queryByRole("button", { name: "Delete MX-0009" })).toBeNull();
  expect(calls).toContain("POST /app/cases/MX-0009/junk/delete");
});

test("issue 556: older cases in Junk than the first page load from the last one's date", async () => {
  const asked: (string | null)[] = [];
  signedInApi({ ...sampleUi, archive: true }, {
    "GET /app/archive": () => json([]),
    "GET /app/junk": (r: Request) => {
      const before = new URL(r.url).searchParams.get("before");
      asked.push(before);
      return before ? json([{ ...inJunk, code: "MX-0001" }]) : new Response(JSON.stringify([inJunk]), { headers: { "Content-Type": "application/json", "X-Truncated": "true" } });
    },
  });
  renderAt("/app/admin/archive");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("radio", { name: "Junk" }));
  await user.click(await screen.findByRole("button", { name: "Load older ones" }));
  expect(await screen.findByRole("link", { name: "MX-0001" })).toBeDefined();
  expect(screen.getByRole("link", { name: "MX-0009" })).toBeDefined();
  expect(asked).toEqual([null, "2026-12-01T09:00:00Z"]);
  expect(screen.queryByRole("button", { name: "Load older ones" })).toBeNull();
});

test("issue 556: an archived case goes to Junk with a reason; it is deleted once a second person agrees", async () => {
  let may = false;
  const away = { code: "MX-0007", flow: "store_launch", title: "Hebbal", status: "completed", archived_at: "2026-12-01T09:00:00Z", by_name: "Priya", reason: "Old", can_restore: true, can_junk: true };
  const calls = signedInApi({ ...sampleUi, archive: true }, {
    "GET /app/archive": () => json([away]),
    "POST /app/cases/MX-0007/junk": () => json({ code: "MX-0007", junked: true }),
    "GET /app/junk": () => json([{ ...inJunk, can_delete: false, can_agree: true, asked: { by_name: "Ravi", at: "2026-12-02T09:00:00Z", reason: "Never opened" } }]),
    "GET /app/cases/MX-0009/junk/delete": () => json({ steps: 1, files: 0, comments: 0, parent: null, children: [], hidden_children: 0 }),
    "POST /app/cases/MX-0009/junk/agree": () => (may ? json({ code: "MX-0009", state: "deleting" }) : json({ detail: "Whoever asked may not delete it any more" }, 409)),
    "GET /app/junk/deleted": () =>
      json([
        { code: "MX-0009", flow: "store_launch", state: "deleting", at: "2026-12-02T09:00:00Z", by_name: "Ravi", agreed_by_name: "Priya", reason: "Never opened" },
        { code: "MX-0001", flow: "store_launch", state: "done", at: "2026-11-02T09:00:00Z", by_name: null, agreed_by_name: "Ravi", reason: "A test" },
      ]),
  });
  renderAt("/app/admin/archive");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Move MX-0007 to Junk" }));
  const move = await screen.findByRole("dialog", { name: "Move MX-0007 to Junk" });
  expect(within(move).getByRole<HTMLButtonElement>("button", { name: "Move to Junk" }).disabled).toBe(true);
  await user.type(within(move).getByRole("textbox", { name: "Reason" }), "A test");
  await user.click(within(move).getByRole("button", { name: "Move to Junk" }));
  await waitFor(() => expect(calls).toContain("POST /app/cases/MX-0007/junk"));
  await user.click(await screen.findByRole("radio", { name: "Junk" }));
  expect(await screen.findByText(/Ravi asked to delete it: someone else has to agree/)).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Agree MX-0009" }));
  const dialog = await screen.findByRole("dialog", { name: "Delete MX-0009 for good" });
  expect(await within(dialog).findByText(/Ravi asked on .*: Never opened/)).toBeDefined();
  await user.type(within(dialog).getByRole("textbox", { name: "Type MX-0009 to confirm" }), "MX-0009");
  await user.click(within(dialog).getByRole("button", { name: "Agree and delete" }));
  expect(await within(dialog).findByText("Whoever asked may not delete it any more")).toBeDefined();
  may = true;
  await user.click(within(dialog).getByRole("button", { name: "Agree and delete" }));
  const log = await screen.findByRole("table", { name: "Deleted cases" });
  expect((await within(log).findByText("MX-0009")).closest("tr")?.textContent).toMatch(/Being deleted.*Ravi, agreed by Priya/);
  expect(within(log).getByText("MX-0001").closest("tr")?.textContent).toMatch(/Deleted.*Someone who left, agreed by Ravi/);
});
