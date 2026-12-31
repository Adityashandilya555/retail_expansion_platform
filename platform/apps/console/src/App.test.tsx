import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { PRESET_DESCRIPTIONS } from "@zm/ui";
import { expectNoAxeViolations } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { api as ownerApi, currentOwner, forget, refresh, signedIn, signIn, signOut, tabStopped } from "./session";

type ClientDetail = components["schemas"]["ClientDetail"];
type StepOut = components["schemas"]["StepOut"];
type Handler = (r: Request) => Response | Promise<Response>;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, errors: { path: string; message: string }[] | null = null) =>
  json({ type: "about:blank", title: "x", status, detail: "x", request_id: "r", errors }, status);
const OWNER = { id: "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c", email: "adi@zm.demo", name: "Adi" };
/** An access token as the API shapes it: the tab reads whose it is (#688). */
const tokenOf = (sub: string) => ({ access_token: `e30.${btoa(JSON.stringify({ sub, kind: "owner" }))}.sig`, token_type: "bearer", expires_in: 900 });
const TOKEN = tokenOf(OWNER.id);

function api(routes: Record<string, Handler>): string[] {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      calls.push(key);
      return routes[key]?.(request) ?? problem(404);
    }),
  );
  return calls;
}

const NO_CHANGES = { added: [], removed: [], changed: [] };
const NO_DIFF = { groups: [], stages: NO_CHANGES, tasks: NO_CHANGES, fields: NO_CHANGES, rules: NO_CHANGES, brief: NO_CHANGES, blocks: [], theme: null, accent: null };

/** An owner signed in with the refresh cookie, a quartz draft for the client (valid, unchanged vs
 * live), plus `routes`. */
const signedInApi = (routes: Record<string, Handler>) =>
  api({
    "POST /owner/auth/refresh": () => json(TOKEN),
    "GET /owner/me": () => json(OWNER),
    // what the client calls its cases (zm_schema.locale.case_nouns), from the dashboard's overview
    "GET /owner/clients/overview": () =>
      json([{ id: ID, slug: "matrix-retail", status: "ready", users: null, cases_in_progress: null, needs_attention: null, last_release: null, case_nouns: { one: "site", many: "sites" }, health: null }]),
    [`GET /owner/clients/${ID}/draft`]: () => json(draft({ theme: "quartz" })),
    [`GET /owner/clients/${ID}/draft/diff`]: () => json(NO_DIFF),
    [`GET /owner/clients/${ID}/draft/validate`]: () => json([]),
    [`GET /owner/clients/${ID}/draft/decisions`]: () => json([]),
    [`GET /owner/clients/${ID}/draft/unique-clashes`]: () => json([]),
    [`GET /owner/clients/${ID}/draft/dropped-flows`]: () => json({ flows: [], targets: [], can_delete: false }),
    [`GET /owner/clients/${ID}/draft/moves`]: () => json({ moves: [], problems: [] }),
    [`GET /owner/clients/${ID}/checks`]: () => json({ checks: [], settings: [] }),
    [`GET /owner/clients/${ID}/migration`]: () => json({ to_version: null, releases: [] }),
    [`GET /owner/clients/${ID}/migration/moves`]: () => json([]),
    [`GET /owner/clients/${ID}/release-change`]: () => json({ to_version: null, older: [], change: null, moves: [] }),
    [`GET /owner/clients/${ID}/events`]: () => json([]),
    [`GET /owner/clients/${ID}/mail`]: () => json({ missing: [], unsent: [] }),
    [`GET /owner/clients/${ID}/events/deliveries`]: () => json([]),
    ...routes,
  });

const renderAt = (path: string) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <ConsoleApp />
    </MemoryRouter>,
  );

afterEach(() => {
  forget();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// --- fixtures ---------------------------------------------------------------------------------

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const AT = "2026-10-22T08:00:00Z";
const STEPS = [
  "supabase_project",
  "vault_migrations",
  "data_api_off",
  "bucket",
  "registry",
  "operaton_service",
  "operaton_health",
  "seed_draft",
];
// no default among them (templates not synced, #439): the picker has its placeholder and asks for a pick
const TEMPLATES = [
  { key: "matrix-retail", name: "Retail store launch (example)" },
  { key: "shop_v2", name: "Shop v2", origin: "client" },
];

/** Step i's status by index; the rest pending. */
function steps(statuses: Partial<Record<number, StepOut["status"]>> = {}, error: string | null = null): StepOut[] {
  return STEPS.map((step, i) => {
    const status = statuses[i] ?? "pending";
    return { step, seq: i + 1, status, attempts: status === "failed" ? 5 : 0, last_error: status === "failed" || status === "needs_human" ? error : null, updated_at: AT };
  });
}
const allDone = Object.fromEntries(STEPS.map((_, i) => [i, "done" as const]));

function detail(over: Partial<ClientDetail> = {}): ClientDetail {
  return {
    id: ID,
    slug: "matrix-retail",
    name: "Matrix Retail",
    workspace_code: "MATRIX-RETAIL-7Q2K",
    stage: "live",
    template_key: "matrix-retail",
    status: "provisioning",
    created_at: AT,
    last_release: null,
    steps: steps(),
    releases: [],
    ...over,
  };
}

/** The client's draft with `apps` (the rest of workflow.json doesn't matter here). */
const draft = (apps: object) => ({ workflow: { schema_version: 1, apps }, template_key: "matrix-retail", base_version: null, updated_at: AT, updated_by: null });

// --- sign-in (#22) ----------------------------------------------------------------------------

test("an owner signs in with the keyboard only and lands on the clients list", async () => {
  const calls = api({
    "POST /owner/auth/refresh": () => problem(401),
    "POST /owner/auth/login": () => json(TOKEN),
    "GET /owner/me": (r) => (r.headers.get("authorization") === `Bearer ${TOKEN.access_token}` ? json(OWNER) : problem(401)),
    "GET /owner/clients": () => json([]),
    "GET /owner/client-proposals": () => json([]),
  });
  renderAt("/");
  expect(await screen.findByRole("heading", { level: 1, name: "Owner console" })).toBeDefined();
  const user = userEvent.setup();
  expect(document.activeElement).toBe(screen.getByLabelText(/Email/));
  await user.keyboard("adi@zm.demo");
  await user.tab();
  await user.keyboard("long-password{Enter}");
  expect(await screen.findByRole("heading", { name: "Clients" })).toBeDefined();
  expect(await screen.findByText("No clients yet")).toBeDefined();
  // the proposals' part of the page loads by itself, so it asks last
  const asked = ["POST /owner/auth/refresh", "POST /owner/auth/login", "GET /owner/me", "GET /owner/clients", "GET /owner/change-requests", "GET /owner/client-proposals"];
  await waitFor(() => expect(calls).toEqual(asked));
});

test("a wrong password shows a generic error", async () => {
  api({ "POST /owner/auth/login": () => problem(401) });
  renderAt("/login");
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/Email/), "adi@zm.demo");
  await user.type(screen.getByLabelText(/Password/), "nope{Enter}");
  expect(await screen.findByText("Wrong email or password.")).toBeDefined();
});

test.each([
  [429, "Too many attempts. Wait a few minutes and try again."],
  [503, "Z-Matrix is busy. Try again in a moment."],
])("a limited sign-in says to wait (%i)", async (status, said) => {
  api({
    "POST /owner/auth/login": () => problem(status),
  });
  renderAt("/login");
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/Email/), "someone@zm.demo");
  await user.type(screen.getByLabelText(/Password/), "right{Enter}");
  expect(await screen.findByText(said)).toBeDefined();
});

test("a refresh cookie signs the owner in silently", async () => {
  signedInApi({ "GET /owner/clients": () => json([]) });
  renderAt("/");
  expect(await screen.findByRole("button", { name: "Account: Adi" })).toBeDefined();
});

test("without a session the console goes to sign-in", async () => {
  api({ "POST /owner/auth/refresh": () => problem(401) });
  renderAt("/clients/new");
  expect(await screen.findByRole("heading", { level: 1, name: "Owner console" })).toBeDefined();
});

