import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { sampleAllocate, sampleApproval } from "@zm/forms/samples";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { problem, sampleCase, sampleTask } from "../../src/test";
import { casePage, drawPage, follow, location } from "../../src/test/render";

const PATH = "/app/cases/MX-0001";
const tasksPage = casePage({ tasks: [{ block: "case_tasks", props: {} }] });
const committed = { submission_id: "s1", status: "committed", case_id: "c-1", release_version: 1 };
const done = {
  task: "legal_dd_checklist",
  task_name: "Fill DD checklist",
  by: "u-l1",
  by_name: "Legal Executive",
  outcome: null,
  comment: null,
  at: "2026-10-21T10:00:00Z",
};

const rows = (table: HTMLElement) =>
  [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("?tab=tasks&task=<id> opens the DD checklist inline; submitting removes it and adds a history row, no reload", async () => {
  let state = sampleCase();
  let sent: unknown;
  const calls = drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: {
      "GET /app/cases/MX-0001": () => state,
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent = await r.json();
        state = sampleCase({ tasks: [], open_tasks: 0, my_tasks: 0, history: [...sampleCase().history, done] });
        return committed;
      },
    },
  });
  const form = await screen.findByRole("group", { name: "Fill DD checklist" });
  // the earlier steps' values, by the release's labels
  expect(screen.getByText("Signed LOI")).toBeDefined();
  expect(screen.getByText("loi-mx-0001.pdf")).toBeDefined();
  const history = screen.getByRole("table", { name: "Decision history" });
  expect(rows(history).map((r) => r[0])).toEqual(["Send to Legal"]);

  const user = userEvent.setup();
  await user.click(within(within(form).getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));

  await waitFor(() => expect(screen.queryByRole("group", { name: "Fill DD checklist" })).toBeNull());
  expect(await screen.findByText("Nothing for you to do on this site")).toBeDefined();
  expect(rows(history).map((r) => r.slice(0, 4))).toEqual([
    ["Send to Legal", "BD Manager", "—", ""],
    ["Fill DD checklist", "Legal Executive", "—", ""],
  ]);
  expect(screen.getByRole("table", { name: "Decision history" })).toBe(history); // same table: no reload
  await waitFor(() => expect(location()).toBe(`${PATH}?tab=tasks`)); // the router may apply it a moment later
  expect(await screen.findByText("Fill DD checklist is done.")).toBeDefined(); // the toast
  expect(sent).toEqual({ draft_version: 0, watched: {}, seen: {}, values: { dd_title_doc: true } });
  const post = calls.find((c) => c.method === "POST");
  expect(post?.headers.get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/);
});

test("a task opens from the list and its id goes into the URL", async () => {
  const calls = drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => sampleTask },
  });
  await userEvent.setup().click(await screen.findByRole("button", { name: /Fill DD checklist/ }));
  expect(await screen.findByRole("group", { name: "Fill DD checklist" })).toBeDefined();
  expect(location()).toBe(`${PATH}?tab=tasks&task=t-dd`);
  // the form's document slot then lists the case's versions of its field
  await waitFor(() =>
    expect(calls.map((c) => new URL(c.url).pathname).sort()).toEqual(
      ["/app/cases/MX-0001", "/app/cases/MX-0001/comments", "/app/cases/MX-0001/comments/people", "/app/cases/MX-0001/files", "/app/cases/MX-0001/missing-approvals", "/app/tasks/t-dd", "/app/tasks/taken"].sort(),
    ),
  );
});

test("a task's panel opens at full height, with no height animation to clip its fields", async () => {
  // its comments, form and people load after it opens: an animated height measured on open clipped
  // them (overflow hidden), and a person picker's dropdown hid while its input was out of view
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => sampleTask },
  });
  await userEvent.setup().click(await screen.findByRole("button", { name: /Fill DD checklist/ }));
  await screen.findByRole("group", { name: "Fill DD checklist" });
  const panel = screen.getByRole("region", { name: /Fill DD checklist/ });
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  expect(panel.style.transition).toBe("");
  expect(panel.style.overflow).toBe("");
  expect(panel.style.height).toBe("");
});

test("the API's 422 shows on the field", async () => {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": () => problem(422, [{ path: "/dd_notes", message: "Say why the title isn't clear" }]),
    },
  });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  await userEvent.setup().click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("Say why the title isn't clear")).toBeDefined();
  expect(screen.getByRole("group", { name: "Fill DD checklist" })).toBeDefined(); // still open
});

test("tasks the user can only read aren't listed; no history says so", async () => {
  const lead = { id: "t-v", name: "Finalise DD verdict", stage: "legal", assignee: null, can_act: false, can_reassign: false, can_escalate: false };
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ tasks: [lead], history: [] }) },
  });
  expect(await screen.findByText("Nothing for you to do on this site")).toBeDefined();
  expect(screen.queryByText("Finalise DD verdict")).toBeNull();
  expect(screen.getByText("No decisions yet")).toBeDefined();
});

test("a teammate's task opened from the team inbox (?task=) shows read-only", async () => {
  const lead = { id: "t-v", name: "Finalise DD verdict", stage: "legal", assignee: "u-l2b", can_act: false, can_reassign: false, can_escalate: false };
  const readOnly = { ...sampleTask, editable: false, task: { ...sampleTask.task, id: "t-v", name: "Finalise DD verdict" } };
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-v`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ tasks: [lead] }), "GET /app/tasks/t-v": () => readOnly },
  });
  expect(await screen.findByRole("button", { name: /Finalise DD verdict.*View only/ })).toBeDefined();
  expect(await screen.findByRole("group", { name: "Fill DD checklist" })).toBeDefined(); // its form, read-only
  expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
  expect(screen.queryByText("Nothing for you to do on this site")).toBeNull();
});

const DD_VALUE = { key: "cases/MX-0001/legal_dd_checklist/dd_report/1-dd.pdf", sha256: "a".repeat(64), name: "dd.pdf" };
const DD_V1 = {
  id: "f1",
  field: "dd_report",
  version: 1,
  name: "dd.pdf",
  size_bytes: 5,
  content_type: "application/pdf",
  uploaded_by: "u-l1",
  uploaded_by_name: "Legal Executive",
  uploaded_at: "2026-11-27T10:00:00Z",
};

/** Storage answering the signed PUT at once. */
class StorageXhr {
  static urls: string[] = [];
  upload = {};
  status = 200;
  onload: (() => void) | null = null;
  open(_: string, url: string) {
    StorageXhr.urls.push(url);
  }
  setRequestHeader() {}
  send() {
    queueMicrotask(() => this.onload?.());
  }
}

test("a document slot uploads for the task, lists the case's versions and submits the confirmed value", async () => {
  vi.stubGlobal("XMLHttpRequest", StorageXhr);
  let uploaded: unknown, sent: unknown;
  let versions: unknown[] = [];
  const calls = drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "GET /app/cases/MX-0001/files": () => versions,
      "POST /app/files/upload": async (r) => {
        uploaded = await r.json();
        return { file_id: "f1", upload_url: "http://storage.test/put?token=t", key: DD_VALUE.key, expires_at: "2026-11-27T12:00:00Z" };
      },
      "POST /app/files/f1/confirm": () => {
        versions = [DD_V1];
        return DD_VALUE;
      },
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent = await r.json();
        return committed;
      },
    },
  });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  const user = userEvent.setup();
  // the form's own file input: the comment thread above it has one too
  const input = screen.getByRole("group", { name: "Fill DD checklist" }).querySelector("input[type=file]") as HTMLInputElement;
  await user.upload(input, new File(["%PDF-"], "dd.pdf", { type: "application/pdf" }));

  expect(await screen.findByRole("button", { name: "Download dd.pdf v1" })).toBeDefined();
  expect(uploaded).toEqual({ task_id: "t-dd", field: "dd_report", name: "dd.pdf", size_bytes: 5 });
  expect(StorageXhr.urls).toEqual(["http://storage.test/put?token=t"]);
  const listed = calls.filter((c) => new URL(c.url).pathname === "/app/cases/MX-0001/files");
  expect(listed.map((c) => new URL(c.url).searchParams.get("field"))).toEqual(["dd_report", "dd_report"]);

  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent).toEqual({ draft_version: 0, watched: {}, seen: {}, values: { dd_report: DD_VALUE } }));
});

test("a workspace without Storage: the slot says uploads aren't available", async () => {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "GET /app/cases/MX-0001/files": () => problem(503, null, "storage_not_configured"),
    },
  });
  expect(await screen.findByText("Uploads aren't available in this workspace")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Choose file" })).toBeNull();
});

test("a user field picks from the people the API lists for this task, and sends the id", async () => {
  const allocate = { ...sampleTask, task: { ...sampleTask.task, id: "t-alloc", name: "Allocate design executive" }, form: { schema: sampleAllocate, layout: sampleAllocate["x-zm-layout"] ?? [] }, show: {}, show_labels: {} };
  let sent: unknown;
  const calls = drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-alloc`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-alloc", name: "Allocate design executive", stage: "design", assignee: null, can_act: true, can_reassign: false, can_escalate: false }] }),
      "GET /app/tasks/t-alloc": () => allocate,
      "GET /app/fields/design_exec/people": () => ({
        department: "Design",
        people: [
          { id: "u-asha", name: "Asha Rao", email: "asha@matrix.test" },
          { id: "u-dev", name: "Dev Menon", email: "dev@matrix.test" },
        ],
      }),
      "POST /app/tasks/t-alloc/submit": async (r) => {
        sent = await r.json();
        return committed;
      },
    },
  });
  const picker = await screen.findByLabelText(/Design executive/, { selector: "input" });
  const user = userEvent.setup();
  await user.click(picker);
  await user.click(await screen.findByRole("option", { name: /Asha Rao/ }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent).toEqual({ draft_version: 0, watched: {}, seen: {}, values: { design_exec: "u-asha" } }));
  const people = calls.find((c) => new URL(c.url).pathname === "/app/fields/design_exec/people");
  expect(new URL(people?.url ?? "").searchParams.get("task_id")).toBe("t-alloc");
});

