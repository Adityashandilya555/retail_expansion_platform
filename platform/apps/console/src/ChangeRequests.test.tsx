import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { forget } from "./session";

type ReviewOut = components["schemas"]["ReviewOut"];
type ReviewDetail = components["schemas"]["ReviewDetail"];
type Handler = (r: Request) => Response | Promise<Response>;

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail = "x") => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);
const OWNER = { id: "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c", email: "adi@zm.demo", name: "Adi" };
const PILOT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const QSR = "1d8e6b41-2a0f-4b7c-8e59-1f4a6c0b3d81";
const CR = "7d2e4b10-9c3a-4f5e-8b6d-1a2c3e4f5a6b";
const AT = "2026-11-10T09:00:00Z";
const NONE = { added: [], removed: [], changed: [] };

function review(over: Partial<ReviewOut> = {}): ReviewOut {
  return {
    id: CR,
    client_id: PILOT,
    client_slug: "matrix-retail",
    client_name: "Matrix Retail",
    kind: "add_field",
    payload: { kind: "add_field", form: "start", fields: [{ label: "State", type: "text" }, { label: "District", type: "text" }] },
    summary: "Add State, District to the start form",
    note: "Our state report needs them",
    status: "submitted",
    review_note: null,
    shipped_in_version: null,
    edits_kept: false,
    created_at: AT,
    updated_at: AT,
    ...over,
  };
}

const detailOf = (over: Partial<ReviewDetail> = {}): ReviewDetail => ({
  ...review(),
  impact: {
    problems: [],
    notes: ["Add State, District to the start form. New sites fill it in; running sites keep their release's form, and their records show it empty."],
  },
  linked_changes: 0,
  before: null, // no drawing: these are about the words and the buttons
  after: null,
  ...over,
});

function api(routes: Record<string, Handler>): string[] {
  const calls: string[] = [];
  const all: Record<string, Handler> = {
    "POST /owner/auth/refresh": () => json({ access_token: "o1", token_type: "bearer", expires_in: 900 }),
    "GET /owner/me": () => json(OWNER),
    "GET /owner/clients": () =>
      json([
        { id: PILOT, slug: "matrix-retail", name: "Matrix Retail", workspace_code: "MR-1", template_key: "matrix-retail", status: "ready", created_at: AT, last_release: 1 },
        { id: QSR, slug: "qsr", name: "QSR", workspace_code: "QSR-1", template_key: "qsr", status: "ready", created_at: AT, last_release: 1 },
      ]),
    [`GET /owner/change-requests/${CR}/messages`]: () => json([]),
    ...routes,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const key = `${request.method} ${url.pathname}`;
      calls.push(`${key}${url.search}`);
      return all[key]?.(request) ?? problem(404);
    }),
  );
  return calls;
}

const renderAt = (path: string) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <ConsoleApp />
    </MemoryRouter>,
  );

afterEach(() => {
  forget();
  vi.unstubAllGlobals();
});

test("the queue lists every client's requests and filters by status and client", async () => {
  const calls = api({
    "GET /owner/change-requests": () => json([review(), review({ id: "c2", client_id: QSR, client_slug: "qsr", client_name: "QSR", summary: "Make city required", status: "in_review" })]),
  });
  renderAt("/change-requests");
  const user = userEvent.setup();
  const table = await screen.findByRole("table", { name: "Change requests" });
  await waitFor(() => expect(within(table).getAllByRole("row")).toHaveLength(3));
  expect(within(table).getByText("Add State, District to the start form")).toBeDefined();
  expect(within(table).getByText("QSR")).toBeDefined();
  expect(within(table).getByText("In review")).toBeDefined();

  await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "in_review");
  await user.selectOptions(screen.getByRole("combobox", { name: "Client" }), QSR);
  await waitFor(() => expect(calls).toContain(`GET /owner/change-requests?status=in_review&client_id=${QSR}`));
  await expectNoAxeViolations();
});

