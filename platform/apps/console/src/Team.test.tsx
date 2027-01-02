import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { forget } from "./session";

type Handler = (r: Request) => Response | Promise<Response>;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const problem = (status: number, detail: string) => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);
const TOKEN = { access_token: "o1", token_type: "bearer", expires_in: 900 };
const AT = "2027-01-03T09:00:00Z";
const person = (id: string, name: string, more: object = {}) => ({ id, name, email: `${name.toLowerCase()}@zm.demo`, status: "active", last_sign_in_at: AT, second_step: true, sessions: 1, assistants: 0, you: false, ...more });

function open(path: string, routes: Record<string, Handler> = {}, signedIn = true): string[] {
  const calls: string[] = [];
  const all: Record<string, Handler> = {
    "POST /owner/auth/refresh": () => (signedIn ? json(TOKEN) : problem(401, "x")),
    "GET /owner/me": () => json({ id: "a", email: "asha@zm.demo", name: "Asha" }),
    "GET /owner/change-requests": () => json([]),
    "GET /owner/clients": () => json([]),
    "GET /owner/team": () => json([person("a", "Asha", { you: true }), person("b", "Ben", { assistants: 2 }), person("c", "Cara", { status: "invited", last_sign_in_at: null, sessions: 0 })]),
    ...routes,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const key = `${request.method} ${new URL(request.url).pathname}`;
      calls.push(key);
      return all[key]?.(request) ?? problem(404, key);
    }),
  );
  render(
    <MemoryRouter initialEntries={[path]}>
      <ConsoleApp />
    </MemoryRouter>,
  );
  return calls;
}

afterEach(() => {
  forget();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

test("our team: an invite answers a link, and an account is switched off after a question", async () => {
  let refused = true;
  const calls = open("/team", {
    "POST /owner/team": () => json({ url: "https://console.test/welcome#T0ken", expires_at: AT }, 201),
    "POST /owner/team/b/off": () => (refused ? ((refused = false), problem(409, "This is the last active account: switch another one on first")) : new Response(null, { status: 204 })),
  });
  const user = userEvent.setup();
  const table = within(await screen.findByRole("table", { name: "Our team" }));
  expect(await table.findByText(/Asha \(you\)/)).toBeDefined();
  expect(table.getByText("Invited")).toBeDefined();
  await expectNoAxeViolations(document.body);

  await user.click(screen.getByRole("button", { name: "Invite a colleague" }));
  await user.type(await screen.findByLabelText(/^Name/), "Dev");
  await user.type(screen.getByLabelText(/^Email/), "dev@zm.demo");
  await user.click(screen.getByRole("button", { name: "Make the link" }));
  const link = within(await screen.findByRole("dialog", { name: "A link for Dev" }));
  expect((link.getByLabelText("Invite link") as HTMLInputElement).value).toBe("https://console.test/welcome#T0ken");
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

  await user.click(screen.getByRole("button", { name: "Change Ben's account" }));
  await user.click(await screen.findByRole("menuitem", { name: "Switch off" }));
  const ask = within(await screen.findByRole("dialog", { name: "Switch off Ben's account?" }));
  expect(calls).not.toContain("POST /owner/team/b/off");
  await user.click(ask.getByRole("button", { name: "Switch off" }));
  expect(await screen.findByText(/last active account/)).toBeDefined();
  await user.click(ask.getByRole("button", { name: "Switch off" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

test("a link sets a password, and its token leaves the address bar", async () => {
  window.history.replaceState(null, "", "/welcome#T0ken");
  const sent: unknown[] = [];
  open("/welcome", { "POST /owner/auth/link": async (r) => (sent.push(await r.json()), json(TOKEN)) }, false);
  expect(window.location.hash).toBe("");
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText(/^New password/), "a-long-enough-password");
  await user.click(screen.getByRole("button", { name: "Set password" }));
  expect(await screen.findByRole("button", { name: /Asha/ })).toBeDefined(); // signed in
  expect(sent).toEqual([{ token: "T0ken", password: "a-long-enough-password" }]);
});

test("a forgotten password gets the same words whoever asks", async () => {
  open("/login", { "POST /owner/auth/forgot": () => json(null, 202) }, false);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("link", { name: "Forgot your password?" }));
  await user.type(await screen.findByLabelText(/^Email/), "asha@zm.demo");
  await user.click(screen.getByRole("button", { name: "Send a link" }));
  expect(await screen.findByText(/If that address has an account/)).toBeDefined();
});

test("one's own password is changed with the current one", async () => {
  const sent: unknown[] = [];
  open("/team", { "POST /owner/me/password": async (r) => (sent.push(await r.json()), json(TOKEN)) });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Asha/ }));
  await user.click(await screen.findByRole("menuitem", { name: "Change password" }));
  await user.type(await screen.findByLabelText(/^Current password/), "the-old-password");
  await user.type(screen.getByLabelText(/^New password/), "a-long-enough-password");
  await user.click(screen.getByRole("button", { name: "Change password" }));
  await waitFor(() => expect(sent).toEqual([{ current: "the-old-password", password: "a-long-enough-password" }]));
});

const STEP = { step: "code", ticket: "t1", secret: null, link: null };

test("signing in asks for the code, and setting it up shows the recovery codes once", async () => {
  const sent: unknown[] = [];
  open(
    "/login?next=/team",
    {
      "POST /owner/auth/login": () => json({ step: "setup", ticket: "t0", secret: "JBSWY3DPEHPK3PXP", link: "otpauth://totp/x" }),
      "POST /owner/auth/code": async (r) => {
        sent.push(await r.json());
        return sent.length === 1 ? problem(403, "That code isn't right. Each one works once: wait for the next") : json({ ...TOKEN, recovery_codes: ["abcd-efgh-ijkl-mnop"] });
      },
    },
    false,
  );
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText(/^Email/), "asha@zm.demo");
  await user.type(screen.getByLabelText(/^Password/), "a-long-enough-password");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByText("JBSW Y3DP EHPK 3PXP")).toBeDefined();
  await expectNoAxeViolations(document.body);
  await user.type(screen.getByLabelText(/^Code/), "000000");
  await user.click(screen.getByRole("button", { name: "Set up and sign in" }));
  expect(await screen.findByText(/That code isn't right/)).toBeDefined();
  await user.type(screen.getByLabelText(/^Code/), "123456");
  await user.click(screen.getByRole("button", { name: "Set up and sign in" }));
  expect(await screen.findByText("abcd-efgh-ijkl-mnop")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "I have kept them" }));
  expect(await screen.findByRole("table", { name: "Our team" })).toBeDefined(); // where sign-in was asked from
  expect(sent).toEqual([{ ticket: "t0", code: "000000" }, { ticket: "t0", code: "123456" }]);
});