test("a refresh that lands after sign-out doesn't sign the owner back in (Codex, #108)", async () => {
  let land: (r: Response) => void = () => {};
  api({
    "POST /owner/auth/refresh": () => new Promise<Response>((resolve) => (land = resolve)),
    "POST /owner/auth/logout": () => new Response(null, { status: 204 }),
  });
  const late = refresh();
  await signOut();
  land(json(TOKEN));
  expect(await late).toBe(false);
  expect(signedIn()).toBe(false);
});

test("a stale token gets one refresh before the owner is sent to sign-in", async () => {
  let fresh = TOKEN.access_token;
  api({
    "POST /owner/auth/refresh": () => json({ ...TOKEN, access_token: fresh }),
    "GET /owner/me": (r) => (r.headers.get("authorization") === `Bearer ${fresh}` ? json(OWNER) : problem(401)),
  });
  expect(await currentOwner()).toEqual(OWNER);
  fresh = `${TOKEN.access_token}2`; // the first expired, and its timed refresh never landed
  expect(await currentOwner()).toEqual(OWNER);
});

// --- someone else signs in on this browser (#688) ---

test.each([
  ["another owner", tokenOf("6f0c1b9e-5d2a-4c1e-9a7b-000000000002")],
  ["a token that can't be read", { ...TOKEN, access_token: "o2" }],
])("a renewal that answers %s stops the tab", async (_, other) => {
  let answer = TOKEN;
  const calls = signedInApi({ "POST /owner/auth/refresh": () => json(answer), "GET /owner/clients": () => json([]) });
  renderAt("/");
  await screen.findByRole("button", { name: "Account: Adi" });
  await waitFor(() => expect(calls).toContain("GET /owner/change-requests"));

  const cleared = vi.spyOn(QueryClient.prototype, "clear");
  answer = other;
  const before = calls.length;
  await act(async () => expect(await Promise.all([refresh(), refresh()])).toEqual([false, false]));

  expect(screen.getByRole("heading", { level: 1, name: "Someone else signed in" })).toBeDefined();
  expect((cleared.mock.contexts[0] as QueryClient).getQueryCache().getAll()).toEqual([]); // nor the queries it had cached
  cleared.mockRestore();
  expect(screen.getByRole("link", { name: "Open the console" }).getAttribute("href")).toBe("/");
  expect(screen.queryByRole("button", { name: "Account: Adi" })).toBeNull();
  await expectNoAxeViolations();

  expect(signedIn()).toBe(false);
  await expect(ownerApi.GET("/owner/clients")).rejects.toThrow();
  expect(await currentOwner().catch(() => null)).toBeNull();
  expect(calls.slice(before)).toEqual(["POST /owner/auth/refresh"]);
});

test.each([
  ["the other owner", () => json(TOKEN)],
  ["a refusal", () => problem(401)],
])("a sign-in isn't undone by an older renewal that answers %s late", async (_, late) => {
  const mine = tokenOf("6f0c1b9e-5d2a-4c1e-9a7b-000000000002");
  let land: (r: Response) => void = () => {};
  api({
    "POST /owner/auth/refresh": () => new Promise<Response>((resolve) => (land = resolve)),
    "POST /owner/auth/login": () => json(mine),
  });
  const older = refresh();
  await waitFor(() => expect(fetch).toHaveBeenCalled());
  expect(await signIn("other@zm.demo", "s3cret")).toBeNull();
  land(late());
  expect(await older).toBe(false);
  expect(tabStopped()).toBe(false);
  expect(signedIn()).toBe(true);
});

test("a renewal that answers the same owner carries on", async () => {
  signedInApi({ "GET /owner/clients": () => json([]) });
  renderAt("/");
  await screen.findByRole("button", { name: "Account: Adi" });
  await act(async () => expect(await refresh()).toBe(true));
  expect(screen.getByRole("button", { name: "Account: Adi" })).toBeDefined();
});

test("a renewal refused before the other owner signs in doesn't let the tab become them; a sign-in here does", async () => {
  const other = tokenOf("6f0c1b9e-5d2a-4c1e-9a7b-000000000002");
  let answer: () => Response = () => json(TOKEN);
  api({ "POST /owner/auth/refresh": () => answer(), "POST /owner/auth/login": () => json(other) });
  expect(await refresh()).toBe(true);
  answer = () => problem(401); // signed out on the other tab
  expect(await refresh()).toBe(false);
  answer = () => json(other);
  expect(await refresh()).toBe(false);
  expect(signedIn()).toBe(false);
  expect(await signIn("other@zm.demo", "s3cret")).toBeNull();
  expect(await refresh()).toBe(true);
});

// --- clients (#29) ----------------------------------------------------------------------------

test("the clients list shows name, workspace code, status and last release; a row opens the client", async () => {
  signedInApi({
    "GET /owner/clients": () =>
      json([
        { ...detail({ status: "ready", last_release: 2 }), steps: undefined, releases: undefined },
        { ...detail({ id: "b", name: "QSR", workspace_code: "QSR-AB12", status: "failed" }), steps: undefined, releases: undefined },
      ]),
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready" })),
  });
  renderAt("/");
  const table = await screen.findByRole("table", { name: "Clients" });
  await within(table).findByText("Matrix Retail");
  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows.map((r) => [...r.querySelectorAll("td")].map((td) => td.textContent))).toEqual([
    ["Matrix Retail", "MATRIX-RETAIL-7Q2K", "Ready", "v2"],
    ["QSR", "QSR-AB12", "Failed", "—"],
  ]);
  await userEvent.setup().click(within(table).getByText("Matrix Retail"));
  expect(await screen.findByRole("heading", { name: "Matrix Retail" })).toBeDefined();
});

test("creating Matrix Retail queues its provisioning, and the page follows it until ready", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let sent: unknown;
  let polls = 0;
  const calls = signedInApi({
    "GET /owner/clients": () => json([]),
    "GET /owner/templates": () => json(TEMPLATES),
    "POST /owner/clients": async (r) => {
      sent = await r.json();
      return json(detail(), 201);
    },
    [`GET /owner/clients/${ID}`]: () =>
      json(++polls < 2 ? detail({ steps: steps({ 0: "done", 1: "running" }) }) : detail({ status: "ready", steps: steps(allDone) })),
  });
  renderAt("/");
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  await user.click(await screen.findByRole("button", { name: "New client" }));
  await user.type(await screen.findByLabelText(/^Name/), "Matrix Retail");
  expect(screen.getByLabelText<HTMLInputElement>(/^Slug/).value).toBe("matrix-retail");
  const code = screen.getByLabelText<HTMLInputElement>(/^Workspace code/).value;
  expect(code).toMatch(/^MATRIX-RETAIL-[A-Z0-9]{4}$/);
  await user.selectOptions(await screen.findByLabelText(/^Template/), "matrix-retail");
  await user.click(screen.getByRole("button", { name: "Create client" }));

  expect(await screen.findByRole("heading", { name: "Matrix Retail" })).toBeDefined();
  expect(sent).toEqual({ name: "Matrix Retail", slug: "matrix-retail", workspace_code: code, template_key: "matrix-retail" });
  expect(screen.getByText("MATRIX-RETAIL-7Q2K")).toBeDefined();
  const provisioning = await screen.findByRole("table", { name: "Provisioning" });
  await waitFor(() => expect(within(provisioning).getByText("Running")).toBeDefined());
  expect(screen.queryByRole("button", { name: /Publish/ })).toBeNull();
  expect(screen.queryByRole("button", { name: "Invite client admin" })).toBeNull(); // no vault yet

  await act(() => vi.advanceTimersByTimeAsync(5000)); // the page polls every 5 s
  expect(await screen.findByRole("button", { name: "Publish draft as v1" })).toBeDefined();
  expect(screen.getByRole("button", { name: "Invite client admin" })).toBeDefined();
  expect(within(screen.getByRole("table", { name: "Provisioning" })).getAllByText("Done")).toHaveLength(STEPS.length);
  const polled = calls.filter((c) => c === `GET /owner/clients/${ID}`).length;
  expect(polled).toBeGreaterThanOrEqual(2);
  await act(() => vi.advanceTimersByTimeAsync(15000)); // ready: no more polling
  expect(calls.filter((c) => c === `GET /owner/clients/${ID}`)).toHaveLength(polled);
});

