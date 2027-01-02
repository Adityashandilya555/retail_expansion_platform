// Issue 478: a step's saved answers, on the real page with an API that keeps one draft.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test, vi } from "vitest";
import { problem, sampleCase, sampleTask } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

type Draft = NonNullable<components["schemas"]["TaskDetail"]["draft"]>;

const page = casePage({ tasks: [{ block: "case_tasks", props: {} }] });
const path = "/app/cases/MX-0001?tab=tasks&task=t-dd";
const AT = "2026-12-23T05:00:00Z";
const draft = (changes: Partial<Draft> = {}): Draft => ({ version: 1, visible: true, saved_at: AT, saved_by_name: "Bina", fields: {}, files: [], ...changes });
const held = (changes: object = {}) => ({ ...sampleTask, task: { ...sampleTask.task, assignee: "u-l1", assignee_name: "Asha Rao" }, ...changes });
const titleClear = async () => within(await screen.findByRole("radiogroup", { name: "Title document clear" }));
const patches = (calls: Request[]) => calls.filter((c) => c.method === "PATCH");

test("Save sends what changed with the version read, and says who saved last", async () => {
  let body: unknown;
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => held({ seen: { dd_title_doc: 3 } }),
      "PATCH /app/tasks/t-dd/draft": async (r) => {
        body = await r.json();
        return draft({ saved_by_name: "Asha Rao" });
      },
    },
  });
  const user = userEvent.setup();
  const save = await screen.findByRole("button", { name: "Save" });
  expect((save as HTMLButtonElement).disabled).toBe(true);
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  expect(screen.getByText("Not saved yet")).toBeDefined();
  await user.click(save);
  expect(await screen.findByText(/Last saved by Asha Rao/)).toBeDefined();
  expect(body).toEqual({ values: { dd_title_doc: true }, version: 0, seen: { dd_title_doc: 3 } }); // issue 477: what the form was opened with
  expect(patches(calls)).toHaveLength(1);
  await expectNoAxeViolations(document.body);
});

test("issue 712: a draft saved by someone I may not know says only when", async () => {
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => held({ draft: draft({ saved_by_name: null }) }),
    },
  });
  expect((await screen.findByText(/^Last saved/)).textContent).not.toMatch(/ by |null/);
});

test("issue 477: a form opened again after a save still says which value its answers were given over", async () => {
  let task: () => unknown = () => held({ seen: { dd_title_doc: 3, note: 4, "*": 5 } });
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => task(),
      "PATCH /app/tasks/t-dd/draft": () => draft({ saved_by_name: "Asha Rao" }),
      "POST /app/tasks/t-dd/submit": () => problem(409, null, "draft_changed"),
    },
  });
  const user = userEvent.setup();
  const reads = () => calls.filter((c) => c.method === "GET" && c.url.endsWith("/app/tasks/t-dd")).length;
  await titleClear();
  // another step saves newer values, which a fetch in the background brings under the open form
  task = () => held({ seen: { dd_title_doc: 9, note: 10, "*": 11 } });
  window.dispatchEvent(new Event("visibilitychange"));
  await waitFor(() => expect(reads()).toBe(2));
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText(/Last saved by Asha Rao/)).toBeDefined();
  // closed, and opened again before the API answers
  task = () => new Promise(() => {});
  const row = screen.getByRole("button", { name: /^Fill DD checklist/ });
  await user.click(row);
  await waitFor(() => expect(screen.queryByRole("radiogroup", { name: "Title document clear" })).toBeNull());
  await user.click(row);
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true);
  for (const g of screen.getAllByRole("radiogroup").slice(1)) await user.click(within(g).getAllByRole("radio")[0] as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(calls.some((r) => r.url.endsWith("/submit"))).toBe(true));
  // `note` is shown as it was fetched; `*` stands for every field they can't see
  expect(await calls.find((r) => r.url.endsWith("/submit"))?.clone().json()).toMatchObject({ seen: { dd_title_doc: 3, note: 10, "*": 5 } });
});

