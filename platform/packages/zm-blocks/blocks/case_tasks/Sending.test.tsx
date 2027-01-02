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
  await answer(problem(401));
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "Submit" }).disabled).toBe(false));
  expect(asks()).toBe(true);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  const changed = [{ field: "dd_title_doc", label: "Title document clear", saved: false, yours: true, by_name: "Dev", at: "2026-12-29T09:00:00Z", seen: 9 }];
  await answer(Response.json({ title: "x", status: 409, detail: "x", errors: null, code: "value_changed", changed }, { status: 409 }));
  expect(await screen.findByText("Changed since you opened this step")).toBeDefined();
  expect(asks()).toBe(true);
  await user.click(screen.getByRole("button", { name: "Go back" }));
});

test("issue 644: why it replaces someone's answer goes again with it when the reply is lost", async () => {
  const { sent, answer } = draw();
  await press();
  const changed = [{ field: "dd_title_doc", label: "Title document clear", saved: false, yours: true, by_name: "Dev", at: "2026-12-29T09:00:00Z", seen: 9, needs_reason: true }];
  await answer(Response.json({ title: "x", status: 409, detail: "x", errors: null, code: "value_changed", changed }, { status: 409 }));
  await user.type(await screen.findByRole("textbox", { name: /Why is yours right/ }), "I saw the original");
  await user.click(screen.getByRole("button", { name: "Replace with mine" }));
  await answer(lost);
  await answer(committed);
  expect(await screen.findByText("Fill DD checklist is done.")).toBeDefined();
  const [first, second, again] = sent;
  expect(second?.body).toMatchObject({ seen: { dd_title_doc: 9 }, replace_reason: "I saw the original" });
  expect(second?.key).not.toBe(first?.key); // the first was refused
  expect(again).toEqual(second);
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
  const done = sender.press("t-dd", async () => (await sender.send("t-dd", { values: { a: 1 } }, async () => 0)).sent);
  await vi.advanceTimersByTimeAsync(10);
  expect([sent, asks()]).toEqual([1, true]);
  stopSending(api);
  expect(await done).toBeNull();
  await vi.advanceTimersByTimeAsync(120_000);
  expect([sent, asks()]).toEqual([1, false]);
  expect(senderOf(api).get("t-dd")).toBeUndefined(); // nor does the next person see it
});

const held477 = (value: boolean | undefined, id: number, more: object = {}) =>
  held({ prefill: value === undefined ? {} : { dd_title_doc: value }, watched: { dd_title_doc: { id, at: "2026-12-29T09:00:00Z", by_name: "Dev", value } }, seen: { dd_title_doc: id }, ...more });
const refusedSave = () => problem(502);

