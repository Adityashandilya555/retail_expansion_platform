// Issue 693: a step's answers on their way, whatever becomes of the page that sent them.
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { fixtureApi, problem, sampleCase, sampleTask } from "../../src/test";
import { casePage, drawPage, follow, location } from "../../src/test/render";
import { GONE } from "../../src/cases";
import { senderOf, stopSending } from "../../src/sender";
import { LOOK_MS } from "./StepForm";

const page = casePage({ tasks: [{ block: "case_tasks", props: {} }] });
const path = "/app/cases/MX-0001?tab=tasks&task=t-dd";
const committed = { submission_id: "s1", status: "committed", case_id: "c-1", release_version: 1, message: null };
const held = (changes: object = {}) => ({ ...sampleTask, task: { ...sampleTask.task, assignee: "u-l1", assignee_name: "Asha Rao" }, ...changes });
const yes = async () => within(await screen.findByRole("radiogroup", { name: "Title document clear" })).getByRole<HTMLInputElement>("radio", { name: "Yes" });
let version = 0;
const saves = {
  "GET /app/tasks/t-dd": () => held(),
  "PATCH /app/tasks/t-dd/draft": () => ({ version: ++version, visible: true, saved_at: null, saved_by_name: null, fields: {}, files: [] }),
};
/** Whether the browser would ask before closing the page. */
const asks = () => !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
const lookAgain = () => act(async () => void window.dispatchEvent(new Event("visibilitychange")));

/** The step's page; each submit waits for `answers` to be given one. */
function draw(more: Parameters<typeof fixtureApi>[0] = {}) {
  const sent: { key: string | null; body: unknown }[] = [];
  const waiting: ((answer: unknown) => void)[] = [];
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent.push({ key: r.headers.get("Idempotency-Key"), body: await r.json() });
        const answer = await new Promise((done) => waiting.push(done));
        if (answer instanceof Error) throw answer;
        return answer;
      },
      ...more,
    },
  });
  const answer = async (said: unknown) => {
    await waitFor(() => expect(waiting.length).toBeGreaterThan(0));
    await act(async () => waiting.shift()?.(said));
  };
  return { sent, answer, calls };
}
const lost = new TypeError("Failed to fetch");
const user = userEvent.setup();
const press = async () => {
  await user.click(await yes());
  await user.click(screen.getByRole("button", { name: "Submit" }));
};

afterEach(() => void vi.useRealTimers());

test("closing the page asks first from the press until the answer is known, and not after", async () => {
  const { answer } = draw();
  await yes();
  expect(asks()).toBe(false);
  await press();
  expect(asks()).toBe(true);
  await answer(lost);
  expect(await screen.findByText(/^Weak connection/)).toBeDefined();
  expect(asks()).toBe(true);
  await answer(committed);
  expect(await screen.findByText("Fill DD checklist is done.")).toBeDefined();
  await waitFor(() => expect(asks()).toBe(false));
});

test("closing the page asks first after an error that doesn't say whether they arrived, and over a question", async () => {
  const { answer } = draw();
  await press();
  await answer(problem(500));
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "Submit" }).disabled).toBe(false));
  expect(asks()).toBe(true);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  const changed = [{ field: "dd_title_doc", label: "Title document clear", saved: false, yours: true, by_name: "Dev", at: "2026-12-29T09:00:00Z", seen: 9 }];
  await answer(Response.json({ title: "x", status: 409, detail: "x", errors: null, code: "value_changed", changed }, { status: 409 }));
  expect(await screen.findByText("Changed since you opened this step")).toBeDefined();
  expect(asks()).toBe(true);
  await user.click(screen.getByRole("button", { name: "Go back" }));
});

test("closing the page asks first while something typed isn't saved", async () => {
  draw(saves);
  await user.click(await yes());
  expect(asks()).toBe(true);
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(asks()).toBe(false));
});