test("the holder's form opens with the answers and files someone else saved", async () => {
  const signed = { url: "http://storage.test/f1?token=t", expires_at: AT };
  const answers = [() => signed, () => Promise.reject(new TypeError("Failed to fetch"))];
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () =>
        held({ prefill: { dd_title_doc: true }, draft: draft({ files: [{ id: "f1", field: "dd_report", name: "dd.pdf", uploaded_by_name: "Bina" }] }) }),
      "GET /app/files/f1/download": () => answers.shift()?.(),
    },
  });
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getByText(/Last saved by Bina/)).toBeDefined();
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const user = userEvent.setup();
  const button = screen.getByRole("button", { name: /^Download dd\.pdf \(.*, Bina\)$/ });
  await user.click(button);
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  await user.click(button);
  expect(await screen.findByText("Something went wrong. Check your connection and try again.")).toBeDefined();
});

test("a later save is refused with Sync, which keeps what I typed and asks where both changed one field", async () => {
  let now = held();
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => now,
      "PATCH /app/tasks/t-dd/draft": async (r) => (((await r.json()) as { version: number }).version === 2 ? draft({ version: 3 }) : problem(409, null, "draft_changed")),
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("These answers changed elsewhere")).toBeDefined();
  now = held({ prefill: { dd_title_doc: false }, draft: draft({ version: 2, fields: { dd_title_doc: { by: "u-b", by_name: "Bina", at: AT } } }) });
  await user.click(screen.getByRole("button", { name: "Sync" }));
  const choice = within(await screen.findByRole("group", { name: "Choose Title document clear" }));
  expect(screen.queryByText("These answers changed elsewhere")).toBeNull();
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true); // mine, until I choose
  expect(patches(calls)).toHaveLength(1); // and not saved over theirs
  await expectNoAxeViolations(document.body);
  await user.click(choice.getByRole("button", { name: "Keep mine" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(patches(calls)).toHaveLength(2));
  expect(await patches(calls)[1]?.clone().json()).toMatchObject({ values: { dd_title_doc: true }, version: 2 });
});

const row = (id: number, value?: unknown) => ({ id, at: `2026-12-29T0${id}:00:00Z`, by_name: "Dev", value });

test("a value the page shows changed: it says so, stays as it was until Sync, and the submit names the row shown", async () => {
  const shows = (rent: number, id: number, more: object = {}) =>
    held({ show: { monthly_rent: rent }, show_labels: { monthly_rent: "Monthly rent" }, show_types: { monthly_rent: "number" }, watched: { monthly_rent: row(id) }, ...more });
  const schema = { ...sampleTask.form.schema, "x-zm-show": ["monthly_rent"] };
  const form = { ...sampleTask.form, schema };
  let now = shows(90000, 1, { form });
  const bodies: { watched: unknown }[] = [];
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => now,
      "PATCH /app/tasks/t-dd/draft": () => draft(),
      "POST /app/tasks/t-dd/submit": async (r) => {
        bodies.push((await r.json()) as { watched: unknown });
        return bodies.length === 1 ? problem(409, null, "shown_changed") : { submission_id: "s", status: "committed", case_id: "c", release_version: 1, message: null };
      },
    },
  });
  const user = userEvent.setup();
  await titleClear();
  for (const g of screen.getAllByRole("radiogroup")) await user.click(within(g).getAllByRole("radio")[0] as HTMLElement);
  now = shows(250000, 2, { form });
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("1 value changed since you opened this")).toBeDefined();
  const rent = () => screen.getByText("Monthly rent", { selector: "dt" }).parentElement?.textContent;
  expect(rent()).toContain("90,000");
  await user.click(screen.getByRole("button", { name: "Sync" }));
  await waitFor(() => expect(rent()).toMatch(/2,?50,000/));
  expect(screen.getByRole("status", { name: "Synced" }).textContent).toMatch(/Monthly rent is now 2,?50,000 \(was 90,000; Dev, /);
  expect(screen.queryByText("1 value changed since you opened this")).toBeNull();
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(bodies.map((b) => b.watched)).toEqual([{ monthly_rent: 1 }, { monthly_rent: 2 }]));
});

