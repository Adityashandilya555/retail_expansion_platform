import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { byStage, RunningSites, startedBy } from "./RunningSites";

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
};

const impact: MigrationImpactOut = {
  to_version: 2,
  releases: [
    {
      version: 1,
      cases: [
        { code: "MX-0007", flow: "store_launch", stages: ["Design"], open_steps: ["Upload 2D layout"], moves: false, problems: ["Upload recce isn't in v2"], notes: [], skipped: [], rechecks: [] },
        { code: "MX-0009", flow: "store_launch", stages: ["Design"], open_steps: ["Review recce"], moves: true, problems: [], notes: [], skipped: [fireNoc, kyc], rechecks: [] },
      ],
    },
  ],
};

/** The console's API, by "METHOD path" (the client's own prefix left out); every request is recorded. */
function draw(answers: Record<string, (r: Request) => Response | Promise<Response>>) {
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
