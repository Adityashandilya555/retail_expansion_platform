import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { AssistantsPage } from "./Assistants";
import { forget } from "./session";

type Handler = (r: Request) => Response | Promise<Response>;

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const OWNER = { id: "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c", email: "adi@zm.demo", name: "Adi" };
const AT = "2026-12-01T09:00:00Z";
const OLD = { id: "1b2c3d4e-0000-4000-8000-000000000001", name: "Laptop", created_at: AT, last_used_at: null };
const SECRET = "zmpat_s3cr3t";
// the page renders two tables and types into a field: slow under a full parallel run
vi.setConfig({ testTimeout: 20_000 });

function api(routes: Record<string, Handler>): string[] {
  const calls: string[] = [];
  const all: Record<string, Handler> = {
    "POST /owner/auth/refresh": () => json({ access_token: "o1", token_type: "bearer", expires_in: 900 }),
    "GET /owner/me": () => json(OWNER),
    "GET /owner/assistants": () => json([]),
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

afterEach(() => {
  forget();
  vi.unstubAllGlobals();
});

test("a new token shows once with the connection steps; the list has names only; Revoke removes it", async () => {
  let tokens = [OLD];
  const made = { id: "1b2c3d4e-0000-4000-8000-000000000002", name: "Claude", created_at: AT, last_used_at: null };
  const calls = api({
    "GET /owner/tokens": () => json(tokens),
    "POST /owner/tokens": async (r) => {
      expect(await r.json()).toEqual({ name: "Claude" });
      tokens = [made, ...tokens];
      return json({ ...made, token: SECRET }, 201);
    },
    [`DELETE /owner/tokens/${OLD.id}`]: () => {
      tokens = tokens.filter((t) => t.id !== OLD.id);
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/assistants");
  const user = userEvent.setup();
  const table = await screen.findByRole("table", { name: "Your tokens" });
  await waitFor(() => expect(within(table).getByText("Laptop")).toBeDefined());
  expect(within(table).getByText("Never")).toBeDefined();

  await user.type(screen.getByRole("textbox", { name: /Token name/ }), "Claude");
  await user.click(screen.getByRole("button", { name: "Create token" }));
  expect(await screen.findByDisplayValue(SECRET)).toBeDefined();
  expect(screen.getByText("Copy this token now: it isn't shown again")).toBeDefined();
  expect(screen.getByText(/claude mcp add --transport http zmatrix http:\/\/localhost:8000\/mcp --header "Authorization: Bearer zmpat_s3cr3t"/)).toBeDefined();
  await waitFor(() => expect(within(table).getByText("Claude")).toBeDefined());
  expect(within(table).queryByText(SECRET)).toBeNull();

  expect(document.activeElement).toBe(screen.getByDisplayValue(SECRET)); // focus moves to it

  await user.click(within(table).getByRole("button", { name: "Revoke Laptop" }));
  const confirm = await screen.findByRole("dialog", { name: "Revoke Laptop?" });
  expect(calls).not.toContain(`DELETE /owner/tokens/${OLD.id}`); // nothing until confirmed
  await user.click(within(confirm).getByRole("button", { name: "Revoke" }));
  await waitFor(() => expect(within(table).queryByText("Laptop")).toBeNull());
  expect(calls.filter((c) => c === `DELETE /owner/tokens/${OLD.id}`)).toHaveLength(1);
  expect(screen.getByDisplayValue(SECRET)).toBeDefined(); // another token's panel stays
  await expectNoAxeViolations();
});

test("Keep it closes the dialog and revokes nothing", async () => {
  const calls = api({ "GET /owner/tokens": () => json([OLD]) });
  renderAt("/assistants");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Revoke Laptop" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Keep it" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(calls.some((c) => c.startsWith("DELETE"))).toBe(false);
});

test("a second token starts uncopied, and revoking the one just made clears its panel", async () => {
  Object.defineProperty(window.navigator, "clipboard", { value: { writeText: () => Promise.resolve() }, configurable: true });
  let n = 0;
  let tokens: (typeof OLD)[] = [];
  api({
    "GET /owner/tokens": () => json(tokens),
    "POST /owner/tokens": () => {
      n += 1;
      const t = { ...OLD, id: `1b2c3d4e-0000-4000-8000-00000000001${n}`, name: `T${n}` };
      tokens = [t, ...tokens];
      return json({ ...t, token: `zmpat_${n}` }, 201);
    },
    "DELETE /owner/tokens/1b2c3d4e-0000-4000-8000-000000000012": () => {
      tokens = tokens.filter((t) => t.name !== "T2");
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/assistants");
  const user = userEvent.setup();
  const make = async (name: string) => {
    await user.type(await screen.findByRole("textbox", { name: /Token name/ }), name);
    await user.click(screen.getByRole("button", { name: "Create token" }));
  };
  await make("T1");
  await screen.findByDisplayValue("zmpat_1");
  await user.click(screen.getByRole("button", { name: "Copy token" }));
  expect(await screen.findByRole("button", { name: "Copied" })).toBeDefined();
  await make("T2");
  await screen.findByDisplayValue("zmpat_2");
  expect(screen.getByRole("button", { name: "Copy token" })).toBeDefined(); // not "Copied"

  await user.click(await screen.findByRole("button", { name: "Revoke T2" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Revoke" }));
  await waitFor(() => expect(screen.queryByDisplayValue("zmpat_2")).toBeNull());
  expect(screen.getAllByText(/Bearer zmpat_…/)).toHaveLength(2); // both steps: the placeholder again
  expect(screen.queryByText(/zmpat_2/)).toBeNull();
});

test("a failed revoke says so and keeps the token listed", async () => {
  api({
    "GET /owner/tokens": () => json([OLD]),
    [`DELETE /owner/tokens/${OLD.id}`]: () => {
      throw new TypeError("network down");
    },
  });
  renderAt("/assistants");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Revoke Laptop" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Revoke" }));
  expect(await screen.findByText("Couldn't revoke the token.")).toBeDefined(); // not the browser's "network down"
  expect(screen.queryByText(/network down/)).toBeNull();
  expect(screen.getByRole("button", { name: "Revoke Laptop" })).toBeDefined();
});

test("the nav opens the page and marks it current", async () => {
  api({ "GET /owner/tokens": () => json([]), "GET /owner/clients": () => json([]), "GET /owner/clients/overview": () => json([]) });
  renderAt("/");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "AI assistants" }));
  expect(await screen.findByRole("heading", { name: "AI assistants" })).toBeDefined();
  expect(screen.getByRole("button", { name: "AI assistants" }).getAttribute("aria-current")).toBe("page");
  expect(await screen.findByText("No tokens yet.")).toBeDefined();
});

test.each(["light", "dark"] as const)("the page with a new token's panel passes axe in %s", async (scheme) => {
  api({
    "GET /owner/tokens": () => json([OLD]),
    "POST /owner/tokens": () => json({ ...OLD, id: "1b2c3d4e-0000-4000-8000-000000000009", token: SECRET }, 201),
  });
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  renderWithZm(
    <QueryClientProvider client={queries}>
      <AssistantsPage />
    </QueryClientProvider>,
    { scheme },
  );
  await screen.findByText("Laptop");
  const user = userEvent.setup();
  await user.type(screen.getByRole("textbox", { name: /Token name/ }), "Claude");
  await user.click(screen.getByRole("button", { name: "Create token" }));
  await screen.findByDisplayValue(SECRET); // the warning panel with the token
  await expectNoAxeViolations();
});

test("#559: a token and a signed-in assistant create clients without asking only once switched on here", async () => {
  let token = { ...OLD, may_create_clients: false };
  const sent: unknown[] = [];
  const grant = { id: "1b2c3d4e-0000-4000-8000-00000000000a", name: "ChatGPT", redirect_hosts: ["chatgpt.com"], created_at: AT, last_used_at: null, may_create_clients: false };
  api({
    "GET /owner/tokens": () => json([token]),
    "GET /owner/assistants": () => json([grant]),
    [`PATCH /owner/tokens/${OLD.id}`]: async (r) => {
      const body = (await r.json()) as { may_create_clients: boolean };
      sent.push(body);
      token = { ...token, ...body };
      return new Response(null, { status: 204 });
    },
    [`PATCH /owner/assistants/${grant.id}`]: () => json({ detail: "No such assistant" }, 404),
  });
  renderAt("/assistants");
  const user = userEvent.setup();
  const laptop = await screen.findByRole("switch", { name: "Laptop may create clients" });
  expect((laptop as HTMLInputElement).checked).toBe(false);
  await user.click(laptop);
  await waitFor(() => expect((screen.getByRole("switch", { name: "Laptop may create clients" }) as HTMLInputElement).checked).toBe(true));
  expect(sent).toEqual([{ may_create_clients: true }]);

  await user.click(screen.getByRole("switch", { name: "ChatGPT may create clients" }));
  expect(await screen.findByText("No such assistant")).toBeDefined();
  expect((screen.getByRole("switch", { name: "ChatGPT may create clients" }) as HTMLInputElement).checked).toBe(false);
});