test("a field locked to another's value opens with Sync once that is empty, and locks again once it isn't", async () => {
  const own = sampleTask.form.schema.properties as Record<string, object>;
  const from = { ...own.dd_title_doc, "x-zm-default-from": { field: "title_ok", edit: "locked" } };
  const at = (id: number, value: boolean | null) => {
    const properties = { ...own, dd_title_doc: { ...from, ...(value !== null && { readOnly: true }) } };
    return held({ prefill: value === null ? {} : { dd_title_doc: value }, form: { ...sampleTask.form, schema: { ...sampleTask.form.schema, properties } }, watched: { title_ok: row(id, value) }, show_labels: { title_ok: "Title OK" } });
  };
  let now = at(1, true);
  drawPage(page, { path, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => now, "PATCH /app/tasks/t-dd/draft": () => problem(409, null, "draft_changed") } });
  const user = userEvent.setup();
  const radio = async (name: string) => (await titleClear()).getByRole<HTMLInputElement>("radio", { name });
  const sync = async () => {
    await user.click(screen.getAllByRole("radio", { name: "Yes" }).at(-1) as HTMLElement); // something typed, whose save finds the step changed
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Sync" }));
  };
  const locked = () => screen.queryByText("From an earlier step") !== null;
  expect([(await radio("Yes")).checked, locked()]).toEqual([true, true]);
  now = at(2, null);
  await sync();
  await waitFor(() => expect(locked()).toBe(false));
  expect((await radio("Yes")).checked).toBe(false);
  await user.click(await radio("Yes"));
  expect((await radio("Yes")).checked).toBe(true); // it takes an answer now
  now = at(3, false);
  await sync();
  await waitFor(() => expect(locked()).toBe(true));
  expect((await radio("No")).checked).toBe(true);
});

test("Submit while Sync is still bringing the new values waits for the person to see them", async () => {
  let now: unknown = held();
  let arrive = (): void => {};
  const calls = drawPage(page, { path, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => now, "PATCH /app/tasks/t-dd/draft": () => problem(409, null, "draft_changed"), "POST /app/tasks/t-dd/submit": () => problem(500) } });
  const user = userEvent.setup();
  await titleClear();
  for (const g of screen.getAllByRole("radiogroup")) await user.click(within(g).getAllByRole("radio")[0] as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Save" }));
  const newer = held({ prefill: { dd_title_doc: false }, draft: draft({ version: 2, fields: { dd_title_doc: { by: "u-b", by_name: "Bina", at: AT } } }) });
  now = new Promise((done) => (arrive = () => done(newer)));
  await user.click(await screen.findByRole("button", { name: "Sync" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText(/new values are still on their way/)).toBeDefined();
  arrive();
  expect(await screen.findByRole("group", { name: "Choose Title document clear" })).toBeDefined();
  expect(calls.filter((r) => r.url.endsWith("/submit"))).toHaveLength(0);
});

/** The step open with "Yes" typed over a "No" someone else saved, after Sync: the choice is open. */
async function choosing(more: object = {}) {
  const theirs = (version: number) => held({ prefill: { dd_title_doc: false }, draft: draft({ version, fields: { dd_title_doc: { by: "u-b", by_name: "Bina", at: AT } } }) });
  const on: { now: unknown; version: number } = { now: held(), version: 0 };
  const save = async (r: Request) => (((await r.json()) as { version: number }).version === on.version ? draft({ version: on.version + 1 }) : problem(409, null, "draft_changed"));
  const calls = drawPage(page, { path, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => on.now, "PATCH /app/tasks/t-dd/draft": save, ...more } });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  Object.assign(on, { now: theirs(2), version: 2 });
  await user.click(screen.getByRole("button", { name: "Save" }));
  return { calls, user, on, theirs, sync: async () => user.click(await screen.findByRole("button", { name: "Sync" })) };
}

test("a second Sync while I have yet to choose keeps what I typed, and the choice", async () => {
  const { calls, user, on, theirs, sync } = await choosing();
  await sync();
  await screen.findByRole("group", { name: "Choose Title document clear" });
  Object.assign(on, { now: theirs(5), version: 5 }); // they saved another field
  await user.click(screen.getAllByRole("radio", { name: "Yes" }).at(-1) as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("These answers changed elsewhere")).toBeDefined();
  await sync();
  await waitFor(() => expect(screen.queryByText("These answers changed elsewhere")).toBeNull());
  expect((await titleClear()).getByRole<HTMLInputElement>("radio", { name: "Yes" }).checked).toBe(true);
  await user.click(within(screen.getByRole("group", { name: "Choose Title document clear" })).getByRole("button", { name: "Keep mine" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(async () => expect(await patches(calls).at(-1)?.clone().json()).toMatchObject({ values: { dd_title_doc: true }, version: 5 }));
});

test("Release pressed while Sync brings a value to choose doesn't hand the step on", async () => {
  let released = 0;
  const { user, on, theirs, sync } = await choosing({ "POST /app/tasks/t-dd/unclaim": () => (released++, { task_id: "t-dd", assignee: null, assignee_name: null }) });
  let arrive = (): void => {};
  on.now = new Promise((done) => (arrive = () => done(theirs(2))));
  await sync();
  await user.click(screen.getByRole("button", { name: "Release" }));
  arrive();
  expect(await screen.findByRole("group", { name: "Choose Title document clear" })).toBeDefined();
  expect(await screen.findByText("Save your answers, or reload, first.")).toBeDefined();
  expect(released).toBe(0);
});

test("Sync waits for a file on its way, which would go over what it brings", async () => {
  let stored = (): void => {};
  vi.stubGlobal(
    "XMLHttpRequest",
    class {
      upload = {};
      status = 200;
      onload: (() => void) | null = null;
      open() {}
      setRequestHeader() {}
      send() {
        stored = () => this.onload?.();
      }
    },
  );
  const { user, sync } = await choosing({
    "GET /app/cases/MX-0001/files": () => [],
    "POST /app/files/upload": () => ({ file_id: "f1", upload_url: "http://storage.test/put", key: "k", expires_at: AT }),
    "POST /app/files/f1/confirm": () => ({ key: "k", sha256: "a".repeat(64), name: "dd.pdf" }),
  });
  await user.upload(screen.getByRole("group", { name: "Fill DD checklist" }).querySelector("input[type=file]") as HTMLInputElement, new File(["%PDF-"], "dd.pdf", { type: "application/pdf" }));
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "Submit" }).disabled).toBe(true));
  await sync();
  expect(await screen.findByText("A file is still uploading. Sync once it is there.")).toBeDefined();
  expect(screen.queryByRole("group", { name: "Choose Title document clear" })).toBeNull();
  stored();
  await screen.findByText("Attached: dd.pdf");
  await sync();
  expect(await screen.findByRole("group", { name: "Choose Title document clear" })).toBeDefined();
  vi.unstubAllGlobals();
});

