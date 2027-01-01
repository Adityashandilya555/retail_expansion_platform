import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { headline, progress } from "./ReleaseChange";
import { byStage, changedLine, RunningSites, shownSteps, startedBy } from "./RunningSites";

type MoveOut = components["schemas"]["MoveOut"];
type OverviewOut = components["schemas"]["OverviewOut"];
type PreviewOut = components["schemas"]["PreviewOut"];
type SiteOut = components["schemas"]["SiteOut"];
type ChangeIn = components["schemas"]["ChangeIn"];
type ChangeOut = NonNullable<OverviewOut["change"]>;
const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const OWNER = "7a2c3b4d-0000-4000-8000-000000000001";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail: string) => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);

afterEach(() => vi.unstubAllGlobals());

const fireNoc = { stage: "legal", stage_name: "Legal", task: "legal_fire_noc", name: "Fire NOC upload", would_run: true };
const kyc = { stage: "legal", stage_name: "Legal", task: "legal_kyc", name: "KYC check", would_run: true };
const byRule = { stage: "legal", stage_name: "Legal", task: "legal_waiver", name: "Waiver", would_run: false };
const finance = { kind: "decision" as const, rule: "ca_route", stage: "legal", was: "Finance L3", now: "Otherwise" };

const moved: MoveOut = {
  id: "5f1a0f8e-2b7c-4c1e-9a3d-7e6b5c4d3a21",
  from_version: 1,
  to_version: 2,
  cases: 2,
  status: "done",
  batches: [],
  moved: 2,
  started_at: "2026-12-15T09:00:00Z",
  finished_at: "2026-12-15T09:01:00Z",
  started_by: null,
  skipped: { "MX-0012": [fireNoc] },
  rechecks: {},
};

const overview: OverviewOut = { to_version: 5, older: [{ version: 3, sites: 3 }, { version: 4, sites: 1 }], change: null, moves: [] };
const nothingOlder: OverviewOut = { to_version: 2, older: [], change: null, moves: [] };
const KEY = "decision:legal:ca_route";

const site = (code: string, over: Partial<SiteOut>): SiteOut => ({
  code,
  version: 3,
  flow: "store_launch",
  stages: ["Legal"],
  open_steps: ["Save agreement"],
  outcome: "moves",
  reason: "moves as it is",
  groups: [],
  keep_only: false,
  notes: [],
  problems: [],
  skipped: [],
  ...over,
});

/** The API's sort, enough of it: MX-0011 and MX-0015 passed the changed Finance approval; MX-0011's own choice beats
 * the rule's, and MX-0015 can't have its stage redone unless `canReopen`. */
function sortFor(body: ChangeIn, canReopen = false): PreviewOut {
  const group = body.changed[KEY] ?? "leave";
  const changedSite = (code: string, keepOnly: boolean) => {
    const choice = body.sites[code] ?? group;
    const outcome = choice === "leave" || (choice === "reopen" && keepOnly) ? "stays" : choice === "keep" ? "moves_keeping" : "moves_reopening";
    const reason = outcome === "stays" ? "changed rule: left on v3" : outcome === "moves_keeping" ? "moves, keeping what was decided" : "moves, then its stage is redone";
    return site(code, { outcome, reason, choice, own: body.sites[code] ?? null, groups: [KEY], keep_only: keepOnly });
  };
  const sites = [
    site("MX-0009", { skipped: [kyc] }),
    changedSite("MX-0011", false),
    changedSite("MX-0015", !canReopen),
    site("MX-0007", { version: 4, outcome: "fix", reason: "Finance review needs an approver above Ravi", blocked: "fix", problems: ["Finance review needs an approver above Ravi"] }),
  ];
  const counts = Object.fromEntries(["moves", "moves_keeping", "moves_reopening", "stays", "later", "fix", "finishes"].map((o) => [o, sites.filter((s) => s.outcome === o).length]));
  return {
    to_version: 5,
    counts,
    groups: [
      {
        key: KEY,
        kind: "decision",
        rule: "ca_route",
        rule_name: "Finance approval",
        stage: "legal",
        stage_name: "Legal",
        sites: ["MX-0011", "MX-0015"],
        pairs: [{ was: "Finance L3", now: "Finance L2", count: 2 }],
        choice: group,
        set_by: null,
        can_reopen: canReopen,
        can_ask: false,
        imported: false,
      },
    ],
    sites,
    not_run: [{ stage: "legal", stage_name: "Legal", steps: [{ task: "legal_kyc", name: "KYC check", sites: ["MX-0009"] }] }],
    asked: [{ label: "Fire NOC number", sites: ["MX-0009"] }],
  };
}