test("a failed poll keeps the last status on screen and says so", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let up = true;
  signedInApi({ [`GET /owner/clients/${ID}`]: () => (up ? json(detail({ steps: steps({ 0: "running" }) })) : problem(502)) });
  renderAt(`/clients/${ID}`);
  await within(await screen.findByRole("table", { name: "Provisioning" })).findByText("Running");
  up = false;
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(await screen.findByText("Couldn't refresh this client")).toBeDefined();
  expect(within(screen.getByRole("table", { name: "Provisioning" })).getByText("Running")).toBeDefined();
  up = true;
  await act(() => vi.advanceTimersByTimeAsync(5000));
  await waitFor(() => expect(screen.queryByText("Couldn't refresh this client")).toBeNull());
});

test("the form checks its fields before sending, and a taken workspace code shows on that field", async () => {
  const calls = signedInApi({
    "GET /owner/templates": () => json(TEMPLATES),
    "POST /owner/clients": () => problem(409, [{ path: "/workspace_code", message: "This workspace code is already taken" }]),
  });
  renderAt("/clients/new");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Create client" }));
  expect(screen.getByText("Enter the client's name")).toBeDefined();
  expect(screen.getByText("Choose a template")).toBeDefined();

  await user.type(screen.getByLabelText(/^Name/), "Matrix Retail");
  const slug = screen.getByLabelText(/^Slug/);
  await user.clear(slug);
  await user.type(slug, "Matrix Retail");
  const code = screen.getByLabelText(/^Workspace code/);
  await user.clear(code);
  await user.type(code, "MX");
  await user.selectOptions(await screen.findByLabelText(/^Template/), "matrix-retail");
  await user.click(screen.getByRole("button", { name: "Create client" }));
  expect(screen.getByText("Use lowercase letters, digits and hyphens (1–40, not at the ends)")).toBeDefined();
  expect(screen.getByText("Use 3–64 letters, digits and hyphens")).toBeDefined();
  expect(calls).not.toContain("POST /owner/clients");

  await user.clear(slug);
  await user.type(slug, "matrix-retail");
  await user.clear(code);
  await user.type(code, "MATRIX");
  await user.click(screen.getByRole("button", { name: "Create client" }));
  expect(await screen.findByText("This workspace code is already taken")).toBeDefined();
  expect(code.getAttribute("aria-invalid")).toBe("true");
  expect(slug.getAttribute("aria-invalid")).not.toBe("true");
  expect(calls.filter((c) => c === "POST /owner/clients")).toHaveLength(1);
});

test("#439: the picker starts on the default, Blank, and sends it untouched; no placeholder to pick", async () => {
  let sent: unknown;
  signedInApi({
    "GET /owner/templates": () =>
      json([
        { key: "blank", name: "Blank: one flow, one stage, one task", origin: "disk", default: true },
        { key: "matrix-retail", name: "Retail store launch (example)", origin: "disk", default: false },
      ]),
    "POST /owner/clients": async (r) => {
      sent = await r.json();
      return json(detail(), 201);
    },
    [`GET /owner/clients/${ID}`]: () => json(detail()),
  });
  renderAt("/clients/new");
  const user = userEvent.setup();
  const picker = await screen.findByLabelText<HTMLSelectElement>(/^Template/);
  await waitFor(() => expect(picker.value).toBe("blank"));
  expect(within(picker).queryByRole("option", { name: "Select a template…" })).toBeNull();
  expect(within(picker).getAllByRole("option").map((o) => o.textContent)).toEqual(["Blank: one flow, one stage, one task", "Retail store launch (example)"]);
  await user.type(screen.getByLabelText(/^Name/), "Acme Works");
  await user.click(screen.getByRole("button", { name: "Create client" }));
  await waitFor(() => expect(sent).toMatchObject({ name: "Acme Works", template_key: "blank" }));
});

test("templates that fail to load say so on the field, not 'Choose a template'", async () => {
  signedInApi({ "GET /owner/templates": () => problem(502) });
  renderAt("/clients/new");
  const failed = "Couldn't load the templates. Reload the page to try again.";
  expect(await screen.findByText(failed)).toBeDefined();
  await userEvent.setup().click(screen.getByRole("button", { name: "Create client" }));
  expect(screen.getByText(failed)).toBeDefined();
  expect(screen.queryByText("Choose a template")).toBeNull();
});

test("a failed step shows its error, and Retry re-queues only that step", async () => {
  let state = detail({ status: "failed", steps: steps({ 0: "done", 1: "done", 2: "failed" }, "PATCH postgrest: 500") });
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(state),
    [`POST /owner/clients/${ID}/provisioning/retry`]: () => {
      state = detail({ steps: steps({ 0: "done", 1: "done" }) });
      return json(state);
    },
  });
  renderAt(`/clients/${ID}`);
  const table = await screen.findByRole("table", { name: "Provisioning" });
  expect(within(table).getByText("PATCH postgrest: 500")).toBeDefined();
  expect(within(table).getByText("Failed")).toBeDefined();

  await userEvent.setup().click(screen.getByRole("button", { name: "Retry failed step" }));
  await waitFor(() => expect(within(screen.getByRole("table", { name: "Provisioning" })).queryByText("Failed")).toBeNull());
  expect(calls.filter((c) => c.startsWith("POST /owner/clients"))).toEqual([`POST /owner/clients/${ID}/provisioning/retry`]);
  expect(screen.queryByRole("button", { name: "Retry failed step" })).toBeNull();
});

test("a step waiting for a person shows the exact click path", async () => {
  const path = "Dashboard → zm-matrix-retail → Integrations → Data API → off";
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ steps: steps({ 0: "done", 1: "done", 2: "needs_human" }, path) })),
  });
  renderAt(`/clients/${ID}`);
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("data_api_off needs a person");
  expect(alert.textContent).toContain(path);
  expect(screen.getByRole("button", { name: "Retry failed step" })).toBeDefined(); // re-probes after the click
});

test("the form and the client page pass axe", async () => {
  signedInApi({
    "GET /owner/templates": () => json(TEMPLATES),
    [`GET /owner/clients/${ID}`]: () =>
      json(detail({ status: "ready", steps: steps({ ...allDone, 2: "needs_human" }, "Dashboard → Data API → off") })),
  });
  const { unmount } = renderAt("/clients/new");
  await screen.findByRole("option", { name: "Retail store launch (example)" });
  await expectNoAxeViolations();
  unmount();
  renderAt(`/clients/${ID}`);
  await screen.findByRole("table", { name: "Releases" });
  await screen.findByRole("radiogroup", { name: "Theme preset" }); // the Look panel too
  await expectNoAxeViolations();
});

test("when ready, Publish v1 asks first, then v1 appears in the releases list", async () => {
  let state = detail({ status: "ready", steps: steps(allDone) });
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(state),
    [`POST /owner/clients/${ID}/publish`]: () => {
      const release = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id };
      state = { ...state, last_release: 1, releases: [release] };
      return json({ version: 1, deployment_id: "dep-1", created: true, sha256: "x" });
    },
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  expect(await screen.findByText("Nothing published yet")).toBeDefined();
  await user.click(await screen.findByRole("button", { name: "Publish draft as v1" }));

  const dialog = await screen.findByRole("dialog", { name: "Publish v1?" });
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(calls).not.toContain(`POST /owner/clients/${ID}/publish`);

  await user.click(screen.getByRole("button", { name: "Publish draft as v1" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Publish v1?" })).getByRole("button", { name: "Publish" }));
  const releases = await screen.findByRole("table", { name: "Releases" });
  await waitFor(() => expect(within(releases).getByText("v1")).toBeDefined());
  expect(within(releases).getByText("dep-1")).toBeDefined();
  expect(await screen.findByRole("button", { name: "Publish draft as v2" })).toBeDefined();
  expect(calls.filter((c) => c === `POST /owner/clients/${ID}/publish`)).toHaveLength(1);
});

test("issue 531: a release published without the engine check says why in the releases list", async () => {
  const release = (version: number, why: string | null) =>
    ({ version, deployment_id: `dep-${version}`, published_at: AT, published_by: OWNER.id, engine_check_skipped: why });
  signedInApi({
    [`GET /owner/clients/${ID}`]: () =>
      json(detail({ status: "ready", steps: steps(allDone), last_release: 2, releases: [release(2, "Launch is today"), release(1, null)] })),
  });
  renderAt(`/clients/${ID}`);
  const releases = await screen.findByRole("table", { name: "Releases" });
  expect(within(releases).getByRole("columnheader", { name: "Engine check" })).toBeDefined();
  expect(within(releases).getAllByText(/^Not run/).map((e) => e.textContent)).toEqual(["Not run: Launch is today"]);
});

test("issue 539: a release a check was passed for keeps who passed it and why in the releases list", async () => {
  const passed = { step: "release" as const, rule: "paths_proved", title: "Paths not proved", summary: "1 path", problems: 1, reason: "Tried by hand", by_name: "Adi", passed_at: AT };
  const release = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id, checks_passed: [passed] };
  signedInApi({ [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 1, releases: [release] })) });
  renderAt(`/clients/${ID}`);
  const releases = await screen.findByRole("table", { name: "Releases" });
  expect(within(releases).getByRole("columnheader", { name: "Passed checks" })).toBeDefined();
  expect(within(releases).getByText("Paths not proved (at Release to client): Tried by hand (Adi)")).toBeDefined();
});

