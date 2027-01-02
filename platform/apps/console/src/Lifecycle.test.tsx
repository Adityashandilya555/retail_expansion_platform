import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { Lifecycle } from "./Lifecycle";

type ClientDetail = components["schemas"]["ClientDetail"];
const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const client = (status: ClientDetail["status"]): ClientDetail => ({
  id: ID,
  slug: "pilot",
  name: "Pilot",
  workspace_code: "PILOT-1",
  template_key: "qsr",
  stage: "live",
  status,
  created_at: "2026-12-01T00:00:00Z",
  last_release: 1,
  steps: [],
  releases: [],
  engine_history: null,
});

afterEach(() => vi.unstubAllGlobals());

function draw(status: ClientDetail["status"], answer: (path: string) => Response = () => json(client("ready")), paused: ClientDetail["pause"] = null, more: Partial<ClientDetail> = {}) {
  const sent: { path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname;
      sent.push({ path, body: r.headers.get("content-type")?.includes("json") ? await r.clone().json() : null });
      return answer(path);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/clients/x"]}>
        <Routes>
          <Route path="/clients/x" element={<Lifecycle client={{ ...client(status), pause: paused, ...more }} />} />
          <Route path="/" element={<p>Clients list</p>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { sent, user: userEvent.setup() };
}

const pause = (more: Partial<NonNullable<ClientDetail["pause"]>> = {}) => ({ reason: "Unpaid bill", at: "2026-12-20T00:00:00Z", resume_at: null, total: 40, done: 40, error: null, ...more });

test("Pause needs a reason, then turns the client's access off", async () => {
  const { sent, user } = draw("ready", () => json(client("revoked")));
  await user.click(screen.getByRole("button", { name: "Pause" }));
  const dialog = await screen.findByRole("dialog", { name: "Pause Pilot?" });
  expect(within(dialog).getByText(/no deadline passes/)).toBeDefined();
  const go = within(dialog).getByRole("button", { name: "Pause" });
  expect((go as HTMLButtonElement).disabled).toBe(true);
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Unpaid bill");
  await expectNoAxeViolations();
  await user.click(go);
  await waitFor(() => expect(sent).toEqual([{ path: `/owner/clients/${ID}/revoke`, body: { reason: "Unpaid bill" } }]));
});

test("a paused client says why, and Resume starts the way back", async () => {
  const { sent, user } = draw("revoked", undefined, pause());
  expect(screen.getByText("Paused")).toBeDefined();
  expect(screen.getByText("Reason: Unpaid bill")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Resume" }));
  await waitFor(() => expect(sent.map((s) => s.path)).toEqual([`/owner/clients/${ID}/resume`]));
});

test("the page shows how far pausing and resuming are, and what went wrong last", () => {
  draw("revoked", undefined, pause({ done: 12, error: "RU-0002: OperatonError" }));
  expect(screen.getByText("Pausing")).toBeDefined();
  expect(screen.getByText(/12 of 40 running cases done/)).toBeDefined();
  expect(screen.getByText(/RU-0002: OperatonError/)).toBeDefined();
  expect(screen.getByRole("button", { name: "Resume" })).toBeDefined();
});

test("a client being resumed has no second Resume", () => {
  draw("revoked", undefined, pause({ resume_at: "2026-12-22T00:00:00Z", total: 500, done: 120 }));
  expect(screen.getByText("Resuming")).toBeDefined();
  expect(screen.getByText(/120 of 500 running cases done/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
});

test("Delete of a client that was never live needs the slug and a reason, and goes back to the list", async () => {
  const { sent, user } = draw("ready", () => json(client("deleting"), 202), null, { stage: "rehearsal" });
  await user.click(screen.getByRole("button", { name: "Delete client" }));
  const dialog = await screen.findByRole("dialog", { name: "Delete Pilot?" });
  const go = within(dialog).getByRole("button", { name: "Delete for good" });
  await user.type(within(dialog).getByLabelText("Type pilot to confirm"), "pilo");
  expect((go as HTMLButtonElement).disabled).toBe(true);
  await user.type(within(dialog).getByLabelText("Type pilot to confirm"), "t");
  expect((go as HTMLButtonElement).disabled).toBe(true);
  await user.type(within(dialog).getByLabelText(/^Reason/), "A try-out");
  expect((go as HTMLButtonElement).disabled).toBe(false);
  await expectNoAxeViolations();
  await user.click(go);
  await waitFor(() => expect(sent).toEqual([{ path: `/owner/clients/${ID}/delete`, body: { confirm: "pilot", reason: "A try-out" } }]));
  expect(await screen.findByText("Clients list")).toBeDefined();
});

const DELETION = { reason: "They closed", by_name: "Ben", asked_at: "2027-01-03T09:00:00Z", due_at: "2027-01-10T09:00:00Z", waits_for: null };

test("a live client is deleted after a week, and the page says so", async () => {
  const { sent, user } = draw("ready", () => json(client("revoked"), 202));
  await user.click(screen.getByRole("button", { name: "Delete client" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Delete Pilot?" }));
  expect(dialog.getByText(/In seven days this removes, for good/)).toBeDefined();
  await user.type(dialog.getByLabelText(/^Reason/), "They closed");
  await user.type(dialog.getByLabelText("Type pilot to confirm"), "pilot");
  await user.click(dialog.getByRole("button", { name: "Delete in seven days" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(screen.queryByText("Clients list")).toBeNull(); // its page stays, with the way back
});

test("until it is deleted, its page says who asked and why, and anyone may keep it", async () => {
  const { sent, user } = draw("revoked", () => json(client("revoked"), 202), pause(), { deletion: { ...DELETION, waits_for: "There is no copy yet" } });
  expect(screen.getByText(/^Pilot is deleted on/)).toBeDefined();
  expect(screen.getByText(/Ben asked for it on .*They closed/)).toBeDefined();
  expect(screen.getByText("It is due, and waits: There is no copy yet.")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  await expectNoAxeViolations();
  await user.click(screen.getByRole("button", { name: "Keep this client" }));
  await waitFor(() => expect(sent.map((s) => s.path)).toEqual([`/owner/clients/${ID}/delete/cancel`]));
});

test("a client being deleted shows only that, with no buttons", () => {
  draw("deleting");
  expect(screen.getByText("Deleting Pilot")).toBeDefined();
  expect(screen.queryAllByRole("button")).toHaveLength(0);
});