test.each(["light", "dark"] as const)("axe passes in %s with a form open", async (scheme) => {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => sampleTask },
    scheme,
  });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  await expectNoAxeViolations();
});

test("S3-12: Design L2 reassigns Asha's recce to Ravi from the case; others can't", async () => {
  const recce = { id: "t-r", name: "Site recce", stage: "legal", assignee: "u-asha", can_act: false, can_reassign: true, can_escalate: false };
  let state = sampleCase({ tasks: [recce] });
  let sent: unknown;
  const people = {
    department: "Design",
    people: [
      { id: "u-asha", name: "Asha Rao", email: "asha@x.demo" },
      { id: "u-ravi", name: "Ravi Kumar", email: "ravi@x.demo" },
    ],
    holder_name: "Asha Rao",
    moves_field: true,
  };
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => state,
      "GET /app/tasks/t-r/assignee/candidates": () => people,
      "POST /app/tasks/t-r/assignee": async (r) => {
        sent = await r.json();
        state = sampleCase({ tasks: [{ ...recce, assignee: "u-ravi" }] });
        return { task_id: "t-r", assignee: "u-ravi", assignee_name: "Ravi Kumar", moved: ["t-r"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  expect(await within(dialog).findByText("Now with Asha Rao.")).toBeDefined();
  await user.click(within(dialog).getByRole("combobox", { name: /Who takes it \(Design\)/ }));
  await user.click(await screen.findByRole("option", { name: /Ravi Kumar/ }));
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toEqual({ user_id: "u-ravi" }));
  expect(await screen.findByText("Site recce is now Ravi Kumar's.")).toBeDefined();
});

test("the dialog names a deactivated holder, and says when the later steps stay", async () => {
  const actuals = { id: "t-fc", name: "FC actuals", stage: "closure", assignee: "u-left", can_act: false, can_reassign: true, can_escalate: false };
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [actuals] }),
      // the holder has left, so the candidates (active people) don't include them
      "GET /app/tasks/t-fc/assignee/candidates": () => ({
        department: "Projects",
        people: [{ id: "u-ravi", name: "Ravi Kumar", email: "ravi@x.demo" }],
        holder_name: "Former Exec",
        moves_field: false,
      }),
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: FC actuals" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: FC actuals" });
  expect(await within(dialog).findByText("Now with Former Exec.")).toBeDefined();
  expect(within(dialog).getByText(/Later steps stay with whoever/)).toBeDefined();
});

const asha = { flow: "store_launch", stage: "legal", created: "2026-10-20T09:00:00Z", assignee: "u-asha", assignee_name: "Asha Rao", form_key: null, age_hours: 5 };
const TEAM = [
  { ...asha, id: "t-o", name: "Sign off", case_code: "MX-0001", assignee: "u-bob", assignee_name: "Bob Rao" },
  { ...asha, id: "t-r", name: "Site recce", case_code: "MX-0001" },
  { ...asha, id: "t-2d", name: "2D layout", case_code: "MX-0001" },
  { ...asha, id: "t-x", name: "Site recce", case_code: "MX-0002" },
];

function drawPicking(post: (body: unknown) => unknown, team: () => unknown = () => TEAM) {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({ tasks: [{ id: "t-r", name: "Site recce", stage: "legal", assignee: "u-asha", can_act: false, can_reassign: true, can_escalate: false }] }),
      "GET /app/team/tasks": team,
      "GET /app/tasks/t-r/assignee/candidates": () => ({
        department: "Design",
        people: [{ id: "u-ravi", name: "Ravi Kumar", email: "ravi@x.demo" }],
        holder_name: "Asha Rao",
        moves_field: true,
        reason_required: false,
        has_group: false,
      }),
      "POST /app/tasks/t-r/assignee": async (r) => post(await r.json()),
    },
  });
}

test("Reassign says when the other steps can't be listed, and lists them on Retry", async () => {
  let up = false;
  drawPicking(() => ({}), () => (up ? TEAM : problem(500)));
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  expect(await screen.findByText("Couldn't load your other steps.")).toBeDefined();
  up = true;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("checkbox", { name: /2D layout/ })).toBeDefined();
});

test("Reassign stops at 50 steps, the most one request moves", async () => {
  const many = Array.from({ length: 50 }, (_, i) => ({ ...asha, id: `t-${i}`, name: `Step ${i}`, case_code: "MX-0003" }));
  drawPicking(() => ({}), () => many);
  await userEvent.setup().click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const boxes = (await screen.findAllByRole("checkbox", { name: /^Step / })) as HTMLInputElement[];
  for (const b of boxes.slice(0, 49)) fireEvent.click(b);
  expect(screen.getByText("50 at most at once")).toBeDefined();
  expect(boxes.map((b) => b.disabled)).toEqual([...Array(49).fill(false), true]);
});

async function pickRavi(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  await within(dialog).findByText("Now with Asha Rao.");
  await within(dialog).findByRole("checkbox", { name: /2D layout/ });
  await user.click(within(dialog).getByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Ravi Kumar/ }));
  return dialog;
}

test("issue 499: the dialog lists the steps I may move, with only the opened one ticked", async () => {
  let sent: unknown;
  drawPicking((body) => {
    sent = body;
    return { task_id: "t-r", assignee: "u-ravi", assignee_name: "Ravi Kumar", moved: ["t-r"], not_moved: [] };
  });
  const user = userEvent.setup();
  const dialog = await pickRavi(user);
  const boxes = within(dialog).getAllByRole<HTMLInputElement>("checkbox");
  expect(boxes.map((b) => [b.labels?.[0]?.textContent, b.checked])).toEqual([
    ["Site recce", true],
    ["2D layout · MX-0001 · Asha Rao", false], // the same holder's first
    ["Site recce · MX-0002 · Asha Rao", false],
    ["Sign off · MX-0001 · Bob Rao", false],
    ["Also give them the later steps from this person field", false],
  ]);
  await expectNoAxeViolations();
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toEqual({ user_id: "u-ravi" }));
});

test("issue 499: ticked steps of two cases and the later ones go in one request, and what stayed is named", async () => {
  let sent: unknown;
  drawPicking((body) => {
    sent = body;
    const left = { task_id: "t-x", name: "Site recce", case_code: "MX-0002", reason: "It isn't open any more" };
    return { task_id: "t-r", assignee: "u-ravi", assignee_name: "Ravi Kumar", moved: ["t-r", "t-2d"], not_moved: [left] };
  });
  const user = userEvent.setup();
  const dialog = await pickRavi(user);
  await user.click(within(dialog).getByRole("checkbox", { name: /2D layout/ }));
  await user.click(within(dialog).getByRole("checkbox", { name: /MX-0002/ }));
  await user.click(within(dialog).getByRole("checkbox", { name: /later steps/ }));
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toEqual({ user_id: "u-ravi", later_steps: true, task_ids: ["t-2d", "t-x"] }));
  expect(await screen.findByText("2 steps are now Ravi Kumar's.")).toBeDefined();
  expect(await screen.findByText("Not moved: Site recce on MX-0002 (It isn't open any more)")).toBeDefined();
});

