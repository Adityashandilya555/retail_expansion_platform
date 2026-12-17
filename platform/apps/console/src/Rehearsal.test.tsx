import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { RehearsalTab } from "./Rehearsal";

type Member = components["schemas"]["UserOut"];

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const member = (id: string, name: string, department: string, level: number, is_client_admin = false): Member => ({
  id,
  email: `${department}.l${level}@matrix.rehearsal.test`,
  name,
  status: "active",
  is_client_admin,
  unassigned: false,
  memberships: [{ department, level, scope: "own", retired: false }],
  roles: [],
  rehearsal: true,
  created_at: "2026-12-16T09:00:00Z",
});
const MEMBERS = [member("m1", "Legal L1", "legal", 1), member("m2", "Management L1", "management", 1, true)];
const ORG = {
  departments: [
    { key: "legal", name: "Legal", levels: [{ n: 1, name: "Legal Executive" }, { n: 2 }] },
    { key: "bd", name: "Business development", levels: [{ n: 1 }] },
  ],
};

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function draw(scheme?: "light" | "dark") {
  const sent: { call: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const call = `${r.method} ${new URL(r.url).pathname.replace(`/owner/clients/${ID}`, "")}`;
      sent.push({ call, body: r.method === "POST" ? await r.json().catch(() => null) : null });
      if (call === "GET /rehearsal/members") return json(MEMBERS);
      if (call === "GET /rehearsal/password") return json({ password: "test-pw" });
      if (call === "GET /draft") return json({ workflow: { org: ORG }, sha256: "x", template_key: null, base_version: null, updated_at: null });
      if (call === "POST /rehearsal/members") return json(member("m3", "Asha", "legal", 2), 201);
      return json({}, 404);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RehearsalTab clientId={ID} workspaceCode="MATRIX-7Q2K" />
    </QueryClientProvider>,
    { scheme },
  );
  return sent;
}

afterEach(() => vi.unstubAllGlobals());

test.each(["light", "dark"] as const)("the Members panel passes axe in %s", async (scheme) => {
  draw(scheme);
  await screen.findByRole("link", { name: "Open the app as Legal L1" });
  expect(screen.getByText("client admin")).toBeDefined(); // the test client admin is marked
  await expectNoAxeViolations();
});

test("the keyboard reaches each member's Open the app as link", async () => {
  draw();
  await screen.findByRole("link", { name: "Open the app as Management L1" });
  const user = userEvent.setup();
  for (let i = 0; i < 12 && document.activeElement?.getAttribute("aria-label") !== "Open the app as Legal L1"; i++) await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("link", { name: "Open the app as Legal L1" }));
});

test("the owner adds a member from the draft's departments and levels, with a manager, as a client admin", async () => {
  const sent = draw();
  const user = userEvent.setup();
  await screen.findByRole("link", { name: "Open the app as Legal L1" });
  await user.click(screen.getByRole("button", { name: "Add a member" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Add a member" }));
  await user.type(dialog.getByLabelText(/^Name/), "Asha");
  await dialog.findByRole("option", { name: "Legal" });
  await user.selectOptions(dialog.getByLabelText("Level"), "2");
  await user.selectOptions(dialog.getByLabelText("Manager"), "m2");
  await user.click(dialog.getByRole("checkbox", { name: /Client admin/ }));
  await user.click(dialog.getByRole("button", { name: "Add" }));
  await vi.waitFor(() => expect(sent.find((s) => s.call === "POST /rehearsal/members")?.body).toEqual({ name: "Asha", department: "legal", level: 2, role: null, region: null, manager: "m2", admin: true }));
});