test("publishing an unchanged draft says so, not as an error", async () => {
  const v1 = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id };
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 1, releases: [v1] })),
    [`POST /owner/clients/${ID}/publish`]: () => json({ version: 1, deployment_id: "dep-1", created: false, sha256: "x" }),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Publish draft as v2" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Publish v2?" })).getByRole("button", { name: "Publish" }));
  expect(await screen.findByText("v1 stays live.")).toBeDefined();
  expect(screen.getByText("No new release")).toBeDefined();
  expect(screen.queryByText("Couldn't continue")).toBeNull();
});

test("a publish that leaves a used role unheld shows the warnings, and still succeeds (#230)", async () => {
  const v1 = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id };
  const warning = 'Nobody holds the role "CFO" (cfo), used by task a; its steps reach no one until a client admin assigns it on People';
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 1, releases: [v1] })),
    [`POST /owner/clients/${ID}/publish`]: () => json({ version: 3, deployment_id: "dep-3", created: true, sha256: "y", warnings: [warning] }),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Publish draft as v2" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Publish v2?" })).getByRole("button", { name: "Publish" }));
  const dialog = await screen.findByRole("dialog", { name: "Published v3" });
  expect(within(dialog).getByText(warning)).toBeDefined();
  await user.click(within(dialog).getByRole("button", { name: "Done" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Published v3" })).toBeNull());
});

test("an unchanged publish with role warnings says nothing was published (#230)", async () => {
  const v1 = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id };
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 1, releases: [v1] })),
    [`POST /owner/clients/${ID}/publish`]: () => json({ version: 1, deployment_id: "dep-1", created: false, sha256: "x", warnings: ["Nobody holds the role"] }),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Publish draft as v2" }));
  await user.click(within(await screen.findByRole("dialog", { name: "Publish v2?" })).getByRole("button", { name: "Publish" }));
  const dialog = await screen.findByRole("dialog", { name: "No new release" });
  expect(within(dialog).getByText("Nobody holds the role")).toBeDefined();
  expect(screen.queryByText(/Published v/)).toBeNull();
});

test("when the engine refuses the release, the dialog lists each of its messages (#213)", async () => {
  const message = "Exclusive Gateway 'ma_note_gw' has only one outgoing sequence flow ('f3').";
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone) })),
    [`POST /owner/clients/${ID}/publish`]: () =>
      json(
        {
          type: "about:blank",
          title: "Bad Request",
          status: 400,
          detail: "The process engine refused the release",
          request_id: "r",
          errors: null,
          code: null,
          engine: [{ resource: "zm_pilot__store_launch__legal.bpmn", message, elements: ["ma_note_gw"] }],
        },
        400,
      ),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Publish draft as v1" }));
  const dialog = await screen.findByRole("dialog", { name: "Publish v1?" });
  await user.click(within(dialog).getByRole("button", { name: "Publish" }));
  const list = await within(dialog).findByRole("list", { name: "Engine messages" });
  expect(list.textContent).toBe(`zm_pilot__store_launch__legal.bpmn (ma_note_gw): ${message}`);
  expect(within(dialog).getByText("The process engine refused the release")).toBeDefined();
});

// --- the Publish dialog (#43) ---------------------------------------------------------------

const v1 = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id };
const live = () => json(detail({ status: "ready", steps: steps(allDone), last_release: 1, releases: [v1] }));

async function openPublish(version = 2) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `Publish draft as v${version}` }));
  return { user, dialog: await screen.findByRole("dialog", { name: `Publish v${version}?` }) };
}

test("the Publish dialog says what changes against the live release, and offers to move running sites", async () => {
  signedInApi({
    [`GET /owner/clients/${ID}`]: live,
    [`GET /owner/clients/${ID}/draft/diff`]: () =>
      json({
        ...NO_DIFF,
        // issue 538: every change in the API's words, by group
        groups: [
          { key: "people", title: "People and access", lines: ["Role “COO”: department BD → Legal", "Flow “Sites”: withdraw: allowed to Legal L2 → the COO role"] },
          { key: "forms", title: "Forms", lines: ["Field added: Store size"] },
        ],
        fields: { added: ["store_size"], removed: [], changed: [] },
      }),
  });
  renderAt(`/clients/${ID}`);
  const { dialog } = await openPublish();

  const changes = await within(dialog).findByRole("group", { name: "Changes since v1" });
  const lines = (title: string) =>
    within(within(changes).getByRole("list", { name: title }))
      .getAllByRole("listitem")
      .map((li) => li.textContent);
  expect(lines("People and access")).toEqual(["Role “COO”: department BD → Legal", "Flow “Sites”: withdraw: allowed to Legal L2 → the COO role"]);
  expect(lines("Forms")).toEqual(["Field added: Store size"]);
  expect(within(changes).queryByRole("list", { name: "Deadlines" })).toBeNull();
  expect(within(dialog).getByText(/^New sites start on v2\./)).toBeDefined();
  // issue 333: running sites follow the release unless the owner unchecks it
  expect(within(dialog).getByRole("checkbox", { name: "Move running sites to this release" })).toHaveProperty("checked", true);
  expect(within(dialog).getByRole("button", { name: "Publish" })).toHaveProperty("disabled", false);
  await expectNoAxeViolations();
});

test("an unchanged draft says so in the dialog", async () => {
  signedInApi({ [`GET /owner/clients/${ID}`]: live });
  renderAt(`/clients/${ID}`);
  const { dialog } = await openPublish();
  expect(await within(dialog).findByText("No changes since v1.")).toBeDefined();
});

test("a draft with problems lists them, and Publish waits until they are fixed", async () => {
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: live,
    [`GET /owner/clients/${ID}/draft/validate`]: () =>
      json([
        { path: "flows[0].stages[1].after[0]", message: "unknown stage 'fitout'" },
        { path: "fields.site_name.type", message: "a published field can't change type" },
      ]),
  });
  renderAt(`/clients/${ID}`);
  const { user, dialog } = await openPublish();

  const problems = await within(dialog).findByRole("list", { name: "Fix before publishing" });
  expect(within(problems).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "flows[0].stages[1].after[0]: unknown stage 'fitout'",
    "fields.site_name.type: a published field can't change type",
  ]);
  const publish = within(dialog).getByRole("button", { name: "Publish" });
  expect(publish).toHaveProperty("disabled", true);
  await user.click(publish);
  expect(calls).not.toContain(`POST /owner/clients/${ID}/publish`);
});

test("a reopened dialog waits for its new check, not the cached one", async () => {
  let held = false;
  let answer: (r: Response) => void = () => {};
  signedInApi({
    [`GET /owner/clients/${ID}`]: live,
    // the first check finds nothing; once held, a recheck waits until the test answers it
    [`GET /owner/clients/${ID}/draft/validate`]: () =>
      held ? new Promise<Response>((resolve) => (answer = resolve)) : json([]),
  });
  renderAt(`/clients/${ID}`);
  const first = await openPublish();
  await vi.waitFor(() => expect(within(first.dialog).getByRole("button", { name: "Publish" })).toHaveProperty("disabled", false));
  await first.user.click(within(first.dialog).getByRole("button", { name: "Cancel" }));
  held = true;
  const { dialog } = await openPublish();

  const publish = within(dialog).getByRole("button", { name: "Publish" });
  expect(publish).toHaveProperty("disabled", true);
  answer(json([{ path: "fields.site_name.type", message: "a published field can't change type" }]));
  expect(await within(dialog).findByRole("list", { name: "Fix before publishing" })).toBeDefined();
  expect(publish).toHaveProperty("disabled", true);
});