test("a form whose answers changed elsewhere isn't submitted over them", async () => {
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => held({ prefill: { dd_title_doc: true } }),
      "PATCH /app/tasks/t-dd/draft": () => problem(409, null, "draft_changed"),
      "POST /app/tasks/t-dd/submit": () => problem(500),
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "No" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("These answers changed elsewhere")).toBeDefined();
  for (const g of screen.getAllByRole("radiogroup")) await user.click(within(g).getAllByRole("radio")[0] as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(calls.filter((r) => r.url.endsWith("/submit"))).toHaveLength(0);
  expect(screen.getByRole("button", { name: "Sync" })).toBeDefined();
});

test("a form that is older than the saved answers isn't submitted, though it saved nothing itself", async () => {
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => held({ prefill: { dd_title_doc: true }, draft: draft({ version: 4 }) }),
      "PATCH /app/tasks/t-dd/draft": () => problem(500),
      "POST /app/tasks/t-dd/submit": () => problem(409, null, "draft_changed"),
    },
  });
  const user = userEvent.setup();
  await titleClear();
  for (const g of screen.getAllByRole("radiogroup")) await user.click(within(g).getAllByRole("radio")[0] as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("These answers changed elsewhere")).toBeDefined();
  const [sent] = calls.filter((r) => r.url.endsWith("/submit"));
  expect(await sent?.clone().json()).toMatchObject({ draft_version: 4 });
});