const openChange: ChangeOut = {
  id: "9b8f2c1d-1111-4000-8000-000000000434",
  to_version: 5,
  codes: null,
  changed: { [KEY]: { choice: "keep", by: OWNER, as: "owner", at: "2026-12-18T09:00:00Z" } },
  sites: {},
  started_by: OWNER,
  started_as: "owner",
  status: "open",
  next_check_at: "2026-12-18T09:10:00Z",
  counts: { moves: 1, later: 3 },
  checked_at: "2026-12-18T09:00:00Z",
  created_at: "2026-12-18T09:00:00Z",
  closed_at: null,
  moved: 12,
  moving: 2,
};

type Sent = { method: string; path: string; query: string; body: unknown };

/** The console's API, by "METHOD path" (the client's own prefix left out); every request is recorded. */
function draw(answers: Record<string, (r: Request, body: unknown) => Response | Promise<Response>>, scheme?: "light" | "dark") {
  const sent: Sent[] = [];
  const all: typeof answers = {
    "GET /migration/moves": () => json([]),
    "GET /release-change": () => json(nothingOlder),
    // what this client calls its cases (zm_schema.locale.case_nouns), from the dashboard's overview
    "GET /owner/clients/overview": () => json([{ id: CLIENT, case_nouns: { one: "site", many: "sites" } }]),
    "POST /release-change/preview": (_r, body) => json(sortFor(body as ChangeIn)),
    ...answers,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const url = new URL(r.url);
      const path = url.pathname.replace(`/owner/clients/${CLIENT}`, "");
      const text = r.method === "GET" ? "" : await r.clone().text();
      const body: unknown = text ? JSON.parse(text) : null;
      sent.push({ method: r.method, path, query: url.search, body });
      const answer = all[`${r.method} ${path}`];
      return answer ? answer(r, body) : json({});
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RunningSites clientId={CLIENT} />
    </QueryClientProvider>,
    { scheme },
  );
  return { sent, user: userEvent.setup() };
}

const previews = (sent: Sent[]) => sent.filter((r) => r.path === "/release-change/preview").map((r) => r.body);
const stages = () => json([{ key: "legal", name: "Legal" }, { key: "design", name: "Design" }]);
const repairPreview = { cancels: [{ task_id: "t1", name: "Upload 2D layout", stage: "design" }], starts: ["legal"], notes: [] };

test("issue 434: the header counts the sites per older release", () => {
  const sites = { one: "site", many: "sites" };
  expect(headline(overview, sites)).toBe("v5 is live. 4 sites run on older releases (v3: 3, v4: 1).");
  expect(headline({ to_version: 5, older: [{ version: 3, sites: 1 }] }, sites)).toBe("v5 is live. 1 site runs on an older release (v3: 1).");
  // another client's words for its cases; "cases" when they aren't known
  expect(headline(overview, { one: "work order", many: "work orders" })).toBe("v5 is live. 4 work orders run on older releases (v3: 3, v4: 1).");
  expect(headline(overview)).toBe("v5 is live. 4 cases run on older releases (v3: 3, v4: 1).");
  expect(progress(openChange)).toBe("12 moved · 2 moving · 3 move later");
});