test("the code is asked again for what can't be undone; without one nothing is done", async () => {
  const codes: (string | null)[] = [];
  open("/team", {
    "POST /owner/auth/login": () => json(STEP),
    "POST /owner/team/b/second-step/off": (r) => {
      codes.push(r.headers.get("X-Owner-Code"));
      const needed = { type: "about:blank", title: "x", status: 403, detail: "That code isn't right", code: "code_needed", request_id: "r", errors: null };
      return codes.at(-1) === "222222" ? new Response(null, { status: 204 }) : json(needed, 403);
    },
  });
  const user = userEvent.setup();
  const ask = async () => {
    await user.click(await screen.findByRole("button", { name: "Change Ben's account" }));
    await user.click(await screen.findByRole("menuitem", { name: "Lost their phone" }));
    return within(await screen.findByRole("dialog", { name: "Your code, once more" }));
  };
  await user.click((await ask()).getByRole("button", { name: "Cancel" }));
  expect(await screen.findByText("Nothing was done: no code was given.")).toBeDefined();
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  let dialog = await ask();
  await user.type(dialog.getByLabelText(/^Code/), "111111");
  await user.click(dialog.getByRole("button", { name: "Go on" }));
  expect(await screen.findByText("That code isn't right")).toBeDefined();
  dialog = within(await screen.findByRole("dialog", { name: "Your code, once more" }));
  await user.type(dialog.getByLabelText(/^Code/), "222222");
  await user.click(dialog.getByRole("button", { name: "Go on" }));
  expect(await screen.findByText("Their second step is off")).toBeDefined();
  expect(codes).toEqual([null, null, "111111", "222222"]);
});

test("what was done to clients keeps the name of one that is gone", async () => {
  const line = { at: AT, client_id: "x1", name: "Example Retail", slug: "example", by_name: "Ben", detail: "They closed" };
  open("/team/log", { "GET /owner/client-log": () => json([{ ...line, id: 2, what: "deleted", by_name: "The platform", here: false }, { ...line, id: 1, what: "delete_asked", here: false }, { ...line, id: 0, client_id: "x2", name: "Other", what: "published", detail: "v3", here: true }]) });
  const table = within(await screen.findByRole("table", { name: "What was done to clients" }));
  expect(await table.findByText("Deleted for good")).toBeDefined();
  expect(table.getAllByText("(example, gone)")).toHaveLength(2);
  expect(table.getByRole("link", { name: "Other" }).getAttribute("href")).toBe("/clients/x2");
  await expectNoAxeViolations(document.body);
});