test("a failed publish shows the error in the dialog, which stays open; nothing is released", async () => {
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone) })),
    [`POST /owner/clients/${ID}/publish`]: () =>
      json({ type: "about:blank", title: "Bad Gateway", status: 502, detail: "The client's engine didn't answer.", request_id: "r", errors: null }, 502),
  });
  renderAt(`/clients/${ID}`);
  const { user, dialog } = await openPublish(1);
  await user.click(within(dialog).getByRole("button", { name: "Publish" }));

  const alert = await within(dialog).findByRole("alert");
  expect(alert.textContent).toContain("The client's engine didn't answer.");
  expect(screen.getByRole("dialog", { name: "Publish v1?" })).toBeDefined();
  expect(screen.getByText("Nothing published yet")).toBeDefined();
});

test("if the draft can't be checked, the dialog says so and leaves Publish to the server's check", async () => {
  signedInApi({
    [`GET /owner/clients/${ID}`]: live,
    [`GET /owner/clients/${ID}/draft/validate`]: () => problem(503),
  });
  renderAt(`/clients/${ID}`);
  const { dialog } = await openPublish();
  expect(await within(dialog).findByText(/Couldn't check the draft/)).toBeDefined();
  expect(within(dialog).getByRole("button", { name: "Publish" })).toHaveProperty("disabled", false);
});

// --- engine history size (S3-60) --------------------------------------------------------------

test("a ready client's page shows its engine history and warns at 70% of its disk", async () => {
  const GB = 1024 ** 3;
  const engine_history = {
    measured_at: AT,
    operaton_bytes: 1.3 * GB,
    history_bytes: 1.2 * GB,
    database_bytes: 6 * GB,
    growth_bytes_30d: 80 * 1024 ** 2,
    rows_30d: 4200,
    disk_bytes: 8 * GB,
    disk_used_bytes: 6 * GB,
    disk_share: 0.75,
    disk_warning: true,
    largest: [],
  };
  signedInApi({ [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), engine_history })) });
  renderAt(`/clients/${ID}`);
  expect(await screen.findByText("Engine history: 1.2 GB, +80 MB/month")).toBeDefined();
  expect(screen.getByText("Matrix Retail is at 75% of its disk")).toBeDefined();
});

// --- the client's look (#34) ------------------------------------------------------------------

const ready = () => json(detail({ status: "ready", steps: steps(allDone) }));
const presetGroup = () => within(screen.getByRole("radiogroup", { name: "Theme preset" }));
const checkedPreset = () => presetGroup().getAllByRole("radio", { checked: true }).map((r) => r.querySelector("p")?.textContent);
const pressedAccent = () => screen.getAllByRole("button", { pressed: true, name: /^Accent: / }).map((b) => b.getAttribute("aria-label"));
/** The live preview inside a preset's card (its light mini page): Mantine's own CSS variables for that preset. */
const preview = (label: string, variable: string) =>
  presetGroup().getByRole("radio", { name: new RegExp(`^${label}`) }).querySelector<HTMLElement>("[data-look-preview=light]")?.style.getPropertyValue(variable);

/** A ready client whose draft starts at `apps`; each `PATCH …/draft/theme` is applied and recorded in `sent`. */
function lookApi(start: object) {
  let apps = start;
  const sent: unknown[] = [];
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: ready,
    [`GET /owner/clients/${ID}/draft`]: () => json(draft(apps)),
    [`PATCH /owner/clients/${ID}/draft/theme`]: async (r) => {
      const body = (await r.json()) as object;
      sent.push(body);
      apps = { ...apps, ...body };
      return json(draft(apps));
    },
  });
  return { sent, calls };
}

test("the KPIs panel saves whose cases the client's KPIs count to the draft (S3-41)", async () => {
  let workflow: object = { schema_version: 1, apps: { theme: "quartz" } };
  const sent: unknown[] = [];
  signedInApi({
    [`GET /owner/clients/${ID}`]: ready,
    [`GET /owner/clients/${ID}/draft`]: () => json({ ...draft({}), workflow }),
    [`PATCH /owner/clients/${ID}/draft/kpi-scope`]: async (r) => {
      const body = (await r.json()) as { kpi_scope: string };
      sent.push(body);
      workflow = { ...workflow, ...body };
      return json({ ...draft({}), workflow });
    },
  });
  renderAt(`/clients/${ID}`);
  const group = within(await screen.findByRole("radiogroup", { name: "KPI scope" }));
  expect(group.getByRole("radio", { name: "Each person's own" })).toHaveProperty("checked", true); // absent: viewer
  await userEvent.setup().click(group.getByText("Switchable"));
  await waitFor(() => expect(group.getByRole("radio", { name: "Switchable" })).toHaveProperty("checked", true));
  expect(sent).toEqual([{ kpi_scope: "switchable" }]);
});

/** Opens the client page on fake timers (a preset is saved once the picker settles). */
async function openLook() {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  renderAt(`/clients/${ID}`);
  await screen.findByRole("radiogroup", { name: "Theme preset" });
  return userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
}
const settle = () => act(() => vi.advanceTimersByTimeAsync(1000));
/** The Look panel draws every look live (two mini pages each): slower than 5 s under a full parallel run. */
const LOOK_TIMEOUT = 20_000;

test("the Look panel saves the preset and default accent to the draft; nothing is live until publish", async () => {
  const { sent, calls } = lookApi({ theme: "quartz" });
  const user = await openLook();
  expect(screen.getByText(/once you publish/)).toBeDefined();
  expect(checkedPreset()).toEqual(["Quartz"]);
  expect(pressedAccent()).toEqual(["Accent: Slate"]); // quartz's own default
  // each card is drawn live in its preset's tokens, with that preset's default accent
  expect(preview("Quartz", "--mantine-heading-font-weight")).toBe("650");
  expect(preview("Warm", "--mantine-heading-font-weight")).toBe("600");
  expect(preview("Quartz", "--mantine-primary-color-filled")).toContain("slate");
  expect(preview("Warm", "--mantine-primary-color-filled")).toContain("copper");
  // dimmed text is under AA (3.3:1 light, 4.0:1 dark): the panel's words use the body colour
  for (const text of [/once you publish/, "Slate, the preset's default", ...Object.values(PRESET_DESCRIPTIONS)]) {
    expect(screen.getByText(text).getAttribute("style") ?? "").not.toContain("dimmed");
  }

  await user.click(presetGroup().getByRole("radio", { name: /^Warm/ }));
  await settle();
  await waitFor(() => expect(pressedAccent()).toEqual(["Accent: Copper"]));
  expect(checkedPreset()).toEqual(["Warm"]);

  await user.click(screen.getByRole("button", { name: "Accent: Plum" }));
  await waitFor(() => expect(pressedAccent()).toEqual(["Accent: Plum"]));
  expect(preview("Quartz", "--mantine-primary-color-filled")).toContain("plum"); // the client's accent on every card
  await user.click(screen.getByRole("button", { name: "Use the preset's default" }));
  await waitFor(() => expect(pressedAccent()).toEqual(["Accent: Copper"]));

  expect(sent).toEqual([{ theme: "warm" }, { accent: "plum" }, { accent: null }]);
  expect(calls).not.toContain(`POST /owner/clients/${ID}/publish`);
}, LOOK_TIMEOUT);

test("a new preset drops an accent that was only the old preset's default, and keeps a picked one", async () => {
  const { sent } = lookApi({ theme: "quartz", accent: "slate" }); // as the matrix-retail template seeds it
  const user = await openLook();
  await user.click(presetGroup().getByRole("radio", { name: /^Warm/ }));
  await settle();
  await waitFor(() => expect(pressedAccent()).toEqual(["Accent: Copper"])); // warm's own, not quartz's slate
  expect(sent).toEqual([{ theme: "warm", accent: null }]);

  await user.click(screen.getByRole("button", { name: "Accent: Plum" }));
  await waitFor(() => expect(pressedAccent()).toEqual(["Accent: Plum"]));
  await user.click(presetGroup().getByRole("radio", { name: /^Quartz/ }));
  await settle();
  await waitFor(() => expect(checkedPreset()).toEqual(["Quartz"]));
  expect(pressedAccent()).toEqual(["Accent: Plum"]);
  expect(sent.at(-1)).toEqual({ theme: "quartz" });
}, LOOK_TIMEOUT);