test("issue 434: the panel previews once, counts each outcome, and a count filters the sites", async () => {
  const { sent, user } = draw({ "GET /release-change": () => json(overview) });
  expect(await screen.findByText("v5 is live. 4 sites run on older releases (v3: 3, v4: 1).")).toBeDefined();
  const strip = await screen.findByRole("group", { name: "Outcomes" });
  expect(within(strip).getByRole("button", { name: "1 moves" })).toBeDefined();
  expect(within(strip).getByRole("button", { name: "2 stays" })).toBeDefined();
  expect(within(strip).getByRole("button", { name: "1 needs a fix" })).toBeDefined();
  expect(within(strip).getByRole("button", { name: "0 moves later" })).toHaveProperty("disabled", true);
  expect(previews(sent)).toEqual([{ changed: {}, sites: {} }]); // once, with the defaults
  // after the move: what is asked and what won't run
  expect(within(screen.getByRole("list", { name: "Missing details asked" })).getByText("1 site is asked for Fire NOC number: MX-0009")).toBeDefined();
  expect(within(screen.getByRole("list", { name: "New steps not run" })).getByText("KYC check (Legal): MX-0009")).toBeDefined();
  // the sites are collapsed until asked for
  expect(screen.queryByRole("table")).toBeNull();
  await user.click(within(strip).getByRole("button", { name: "2 stays" }));
  const table = await screen.findByRole("table", { name: "Sites: stays" });
  expect(within(table).getByText("MX-0011")).toBeDefined();
  expect(within(table).getByText("MX-0015")).toBeDefined();
  expect(within(table).queryByText("MX-0009")).toBeNull();
  expect(within(table).getAllByText("changed rule: left on v3")).toHaveLength(2);
  await user.click(within(strip).getByRole("button", { name: "1 needs a fix" }));
  const fixes = screen.getByRole("table", { name: "Sites: needs a fix" });
  expect(within(fixes).getByText("Finance review needs an approver above Ravi")).toBeDefined();
  expect(within(fixes).getByRole("button", { name: "Repair MX-0007" })).toBeDefined(); // the Repair menu for a fix
  await user.click(screen.getByRole("button", { name: "Showing: needs a fix. Show all" }));
  expect(within(screen.getByRole("table", { name: "Sites on older releases" })).getAllByRole("row")).toHaveLength(5);
  expect(previews(sent)).toHaveLength(1); // filtering asks Operaton nothing
  await expectNoAxeViolations();
});

test("issue 434: a rule card's choice previews again; redo is off with its reason when no site can be redone", async () => {
  const { sent, user } = draw({ "GET /release-change": () => json(overview) });
  const card = await screen.findByRole("group", { name: "Decision changed: Finance approval in Legal" });
  expect(within(card).getByText("2 sites: MX-0011, MX-0015")).toBeDefined();
  expect(within(card).getByText("was Finance L3 → now Finance L2: 2 sites")).toBeDefined();
  expect(within(card).getByRole("radio", { name: "Leave on old release" })).toHaveProperty("checked", true);
  expect(within(card).getByRole("radio", { name: "Move, then redo the stage" })).toHaveProperty("disabled", true);
  expect(within(card).getByText("The stage can't be redone: the new rule skips it for every one of these sites.")).toBeDefined();
  await user.click(within(card).getByRole("radio", { name: "Move, keep what was decided" }));
  await waitFor(() => expect(previews(sent)).toEqual([{ changed: {}, sites: {} }, { changed: { [KEY]: "keep" }, sites: {} }]));
  expect(await screen.findByRole("button", { name: "2 moves, keeping decisions" })).toBeDefined();
  expect(sent.some((r) => r.method === "PATCH" || r.path === "/release-change/stop" || (r.method === "POST" && r.path === "/release-change"))).toBe(false); // no change open: nothing saved
});

