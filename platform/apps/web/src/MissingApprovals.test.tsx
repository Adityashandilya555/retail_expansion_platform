// Needs attention → "Approval missing" (issue 844), as a client admin.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { MissingApprovals } from "./MissingApprovals";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const NAME = "Agreement check: Legal L3 approval";

const ENTRY = { label: null, need: 1, by_name: "Ravi", at: "2026-12-30T09:00:00Z", values: {} };
const listed = (n: number, over: Record<string, unknown> = {}, request: Record<string, unknown> = {}) => ({
  cause: "to_choose",
  working_days: 0,
  now: [],
  ...over,
  request: {
    id: `a${n}`, case_code: `MX-000${n}`, business_code: null, flow: "launch", stage: "legal", step: "check_ok", name: NAME, why: "The approval is new", release_version: 5,
    status: "to_choose", asked: ["Legal · L3"], chosen: false, waits_before: ["Fit-out"], since: "2026-12-30T09:00:00Z", entries: [ENTRY], labels: {}, types: {}, units: {}, log: [], owed: null, ...request,
  },
});

function draw(rows: unknown[], answers: Record<string, (body: unknown) => unknown> = {}) {
  const sent: { path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname;
      if (r.method === "GET") return json(path === "/app/admin/attention/missing-approvals" ? rows : []);
      const body: unknown = JSON.parse(await r.clone().text());
      sent.push({ path: path.replace("/app/admin/missing-approvals/", ""), body });
      return json(answers[path.split("/").pop() ?? ""]?.(body) ?? (body as { ids: string[] }).ids.map((id) => ({ id, case_code: null, problem: null })));
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <MissingApprovals />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { sent, user: userEvent.setup() };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("one entry per approval and release, its sites ticked, with why each is listed", async () => {
  const { user } = draw([
    listed(1, { now: ["Design", "Legal"] }),
    listed(2, { cause: "refused" }, { status: "refused", log: [{ status: "refused", at: "2026-12-30T09:00:00Z", by_name: "Dev Shah", text: "Rent is wrong" }] }),
    listed(3, { cause: "late", working_days: 6 }, { status: "open", waits_before: [] }),
    listed(4, {}, { step: "site_ok", name: "Site visit: BD L2 approval" }),
  ]);
  await user.click(await screen.findByRole("button", { name: /Agreement check: Legal L3 approval.*3 sites/ }));
  const sites = screen.getByRole("group", { name: "Sites" });
  expect(within(sites).getAllByRole("checkbox").map((c) => (c as HTMLInputElement).checked)).toEqual([true, true, true]);
  expect(sites.textContent).toContain("Nobody has been asked. The release names Legal · L3.Now in Design and Legal. Needed before Fit-out");
  expect(sites.textContent).toContain("Refused by Dev Shah: “Rent is wrong”");
  expect(sites.textContent).toContain("Asked of Legal · L3, waiting 6 working days.Waiting. Needed before the site finishes");
  expect(screen.getByRole("button", { name: /Site visit: BD L2 approval.*1 site/ })).toBeDefined();
  await expectNoAxeViolations();
});

test("says when there is nothing to approve: the step was never done", async () => {
  const { user } = draw([
    listed(1, {}, { asked: [], entries: [] }),
    listed(2, {}, { asked: [] }),
  ]);
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  expect(screen.getByText(/Its step was never done, so there is nothing to approve/)).toBeDefined();
  expect(screen.getByText(/the release names nobody who can/)).toBeDefined();
});

test("asks whom the release names, for the ticked sites only; one the API refuses stays with why", async () => {
  const { sent, user } = draw([listed(1), listed(2), listed(3)], {
    ask: () => [{ id: "a1", case_code: "MX-0001", problem: null }, { id: "a3", case_code: "MX-0003", problem: "They did this work, or approved another step of it: pick someone else" }],
  });
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  await user.click(screen.getByRole("checkbox", { name: "MX-0002" }));
  await user.click(screen.getByRole("button", { name: "Ask Legal · L3" }));
  await waitFor(() => expect(sent).toEqual([{ path: "ask", body: { ids: ["a1", "a3"] } }]));
  expect((await screen.findByRole("alert", { name: "Not done" })).textContent).toContain("MX-0003: They did this work, or approved another step of it: pick someone else");
});

test("asks another level or person; who did the work can't be picked and says why", async () => {
  const { sent, user } = draw([listed(1)], {
    choices: () => ({
      groups: [{ department: "legal", level: 2, role: null, label: "Legal L2", people: 2 }, { department: null, level: null, role: "cfo", label: "CFO", people: 1 }],
      people: [
        { id: "u1", name: "Ravi", email: "ravi@x.test", why_not: "They did this work, or approved another step of it" },
        { id: "u2", name: "Dev", email: "dev@x.test", why_not: null },
      ],
    }),
  });
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  await user.click(screen.getByRole("button", { name: `Ask another level or person: ${NAME}` }));
  const dialog = await screen.findByRole("dialog", { name: `Ask for ${NAME}` });
  expect((within(dialog).getByRole("button", { name: "Ask" }) as HTMLButtonElement).disabled).toBe(true);
  const pick = async (name: string) => {
    await user.click(within(dialog).getByRole("combobox", { name: "Ask" }));
    await user.click(await screen.findByRole("option", { name, hidden: true }));
  };
  await user.click(await within(dialog).findByPlaceholderText("Choose a level, a role or a person"));
  expect(screen.getByRole("option", { name: "Ravi: They did this work, or approved another step of it", hidden: true }).hasAttribute("data-combobox-disabled")).toBe(true);
  await user.keyboard("{Escape}");
  await pick("CFO (1)");
  await user.click(within(dialog).getByRole("button", { name: "Ask" }));
  await waitFor(() => expect(sent.filter((s) => s.path === "ask").map((s) => s.body)).toEqual([{ ids: ["a1"], to: { role: "cfo" } }]));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

test("goes on without it only with a reason", async () => {
  const { sent, user } = draw([listed(1), listed(2)]);
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  await user.click(screen.getByRole("button", { name: `Go on without it: ${NAME}` }));
  const dialog = await screen.findByRole("dialog", { name: `Go on without ${NAME}` });
  const go = within(dialog).getByRole("button", { name: "Go on without it" }) as HTMLButtonElement;
  await user.type(within(dialog).getByLabelText(/Reason/), "  ");
  expect(go.disabled).toBe(true);
  await user.type(within(dialog).getByLabelText(/Reason/), "Checked on paper");
  await expectNoAxeViolations(document.body);
  await user.click(go);
  await waitFor(() => expect(sent).toEqual([{ path: "waive", body: { ids: ["a1", "a2"], reason: "Checked on paper" } }]));
});

test("nothing to do says so, and nothing ticked can't be sent", async () => {
  draw([]);
  expect(await screen.findByText("No missing approval needs you.")).toBeDefined();
  cleanup();
  const { user } = draw([listed(1)]);
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  await user.click(screen.getByRole("checkbox", { name: "MX-0001" }));
  for (const name of ["Ask Legal · L3", `Ask another level or person: ${NAME}`, `Go on without it: ${NAME}`]) expect((screen.getByRole("button", { name }) as HTMLButtonElement).disabled).toBe(true);
});

test("the button doesn't name someone a client admin chose: it asks whom the release names", async () => {
  const { user } = draw([listed(1, { cause: "refused" }, { status: "refused", asked: ["Priya"], chosen: true })]);
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  expect(screen.queryByRole("button", { name: "Ask Priya" })).toBeNull();
  expect(screen.getByRole("button", { name: "Ask whom the release names" })).toBeDefined();
});

test("more sites than the API takes at once go in several calls", async () => {
  const { sent, user } = draw(Array.from({ length: 150 }, (_, i) => listed(i)));
  await user.click(await screen.findByRole("button", { name: /Agreement check/ }));
  await user.click(screen.getByRole("button", { name: "Ask Legal · L3" }));
  await waitFor(() => expect(sent.map((s) => (s.body as { ids: string[] }).ids.length)).toEqual([100, 50]));
  expect(screen.queryByRole("alert", { name: "Not done" })).toBeNull();
});