test("picking Quartz while Warm is still being saved ends on Quartz", async () => {
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  let apps: object = { theme: "quartz" };
  const sent: unknown[] = [];
  signedInApi({
    [`GET /owner/clients/${ID}`]: ready,
    [`GET /owner/clients/${ID}/draft`]: () => json(draft(apps)),
    [`PATCH /owner/clients/${ID}/draft/theme`]: async (r) => {
      const body = (await r.json()) as object;
      sent.push(body);
      if (sent.length === 1) await held; // Warm's save is slow to come back
      apps = { ...apps, ...body };
      return json(draft(apps));
    },
  });
  const user = await openLook();
  await user.click(presetGroup().getByRole("radio", { name: /^Warm/ }));
  await settle(); // Warm's PATCH is out, not answered
  await user.click(presetGroup().getByRole("radio", { name: /^Quartz/ }));
  await settle();
  release();
  await waitFor(() => expect(sent).toEqual([{ theme: "warm" }, { theme: "quartz" }]));
  await waitFor(() => expect(checkedPreset()).toEqual(["Quartz"]));
}, LOOK_TIMEOUT);

test("arrow keys through the preset cards save once, where they stop", async () => {
  const { sent } = lookApi({ theme: "quartz" });
  const user = await openLook();
  presetGroup().getByRole("radio", { name: /^Quartz/ }).focus();
  await user.keyboard("{ArrowRight}{ArrowLeft}{ArrowRight}"); // Warm, Quartz, Warm
  expect(checkedPreset()).toEqual(["Warm"]); // the cards follow the keys at once
  expect(sent).toEqual([]);
  await settle();
  await waitFor(() => expect(sent).toEqual([{ theme: "warm" }])); // one change-log row
  await user.keyboard("{ArrowRight}{ArrowLeft}"); // Espresso, then back to the saved Warm
  await settle();
  expect(checkedPreset()).toEqual(["Warm"]);
  expect(sent).toHaveLength(1); // nothing new to save
}, LOOK_TIMEOUT);

test("a look the API refuses stays unsaved and says why", async () => {
  const refused = { type: "about:blank", title: "x", status: 422, detail: "The change would make the draft invalid", request_id: "r", errors: [] };
  signedInApi({ [`GET /owner/clients/${ID}`]: ready, [`PATCH /owner/clients/${ID}/draft/theme`]: () => json(refused, 422) });
  const user = await openLook();
  await user.click(presetGroup().getByRole("radio", { name: /^Warm/ }));
  await settle();
  expect(await screen.findByText("The change would make the draft invalid")).toBeDefined();
  expect(checkedPreset()).toEqual(["Quartz"]);
}, LOOK_TIMEOUT);

// --- a rehearsal (#358) -----------------------------------------------------------------------