test("issue 499: a refusal names the step that can't move, and the dialog stays", async () => {
  const detail = "Nothing was moved. 2D layout on MX-0001: This person can't take this step.";
  drawPicking(() => Response.json({ type: "about:blank", title: "x", status: 422, detail, request_id: "r", errors: [{ path: "/task_ids/0", message: "x" }], code: null }, { status: 422 }));
  const user = userEvent.setup();
  const dialog = await pickRavi(user);
  await user.click(within(dialog).getByRole("checkbox", { name: /2D layout/ }));
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  expect(await screen.findByText(detail)).toBeDefined();
  expect(within(dialog).getByRole<HTMLInputElement>("checkbox", { name: /2D layout/ }).checked).toBe(true);
});

test("issue 499: a ticked step finished meanwhile is left out of the next try", async () => {
  const sent: unknown[] = [];
  const gone = () => sent.length > 0;
  drawPicking(
    (body) => {
      sent.push(body);
      return sent.length === 1 ? problem(404) : { task_id: "t-r", assignee: "u-ravi", assignee_name: "Ravi Kumar", moved: ["t-r", "t-x"], not_moved: [] };
    },
    () => (gone() ? TEAM.filter((t) => t.id !== "t-2d") : TEAM),
  );
  const user = userEvent.setup();
  const dialog = await pickRavi(user);
  await user.click(within(dialog).getByRole("checkbox", { name: /2D layout/ }));
  await user.click(within(dialog).getByRole("checkbox", { name: /MX-0002/ }));
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(within(dialog).queryByRole("checkbox", { name: /2D layout/ })).toBeNull());
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent).toEqual([
    { user_id: "u-ravi", task_ids: ["t-2d", "t-x"] },
    { user_id: "u-ravi", task_ids: ["t-x"] },
  ]);
});

test("a step the user can't reassign shows no Reassign", async () => {
  drawPage(tasksPage, { path: `${PATH}?tab=tasks`, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findByText("Fill DD checklist");
  expect(screen.queryByRole("button", { name: /^Reassign/ })).toBeNull();
  expect(screen.queryByText("Assigned steps you can reassign")).toBeNull();
});


test("issue 338: an earlier step's amount reads ₹25,00,000 in the task's case data panel", async () => {
  const withRent = {
    ...sampleTask,
    form: { ...sampleTask.form, schema: { ...sampleTask.form.schema, "x-zm-show": ["loi_file", "monthly_rent"] } },
    show: { ...sampleTask.show, monthly_rent: 2500000 },
    show_labels: { ...sampleTask.show_labels, monthly_rent: "Monthly rent" },
    show_types: { ...sampleTask.show_types, monthly_rent: "currency" },
  };
  drawPage(tasksPage, { path: `${PATH}?tab=tasks&task=t-dd`, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => withRent } });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  expect(screen.getByText("Monthly rent").nextElementSibling?.textContent).toBe("₹25,00,000");
});

test("issue 339: an earlier step's carpet area reads 1,200 sq ft in the task's case data panel", async () => {
  const withArea = {
    ...sampleTask,
    form: { ...sampleTask.form, schema: { ...sampleTask.form.schema, "x-zm-show": ["loi_file", "carpet_area"] } },
    show: { ...sampleTask.show, carpet_area: 1200 },
    show_labels: { ...sampleTask.show_labels, carpet_area: "Carpet area" },
    show_types: { ...sampleTask.show_types, carpet_area: "number" },
    show_units: { carpet_area: "sq_ft" },
  };
  drawPage(tasksPage, { path: `${PATH}?tab=tasks&task=t-dd`, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => withArea } });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  expect(screen.getByText("Carpet area").nextElementSibling?.textContent).toBe("1,200 sq ft");
});

