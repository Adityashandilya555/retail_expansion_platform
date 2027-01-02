import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent, { type UserEvent } from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "../App";
import { forget } from "../session";
import { Dock } from "./Dock";

type ChangeOut = components["schemas"]["ChangeOut"];
type Transcript = components["schemas"]["Transcript"];
type Handler = (r: Request) => Response | Promise<Response>;

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const CID = "7d2e4b10-9c3a-4f5e-8b6d-1a2c3e4f5a6b";
const OWNER = "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c";
const AT = "2026-11-06T08:00:00Z";
const CLIENT = `/owner/clients/${ID}`;
const AGENT = `${CLIENT}/agent/conversations`;
const USAGE = { input_tokens: 1200, cache_creation_input_tokens: 0, cache_read_input_tokens: 3000, output_tokens: 300 };
const NOC = "Added: Fire NOC upload";
const L2 = "Approval of legal_licensing: legal L2";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail = "x") => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);

function change(id: number, summary: string, over: Partial<ChangeOut> = {}): ChangeOut {
  const patch = [{ op: "add", path: "/fields/fire_noc", value: { type: "document" } }];
  return { id, at: AT, author_owner_id: OWNER, conversation_id: CID, change_request_id: null, tool: "add_document_slot", patch, summary, undoes: null, after_sha256: "a1", ...over };
}

/** The API as the dock calls it: no conversations yet, a valid draft, `log` as the change log, plus `routes`. */
const NONE = { added: [], removed: [], changed: [] };
const ORG = {
  departments: [
    { key: "bd", name: "Business development", levels: [{ n: 1, name: "Executive" }] },
    { key: "legal", name: "Legal", levels: [{ n: 1, name: "Executive" }, { n: 2, name: "Supervisor" }] },
  ],
};
const PERSONAS = [
  { key: "bd:1", label: "Business development L1" },
  { key: "legal:1", label: "Legal L1" },
  { key: "legal:2", label: "Legal L2" },
  { key: "legal:2+cfo", label: "CFO (Legal L2)" },
  { key: "initiator", label: "Initiator only" },
];

function dockApi(routes: Record<string, Handler>, log: () => ChangeOut[] = () => []): string[] {
  const calls: string[] = [];
  const all: Record<string, Handler> = {
    [`GET ${AGENT}`]: () => json([]),
    [`POST ${AGENT}`]: async (r) => json({ id: CID, owner_id: OWNER, mode: ((await r.json()) as { mode: string }).mode, started_at: AT }, 201),
    [`GET ${CLIENT}/draft/validate`]: () => json([]),
    [`GET ${CLIENT}/draft/setup`]: () => json([]),
    [`GET ${CLIENT}/preview/personas`]: () => json(PERSONAS),
    [`GET ${CLIENT}/draft`]: () => json({ workflow: { org: ORG }, template_key: "matrix-retail", base_version: 2, updated_at: AT, updated_by: OWNER }),
    [`GET ${CLIENT}/draft/diff`]: () =>
      json({ groups: [{ key: "forms", title: "Forms", lines: ["Field added: Fire NOC"] }], stages: NONE, tasks: NONE, fields: { ...NONE, added: ["fire_noc"] }, rules: NONE, brief: NONE, blocks: [], theme: null, accent: null }),
    [`GET ${CLIENT}/draft/changes`]: (r) => {
      const asked = new URL(r.url).searchParams;
      const of = asked.get("standing_of");
      const undone = log().map((c) => c.undoes);
      const rows = of === null ? log() : log().filter((c) => c.conversation_id === of && c.undoes === null && !undone.includes(c.id));
      return json(rows.slice(0, Number(asked.get("limit") ?? 100)));
    },
    ...routes,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      calls.push(key);
      return all[key]?.(request) ?? problem(404);
    }),
  );
  return calls;
}

