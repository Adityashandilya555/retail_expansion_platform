import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { moveLines, moveNote, PublishDialog, runningSites, SaveAsTemplate } from "./Publish";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

function draw(answer: () => Response) {
  const sent: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      sent.push({ method: r.method, path: new URL(r.url).pathname, body: r.method === "POST" ? await r.clone().json() : null });
      return answer();
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <SaveAsTemplate clientId={CLIENT} version={2} />
    </QueryClientProvider>,
  );
  return sent;
}

test("S3-29: save a release as a template", async () => {
  const sent = draw(() => json({ key: "shop_v2", name: "Shop v2", origin: "client", source_client: "shop", source_version: 2 }, 201));
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Save as template: v2" }));
  const dialog = await screen.findByRole("dialog", { name: "Save v2 as a template" });
  const save = within(dialog).getByRole("button", { name: "Save template" });
  expect((save as HTMLButtonElement).disabled).toBe(true);
  await user.type(within(dialog).getByLabelText(/Key/), "shop_v2");
  await user.type(within(dialog).getByLabelText(/Name/), "Shop v2");
  await expectNoAxeViolations();
  await user.click(save);
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({ method: "POST", path: `/owner/clients/${CLIENT}/templates`, body: { key: "shop_v2", name: "Shop v2", version: 2 } });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

test("a taken key keeps the dialog open with the reason", async () => {
  draw(() => json({ type: "about:blank", title: "x", status: 409, detail: "Template 'qsr' exists already", request_id: "r", errors: null }, 409));
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Save as template: v2" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(within(dialog).getByLabelText(/Key/), "qsr");
  await user.type(within(dialog).getByLabelText(/Name/), "QSR again");
  await user.click(within(dialog).getByRole("button", { name: "Save template" }));
  expect(await within(dialog).findByText("Template 'qsr' exists already")).toBeDefined();
});

const place = (department: string, level: number, name: string) => ({ department, level, name });
const none = { added: [], changed: [], removed: [] };

test("#332: the org moves read as who moves where and the open tasks that follow", () => {
  expect(
    moveLines({
      moves: [
        { from: place("legal", 3, "Legal L3"), to: place("compliance", 2, "Compliance L2"), people: 12, tasks: 3 },
        { from: place("audit", 1, "Audit L1"), to: place("legal", 1, "Legal L1"), people: 1, tasks: 1 },
        { from: place("audit", 2, "Audit L2"), to: place("legal", 2, "Legal L2"), people: 0, tasks: 0 },
      ],
      problems: [],
    }),
  ).toEqual([
    "12 people: Legal L3 → Compliance L2; 3 open tasks follow them",
    "1 person: Audit L1 → Legal L1; 1 open task follows them",
    "Nobody now: Audit L2 → Legal L2",
  ]);
});

test("#332: the Publish dialog lists the moves first, and a move with nowhere to go blocks Publish", async () => {
  const answers: Record<string, unknown> = {
    validate: [],
    diff: { groups: [], fields: none, stages: none, tasks: none, rules: none, brief: none, blocks: [], theme: null, accent: null },
    decisions: [],
    "dropped-flows": { flows: [], targets: [], can_delete: false },
    "unique-clashes": [],
    moves: {
      moves: [{ from: place("legal", 3, "Legal L3"), to: place("legal", 2, "Legal L2"), people: 2, tasks: 1 }],
      problems: ["audit L3 has nowhere to go: legal has no level 3"],
    },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => json(answers[new URL(r.url).pathname.split("/").pop() ?? ""] ?? {})),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PublishDialog clientId={CLIENT} clientName="Shop" next={3} opened onClose={() => undefined} />
    </QueryClientProvider>,
  );
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  const list = await within(dialog).findByRole("list", { name: "People who move on Publish" });
  expect(within(list).getByText("2 people: Legal L3 → Legal L2; 1 open task follows them")).toBeDefined();
  expect(within(dialog).getByText("audit L3 has nowhere to go: legal has no level 3")).toBeDefined();
  await waitFor(() => expect((within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement).disabled).toBe(true));
  await expectNoAxeViolations();
});

function publishing(overview: unknown, checks: unknown[] = []) {
  const posted: unknown[] = [];
  const answers: Record<string, unknown> = {
    validate: [],
    diff: { groups: [], fields: none, stages: none, tasks: none, rules: none, brief: none, blocks: [], theme: null, accent: null },
    decisions: [],
    "dropped-flows": { flows: [], targets: [], can_delete: false },
    "unique-clashes": [],
    moves: { moves: [], problems: [] },
    checks: { checks, settings: [] },
    overview,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const last = new URL(r.url).pathname.split("/").pop() ?? "";
      if (r.method === "POST") {
        posted.push(await r.clone().json());
        return json({ version: 3, deployment_id: "d3", created: true, sha256: "s", warnings: [], moved: { people: 0, unplaced: 0 } });
      }
      return json(answers[last] ?? {});
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PublishDialog clientId={CLIENT} clientName="Shop" next={3} opened onClose={() => undefined} />
    </QueryClientProvider>,
  );
  return posted;
}

const overview = [
  { id: "other", slug: "other", status: "ready", cases_in_progress: [{ flow: "store_launch", count: 9 }] },
  {
    id: CLIENT,
    slug: "shop",
    status: "ready",
    cases_in_progress: [{ flow: "store_launch", count: 2 }, { flow: "kiosk", count: 1 }],
    case_nouns: { one: "site", many: "sites" },
  },
];

test("issue 333: Move running sites is checked by default, says how many run, and is sent with Publish", async () => {
  const posted = publishing(overview);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  const box = await within(dialog).findByRole("checkbox", { name: "Move running sites to this release" }) as HTMLInputElement;
  expect(box.checked).toBe(true);
  expect(
    await within(dialog).findByText("3 running sites; any that can't move stay on their release and are listed under Running sites."),
  ).toBeDefined();
  await expectNoAxeViolations();
  const publish = within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement;
  await waitFor(() => expect(publish.disabled).toBe(false));
  await userEvent.setup().click(publish);
  await waitFor(() => expect(posted).toEqual([{ move_running: true }]));
});

test("issue 333: unchecked, Publish leaves running sites on their release", async () => {
  const posted = publishing(null);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  const user = userEvent.setup();
  // the overview didn't answer: the client's nouns aren't known, so neutral words
  await user.click(await within(dialog).findByRole("checkbox", { name: "Move running cases to this release" }));
  expect(within(dialog).getByText(/Running cases stay on their release/)).toBeDefined();
  const publish = within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement;
  await waitFor(() => expect(publish.disabled).toBe(false));
  await user.click(publish);
  await waitFor(() => expect(posted).toEqual([{ move_running: false }]));
});

test("issue 531: with no engine check, Publish asks why, then sends the reason", async () => {
  const posted = publishing(overview);
  const refusal = { title: "Service Unavailable", status: 503, detail: "The sandbox engine isn't answering", code: "no_engine_check" };
  const fetched = globalThis.fetch as unknown as (r: Request) => Promise<Response>;
  let refused = false;
  vi.stubGlobal("fetch", vi.fn(async (r: Request) => {
    const answer = await fetched(r);
    if (r.method !== "POST" || refused) return answer;
    refused = true;
    return new Response(JSON.stringify(refusal), { status: 503, headers: { "content-type": "application/problem+json" } });
  }));
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  const publish = within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement;
  await waitFor(() => expect(publish.disabled).toBe(false));
  expect(within(dialog).queryByRole("textbox")).toBeNull();
  const user = userEvent.setup();
  await user.click(publish);
  expect(await within(dialog).findByText("The sandbox engine isn't answering")).toBeDefined();
  await user.type(within(dialog).getByRole("textbox", { name: "Why publish without the engine check?" }), " Launch is today ");
  await expectNoAxeViolations();
  await user.click(publish);
  await waitFor(() => expect(posted).toEqual([{ move_running: true }, { move_running: true, without_sandbox: "Launch is today" }]));
});

const missed = (over: Record<string, unknown> = {}) => ({ key: "approval:legal:check_ok", approval: "Agreement check: Legal L3 approval", step: "Agreement check", sites: ["MX-0001", "MX-0002"], imported: false, choice: "ask", ...over });

/** `publishing` with sites that miss approvals; `refuse`: the first Publish is refused, as for a draft that changed since. */
function publishingMissed(asks: unknown, refuse = false) {
  const posted = publishing(overview);
  const fetched = globalThis.fetch as unknown as (r: Request) => Promise<Response>;
  let asked = 0;
  let refused = !refuse;
  vi.stubGlobal("fetch", vi.fn(async (r: Request) => {
    if (r.url.endsWith("/publish/missing-approvals")) return asks === null ? json({ title: "x", status: 503, detail: "x" }, 503) : json({ draft_sha256: `sha${++asked}`, asks });
    const answer = await fetched(r);
    if (r.method !== "POST" || refused) return answer;
    refused = true;
    return json({ title: "Conflict", status: 409, detail: "The draft has changed since: look at it again" }, 409);
  }));
  return posted;
}

test("issue 844: Publish asks what happens to sites that miss an added approval, and sends the answers", async () => {
  const posted = publishingMissed([missed(), missed({ key: "approval:bd:site_ok:imported", approval: "Site visit: BD L2 approval", step: "Site visit", sites: ["MX-0003"], imported: true, choice: "keep" })], true);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  const first = await within(dialog).findByRole("radiogroup", { name: "2 sites already passed Agreement check. Ask them for the new approval?" });
  const second = within(dialog).getByRole("radiogroup", { name: "1 site already passed Site visit before the import. Ask it for the new approval?" });
  expect(within(dialog).getByText("Agreement check: Legal L3 approval: MX-0001, MX-0002")).toBeDefined();
  expect(within(first).getByRole("radio", { name: "Ask them" })).toHaveProperty("checked", true);
  expect(within(second).getByRole("radio", { name: "Only from now on" })).toHaveProperty("checked", true);
  expect(within(first).getAllByRole("radio").map((r) => (r as HTMLInputElement).value)).toEqual(["ask", "keep", "leave", "reopen"]);
  await expectNoAxeViolations();
  const user = userEvent.setup();
  await user.click(within(first).getByRole("radio", { name: "Leave them on the old release" }));
  const publish = within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement;
  await waitFor(() => expect(publish.disabled).toBe(false));
  await user.click(publish);
  // the draft changed meanwhile: it says so, looks again, and keeps what was chosen
  expect(await within(dialog).findByText("The draft has changed since: look at it again")).toBeDefined();
  await waitFor(() => expect(publish.disabled).toBe(false));
  await user.click(publish);
  const changed = { "approval:legal:check_ok": "leave", "approval:bd:site_ok:imported": "keep" };
  await waitFor(() => expect(posted).toEqual([{ move_running: true, changed, draft_sha256: "sha1" }, { move_running: true, changed, draft_sha256: "sha2" }]));
});

test("issue 844: with the running sites left where they are nothing is asked; unchecked, Publish says what happens", async () => {
  const posted = publishingMissed([missed()]);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  await within(dialog).findByRole("radiogroup");
  const user = userEvent.setup();
  await user.click(within(dialog).getByRole("checkbox", { name: "Move running sites to this release" }));
  expect(within(dialog).queryByRole("radiogroup")).toBeNull();
  const publish = within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement;
  await waitFor(() => expect(publish.disabled).toBe(false));
  await user.click(publish);
  await waitFor(() => expect(posted).toEqual([{ move_running: false }]));
  cleanup();
  publishingMissed(null);
  expect(await screen.findByText(/Couldn't check which running sites miss an approval.*except for steps done before an import/)).toBeDefined();
});

test("issue 333: the note without a count, and no box before the first release", () => {
  const sites = { one: "site", many: "sites" };
  expect(moveNote(null, sites)).toBe("Running sites that move cleanly follow it; any that can't move stay on their release and are listed under Running sites.");
  expect(moveNote(1, sites)).toBe("1 running site; any that can't move stay on their release and are listed under Running sites.");
  // a client whose nouns aren't known yet, or with several flows: neutral words, never "sites"
  expect(moveNote(2)).toBe("2 running cases; any that can't move stay on their release and are listed under Running cases.");
  expect(runningSites(undefined, CLIENT)).toBeNull();
  expect(runningSites([{ ...overview[1], cases_in_progress: null }] as never, CLIENT)).toBeNull();
});

test("issue 333: the first publish has no running sites to move", async () => {
  publishing([]);
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PublishDialog clientId={CLIENT} clientName="Shop" next={1} opened onClose={() => undefined} />
    </QueryClientProvider>,
  );
  const first = await screen.findByRole("dialog", { name: "Publish v1?" });
  expect(within(first).queryByRole("checkbox", { name: "Move running sites to this release" })).toBeNull();
});

test("issue 481: cases that already share a unique value wait for the owner, who keeps exactly what they saw", async () => {
  const found = { rule: "store_launch.ca", label: "CA code", groups: [["MX-0001", "MX-0004"]], decided: false };
  let decided = false;
  const kept: unknown[] = [];
  const answers = (): Record<string, unknown> => ({
    validate: decided ? [] : [{ path: "unique.store_launch.ca", message: "CA code: cases already share a value; decide in Publish" }],
    diff: { groups: [], fields: none, stages: none, tasks: none, rules: none, brief: none, blocks: [], theme: null, accent: null },
    decisions: [],
    "dropped-flows": { flows: [], targets: [], can_delete: false },
    moves: { moves: [], problems: [] },
    "unique-clashes": [{ ...found, decided }],
    overview,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      if (r.method === "PUT") {
        kept.push([new URL(r.url).pathname, await r.clone().json()]);
        decided = true;
      }
      return json(answers()[new URL(r.url).pathname.split("/").pop() ?? ""] ?? {});
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PublishDialog clientId={CLIENT} clientName="Shop" next={3} opened onClose={() => undefined} />
    </QueryClientProvider>,
  );
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  expect(await within(dialog).findByText("CA code: MX-0001, MX-0004")).toBeDefined();
  const publish = within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement;
  const keep = within(dialog).getByRole("checkbox", { name: "Keep these, and allow no more with the same CA code" });
  await waitFor(() => expect(within(dialog).queryByRole("list", { name: "Fix before publishing" })).toBeNull()); // asked for once
  expect(publish.disabled).toBe(true);
  await expectNoAxeViolations();
  await userEvent.setup().click(keep);
  await waitFor(() => expect(publish.disabled).toBe(false));
  expect(kept).toEqual([[`/owner/clients/${CLIENT}/draft/unique-clashes/store_launch.ca`, { groups: found.groups }]]);
});

const openCases = (n: number) => Array.from({ length: n }, (_, i) => ({ instance_id: `p${i}`, code: `OLD-${i + 1}`, release_version: 1, leftover: false, closing: false, half_deleted: false }));

/** The dialog over a client whose draft drops the flow `old`, which has `n` open cases until they are settled.
 * `cleanUp`: they close with clean-up steps, so they stay open, and a problem of the draft, until it is `over`. */
function dropping(n: number, canDelete: boolean, answer: (body: { instances: string[] }) => unknown, first = {}, cleanUp?: { over: boolean }) {
  let left = openCases(n).map((c, i) => (i === 0 ? { ...c, ...first } : c));
  const posted: { action: string; instances: string[] }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const last = new URL(r.url).pathname.split("/").pop() ?? "";
      if (r.method === "POST") {
        const body = (await r.clone().json()) as { action: string; instances: string[] };
        posted.push(body);
        const done = answer(body) as { failed: { code: string }[] };
        left = left.filter((c) => !body.instances.includes(c.instance_id) || done.failed.some((f) => f.code === c.code));
        return json(done);
      }
      if (cleanUp?.over) left = [];
      const targets = [{ flow: "launch", name: "Launch", stages: [{ key: "legal", name: "Legal" }] }];
      const answers: Record<string, unknown> = {
        validate: cleanUp && left.length ? [{ path: "flows", message: "Old launch still has open cases" }] : [],
        diff: { groups: [], fields: none, stages: none, tasks: none, rules: none, brief: none, blocks: [], theme: null, accent: null },
        decisions: [],
        "unique-clashes": [],
        moves: { moves: [], problems: [] },
        overview,
        checks: { checks: [], settings: [] },
        "dropped-flows": { flows: left.length ? [{ flow: "old", name: "Old launch", cases: left }] : [], targets, can_delete: canDelete },
      };
      return json(answers[last] ?? {});
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PublishDialog clientId={CLIENT} clientName="Shop" next={3} opened onClose={() => undefined} />
    </QueryClientProvider>,
  );
  return posted;
}
const doneAll = (body: { instances: string[] }) => ({ done: body.instances, failed: [] });
const publishButton = () => screen.getByRole("button", { name: "Publish" }) as HTMLButtonElement;

test("issue 526: in rehearsal the open cases of a dropped flow can be deleted, 20 at a time, and Publish goes on", async () => {
  const posted = dropping(34, true, doneAll);
  const user = userEvent.setup();
  const panel = await screen.findByRole("group", { name: "Flows this draft drops" });
  expect(await within(panel).findByText("Old launch: 34 sites open")).toBeDefined();
  expect(within(panel).getByText("and 24 more")).toBeDefined();
  expect(publishButton().disabled).toBe(true);
  await user.click(within(panel).getByRole("radio", { name: "Delete them" }));
  await expectNoAxeViolations();
  await user.click(within(panel).getByRole("button", { name: "Delete 34 sites" }));
  await waitFor(() => expect(screen.queryByRole("group", { name: "Flows this draft drops" })).toBeNull());
  expect(posted.map((p) => [p.action, p.instances.length])).toEqual([["delete", 20], ["delete", 14]]);
  await waitFor(() => expect(publishButton().disabled).toBe(false));
});

test("issue 526: a live client's cases can only be closed or moved; one that fails stays listed with its reason", async () => {
  const posted = dropping(2, false, (body) => ({ done: body.instances.slice(1), failed: [{ code: "OLD-1", reason: "Site name is already used by MX-0001" }] }));
  const user = userEvent.setup();
  const panel = await screen.findByRole("group", { name: "Flows this draft drops" });
  expect(within(panel).queryByRole("radio", { name: "Delete them" })).toBeNull();
  await user.click(within(panel).getByRole("radio", { name: "Move them to another flow" }));
  const move = () => within(panel).getByRole("button", { name: /^Move \d/ }) as HTMLButtonElement;
  await user.type(within(panel).getByLabelText(/Reason/), "One process now");
  expect(move().disabled).toBe(true); // to which stage?
  await user.click(within(panel).getByRole("combobox", { name: "Flow" }));
  await user.click(await screen.findByRole("option", { name: "Launch" }));
  await user.click(within(panel).getByRole("combobox", { name: "Stage" }));
  await user.click(await screen.findByRole("option", { name: "Legal" }));
  await user.click(move());
  expect(await within(panel).findByText("OLD-1: Site name is already used by MX-0001")).toBeDefined();
  expect(posted).toEqual([{ action: "move", instances: ["p0", "p1"], skip_cleanup: false, reason: "One process now", to_flow: "launch", to_stage: "legal" }]);
  expect(await within(panel).findByText("Old launch: 1 site open")).toBeDefined();
  expect(publishButton().disabled).toBe(true);
});

const check = { rule: "paths_proved", title: "Paths not proved", phase: 7, phase_name: "Proof", stops: true, passable: true, problems: ["path a isn't simulated"], seen: "s", passed: [] };

test("issue 539: a check that stops Publish blocks it and offers Pass; one that can't be passed has no Pass here", async () => {
  const posted = publishing(overview, [check, { ...check, rule: "page_name", title: "Pages use names that don't exist", passable: false }]);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  expect(await within(dialog).findByText("path a isn't simulated")).toBeDefined();
  expect(within(dialog).getAllByRole("button", { name: /^Pass:/ })).toHaveLength(1);
  expect(within(dialog).queryByText("Pages use names that don't exist")).toBeNull(); // "Fix these first" has the draft's errors
  expect((within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement).disabled).toBe(true);
  expect(posted).toEqual([]);
});

test("issue 539 with 531: an engine that can't check asks for its reason before the first try", async () => {
  const out = { ...check, rule: "sandbox_engine", title: "The engine check can't run", passable: false, problems: ["The sandbox engine isn't answering"] };
  const posted = publishing(overview, [out]);
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  expect(await within(dialog).findByText("The sandbox engine isn't answering")).toBeDefined();
  const user = userEvent.setup();
  await user.type(within(dialog).getByRole("textbox", { name: "Why publish without the engine check?" }), "Launch is today");
  await user.click(within(dialog).getByRole("button", { name: "Publish" }));
  await waitFor(() => expect(posted).toEqual([{ move_running: true, without_sandbox: "Launch is today" }]));
});

test("issue 526: Publish opens by itself once the clean-up steps of the closed cases are over", async () => {
  const cleanUp = { over: false };
  dropping(1, false, doneAll, { closing: true }, cleanUp);
  const panel = await screen.findByRole("group", { name: "Flows this draft drops" });
  expect(await within(panel).findByText(/clean-up steps running/)).toBeDefined();
  expect(publishButton().disabled).toBe(true);
  cleanUp.over = true;
  await waitFor(() => expect(screen.queryByRole("group", { name: "Flows this draft drops" })).toBeNull(), { timeout: 8000 });
  await waitFor(() => expect(publishButton().disabled).toBe(false));
}, 15000);

test("issue 526: a case whose delete stopped half-way stays listed, and only Delete takes it", async () => {
  const posted = dropping(2, true, doneAll, { half_deleted: true });
  const user = userEvent.setup();
  const panel = await screen.findByRole("group", { name: "Flows this draft drops" });
  expect(within(panel).getAllByText(/its delete stopped half-way/)).toHaveLength(1);
  await user.type(within(panel).getByLabelText(/Reason/), "Old process");
  await user.click(within(panel).getByRole("button", { name: "Close 1 site" }));
  await waitFor(() => expect(posted[0]?.instances).toEqual(["p1"]));
  await user.click(within(panel).getByRole("radio", { name: "Delete them" }));
  await user.click(await within(panel).findByRole("button", { name: "Delete 1 site" }));
  await waitFor(() => expect(publishButton().disabled).toBe(false));
  expect(posted.map((p) => [p.action, p.instances])).toEqual([["close", ["p1"]], ["delete", ["p0"]]]);
});