test("S2-11: an approval step shows the chain's progress and sends a rejection's reason; the history names it", async () => {
  const appr = {
    ...sampleTask,
    task: { ...sampleTask.task, id: "t-ap", name: "Statutory licences: Legal L3 approval", form_key: "zm:qsr_licences__appr_legal_L3" },
    form: { schema: sampleApproval, layout: [] },
    show: {},
    show_labels: {},
    approval: {
      chain: [
        { name: "Legal L2", department: "legal", department_name: "Legal", level: 2, status: "approved" as const, by: "u-l2", by_name: "Legal Supervisor", at: "2026-10-21T10:00:00Z" },
        { name: "Legal L3", department: "legal", department_name: "Legal", level: 3, status: "pending" as const, by: null, by_name: null, at: null },
      ],
      reasons: [{ id: "title", label: "Title not clear" }],
      send_back_targets: [{ task_id: "qsr_licences", name: "Statutory licences" }],
    },
  };
  const tasks = [{ id: "t-ap", name: appr.task.name, stage: "legal", assignee: null, can_act: true, can_reassign: false, can_escalate: false }];
  let sent: unknown;
  const rejected = {
    ...done,
    task: "qsr_licences__appr_legal_L3",
    task_name: "Statutory licences: Legal L3 approval",
    outcome: "reject",
    outcome_label: "Reject",
    reason: "title",
    reason_label: "Title not clear",
    comment: "Title is disputed",
  };
  let state = sampleCase({ tasks });
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-ap`,
    routes: {
      "GET /app/cases/MX-0001": () => state,
      "GET /app/tasks/t-ap": () => appr,
      "POST /app/tasks/t-ap/submit": async (r) => {
        sent = await r.json();
        state = sampleCase({ tasks: [], history: [rejected] });
        return { ...committed, submission_id: "s9" };
      },
    },
  });
  const progress = await screen.findByRole("list", { name: "Approval progress" });
  expect(progress.textContent).toContain("Legal L2 approved");
  expect(progress.textContent).toContain("Legal L3 pending");
  const user = userEvent.setup();
  await user.type(screen.getByLabelText(/Comment/), "Title is disputed");
  await user.click(screen.getByRole("button", { name: "Reject ▾" }));
  const why = await screen.findByRole("radiogroup", { name: "Why reject it?" });
  await user.click(within(why).getByRole("radio", { name: "Title not clear" }));
  await user.click(screen.getByRole("button", { name: "Reject" }));
  await waitFor(() =>
    expect(sent).toEqual({
      values: { qsr_licences__appr_legal_L3_outcome: "reject", qsr_licences__appr_legal_L3_comment: "Title is disputed" },
      reason: "title",
      draft_version: 0, watched: {},
      seen: {},
    }),
  );
  const table = await screen.findByRole("table", { name: "Decision history" });
  await waitFor(() => expect(rows(table)).toContainEqual(expect.arrayContaining(["Reject", "Title not clear", "Title is disputed"])));
});

// --- S3-34: take, release, ask a colleague, and reassign with a reason -------------------------

const dd = (changes: Record<string, unknown> = {}, task: Record<string, unknown> = {}) => ({
  ...sampleTask,
  ...changes,
  task: { ...sampleTask.task, ...task },
});
const open = `${PATH}?tab=tasks&task=t-dd`;

test("Take claims an unassigned step for me and the form stays", async () => {
  let taken = false;
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({}, { assignee: taken ? "u-me" : null }),
      "POST /app/tasks/t-dd/claim": () => {
        taken = true;
        return { task_id: "t-dd", assignee: "u-me", assignee_name: "Me" };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Take" }));
  expect(await screen.findByText("Taken")).toBeDefined();
  expect(await screen.findByRole("button", { name: "Release" })).toBeDefined();
  expect(screen.queryByRole("button", { name: "Take" })).toBeNull();
});

test("a step held by someone else reads With <name>, with no actions", async () => {
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-dd", name: "Fill DD checklist", stage: "legal", assignee: "u-a", can_act: false, can_reassign: false, can_escalate: false }] }),
      "GET /app/tasks/t-dd": () => dd({ editable: false }, { assignee: "u-a", assignee_name: "Asha Rao" }),
    },
  });
  expect(await screen.findByText("With Asha Rao")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Take" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Release" })).toBeNull();
});

test("issue 712: a step held by someone I may not know says only that", async () => {
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-dd", name: "Fill DD checklist", stage: "legal", assignee: "u-a", can_act: false, can_reassign: false, can_escalate: false }] }),
      "GET /app/tasks/t-dd": () => dd({ editable: false }, { held: true }),
    },
  });
  expect(await screen.findByText("Someone has this step")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Take" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Release" })).toBeNull();
});

test("a step barred by separation of duties reads its reason, with no actions", async () => {
  const reason = "You filled in, helped with or corrected this, or approved an earlier step; someone else must approve";
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-dd", name: "Fill DD checklist", stage: "legal", assignee: null, can_act: false, can_reassign: false, can_escalate: false }] }),
      "GET /app/tasks/t-dd": () => dd({ editable: false, read_only_reason: reason }),
    },
  });
  expect(await screen.findByText(reason)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Take" })).toBeNull();
});

test("whoever holds a step they are kept from can still release it (issue 692)", async () => {
  const reason = "You filled in, helped with or corrected this, or approved an earlier step; someone else must approve";
  let released = false;
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({ editable: false, read_only_reason: reason, can_release: !released }, released ? { assignee: null } : { assignee: "u-me", assignee_name: "Me" }),
      "POST /app/tasks/t-dd/unclaim": () => {
        released = true;
        return { task_id: "t-dd", assignee: null, assignee_name: null };
      },
    },
  });
  await userEvent.setup().click(await screen.findByRole("button", { name: "Release" }));
  expect(await screen.findByText("Released")).toBeDefined();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Release" })).toBeNull());
  expect(screen.queryByRole("button", { name: "Ask a colleague" })).toBeNull();
});

test("a step waiting for an earlier step's details shows why instead of its form (issue 446)", async () => {
  const reason = "The previous step's details are still being saved";
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({ editable: false, saving: true, read_only_reason: reason }),
    },
  });
  expect(await screen.findByText(reason)).toBeDefined();
  expect(screen.getByRole("button", { name: "Check again" })).toBeDefined();
  expect(screen.queryByRole("group", { name: "Fill DD checklist" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
});

test("a 202 says the step was taken and its details are being saved; a 409 says why (issue 446)", async () => {
  let answer: Response = Response.json({ ...committed, status: "completed", message: "Taken; its details are being saved" }, { status: 202 });
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": () => answer,
    },
  });
  const user = userEvent.setup();
  await screen.findByRole("group", { name: "Fill DD checklist" });
  await user.click(within(within(screen.getByRole("group", { name: "Fill DD checklist" })).getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "Yes" }));
  answer = Response.json({ type: "about:blank", title: "Conflict", status: 409, detail: "The previous step's details are still being saved", request_id: "r", errors: null, code: null }, { status: 409 });
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("The previous step's details are still being saved")).toBeDefined();
  expect(screen.getByRole("group", { name: "Fill DD checklist" })).toBeDefined(); // still open
  answer = Response.json({ ...committed, status: "completed", message: "Taken; its details are being saved" }, { status: 202 });
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("Taken; its details are being saved")).toBeDefined();
  await waitFor(() => expect(location()).toBe(`${PATH}?tab=tasks`));
});

test("a value saved since the step was opened is shown beside mine, and replaced only when I say so (issue 477)", async () => {
  const newer = (seen: number) =>
    Response.json(
      {
        type: "about:blank",
        title: "Conflict",
        status: 409,
        detail: "Someone saved another value since you opened this step",
        code: "value_changed",
        changed: [{ field: "dd_title_doc", label: "Title document clear", saved: false, yours: true, by_name: "Asha Rao", at: "2026-12-24T09:00:00Z", seen }],
      },
      { status: 409 },
    );
  const answers = [newer(7), newer(7), newer(8), committed];
  const sent: unknown[] = [];
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => ({ ...sampleTask, seen: { dd_title_doc: 3, note: 4 } }),
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent.push(((await r.json()) as { seen: unknown }).seen);
        return answers.shift();
      },
    },
  });
  const user = userEvent.setup();
  const form = await screen.findByRole("group", { name: "Fill DD checklist" });
  await user.click(within(within(form).getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));

  const both = within(await screen.findByRole("dialog", { name: "Changed since you opened this step" })).getByRole("group", { name: "Title document clear" });
  expect(both.textContent).toMatch(/Saved by Asha Rao, .*: No/);
  expect(both.textContent).toContain("Yours: Yes");
  await user.click(screen.getByRole("button", { name: "Go back" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(sent).toEqual([{ dd_title_doc: 3, note: 4 }]); // nothing replaced, and the form is still open

  await user.click(screen.getByRole("button", { name: "Submit" }));
  await user.click(await screen.findByRole("button", { name: "Replace with mine" }));
  await waitFor(() => expect(sent).toHaveLength(3));
  await user.click(await screen.findByRole("button", { name: "Replace with mine" })); // changed once more: asked again
  await waitFor(() => expect(location()).toBe(`${PATH}?tab=tasks`));
  expect(sent.slice(2)).toEqual([{ dd_title_doc: 7, note: 4 }, { dd_title_doc: 8, note: 4 }]);
});

test("issue 644: where a rule reads it, replacing someone's answer takes a reason", async () => {
  const sent: { replace_reason?: string; seen: unknown }[] = [];
  const asked = { type: "about:blank", title: "Conflict", status: 409, code: "value_changed", changed: [{ field: "dd_title_doc", label: "Title document clear", saved: false, yours: true, by_name: "Asha Rao", at: "2026-12-24T09:00:00Z", seen: 7, needs_reason: true }] };
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => ({ ...sampleTask, seen: { dd_title_doc: 3 } }),
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent.push((await r.json()) as { seen: unknown });
        return sent.length === 1 ? Response.json(asked, { status: 409 }) : { submission_id: "s", status: "committed", case_id: "c", release_version: 1, message: null };
      },
    },
  });
  const user = userEvent.setup();
  const form = await screen.findByRole("group", { name: "Fill DD checklist" });
  await user.click(within(within(form).getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Someone else answered this too" }));
  const replace = dialog.getByRole("button", { name: "Replace with mine" });
  expect(replace).toHaveProperty("disabled", true);
  await user.type(dialog.getByRole("textbox", { name: /Why is yours right/ }), " I saw the original ");
  await expectNoAxeViolations();
  await user.click(replace);
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[1]).toMatchObject({ seen: { dd_title_doc: 7 }, replace_reason: "I saw the original" });
});

test("Release gives a held step back, and an error from the API shows", async () => {
  let refuse = true;
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({}, { assignee: "u-me", assignee_name: "Me" }),
      "POST /app/tasks/t-dd/unclaim": () => {
        if (refuse) return problem(409, [{ path: "/", message: "Nobody holds this step" }]);
        return { task_id: "t-dd", assignee: null, assignee_name: null };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Release" }));
  expect(await screen.findByText("Nobody holds this step")).toBeDefined();
  refuse = false;
  await user.click(screen.getByRole("button", { name: "Release" }));
  expect(await screen.findByText("Released")).toBeDefined();
});

test("Ask a colleague sends them the step, with a reason", async () => {
  let sent: unknown;
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({}, { assignee: "u-me", assignee_name: "Me" }),
      "GET /app/tasks/t-dd/colleagues": () => [{ id: "u-bob", name: "Bob Rao", email: "bob@x.demo" }],
      "POST /app/tasks/t-dd/delegate": async (r) => {
        sent = await r.json();
        return { task_id: "t-dd", assignee: "u-bob", assignee_name: "Bob Rao" };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Ask a colleague" }));
  const dialog = await screen.findByRole("dialog", { name: "Ask a colleague about Fill DD checklist" });
  expect(within(dialog).getByRole("button", { name: "Ask" }).hasAttribute("disabled")).toBe(true);
  await user.click(within(dialog).getByRole("combobox", { name: "Colleague" }));
  await user.click(await screen.findByRole("option", { name: /Bob Rao/ }));
  await user.type(within(dialog).getByRole("textbox", { name: /What do you need/ }), "  second look ");
  await user.click(within(dialog).getByRole("button", { name: "Ask" }));
  await waitFor(() => expect(sent).toEqual({ to: "u-bob", reason: "second look" }));
  expect(await screen.findByText("Asked")).toBeDefined();
});

test("Ask a colleague can name the fields it is about", async () => {
  let sent: unknown;
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({}, { assignee: "u-me" }),
      "GET /app/tasks/t-dd/colleagues": () => [{ id: "u-bob", name: "Bob Rao", email: "bob@x.demo" }],
      "POST /app/tasks/t-dd/delegate": async (r) => {
        sent = await r.json();
        return { task_id: "t-dd", assignee: "u-bob", assignee_name: "Bob Rao" };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Ask a colleague" }));
  const dialog = await screen.findByRole("dialog", { name: "Ask a colleague about Fill DD checklist" });
  await user.click(within(dialog).getByRole("combobox", { name: "Colleague" }));
  await user.click(await screen.findByRole("option", { name: /Bob Rao/ }));
  await user.click(within(dialog).getByRole("combobox", { name: /Which fields/ }));
  await user.click(await screen.findByRole("option", { name: "Title document clear" }));
  await user.click(within(dialog).getByRole("button", { name: "Ask" }));
  await waitFor(() => expect(sent).toEqual({ to: "u-bob", fields: ["dd_title_doc"] }));
});

test("a colleague sends part of the form back, with nothing required of them", async () => {
  let sent: { values: Record<string, unknown> } | undefined;
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({ prefill: {}, delegation: { by_name: "Me", values: null, resolved_at: null, fields: null, filled: [], missing: [] } }, { assignee: "u-me" }),
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent = (await r.json()) as { values: Record<string, unknown> };
        return { submission_id: null, status: "resolved", case_id: null, release_version: null };
      },
    },
  });
  await userEvent.setup().click(await screen.findByRole("button", { name: "Send your answer" }));
  await waitFor(() => expect(sent).toBeDefined());
  expect(await screen.findByText("Your answers went back to the person who asked.")).toBeDefined();
});

test("a cover for someone away has the step's own buttons", async () => {
  const cover = { by_name: "Me", values: null, resolved_at: null, fields: null, kind: "away", filled: [], missing: [] };
  drawPage(tasksPage, {
    path: open,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => dd({ delegation: cover }, { assignee: "u-me" }) },
  });
  expect(await screen.findByRole("button", { name: "Submit" })).toBeDefined();
  expect(screen.queryByRole("button", { name: "Send your answer" })).toBeNull();
});

test("Ask a colleague says when it can't list them", async () => {
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({}, { assignee: "u-me" }),
      "GET /app/tasks/t-dd/colleagues": () =>
        Response.json(
          { type: "about:blank", title: "x", status: 403, detail: "Only whoever holds this step can ask a colleague", request_id: "r", errors: null, code: null },
          { status: 403 },
        ),
    },
  });
  await userEvent.setup().click(await screen.findByRole("button", { name: "Ask a colleague" }));
  expect(await screen.findByText("Only whoever holds this step can ask a colleague")).toBeDefined();
});

test("a colleague who was asked sees where their answers go; the owner sees them prefilled", async () => {
  const delegation = (resolved: string | null) => ({ by_name: "Bob Rao", values: { dd_title_doc: true }, resolved_at: resolved, fields: null, filled: [], missing: [] });
  const asked = drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({ delegation: delegation(null) }, { assignee: "u-me" }),
    },
  });
  expect(await screen.findByText(/You were asked to help/)).toBeDefined();
  expect(screen.queryByRole("button", { name: "Ask a colleague" })).toBeNull(); // no chains
  expect(asked.length).toBeGreaterThan(0);
});

test("the owner is told a colleague answered", async () => {
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () =>
        dd({ delegation: { by_name: "Bob Rao", values: { dd_title_doc: true }, resolved_at: "2026-12-05T10:00:00Z", fields: null, filled: ["Title document"], missing: ["Fire NOC", "Rent"] } }, { assignee: "u-me" }),
    },
  });
  expect(await screen.findByText("Bob Rao filled in Title document. Still to fill in: Fire NOC, Rent.")).toBeDefined();
});

test("a question that ended without an answer doesn't read as answered", async () => {
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => dd({ delegation: { by_name: "Bob Rao", values: null, resolved_at: "2026-12-05T10:00:00Z", fields: null, filled: [], missing: [] } }, { assignee: "u-me" }),
    },
  });
  expect(await screen.findByRole("button", { name: "Ask a colleague" })).toBeDefined();
  expect(screen.queryByText(/Bob Rao/)).toBeNull();
});

test("issue 712: a step goes to several people, who are away or not, and never with the later steps", async () => {
  let sent: unknown;
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-r", name: "Site recce", stage: "design", assignee: "u-ravi", can_act: false, can_reassign: true, can_escalate: false }] }),
      "GET /app/team/tasks": () => [],
      "GET /app/tasks/t-r/assignee/candidates": () => ({
        department: "Design",
        people: ["Meera", "Dev", "Asha"].map((name) => ({ id: name.toLowerCase(), name, email: `${name}@x.demo` })),
        holder_name: "Ravi Kumar",
        moves_field: true,
        away: { dev: "2027-01-03" },
      }),
      "POST /app/tasks/t-r/assignee": async (r) => {
        sent = await r.json();
        return { task_id: "t-r", assignee: null, assignee_name: null, offered_to: ["Meera", "Dev"], moved: ["t-r"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  await user.click(await within(dialog).findByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Meera/ }));
  const later = within(dialog).getByRole<HTMLInputElement>("checkbox", { name: /later steps/ });
  await user.click(later);
  await user.click(within(dialog).getByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Dev.*away until 3\sJan/ }));
  expect([later.checked, later.disabled]).toEqual([false, true]); // the field holds one person
  await expectNoAxeViolations();
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toEqual({ user_ids: ["meera", "dev"] }));
  expect(await screen.findByText("Site recce is for Meera or Dev: whoever takes it first has it.")).toBeDefined();
});

test("issue 712: who has the step can be among several, not alone", async () => {
  let sent: unknown;
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-r", name: "Site recce", stage: "design", assignee: "ravi", can_act: false, can_reassign: true, can_escalate: false }] }),
      "GET /app/team/tasks": () => [],
      "GET /app/tasks/t-r/assignee/candidates": () => ({
        department: "Design",
        people: ["Ravi", "Dev"].map((name) => ({ id: name.toLowerCase(), name, email: `${name}@x.demo` })),
        holder_name: "Ravi",
        moves_field: false,
      }),
      "POST /app/tasks/t-r/assignee": async (r) => {
        sent = await r.json();
        return { task_id: "t-r", assignee: null, assignee_name: null, offered_to: ["Ravi", "Dev"], moved: ["t-r"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  const pick = async (name: RegExp) => {
    await user.click(await within(dialog).findByRole("combobox", { name: /Who takes it/ }));
    await user.click(await screen.findByRole("option", { name }));
  };
  const give = within(dialog).getByRole<HTMLButtonElement>("button", { name: "Give" });
  await pick(/Ravi/);
  expect(give.disabled).toBe(true);
  expect(within(dialog).getByText("It is with them already. Pick someone else too.")).toBeDefined();
  await pick(/Dev/);
  expect(give.disabled).toBe(false);
  await user.click(give);
  await waitFor(() => expect(sent).toEqual({ user_ids: ["ravi", "dev"] }));
});

test("issue 712: a holder gives only the step they hold, and never to its group", async () => {
  let asked = 0;
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-r", name: "Site recce", stage: "design", assignee: "u-ravi", can_act: false, can_reassign: true, can_escalate: false }] }),
      "GET /app/team/tasks": () => {
        asked += 1; // 403 for someone who leads nobody
        return problem(403);
      },
      "GET /app/tasks/t-r/assignee/candidates": () => ({
        department: "Design",
        people: [{ id: "dev", name: "Dev", email: "dev@x.demo" }],
        holder_name: "Ravi Kumar",
        moves_field: false,
        has_group: false,
        holding: true,
      }),
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  await within(dialog).findByText("Now with Ravi Kumar.");
  await user.click(within(dialog).getByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Dev/ }));
  expect(within(dialog).queryByText("Couldn't load your other steps.")).toBeNull();
  expect(within(dialog).queryByRole("button", { name: "Back to its group" })).toBeNull();
  expect(asked).toBe(0);
});

test("issue 712: a holder isn't offered other steps that an earlier dialog loaded", async () => {
  const step = { stage: "design", assignee: "u-asha", can_act: false, can_reassign: true, can_escalate: false };
  const who = { department: "Design", people: [{ id: "dev", name: "Dev", email: "dev@x.demo" }], holder_name: "Asha Rao", moves_field: false };
  let sent: unknown;
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ ...step, id: "t-o", name: "Sign off" }, { ...step, id: "t-r", name: "Site recce" }] }),
      "GET /app/team/tasks": () => TEAM,
      "GET /app/tasks/t-o/assignee/candidates": () => who,
      "GET /app/tasks/t-r/assignee/candidates": () => ({ ...who, holding: true }),
      "POST /app/tasks/t-r/assignee": async (r) => {
        sent = await r.json();
        return { task_id: "t-r", assignee: "dev", assignee_name: "Dev", moved: ["t-r"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Sign off" }));
  await within(await screen.findByRole("dialog")).findByRole("checkbox", { name: /2D layout/ }); // the one they supervise
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await user.click(screen.getByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  await within(dialog).findByText("Now with Asha Rao.");
  expect(within(dialog).queryByRole("checkbox")).toBeNull();
  await user.click(within(dialog).getByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Dev/ }));
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent).toEqual({ user_id: "dev" }));
});

test("issue 712: someone who can't take it any more is named and no longer picked", async () => {
  let left = false;
  const sent: unknown[] = [];
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ id: "t-r", name: "Site recce", stage: "design", assignee: null, can_act: false, can_reassign: true, can_escalate: false }] }),
      "GET /app/team/tasks": () => [],
      "GET /app/tasks/t-r/assignee/candidates": () => ({
        department: "Design",
        people: ["Meera", "Dev", "Asha"].filter((name) => !left || name !== "Dev").map((name) => ({ id: name.toLowerCase(), name, email: `${name}@x.demo` })),
        holder_name: null,
        offered_to: ["Asha", "Ravi"],
        moves_field: false,
      }),
      "POST /app/tasks/t-r/assignee": async (r) => {
        sent.push(await r.json());
        if (left) return { task_id: "t-r", assignee: null, assignee_name: null, offered_to: ["Asha", "Meera"], moved: ["t-r"], not_moved: [] };
        left = true;
        return problem(422, [{ path: "/user_ids/1", message: "They can't do this step" }]);
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Site recce" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Site recce" });
  await within(dialog).findByText("Given to Asha or Ravi. Nobody has taken it yet.");
  const pick = async (name: RegExp) => {
    await user.click(within(dialog).getByRole("combobox", { name: /Who takes it/ }));
    await user.click(await screen.findByRole("option", { name }));
  };
  await pick(/Meera/);
  await pick(/Dev/);
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await screen.findByText("Dev: They can't do this step");
  await pick(/Asha/);
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  await waitFor(() => expect(sent[1]).toEqual({ user_ids: ["meera", "asha"] }));
});

test("reassigning needs the reason the flow asks for, and a group step can go back to its group", async () => {
  const step = { id: "t-g", name: "Check invoice", stage: "legal", assignee: "u-asha", can_act: false, can_reassign: true, can_escalate: false };
  const sent: unknown[] = [];
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [step] }),
      "GET /app/tasks/t-g/assignee/candidates": () => ({
        department: "Finance",
        people: [{ id: "u-ravi", name: "Ravi Kumar", email: "ravi@x.demo" }],
        holder_name: "Asha Rao",
        moves_field: false,
        reason_required: true,
        has_group: true,
      }),
      "POST /app/tasks/t-g/assignee": async (r) => {
        sent.push(await r.json());
        return { task_id: "t-g", assignee: null, assignee_name: null, moved: ["t-g"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Give to someone: Check invoice" }));
  const dialog = await screen.findByRole("dialog", { name: "Give to someone: Check invoice" });
  const group = await within(dialog).findByRole("button", { name: "Back to its group" });
  expect(group.hasAttribute("disabled")).toBe(true); // no reason yet
  await user.type(within(dialog).getByRole("textbox", { name: "Why" }), " Asha is out ");
  await user.click(within(dialog).getByRole("button", { name: "Back to its group" }));
  await waitFor(() => expect(sent).toEqual([{ to_group: true, reason: "Asha is out" }]));
  expect(await screen.findByText("Check invoice is back with its group.")).toBeDefined();
});

test("an L3 who takes over another L3's open approval can decide it at once, without a reload", async () => {
  const name = "Statutory licences: Legal L3 approval";
  let holder = { id: "u-asha", name: "Asha Rao" };
  const mine = () => holder.id === "u-me";
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-ap`,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({ tasks: [{ id: "t-ap", name, stage: "legal", assignee: holder.id, can_act: mine(), can_reassign: true, can_escalate: false }] }),
      "GET /app/tasks/t-ap": () => ({
        ...dd({ editable: mine() }, { id: "t-ap", name, form_key: "zm:qsr_licences__appr_legal_L3", assignee: holder.id, assignee_name: holder.name }),
        form: { schema: sampleApproval, layout: [] },
        show: {},
        show_labels: {},
        prefill: mine() ? { qsr_licences__appr_legal_L3_comment: "Checked with Asha" } : {},
      }),
      "GET /app/tasks/t-ap/assignee/candidates": () => ({
        department: "Legal",
        people: [{ id: "u-me", name: "Ravi Kumar", email: "ravi@x.demo" }],
        holder_name: "Asha Rao",
        moves_field: false,
        reason_required: false,
        has_group: true,
      }),
      "POST /app/tasks/t-ap/assignee": () => {
        holder = { id: "u-me", name: "Ravi Kumar" };
        return { task_id: "t-ap", assignee: "u-me", assignee_name: "Ravi Kumar", moved: ["t-ap"], not_moved: [] };
      },
    },
  });
  const user = userEvent.setup();
  expect(await screen.findByText("With Asha Rao")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  await user.click(screen.getByRole("button", { name: `Give to someone: ${name}` }));
  const dialog = await screen.findByRole("dialog", { name: `Give to someone: ${name}` });
  await user.click(await within(dialog).findByRole("combobox", { name: /Who takes it/ }));
  await user.click(await screen.findByRole("option", { name: /Ravi Kumar/ }));
  await user.click(within(dialog).getByRole("button", { name: "Give" }));
  expect(await screen.findByRole("button", { name: "Approve" })).toBeDefined();
  expect(screen.queryByText("With Asha Rao")).toBeNull();
  expect((screen.getByLabelText(/Comment/) as HTMLTextAreaElement).value).toBe("Checked with Asha"); // the prefill too
});

