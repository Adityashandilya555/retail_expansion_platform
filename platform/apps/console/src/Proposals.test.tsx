import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { Mail } from "./Mail";
import { ProposedPeople } from "./Proposals";
import { forget } from "./session";

type Handler = (r: Request) => Response | Promise<Response>;

const json = (body: unknown, status = 200) => new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const AT = "2026-12-22T09:00:00Z";
const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const WHO = { proposed_by: "Adi", via: "Claude Code", created_at: AT };
const ACME = { id: "1b2c3d4e-0000-4000-8000-000000000001", name: "Acme Cafés", slug: "acme-cafes", workspace_code: "ACME-7Q2K", template_key: "matrix-retail", ...WHO };
const ASHA = {
  id: "1b2c3d4e-0000-4000-8000-000000000002",
  name: "Asha",
  email: "asha@acme.test",
  memberships: [{ department: "bd", level: 2, scope: "all", region: "west" }],
  roles: ["cfo"],
  ...WHO,
};
const PEOPLE = `/owner/clients/${CLIENT}/people-proposals`;

function api(routes: Record<string, Handler>): string[] {
  const calls: string[] = [];
  const all: Record<string, Handler> = {
    "POST /owner/auth/refresh": () => json({ access_token: "o1", token_type: "bearer", expires_in: 900 }),
    "GET /owner/me": () => json({ id: "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c", email: "adi@zm.demo", name: "Adi" }),
    "GET /owner/clients": () => json([]),
    "GET /owner/change-requests": () => json([]),
    "GET /owner/templates": () =>
      json([
        { key: "blank", name: "Blank", default: true },
        { key: "matrix-retail", name: "Retail store launch (example)" },
      ]),
    ...routes,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      calls.push(key);
      return all[key]?.(request) ?? json({ detail: "x" }, 404);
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

const people = (stage: "live" | "rehearsal") =>
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <ProposedPeople clientId={CLIENT} stage={stage} />
      <Mail clientId={CLIENT} />
    </QueryClientProvider>,
  );

afterEach(() => {
  forget();
  vi.unstubAllGlobals();
});

test("#559: a proposed client is only created from the form the owner reviews, with their changes", async () => {
  let body: unknown;
  const calls = api({
    "GET /owner/client-proposals": () => json([ACME]),
    [`POST /owner/client-proposals/${ACME.id}/confirm`]: async (r) => {
      body = await r.json();
      return json({ detail: "Slug taken", errors: [{ path: "/slug", message: "Another client already uses this slug" }] }, 409);
    },
  });
  renderAt("/");
  const user = userEvent.setup();
  const table = await screen.findByRole("table", { name: "Proposed clients" });
  expect(within(table).getByText(/Claude Code, for Adi/)).toBeDefined();
  await user.click(within(table).getByRole("button", { name: "Review Acme Cafés" }));

  expect(await screen.findByRole("heading", { name: "Confirm a new client" })).toBeDefined();
  expect(screen.getByText("Claude Code proposed this client")).toBeDefined();
  const code = screen.getByRole("textbox", { name: /Workspace code/ });
  expect((code as HTMLInputElement).value).toBe("ACME-7Q2K");
  await waitFor(() => expect((screen.getByRole("combobox", { name: /Template/ }) as HTMLSelectElement).value).toBe("matrix-retail"));
  await user.clear(code);
  await user.type(code, "ACME-2026");
  expect(calls.some((c) => c.startsWith("POST /owner/client"))).toBe(false); // nothing until Create
  await user.click(screen.getByRole("button", { name: "Create client" }));
  expect(await screen.findByText("Another client already uses this slug")).toBeDefined();
  expect(body).toEqual({ name: "Acme Cafés", slug: "acme-cafes", workspace_code: "ACME-2026", template_key: "matrix-retail" });
  expect(calls).not.toContain("POST /owner/clients");
  await expectNoAxeViolations();
});

test("#559: Dismiss creates nothing and the proposal leaves the list; an old link says so", async () => {
  let waiting = [ACME];
  const calls = api({
    "GET /owner/client-proposals": () => json(waiting),
    [`DELETE /owner/client-proposals/${ACME.id}`]: () => {
      waiting = [];
      return json(null, 204);
    },
  });
  const { unmount } = renderAt("/");
  await userEvent.click(await screen.findByRole("button", { name: "Dismiss Acme Cafés" }));
  await waitFor(() => expect(screen.queryByRole("table", { name: "Proposed clients" })).toBeNull());
  expect(calls.some((c) => c.startsWith("POST /owner/client"))).toBe(false);
  unmount();
  renderAt(`/clients/new?proposal=${ACME.id}`);
  expect(await screen.findByText("This proposal isn't waiting any more")).toBeDefined();
});

test("#559: adding a proposed person on a live client shows their invite link once", async () => {
  let waiting = [ASHA];
  const unsent: unknown[] = [];
  const calls = api({
    [`GET ${PEOPLE}`]: () => json(waiting),
    [`GET /owner/clients/${CLIENT}/mail`]: () => json({ missing: [], unsent }),
    [`POST ${PEOPLE}/${ASHA.id}/confirm`]: () => {
      waiting = [];
      unsent.push({ id: "invite-1", to: "asha@acme.test", subject: "Invite", created_at: AT, reason: "Refused" });
      return json({ ...ASHA, status: "invited", invite_path: "/invite/acme.x", invite_expires_at: AT, emailed: true }, 201);
    },
  });
  people("live");
  const table = await screen.findByRole("table", { name: "Proposed people" });
  expect(within(table).getByText("bd L2 · west, sees all cases")).toBeDefined();
  expect(within(table).getByText("cfo")).toBeDefined();
  await expectNoAxeViolations();
  expect(calls.some((c) => c.startsWith("POST"))).toBe(false);
  await userEvent.click(within(table).getByRole("button", { name: "Add and invite Asha" }));
  const dialog = await screen.findByRole("dialog", { name: "Asha is invited" });
  expect((within(dialog).getByRole("textbox", { name: /Invite link/ }) as HTMLInputElement).value).toMatch(/\/invite\/acme\.x$/);
  await waitFor(() => expect(screen.queryByRole("table", { name: "Proposed people" })).toBeNull());
  expect(screen.getByRole("dialog", { name: "Asha is invited" })).toBeDefined(); // stays, though the list is empty
  expect(await screen.findByText("Refused")).toBeDefined(); // issue 472: the unsent mail is read again
});

test("#559: a rehearsal says it adds a test user, and a refusal keeps the person waiting", async () => {
  api({
    [`GET ${PEOPLE}`]: () => json([ASHA]),
    [`POST ${PEOPLE}/${ASHA.id}/confirm`]: () =>
      json({ detail: "Some memberships are not valid", errors: [{ path: "/memberships/0", message: "bd has no level 2 in the published release" }] }, 422),
  });
  people("rehearsal");
  expect(await screen.findByText(/Release removes test users/)).toBeDefined();
  await userEvent.click(screen.getByRole("button", { name: "Add as test user Asha" }));
  expect(await screen.findByText(/bd has no level 2 in the published release/)).toBeDefined();
  expect(screen.getByRole("table", { name: "Proposed people" })).toBeDefined();
});