test("Release saves what was typed first; the step's answers then open again on Take", async () => {
  let now: object = held();
  const order: string[] = [];
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => now,
      "PATCH /app/tasks/t-dd/draft": () => {
        order.push("save");
        return draft();
      },
      "POST /app/tasks/t-dd/unclaim": () => {
        order.push("release");
        now = { ...sampleTask, draft: draft({ visible: false, saved_at: null, saved_by_name: null }) };
        return { task_id: "t-dd", assignee: null, assignee_name: null };
      },
      "POST /app/tasks/t-dd/claim": () => {
        now = held({ prefill: { dd_title_doc: true }, draft: draft() });
        return { task_id: "t-dd", assignee: "u-l1", assignee_name: "Asha Rao" };
      },
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Release" }));
  expect(await screen.findByText("Take this step to open its saved answers")).toBeDefined();
  expect(order).toEqual(["save", "release"]);
  expect(screen.queryByRole("button", { name: "Submit" })).toBeNull(); // nothing to fill over answers they can't see
  await user.click(screen.getByRole("button", { name: "Take" }));
  await waitFor(async () => expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true));
  expect(screen.getByRole("button", { name: "Submit" })).toBeDefined();
});

test.each([
  ["is saved before the move", true],
  ["that can't be saved stops the move", false],
])("issue 499: what is typed in the open step, ticked in another step's Reassign, %s", async (_, saves) => {
  const order: string[] = [];
  const recce = { id: "t-r", name: "Site recce", stage: "legal", assignee: "u-l1", can_act: false, can_reassign: true, can_escalate: false };
  const mine = { flow: "store_launch", stage: "legal", created: AT, assignee: "u-l1", assignee_name: "Asha Rao", form_key: null, age_hours: 5, case_code: "MX-0001" };
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [...sampleCase().tasks, recce] }),
      "GET /app/tasks/t-dd": () => held(),
      "GET /app/team/tasks": () => [{ ...mine, id: "t-r", name: "Site recce" }, { ...mine, id: "t-dd", name: "Fill DD checklist" }],
      "GET /app/tasks/t-r/assignee/candidates": () => ({
        department: "Legal",
        people: [{ id: "u-ravi", name: "Ravi Kumar", email: "ravi@x.demo" }],
        holder_name: "Asha Rao",
        moves_field: false,
        reason_required: false,
        has_group: false,
      }),
      "PATCH /app/tasks/t-dd/draft": () => {
        order.push("save");
        return saves ? draft() : problem(500);
      },
      "POST /app/tasks/t-r/assignee": () => {
        order.push("move");
        return { task_id: "t-r", assignee: "u-ravi", assignee_name: "Ravi Kumar", moved: ["t-r", "t-dd"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Give to someone: Site recce" }));
  await user.click(await dialog.findByRole("checkbox", { name: /Fill DD checklist/ }));
  await user.click(dialog.getByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Ravi Kumar/ }));
  await user.click(dialog.getByRole("button", { name: "Give" }));
  expect(await screen.findByText(saves ? "2 steps are now Ravi Kumar's." : "Save your answers, or reload, first.")).toBeDefined();
  // the form also saves by itself 2 seconds after typing, so on a slow machine a failed save is tried more than once
  expect([...new Set(order)]).toEqual(saves ? ["save", "move"] : ["save"]);
});

test("a step nobody holds saves nothing and says how to", async () => {
  const calls = drawPage(page, {
    path,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => sampleTask },
  });
  await userEvent.setup().click((await titleClear()).getByRole("radio", { name: "Yes" }));
  expect(screen.getByText("Take this step to save as you go")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  expect(patches(calls)).toEqual([]);
});

const back = { by_name: "Ravi", at: AT, comment: "Wrong survey number" };

test("a step sent back says who, when and why, and opens with its earlier answers, which are no unsaved change", async () => {
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => held({ prefill: { dd_title_doc: true }, earlier: { by_name: "Asha Rao", at: AT, latest: false, form: null, values: {} }, returned: back }),
    },
  });
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getByText(/^Sent back by Ravi, /)).toBeDefined();
  expect(screen.getByText("Wrong survey number")).toBeDefined();
  expect(screen.getByText(/^Earlier answers: Asha Rao, /)).toBeDefined();
  expect((screen.getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true);
  expect(patches(calls)).toEqual([]);
  await expectNoAxeViolations(document.body);
});