test("issue 248: escalating the open DD checklist to Legal L3 sends the target and the reason", async () => {
  const base = sampleCase();
  const state = sampleCase({ tasks: base.tasks.map((t) => (t.id === "t-dd" ? { ...t, can_escalate: true } : t)) });
  let sent: unknown;
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: {
      "GET /app/cases/MX-0001": () => state,
      "GET /app/tasks/t-dd": () => sampleTask,
      "GET /app/tasks/t-dd/escalate": () => [
        { target: "next_level", label: "Next level up (Legal L2)", action: "note" },
        { target: { department: "legal", level: 3 }, label: "Legal L3", action: "note" },
      ],
      "POST /app/tasks/t-dd/escalate": async (r) => {
        sent = await r.json();
        return { id: "e-1", task_id: "t-esc", target_label: "Legal L3", action: "note" };
      },
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Escalate Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog", { name: "Escalate Fill DD checklist" });
  await user.click(await within(dialog).findByRole("combobox", { name: "Escalate to" }));
  await user.click(await screen.findByRole("option", { name: "Legal L3" }));
  await user.type(within(dialog).getByRole("textbox", { name: /Why/ }), "Landlord silent");
  await user.click(within(dialog).getByRole("button", { name: "Escalate" }));
  await waitFor(() => expect(sent).toEqual({ target: { department: "legal", level: 3 }, reason: "Landlord silent" }));
  expect(await screen.findByText(/Legal L3 got an escalation of Fill DD checklist/)).toBeDefined();
});

test.each([
  ["reassign", /This hands the step over/, /Fill DD checklist is now with Business admin/],
  ["add", /may do the step too/, /Business admin may now do Fill DD checklist too/],
] as const)("issue 506: a flow that escalates with %s says so before and after", async (action, before, after) => {
  const base = sampleCase();
  const state = sampleCase({ tasks: base.tasks.map((t) => (t.id === "t-dd" ? { ...t, can_escalate: true } : t)) });
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: {
      "GET /app/cases/MX-0001": () => state,
      "GET /app/tasks/t-dd": () => sampleTask,
      "GET /app/tasks/t-dd/escalate": () => [{ target: { role: "business_admin" }, label: "Business admin", action }],
      "POST /app/tasks/t-dd/escalate": () => ({ id: "e-1", task_id: "t-dd", target_label: "Business admin", action }),
    },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Escalate Fill DD checklist" }));
  const dialog = await screen.findByRole("dialog", { name: "Escalate Fill DD checklist" });
  expect(await within(dialog).findByText(before)).toBeDefined();
  expect(within(dialog).queryByText(/answers with a note/)).toBeNull();
  await user.click(await within(dialog).findByRole("combobox", { name: "Escalate to" }));
  await user.click(await screen.findByRole("option", { name: "Business admin" }));
  await user.type(within(dialog).getByRole("textbox", { name: /Why/ }), "Over my limit");
  await user.click(within(dialog).getByRole("button", { name: "Escalate" }));
  expect(await screen.findByText(after)).toBeDefined();
});

test("issue 248: a step whose flow allows no escalation shows no Escalate", async () => {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => sampleTask },
  });
  await screen.findByRole("group", { name: "Fill DD checklist" });
  expect(screen.queryByRole("button", { name: /^Escalate/ })).toBeNull();
});