test("leaving the page while it is sent: one submit, its outcome is told, and nobody is taken back", async () => {
  const { sent, answer } = draw();
  await press();
  await answer(lost);
  follow("/app/other");
  expect(asks()).toBe(true);
  follow(path);
  expect(await screen.findByText(/keep this page open/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Submit" })).toBeNull(); // no second form to send from
  follow("/app/other");
  await answer(committed);
  expect(await screen.findByText("Fill DD checklist is done.")).toBeDefined();
  expect(location()).toBe("/app/other");
  expect(new Set(sent.map((s) => s.key)).size).toBe(1);
  expect(asks()).toBe(false);
});

test("refused after the page was left: it says so, and the step opens again with the answers", async () => {
  const { sent, answer } = draw();
  await press();
  follow("/app/other");
  await answer(problem(422, [{ path: "/dd_title_doc", message: "Not now" }]));
  expect(await screen.findByText(/^Fill DD checklist wasn't submitted/)).toBeDefined();
  expect(asks()).toBe(true);
  follow(path);
  expect((await yes()).checked).toBe(true);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await answer(committed);
  await waitFor(() => expect(asks()).toBe(false));
  expect(sent[1]?.key).not.toBe(sent[0]?.key); // the first was refused
});

test("a step isn't closed while its answers are on their way", async () => {
  const { answer } = draw();
  await press();
  await user.click(screen.getByRole("button", { name: /Fill DD checklist/ }));
  expect(await screen.findByText("This step closes once your answers have arrived.")).toBeDefined();
  expect(location()).toBe(path);
  await answer(committed);
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0001?tab=tasks"));
});

test("the site and the step can't be read again: the form stays with what was typed", async () => {
  let down = false;
  const { calls } = draw({ "GET /app/cases/MX-0001": () => (down ? problem(502) : sampleCase()), "GET /app/tasks/t-dd": () => (down ? problem(502) : sampleTask) });
  await user.click(await yes());
  down = true;
  const before = calls.length;
  await lookAgain();
  await waitFor(() => expect(calls.length).toBeGreaterThan(before + 1));
  await act(async () => {});
  expect((await yes()).checked).toBe(true);
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test("the step went to someone else under the form: it says so above what was typed", async () => {
  let gone = false;
  draw({ "GET /app/tasks/t-dd": () => (gone ? problem(404) : sampleTask) });
  await user.click(await yes());
  gone = true;
  await lookAgain();
  expect(await screen.findByText(GONE)).toBeDefined();
  expect((await yes()).checked).toBe(true);
});

test("an open form looks about every 30 seconds, however often it is drawn meanwhile", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { calls } = draw(saves); // each save draws it anew
  const radio = await yes();
  const looks = () => calls.filter((c) => c.method === "GET" && c.url.endsWith("/app/tasks/t-dd")).length;
  const first = looks();
  const no = within(screen.getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "No" });
  for (let s = 0; s < (LOOK_MS * 1.2) / 1000; s += 4) {
    act(() => (s % 8 ? radio : no).click());
    await act(() => vi.advanceTimersByTimeAsync(4000));
  }
  expect(looks()).toBe(first + 1);
});

test("once the person signed out nothing of theirs goes out", async () => {
  vi.useFakeTimers();
  let sent = 0;
  const { api } = fixtureApi({
    "POST /app/tasks/t-dd/submit": () => {
      sent++;
      throw lost;
    },
  });
  const sender = senderOf(api);
  const done = sender.press("t-dd", { a: 1 }, () => true, async () => (await sender.send("t-dd", { values: { a: 1 } }, async () => 0)).sent);
  await vi.advanceTimersByTimeAsync(10);
  expect([sent, asks()]).toEqual([1, true]);
  stopSending(api);
  expect(await done).toBeNull();
  await vi.advanceTimersByTimeAsync(120_000);
  expect([sent, asks()]).toEqual([1, false]);
  expect(senderOf(api).get("t-dd")).toBeUndefined(); // nor does the next person see it
});