test("issue 434: redo is offered when a site of the rule can be redone", async () => {
  draw({ "GET /release-change": () => json(overview), "POST /release-change/preview": (_r, body) => json(sortFor(body as ChangeIn, true)) });
  const card = await screen.findByRole("group", { name: "Decision changed: Finance approval in Legal" });
  expect(within(card).getByRole("radio", { name: "Move, then redo the stage" })).toHaveProperty("disabled", false);
  expect(within(card).queryByText(/can't be redone/)).toBeNull();
});

test("issue 434: the per-site menu sets a site's own choice; Follow the rule takes it back", async () => {
  const { sent, user } = draw({ "GET /release-change": () => json(overview) });
  await user.click(await screen.findByRole("button", { name: "Show all 4 sites" }));
  const table = screen.getByRole("table", { name: "Sites on older releases" });
  expect(within(table).queryByRole("button", { name: "Choice for MX-0009" })).toBeNull(); // no changed decision: nothing to choose
  await user.click(within(table).getByRole("button", { name: "Choice for MX-0011" }));
  expect(screen.getByRole("menuitem", { name: "Redo" })).toBeDefined();
  await user.click(screen.getByRole("menuitem", { name: "Keep" }));
  await waitFor(() => expect(previews(sent).at(-1)).toEqual({ changed: {}, sites: { "MX-0011": "keep" } }));
  expect(await within(table).findByRole("button", { name: "Choice for MX-0011" })).toHaveProperty("textContent", "Keep");
  // MX-0015's stage can't be redone
  await user.click(within(table).getByRole("button", { name: "Choice for MX-0015" }));
  expect(screen.getByRole("menuitem", { name: "Redo" })).toHaveProperty("disabled", true);
  await user.keyboard("{Escape}");
  await user.click(within(table).getByRole("button", { name: "Choice for MX-0011" }));
  await user.click(screen.getByRole("menuitem", { name: "Follow the rule" }));
  // the defaults' preview is still at hand: no new call to Operaton
  await waitFor(() => expect(within(table).getByRole("button", { name: "Choice for MX-0011" })).toHaveProperty("textContent", "Follows the rule"));
  expect(previews(sent)).toEqual([{ changed: {}, sites: {} }, { changed: {}, sites: { "MX-0011": "keep" } }]);
});

test("issue 434: Start moving confirms with the counts, then opens the change with the choices", async () => {
  let current: OverviewOut = overview;
  const { sent, user } = draw({
    "GET /release-change": () => json(current),
    "POST /release-change": () => {
      current = { ...overview, change: { ...openChange, moved: 0, moving: 0, counts: {} } };
      return json(current.change, 201);
    },
  });
  const card = await screen.findByRole("group", { name: "Decision changed: Finance approval in Legal" });
  await user.click(within(card).getByRole("radio", { name: "Move, keep what was decided" }));
  await screen.findByRole("button", { name: "2 moves, keeping decisions" });
  await user.click(screen.getByRole("button", { name: "Start moving" }));
  const dialog = await screen.findByRole("dialog", { name: "Start moving to v5?" });
  const lines = within(dialog).getByRole("list", { name: "What happens" });
  expect(within(lines).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["1 moves", "2 moves, keeping decisions", "1 needs a fix"]);
  expect(within(dialog).getByText(/Moves can't be undone/)).toBeDefined();
  expect(sent.some((r) => r.method === "POST" && r.path === "/release-change")).toBe(false); // not before the confirmation
  await user.click(within(dialog).getByRole("button", { name: "Start moving" }));
  await waitFor(() => expect(sent.find((r) => r.method === "POST" && r.path === "/release-change")?.body).toEqual({ changed: { [KEY]: "keep" }, sites: {} }));
  expect(await screen.findByText("0 moved · 0 moving · 0 move later")).toBeDefined();
  expect(screen.getByRole("button", { name: "Stop moving" })).toBeDefined();
});

test("issue 434: an open change shows its progress and choices; Stop moving stops it", async () => {
  let current: OverviewOut = { ...overview, change: openChange };
  const { sent, user } = draw({
    "GET /release-change": () => json(current),
    "POST /release-change/stop": () => {
      current = { ...overview, change: { ...openChange, status: "stopped" } };
      return new Response(null, { status: 204 });
    },
  });
  expect(await screen.findByText("12 moved · 2 moving · 3 move later")).toBeDefined();
  const card = await screen.findByRole("group", { name: "Decision changed: Finance approval in Legal" });
  expect(within(card).getByRole("radio", { name: "Move, keep what was decided" })).toHaveProperty("checked", true);
  expect(previews(sent)[0]).toEqual({ changed: { [KEY]: "keep" }, sites: {} }); // the change's choices from the start
  expect(screen.queryByRole("button", { name: "Start moving" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Stop moving" }));
  await waitFor(() => expect(sent.some((r) => r.method === "POST" && r.path === "/release-change/stop")).toBe(true));
  expect(await screen.findByRole("button", { name: "Start moving" })).toBeDefined();
});

test("issue 434: an edit of an open change is PATCHed; one that moves more sites is confirmed first", async () => {
  const { sent, user } = draw({
    "GET /release-change": () => json({ ...overview, change: { ...openChange, changed: {} } }),
    "PATCH /release-change": () => json(openChange),
  });
  await user.click(await screen.findByRole("button", { name: "Show all 4 sites" }));
  const table = screen.getByRole("table", { name: "Sites on older releases" });
  // leaving a site moves no more: saved at once
  await user.click(within(table).getByRole("button", { name: "Choice for MX-0011" }));
  await user.click(screen.getByRole("menuitem", { name: "Leave" }));
  await waitFor(() => expect(sent.filter((r) => r.method === "PATCH").map((r) => r.body)).toEqual([{ changed: {}, sites: { "MX-0011": "leave" } }]));
  // keeping the rule's decisions moves 1 more (MX-0015): asked again
  const card = screen.getByRole("group", { name: "Decision changed: Finance approval in Legal" });
  await user.click(within(card).getByRole("radio", { name: "Move, keep what was decided" }));
  const dialog = await screen.findByRole("dialog", { name: "Move more sites?" });
  expect(within(dialog).getByText("With this choice 2 sites move now, 1 more than before:")).toBeDefined();
  expect(sent.filter((r) => r.method === "PATCH")).toHaveLength(1);
  await user.click(within(dialog).getByRole("button", { name: "Move them" }));
  await waitFor(() =>
    expect(sent.filter((r) => r.method === "PATCH").map((r) => r.body)).toEqual([
      { changed: {}, sites: { "MX-0011": "leave" } },
      { changed: { [KEY]: "keep" }, sites: {} },
    ]),
  );
  // and back to following the rule
  await user.click(within(table).getByRole("button", { name: "Choice for MX-0011" }));
  await user.click(screen.getByRole("menuitem", { name: "Follow the rule" }));
  const again = await screen.findByRole("dialog", { name: "Move more sites?" });
  await user.click(within(again).getByRole("button", { name: "Move them" }));
  await waitFor(() => expect(sent.filter((r) => r.method === "PATCH").at(-1)?.body).toEqual({ changed: {}, sites: { "MX-0011": "rule" } }));
});

test("issue 434: Moves names who started each move", async () => {
  expect(startedBy({ ...moved, change_by: "admin", started_by: null })).toBe("Release change by client admin");
  expect(startedBy({ ...moved, change_by: "publish" })).toBe("Release change by publish");
  expect(startedBy({ ...moved, change_by: "owner", started_by: OWNER })).toBe("Release change by owner");
  expect(startedBy({ ...moved, change_by: null, started_by: OWNER })).toBeNull(); // the owner's own move
  draw({
    "GET /migration/moves": () =>
      json([
        { ...moved, id: "m3", change_by: "admin" },
        { ...moved, id: "m2", change_by: "publish" },
        { ...moved, id: "m1", started_by: OWNER, change_by: null },
      ]),
  });
  const list = await screen.findByRole("list", { name: "Moves" });
  expect(within(list).getByText("Release change by client admin")).toBeDefined();
  expect(within(list).getByText("Release change by publish")).toBeDefined();
  expect(within(list).getAllByText("Moved v1 → v2, 2 sites: 2 on v2 now")).toHaveLength(3);
});

test("issue 434: with nothing on an older release the panel says so and asks Operaton nothing", async () => {
  const { sent } = draw({});
  expect(await screen.findByText("Every running site is on the active release.")).toBeDefined();
  expect(previews(sent)).toHaveLength(0);
});

// light/dark: the panel with a changed rule and the Start moving confirmation open, under axe (jsdom can't measure
// contrast: the live design pass does that)
for (const scheme of ["light", "dark"] as const)
  test(`issue 434 review: the release change panel and its confirmation, ${scheme}, without axe violations`, async () => {
    const { user } = draw({ "GET /release-change": () => json(overview) }, scheme);
    expect(document.documentElement.getAttribute("data-mantine-color-scheme")).toBe(scheme);
    await screen.findByRole("group", { name: "Decision changed: Finance approval in Legal" });
    await user.click(screen.getByRole("button", { name: "Show all 4 sites" }));
    await expectNoAxeViolations();
    await user.click(screen.getByRole("button", { name: "Start moving" }));
    await screen.findByRole("dialog", { name: "Start moving to v5?" });
    await expectNoAxeViolations(document.body);
  });

test("issue 333: a move on publish says so, and lists each moved site's skipped steps with Reopen stage", async () => {
  const { sent, user } = draw({
    "GET /migration/moves": () => json([moved]),
    "GET /cases/MX-0012/repair/stages": stages,
    "GET /cases/MX-0012/repair/preview": () => json(repairPreview),
    "POST /cases/MX-0012/repair": () => json({ id: 1, case_code: "MX-0012", process_instance_id: "p2" }),
  });
  expect(await screen.findByText("Moved automatically on publish")).toBeDefined();
  const list = await screen.findByRole("list", { name: "Skipped steps" });
  expect(within(list).getByText("Fire NOC upload (Legal)")).toBeDefined();
  await expectNoAxeViolations();

  await user.click(within(list).getByRole("button", { name: "Reopen Legal for MX-0012" }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen Legal: MX-0012" });
  expect(await within(dialog).findByText("Upload 2D layout (Design)")).toBeDefined(); // the preview first
  expect(sent.some((r) => r.method === "POST")).toBe(false); // nothing reopens on its own
  await user.type(within(dialog).getByLabelText(/Reason/), "Fire NOC is new in v2");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(sent.filter((r) => r.method === "POST")).toHaveLength(1));
  const checks = sent.filter((r) => r.path.endsWith("/repair/preview"));
  expect(checks.map((r) => new URLSearchParams(r.query).get("action"))).toEqual(["move"]);
  expect(new URLSearchParams(checks[0]?.query).get("stage")).toBe("legal");
  expect(sent.find((r) => r.method === "POST")?.body).toEqual({ action: "move", stage: "legal", reason: "Fire NOC is new in v2" });
});

test("issue 333: a moved site that closed since is reopened at the stage instead", async () => {
  const { sent, user } = draw({
    "GET /migration/moves": () => json([moved]),
    "GET /cases/MX-0012/repair/stages": stages,
    "GET /cases/MX-0012/repair/preview": (r) =>
      new URL(r.url).searchParams.get("action") === "move"
        ? problem(409, "Only an open case can be moved or have a stage skipped")
        : json({ cancels: [], starts: ["legal"], notes: [] }),
    "POST /cases/MX-0012/repair": () => json({ id: 2, case_code: "MX-0012", process_instance_id: "p3" }),
  });
  await user.click(await screen.findByRole("button", { name: "Reopen Legal for MX-0012" }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen Legal: MX-0012" });
  expect(await within(dialog).findByRole("list", { name: "Started stages" })).toBeDefined();
  await user.type(within(dialog).getByLabelText(/Reason/), "closed early");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(sent.find((r) => r.method === "POST")?.body).toEqual({ action: "reopen", stage: "legal", reason: "closed early" }));
});

test("issue 333: an owner's move names no automatic move, and a running move lists no skipped steps yet", async () => {
  expect(startedBy({ ...moved, started_by: OWNER })).toBeNull();
  expect(startedBy({ ...moved, status: "running" })).toBe("Moving automatically on publish");
  expect(byStage([fireNoc, kyc, { stage: "design", stage_name: "Design", task: "d1", name: "Site survey", would_run: true }])).toEqual([
    { stage: "legal", stageName: "Legal", line: "Fire NOC upload (Legal), KYC check (Legal)" },
    { stage: "design", stageName: "Design", line: "Site survey (Design)" },
  ]);
  draw({ "GET /migration/moves": () => json([{ ...moved, status: "running", moved: null, finished_at: null }]) });
  expect(await screen.findByText("Moving automatically on publish")).toBeDefined();
  expect(screen.queryByRole("list", { name: "Skipped steps" })).toBeNull();
});

test("PR 381 review: once the worker has run the pending reopens, the sites are sorted again", { timeout: 15_000 }, async () => {
  const entry = { choice: "reopen" as const, stage: "legal", stage_name: "Legal", rechecks: [] };
  let reads = 0;
  const { sent } = draw({
    "GET /migration/moves": () => json([{ ...moved, rechecks: { "MX-0011": { ...entry, outcome: ++reads === 1 ? null : "Reopened" } } }]),
    "GET /release-change": () => json(overview),
  });
  await waitFor(() => expect(previews(sent)).toHaveLength(1));
  await waitFor(() => expect(reads).toBe(2), { timeout: 8000 }); // polled while the reopen was pending
  await waitFor(() => expect(previews(sent)).toHaveLength(2)); // and the sites sorted again once it ran
});

test("#367: skipped steps list only those that would run, the rest on request", async () => {
  expect(shownSteps([kyc, byRule], false)).toEqual([kyc]);
  expect(shownSteps([kyc, byRule], true)).toEqual([kyc, byRule]);
  expect(changedLine({ ...finance, kind: "rule_table", was: "approver: legal__L2", now: "approver: management__L1" })).toBe(
    "Rule table changed: was approver: legal__L2, now approver: management__L1",
  );
  const { user } = draw({ "GET /migration/moves": () => json([{ ...moved, skipped: { "MX-0012": [kyc, byRule] } }]) });
  const list = await screen.findByRole("list", { name: "Skipped steps" });
  expect(within(list).getByText("KYC check (Legal)")).toBeDefined();
  await user.click(screen.getByRole("switch", { name: "Show steps skipped by their rule" }));
  expect(within(list).getByText("KYC check (Legal), Waiver (Legal)")).toBeDefined();
});

test("#367: a finished move says how each site's changed decisions were settled", async () => {
  draw({
    "GET /migration/moves": () =>
      json([
        {
          ...moved,
          started_by: OWNER,
          rechecks: {
            "MX-0011": { choice: "reopen", stage: "legal", stage_name: "Legal", rechecks: [finance], outcome: "Reopened" },
            "MX-0014": { choice: "keep", stage: "legal", stage_name: "Legal", rechecks: [finance], outcome: null },
            "MX-0015": { choice: "ask", stage: "legal", stage_name: "Legal", rechecks: [finance], outcome: null },
          },
        },
      ]),
  });
  const list = await screen.findByRole("list", { name: "Changed decisions settled" });
  expect(within(list).getByText("MX-0011: Reopened")).toBeDefined();
  expect(within(list).getByText("MX-0014: kept (Decision changed: was Finance L3, now Otherwise)")).toBeDefined();
  expect(within(list).getByText("MX-0015: moved, and what it missed is asked for")).toBeDefined();
  await expectNoAxeViolations(document.body);
});

test("issue 526: an owner closes any case by its code, with a reason, skipping its clean-up when they say so", async () => {
  const { sent, user } = draw({
    "GET /cases/MX-0012/close/preview": () => json({ tasks: ["Sign agreement"], cleanup: ["Legal"], cleaning: false, linked: 1 }),
    "POST /cases/MX-0012/close": () => json({ code: "MX-0012", status: "closed" }),
  });
  const button = (await screen.findByRole("button", { name: "Close this case" })) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  await user.type(screen.getByLabelText("Case code"), "MX-0012");
  await user.click(screen.getByRole("button", { name: "Close this case" }));
  const dialog = await screen.findByRole("dialog", { name: "Close MX-0012" });
  expect(await within(dialog).findByText("Sign agreement")).toBeDefined();
  expect(within(dialog).getByText("Clean-up steps run first, for: Legal.")).toBeDefined();
  expect(within(dialog).getByText("1 case it opened goes on.")).toBeDefined();
  const confirm = within(dialog).getByRole("button", { name: "Close case" }) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true); // no reason yet
  await user.click(within(dialog).getByRole("checkbox", { name: "Skip the clean-up steps and close now" }));
  await user.type(within(dialog).getByLabelText(/Reason/), "Landlord backed out");
  await expectNoAxeViolations(document.body);
  await user.click(confirm);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(sent.find((r) => r.method === "POST")?.body).toEqual({ reason: "Landlord backed out", skip_cleanup: true });
});

test("issue 844: sites that miss an added approval are asked for it by default, per rule and per site", async () => {
  const MISSED = "approval:legal:check_ok";
  const asking = (body: unknown): PreviewOut => {
    const was = sortFor(body as ChangeIn, true);
    const choice = (body as ChangeIn).changed[MISSED] ?? "ask";
    const [group] = was.groups;
    return {
      ...was,
      counts: { ...was.counts, stays: 0, moves_asking: 2 },
      groups: group ? [{ ...group, key: MISSED, kind: "approval", rule_name: "Agreement check: Legal L3 approval", choice, can_ask: true }] : [],
      sites: was.sites.map((s) => (s.groups.length > 0 ? { ...s, groups: [MISSED], outcome: "moves_asking", reason: "moves, and is asked for what it misses" } : s)),
    };
  };
  const { sent, user } = draw({ "GET /release-change": () => json(overview), "POST /release-change/preview": (_r, body) => json(asking(body)) });
  const card = await screen.findByRole("group", { name: "Approval missing: Agreement check: Legal L3 approval in Legal" });
  expect(within(card).getByRole("radio", { name: "Move, ask for it" })).toHaveProperty("checked", true);
  expect(screen.getByRole("button", { name: "2 moves, asked for an approval" })).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Show all 4 sites" }));
  const table = screen.getByRole("table", { name: "Sites on older releases" });
  await user.click(within(table).getByRole("button", { name: "Choice for MX-0011" }));
  await user.click(screen.getByRole("menuitem", { name: "Ask" }));
  await user.click(within(card).getByRole("radio", { name: "Move, only from now on" }));
  await waitFor(() => expect(previews(sent).at(-1)).toEqual({ changed: { [MISSED]: "keep" }, sites: { "MX-0011": "ask" } }));
  await user.click(screen.getByRole("button", { name: "Start moving" }));
  const dialog = await screen.findByRole("dialog", { name: "Start moving to v5?" });
  expect(within(dialog).getByText("2 moves, asked for an approval")).toBeDefined();
});