test("issue 500: a step taken from me reads Taken by <name> under the tasks, with nothing to open", async () => {
  let asked = "";
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks: [], open_tasks: 1, my_tasks: 0 }),
      "GET /app/tasks/taken": (r) => {
        asked = new URL(r.url).search;
        return [{ task_id: "t-dd", name: "Fill DD checklist", item: null, case_code: "MX-0001", flow: "store_launch", stage: "legal", by_name: "Ravi" }];
      },
    },
  });
  const list = await screen.findByRole("list", { name: "Taken by others" });
  expect(list.textContent).toBe("Fill DD checklistTaken by Ravi");
  expect(within(list).queryByRole("button")).toBeNull();
  expect(asked).toBe("?case=MX-0001");
  expect(screen.getByText("Nothing for you to do on this site")).toBeDefined();
});

// issue 463: the case's other open steps, as lines to read
const finance = { state: "taken" as const, departments: [{ key: "finance", name: "Finance" }], user_id: "u-f1", name: "Finn" };
const legal = { state: "not_taken" as const, departments: [{ key: "legal", name: "Legal" }], group: "Legal · L2" };
const openSteps = [
  { task: "t-dd", name: "Fill DD checklist", holder: legal, own_department: true, due_hidden: false },
  { name: "Pay the deposit", holder: finance, own_department: false, due: "2026-10-30T12:30:00Z", due_hidden: false },
  { name: "Review title", holder: legal, own_department: true, due_hidden: false },
  { name: "Name the broker", item: "Shop 4", holder: { state: "hidden" as const, departments: legal.departments }, own_department: true, due_hidden: true },
];
const stepsPage = (props: Record<string, unknown>) => casePage({ tasks: [{ block: "case_tasks", props }] });
const drawSteps = (props: Record<string, unknown>, over = {}) =>
  drawPage(stepsPage(props), { path: `${PATH}?tab=tasks`, routes: { "GET /app/cases/MX-0001": () => sampleCase({ open_steps: openSteps, ...over }) } });

