// Needs attention → "Sites on an older release" (issue 434), through the client app as a client admin.
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { blocks } from "@zm/blocks";
import { sampleUi, testBlocks } from "@zm/blocks/test";
import { MemoryRouter } from "react-router";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { ClientApp } from "./App";
import { forget } from "./session";

type Handler = (request: Request) => Response | Promise<Response>;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail: string) => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);

const ADMIN = {
  id: "0b4c6f2e-1111-4a2b-9c3d-000000000001",
  email: "admin@pilot.demo",
  name: "Client Admin",
  is_client_admin: true,
  client: { slug: "pilot-local", name: "Matrix Retail" },
  memberships: [],
  preferences: { color_scheme: null, accent: null },
};

/** A signed-in client admin on Needs attention; returns every request it saw ("METHOD /path" and its body). */
function adminApi(routes: Record<string, Handler>) {
  const calls: { key: string; body: unknown }[] = [];
  const all: Record<string, Handler> = {
    "POST /auth/refresh": () => json({ access_token: `e30.${btoa(JSON.stringify({ sub: ADMIN.id, client: ADMIN.client.slug }))}.sig`, token_type: "bearer", expires_in: 900 }),
    "GET /app/me": () => json(ADMIN),
    "GET /app/ui": () => json(sampleUi),
    "GET /app/admin/attention": () => json([]),
    "GET /app/admin/attention/unreachable": () => json([]),
    "GET /app/admin/attention/missing-details": () => json([]),
    ...routes,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      const text = request.method === "GET" ? "" : await request.clone().text();
      calls.push({ key, body: text ? JSON.parse(text) : undefined });
      return all[key]?.(request) ?? problem(404, "Not found");
    }),
  );
  return calls;
}

const renderAttention = () =>
  render(
    <MemoryRouter initialEntries={["/app/admin/attention"]}>
      <ClientApp />
    </MemoryRouter>,
  );

beforeAll(() => Object.assign(blocks, testBlocks));
afterEach(() => {
  cleanup();
  forget();
  sessionStorage.clear();
  localStorage.clear();
  vi.unstubAllGlobals();
});

const site = (code: string, outcome: string, reason: string, version = 3) => ({
  code,
  version,
  flow: "launch",
  stages: [],
  open_steps: [],
  outcome,
  reason,
  choice: null,
  own: null,
  groups: [],
  blocked: null,
  problems: [],
  notes: [],
  skipped: [],
  keep_only: false,
});
const FINANCE = "approval:finance:fin_ok";
const LEGAL = "decision:legal:dd_ok";
const group = (key: string, rule_name: string, stage_name: string, sites: string[], was: string, now: string) => ({
  key,
  kind: key.split(":")[0],
  rule: key.split(":")[2],
  rule_name,
  stage: key.split(":")[1],
  stage_name,
  sites,
  pairs: [{ was, now, count: sites.length }],
  choice: "leave",
  set_by: null,
  can_reopen: true,
});
const SEVEN = ["MX-0001", "MX-0002", "MX-0003", "MX-0004", "MX-0005", "MX-0006", "MX-0007"];
const PREVIEW = {
  to_version: 5,
  counts: { moves: 7, moves_keeping: 0, moves_reopening: 0, stays: 2, later: 1, fix: 1, finishes: 1 },
  groups: [group(FINANCE, "Finance approval", "Finance review", ["MX-0008", "MX-0009"], "Finance L3", "Finance L2")],
  sites: [
    ...SEVEN.map((c) => site(c, "moves", "moves as it is")),
    site("MX-0008", "stays", "changed rule: left on v3"),
    site("MX-0009", "stays", "changed rule: left on v3"),
    site("MX-0010", "later", "moves once it is past Fire NOC upload"),
    site("MX-0011", "fix", "This case needs an approver above you: Finance L3"),
    site("MX-0012", "finishes", "finishes on v3: its flow isn't in v5"),
  ],
  not_run: [],
  asked: [{ label: "Fire NOC number", sites: ["MX-0001", "MX-0002"] }],
};
const OLDER = { to_version: 5, older: [{ version: 3, sites: 12 }], change: null, moves: [] };
const entry = (choice: string, as: string) => ({ choice, by: ADMIN.id, as, at: "2026-12-18T09:00:00Z" });
const OPEN = {
  id: "c1",
  to_version: 5,
  codes: null,
  changed: { [FINANCE]: entry("reopen", "owner") },
  sites: {},
  started_by: ADMIN.id,
  started_as: "owner",
  status: "open",
  next_check_at: "2026-12-18T09:10:00Z",
  counts: { moves: 0, later: 3 },
  checked_at: "2026-12-18T09:00:00Z",
  created_at: "2026-12-18T08:00:00Z",
  closed_at: null,
  moved: 12,
  moving: 2,
};
const of = (calls: { key: string; body: unknown }[], key: string) => calls.filter((c) => c.key === key);

