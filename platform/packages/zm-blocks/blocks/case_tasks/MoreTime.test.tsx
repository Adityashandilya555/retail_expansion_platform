import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { problem, sampleCase, sampleTask } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

// issue 720: more time for an open step
const PATH = "/app/cases/MX-0001?tab=tasks&task=t-dd";
const page = casePage({ tasks: [{ block: "case_tasks", props: {} }] });
const CASE = "GET /app/cases/MX-0001";
const TIME = "GET /app/tasks/t-dd/more-time";
const PREVIEW = "GET /app/tasks/t-dd/more-time/preview";

const line = { task: "t-dd", name: "Fill DD checklist", item: null, holder: { state: "person", name: "Omar", user_id: "u-o", departments: [] }, own_department: true, due: "2026-12-18T18:29:00Z", due_hidden: false, more_time: "t-dd" };
const withTime = () => sampleCase({ open_steps: [line] } as unknown as Parameters<typeof sampleCase>[0]);
const time = { due: "2026-12-18T18:29:00Z", ending: "2026-12-20T18:29:00Z", ending_does: "close_case", why_not: null, may: true, left: 3, skip_days_off: true, on_hold: false, agreed: null, request: null };
const preview = { due: "2026-12-23T18:29:00Z", days: 3, ending: "2026-12-25T18:29:00Z", ending_does: "close_case", gives: true, deciders: [], handed_on: false, moves_with_hold: false };
const request = { id: "r1", by_name: "Omar", mine: false, reason: "landlord is travelling", due: "2026-12-23T18:29:00Z", days: 5, answer_by: "2026-12-18T09:00:00Z", may_answer: true };