test("issue 463: a step someone else has reads its name, department, holder and deadline, with no button", async () => {
  drawSteps({});
  const table = await screen.findByRole("table", { name: "Other open steps" });
  const [paid, review, broker, ...more] = rows(table);
  expect(paid?.slice(0, 3)).toEqual(["Pay the deposit", "Finance", "Finn"]);
  expect(paid?.[3]).toMatch(/30/);
  expect(review).toEqual(["Review title", "Legal", "Legal · L2 (not taken)", "—"]);
  expect(broker).toEqual(["Name the broker · Shop 4", "Legal", "Hidden", "Hidden"]);
  expect(more).toEqual([]); // the DD checklist is mine: it's above, with its form
  expect(within(table).queryAllByRole("button")).toEqual([]);
  expect(within(table).queryAllByRole("link")).toEqual([]);
  await expectNoAxeViolations();
});

test("issue 549: a step that isn't open yet says what it still waits for", async () => {
  const trigger = (waits_for: string, state: "open" | "failed") => ({ needs: "done", waits_for, full: `${waits_for} done`, stages: ["legal"], any: null, state });
  const waiting_steps = [
    { name: "Draft the lease", stage: "legal", department: "Legal", own_department: true, triggers: [trigger("Review title in Legal", "open"), trigger("Finance", "open")] },
    { name: "Pay the broker", stage: "legal", department: "Finance", own_department: false, triggers: [trigger("Name the broker in Legal", "failed")] },
    { name: "Sign", stage: "legal", department: "Legal", own_department: true, triggers: [{ ...trigger("Review title in Legal", "open"), full: 'Review title in Legal answered "Clear"' }] },
    {
      name: "Hand over",
      stage: "legal",
      department: "Legal",
      own_department: true,
      triggers: [{ ...trigger("x", "open"), full: "at least 2 of 3", any: [{ ...trigger("Finance", "open"), state: "met" as const }, trigger("Design", "open"), trigger("Projects", "failed")] }],
    },
  ];
  drawSteps({}, { waiting_steps });
  const table = await screen.findByRole("table", { name: "Steps not open yet" });
  expect(rows(table)).toEqual([
    ["Draft the lease", "Legal", "Review title in Legal done and Finance done"],
    ["Pay the broker", "Finance", "Name the broker in Legal done (can't happen any more)"],
    ["Sign", "Legal", 'Review title in Legal answered "Clear"'],
    ["Hand over", "Legal", "at least 2 of 3 (Finance done (done), Design done (waiting), Projects done (can't happen any more))"],
  ]);
  await expectNoAxeViolations();
  cleanup();
  drawSteps({ open_steps: "own_department" }, { waiting_steps });
  expect(rows(await screen.findByRole("table", { name: "Steps not open yet" }))).toHaveLength(3);
  cleanup();
  drawSteps({ open_steps: "mine" }, { waiting_steps });
  await screen.findByRole("button", { name: /Fill DD checklist/ });
  expect(screen.queryByRole("table", { name: "Steps not open yet" })).toBeNull();
  cleanup();
  drawSteps({}, { waiting_steps: undefined }); // an API from before
  await screen.findByRole("table", { name: "Other open steps" });
  expect(screen.queryByRole("table", { name: "Steps not open yet" })).toBeNull();
});

test("issue 463: an API from before open_steps still gets the page its tasks", async () => {
  const mine = { id: "t-r", name: "Site recce", stage: "legal", assignee: "u-asha", can_act: true, can_reassign: true, can_escalate: false };
  drawSteps({}, { open_steps: undefined, tasks: [mine] });
  expect(await screen.findByRole("button", { name: "Give to someone: Site recce" })).toBeDefined();
  expect(screen.queryByRole("table", { name: "Other open steps" })).toBeNull();
});

test("issue 463: open_steps keeps my own department's steps, or only mine", async () => {
  drawSteps({ open_steps: "own_department" });
  const table = await screen.findByRole("table", { name: "Other open steps" });
  expect(rows(table).map((r) => r[0])).toEqual(["Review title", "Name the broker · Shop 4"]);
  cleanup();
  drawSteps({ open_steps: "mine" });
  await screen.findByRole("button", { name: /Fill DD checklist/ });
  expect(screen.queryByRole("table", { name: "Other open steps" })).toBeNull();
});

test("issue 463: a step I can reassign says who has it there, and isn't listed twice", async () => {
  const paid = { id: "t-pay", name: "Pay the deposit", stage: "legal", assignee: "u-f1", can_act: false, can_reassign: true, can_escalate: false };
  drawSteps({}, { tasks: [paid], open_steps: [{ ...openSteps[1], task: "t-pay" }] });
  await screen.findByRole("button", { name: "Give to someone: Pay the deposit" });
  expect(screen.getByText(/^Finn · Due .*30/)).toBeDefined();
  expect(screen.queryByRole("table", { name: "Other open steps" })).toBeNull();
});

