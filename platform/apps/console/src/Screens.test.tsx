// The screen check (issue 740): Looks right passes the screen shown, Change something gives the words for the assistant, and
// Publish names what is left with a link each.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { BuildChecks, StepChecks } from "./Checks";
import { ScreenBar, type At, type ScreenOut } from "./Screens";

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const one = (key: string, name: string, state: ScreenOut["state"] = "not yet"): ScreenOut => ({
  screen: key,
  name,
  department: "Legal",
  as: "legal:1",
  members: ["legal:1", "legal:2"],
  roles: ["Legal L1", "Legal L2"],
  state,
  digest: `d-${key}`,
  draft: "one",
  by: state === "looked at" ? "Asha" : null,
  at: state === "looked at" ? "2026-12-31T09:00:00Z" : null,
});
const AT: At = { screen: "page:legal", as: "legal:2", draft: "one" }; // the preview shows it, as the draft is
const LEGAL = one("page:legal", "Legal page");
const FORM = one("step:title_check", "Title check form", "changed since");
const HOME = one("page:home", "Home page", "looked at");

afterEach(() => vi.unstubAllGlobals());

/** The API with these screens; a look answers with it passed, or refuses when `stale`. */
function api(screens: ScreenOut[], stale = false) {
  const looked: unknown[] = [];
  let now = screens;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      if (r.method !== "POST") return json(now);
      const body = (await r.json()) as { screen: string };
      looked.push(body);
      if (stale) return json({ type: "about:blank", title: "x", status: 409, detail: "This screen changed while you were looking at it: look at it once more", request_id: "r", errors: null }, 409);
      now = now.map((s) => (s.screen === body.screen ? { ...s, state: "looked at", by: "Adi", at: "2026-12-31T10:00:00Z" } : s));
      return json(now);
    }),
  );
  return looked;
}
const Where = () => <output data-testid="where">{JSON.stringify([useLocation().pathname, useLocation().state])}</output>;
function draw(props: Partial<Parameters<typeof ScreenBar>[0]> = {}) {
  const gone: string[] = [];
  renderWithZm(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <Routes>
          <Route path="/" element={<ScreenBar clientId={ID} asked={{ screen: "page:legal", as: "legal:2" }} at={AT} block={null} onGo={(s) => gone.push(s.screen)} {...props} />} />
          <Route path="*" element={<Where />} />
        </Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return gone;
}

test("a screen only the rehearsal had is still to look at, and listed for Release to client alone", async () => {
  const looked = api([HOME, one("page:legal", "Legal page", "rehearsed"), FORM]);
  draw();
  expect((await screen.findByRole("status")).textContent).toContain("only the rehearsal had it. 2 of 3 screens left");
  await userEvent.setup().click(screen.getByRole("button", { name: "Looks right" }));
  await waitFor(() => expect(looked).toHaveLength(1));
});

test("a screen the preview couldn't open can't be passed, and Next screen goes past it", async () => {
  api([HOME, LEGAL, FORM]);
  const gone = draw({ at: { screen: null, as: "legal:2", draft: "one" } });
  expect(await screen.findByText("Look at every screen before you publish")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Looks right" })).toBeNull();
  await userEvent.setup().click(screen.getByRole("button", { name: "Next screen" }));
  expect(gone).toEqual(["step:title_check"]); // not the same one again
});

test("Looks right passes the screen shown as it was seen, for everyone who sees the same, then on to the next", async () => {
  const looked = api([HOME, LEGAL, FORM]);
  const gone = draw(); // opened as Legal L2, who sees what Legal L1 does
  const user = userEvent.setup();
  expect(await screen.findByText("Legal page, as Legal L1, Legal L2")).toBeDefined();
  expect(screen.getByRole("status").textContent).toBe("Nobody has looked at it yet. 2 of 3 screens left to look at.");
  await expectNoAxeViolations();
  await user.click(screen.getByRole("button", { name: "Looks right" }));
  await waitFor(() => expect(screen.getByRole("status").textContent).toMatch(/^Looked at by Adi, .+ 1 of 3 screens left to look at\.$/));
  expect(looked).toEqual([{ screen: "page:legal", digest: "d-page:legal" }]);
  expect(screen.getByRole("button", { name: "Looks right" })).toHaveProperty("disabled", true);
  await user.click(screen.getByRole("button", { name: "Next screen" }));
  expect(gone).toEqual(["step:title_check"]);
});

test("a screen that changed while it was looked at isn't passed", async () => {
  api([LEGAL], true);
  draw();
  await userEvent.setup().click(await screen.findByRole("button", { name: "Looks right" }));
  expect(await screen.findByText(/changed while you were looking at it/)).toBeDefined();
  expect(screen.getByRole("status").textContent).toContain("Nobody has looked at it yet");
});

test.each([
  ["it says what it shows", null, "Legal page, as Legal L1, Legal L2"],
  ["it has drawn the last edit", { ...AT, draft: "zero" }, "Legal page, as Legal L1, Legal L2"],
  ["everything on it has come", { ...AT, draft: null }, "Legal page, as Legal L1, Legal L2"],
])("Looks right waits until %s", async (_, at, title) => {
  api([LEGAL]);
  draw({ at });
  expect(await screen.findByText(title)).toBeDefined();
  expect(screen.getByRole("button", { name: "Looks right" })).toHaveProperty("disabled", true);
  expect(screen.getByRole("status").textContent).toContain("Waiting for the preview to draw it");
});

test("the bar is about the screen in the preview, not the one the link opened", async () => {
  const looked = api([LEGAL, FORM]);
  draw({ at: { ...AT, screen: "step:title_check" } }); // the person followed a link inside the preview
  expect(await screen.findByText("Title check form, as Legal L1, Legal L2")).toBeDefined();
  await userEvent.setup().click(screen.getByRole("button", { name: "Looks right" }));
  await waitFor(() => expect(looked).toEqual([{ screen: "step:title_check", digest: "d-step:title_check" }]));
});

test.each([{ ...AT, screen: null }, { ...AT, as: "design:1" }])("with something else in the preview there is nothing to pass", async (at) => {
  api([LEGAL]);
  draw({ at });
  expect(await screen.findByText("Look at every screen before you publish")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Looks right" })).toBeNull();
});

test("Change something gives the screen, the block and the wish, to copy or to send from the chat here", async () => {
  api([LEGAL, FORM]);
  draw({ block: "Legal page, side, 2nd: Due diligence results (case_chart)" });
  const user = userEvent.setup();
  const copied = vi.spyOn(navigator.clipboard, "writeText");
  await user.click(await screen.findByRole("button", { name: "Change something" }));
  expect(screen.getByRole("button", { name: "Copy for the assistant" })).toHaveProperty("disabled", true); // nothing asked yet
  await user.type(screen.getByRole("textbox", { name: "What should change?" }), "Move this to the top");
  await expectNoAxeViolations();
  const said = "Legal page, as Legal L1, Legal L2. Legal page, side, 2nd: Due diligence results (case_chart). Move this to the top";
  await user.click(screen.getByRole("button", { name: "Copy for the assistant" }));
  expect(copied).toHaveBeenCalledWith(said);
  await user.click(screen.getByRole("button", { name: "Write it in the chat here" }));
  expect(JSON.parse(screen.getByTestId("where").textContent ?? "")).toEqual([`/clients/${ID}`, { say: said }]);
});

test("opened without a screen it starts at the first one left; with none left it says so", async () => {
  api([HOME, FORM]);
  const gone = draw({ asked: { screen: null, as: null }, at: null });
  await userEvent.setup().click(await screen.findByRole("button", { name: "Start" }));
  expect(gone).toEqual(["step:title_check"]);
});

test("Publish names the screens left with their links, and a person may still pass them with a reason", async () => {
  api([HOME, LEGAL, FORM]);
  const check = { rule: "screens_seen", title: "Screens nobody looked at", phase: 6, phase_name: "Views", stops: true, passable: true, problems: ["a", "b"], seen: "s", passed: [] };
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <StepChecks clientId={ID} step="publish" checks={[check]} />
    </QueryClientProvider>,
  );
  const list = within(await screen.findByRole("list", { name: "Screens nobody looked at" }));
  const links = await list.findAllByRole("link");
  expect(links.map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
    ["Legal page", `/clients/${ID}/preview?open=page%3Alegal&as=legal%3A1`],
    ["Title check form", `/clients/${ID}/preview?open=step%3Atitle_check&as=legal%3A1`],
  ]);
  expect(list.getByText(/changed since somebody looked/)).toBeDefined();
  expect(screen.getByRole("button", { name: "Pass: Screens nobody looked at" })).toBeDefined();
  await expectNoAxeViolations();
});

test("Build checks links to them too", async () => {
  const check = { rule: "screens_seen", title: "Screens nobody looked at", phase: 6, phase_name: "Views", stops: true, passable: true, problems: ["a"], seen: "s", passed: [] };
  vi.stubGlobal("fetch", vi.fn(async (r: Request) => (r.url.includes("/draft/screens") ? json([HOME, LEGAL]) : json({ checks: [check], settings: [] }))));
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BuildChecks clientId={ID} />
    </QueryClientProvider>,
  );
  expect((await screen.findByRole("link", { name: "Legal page" })).getAttribute("href")).toContain("/preview?open=page%3Alegal");
  expect(screen.queryByRole("link", { name: "Home page" })).toBeNull();
});
