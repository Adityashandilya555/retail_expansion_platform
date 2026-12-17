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

function draw(status: ClientDetail["status"], answer: (path: string) => Response = () => json(client("ready"))) {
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
          <Route path="/clients/x" element={<Lifecycle client={client(status)} />} />
          <Route path="/" element={<p>Clients list</p>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { sent, user: userEvent.setup() };
}

test("Revoke asks first, then turns the client's access off", async () => {
  const { sent, user } = draw("ready", () => json(client("revoked")));
  await user.click(screen.getByRole("button", { name: "Revoke" }));
  const dialog = await screen.findByRole("dialog", { name: "Revoke access for Pilot?" });
  expect(within(dialog).getByText(/Every case, user, file and setting is kept/)).toBeDefined();
  await expectNoAxeViolations();
  await user.click(within(dialog).getByRole("button", { name: "Revoke" }));
  await waitFor(() => expect(sent.map((s) => s.path)).toEqual([`/owner/clients/${ID}/revoke`]));
});

test("a revoked client says so and Resume turns access back on", async () => {
  const { sent, user } = draw("revoked");
  expect(screen.getByText(/Nobody at Pilot can sign in/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Resume" }));
  await waitFor(() => expect(sent.map((s) => s.path)).toEqual([`/owner/clients/${ID}/resume`]));
});

test("Delete needs the slug typed, then queues the delete and goes back to the list", async () => {
  const { sent, user } = draw("ready", () => json(client("deleting"), 202));
  await user.click(screen.getByRole("button", { name: "Delete client" }));
  const dialog = await screen.findByRole("dialog", { name: "Delete Pilot?" });
  const go = within(dialog).getByRole("button", { name: "Delete for good" });
  await user.type(within(dialog).getByLabelText("Type pilot to confirm"), "pilo");
  expect((go as HTMLButtonElement).disabled).toBe(true);
  await user.type(within(dialog).getByLabelText("Type pilot to confirm"), "t");
  expect((go as HTMLButtonElement).disabled).toBe(false);
  await expectNoAxeViolations();
  await user.click(go);
  await waitFor(() => expect(sent).toEqual([{ path: `/owner/clients/${ID}/delete`, body: { confirm: "pilot" } }]));
  expect(await screen.findByText("Clients list")).toBeDefined();
});

test("a client being deleted shows only that, with no buttons", () => {
  draw("deleting");
  expect(screen.getByText("Deleting Pilot")).toBeDefined();
  expect(screen.queryAllByRole("button")).toHaveLength(0);
});