test("hidden with nothing on an older release", async () => {
  const calls = adminApi({ "GET /app/admin/release-change": () => json({ to_version: 5, older: [], change: null, moves: [] }) });
  renderAttention();
  await screen.findByText("No missing details are stuck.");
  await waitFor(() => expect(of(calls, "GET /app/admin/release-change")).toHaveLength(1));
  expect(screen.queryByText("Sites on an older release")).toBeNull();
});

test("the preview loads on Review only; what happens, line by line, and the changed rule", async () => {
  const calls = adminApi({ "GET /app/admin/release-change": () => json(OLDER), "POST /app/admin/release-change/preview": () => json(PREVIEW) });
  renderAttention();
  expect(await screen.findByText("Sites on an older release")).toBeDefined();
  expect(screen.getByText("v5 is live. 12 sites run on older releases (v3: 12).")).toBeDefined();
  expect(screen.getByRole("radio", { name: "All 12 sites" })).toHaveProperty("checked", true);
  expect(of(calls, "POST /app/admin/release-change/preview")).toHaveLength(0); // it asks the engine: never on page load
  expect(screen.queryByRole("button", { name: "Move sites" })).toBeNull();

  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Review" }));
  const happens = within(await screen.findByRole("region", { name: "What happens" }));
  for (const line of ["7 move now", "2 stay on their release", "1 moves once it's past its current step", "1 needs a fix", "1 finishes on v3"]) {
    expect(happens.getByText(line)).toBeDefined();
  }
  expect(happens.getByText(/MX-0010/).closest("p")?.textContent).toBe("MX-0010: moves once it is past Fire NOC upload");
  expect(happens.getByRole("link", { name: "add one in People" }).getAttribute("href")).toBe("/app/admin/people");
  expect(happens.getByText("2 sites will be asked for Fire NOC number (Missing details, below)")).toBeDefined();
  expect(screen.getByText("Finance approval in Finance review: 2 sites were decided under the old rule (Finance L3; now Finance L2).")).toBeDefined();
  expect(screen.getByRole("radio", { name: "Leave them on their release" })).toHaveProperty("checked", true);
  expect(screen.queryByText(/redo/i)).toBeNull(); // the client admin never gets redo
  expect(of(calls, "POST /app/admin/release-change/preview").map((c) => c.body)).toEqual([{ codes: null, changed: {}, sites: {} }]);
});

test("Choose sites lists the preview's codes; the preview follows the pick", async () => {
  const calls = adminApi({ "GET /app/admin/release-change": () => json(OLDER), "POST /app/admin/release-change/preview": () => json(PREVIEW) });
  renderAttention();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("radio", { name: "Choose sites" }));
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change/preview")).toHaveLength(1));
  await screen.findByRole("region", { name: "What happens" });
  await user.click(screen.getByRole("combobox", { name: "Sites" }));
  await user.click(await screen.findByRole("option", { name: "MX-0010", hidden: true }));
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change/preview").at(-1)?.body).toEqual({ codes: ["MX-0010"], changed: {}, sites: {} }));
});