/** A turn's text/event-stream body that the test writes event by event, then ends or drops. */
function sse() {
  const encoder = new TextEncoder();
  let controller: ReadableStreamDefaultController<Uint8Array> | undefined;
  const body = new ReadableStream<Uint8Array>({ start: (c) => void (controller = c) });
  const raw = (text: string) => controller?.enqueue(encoder.encode(text));
  return {
    response: () => new Response(body, { headers: { "content-type": "text/event-stream" } }),
    raw,
    send: (event: string, data: object) => raw(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
    end: () => controller?.close(),
    drop: () => controller?.error(new TypeError("network error")),
  };
}

function renderDock(scheme?: "light" | "dark") {
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  renderWithZm(
    <QueryClientProvider client={queries}>
      <Dock clientId={ID} clientName="Pilot" next={3} />
    </QueryClientProvider>,
    { scheme },
  );
  return userEvent.setup();
}

const say = (user: UserEvent, text: string) => user.type(screen.getByLabelText("Message"), `${text}{Enter}`);
const log = () => within(screen.getByRole("log", { name: "Chat" }));

afterEach(() => {
  forget();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("text streams into a polite live region, and each chip appears when its edit is done", async () => {
  const turn = sse();
  let sent: unknown;
  const calls = dockApi({
    [`POST ${AGENT}/${CID}/messages`]: async (r) => {
      sent = await r.json();
      return turn.response();
    },
  });
  const user = renderDock();
  await say(user, "Add a Fire NOC upload");
  expect(screen.getByRole("log", { name: "Chat" }).getAttribute("aria-live")).toBe("polite");
  expect(await log().findByText("Add a Fire NOC upload")).toBeDefined();

  turn.send("text_delta", { text: "Adding" });
  turn.send("text_delta", { text: " the upload." });
  expect(await log().findByText("Adding the upload.")).toBeDefined();
  turn.send("tool_call", { name: "add_document_slot" });
  expect(await screen.findByText("Running add_document_slot…")).toBeDefined();
  expect(log().queryByRole("button", { name: NOC })).toBeNull(); // not before its edit is done
  turn.send("change", { change_id: 1, summary: NOC });
  expect(await log().findByRole("button", { name: NOC })).toBeDefined();
  turn.send("tool_call", { name: "set_approval_chain" });
  turn.send("change", { change_id: 2, summary: L2 });
  expect(await log().findByRole("button", { name: L2 })).toBeDefined();
  turn.send("text_delta", { text: "Done." });
  turn.send("done", { usage: USAGE });
  turn.end();
  expect(await log().findByText("Done.")).toBeDefined();
  expect(await screen.findByText(/last turn 1,200 in, 3,000 cached, 300 out; this conversation 1,200 in/)).toBeDefined();
  await waitFor(() => expect(screen.queryByText(/Running/)).toBeNull());

  expect(sent).toEqual({ text: "Add a Fire NOC upload" });
  expect(calls.filter((c) => c === `POST ${AGENT}`)).toHaveLength(1); // the conversation, started on the first message
  expect(calls.filter((c) => c === `GET ${CLIENT}/draft/validate`).length).toBeGreaterThan(1); // each change re-validates
});

test("like any chat, a new message and its reply land at the bottom and stay in view", async () => {
  const turn = sse();
  dockApi({ [`POST ${AGENT}/${CID}/messages`]: () => turn.response() }, () => [change(1, NOC, { tool: "mcp:add_document_slot", conversation_id: null })]);
  const user = renderDock();
  const region = screen.getByRole("region", { name: "Conversation and changes" });
  let height = 400;
  Object.defineProperty(region, "scrollHeight", { configurable: true, get: () => height });
  const via = await screen.findByRole("list", { name: "Via assistant" });

  height = 900;
  await say(user, "Add a Fire NOC upload");
  const mine = await log().findByText("Add a Fire NOC upload");
  expect(via.compareDocumentPosition(mine) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy(); // below the changes, not above them
  await waitFor(() => expect(region.scrollTop).toBe(900));

  height = 1300;
  turn.send("text_delta", { text: "Adding the upload." });
  expect(await log().findByText("Adding the upload.")).toBeDefined();
  await waitFor(() => expect(region.scrollTop).toBe(1300)); // the reply scrolls into view too
  turn.send("done", { usage: USAGE });
  turn.end();
});

test("retry drops the text its call streamed, and an event split across chunks still arrives", async () => {
  const turn = sse();
  dockApi({ [`POST ${AGENT}/${CID}/messages`]: () => turn.response() });
  const user = renderDock();
  await say(user, "Hi");
  turn.send("text_delta", { text: "Let me add" });
  expect(await log().findByText("Let me add")).toBeDefined();
  turn.send("retry", {});
  turn.raw("event: text_del");
  turn.raw('ta\ndata: {"text": "Hello."}\n\n: ping\n\n');
  expect(await log().findByText("Hello.")).toBeDefined();
  expect(log().queryByText(/Let me add/)).toBeNull();
  turn.send("done", { usage: USAGE });
  turn.end();
});

test("a chip opens its change's diff; Undo reverts the last change with an undone chip, or says why it can't", async () => {
  const turn = sse();
  let changes = [change(1, NOC)];
  let refuse = false;
  const asked: (string | null)[] = [];
  dockApi(
    {
      [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
      [`POST ${CLIENT}/draft/undo`]: (r) => {
        asked.push(new URL(r.url).searchParams.get("change_id"));
        if (refuse) return problem(409, "Can't undo 'Added: Fire NOC upload': field 'fire_noc' is in v2");
        const inverse = [{ op: "remove", path: "/fields/fire_noc" }];
        const meanwhile = change(3, "Theme: ember", { tool: "set_theme", conversation_id: null }); // another owner's edit, just after
        changes = [meanwhile, change(2, `Undo: ${NOC}`, { tool: "undo", undoes: 1, patch: inverse }), ...changes];
        return json({ workflow: {}, template_key: "matrix-retail", base_version: null, updated_at: AT, updated_by: OWNER });
      },
    },
    () => changes,
  );
  const user = renderDock();
  await say(user, "Add a Fire NOC upload");
  turn.send("change", { change_id: 1, summary: NOC });
  turn.send("done", { usage: USAGE });
  turn.end();

  await user.click(await log().findByRole("button", { name: NOC }));
  const diff = await screen.findByRole("dialog", { name: NOC });
  expect(diff.textContent).toContain('"path": "/fields/fire_noc"');
  await user.keyboard("{Escape}");

  await user.click(screen.getByRole("button", { name: "Undo last change" }));
  const undone = await log().findByRole("button", { name: `Undo: ${NOC}` });
  expect(log().getByText("Undone")).toBeDefined();
  await user.click(undone);
  expect((await screen.findByRole("dialog", { name: `Undo: ${NOC}` })).textContent).toContain('"op": "remove"'); // the draft's diff shows the revert
  await user.keyboard("{Escape}");

  refuse = true;
  await user.click(screen.getByRole("button", { name: "Undo last change" }));
  // nothing of this conversation is left: the draft's last change is asked about first
  await user.click(await screen.findByRole("button", { name: "Undo this change" }));
  expect(await log().findByText("Can't undo 'Added: Fire NOC upload': field 'fire_noc' is in v2")).toBeDefined();
  expect(log().getAllByRole("button", { name: `Undo: ${NOC}` })).toHaveLength(1);
  // issue 534: by its id, never "the newest"
  expect(asked).toEqual(["1", "3"]);
});

test("issue 534: Undo takes this conversation's change, and asks before it takes another's", async () => {
  const THEIRS = "Added: Lease deed upload";
  const turn = sse();
  const theirs = change(2, THEIRS, { author_owner_id: "o2", conversation_id: "c2" });
  let changes = [theirs, change(1, NOC)];
  const asked: (string | null)[] = [];
  dockApi(
    {
      [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
      [`POST ${CLIENT}/draft/undo`]: (r) => {
        const id = new URL(r.url).searchParams.get("change_id");
        asked.push(id);
        changes = [change(9, `Undo: ${NOC}`, { tool: "undo", undoes: Number(id) }), ...changes];
        return json({ workflow: {}, template_key: "matrix-retail", base_version: null, updated_at: AT, updated_by: OWNER });
      },
    },
    () => changes,
  );
  const user = renderDock();
  await say(user, "Add a Fire NOC upload");
  turn.send("change", { change_id: 1, summary: NOC });
  turn.send("done", { usage: USAGE });
  turn.end();
  const undo = screen.getByRole("button", { name: "Undo last change" });
  await waitFor(() => expect(undo).toHaveProperty("disabled", false));
  await user.click(undo);
  await waitFor(() => expect(asked).toEqual(["1"])); // not the newest: that is another owner's
  await log().findByRole("button", { name: `Undo: ${NOC}` });

  await user.click(undo);
  const dialog = await screen.findByRole("dialog", { name: "Undo a change made elsewhere?" });
  expect(dialog.textContent).toContain(`"${THEIRS}"`);
  expect(dialog.textContent).toContain("in another conversation");
  await expectNoAxeViolations();
  await user.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(asked).toEqual(["1"]);
});

test("issue 534: a conversation's own change is found however many came after it", async () => {
  const mine = change(1, NOC);
  const others = Array.from({ length: 500 }, (_, i) => change(501 - i, `Edit ${501 - i}`, { conversation_id: "c2" }));
  const turn = sse();
  const asked: (string | null)[] = [];
  dockApi(
    {
      [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
      [`POST ${CLIENT}/draft/undo`]: (r) => {
        asked.push(new URL(r.url).searchParams.get("change_id"));
        return problem(409, "Not now");
      },
    },
    () => [...others, mine],
  );
  const user = renderDock();
  await say(user, "Hello");
  turn.send("done", { usage: USAGE });
  turn.end();
  const undo = screen.getByRole("button", { name: "Undo last change" });
  await waitFor(() => expect(undo).toHaveProperty("disabled", false));
  await user.click(undo);
  await waitFor(() => expect(asked).toEqual(["1"]));
});

test("issue 534: with no change shown there is nothing to undo, whatever another session does", async () => {
  dockApi({}, () => []);
  renderDock();
  await log().findAllByRole("listitem").catch(() => []);
  expect(screen.getByRole("button", { name: "Undo last change" })).toHaveProperty("disabled", true);
});

test("issue 339: a field's unit reads as words in its change: unit: sq ft", async () => {
  const AREA = "Added: Carpet area (unit: sq ft)";
  const UNIT = "Updated field: carpet_area (unit: sq ft)";
  const added = [{ op: "add", path: "/fields/carpet_sqft", value: { type: "number", label: "Carpet area", unit: "sq_ft" } }];
  const updated = [{ op: "add", path: "/fields/carpet_area/unit", value: "sq_ft" }];
  const changes = [change(2, UNIT, { tool: "update_field", patch: updated }), change(1, AREA, { tool: "add_field", patch: added })];
  const turn = sse();
  dockApi({ [`POST ${AGENT}/${CID}/messages`]: () => turn.response() }, () => changes);
  const user = renderDock();
  await say(user, "Add carpet area in sq ft");
  turn.send("change", { change_id: 1, summary: AREA });
  turn.send("change", { change_id: 2, summary: UNIT });
  turn.send("done", { usage: USAGE });
  turn.end();

  await user.click(await log().findByRole("button", { name: AREA }));
  expect(within(await screen.findByRole("dialog", { name: AREA })).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["Added fields › carpet_sqft: Carpet area, unit: sq ft"]);
  await user.keyboard("{Escape}");
  await user.click(await log().findByRole("button", { name: UNIT }));
  expect(within(await screen.findByRole("dialog", { name: UNIT })).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["Added fields › carpet_area › unit: sq ft"]);
});

test("an invalid draft disables Publish and shows its first problem", async () => {
  const problems = [
    { path: "flows[0].stages[1].after[0]", message: "unknown stage 'fitout'" },
    { path: "fields.gst_no.type", message: "second problem" },
  ];
  dockApi({ [`GET ${CLIENT}/draft/validate`]: () => json(problems) });
  renderDock();
  const first = await screen.findByText(/unknown stage 'fitout'/);
  expect(first.textContent).toContain("flows[0].stages[1].after[0]");
  expect(screen.queryByText(/second problem/)).toBeNull();
  const publish = screen.getByRole("button", { name: "Publish" });
  expect(publish.hasAttribute("disabled")).toBe(true);
  expect(publish.getAttribute("aria-describedby")).toBe(first.id);
});

test("Preview opens the client app in a new tab as the picked role, beside the changes against live (#42)", async () => {
  let asked: unknown;
  const calls = dockApi({
    [`POST ${CLIENT}/preview-token`]: async (r) => {
      asked = await r.json();
      return json({ access_token: "p1", token_type: "bearer", expires_in: 900 });
    },
  });
  const tab = { opener: {} as unknown, location: { replace: vi.fn() }, close: vi.fn() };
  const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  const user = renderDock();

  await user.click(await screen.findByRole("button", { name: "Preview as" }));
  const changes = await screen.findByRole("group", { name: "Changes against the live release" });
  expect(within(changes).getByText("Field added: Fire NOC")).toBeDefined();
  await screen.findByRole("option", { name: "Legal L2" });
  await user.selectOptions(screen.getByRole("combobox", { name: "Preview as" }), "Legal L1");
  await user.click(screen.getByRole("button", { name: "Preview" }));

  await waitFor(() => expect(tab.location.replace).toHaveBeenCalledWith("http://localhost:5173/preview?as=legal%3A1#p1"));
  expect(open).toHaveBeenCalledWith("", "_blank");
  expect(tab.opener).toBeNull();
  expect(asked).toEqual({ as: { memberships: [{ department: "legal", level: 1, region: null }], roles: [] } });
  expect(calls).toContain(`POST ${CLIENT}/preview-token`);
});

test("Preview as a role holder takes a token for their level and role (#528), and shows both by the URL", async () => {
  let asked: unknown;
  dockApi({
    [`POST ${CLIENT}/preview-token`]: async (r) => {
      asked = await r.json();
      return json({ access_token: "p1", token_type: "bearer", expires_in: 900 });
    },
  });
  const tab = { opener: {} as unknown, location: { replace: vi.fn() }, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  const user = renderDock();
  await user.click(await screen.findByRole("button", { name: "Preview as" }));
  await screen.findByRole("option", { name: "CFO (Legal L2)" });
  await user.selectOptions(screen.getByRole("combobox", { name: "Preview as" }), "CFO (Legal L2)");
  await user.click(screen.getByRole("button", { name: "Preview" }));
  await waitFor(() => expect(tab.location.replace).toHaveBeenCalledWith("http://localhost:5173/preview?as=legal%3A2%2Bcfo#p1"));
  expect(asked).toEqual({ as: { memberships: [{ department: "legal", level: 2, region: null }], roles: ["cfo"] } });
});

test("a draft that can't be previewed says why, and closes the tab it opened", async () => {
  dockApi({ [`POST ${CLIENT}/preview-token`]: () => problem(422, "The draft can't be published: unknown stage 'fitout'") });
  const tab = { opener: {} as unknown, location: { replace: vi.fn() }, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  const user = renderDock();
  await user.click(await screen.findByRole("button", { name: "Preview as" }));
  await screen.findByRole("option", { name: "Legal L2" });
  await user.click(screen.getByRole("button", { name: "Preview" }));
  expect((await screen.findByRole("alert")).textContent).toBe("The draft can't be published: unknown stage 'fitout'");
  expect(tab.close).toHaveBeenCalled();
  expect(tab.location.replace).not.toHaveBeenCalled();
});

test("applying a change request starts its conversation for the request and says so", async () => {
  const CR = "3b9a1c2d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
  const bodies: unknown[] = [];
  const turn = sse();
  dockApi({
    [`GET /owner/change-requests/${CR}`]: () =>
      json({ id: CR, client_id: ID, client_slug: "pilot", client_name: "Pilot", kind: "add_field", payload: {}, summary: "Add State, District to the start form", note: null, status: "submitted", review_note: null, shipped_in_version: null, created_at: AT, updated_at: AT, impact: null, linked_changes: 0 }),
    [`POST ${AGENT}`]: async (r) => {
      const body = (await r.json()) as { mode: string };
      bodies.push(body);
      return json({ id: CID, owner_id: OWNER, mode: body.mode, started_at: AT, change_request_id: CR }, 201);
    },
    [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
  });
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  renderWithZm(
    <QueryClientProvider client={queries}>
      <Dock clientId={ID} clientName="Pilot" next={3} applying={CR} />
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  expect(await screen.findByText(/Applying change request: Add State, District to the start form/)).toBeDefined();
  await user.type(screen.getByRole("textbox", { name: "Message" }), "Apply it");
  await user.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(bodies).toEqual([{ mode: "edit", change_request_id: CR }]));
  turn.send("done", { usage: USAGE });
  turn.end();
});

test("an empty draft opens the dock with the template picker; a pick asks the agent to load it (#40)", async () => {
  const stream = sse();
  let sent: unknown;
  dockApi({
    "GET /owner/templates": () => json([{ key: "matrix-retail", name: "Matrix Retail" }, { key: "qsr", name: "QSR" }]),
    [`POST ${AGENT}/${CID}/messages`]: async (r) => {
      sent = await r.json();
      return stream.response();
    },
  });
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  renderWithZm(
    <QueryClientProvider client={queries}>
      <Dock clientId={ID} clientName="Pilot" next={1} />
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  const picker = await screen.findByRole("group", { name: "Start from a template" });
  await user.click(within(picker).getByRole("button", { name: "QSR" }));
  expect(await log().findByText("Start from the QSR template (qsr).")).toBeDefined();
  expect(sent).toEqual({ text: "Start from the QSR template (qsr)." });
  expect(screen.queryByRole("group", { name: "Start from a template" })).toBeNull();
  stream.send("done", { usage: USAGE });
  stream.end();
});

test("the template picker waits while its pick starts the conversation: a double click starts one", async () => {
  let created: (r: Response) => void = () => {};
  const calls = dockApi({
    "GET /owner/templates": () => json([{ key: "qsr", name: "QSR" }]),
    [`POST ${AGENT}`]: () => new Promise<Response>((r) => void (created = r)),
  });
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  renderWithZm(
    <QueryClientProvider client={queries}>
      <Dock clientId={ID} clientName="Pilot" next={1} />
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  const qsr = within(await screen.findByRole("group", { name: "Start from a template" })).getByRole("button", { name: "QSR" });
  await user.dblClick(qsr);
  await waitFor(() => expect((qsr as HTMLButtonElement).disabled).toBe(true)); // while the conversation is being created
  await user.click(qsr);
  expect(calls.filter((c) => c === `POST ${AGENT}`)).toHaveLength(1);
  created(json({ id: CID, owner_id: OWNER, mode: "configure", started_at: AT }, 201));
  await waitFor(() => expect(screen.queryByRole("group", { name: "Start from a template" })).toBeNull());
});

test("a draft with changes, or a published client, gets no template picker", async () => {
  dockApi({ "GET /owner/templates": () => json([{ key: "qsr", name: "QSR" }]) }, () => [change(1, NOC)]);
  renderDock(); // next = 3: v2 is live
  await screen.findByRole("button", { name: "Publish" });
  await waitFor(() => expect(screen.queryByRole("group", { name: "Start from a template" })).toBeNull());
});

test("a valid draft publishes after a confirm, and says when nothing changed", async () => {
  let created = true;
  const calls = dockApi({ [`POST ${CLIENT}/publish`]: () => json({ version: created ? 3 : 2, deployment_id: "d", created, sha256: "s" }) });
  const user = renderDock();
  const publish = await screen.findByRole("button", { name: "Publish" });
  await waitFor(() => expect(publish.hasAttribute("disabled")).toBe(false));
  await user.click(publish);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(calls).not.toContain(`POST ${CLIENT}/publish`);

  await user.click(publish);
  await user.click(within(await screen.findByRole("dialog", { name: "Publish v3?" })).getByRole("button", { name: "Publish" }));
  expect(await screen.findByText("Release v3 is live.")).toBeDefined();
  created = false;
  await user.click(publish);
  await user.click(within(await screen.findByRole("dialog", { name: "Publish v3?" })).getByRole("button", { name: "Publish" }));
  expect(await screen.findByText("v2 stays live.")).toBeDefined();
});

test("a dropped stream keeps the turn locked, reading the conversation back with backoff (offline too) until it ends", async () => {
  const turn = sse();
  // what the API keeps of a turn stopped between its tool runs: the owner's message (stored as the
  // turn started, unanswered once it ended), the done edits' chips from the change log, the stopped
  // reply's usage; not its text
  const kept = (running: boolean): Transcript => ({
    running,
    entries: [
      { kind: "owner", text: "Add a Fire NOC upload", unanswered: !running },
      { kind: "change", change_id: 1, summary: NOC },
    ],
    usage: { ...USAGE, output_tokens: 900 },
    read_back: false,
  });
  const reads: Handler[] = [
    () => {
      throw new TypeError("Failed to fetch"); // offline right after the drop
    },
    () => json(kept(true)), // the turn is still storing what it keeps
    () => json(kept(false)),
  ];
  const calls = dockApi({
    [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
    [`GET ${AGENT}/${CID}`]: (r) => reads.shift()?.(r) ?? problem(500),
  });
  const user = renderDock();
  await say(user, "Add a Fire NOC upload");
  turn.send("text_delta", { text: "Adding the upload." });
  turn.send("change", { change_id: 1, summary: NOC });
  await log().findByRole("button", { name: NOC });
  vi.useFakeTimers({ shouldAdvanceTime: true });
  turn.drop();

  const reading = () => calls.filter((c) => c === `GET ${AGENT}/${CID}`).length;
  expect(await screen.findByText("The connection dropped. Waiting for the agent's turn to end…")).toBeDefined();
  await waitFor(() => expect(reading()).toBe(1));
  const publish = screen.getByRole("button", { name: "Publish" });
  expect(publish.hasAttribute("disabled")).toBe(true);
  await vi.advanceTimersByTimeAsync(1000);
  await waitFor(() => expect(reading()).toBe(2));
  expect(publish.hasAttribute("disabled")).toBe(true); // running: still locked
  await vi.advanceTimersByTimeAsync(2000);
  await waitFor(() => expect(reading()).toBe(3));

  expect(await log().findByText(/The connection dropped/)).toBeDefined();
  expect(log().queryByText("Adding the upload.")).toBeNull(); // its reply wasn't kept
  expect(log().getAllByRole("button", { name: NOC })).toHaveLength(1);
  expect(log().getAllByText("Add a Fire NOC upload")).toHaveLength(1);
  expect(screen.getByText(/this conversation 1,200 in, 3,000 cached, 900 out/)).toBeDefined();
  await waitFor(() => expect(publish.hasAttribute("disabled")).toBe(false));
  expect(screen.queryByText(/Waiting for the agent's turn/)).toBeNull();
  expect(log().getByText(/Not answered/)).toBeDefined();
});

test("a read-back the API refuses for good (401, 404) stops waiting, unlocks and says why", async () => {
  const turn = sse();
  const calls = dockApi({
    [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
    [`GET ${AGENT}/${CID}`]: () => problem(404, "No such conversation"),
  });
  const user = renderDock();
  await say(user, "Add a Fire NOC upload");
  turn.drop();
  expect(await log().findByText(/couldn't be read back\. No such conversation/)).toBeDefined();
  const publish = screen.getByRole("button", { name: "Publish" });
  await waitFor(() => expect(publish.hasAttribute("disabled")).toBe(false));
  expect(calls.filter((c) => c === `GET ${AGENT}/${CID}`)).toHaveLength(1); // no second try
});

test("an unanswered message offers to send it again, leaving the message box as it is", async () => {
  const turn = sse();
  const sent: unknown[] = [];
  dockApi({
    [`GET ${AGENT}`]: () => json([{ id: CID, owner_id: OWNER, mode: "edit", started_at: AT }]),
    [`GET ${AGENT}/${CID}`]: () =>
      json({ entries: [{ kind: "owner", text: "Add a GST number", unanswered: true }], usage: USAGE, running: false, read_back: false } satisfies Transcript),
    [`POST ${AGENT}/${CID}/messages`]: async (r) => {
      sent.push(await r.json());
      return turn.response();
    },
  });
  const user = renderDock();
  const select = await screen.findByLabelText("Conversation");
  await waitFor(() => expect(within(select).getAllByRole("option")).toHaveLength(2));
  await user.selectOptions(select, CID);
  expect(await log().findByText(/Not answered/)).toBeDefined();
  await user.type(screen.getByLabelText("Message"), "draft");
  await user.click(log().getByRole("button", { name: "Send again" }));
  turn.send("text_delta", { text: "Added." });
  turn.send("done", { usage: USAGE });
  turn.end();
  expect(await log().findByText("Added.")).toBeDefined();
  expect(sent).toEqual([{ text: "Add a GST number" }]);
  expect(screen.getByLabelText<HTMLTextAreaElement>("Message").value).toBe("draft");
});

test("a message the API never got says it wasn't sent, not that the connection dropped, and stays to send again", async () => {
  const calls = dockApi({
    [`POST ${AGENT}/${CID}/messages`]: () => {
      throw new TypeError("Failed to fetch");
    },
  });
  const user = renderDock();
  await say(user, "Add a GST number");
  expect(await log().findByText(/Your message wasn't sent/)).toBeDefined();
  expect(log().queryByText(/connection dropped/)).toBeNull();
  expect(log().queryByText("Add a GST number")).toBeNull();
  expect(screen.getByLabelText<HTMLTextAreaElement>("Message").value).toBe("Add a GST number");
  expect(calls).not.toContain(`GET ${AGENT}/${CID}`);
});

test("Publish waits while the draft is re-validated after a turn", async () => {
  const turn = sse();
  let release: (() => void) | undefined;
  let checks = 0;
  dockApi({
    [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
    [`GET ${CLIENT}/draft/validate`]: async () => {
      if (checks++ > 0) await new Promise<void>((r) => (release = r)); // re-validating after the turn
      return json([]);
    },
  });
  const user = renderDock();
  const publish = await screen.findByRole("button", { name: "Publish" });
  await waitFor(() => expect(publish.hasAttribute("disabled")).toBe(false));
  await say(user, "Add a Fire NOC upload");
  turn.send("done", { usage: USAGE });
  turn.end();
  await waitFor(() => expect(release).toBeDefined());
  await waitFor(() => expect(screen.queryByText(/Publish waits until the agent's turn ends/)).toBeNull());
  expect(publish.hasAttribute("disabled")).toBe(true); // the turn ended, but the check hasn't
  release?.();
  await waitFor(() => expect(publish.hasAttribute("disabled")).toBe(false));
});

test("a validation that fails disables Publish and says so", async () => {
  dockApi({ [`GET ${CLIENT}/draft/validate`]: () => problem(503, "The client's vault is unreachable.") });
  renderDock();
  const said = await screen.findByText(/Couldn't check the draft, so it can't be published yet/);
  expect(said.textContent).toContain("The client's vault is unreachable.");
  const publish = screen.getByRole("button", { name: "Publish" });
  expect(publish.hasAttribute("disabled")).toBe(true);
  expect(publish.getAttribute("aria-describedby")).toBe(said.id);
});

test("refusals, errors and a busy conversation show in the conversation; the message stays to send again", async () => {
  const turn = sse();
  let busy = true;
  dockApi({
    [`POST ${AGENT}/${CID}/messages`]: () =>
      busy ? problem(409, "A turn is already running in this conversation. Send again when it has finished.") : turn.response(),
  });
  const user = renderDock();
  await say(user, "Add a GST number");
  expect(await log().findByText(/A turn is already running/)).toBeDefined();
  expect(screen.getByLabelText<HTMLTextAreaElement>("Message").value).toBe("Add a GST number");

  busy = false;
  await user.click(screen.getByRole("button", { name: "Send" }));
  turn.send("refusal", { category: "cyber" });
  turn.send("error", { message: "The model is unavailable (APIConnectionError). Try again." });
  turn.send("done", { usage: USAGE });
  turn.end();
  expect(await log().findByText("The agent declined this request")).toBeDefined();
  expect(log().getByText(/Nothing in it was applied \(cyber\)/)).toBeDefined();
  expect(log().getByText("The model is unavailable (APIConnectionError). Try again.")).toBeDefined();
  expect(screen.getByLabelText<HTMLTextAreaElement>("Message").value).toBe("");
});

test("the owner sees the client's token limit coming at 80%, and goes on past it in the same conversation", async () => {
  const LIMIT = "The assistant has used the tokens set aside for this client.";
  const sent: unknown[] = [];
  let turn = sse();
  const calls = dockApi({
    [`POST ${AGENT}/${CID}/messages`]: async (r) => {
      sent.push(await r.json());
      turn = sse();
      return turn.response();
    },
  });
  const user = renderDock();
  const done = (used: number) => {
    turn.send("done", { usage: USAGE, budget: { used, limit: 1000 } });
    turn.end();
  };
  await say(user, "Add a GST number");
  await waitFor(() => expect(sent).toHaveLength(1));
  turn.send("text_delta", { text: "Added." });
  done(799);
  await waitFor(() => expect(screen.queryByText("The agent is working…")).toBeNull());
  expect(screen.queryByText(/of the tokens set aside/)).toBeNull();

  await say(user, "And a PAN");
  await waitFor(() => expect(sent).toHaveLength(2));
  turn.send("error", { message: LIMIT, go_on: true, answered: false });
  done(996);
  expect(await screen.findByText("The assistant has used 99% of the tokens set aside for this client.")).toBeDefined();

  // no reply was saved, so the agent won't see the message: it goes again
  const goOn = async () => user.click(await log().findByRole("button", { name: "Go on" }));
  await goOn();
  await waitFor(() => expect(sent).toHaveLength(3));
  expect(sent[2]).toEqual({ text: "And a PAN", go_on: true });
  expect(log().queryByRole("button", { name: "Go on" })).toBeNull();
  // nor was this one's, though its text shows
  turn.send("text_delta", { text: "Let me look." });
  turn.send("error", { message: LIMIT, go_on: true, answered: false });
  done(996);
  await goOn();
  await waitFor(() => expect(sent[3]).toEqual({ text: "And a PAN", go_on: true }));
  // saved, though the turn showed nothing: the message isn't sent twice
  turn.send("tool_call", { name: "get_overview" });
  turn.send("error", { message: LIMIT, go_on: true, answered: true });
  done(996);
  await goOn();
  await waitFor(() => expect(sent[4]).toEqual({ text: "Go on.", go_on: true }));
  // the limit on one message's calls: going on allows no more of the client's tokens
  turn.send("error", { message: "Many calls.", go_on: false, answered: true });
  done(996);
  await goOn();
  await waitFor(() => expect(sent[5]).toEqual({ text: "Go on." }));
  expect(calls.filter((c) => c === `POST ${AGENT}`)).toHaveLength(1);
});

test("an edit has no setup buttons, though the assistant read something back", async () => {
  dockApi({
    [`GET ${AGENT}`]: () => json([{ id: CID, owner_id: OWNER, mode: "edit", started_at: AT, change_request_id: null }]),
    [`GET ${AGENT}/${CID}`]: () => json({ entries: [{ kind: "agent", text: "You want the CFO out. Right?" }], usage: USAGE, running: false, read_back: true }),
  });
  renderDock();
  await screen.findByRole("option", { name: /^(?!New)/ });
  await userEvent.setup().selectOptions(screen.getByRole("combobox", { name: "Conversation" }), CID);
  expect(await screen.findByText("You want the CFO out. Right?")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Yes, save it" })).toBeNull();
});

test("a setup shows its rounds, and a read-back is answered with a button (issue 689)", async () => {
  const words = { ask: "Which approvals are needed only sometimes?", answer: "CFO above 10 lakh, for Mumbai not sure", state: "open" };
  const round = (title: string, state: string, more: object = {}) => ({ title, state, agreed: [], said: [], later: [], ...more });
  const sent: unknown[] = [];
  let down = true;
  dockApi({
    [`GET ${CLIENT}/draft/setup`]: () =>
      down ? ((down = false), problem(503)) : json([round("The thing and the people", "settled", { agreed: [{ ask: "What is one case?", answer: "A Site", state: "answered" }] }), round("The way through", "open", { said: [words] }), round("Screens", "waiting")]),
    [`GET ${AGENT}`]: () => json([CID, "other"].map((id) => ({ id, owner_id: OWNER, mode: "configure", started_at: AT, change_request_id: null }))),
    [`GET ${AGENT}/${CID}`]: () => json({ entries: [{ kind: "agent", text: "You said the CFO approves above 10 lakh. Right?" }], usage: USAGE, running: false, read_back: true }),
    [`GET ${AGENT}/other`]: () => json({ entries: [{ kind: "agent", text: "And for Mumbai?" }], usage: USAGE, running: false, read_back: false }),
    [`POST ${AGENT}/${CID}/messages`]: async (r) => {
      sent.push(await r.json());
      return problem(409, "Busy");
    },
  });
  renderDock();
  const user = userEvent.setup();
  await user.click(within((await screen.findByText("Couldn't read where the setup is.")).parentElement as HTMLElement).getByRole("button", { name: "Retry" }));
  const setup = within(await screen.findByRole("region", { name: "Setup" }));
  expect(setup.getByText("1 said, not agreed yet")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Yes, save it" })).toBeNull(); // nothing was read back in a new chat
  await user.click(setup.getByRole("button", { name: "Round 2 of 3: The way through" }));
  expect(await setup.findByText(/"CFO above 10 lakh, for Mumbai not sure"/)).toBeDefined();
  expect(setup.getByText(/A Site/)).toBeDefined();
  await expectNoAxeViolations(document.body);

  await user.selectOptions(screen.getByRole("combobox", { name: "Conversation" }), "other");
  expect(await screen.findByText("And for Mumbai?")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Yes, save it" })).toBeNull(); // it still asks for something
  await user.selectOptions(screen.getByRole("combobox", { name: "Conversation" }), CID);
  await user.click(await screen.findByRole("button", { name: "Change something" }));
  expect((screen.getByRole("textbox", { name: "Message" }) as HTMLTextAreaElement).value).toBe("Change this: ");
  await user.click(screen.getByRole("button", { name: "Yes, save it" }));
  await waitFor(() => expect(sent).toEqual([{ text: "Yes, save it." }]));
});

test("the conversation list opens a stored conversation; the mode toggle starts a new one in that mode", async () => {
  const turn = sse();
  const modes: unknown[] = [];
  dockApi({
    [`GET ${AGENT}`]: () => json([{ id: CID, owner_id: OWNER, mode: "edit", started_at: AT }]),
    [`GET ${AGENT}/${CID}`]: () => json({ entries: [{ kind: "agent", text: "Earlier reply." }, { kind: "change", change_id: 1, summary: NOC }], usage: USAGE }),
    [`POST ${AGENT}`]: async (r) => {
      modes.push(await r.json());
      return json({ id: CID, owner_id: OWNER, mode: "configure", started_at: AT }, 201);
    },
    [`POST ${AGENT}/${CID}/messages`]: () => turn.response(),
  });
  const user = renderDock();
  const select = await screen.findByLabelText("Conversation");
  await waitFor(() => expect(within(select).getAllByRole("option")).toHaveLength(2));
  await user.selectOptions(select, CID);
  expect(await log().findByText("Earlier reply.")).toBeDefined();
  expect(log().getByRole("button", { name: NOC })).toBeDefined();
  expect(screen.getByRole("radio", { name: "Edit" })).toHaveProperty("checked", true);
  expect(screen.getByText(/this conversation 1,200 in/)).toBeDefined();

  await user.click(screen.getByRole("radio", { name: "Configure" }));
  expect(log().queryByText("Earlier reply.")).toBeNull();
  await say(user, "Set up Matrix Retail");
  turn.send("done", { usage: USAGE });
  turn.end();
  await waitFor(() => expect(modes).toEqual([{ mode: "configure" }]));
});

test.each(["light", "dark"] as const)("the dock passes axe in %s", async (scheme) => {
  dockApi({
    [`GET ${AGENT}`]: () => json([{ id: CID, owner_id: OWNER, mode: "edit", started_at: AT }]),
    [`GET ${AGENT}/${CID}`]: () =>
      json({
        entries: [
          { kind: "owner", text: "Add a Fire NOC upload", unanswered: true },
          { kind: "agent", text: "Adding the upload." },
          { kind: "change", change_id: 1, summary: NOC },
          { kind: "refusal", category: null },
        ],
        usage: USAGE,
      }),
    [`GET ${CLIENT}/draft/validate`]: () => json([{ path: "flows[0].stages[1].after[0]", message: "unknown stage 'fitout'" }]),
  });
  const user = renderDock(scheme);
  const select = await screen.findByLabelText("Conversation");
  await waitFor(() => expect(within(select).getAllByRole("option")).toHaveLength(2));
  await user.selectOptions(select, CID);
  await log().findByRole("button", { name: NOC });
  await screen.findByText(/unknown stage/);
  await expectNoAxeViolations();
});

/** The console on a ready client's page, its API as `dockApi` plus `routes`. */
function renderClientPage(routes: Record<string, Handler> = {}) {
  const steps = ["supabase_project", "seed_draft"].map((step, i) => ({ step, seq: i + 1, status: "done", attempts: 0, last_error: null, updated_at: AT }));
  dockApi({
    "POST /owner/auth/refresh": () => json({ access_token: "o1", token_type: "bearer", expires_in: 900 }),
    "GET /owner/me": () => json({ id: OWNER, email: "adi@zm.demo", name: "Adi" }),
    [`GET ${CLIENT}`]: () =>
      json({ id: ID, slug: "matrix-retail", name: "Matrix Retail", workspace_code: "MR-1", template_key: "matrix-retail", status: "ready", created_at: AT, last_release: null, steps, releases: [] }),
    [`GET ${CLIENT}/draft`]: () => json({ workflow: { schema_version: 1, apps: { theme: "quartz" } }, template_key: "matrix-retail", base_version: null, updated_at: AT, updated_by: null }),
    ...routes,
  });
  render(
    <MemoryRouter initialEntries={[`/clients/${ID}`]}>
      <ConsoleApp />
    </MemoryRouter>,
  );
  return userEvent.setup();
}

const reason = (button: HTMLElement) => document.getElementById(button.getAttribute("aria-describedby") ?? "")?.textContent;

/** A draft with two flows; `rent` is what the live release hadn't got. */
const task = (id: string, name: string) => ({ id, name, performer: { department: "legal", level: 1 } });
const FLOWS = (rent: boolean) => ({
  org: ORG,
  fields: { lease_ends: { type: "date", label: "Lease ends on" } },
  flows: [
    { key: "launch", name: "Site launch", case_label: "Site", start: { performers: [], form: "new" }, stages: [{ key: "legal", name: "Legal", department: "legal", tasks: [task("review", "Review the lease"), ...(rent ? [task("rent", "Approve the rent")] : [])] }] },
    { key: "renewal", name: "Lease renewal", case_label: "Renewal", start: { performers: [], form: "new" }, stages: [{ key: "terms", name: "Terms", department: "legal", tasks: [task("agree", "Agree the terms")] }] },
  ],
});
const withFlows = (routes: Record<string, Handler> = {}) =>
  dockApi({
    [`GET ${CLIENT}/draft`]: () => json({ workflow: FLOWS(true), template_key: "matrix-retail", base_version: 2, updated_at: AT, updated_by: OWNER }),
    [`GET ${CLIENT}/draft/live`]: () => json({ version: 2, workflow: FLOWS(false) }),
    ...routes,
  });

test("the draft's flows show on the canvas beside the assistant, with what changed since the live release", async () => {
  withFlows();
  const user = renderDock();
  const changes = await screen.findByRole("region", { name: "Changes since v2" });
  expect(within(changes).getByText("1 change since v2")).toBeDefined();
  await user.click(within(changes).getByRole("button", { name: /Approve the rent/ }));

  const settings = await screen.findByRole("region", { name: "Settings of Approve the rent" });
  expect(within(settings).getByText("New")).toBeDefined();
  expect(settings.textContent).toContain("Done byExecutive");
  await expectNoAxeViolations();
});

test("a step picked on the canvas is named in the next message, by the keys the agent's tools take", async () => {
  const turn = sse();
  let sent: unknown;
  withFlows({
    [`POST ${AGENT}/${CID}/messages`]: async (r) => {
      sent = await r.json();
      return turn.response();
    },
  });
  const user = renderDock();
  await user.click(await screen.findByRole("button", { name: /Approve the rent/ }));
  await user.click(await screen.findByRole("button", { name: "Change this with the assistant" }));
  await say(user, "Let the CFO do this");
  await waitFor(() => expect(sent).toEqual({ text: "Let the CFO do this\n\nAbout “Approve the rent” (step rent of stage launch.legal)." }));
  expect(screen.queryByRole("button", { name: "Remove Approve the rent" })).toBeNull(); // sent: the next message starts clean
});

test("Link two flows writes a message to check and send; nothing is sent or edited by itself", async () => {
  const calls = withFlows();
  const user = renderDock();
  await user.click(await screen.findByRole("button", { name: "Add" }));
  await user.click(await screen.findByRole("menuitem", { name: "Link two flows" }));
  const dialog = await screen.findByRole("dialog", { name: "Link two flows" });
  await user.selectOptions(within(dialog).getByLabelText("When"), "A date comes near");
  await user.click(within(dialog).getByRole("button", { name: "Write the message" }));
  expect((screen.getByLabelText("Message") as HTMLTextAreaElement).value).toBe(
    "30 days before “Lease ends on” of a Site, open a new Renewal in Lease renewal and copy the details it needs.",
  );
  expect(calls.filter((c) => !c.startsWith("GET"))).toEqual([]);
});

test("the whole draft downloads as JSON, not only what the canvas draws", async () => {
  withFlows();
  let saved: Blob | undefined;
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: (b: Blob) => ((saved = b), "blob:x"), revokeObjectURL: () => undefined }));
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  const user = renderDock();
  await user.click(await screen.findByRole("button", { name: "Download the whole workflow (JSON)" }));
  expect((click.mock.contexts[0] as HTMLAnchorElement).download).toBe("pilot-workflow.json");
  expect(JSON.parse((await saved?.text()) ?? "")).toEqual(FLOWS(true));
});

test("the client page's Configure tab opens the dock", async () => {
  const user = renderClientPage();
  await user.click(await screen.findByRole("tab", { name: "Configure" }));
  expect(await screen.findByLabelText("Message")).toBeDefined();
  expect(screen.getByRole("button", { name: "Publish" })).toBeDefined();
  await user.click(screen.getByRole("tab", { name: "Overview" }));
  expect(await screen.findByRole("table", { name: "Provisioning" })).toBeDefined();
});

test("while a turn runs, both Publish buttons wait for it, and it goes on with the Overview showing", async () => {
  const turn = sse();
  const user = renderClientPage({ [`POST ${AGENT}/${CID}/messages`]: () => turn.response() });
  await user.click(await screen.findByRole("tab", { name: "Configure" }));
  await say(user, "Add a Fire NOC upload");
  turn.send("tool_call", { name: "add_document_slot" });
  await screen.findByText("Running add_document_slot…");
  const docked = screen.getByRole("button", { name: "Publish" });
  expect(docked.hasAttribute("disabled")).toBe(true);
  expect(reason(docked)).toBe("Publish waits until the agent's turn ends.");

  await user.click(screen.getByRole("tab", { name: "Overview" }));
  const publish = await screen.findByRole("button", { name: "Publish draft as v1" });
  expect(publish.hasAttribute("disabled")).toBe(true);
  expect(reason(publish)).toBe("The agent is changing the draft in Configure. Publish once its turn ends.");
  turn.send("change", { change_id: 1, summary: NOC });
  turn.send("done", { usage: USAGE });
  turn.end();
  await waitFor(() => expect(publish.hasAttribute("disabled")).toBe(false));

  await user.click(screen.getByRole("tab", { name: "Configure" }));
  expect(await log().findByRole("button", { name: NOC })).toBeDefined(); // the dock kept the turn
  await waitFor(() => expect(screen.getByRole("button", { name: "Publish" }).hasAttribute("disabled")).toBe(false));
});

test("edits made over MCP show as via assistant, open their diff, and undo like any other", async () => {
  const mcp = (id: number, summary: string) => change(id, summary, { tool: `mcp:${id === 1 ? "add_document_slot" : "set_approval_chain"}`, conversation_id: null });
  let changes = [mcp(2, L2), mcp(1, NOC), change(0, "Theme: ember", { tool: "set_theme", conversation_id: null })];
  dockApi(
    {
      [`POST ${CLIENT}/draft/undo`]: () => {
        changes = [change(3, `Undo: ${L2}`, { tool: "undo", undoes: 2, conversation_id: null }), ...changes];
        return json({ workflow: {}, template_key: "matrix-retail", base_version: null, updated_at: AT, updated_by: OWNER });
      },
    },
    () => changes,
  );
  const user = renderDock();
  const via = await screen.findByRole("list", { name: "Via assistant" });
  expect(within(via).getAllByRole("button").map((b) => b.textContent)).toEqual([NOC, L2]); // oldest first, like the chat; the theme isn't one
  // the conversation comes last, right above the composer: a new message lands at the bottom, like any chat
  const chat = screen.getByRole("log", { name: "Chat" });
  expect(via.compareDocumentPosition(chat) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await user.click(within(via).getByRole("button", { name: NOC }));
  expect(await screen.findByRole("dialog", { name: `Via assistant: ${NOC}` })).toBeDefined();
  await user.keyboard("{Escape}");

  await user.click(screen.getByRole("button", { name: "Undo last change" }));
  await user.click(await screen.findByRole("button", { name: "Undo this change" }));
  await waitFor(() => expect(within(via).getByText("Undone")).toBeDefined());
  expect(within(via).getByText("Undone").closest("[role=listitem]")?.textContent).toContain(L2);
  await expectNoAxeViolations();
});
