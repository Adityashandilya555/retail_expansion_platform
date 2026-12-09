import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { go } from "./AuthorizeAssistant";
import { forget } from "./session";

type Handler = (r: Request) => Response | Promise<Response>;

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const OWNER = { id: "6f0c1b9e-5d2a-4c1e-9a7b-3d8e2f1a0b4c", email: "adi@zm.demo", name: "Adi" };
const QUERY =
  "client_id=1b2c3d4e-0000-4000-8000-000000000009&redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback&response_type=code" +
  "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM&code_challenge_method=S256&state=st-1&scope=mcp";
const AT = "2026-12-01T09:00:00Z";
vi.setConfig({ testTimeout: 20_000 }); // sign-in and typing: slow under a full parallel run

function api(routes: Record<string, Handler>, signedIn = true): string[] {
  const calls: string[] = [];
  const all: Record<string, Handler> = {
    "POST /owner/auth/refresh": () => (signedIn ? json({ access_token: "o1", token_type: "bearer", expires_in: 900 }) : json({ detail: "x" }, 401)),
    "GET /owner/me": () => json(OWNER),
    ...routes,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const key = `${request.method} ${url.pathname}`;
      calls.push(`${key}${url.search}`);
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
  vi.restoreAllMocks();
});

test("the owner sees who asks and where it returns, and Allow sends the browser back with the code", async () => {
  const sent = vi.spyOn(go, "to").mockImplementation(() => {});
  const calls = api({
    "GET /owner/oauth/request": () => json({ client_name: "Claude", redirect_host: "https://claude.ai" }),
    "POST /owner/oauth/authorize": async (r) => {
      const body = await r.json();
      expect(body).toMatchObject({ approve: true, client_id: "1b2c3d4e-0000-4000-8000-000000000009", state: "st-1", code_challenge_method: "S256" });
      return json({ redirect_to: "https://claude.ai/api/mcp/auth_callback?code=c1&iss=x&state=st-1" });
    },
  });
  renderAt(`/assistants/authorize?${QUERY}`);
  expect(await screen.findByText("Allow Claude to work on your clients' drafts?")).toBeDefined();
  expect(screen.getByText("https://claude.ai")).toBeDefined();
  expect(calls.find((c) => c.startsWith("GET /owner/oauth/request"))).toContain("state=st-1");
  await userEvent.setup().click(screen.getByRole("button", { name: "Allow" }));
  await waitFor(() => expect(sent).toHaveBeenCalledWith("https://claude.ai/api/mcp/auth_callback?code=c1&iss=x&state=st-1"));
});

test("Deny goes back too, and a failed answer says so and can be retried", async () => {
  const sent = vi.spyOn(go, "to").mockImplementation(() => {});
  let tries = 0;
  api({
    "GET /owner/oauth/request": () => json({ client_name: "ChatGPT", redirect_host: "https://chatgpt.com" }),
    "POST /owner/oauth/authorize": async (r) => {
      tries += 1;
      if (tries === 1) return json({ detail: "This owner isn't active" }, 401);
      expect((await r.json()).approve).toBe(false);
      return json({ redirect_to: "https://chatgpt.com/cb?error=access_denied" });
    },
  });
  renderAt(`/assistants/authorize?${QUERY}`);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Deny" }));
  const alert = await screen.findByText("Couldn't answer");
  expect(within(alert.closest("[role=alert]") ?? document.body).getByText("This owner isn't active")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Deny" }));
  await waitFor(() => expect(sent).toHaveBeenCalledWith("https://chatgpt.com/cb?error=access_denied"));
});

test("a request the API refuses shows why, with no Allow", async () => {
  api({ "GET /owner/oauth/request": () => json({ detail: "PKCE with code_challenge_method=S256 is required" }, 400) });
  renderAt(`/assistants/authorize?${QUERY}`);
  expect(await screen.findByText("PKCE with code_challenge_method=S256 is required")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

test("signed out, the owner signs in first and comes back to the same request", async () => {
  api(
    {
      "POST /owner/auth/login": () => json({ access_token: "o1", token_type: "bearer", expires_in: 900 }),
      "GET /owner/oauth/request": () => json({ client_name: "Claude", redirect_host: "https://claude.ai" }),
    },
    false,
  );
  renderAt(`/assistants/authorize?${QUERY}`);
  const user = userEvent.setup();
  await user.type(await screen.findByRole("textbox", { name: /Email/ }), "adi@zm.demo");
  await user.type(screen.getByLabelText(/Password/), "correct horse battery");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByText("Allow Claude to work on your clients' drafts?")).toBeDefined();
});

test("sign-in never sends the owner to another site", async () => {
  api({ "POST /owner/auth/login": () => json({ access_token: "o1", token_type: "bearer", expires_in: 900 }), "GET /owner/clients": () => json([]) }, false);
  renderAt("/login?next=%2F%2Fevil.example");
  const user = userEvent.setup();
  await user.type(await screen.findByRole("textbox", { name: /Email/ }), "adi@zm.demo");
  await user.type(screen.getByLabelText(/Password/), "correct horse battery");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByRole("button", { name: "Account: Adi" })).toBeDefined();
});

test("signed-in assistants are listed, and Sign out ends one after asking", async () => {
  let listed = [{ id: "1b2c3d4e-0000-4000-8000-00000000000a", name: "Claude", redirect_hosts: ["https://claude.ai"], created_at: AT, last_used_at: null }];
  api({
    "GET /owner/tokens": () => json([]),
    "GET /owner/assistants": () => json(listed),
    "DELETE /owner/assistants/1b2c3d4e-0000-4000-8000-00000000000a": () => {
      listed = [];
      return new Response(null, { status: 204 });
    },
  });
  renderAt("/assistants");
  const user = userEvent.setup();
  const table = await screen.findByRole("table", { name: "Signed-in assistants" });
  await waitFor(() => expect(within(table).getByText("https://claude.ai")).toBeDefined());
  await user.click(within(table).getByRole("button", { name: "Sign out Claude" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(within(table).getByText("No assistant has signed in.")).toBeDefined());
});

test("a failed sign-out says so and keeps the assistant listed", async () => {
  api({
    "GET /owner/tokens": () => json([]),
    "GET /owner/assistants": () => json([{ id: "1b2c3d4e-0000-4000-8000-00000000000b", name: "ChatGPT", redirect_hosts: ["https://chatgpt.com"], created_at: AT, last_used_at: AT }]),
    "DELETE /owner/assistants/1b2c3d4e-0000-4000-8000-00000000000b": () => json({ detail: "No such assistant" }, 404),
  });
  renderAt("/assistants");
  const user = userEvent.setup();
  const table = await screen.findByRole("table", { name: "Signed-in assistants" });
  await user.click(await within(table).findByRole("button", { name: "Sign out ChatGPT" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Keep it" }));
  await user.click(within(table).getByRole("button", { name: "Sign out ChatGPT" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Sign out" }));
  expect(await screen.findByText("No such assistant")).toBeDefined();
  expect(within(table).getByText("ChatGPT")).toBeDefined();
});