test("Move sites confirms with the same counts, then opens the change with the rule's choice", async () => {
  let overview: object = OLDER;
  const calls = adminApi({
    "GET /app/admin/release-change": () => json(overview),
    "POST /app/admin/release-change/preview": () => json(PREVIEW),
    "POST /app/admin/release-change": () => {
      overview = { ...OLDER, change: { ...OPEN, changed: { [FINANCE]: entry("keep", "admin") }, started_as: "admin", moved: 0, moving: 0 } };
      return json(overview, 201);
    },
  });
  renderAttention();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Review" }));
  await user.click(await screen.findByRole("radio", { name: "Move them, keep what was decided" }));
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change/preview").at(-1)?.body).toEqual({ codes: null, changed: { [FINANCE]: "keep" }, sites: {} }));
  await user.click(screen.getByRole("button", { name: "Move sites" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Move sites" }));
  expect(dialog.getByText("7 move now · 2 stay on their release · 1 moves once it's past its current step · 1 needs a fix · 1 finishes on v3.")).toBeDefined();
  expect(dialog.getByText(/Moves can't be undone/)).toBeDefined();
  await user.click(dialog.getByRole("button", { name: "Move sites" }));
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change").map((c) => c.body)).toEqual([{ codes: null, changed: { [FINANCE]: "keep" }, sites: {} }]));
  expect(await screen.findByText("0 moved · 0 moving · 3 move later")).toBeDefined();
  expect(screen.getByRole("button", { name: "Stop moving" })).toBeDefined();
});

test("an open change: progress, a redo rule read-only, edits saved with PATCH, and Stop moving", async () => {
  let overview: object = { ...OLDER, change: OPEN };
  const calls = adminApi({
    "GET /app/admin/release-change": () => json(overview),
    "POST /app/admin/release-change/preview": () =>
      json({ ...PREVIEW, groups: [...PREVIEW.groups, group(LEGAL, "Due diligence", "Legal", ["MX-0010"], "Approved", "Sent back")] }),
    "PATCH /app/admin/release-change": () => json(OPEN),
    "POST /app/admin/release-change/stop": () => {
      overview = { ...OLDER, change: { ...OPEN, status: "stopped", closed_at: "2026-12-18T09:30:00Z" } };
      return new Response(null, { status: 204 });
    },
  });
  renderAttention();
  expect(await screen.findByText("12 moved · 2 moving · 3 move later")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Move sites" })).toBeNull();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Review" }));
  expect(await screen.findByText("The Z-Matrix team redoes this stage after the move")).toBeDefined();
  expect(screen.getAllByRole("radio", { name: "Leave them on their release" })).toHaveLength(1); // only the legal rule has a choice
  // the owner's redo isn't sent: a client admin may not send it
  expect(of(calls, "POST /app/admin/release-change/preview").map((c) => c.body)).toEqual([{ codes: null, changed: {}, sites: {} }]);

  await user.click(screen.getByRole("radio", { name: "Move them, keep what was decided" }));
  await user.click(await screen.findByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(of(calls, "PATCH /app/admin/release-change").map((c) => c.body)).toEqual([{ codes: null, changed: { [LEGAL]: "keep" }, sites: {} }]));

  await user.click(screen.getByRole("button", { name: "Stop moving" }));
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change/stop")).toHaveLength(1));
  await waitFor(() => expect(screen.queryByText("12 moved · 2 moving · 3 move later")).toBeNull());
  expect(screen.getByRole("button", { name: "Review" })).toBeDefined(); // still on v3: it can be moved again
});

test("issue 844: sites that miss an added approval are asked for it unless the admin says otherwise", async () => {
  const missed = { ...group(FINANCE, "Agreement check: Legal L3 approval", "Legal", ["MX-0008", "MX-0009"], "Not asked", "Asked"), choice: "ask", can_ask: true };
  const calls = adminApi({
    "GET /app/admin/release-change": () => json(OLDER),
    "POST /app/admin/release-change/preview": () => json({ ...PREVIEW, counts: { ...PREVIEW.counts, stays: 0, moves_asking: 2 }, groups: [missed, { ...missed, key: `${FINANCE}:imported`, imported: true, choice: "keep" }] }),
    "POST /app/admin/release-change": () => json(OLDER, 201),
  });
  renderAttention();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Review" }));
  expect(await screen.findByText("Agreement check: Legal L3 approval: 2 sites passed the step before this approval was added. Ask for it now?")).toBeDefined();
  expect(screen.getByText("Agreement check: Legal L3 approval: 2 sites passed the step before the import. Ask for it now?")).toBeDefined();
  // what the API does by default is what is ticked, and nothing is sent until someone changes it
  const asks = screen.getAllByRole("radio", { name: "Move them and ask for the approval" }) as HTMLInputElement[];
  const only = screen.getAllByRole("radio", { name: "Move them, only from now on" }) as HTMLInputElement[];
  expect([asks[0]?.checked, asks[1]?.checked, only[1]?.checked]).toEqual([true, false, true]);
  await user.click(screen.getAllByRole("radio", { name: "Leave them on their release" })[0] as HTMLElement);
  await user.click(asks[1] as HTMLElement);
  const changed = { [FINANCE]: "leave", [`${FINANCE}:imported`]: "ask" };
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change/preview").at(-1)?.body).toEqual({ codes: null, changed, sites: {} }));
  await user.click(screen.getByRole("button", { name: "Move sites" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Move sites" }));
  expect(dialog.getByText(/9 sites move to v5 now/)).toBeDefined(); // the asked ones move too
  await user.click(dialog.getByRole("button", { name: "Move sites" }));
  await waitFor(() => expect(of(calls, "POST /app/admin/release-change").map((c) => c.body)).toEqual([{ codes: null, changed, sites: {} }]));
});