test("a step that opens empty still says who sent it back", async () => {
  drawPage(page, {
    path,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => held({ returned: back }) },
  });
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(false);
  expect(screen.getByText(/^Sent back by Ravi, /)).toBeDefined();
  expect(screen.queryByText(/^Earlier answers/)).toBeNull();
});

test("an approver reads the round before, read-only, beside their own form", async () => {
  const form = {
    schema: { type: "object", properties: { note: { type: "string", title: "Survey number", "x-zm-type": "text" } } },
    layout: [{ key: "s", title: "Before", rows: [[{ field: "note" }]] }],
  };
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => held({ earlier: { by_name: "Asha Rao", at: AT, latest: false, form, values: { note: "41/2" } } }),
    },
  });
  await userEvent.setup().click(await screen.findByText(/^Earlier answers: Asha Rao, /));
  const before = screen.getByLabelText("Survey number") as HTMLInputElement;
  expect([before.value, before.readOnly]).toEqual(["41/2", true]);
  expect(screen.getAllByRole("button", { name: "Submit" })).toHaveLength(1); // their own form's
  await expectNoAxeViolations(document.body);
});

test.each([
  ["is saved before the hand-over", "reassign", true, ["save", "escalate"]],
  ["that can't be saved stops the hand-over", "reassign", false, ["save"]],
  ["stays with its holder when only a note is sent", "note", false, ["escalate"]],
])("issue 506: what is typed in a step %s", async (_, action, saves, expected) => {
  const order: string[] = [];
  const base = sampleCase();
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: base.tasks.map((t) => (t.id === "t-dd" ? { ...t, can_escalate: true } : t)) }),
      "GET /app/tasks/t-dd": () => held(),
      "GET /app/tasks/t-dd/escalate": () => [{ target: { role: "cfo" }, label: "CFO", action }],
      "PATCH /app/tasks/t-dd/draft": () => {
        if (order[0] !== "escalate") order.push("save");
        return saves ? draft() : problem(500);
      },
      "POST /app/tasks/t-dd/escalate": () => {
        order.push("escalate");
        return { id: "e-1", task_id: "t-dd", target_label: "CFO", action };
      },
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(await screen.findByRole("button", { name: "Escalate Fill DD checklist" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Escalate Fill DD checklist" }));
  await user.click(await dialog.findByRole("combobox", { name: /Escalate to/ }));
  await user.click(await screen.findByRole("option", { name: "CFO" }));
  await user.type(dialog.getByRole("textbox", { name: /Why/ }), "Too big");
  order.length = 0; // the form also saves by itself, 2 seconds after typing
  await user.click(dialog.getByRole("button", { name: "Escalate" }));
  expect(await screen.findByText(saves || action === "note" ? "Escalated" : "Save your answers, or reload, first.")).toBeDefined();
  expect([...new Set(order)].slice(0, expected.length)).toEqual(expected);
});

test("after a submit refused for newer answers, and Sync, what is typed is saved again", async () => {
  let now: object = held();
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => now,
      "PATCH /app/tasks/t-dd/draft": async (r) => (((await r.json()) as { version: number }).version === 2 ? draft({ version: 3 }) : problem(409, null, "draft_changed")),
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("These answers changed elsewhere");
  for (const g of screen.getAllByRole("radiogroup")) await user.click(within(g).getAllByRole("radio")[0] as HTMLElement);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText(/Sync, then submit/)).toBeDefined();
  now = held({ prefill: {}, draft: draft({ version: 2 }) });
  await user.click(screen.getByRole("button", { name: "Sync" }));
  await waitFor(() => expect(patches(calls)).toHaveLength(2), { timeout: 4000 }); // by itself, over the version synced to
  expect(await patches(calls)[1]?.clone().json()).toMatchObject({ version: 2, values: { dd_title_doc: true } });
});

test("a Sync that can't reach the app changes nothing and says so", async () => {
  let down = false;
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => (down ? problem(502) : held()),
      "PATCH /app/tasks/t-dd/draft": () => problem(409, null, "draft_changed"),
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("These answers changed elsewhere");
  down = true;
  await user.click(screen.getByRole("button", { name: "Sync" }));
  expect(await screen.findByText("Couldn't get the new values. Try again.")).toBeDefined();
  expect(screen.getByText("These answers changed elsewhere")).toBeDefined();
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true);
});
