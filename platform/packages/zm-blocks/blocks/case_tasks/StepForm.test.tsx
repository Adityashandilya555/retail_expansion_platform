// Issue 478: a step's saved answers, on the real page with an API that keeps one draft.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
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
      "GET /app/tasks/t-dd": () => held(),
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
  expect(body).toEqual({ values: { dd_title_doc: true }, version: 0 });
  expect(patches(calls)).toHaveLength(1);
  await expectNoAxeViolations(document.body);
});

test("the holder's form opens with the answers and files someone else saved", async () => {
  drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () =>
        held({ prefill: { dd_title_doc: true }, draft: draft({ files: [{ id: "f1", field: "dd_report", name: "dd.pdf", uploaded_by_name: "Bina" }] }) }),
    },
  });
  expect(((await titleClear()).getByRole("radio", { name: "Yes" }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getByText(/Last saved by Bina/)).toBeDefined();
  expect(screen.getByRole("button", { name: /^Download dd\.pdf \(.*, Bina\)$/ })).toBeDefined();
});

test("a later save is refused with Reload, which opens the form with the other's answers", async () => {
  let now = held();
  const calls = drawPage(page, {
    path,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => now,
      "PATCH /app/tasks/t-dd/draft": () => problem(409, null, "draft_changed"),
    },
  });
  const user = userEvent.setup();
  await user.click((await titleClear()).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("These answers changed elsewhere")).toBeDefined();
  now = held({ prefill: { dd_title_doc: false }, draft: draft({ version: 2 }) });
  await user.click(screen.getByRole("button", { name: "Reload" }));
  await waitFor(async () => expect(((await titleClear()).getByRole("radio", { name: "No" }) as HTMLInputElement).checked).toBe(true));
  expect(screen.queryByText("These answers changed elsewhere")).toBeNull();
  expect(patches(calls)).toHaveLength(1);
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
  expect(screen.getByRole("button", { name: "Reload" })).toBeDefined();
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
