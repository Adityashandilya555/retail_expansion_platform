// The live preview (issue 740): the frame's address, the tokens it is handed while the view is open, and from whom a
// message is taken.
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ConsoleApp } from "./App";
import { forget } from "./session";

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const WEB = "http://localhost:5173";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const PEOPLE = [{ key: "bd:1", label: "BD L1" }, { key: "initiator", label: "Initiator only" }];
const SCREENS = ["legal", "design"].map((d) => ({ screen: `page:${d}`, name: `${d} page`, department: d, as: `${d}:1`, members: [`${d}:1`], roles: [`${d} L1`], state: "not yet", digest: d, draft: "one", by: null, at: null }));
const problem = (status: number, detail: string) => json({ type: "about:blank", title: "x", status, detail, request_id: "r", errors: null }, status);

beforeEach(() => void vi.useFakeTimers({ shouldAdvanceTime: true }));
afterEach(() => {
  vi.useRealTimers();
  forget();
  vi.unstubAllGlobals();
});
const lettime = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

/** Opens the view; `token` answers each asking with the next number. */
function open(query: string, token: (n: number) => Response = (n) => json({ access_token: `t${n}`, token_type: "bearer", expires_in: 900 }), signedIn = true, people = () => json(PEOPLE)) {
  const asked: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname;
      if (path === "/owner/auth/refresh") return signedIn ? json({ access_token: "o1", token_type: "bearer", expires_in: 90_000 }) : problem(401, "Sign in again");
      if (path === "/owner/me") return json({ id: "o", email: "adi@zm.demo", name: "Adi" });
      if (path.endsWith("/preview/personas")) return people();
      if (path === `/owner/clients/${ID}/preview-token`) {
        asked.push(await r.json());
        return token(asked.length);
      }
      if (path.endsWith("/draft/screens")) return json(SCREENS);
      return problem(404, "x");
    }),
  );
  render(
    <MemoryRouter initialEntries={[`/clients/${ID}/preview${query}`]}>
      <ConsoleApp />
    </MemoryRouter>,
  );
  return asked;
}
const frame = async () => (await screen.findByTitle("Live preview")) as HTMLIFrameElement;

test("opens the screen and role of the link, and hands the frame a new token before the old one ends", async () => {
  const asked = open("?open=page:legal&as=legal:2");
  const shown = await frame();
  expect(shown.src).toBe(`${WEB}/preview?as=legal%3A2&open=page%3Alegal#t1`);
  const handed = vi.spyOn(shown.contentWindow as Window, "postMessage");
  await lettime(770_000);
  expect(handed).not.toHaveBeenCalled();
  await lettime(20_000);
  expect(handed.mock.calls).toEqual([[{ type: "zm:preview-token", token: "t2" }, WEB]]); // to the client app's address alone
  expect(shown.src).toContain("#t1"); // the frame isn't loaded again
  await lettime(3_600_000 - 790_000);
  expect(handed.mock.calls.length).toBeGreaterThanOrEqual(4); // an hour later it still goes on
  expect(asked[0]).toEqual({ as: { memberships: [{ department: "legal", level: 2, region: null }], roles: [] }, renew: true });

  const before = asked.length;
  cleanup(); // closed: nothing renews it
  await lettime(3_600_000);
  expect(asked).toHaveLength(before);
});

test("a frame whose preview ended gets a token at once; a message from anywhere else is ignored", async () => {
  const asked = open("?as=initiator");
  const shown = await frame();
  expect(shown.src).toBe(`${WEB}/preview?as=initiator#t1`);
  const say = (origin: string, source: Window | null) => act(() => void window.dispatchEvent(new MessageEvent("message", { data: { type: "zm:preview-ended" }, origin, source })));
  say("https://elsewhere.example", shown.contentWindow);
  say(WEB, window);
  await lettime(500);
  expect(asked).toHaveLength(1);
  const handed = vi.spyOn(shown.contentWindow as Window, "postMessage");
  say(WEB, shown.contentWindow);
  await waitFor(() => expect(handed).toHaveBeenCalledWith({ type: "zm:preview-token", token: "t2" }, WEB));
});

test("a link that names nobody opens as whoever sees the screen", async () => {
  const first = { key: "legal:1", label: "Legal L1" }; // what the API puts first, asked for that screen
  open("?open=page:legal", undefined, true, () => json([first, ...PEOPLE]));
  expect((await frame()).src).toBe(`${WEB}/preview?as=legal%3A1&open=page%3Alegal#t1`);
  expect(vi.mocked(fetch).mock.calls.some(([r]) => (r as Request).url.endsWith("/preview/personas?screen=page%3Alegal"))).toBe(true);
});