test("issue 481: an approver sees the clash and must say why both may have the value; sending back needs no reason", async () => {
  const appr = {
    ...sampleTask,
    task: { ...sampleTask.task, id: "t-ap", name: "Legal L3 approval", form_key: "zm:qsr_licences__appr_legal_L3" },
    form: { schema: sampleApproval, layout: [] },
    show: {},
    show_labels: {},
    approval: { chain: [], reasons: [], send_back_targets: [] },
    clashes: [{ label: "GSTIN", message: "GSTIN is already used by MX-0007", accepted_by: null, accepted_reason: null, accepted_at: null }],
  };
  const tasks = [{ id: "t-ap", name: appr.task.name, stage: "legal", assignee: null, can_act: true, can_reassign: false, can_escalate: false }];
  const sent: unknown[] = [];
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-ap`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks }),
      "GET /app/tasks/t-ap": () => appr,
      "POST /app/tasks/t-ap/submit": async (r) => {
        sent.push(await r.json());
        return committed;
      },
    },
  });
  expect(await screen.findByText("GSTIN is already used by MX-0007.")).toBeDefined();
  const user = userEvent.setup();
  const approve = await screen.findByRole("button", { name: "Approve" });
  await user.click(approve);
  expect(await screen.findByText("Say why, or send it back")).toBeDefined();
  const why = screen.getByLabelText("Why may both have it?");
  expect(document.activeElement).toBe(why);
  expect(sent).toEqual([]);
  await expectNoAxeViolations();
  await user.type(why, "Same landlord");
  await user.click(approve);
  await waitFor(() => expect(sent).toEqual([{ draft_version: 0, watched: {}, seen: {}, values: { qsr_licences__appr_legal_L3_outcome: "approve" }, clash_reason: "Same landlord" }]));
});

const TITLE = "Title document clear";
const answerYes = async (user: ReturnType<typeof userEvent.setup>) => {
  const form = await screen.findByRole("group", { name: "Fill DD checklist" });
  await user.click(within(within(form).getByRole("radiogroup", { name: TITLE })).getByRole("radio", { name: "Yes" }));
};

test("a submit whose reply is lost goes again with the same key, and is done once", async () => {
  const sent: { key: string | null; body: string }[] = [];
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent.push({ key: r.headers.get("Idempotency-Key"), body: await r.text() });
        if (sent.length === 1) throw new TypeError("Failed to fetch"); // it landed; its reply didn't come back
        return committed;
      },
    },
  });
  const user = userEvent.setup();
  await answerYes(user);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText(/^Weak connection\. Still sending/)).toBeDefined();
  expect(await screen.findByText("Fill DD checklist is done.", {}, { timeout: 3000 })).toBeDefined();
  expect(sent).toHaveLength(2);
  expect(sent[1]).toEqual(sent[0]);
});

test("after an answer that says nothing of it (401) the next press keeps the key; after a clear refusal it is a new submission", async () => {
  const keys: (string | null)[] = [];
  const answers = [problem(401), problem(409), committed];
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": (r) => {
        keys.push(r.headers.get("Idempotency-Key"));
        return answers.shift();
      },
    },
  });
  const user = userEvent.setup();
  await answerYes(user);
  for (const n of [1, 2, 3]) {
    await user.click(await screen.findByRole("button", { name: "Submit" }));
    await waitFor(() => expect(keys).toHaveLength(n));
  }
  expect(keys[1]).toBe(keys[0]);
  expect(keys[2]).not.toBe(keys[1]);
});

test("answers changed after such an answer don't go under the old key: what became of the first is asked first", async () => {
  const sent: { key: string | null; title: unknown }[] = [];
  const answers = [problem(401), committed];
  drawPage(tasksPage, {
    path: open,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase(),
      "GET /app/tasks/t-dd": () => sampleTask,
      "POST /app/tasks/t-dd/submit": async (r) => {
        sent.push({ key: r.headers.get("Idempotency-Key"), title: ((await r.json()) as { values: Record<string, unknown> }).values.dd_title_doc });
        return answers.shift();
      },
    },
  });
  const user = userEvent.setup();
  await answerYes(user);
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  await user.click(within(screen.getByRole("radiogroup", { name: TITLE })).getByRole("radio", { name: "No" }));
  await user.click(await screen.findByRole("button", { name: "Submit" }));
  expect(await screen.findByText(/What you changed since wasn't sent/)).toBeDefined();
  expect(sent[1]).toEqual(sent[0]); // the first press's answers, under its key
});

const request = { id: "md-1", name: "Fire NOC number", stage: "legal", assignee: null, can_act: true, can_reassign: false, can_escalate: false, kind: "missing_details" as const };

test("issue 718: a step and a request for missing details on one site each open", async () => {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ tasks: [...sampleCase().tasks, request] }), "GET /app/tasks/t-dd": () => sampleTask },
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Fill DD checklist/ }));
  expect(await screen.findByRole("group", { name: "Fill DD checklist" })).toBeDefined();
  expect(screen.getByText("Details are missing")).toBeDefined();
  await user.click(screen.getByRole("link", { name: "Fire NOC number" }));
  await waitFor(() => expect(location()).toBe("/app/missing-details/md-1"));
});

test("issue 718: an old ?task= link to a request goes to its own page", async () => {
  drawPage(tasksPage, { path: `${PATH}?tab=tasks&task=md-1`, routes: { "GET /app/cases/MX-0001": () => sampleCase({ tasks: [request] }) } });
  await waitFor(() => expect(location()).toBe("/app/missing-details/md-1"));
});

test("issue 718: a request asked of someone else is only named", async () => {
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=md-1`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ tasks: [{ ...request, can_act: false }] }) },
  });
  expect(await screen.findByText("Fire NOC number")).toBeDefined();
  expect(screen.queryByRole("link", { name: "Fire NOC number" })).toBeNull();
  expect(location()).toBe(`${PATH}?tab=tasks&task=md-1`);
});

const GONE = "This step is done or was given to someone else.";

test("issue 718: a link to a step the site no longer has says so, above its current steps", async () => {
  drawPage(tasksPage, { path: `${PATH}?tab=tasks&task=t-old`, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  expect(await screen.findByText(GONE)).toBeDefined();
  expect(screen.getByRole("button", { name: /Fill DD checklist/ })).toBeDefined();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test("issue 718: a step somebody finished since the page loaded says so, and the site's steps are read again", async () => {
  let state = sampleCase();
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks`,
    routes: {
      "GET /app/cases/MX-0001": () => state,
      "GET /app/tasks/t-dd": () => {
        state = sampleCase({ tasks: [] });
        return problem(404);
      },
    },
  });
  await userEvent.setup().click(await screen.findByRole("button", { name: /Fill DD checklist/ }));
  expect(await screen.findByText(GONE)).toBeDefined();
  await waitFor(() => expect(screen.queryByRole("button", { name: /Fill DD checklist/ })).toBeNull());
  expect(screen.getAllByText(GONE)).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test("issue 718: an unreachable server and an error of its own read apart, both with Retry", async () => {
  let answer = (): unknown => {
    throw new TypeError("Failed to fetch");
  };
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=t-dd`,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => answer() },
  });
  expect(await screen.findByText("Couldn't reach the server.")).toBeDefined();
  const user = userEvent.setup();
  answer = () => problem(500);
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Couldn't load this task.")).toBeDefined();
  answer = () => sampleTask;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("group", { name: "Fill DD checklist" })).toBeDefined();
});

test("issue 718: a step newer than the kept site isn't called done while the site is read again", async () => {
  let answer: () => unknown = () => sampleCase({ tasks: [] });
  drawPage(tasksPage, { path: `${PATH}?tab=tasks`, routes: { "GET /app/cases/MX-0001": () => answer(), "GET /app/tasks/t-dd": () => sampleTask } });
  await screen.findByText("Nothing for you to do on this site");
  follow("/app");
  let arrive = () => {};
  answer = () => new Promise((done) => (arrive = () => done(sampleCase())));
  follow(`${PATH}?tab=tasks&task=t-dd`);
  await screen.findByText("Nothing for you to do on this site"); // the kept copy
  expect(screen.queryByText(GONE)).toBeNull();
  arrive();
  expect(await screen.findByRole("group", { name: "Fill DD checklist" })).toBeDefined();
});

test("issue 844: a missing approval opens as a step, saying why, with nothing to take and no thread of its own", async () => {
  const id = "missing:5d1f";
  const name = "Agreement check: Legal L3 approval";
  const asked = { id, name, stage: "legal", assignee: null, can_act: true, can_reassign: false, can_escalate: false, kind: "missing_approval" as const };
  let sent: unknown;
  let tasks = [asked];
  drawPage(tasksPage, {
    path: `${PATH}?tab=tasks&task=${id}`,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ tasks }),
      [`GET /app/tasks/${encodeURIComponent(id)}`]: () => ({ ...sampleTask, task: { ...sampleTask.task, id, name, assignee: null, kind: "missing_approval" }, form: { schema: sampleApproval, layout: [] }, show: {}, show_labels: {} }),
      "GET /app/missing-approvals/5d1f": () => ({
        id: "5d1f", case_code: "MX-0001", name, step: "check", status: "open", why: "The approval is new", release_version: 5,
        entries: [], log: [], labels: {}, types: {}, units: {}, waits_before: [], owed: null,
      }),
      [`POST /app/tasks/${encodeURIComponent(id)}/submit`]: async (r) => {
        sent = await r.json();
        tasks = [];
        return committed;
      },
    },
  });
  expect(await screen.findByText("The approval is new. Release v5 asks for it.")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Take" })).toBeNull();
  expect(screen.queryByText("Task comments")).toBeNull();
  expect(screen.queryByText(/^Take this step/)).toBeNull();
  await userEvent.setup().click(await screen.findByRole("button", { name: "Approve" }));
  await waitFor(() => expect(sent).toMatchObject({ values: { qsr_licences__appr_legal_L3_outcome: "approve" } }));
  expect(await screen.findByText("Nothing for you to do on this site")).toBeDefined();
});

test("issue 844: before sending the step ahead of a stage that waits, its person reads whom it waits for", async () => {
  const waits = {
    id: "5d1f", name: "Agreement check: Legal L3 approval", status: "open", asked: ["Legal · L3"], since: "2026-12-30T10:00:00Z",
    waits_before: [{ stage: "fitout", name: "Fit-out", after: ["legal"] }], waiting: [],
  };
  drawPage(tasksPage, {
    path: open,
    routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/tasks/t-dd": () => sampleTask, "GET /app/cases/MX-0001/missing-approvals": () => [waits] },
  });
  expect(await screen.findByText(/It needs Agreement check: Legal L3 approval\. .*You can send your step\./)).toBeDefined();
});