test("a rehearsal client shows its banner and a Rehearsal tab instead of the client admin invite", async () => {
  let password: string | null = null;
  let members: unknown[] = [];
  const legal1 = {
    id: "m1",
    email: "legal.l1@matrix-retail.rehearsal.test",
    name: "Legal L1",
    status: "active",
    is_client_admin: false,
    memberships: [{ department: "legal", level: 1, scope: "own" }],
    roles: [],
    rehearsal: true,
    created_at: AT,
  };
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", stage: "rehearsal", steps: steps(allDone) })),
    [`GET /owner/clients/${ID}/rehearsal/password`]: () => json({ password }),
    [`POST /owner/clients/${ID}/rehearsal/password`]: () => json({ password: (password = "new-test-pw") }),
    [`GET /owner/clients/${ID}/rehearsal/members`]: () => json(members),
    [`POST /owner/clients/${ID}/rehearsal/cast`]: () => json((members = [legal1])),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  expect(await screen.findByText(/Everyone added here is a test user/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Invite client admin" })).toBeNull();
  await user.click(await screen.findByRole("tab", { name: "Rehearsal" }));
  expect(await screen.findByText("No members yet: create the cast.")).toBeDefined();
  await user.click(await screen.findByRole("button", { name: "Set a password" }));
  expect(await screen.findByText("new-test-pw")).toBeDefined();
  expect(screen.getByRole("button", { name: "New password" })).toBeDefined();
  expect(screen.getByRole("button", { name: "Copy" })).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Create the cast" }));
  const open = await screen.findByRole("link", { name: "Open the app as Legal L1" });
  // VITE_WEB_URL + the client app's sign-in, with the workspace code and the member's email filled in
  expect(open.getAttribute("href")).toBe("http://localhost:5173/?workspace=MATRIX-RETAIL-7Q2K&email=legal.l1%40matrix-retail.rehearsal.test");
  expect(screen.getByText("legal L1")).toBeDefined();
  await expectNoAxeViolations();
}, LOOK_TIMEOUT);

// --- the client admin's invite (#169) ---------------------------------------------------------

test("#363: Release from the Rehearsal tab leaves the owner on the Overview, the release step queued", async () => {
  const releasing = detail({
    status: "ready",
    stage: "releasing",
    steps: [...steps(allDone), { seq: STEPS.length + 1, step: "release", status: "pending", attempts: 0, last_error: null, updated_at: AT }],
  });
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", stage: "rehearsal", steps: steps(allDone) })),
    [`GET /owner/clients/${ID}/rehearsal/members`]: () => json([]),
    [`GET /owner/clients/${ID}/release/preview`]: () =>
      json({ users: 2, cases: [], instances: 0, imports: 0, notifications: 0, list_rows: 0, schedule_runs: 0, date_rule_runs: 0 }),
    [`POST /owner/clients/${ID}/release`]: () => json(releasing, 202),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("tab", { name: "Rehearsal" }));
  await user.click(await screen.findByRole("button", { name: "Release…" }));
  const dialog = await screen.findByRole("dialog", { name: "Release to client?" });
  await within(dialog).findByText("2 test users;");
  await user.click(within(dialog).getByRole("button", { name: "Release" }));
  expect(await screen.findByText(/The client is being released/)).toBeDefined();
  expect(screen.queryByRole("tab", { name: "Rehearsal" })).toBeNull();
  const table = screen.getByRole("table", { name: "Provisioning" });
  expect(within(table).getByText("release")).toBeDefined();
});

test("issue 472: with email not set up, the page and Invite say so, and the invite offers its link", async () => {
  const ana = { id: "a", email: "ana@matrix.test", name: "Ana", status: "invited", is_client_admin: true, memberships: [], created_at: AT };
  const unsent: unknown[] = [];
  signedInApi({
    [`GET /owner/clients/${ID}`]: ready,
    [`GET /owner/clients/${ID}/mail`]: () => json({ missing: ["RESEND_API_KEY"], unsent }),
    [`POST /owner/clients/${ID}/client-admin`]: () => {
      unsent.push({ id: "invite-1", to: ana.email, subject: "Invite", created_at: AT, reason: "Email isn't set up" });
      return json({ ...ana, invite_path: "/invite/matrix-retail.abc123", invite_expires_at: "2026-10-29T08:00:00Z", emailed: false }, 201);
    },
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  expect(await screen.findByRole("alert", { name: "Email isn't set up" })).toBeDefined();
  expect(screen.getByText(/the invite won't be emailed/)).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Invite client admin" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Invite client admin" }));
  await user.type(dialog.getByLabelText(/^Email/), "ana@matrix.test");
  await user.type(dialog.getByLabelText(/^Name/), "Ana");
  await user.click(dialog.getByRole("button", { name: "Send invite" }));
  expect(await dialog.findByRole("alert", { name: "The email wasn't sent" })).toBeDefined();
  await user.click(dialog.getByRole("button", { name: "Copy link" }));
  expect(await navigator.clipboard.readText()).toBe("http://localhost:5173/invite/matrix-retail.abc123");
  await user.click(dialog.getByRole("button", { name: "Done" }));
  expect(within(await screen.findByRole("table", { name: "Unsent mail" })).getByText("ana@matrix.test")).toBeDefined();
});

test("issue 472: what the worker finds out later shows on a page that stays open", async () => {
  const mail: { missing: string[]; unsent: unknown[] } = { missing: ["RESEND_API_KEY"], unsent: [] };
  signedInApi({ [`GET /owner/clients/${ID}`]: ready, [`GET /owner/clients/${ID}/mail`]: () => json(mail) });
  vi.useFakeTimers({ shouldAdvanceTime: true });
  renderAt(`/clients/${ID}`);
  expect(await screen.findByRole("alert", { name: "Email isn't set up" })).toBeDefined();
  mail.missing = [];
  mail.unsent = [{ id: "invite-1", to: "ana@matrix.test", subject: "Invite", created_at: AT, reason: "The mail service answered 403" }];
  await act(() => vi.advanceTimersByTimeAsync(15_000));
  expect(await screen.findByText("The mail service answered 403")).toBeDefined();
  expect(screen.queryByRole("alert", { name: "Email isn't set up" })).toBeNull();
});

test("the owner invites Ana as client admin and copies her one-time link; a taken email shows on the field", async () => {
  let taken = true;
  const sent: unknown[] = [];
  signedInApi({
    [`GET /owner/clients/${ID}`]: ready,
    [`POST /owner/clients/${ID}/client-admin`]: async (r) => {
      sent.push(await r.json());
      if (taken) return problem(409, [{ path: "/email", message: "Someone here already uses this email" }]);
      const ana = { id: "a", email: "ana@matrix.test", name: "Ana", status: "invited", is_client_admin: true, memberships: [], created_at: AT };
      return json({ ...ana, invite_path: "/invite/matrix-retail.abc123", invite_expires_at: "2026-10-29T08:00:00Z", emailed: true }, 201);
    },
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Invite client admin" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Invite client admin" }));
  await user.type(dialog.getByLabelText(/^Email/), "ana@matrix.test");
  await user.type(dialog.getByLabelText(/^Name/), "Ana");
  await user.click(dialog.getByRole("button", { name: "Send invite" }));
  expect(await dialog.findByText("Someone here already uses this email")).toBeDefined();
  expect(dialog.getByLabelText(/^Email/).getAttribute("aria-invalid")).toBe("true");

  taken = false;
  await user.click(dialog.getByRole("button", { name: "Send invite" }));
  const link = await dialog.findByRole<HTMLInputElement>("textbox", { name: "Invite link", description: /^Works once, until .+\. We'll email it too; if it doesn't arrive, send them this link\.$/ });
  expect(link.value).toBe("http://localhost:5173/invite/matrix-retail.abc123"); // VITE_WEB_URL + invite_path
  await user.click(dialog.getByRole("button", { name: "Copy link" }));
  expect(await navigator.clipboard.readText()).toBe(link.value);
  expect(sent).toEqual([
    { email: "ana@matrix.test", name: "Ana" },
    { email: "ana@matrix.test", name: "Ana" },
  ]);
  await expectNoAxeViolations();

  await user.click(dialog.getByRole("button", { name: "Done" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Invite client admin" })).toBeNull());
  await user.click(screen.getByRole("button", { name: "Invite client admin" })); // a fresh form, not the old link
  const again = within(await screen.findByRole("dialog", { name: "Invite client admin" }));
  expect(again.getByLabelText<HTMLInputElement>(/^Email/).value).toBe("");
  expect(again.queryByRole("textbox", { name: "Invite link" })).toBeNull();
});

test("a VITE_WEB_URL ending in / doesn't double the slash in links to the client app", async () => {
  vi.stubEnv("VITE_WEB_URL", "https://web.zm.test/");
  vi.resetModules(); // WEB is read when Preview loads
  try {
    const { onWeb } = await import("./Preview");
    expect(onWeb("/invite/matrix-retail.abc123")).toBe("https://web.zm.test/invite/matrix-retail.abc123");
    expect(onWeb("/preview#p1")).toBe("https://web.zm.test/preview#p1");
  } finally {
    vi.unstubAllEnvs();
  }
});

// --- migration decisions and running sites (#66) -----------------------------------------------

const TYPE_DECISION = { field: "carpet_area", label: "Carpet area", kind: "type", was: "number", now: "currency", default: null, options: ["keep_values"] };
const REQUIRED_DECISION = { field: "dd_notes", label: "DD notes", kind: "required", was: null, now: null, default: "new_cases", options: ["new_cases", "running_cases"] };

test("a type change waits for the owner's confirmation in the Publish dialog, and a required field asks who it binds", async () => {
  const decided: Record<string, string> = {};
  const decisions = () => [
    { ...TYPE_DECISION, choice: decided["carpet_area/type"] ?? null },
    { ...REQUIRED_DECISION, choice: decided["dd_notes/required"] ?? null },
  ];
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: live,
    [`GET /owner/clients/${ID}/draft/decisions`]: () => json(decisions()),
    // validate reports the unconfirmed type change until it is confirmed
    [`GET /owner/clients/${ID}/draft/validate`]: () =>
      json(decided["carpet_area/type"] ? [] : [{ path: "fields.carpet_area.type", message: "carpet_area changes from number to currency: confirm it in Publish" }]),
    [`PUT /owner/clients/${ID}/draft/decisions/carpet_area/type`]: async (r) => {
      decided["carpet_area/type"] = ((await r.json()) as { choice: string }).choice;
      return json(decisions());
    },
    [`PUT /owner/clients/${ID}/draft/decisions/dd_notes/required`]: async (r) => {
      decided["dd_notes/required"] = ((await r.json()) as { choice: string }).choice;
      return json(decisions());
    },
  });
  renderAt(`/clients/${ID}`);
  const { user, dialog } = await openPublish();

  const group = await within(dialog).findByRole("group", { name: "Migration decisions" });
  const confirm = within(group).getByRole("checkbox", { name: "Change Carpet area from number to currency" });
  // asked once, as a decision: not listed again as a problem
  expect(within(dialog).queryByRole("list", { name: "Fix before publishing" })).toBeNull();
  const publish = within(dialog).getByRole("button", { name: "Publish" });
  await waitFor(() => expect(publish).toHaveProperty("disabled", true));

  expect(within(group).getByRole("radio", { name: "New sites only" })).toHaveProperty("checked", true); // the default
  await user.click(within(group).getByRole("radio", { name: "Running sites too" }));
  await waitFor(() => expect(decided["dd_notes/required"]).toBe("running_cases"));

  await user.click(confirm);
  await waitFor(() => expect(decided["carpet_area/type"]).toBe("keep_values"));
  await waitFor(() => expect(within(dialog).getByRole("button", { name: "Publish" })).toHaveProperty("disabled", false));
  expect(within(dialog).getByRole("radio", { name: "Running sites too" })).toHaveProperty("checked", true);
  expect(calls).not.toContain(`POST /owner/clients/${ID}/publish`);
  await expectNoAxeViolations();
});

const v2 = { version: 2, deployment_id: "dep-2", published_at: AT, published_by: OWNER.id };
// issue 434: one release change moves the running sites of older releases
const OLDER = { to_version: 2, older: [{ version: 1, sites: 2 }], change: null, moves: [] };
const runningSite = (code: string, over: Record<string, unknown>) => ({
  code,
  version: 1,
  flow: "store_launch",
  stages: ["Legal"],
  open_steps: ["Fill DD checklist"],
  outcome: "moves",
  reason: "moves as it is",
  groups: [],
  keep_only: false,
  notes: [],
  problems: [],
  skipped: [],
  ...over,
});
const SORTED = {
  to_version: 2,
  counts: { moves: 1, moves_keeping: 0, moves_reopening: 0, stays: 0, later: 1, fix: 0, finishes: 0 },
  groups: [],
  sites: [runningSite("MX-0001", {}), runningSite("MX-0002", { stages: ["Fit-out"], open_steps: ["Snag list"], outcome: "later", reason: "moves once it is past Snag list", blocked: "later" })],
  not_run: [],
  asked: [{ label: "DD notes", sites: ["MX-0001"] }],
};
const WITH_FIX = { ...SORTED, counts: { ...SORTED.counts, moves: 0, fix: 1 }, sites: [runningSite("MX-0001", { outcome: "fix", reason: "Legal needs an approver above Ravi", blocked: "fix" }), SORTED.sites[1]] };

test("running sites on an older release are sorted, and the owner starts moving them after a confirmation", async () => {
  let opened: unknown = null;
  const change = { id: "c1", to_version: 2, codes: null, changed: {}, sites: {}, started_by: OWNER.id, started_as: "owner", status: "open", next_check_at: AT, counts: { moves: 1, later: 1 }, checked_at: AT, created_at: AT, closed_at: null, moved: 0, moving: 1 };
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 2, releases: [v2, v1] })),
    [`GET /owner/clients/${ID}/release-change`]: () => json(opened ? { ...OLDER, change } : OLDER),
    [`POST /owner/clients/${ID}/release-change/preview`]: () => json(SORTED),
    [`POST /owner/clients/${ID}/release-change`]: async (r) => {
      opened = await r.json();
      return json(change, 201);
    },
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();

  expect(await screen.findByText("v2 is live. 2 sites run on older releases (v1: 2).")).toBeDefined();
  expect(await screen.findByText("1 site is asked for DD notes: MX-0001")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "1 moves later" }));
  const table = await screen.findByRole("table", { name: "Sites: moves later" });
  expect(within(table).getByText("moves once it is past Snag list")).toBeDefined();
  await expectNoAxeViolations();

  await user.click(screen.getByRole("button", { name: "Start moving" }));
  const dialog = await screen.findByRole("dialog", { name: "Start moving to v2?" });
  expect(calls).not.toContain(`POST /owner/clients/${ID}/release-change`); // nothing moves before the confirm
  await user.click(within(dialog).getByRole("button", { name: "Start moving" }));
  await waitFor(() => expect(opened).toEqual({ changed: {}, sites: {} }));
  expect(await screen.findByText("0 moved · 1 moving · 1 move later")).toBeDefined();
}, 20000);

