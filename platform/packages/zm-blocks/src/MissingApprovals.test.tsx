// Issue 844: approvals a newer release added to a step a case had already done, where people meet them.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { dayText } from "@zm/ui";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { BlocksApi } from "./api";
import { MissedApproval, WaitsAfter } from "./MissingApprovals";
import { fixtureApi, sampleCase } from "./test";
import { casePage, drawPage, location } from "./test/render";

const PATH = "/app/cases/MX-0001";
const OF_CASE = "GET /app/cases/MX-0001/missing-approvals";
const AT = "2026-12-30T09:00:00Z";

const approval = (over: Record<string, unknown> = {}) => ({
  id: "a1",
  name: "Agreement check: Legal L3 approval",
  status: "open",
  asked: ["Legal · L3"],
  since: AT,
  waits_before: [{ stage: "design", name: "Design", after: ["legal"] }],
  waiting: [],
  by_name: null,
  text: "",
  ...over,
});
const waiting = (over: Record<string, unknown> = {}) => ({
  case_code: "MX-0001",
  business_code: null,
  flow: "store_launch",
  stage: "Design",
  step: "Upload 2D layout",
  needs: ["Agreement check: Legal L3 approval"],
  asked: ["Legal · L3"],
  since: AT,
  ...over,
});
const inbox = (props: Record<string, unknown> = {}) => ({ key: "home", layout: "standard", regions: { main: [{ block: "task_inbox", props }] } });
const onCase = (rows: unknown[]) =>
  drawPage(casePage({ header: [{ block: "case_header", props: {} }] }), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), [OF_CASE]: () => rows as never } });