test("a client app that never takes a token is set up wrong: says what to set", async () => {
  open("?as=legal:1");
  const shown = await frame();
  await lettime(785_000); // the next token is sent
  expect(screen.queryByText(/VITE_CONSOLE_URL/)).toBeNull();
  await lettime(11_000);
  expect(screen.getByRole("alert").textContent).toContain(`VITE_CONSOLE_URL has to be ${window.location.origin}`);
  const taken = () => act(() => void window.dispatchEvent(new MessageEvent("message", { data: { type: "zm:preview-token-taken" }, origin: WEB, source: shown.contentWindow })));
  await taken();
  expect(screen.queryByRole("alert")).toBeNull();
  await lettime(780_000);
  await taken(); // answered in time: nothing is said
  await lettime(20_000);
  expect(screen.queryByRole("alert")).toBeNull();
});

test("says why while there is nothing to show, and opens by itself once there is", async () => {
  open("?as=legal:1", (n) => (n === 1 ? problem(422, "The draft has no flow yet") : json({ access_token: "ok", token_type: "bearer", expires_in: 900 })));
  expect(await screen.findByText(/The draft has no flow yet/)).toBeDefined();
  expect(screen.queryByTitle("Live preview")).toBeNull();
  await expectNoAxeViolations(); // here: axe can't look into a frame in jsdom
  await lettime(6000);
  expect((await frame()).src).toContain("#ok");
});

test("a signed-out owner signs in first and comes back to that screen", async () => {
  open("?open=step:title_check&as=legal:1", undefined, false);
  expect(await screen.findByRole("button", { name: "Sign in" })).toBeDefined();
  expect(screen.queryByTitle("Live preview")).toBeNull();
});

test("draws the page at a phone's width too", async () => {
  open("?as=legal:1");
  const shown = await frame();
  await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole("radio", { name: "Phone" }));
  await waitFor(() => expect(shown.width).toBe("390"));
});

test("goes on past the token's end as the same person while a half-made edit leaves nobody to name", async () => {
  let drawn = true;
  const asked = open("?as=initiator", undefined, true, () => (drawn ? json(PEOPLE) : problem(422, "The draft has no flow yet")));
  const shown = await frame();
  const handed = vi.spyOn(shown.contentWindow as Window, "postMessage");
  drawn = false;
  await lettime(800_000);
  expect(handed).toHaveBeenCalledWith({ type: "zm:preview-token", token: "t2" }, WEB);
  expect(asked[1]).toEqual(asked[0]);
});

test("a draft with nobody in it says so", async () => {
  open("", undefined, true, () => json([]));
  expect(await screen.findByText(/nobody to preview it as yet/)).toBeDefined();
});

test("the block pressed in the frame is what Change something is about, and Next screen opens another as its own role", async () => {
  const asked = open("?open=page:legal&as=legal:1");
  const shown = await frame();
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  await user.click(await screen.findByRole("button", { name: "Change something" }));
  const say = (said: unknown, source: Window | null) => act(() => void window.dispatchEvent(new MessageEvent("message", { data: { type: "zm:preview-block", said }, origin: WEB, source })));
  say("from elsewhere", window);
  say({ not: "text" }, shown.contentWindow);
  expect(screen.queryByText(/^About:/)).toBeNull();
  say("legal page, main, 1st: task_inbox", shown.contentWindow);
  expect(await screen.findByText("About: legal page, main, 1st: task_inbox")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Next screen" }));
  await waitFor(async () => expect((await frame()).src).toContain("/preview?as=design%3A1&open=page%3Adesign#"));
  expect(asked.at(-1)).toEqual({ as: { memberships: [{ department: "design", level: 1, region: null }], roles: [] }, renew: true });
  expect(await screen.findByText("design page, as design L1")).toBeDefined();
  expect(screen.queryByRole("textbox", { name: "What should change?" })).toBeNull();
});

test("the bar follows what the frame says it shows, and Next screen loads a new frame", async () => {
  open("?open=page:legal&as=legal:1");
  const shown = await frame();
  const say = (data: unknown, source: Window | null = shown.contentWindow) => act(() => void window.dispatchEvent(new MessageEvent("message", { data, origin: WEB, source })));
  const right = await screen.findByRole("button", { name: "Looks right" });
  const at = { type: "zm:preview-at", screen: "page:legal", as: "legal:1", draft: "one" };
  say(at, window); // from elsewhere
  expect(right).toHaveProperty("disabled", true);
  say(at);
  expect(right).toHaveProperty("disabled", false);
  say({ ...at, screen: "page:design", as: "design:1" });
  expect(await screen.findByText("design page, as design L1")).toBeDefined();
  await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole("button", { name: "Next screen" }));
  await waitFor(() => expect(screen.getByTitle("Live preview")).not.toBe(shown)); // the link's own screen, left through the menu
  expect(screen.getByText("legal page, as legal L1")).toBeDefined();
  expect(screen.getByRole("button", { name: "Looks right" })).toHaveProperty("disabled", true);
});