test("a request shows what it would do to the draft, and a reject needs a note the client sees", async () => {
  let current = detailOf();
  const bodies: unknown[] = [];
  const calls = api({
    [`GET /owner/change-requests/${CR}`]: () => json(current),
    [`POST /owner/change-requests/${CR}/reject`]: async (r) => {
      bodies.push(await r.json());
      current = { ...current, status: "rejected", review_note: "Reports group by City" };
      return json(current);
    },
  });
  renderAt(`/change-requests/${CR}`);
  const user = userEvent.setup();
  expect(await screen.findByRole("heading", { name: "Add State, District to the start form" })).toBeDefined();
  expect(screen.getByText("Our state report needs them")).toBeDefined();
  const notes = screen.getByRole("list", { name: "What it does" });
  expect(within(notes).getByText(/running sites keep their release's form/)).toBeDefined();
  expect(screen.getByText("No versioning problems: the draft would still publish.")).toBeDefined();

  const reject = screen.getByRole("button", { name: "Reject" });
  expect(reject).toHaveProperty("disabled", true); // a note first
  await user.type(screen.getByRole("textbox", { name: "Note for the client admin" }), "Reports group by City");
  await user.click(reject);
  await waitFor(() => expect(bodies).toEqual([{ note: "Reports group by City", keep_edits: false }]));
  expect(await screen.findByText("Rejected")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Edit with assistant" })).toBeNull(); // decided
  expect(calls.filter((c) => c.startsWith("POST /owner/change-requests"))).toEqual([`POST /owner/change-requests/${CR}/reject`]);
  await expectNoAxeViolations();
});

test("problems the request would cause are listed", async () => {
  api({
    [`GET /owner/change-requests/${CR}`]: () =>
      json(detailOf({ impact: { problems: [{ path: "/payload/form", message: "start isn't in the draft any more" }], notes: [] } })),
  });
  renderAt(`/change-requests/${CR}`);
  const problems = await screen.findByRole("list", { name: "Problems" });
  expect(within(problems).getByText("/payload/form: start isn't in the draft any more")).toBeDefined();
});

test("approve waits for the agent's edits, then marks it approved for the next publish", async () => {
  let current = detailOf({ status: "in_review" });
  const calls = api({
    [`GET /owner/change-requests/${CR}`]: () => json(current),
    [`POST /owner/change-requests/${CR}/approve`]: () => {
      current = { ...current, status: "approved" };
      return json(current);
    },
  });
  const { unmount } = renderAt(`/change-requests/${CR}`);
  const user = userEvent.setup();
  const approve = await screen.findByRole("button", { name: "Approve" });
  expect(approve).toHaveProperty("disabled", true);
  expect(screen.getByText("Apply it with the assistant first: no edit in the draft is linked to it yet.")).toBeDefined();
  unmount();

  current = detailOf({ status: "in_review", linked_changes: 3 });
  renderAt(`/change-requests/${CR}`);
  expect(await screen.findByText("3 edits in the draft are linked to it.")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Approve" }));
  expect(await screen.findByText("Approved")).toBeDefined();
  expect(screen.getByText("The next publish ships it.")).toBeDefined();
  expect(calls).toContain(`POST /owner/change-requests/${CR}/approve`);
});

test("Edit with assistant opens the client's Configure tab with the request in the dock", async () => {
  api({
    [`GET /owner/change-requests/${CR}`]: () => json(detailOf()),
    [`GET /owner/clients/${PILOT}`]: () =>
      json({
        id: PILOT,
        slug: "matrix-retail",
        name: "Matrix Retail",
        workspace_code: "MR-1",
        template_key: "matrix-retail",
        status: "ready",
        created_at: AT,
        last_release: 1,
        steps: [],
        releases: [{ version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id }],
      }),
    [`GET /owner/clients/${PILOT}/draft`]: () => json({ workflow: { schema_version: 1, apps: { theme: "quartz" } }, template_key: "matrix-retail", base_version: 1, updated_at: AT, updated_by: null }),
    [`GET /owner/clients/${PILOT}/draft/validate`]: () => json([]),
    [`GET /owner/clients/${PILOT}/draft/diff`]: () => json({ groups: [], stages: NONE, tasks: NONE, fields: NONE, rules: NONE, brief: NONE, blocks: [], theme: null, accent: null }),
    [`GET /owner/clients/${PILOT}/draft/changes`]: () => json([]),
    [`GET /owner/clients/${PILOT}/agent/conversations`]: () => json([]),
  });
  renderAt(`/change-requests/${CR}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Edit with assistant" }));
  expect(await screen.findByRole("tab", { name: "Configure", selected: true })).toBeDefined();
  const banner = await screen.findByText(/Applying change request: Add State, District to the start form/);
  expect(banner).toBeDefined();
});

const LIVE = {
  org: { departments: [{ key: "legal", name: "Legal", levels: [{ level: 1, name: "Executive" }] }] },
  flows: [{ key: "launch", name: "Site launch", case_label: "Site", stages: [{ key: "legal", name: "Legal", after: [], tasks: [{ id: "dd", name: "Due diligence", performer: { department: "legal", level: 1 }, form: "dd" }] }] }],
  fields: {},
  forms: {},
};
const ASKED = { ...LIVE, flows: [{ ...LIVE.flows[0], stages: [...(LIVE.flows[0]?.stages ?? []), { key: "env", name: "Environment check", after: ["legal"], tasks: [] }] }] };

test("a flow the client drew shows on the canvas, goes in the draft with one click, then is approved", async () => {
  let current = detailOf({
    kind: "change_flow",
    payload: { kind: "change_flow", base_version: 3, changes: ["Add stage env (Environment check)"] },
    summary: "Change the workflow: Add stage env (Environment check)",
    before: LIVE,
    after: ASKED,
  });
  const calls = api({
    [`GET /owner/change-requests/${CR}`]: () => json(current),
    [`POST /owner/change-requests/${CR}/apply`]: () => {
      current = { ...current, status: "in_review", linked_changes: 1, impact: null };
      return json(current);
    },
    [`POST /owner/change-requests/${CR}/approve`]: () => {
      current = { ...current, status: "approved" };
      return json(current);
    },
  });
  renderAt(`/change-requests/${CR}`);
  const user = userEvent.setup();
  expect(await screen.findByRole("heading", { name: "Workflow change" })).toBeDefined();
  const changes = within(await screen.findByRole("region", { name: "Changes asked for" }));
  expect(changes.getByText("1 change asked for")).toBeDefined();
  expect(await screen.findByRole("radio", { name: "Requested", checked: true })).toBeDefined();
  await user.click(screen.getByRole("radio", { name: "v3" })); // what runs today
  await user.click(changes.getByRole("button", { name: /Environment check/ })); // back to the request, at that stage
  expect(screen.getByRole("radio", { name: "Requested" })).toHaveProperty("checked", true);

  expect(screen.queryByRole("button", { name: "Approve" })).toBeNull(); // nothing of it is in the draft yet
  await user.click(screen.getByRole("button", { name: "Put in the draft" }));
  const approve = await screen.findByRole("button", { name: "Approve" });
  expect(screen.getByText("1 edit in the draft is linked to it.")).toBeDefined();
  await waitFor(() => expect(approve).toHaveProperty("disabled", false));
  await user.click(approve);
  expect(await screen.findByText("The next publish ships it.")).toBeDefined();
  expect(calls.filter((c) => c.startsWith("POST /owner/change-requests"))).toEqual([`POST /owner/change-requests/${CR}/apply`, `POST /owner/change-requests/${CR}/approve`]);
  await expectNoAxeViolations();
});

test("a drawn flow that no longer fits the draft can't be put in it; the reason and the assistant are there", async () => {
  api({
    [`GET /owner/change-requests/${CR}`]: () =>
      json(
        detailOf({
          kind: "change_flow",
          payload: { kind: "change_flow", base_version: 3, changes: ["Rename Legal"] },
          impact: { problems: [{ path: "/payload", message: "The draft has changed in the same place since v3: use Edit with assistant" }], notes: [] },
          before: LIVE,
          after: ASKED,
        }),
      ),
  });
  renderAt(`/change-requests/${CR}`);
  expect(await screen.findByRole("button", { name: "Put in the draft" })).toHaveProperty("disabled", true);
  expect(screen.getByText(/changed in the same place since v3/)).toBeDefined();
  expect(screen.getByRole("button", { name: "Edit with assistant" })).toHaveProperty("disabled", false);
});

test("issue 700: a reject takes its edits out, or names the edit in the way and offers to keep them", async () => {
  let current = detailOf({ status: "in_review", linked_changes: 3 });
  const bodies: unknown[] = [];
  const why = "Nothing was rejected. Can't undo 'State' by itself: change 41 'Say province too' came after it";
  api({
    [`GET /owner/change-requests/${CR}`]: () => json(current),
    [`POST /owner/change-requests/${CR}/reject`]: async (r) => {
      const body = (await r.json()) as { keep_edits: boolean };
      bodies.push(body);
      if (!body.keep_edits) return json({ type: "about:blank", title: "x", status: 409, detail: why, request_id: "r", errors: null, code: "edits_stay" }, 409);
      current = { ...current, status: "rejected", edits_kept: true };
      return json(current);
    },
  });
  renderAt(`/change-requests/${CR}`);
  const user = userEvent.setup();
  await user.type(await screen.findByRole("textbox", { name: "Note for the client admin" }), "Not this year");
  expect(screen.queryByRole("button", { name: "Keep the edits, and reject" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Reject and take 3 edits out of the draft" }));
  expect(await screen.findByText(why)).toBeDefined();
  await expectNoAxeViolations();
  await user.click(screen.getByRole("button", { name: "Keep the edits, and reject" }));
  expect(await screen.findByText("Rejected")).toBeDefined();
  expect(screen.getByText(/part of it was used/)).toBeDefined();
  expect(bodies).toEqual([
    { note: "Not this year", keep_edits: false },
    { note: "Not this year", keep_edits: true },
  ]);
});

test("Ask the client sends a question, and the request waits for their answer", async () => {
  let status: ReviewOut["status"] = "submitted";
  const sent: unknown[] = [];
  api({
    [`GET /owner/change-requests/${CR}`]: () => json(detailOf({ status, submitted_name: "Asha" })),
    [`POST /owner/change-requests/${CR}/messages`]: async (r) => {
      sent.push(await r.json());
      status = "waiting";
      return json([{ id: 1, side: "us", author: "Adi", body: "Which state?", asks: true, created_at: AT }], 201);
    },
  });
  render(
    <MemoryRouter initialEntries={[`/change-requests/${CR}`]}>
      <ConsoleApp />
    </MemoryRouter>,
  );
  const user = userEvent.setup();
  expect(await screen.findByText("From Asha")).toBeDefined();
  await user.type(await screen.findByLabelText("Write to the client"), "Which state?");
  await user.click(screen.getByRole("button", { name: "Ask the client" }));
  expect(await screen.findByText("Which state?")).toBeDefined();
  expect(await screen.findByText("Waiting for the client")).toBeDefined();
  expect(sent).toEqual([{ body: "Which state?", ask: true }]);
});