const routes = (more: Record<string, unknown>) => ({ [CASE]: withTime, "GET /app/tasks/t-dd": () => sampleTask, ...more }) as NonNullable<Parameters<typeof drawPage>[1]>["routes"];

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("the exact date and ending show before anyone confirms; then the step says who agreed and why", async () => {
  let now: unknown = time;
  let sent: unknown;
  const asked: string[] = [];
  drawPage(page, {
    path: PATH,
    routes: routes({
      [TIME]: () => now,
      [PREVIEW]: (r: Request) => (asked.push(new URL(r.url).search), preview),
      "POST /app/tasks/t-dd/more-time": async (r: Request) => {
        sent = await r.json();
        now = { ...time, due: preview.due, agreed: { due: preview.due, was: time.due, by_name: "Meena", reason: "landlord is travelling", checking: false } };
        return { state: "done", due: preview.due, deciders: [] };
      },
    }),
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "More time for Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog", { name: "More time for Fill DD checklist" });
  const give = await within(dialog).findByRole("button", { name: "Give more time" });
  expect(within(dialog).getByText(/You can give 3 days more yourself/)).toBeDefined();
  // the step counts working days: so does the choice, to begin with
  expect((within(dialog).getByRole("checkbox", { name: "Don't count weekends and holidays" }) as HTMLInputElement).checked).toBe(true);
  await user.type(within(dialog).getByRole("textbox", { name: "Why" }), "landlord is travelling");
  expect((give as HTMLButtonElement).disabled).toBe(true); // no date yet
  await user.type(within(dialog).getByRole("spinbutton", { name: "Days from today" }), "3");
  await within(dialog).findByText(/New due date/);
  const says = within(dialog).getByRole("status");
  expect(says.textContent).toMatch(/New due date: .*23.* \(3 days more\)/);
  expect(says.textContent).toMatch(/If it isn't done by .*(25|26).*, the case is closed/);
  expect(asked.at(-1)).toBe("?days=3&skip_days_off=true");
  await expectNoAxeViolations(dialog);
  await user.click(give);
  await waitFor(() => expect(sent).toEqual({ days: 3, skip_days_off: true, reason: "landlord is travelling" }));
  expect(await screen.findByText(/^Due .*, was .*\. Agreed by Meena: landlord is travelling$/)).toBeDefined();
});

test("more than I may give is asked of whoever may, by name; a date that can't be says why", async () => {
  drawPage(page, {
    path: PATH,
    routes: routes({
      [TIME]: () => time,
      [PREVIEW]: (r: Request) => (r.url.includes("days=1&") ? problem(422, [{ path: "/days", message: "Pick a date after the one it is due now" }]) : { ...preview, gives: false, deciders: ["Meena", "Ravi"] }),
      "POST /app/tasks/t-dd/more-time": () => ({ state: "asked", due: preview.due, deciders: ["Meena", "Ravi"] }),
    }),
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "More time for Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog");
  const days = await within(dialog).findByRole("spinbutton", { name: "Days from today" });
  await user.type(days, "1");
  expect(await within(dialog).findByText("Pick a date after the one it is due now")).toBeDefined();
  await user.clear(days);
  await user.type(days, "9");
  expect(await within(dialog).findByText("Meena or Ravi will be asked to decide.")).toBeDefined();
  await user.type(within(dialog).getByRole("textbox", { name: "Why" }), "two visits left");
  await user.click(within(dialog).getByRole("button", { name: "Ask for more time" }));
  expect(await screen.findByText(/Meena or Ravi will answer/)).toBeDefined();
});

test("a request is answered from the step; a no needs a reason", async () => {
  const sent: unknown[] = [];
  drawPage(page, {
    path: PATH,
    routes: routes({
      [TIME]: () => ({ ...time, request }),
      "POST /app/more-time/r1/answer": async (r: Request) => (sent.push(await r.json()), { state: "refused", due: time.due, deciders: [] }),
    }),
  });
  const user = userEvent.setup();
  expect(await screen.findByText(/Omar asked for more time, until .*: landlord is travelling/)).toBeDefined();
  // its real ending has gone by while the step waits: no date then
  expect(screen.getByText(/^Waits for an answer until .*18 Dec.*\. Without more time, the case is closed\.$/)).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Answer about more time for Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog");
  await user.click(await within(dialog).findByText("No"));
  const send = within(dialog).getByRole("button", { name: "Send answer" }) as HTMLButtonElement;
  expect(send.disabled).toBe(true);
  await user.type(within(dialog).getByRole("textbox", { name: "Why not" }), "the offer ends Friday");
  await user.click(send);
  await waitFor(() => expect(sent).toEqual([{ yes: false, note: "the offer ends Friday" }]));
});

test("who decides on a step they can't open answers it from the case page", async () => {
  drawPage(page, {
    path: "/app/cases/MX-0001?tab=tasks",
    routes: { [CASE]: () => sampleCase({ open_steps: [{ ...line, task: null }] } as unknown as Parameters<typeof sampleCase>[0]), [TIME]: () => ({ ...time, request }) } as NonNullable<Parameters<typeof drawPage>[1]>["routes"],
  });
  const user = userEvent.setup();
  const others = await screen.findByRole("table", { name: "Other open steps" });
  await user.click(within(others).getByRole("button", { name: "More time for Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog");
  expect(await within(dialog).findByRole("button", { name: "Send answer" })).toBeDefined();
  expect(within(dialog).queryByText(/That is answered first/)).toBeNull();
});

test("another date beyond what I may give can't be sent", async () => {
  let gives = false;
  drawPage(page, { path: PATH, routes: routes({ [TIME]: () => ({ ...time, request }), [PREVIEW]: () => ({ ...preview, gives }) }) });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Answer about more time for Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog");
  await user.click(await within(dialog).findByText("Another date"));
  await user.type(within(dialog).getByRole("spinbutton", { name: "Days from today" }), "9");
  expect(await within(dialog).findByText("That is more than you can give. Pick an earlier date.")).toBeDefined();
  const send = within(dialog).getByRole("button", { name: "Send answer" }) as HTMLButtonElement;
  expect(send.disabled).toBe(true);
  gives = true;
  await user.clear(within(dialog).getByRole("spinbutton", { name: "Days from today" }));
  await user.type(within(dialog).getByRole("spinbutton", { name: "Days from today" }), "2");
  await waitFor(() => expect(send.disabled).toBe(false));
});

test("who decides is a whole level: a few names, and how many more", async () => {
  const deciders = ["Asha", "Meena", "Omar", "Ravi", "Zoya"];
  drawPage(page, { path: PATH, routes: routes({ [TIME]: () => time, [PREVIEW]: () => ({ ...preview, gives: false, deciders }) }) });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "More time for Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(await within(dialog).findByRole("spinbutton", { name: "Days from today" }), "9");
  expect(await within(dialog).findByText("Asha or Meena or Omar or 2 others will be asked to decide.")).toBeDefined();
});

test("a step due on a date field points to that date", async () => {
  drawPage(page, { path: PATH, routes: routes({ [TIME]: () => ({ ...time, why_not: "This step is due on the date “Visit”. Correct that date instead" }) }) });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  expect(screen.queryByRole("button", { name: /^More time/ })).toBeNull();
});