test("the owner repairs a running site: pick a stage, see what is cancelled, give a reason", async () => {
  let sent: unknown = null;
  const stages = [{ key: "legal", name: "Legal" }, { key: "design", name: "Design" }];
  const calls = signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 2, releases: [v2, v1] })),
    [`GET /owner/clients/${ID}/release-change`]: () => json(OLDER),
    [`POST /owner/clients/${ID}/release-change/preview`]: () => json(WITH_FIX),
    [`GET /owner/clients/${ID}/cases/MX-0001/repair/stages`]: () => json(stages),
    [`GET /owner/clients/${ID}/cases/MX-0001/repair/preview`]: () =>
      json({ cancels: [{ task_id: "t-dd", name: "Fill DD checklist", stage: "legal" }], starts: ["design"] }),
    [`POST /owner/clients/${ID}/cases/MX-0001/repair`]: async (r) => {
      sent = await r.json();
      return json({ id: 1, case_code: "MX-0001", process_instance_id: "pi-2" });
    },
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "1 needs a fix" }, { timeout: 10_000 })); // after the page, overview and preview load (slow on a busy CI runner)
  await user.click(await screen.findByRole("button", { name: "Repair MX-0001" }));
  await user.click(await screen.findByRole("menuitem", { name: "Move to stage", hidden: true }, { timeout: 5000 }));
  const dialog = await screen.findByRole("dialog", { name: "Move to stage: MX-0001" });
  await user.click(within(dialog).getByRole("combobox", { name: /Stage/ }));
  await user.click(await screen.findByRole("option", { name: "Design", hidden: true }));
  expect(await within(dialog).findByText("Fill DD checklist (Legal)")).toBeDefined();
  const confirm = within(dialog).getByRole("button", { name: "Confirm" });
  expect(confirm).toHaveProperty("disabled", true); // a reason is required
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Wrong stage");
  await user.click(confirm);
  await waitFor(() => expect(sent).toEqual({ action: "move", stage: "design", reason: "Wrong stage" }));
  expect(calls).toContain(`POST /owner/clients/${ID}/cases/MX-0001/repair`);
}, 40000);

test("a refused owner repair shows the reason and keeps the dialog open", async () => {
  const stages = [{ key: "legal", name: "Legal" }];
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 2, releases: [v2, v1] })),
    [`GET /owner/clients/${ID}/release-change`]: () => json(OLDER),
    [`POST /owner/clients/${ID}/release-change/preview`]: () => json(WITH_FIX),
    [`GET /owner/clients/${ID}/cases/MX-0001/repair/stages`]: () => json(stages),
    [`GET /owner/clients/${ID}/cases/MX-0001/repair/preview`]: () => json({ cancels: [], starts: ["legal"] }),
    [`POST /owner/clients/${ID}/cases/MX-0001/repair`]: () =>
      json({ type: "about:blank", title: "x", status: 422, detail: "The process engine refused the repair: no", request_id: "r" }, 422),
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "1 needs a fix" }, { timeout: 10_000 })); // after the page, overview and preview load (slow on a busy CI runner)
  await user.click(await screen.findByRole("button", { name: "Repair MX-0001" }));
  await user.click(await screen.findByRole("menuitem", { name: "Reopen", hidden: true }, { timeout: 5000 }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen: MX-0001" });
  await user.click(within(dialog).getByRole("combobox", { name: /Stage/ }));
  await user.click(await screen.findByRole("option", { name: "Legal", hidden: true }));
  await within(dialog).findByText("Stages that will start");
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Reopen it");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect((await within(dialog).findAllByText("The process engine refused the repair: no")).length).toBeGreaterThan(0);
  expect(screen.getByRole("dialog", { name: "Reopen: MX-0001" })).toBeDefined();
}, 40000);

test("the owner repairs any case by its code, with the stages of the case's own release", async () => {
  let sent: unknown = null;
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", steps: steps(allDone), last_release: 2, releases: [v2, v1] })),
    [`GET /owner/clients/${ID}/migration`]: () => json({ to_version: 2, releases: [] }),
    [`GET /owner/clients/${ID}/cases/MX-0007/repair/stages`]: () => json([{ key: "legal", name: "Legal" }]),
    [`GET /owner/clients/${ID}/cases/MX-0007/repair/preview`]: () => json({ cancels: [], starts: ["legal"] }),
    [`POST /owner/clients/${ID}/cases/MX-0007/repair`]: async (r) => {
      sent = await r.json();
      return json({ id: 1, case_code: "MX-0007", process_instance_id: "pi-2" });
    },
  });
  renderAt(`/clients/${ID}`);
  const user = userEvent.setup();
  const open = await screen.findByRole("button", { name: "Repair a case by code" });
  expect(open).toHaveProperty("disabled", true); // no code yet
  await user.type(screen.getByRole("textbox", { name: "Case code" }), " MX-0007 ");
  await user.click(screen.getByRole("button", { name: "Repair a case by code" }));
  await user.click(await screen.findByRole("menuitem", { name: "Reopen", hidden: true }, { timeout: 5000 }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen: MX-0007" });
  await user.click(within(dialog).getByRole("combobox", { name: /Stage/ }));
  await user.click(await screen.findByRole("option", { name: "Legal", hidden: true }));
  await within(dialog).findByText("Stages that will start");
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Closed by mistake");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(sent).toEqual({ action: "reopen", stage: "legal", reason: "Closed by mistake" }));
}, 20000);

test("issue 542: a check that stops Release opens the section it is fixed in", async () => {
  const check = { rule: "event_secret_unset", title: "Events with no secret", phase: 9, phase_name: "Release", stops: true, passable: true, problems: ["The event \"Signed\" has no secret"], seen: "s", passed: [] };
  const release = { version: 1, deployment_id: "dep-1", published_at: AT, published_by: OWNER.id };
  signedInApi({
    [`GET /owner/clients/${ID}`]: () => json(detail({ status: "ready", stage: "rehearsal", steps: steps(allDone), releases: [release] })),
    [`GET /owner/clients/${ID}/checks`]: () => json({ checks: [check], settings: [] }),
    [`GET /owner/clients/${ID}/events`]: () => json([{ key: "signed", label: "Signed", path: "/hooks/x/signed", secret_kind: null, secret_set_at: null }]),
  });
  const user = userEvent.setup();
  renderAt(`/clients/${ID}`);
  await user.click(await screen.findByRole("tab", { name: "Rehearsal" }));
  await user.click(await screen.findByRole("button", { name: "Release…" }));
  await user.click(await screen.findByRole("button", { name: "Open Events" }));
  await vi.waitFor(() => expect(document.activeElement?.id).toBe("events"));
  expect(screen.getByRole("tab", { name: "Overview" }).getAttribute("aria-selected")).toBe("true");
});
