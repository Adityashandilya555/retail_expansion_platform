import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { byStage, changedLine, decisionsOf, RunningSites, shownSteps, startedBy } from "./RunningSites";

type MoveOut = components["schemas"]["MoveOut"];
type MigrationImpactOut = components["schemas"]["MigrationImpactOut"];
const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail: string) => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);

afterEach(() => vi.unstubAllGlobals());

const fireNoc = { stage: "legal", stage_name: "Legal", task: "legal_fire_noc", name: "Fire NOC upload", would_run: true };
const kyc = { stage: "legal", stage_name: "Legal", task: "legal_kyc", name: "KYC check", would_run: true };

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

const impact: MigrationImpactOut = {
  to_version: 2,
  releases: [
    {
      version: 1,
      cases: [
        { code: "MX-0007", flow: "store_launch", stages: ["Design"], open_steps: ["Upload 2D layout"], moves: false, problems: ["Upload recce isn't in v2"], notes: [], skipped: [], rechecks: [], keep_only: false },
        { code: "MX-0009", flow: "store_launch", stages: ["Design"], open_steps: ["Review recce"], moves: true, problems: [], notes: [], skipped: [fireNoc, kyc], rechecks: [], keep_only: false },
      ],
    },
  ],
};

/** The console's API, by "METHOD path" (the client's own prefix left out); every request is recorded. */
function draw(answers: Record<string, (r: Request) => Response | Promise<Response>>, scheme?: "light" | "dark") {
  const sent: { method: string; path: string; query: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const url = new URL(r.url);
      const path = url.pathname.replace(`/owner/clients/${CLIENT}`, "");
      sent.push({ method: r.method, path, query: url.search, body: r.method === "POST" ? await r.clone().json() : null });
      const answer = answers[`${r.method} ${path}`];
      return answer ? answer(r) : json({});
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

const stages = () => json([{ key: "legal", name: "Legal" }, { key: "design", name: "Design" }]);
const preview = { cancels: [{ task_id: "t1", name: "Upload 2D layout", stage: "design" }], starts: ["legal"], notes: [] };

test("issue 333: a move on publish says so, and lists each moved site's skipped steps with Reopen stage", async () => {
  const { sent, user } = draw({
    "GET /migration/moves": () => json([moved]),
    "GET /migration": () => json(impact),
    "GET /cases/MX-0012/repair/stages": stages,
    "GET /cases/MX-0012/repair/preview": () => json(preview),
    "POST /cases/MX-0012/repair": () => json({ id: 1, case_code: "MX-0012", process_instance_id: "p2" }),
  });
  expect(await screen.findByText("Moved automatically on publish")).toBeDefined();
  const list = await screen.findByRole("list", { name: "Skipped steps" });
  expect(within(list).getByText("Fire NOC upload (Legal)")).toBeDefined();
  // the impact screen before a manual move shows the same list
  expect(screen.getByText("Skips Fire NOC upload (Legal), KYC check (Legal): they don't run once it moves")).toBeDefined();
  await expectNoAxeViolations();

  await user.click(within(list).getByRole("button", { name: "Reopen Legal for MX-0012" }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen Legal: MX-0012" });
  expect(await within(dialog).findByText("Upload 2D layout (Design)")).toBeDefined(); // the preview first
  expect(sent.some((r) => r.method === "POST")).toBe(false); // nothing reopens on its own
  await user.type(within(dialog).getByLabelText(/Reason/), "Fire NOC is new in v2");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(sent.filter((r) => r.method === "POST")).toHaveLength(1));
  const previews = sent.filter((r) => r.path.endsWith("/repair/preview"));
  expect(previews.map((r) => new URLSearchParams(r.query).get("action"))).toEqual(["move"]);
  expect(new URLSearchParams(previews[0]?.query).get("stage")).toBe("legal");
  expect(sent.find((r) => r.method === "POST")?.body).toEqual({ action: "move", stage: "legal", reason: "Fire NOC is new in v2" });
});

test("issue 333: a moved site that closed since is reopened at the stage instead", async () => {
  const { sent, user } = draw({
    "GET /migration/moves": () => json([moved]),
    "GET /migration": () => json({ to_version: 2, releases: [] }),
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

test("issue 333: an owner's move names no automatic move, and a running move lists no skipped steps yet", () => {
  expect(startedBy({ ...moved, started_by: "7a2c3b4d-0000-4000-8000-000000000001" })).toBeNull();
  expect(startedBy({ ...moved, status: "running" })).toBe("Moving automatically on publish");
  expect(byStage([fireNoc, kyc, { stage: "design", stage_name: "Design", task: "d1", name: "Site survey", would_run: true }])).toEqual([
    { stage: "legal", stageName: "Legal", line: "Fire NOC upload (Legal), KYC check (Legal)" },
    { stage: "design", stageName: "Design", line: "Site survey (Design)" },
  ]);
});

test("issue 333: while the move runs, its sites' skipped steps wait", async () => {
  draw({
    "GET /migration/moves": () => json([{ ...moved, status: "running", moved: null, finished_at: null }]),
    "GET /migration": () => json({ to_version: 2, releases: [] }),
  });
  expect(await screen.findByText("Moving automatically on publish")).toBeDefined();
  expect(screen.queryByRole("list", { name: "Skipped steps" })).toBeNull();
});

test("PR 381 review: once the worker has run the pending reopens, the sites are checked again", { timeout: 15_000 }, async () => {
  const entry = { choice: "reopen" as const, stage: "legal", stage_name: "Legal", rechecks: [] };
  let reads = 0;
  let checks = 0;
  draw({
    "GET /migration/moves": () => json([{ ...moved, rechecks: { "MX-0011": { ...entry, outcome: ++reads === 1 ? null : "Reopened" } } }]),
    "GET /migration": () => (checks++, json({ to_version: 2, releases: [] })),
  });
  await waitFor(() => expect(reads).toBe(2), { timeout: 8000 }); // polled while the reopen was pending
  await waitFor(() => expect(checks).toBe(2)); // and the impact read again once it ran
});

const finance = { kind: "decision" as const, rule: "ca_route", stage: "legal", was: "Finance L3", now: "Otherwise" };
const byRule = { stage: "legal", stage_name: "Legal", task: "legal_waiver", name: "Waiver", would_run: false };
const mx11 = { code: "MX-0011", flow: "store_launch", stages: ["Legal"], open_steps: ["Save agreement"], moves: true, problems: [], notes: [], skipped: [kyc, byRule], rechecks: [finance], keep_only: false };
const rechecked: MigrationImpactOut = {
  to_version: 2,
  releases: [
    {
      version: 1,
      cases: [
        mx11,
        { code: "MX-0013", flow: "store_launch", stages: ["Legal"], open_steps: ["Save agreement"], moves: true, problems: [], notes: [], skipped: [], rechecks: [], keep_only: false },
      ],
    },
  ],
};

test("#367: a changed decision is settled per site before the move, Keep or Reopen the stage", async () => {
  const { sent, user } = draw({
    "GET /migration/moves": () => json([]),
    "GET /migration": () => json(rechecked),
    "POST /migration": () => json({ ...moved, id: "m2", status: "running", moved: null, finished_at: null }, 201),
  });
  const table = await screen.findByRole("table", { name: "Running sites on v1" });
  expect(within(table).getByText("Decision changed: was Finance L3, now Otherwise")).toBeDefined();
  await user.click(within(table).getByRole("checkbox", { name: "Move MX-0011" }));
  await user.click(within(table).getByRole("checkbox", { name: "Move MX-0013" }));
  const move = screen.getByRole("button", { name: "Move 2 to v2" });
  expect(move).toHaveProperty("disabled", true);
  expect(screen.getByText("Settle the changed decisions first: MX-0011")).toBeDefined();
  await user.click(within(table).getByRole("radio", { name: "Reopen the stage" }));
  expect(move).toHaveProperty("disabled", false);
  await user.click(move);
  expect(await screen.findByText(/^MX-0011: once it moved, the first stage with a changed decision starts again/)).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Move" }));
  await waitFor(() => expect(sent.some((r) => r.method === "POST")).toBe(true));
  expect(sent.find((r) => r.method === "POST")?.body).toEqual({ from_version: 1, codes: ["MX-0011", "MX-0013"], settle: { "MX-0011": "reopen" } });
});

// #367 review (light/dark): the screen has no /dev preview (stock Mantine), so it is drawn here in
// each scheme, with a changed decision to settle and the move's confirmation open, under axe
// (jsdom can't measure contrast: the live design pass does that where the data reaches it)
for (const scheme of ["light", "dark"] as const)
  test(`#367 review: settling a changed decision and confirming the move, ${scheme}, without axe violations`, async () => {
    const { user } = draw({ "GET /migration/moves": () => json([]), "GET /migration": () => json(rechecked) }, scheme);
    expect(document.documentElement.getAttribute("data-mantine-color-scheme")).toBe(scheme);
    const table = await screen.findByRole("table", { name: "Running sites on v1" });
    await user.click(within(table).getByRole("checkbox", { name: "Move MX-0011" }));
    await user.click(within(table).getByRole("radio", { name: "Reopen the stage" }));
    await expectNoAxeViolations();
    await user.click(screen.getByRole("button", { name: "Move 1 to v2" }));
    await screen.findByText(/^MX-0011: once it moved/);
    await expectNoAxeViolations(document.body);
  });

test("#367: Keep all settles every site with changed decisions", async () => {
  const { user } = draw({ "GET /migration/moves": () => json([]), "GET /migration": () => json(rechecked) });
  const table = await screen.findByRole("table", { name: "Running sites on v1" });
  await user.click(screen.getByRole("button", { name: "Keep all" }));
  expect(within(table).getByRole("radio", { name: "Keep" })).toHaveProperty("checked", true);
  await user.click(within(table).getByRole("checkbox", { name: "Move MX-0011" }));
  expect(screen.getByRole("button", { name: "Move 1 to v2" })).toHaveProperty("disabled", false);
});

test("#367 review: a choice holds only for the decisions it was made on", () => {
  const c = mx11;
  expect(decisionsOf(2, c)).not.toBe(decisionsOf(3, c)); // another publish: choose again
  expect(decisionsOf(2, c)).not.toBe(decisionsOf(2, { ...c, rechecks: [{ ...finance, now: "Finance L3" }], keep_only: false }));
});

test("#367 review: Reopen is off only when the stage it would reopen now skips itself (keep_only)", async () => {
  const skips = { kind: "run_if" as const, rule: "finance", stage: "finance", was: "Runs", now: "Skipped" };
  // a later stage's run_if changed too: the API still reopens the earlier one, so Reopen stays on
  const two: MigrationImpactOut = {
    ...rechecked,
    releases: [{ version: 1, cases: [{ ...mx11, rechecks: [...(mx11.rechecks ?? []), skips] }, { ...mx11, code: "MX-0012", keep_only: true }] }],
  };
  draw({ "GET /migration/moves": () => json([]), "GET /migration": () => json(two) });
  const table = await screen.findByRole("table", { name: "Running sites on v1" });
  const reopen = within(table).getAllByRole("radio", { name: "Reopen the stage" });
  expect(reopen.map((r) => (r as HTMLInputElement).disabled)).toEqual([false, true]);
});

test("#367 review: Keep all leaves a Reopen already chosen", async () => {
  const two: MigrationImpactOut = { ...rechecked, releases: [{ version: 1, cases: [mx11, { ...mx11, code: "MX-0012" }] }] };
  const { user } = draw({ "GET /migration/moves": () => json([]), "GET /migration": () => json(two) });
  const table = await screen.findByRole("table", { name: "Running sites on v1" });
  const [first] = within(table).getAllByRole("radio", { name: "Reopen the stage" });
  await user.click(first as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Keep all" }));
  expect(within(table).getAllByRole("radio", { name: "Reopen the stage" }).map((r) => (r as HTMLInputElement).checked)).toEqual([true, false]);
  expect(within(table).getAllByRole("radio", { name: "Keep" }).map((r) => (r as HTMLInputElement).checked)).toEqual([false, true]);
});

test("#367: skipped steps list only those that would run, the rest on request", async () => {
  expect(shownSteps([kyc, byRule], false)).toEqual([kyc]);
  expect(shownSteps([kyc, byRule], true)).toEqual([kyc, byRule]);
  expect(changedLine({ ...finance, kind: "rule_table", was: "approver: legal__L2", now: "approver: management__L1" })).toBe(
    "Rule table changed: was approver: legal__L2, now approver: management__L1",
  );
  const { user } = draw({ "GET /migration/moves": () => json([]), "GET /migration": () => json(rechecked) });
  const table = await screen.findByRole("table", { name: "Running sites on v1" });
  expect(within(table).getByText("Skips KYC check (Legal): they don't run once it moves")).toBeDefined();
  await user.click(screen.getByRole("switch", { name: "Show steps skipped by their rule" }));
  expect(within(table).getByText("Skips KYC check (Legal), Waiver (Legal): they don't run once it moves")).toBeDefined();
});

test("#367: a finished move says how each site's changed decisions were settled", async () => {
  draw({
    "GET /migration/moves": () =>
      json([
        {
          ...moved,
          started_by: "7a2c3b4d-0000-4000-8000-000000000001",
          rechecks: {
            "MX-0011": { choice: "reopen", stage: "legal", stage_name: "Legal", rechecks: [finance], outcome: "Reopened" },
            "MX-0014": { choice: "keep", stage: "legal", stage_name: "Legal", rechecks: [finance], outcome: null },
          },
        },
      ]),
    "GET /migration": () => json({ to_version: 2, releases: [] }),
  });
  const list = await screen.findByRole("list", { name: "Changed decisions settled" });
  expect(within(list).getByText("MX-0011: Reopened")).toBeDefined();
  expect(within(list).getByText("MX-0014: kept (Decision changed: was Finance L3, now Otherwise)")).toBeDefined();
  await expectNoAxeViolations(document.body);
});