test("opened again after a refusal: what someone saved meanwhile is told, not covered by the older answers", async () => {
  let now = held477(undefined, 1);
  const { answer, sent } = draw({ "GET /app/tasks/t-dd": () => now, "PATCH /app/tasks/t-dd/draft": refusedSave });
  await press(); // Yes, before a draft was saved
  follow("/app/other");
  now = held477(false, 2);
  await waitFor(() => expect(sent).toHaveLength(1));
  follow(path); // read again while it is sent
  await screen.findByText(/keep this page open/);
  await answer(problem(409, null, "shown_changed"));
  expect(await screen.findByText(/^Fill DD checklist wasn't submitted/)).toBeDefined();
  expect(await screen.findByText("1 value changed since you opened this")).toBeDefined();
  expect((await yes()).checked).toBe(true);
  await user.click(screen.getByRole("button", { name: "Sync" }));
  expect(await screen.findByRole("group", { name: "Choose Title document clear" })).toBeDefined();
});

test("what was typed offline and couldn't be saved is there when the step is opened again", async () => {
  let down = true;
  let saves = 0;
  draw({ "GET /app/tasks/t-dd": () => held(), "PATCH /app/tasks/t-dd/draft": () => (saves++, down ? Promise.reject(lost) : { version: 1, visible: true, saved_at: null, saved_by_name: null, fields: {}, files: [] }) });
  await user.click(await yes());
  follow("/app/other");
  await waitFor(() => expect(saves).toBeGreaterThan(0));
  expect(asks()).toBe(true);
  follow(path);
  expect((await yes()).checked).toBe(true);
  down = false;
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(asks()).toBe(false));
  expect(screen.queryByText("These answers changed elsewhere")).toBeNull();
});

test("refused because the step is someone else's now: it says so, promises nothing, and closing asks nothing", async () => {
  const { answer } = draw();
  await press();
  follow("/app/other");
  await answer(problem(404));
  expect(await screen.findByText(/^Fill DD checklist wasn't submitted.*given to someone else/)).toBeDefined();
  expect(asks()).toBe(false);
});

test("its step leaves the page before the answer comes: still on its way, then done, and never given to someone else", async () => {
  let listed = true;
  const { answer } = draw({ "GET /app/cases/MX-0001": () => (listed ? sampleCase() : sampleCase({ tasks: [] })) });
  await press();
  await answer(lost); // it landed
  await screen.findByText(/^Weak connection/);
  listed = false;
  await lookAgain();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Submit" })).toBeNull());
  expect(screen.queryByText(GONE)).toBeNull();
  expect(screen.getByText(/keep this page open/)).toBeDefined();
  await answer(committed);
  expect(await screen.findByText("Fill DD checklist is done.")).toBeDefined();
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0001?tab=tasks"));
  expect(screen.queryByText(GONE)).toBeNull();
});

test("back on the step while it is sent: it closes once it is done", async () => {
  const { answer } = draw();
  await press();
  follow("/app/other");
  follow(path);
  await screen.findByText(/keep this page open/);
  await answer(committed);
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0001?tab=tasks"));
});

test("what is changed while the answers are on their way wasn't sent, and it says so", async () => {
  const { answer, sent } = draw(saves);
  await press();
  await waitFor(() => expect(sent).toHaveLength(1));
  await user.click(within(screen.getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "No" }));
  await answer(committed);
  expect(await screen.findByText(/What you changed since wasn't sent/)).toBeDefined();
});

test("a colleague's answer goes though the save before it got no reply", async () => {
  let tries = 0;
  const { answer, sent } = draw({
    "GET /app/tasks/t-dd": () => held({ delegation: { by_name: "Asha Rao", values: null, resolved_at: null, fields: ["dd_title_doc"], kind: "ask" } }),
    "PATCH /app/tasks/t-dd/draft": () => (++tries < 3 ? Promise.reject(lost) : { version: 1, visible: true, saved_at: null, saved_by_name: null, fields: {}, files: [] }),
  });
  await user.click(await yes());
  await user.click(screen.getByRole("button", { name: "Send your answer" }));
  await waitFor(() => expect(sent).toHaveLength(1), { timeout: 5000 });
  await answer({ ...committed, status: "resolved", submission_id: null, case_id: null });
  expect(await screen.findByText("Your answers went back to the person who asked.")).toBeDefined();
  expect(tries).toBe(3);
});

test("a value that changed under a colleague's page, which they left as it was, isn't sent as their answer", async () => {
  let title = true;
  const { answer, sent, calls } = draw({
    "GET /app/tasks/t-dd": () => held({ prefill: { dd_title_doc: title }, delegation: { by_name: "Asha Rao", values: null, resolved_at: null, fields: null, kind: "ask" } }),
  });
  await yes();
  title = false;
  const before = calls.length;
  await lookAgain();
  await waitFor(() => expect(calls.length).toBeGreaterThan(before));
  await act(async () => {});
  await user.click(screen.getByRole("button", { name: "Send your answer" }));
  await answer({ ...committed, status: "resolved", submission_id: null, case_id: null });
  expect((sent[0]?.body as { values: object }).values).not.toHaveProperty("dd_title_doc");
});

test("the step isn't handed on while its answers are on their way and something typed since isn't saved", async () => {
  let released = 0;
  const { answer } = draw({ ...saves, "POST /app/tasks/t-dd/unclaim": () => (released++, { task_id: "t-dd", assignee: null, assignee_name: null }) });
  await press();
  await user.click(screen.getAllByRole("radio", { name: "No" })[0] as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Release" }));
  expect(await screen.findByText("Save your answers, or reload, first.")).toBeDefined();
  expect(released).toBe(0);
  await answer(committed);
  expect(await screen.findByText(/What you changed since wasn't sent/)).toBeDefined();
});

test("a page that was told no rows, from an API older than this app, names none", async () => {
  const { answer, sent } = draw({ "GET /app/tasks/t-dd": () => ({ ...sampleTask, watched: undefined }) });
  await press();
  await answer(committed);
  await waitFor(() => expect(asks()).toBe(false));
  expect(sent[0]?.body).not.toHaveProperty("watched"); // `{}` would say that the page showed nothing
});

test("what a colleague cleared goes before their answer, which leaves out what is empty", async () => {
  const saver = await import("./draftSaver");
  const over: unknown[] = [];
  let down = true;
  const one = new saver.DraftSaver(1, async (changes) => {
    if (down) throw lost;
    over.push(changes);
    return { version: 1 + over.length };
  }, () => {});
  one.allow(true);
  one.change({ f: "new", g: "old" }, { f: "", g: "old" });
  await one.flush();
  one.change({ f: "new", g: "" }, { f: "new", g: "old" });
  await one.pause(true);
  await expect(one.settle(true)).rejects.toThrow();
  down = false;
  await one.settle(true);
  expect(over).toEqual([{ f: "new" }, { g: null }]);
  expect(one.unsaved).toBe(false);
});

test("pressed while an earlier save is slow, then left: what stopped it is told", async () => {
  let answerSave: (r: unknown) => void = () => {};
  const { sent } = draw({ "GET /app/tasks/t-dd": () => held(), "PATCH /app/tasks/t-dd/draft": () => new Promise((done) => (answerSave = done)) });
  await user.click(await yes());
  await user.click(screen.getByRole("button", { name: "Save" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  follow("/app/other");
  await act(async () => answerSave(problem(409, null, "draft_changed")));
  expect(await screen.findByText(/^Fill DD checklist wasn't submitted/)).toBeDefined();
  expect(sent).toHaveLength(0);
  expect(screen.queryByText(/what you typed last isn't saved/)).toBeNull(); // told once
});

test("a form closed before its save was refused says so, and someone else's step never shows that text", async () => {
  let theirs = false;
  draw({ "GET /app/tasks/t-dd": () => held(theirs ? { editable: false, draft: { version: 4, visible: true, saved_at: null, saved_by_name: null, fields: {}, files: [] } } : {}), "PATCH /app/tasks/t-dd/draft": () => problem(409) });
  await user.click(await yes());
  theirs = true;
  follow("/app/other");
  expect(await screen.findByText(/^Fill DD checklist: what you typed last isn't saved/)).toBeDefined();
  follow(path);
  await screen.findByText("Title document clear");
  await waitFor(() => expect(asks()).toBe(false));
  expect(document.querySelector("input:checked")).toBeNull();
});

test("closed while Sync still asks which value to keep: mine is there, and it is asked again", async () => {
  let now: object = held();
  draw({ "GET /app/tasks/t-dd": () => now, "PATCH /app/tasks/t-dd/draft": () => problem(409, null, "draft_changed") });
  await user.click(await yes());
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("These answers changed elsewhere");
  now = held({ prefill: { dd_title_doc: false }, draft: { version: 2, visible: true, saved_at: null, saved_by_name: "Bina", fields: { dd_title_doc: { by: "u-b", by_name: "Bina", at: "2026-12-29T09:00:00Z" } }, files: [] } });
  await user.click(screen.getByRole("button", { name: "Sync" }));
  await screen.findByRole("group", { name: "Choose Title document clear" });
  expect(asks()).toBe(true);
  follow("/app/other");
  expect(asks()).toBe(true);
  follow(path);
  const choice = within(await screen.findByRole("group", { name: "Choose Title document clear" }));
  expect((await yes()).checked).toBe(true);
  await user.click(choice.getByRole("button", { name: "Use the saved one" }));
  await waitFor(() => expect(asks()).toBe(false));
});

test.each([502, 504])("a save a gateway answered (%i) may have landed: the same one goes again before what was typed since", async (status) => {
  const over: unknown[] = [];
  draw({
    "GET /app/tasks/t-dd": () => held(),
    "PATCH /app/tasks/t-dd/draft": async (r) => {
      const { values, version } = (await r.json()) as { values: unknown; version: number };
      over.push([values, version]);
      return over.length === 1 ? problem(status) : { version: version + 1, visible: true, saved_at: null, saved_by_name: null, fields: {}, files: [] };
    },
  });
  await user.click(await yes());
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText(/^Weak connection/)).toBeDefined();
  await user.click(within(screen.getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "No" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(asks()).toBe(false));
  expect(over).toEqual([[{ dd_title_doc: true }, 0], [{ dd_title_doc: true }, 0], [{ dd_title_doc: false }, 1]]);
});