/** One of the notes, as a step's page shows it. */
function draw(node: React.ReactNode, routes: Parameters<typeof fixtureApi>[0]) {
  const { api } = fixtureApi(routes);
  return renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BlocksApi value={api}>
        <MemoryRouter>{node}</MemoryRouter>
      </BlocksApi>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

test.each([
  ["open, not reached yet", {}, "An approval is missing", [`Asked: Legal · L3, since ${dayText(AT)}.`, "Design can't start without it."]],
  ["open, the case stands there", { waiting: ["Design"] }, "Design waits for an approval", ["Asked: Legal · L3"]],
  ["needed by no stage, at its end", { waits_before: [], waiting: ["Finish"] }, "This site can't finish yet", ["Asked: Legal · L3"]],
  ["needed by no stage, on its way", { waits_before: [] }, "An approval is missing", ["The site goes on, and can't finish without it."]],
  ["refused", { status: "refused", by_name: "Dev Shah", text: "Rent is wrong" }, "An approval is missing", ["Refused by Dev Shah: “Rent is wrong”."]],
  ["nobody asked", { status: "to_choose", asked: [] }, "An approval is missing", ["A client admin has to say who decides."]],
])("the case's page says what it lacks, who has it and what waits: %s", async (_, over, title, lines) => {
  onCase([approval(over)]);
  const notice = await screen.findByRole("alert", { name: title }, { timeout: 5000 });
  expect(within(notice).getByText("Agreement check: Legal L3 approval")).toBeDefined();
  for (const line of lines) expect(notice.textContent).toContain(line);
  await expectNoAxeViolations();
});

test("one the release asks for only from now on says so, and names nobody", async () => {
  onCase([approval({ status: "waived", by_name: null, text: "Only from now on" })]);
  const line = await screen.findByText(/not asked for here/, {}, { timeout: 5000 });
  expect(line.textContent).toContain("Only from now on");
  expect(line.textContent).not.toContain("waived by");
});

test("a waived approval stays on the case's page with who waived it and why", async () => {
  onCase([approval({ status: "waived", by_name: "Asha Rao", text: "Checked on paper" })]);
  expect((await screen.findByText(/waived by Asha Rao/, {}, { timeout: 5000 })).textContent).toContain("Checked on paper");
  expect(screen.queryByRole("alert")).toBeNull();
});

test.each(["table", "cards"])("My work (%s) shows the next step locked, with whom it waits for, and no way to open it", async (view) => {
  drawPage(inbox({ view }), {
    routes: { "GET /app/tasks": () => [], "GET /app/tasks/taken": () => [], "GET /app/cases": () => [], "GET /app/missing-approvals/waiting": () => [waiting()] as never },
  });
  const locked = await screen.findByRole("region", { name: "Waiting for an approval" }, { timeout: 5000 });
  expect(within(locked).getByText("Upload 2D layout")).toBeDefined();
  expect(locked.textContent).toContain(`Opens once Agreement check: Legal L3 approval is given. Asked: Legal · L3, since ${dayText(AT)}.`);
  expect(within(locked).queryByRole("link")).toBeNull();
  expect(within(locked).queryByRole("button")).toBeNull();
  await expectNoAxeViolations();
});

test("with nothing waiting My work has no such list, and one flow's inbox leaves another's out", async () => {
  drawPage(inbox({ flow: "store_launch" }), {
    routes: { "GET /app/tasks": () => [], "GET /app/tasks/taken": () => [], "GET /app/missing-approvals/waiting": () => [waiting({ flow: "kiosk" })] as never },
  });
  await screen.findByText(/caught up|No tasks|Nothing/i);
  expect(screen.queryByRole("region", { name: "Waiting for an approval" })).toBeNull();
});

test("the approver's own request stands out in My work", async () => {
  const request = {
    id: "missing:a1", name: "Agreement check: Legal L3 approval", flow: "store_launch", case_code: "MX-0001", stage: "legal", created: AT, assignee: null, form_key: null,
    priority: 50, kind: "missing_approval", decision: true, on_hold: false, release_version: 5, late: 0,
  };
  drawPage(inbox(), { routes: { "GET /app/tasks": () => [request] as never, "GET /app/tasks/taken": () => [] } });
  expect(await screen.findByText("Approval missing")).toBeDefined();
  expect(screen.getByText("Asked by release v5")).toBeDefined();
  await userEvent.setup().click(screen.getByText("Agreement check: Legal L3 approval"));
  expect(location()).toBe("/app/cases/MX-0001?tab=tasks&task=missing%3Aa1");
});

test("whoever works before a stage that will wait hears it before they send", async () => {
  const routes = { [OF_CASE]: () => [approval(), approval({ id: "a2", status: "waived" })] as never };
  const { unmount } = draw(<WaitsAfter code="MX-0001" stage="legal" />, routes);
  const note = await screen.findByRole("alert", { name: "Design waits for an approval" });
  expect(note.textContent).toContain(`It needs Agreement check: Legal L3 approval. Asked: Legal · L3, since ${dayText(AT)}. You can send your step.`);
  unmount();
  draw(<WaitsAfter code="MX-0001" stage="bd" />, routes); // no stage after this one waits
  await new Promise((r) => setTimeout(r, 50));
  expect(screen.queryByRole("alert")).toBeNull();
});

test("the approver sees why they are asked, every entry with its answers, and what is still owed", async () => {
  const entry = (label: string, rent: number) => ({ label, need: 1, by_name: "Ravi", at: AT, values: { rent } });
  draw(<MissedApproval id="missing:a1">the form</MissedApproval>, {
    "GET /app/missing-approvals/a1": () =>
      ({
        id: "a1", case_code: "MX-0001", business_code: null, flow: "store_launch", stage: "legal", step: "check_ok", name: "Agreement check: Legal L3 approval",
        why: "The approval is new", release_version: 5, status: "open", asked: ["Legal · L3"], chosen: false, waits_before: ["Design"], since: AT,
        entries: [entry("Ground floor", 100), entry("First floor", 90)], labels: { rent: "Rent" }, types: { rent: "number" }, units: {},
        log: [{ status: "open", at: AT, by_name: "Asha Rao", text: "Please look again" }],
        owed: "Fill in the missing details first: Permit number (asked of Legal · L1)",
      }) as never,
  });
  expect((await screen.findByText(/The approval is new/)).textContent).toContain("Release v5 asks for it.");
  const first = screen.getByRole("region", { name: "Ground floor" });
  expect(first.textContent).toContain("Rent: 100");
  expect(screen.getByRole("region", { name: "First floor" }).textContent).toContain("Sent by Ravi");
  expect(screen.getByRole("alert", { name: "Details are missing too" }).textContent).toContain("Permit number (asked of Legal · L1)");
  expect(screen.getByText(/Please look again/)).toBeDefined();
  await expectNoAxeViolations();
});

test("one entry of a list shows its own answers, which the form leaves out", async () => {
  draw(<MissedApproval id="missing:a1">the form</MissedApproval>, {
    "GET /app/missing-approvals/a1": () =>
      ({
        id: "a1", case_code: "MX-0001", business_code: null, flow: "store_launch", stage: "legal", step: "check_ok", name: "Check: Legal L3 approval",
        why: "The approval is new", release_version: 5, status: "open", asked: ["Legal · L3"], chosen: false, waits_before: [], since: AT,
        entries: [{ label: "North shop", need: 2, by_name: "Ravi", at: AT, values: { rent: 100 } }], labels: { rent: "Rent" }, types: { rent: "number" }, units: {}, log: [], owed: null,
      }) as never,
  });
  const shop = await screen.findByRole("region", { name: "North shop" });
  expect(shop.textContent).toContain("Rent: 100");
  expect(shop.textContent).toContain("It lacks 2 approvals, each by another person.");
});

test("without what the approval covers there is no form to approve it with, only a way to load it again", async () => {
  let fails = true;
  draw(<MissedApproval id="missing:a1">the form</MissedApproval>, {
    "GET /app/missing-approvals/a1": () => {
      if (fails) throw new Error("offline");
      return { id: "a1", case_code: "MX-0001", name: "Check: Legal L3 approval", why: "The approval is new", release_version: 5, entries: [], labels: {}, types: {}, units: {}, log: [], owed: null } as never;
    },
  });
  expect((await screen.findByRole("alert")).textContent).toContain("Couldn't load what this approval is about.");
  expect(screen.queryByText("the form")).toBeNull();
  await expectNoAxeViolations();
  fails = false;
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("the form")).toBeDefined();
  expect(screen.getByText("The approval is new. Release v5 asks for it.")).toBeDefined();
});

test("a request that is there no more leaves it to the form to say so", async () => {
  draw(<MissedApproval id="missing:a1">the form</MissedApproval>, {});
  expect(await screen.findByText("the form")).toBeDefined();
  expect(screen.queryByRole("alert")).toBeNull();
});
