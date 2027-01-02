// An approval a newer release added (#844), on the client app's own pages in a real browser, desktop and phone: the next
// team's locked step in My work, the site's page, the approver's request, and the admin's list with both decisions. The API answers from here, so
// like the other design checks this needs only the client app's dev server.
import { expect, test, type Page } from "@playwright/test";
import { audit, blocking, describe, settle } from "../axe";

const AT = "2026-12-30T09:00:00Z";
const NAME = "Agreement check: Legal L3 approval";
const CODE = "MX-0001";

const UI = {
  archive: false,
  client: { name: "Matrix Retail", theme: "quartz", accent: "teal" },
  release: { version: 5 },
  locale: { currency: "INR", number_format: "en-IN", country: "IN", timezone: "Asia/Kolkata" },
  nav: [{ page: "home", label: "Home", visible_to: ["*"] }],
  pages: [
    { key: "home", layout: "standard", regions: { main: [{ block: "task_inbox", props: { scope: "mine" } }] } },
    { key: "site", layout: "case", flow: "launch", regions: { header: [{ block: "case_header", props: {} }], overview: [], tasks: [{ block: "case_tasks", props: {} }] } },
  ],
  flows: [
    {
      key: "launch", name: "Store launch", case_label: "Site", case_label_plural: "Sites", icon: "store", case_code: "MX-{seq:4}",
      stages: [{ key: "legal", name: "Legal", department: "legal", after: [] }, { key: "fitout", name: "Fit-out", department: "projects", after: ["legal"] }],
      start_fields: [], step_fields: [], unique_fields: [], start_form: null, statuses: [], status_from: "highest_rank", document_fields: [],
    },
  ],
};
const ME = {
  id: "u1", name: "Asha Rao", email: "asha@example.test", is_client_admin: true, preview: false, access_pending: false, leads: false,
  client: { name: "Matrix Retail", slug: "matrix-retail" }, memberships: [{ department: "projects", level: 1, scope: "own" }], preferences: {},
};
const stage = (key: string, name: string, state: string) => ({ key, name, department: key, state, started_at: state === "queued" ? null : AT, ended_at: state === "done" ? AT : null, paused_seconds: 0 });
const CASE = {
  id: "c1", code: CODE, title: "Indiranagar", flow: "launch", status: "open", created_at: AT, priority: null, fields: {}, hidden_fields: [], stages: [stage("legal", "Legal", "done"), stage("fitout", "Fit-out", "queued")],
  can_repair: false, can_withdraw: false, can_set_priority: false, priority_by_hand: false, withdraw_reason_required: false, can_close: false, can_archive: false, can_restore: false, junked: false,
  can_hold: false, on_hold: false, archived: null, start_rules: false, receivable: [], sections: [], tasks: [], open_steps: [], history: [], events: [], starting: [], started_from: null, linked: [], business_statuses: {},
};
const request = (n: number, over: object = {}) => ({
  id: `a${n}`, case_code: `MX-000${n}`, business_code: null, flow: "launch", stage: "legal", step: "check_ok", name: NAME, why: "The approval is new", release_version: 5, status: "to_choose",
  asked: ["Legal · L3"], waits_before: ["Fit-out"], since: AT, entries: [], labels: {}, types: {}, units: {}, log: [], owed: null, ...over,
});
// what the approver opens: the step's answers to read, and the approval's own two answers
const MINE = { id: "missing:a1", name: NAME, stage: "legal", assignee: null, can_act: true, can_reassign: false, item: null, can_escalate: false, kind: "missing_approval" };
const ENTRY = { label: null, by_name: "Ravi", at: AT, values: {}, files: [] };
const DECIDE = {
  schema: {
    type: "object",
    required: ["ok_outcome"],
    properties: {
      ok_outcome: { type: "string", title: "Decision", enum: ["approve", "refuse"], "x-zm-type": "outcome", "x-zm-options": [{ id: "approve", label: "Approve" }, { id: "refuse", label: "Refuse" }] },
      ok_comment: { type: "string", title: "Comment", "x-zm-type": "textarea" },
    },
    "x-zm-show": ["rent"],
  },
  layout: [],
};
const DETAIL = {
  task: { id: MINE.id, name: NAME, form_key: "zm:ok", flow: "launch", stage: "legal", case_code: CODE, business_code: null, created: AT, due: null, assignee: null, assignee_name: null, priority: 50, follow_up: null, item: null, kind: "missing_approval", release_version: 5, decision: true, on_hold: false, held: false },
  case: { id: "c1", code: CODE, flow: "launch", status: "open", release_version: 5, created_at: AT, process_instance_id: "p1" },
  editable: true, read_only_reason: null, can_release: false, form: DECIDE, show: { rent: 250000 }, show_labels: { rent: "Rent" }, show_types: { rent: "currency" }, show_units: {},
  prefill: {}, given: {}, approval: null, clashes: [], seen: {}, delegation: null, draft: null, earlier: null, returned: null, saving: false,
};
const ANSWERS: Record<string, unknown> = {
  "POST /auth/refresh": { access_token: "t", token_type: "bearer", expires_in: 900 },
  "GET /app/me": ME,
  "GET /app/ui": UI,
  [`GET /app/cases/${CODE}`]: CASE,
  [`GET /app/cases/${CODE}/missing-approvals`]: [
    { id: "a1", name: NAME, status: "open", asked: ["Legal · L3"], since: AT, waits_before: [{ stage: "fitout", name: "Fit-out", after: ["legal"] }], waiting: ["Fit-out"], by_name: null, text: "" },
  ],
  "GET /app/missing-approvals/waiting": [{ case_code: CODE, business_code: null, flow: "launch", stage: "Fit-out", step: "Start the fit-out", needs: [NAME], asked: ["Legal · L3"], since: AT }],
  "GET /app/admin/attention/missing-approvals": [
    { cause: "to_choose", working_days: 0, now: ["Design", "Legal"], request: request(1) },
    { cause: "refused", working_days: 1, now: ["Design"], request: request(2, { status: "refused", log: [{ status: "refused", at: AT, by_name: "Dev Shah", text: "The rent on the first floor is wrong" }] }) },
    { cause: "late", working_days: 6, now: [], request: request(3, { status: "open", waits_before: [] }) },
  ],
  "GET /app/admin/release-change": { to_version: 5, older: [], change: null, moves: [] },
  "POST /app/admin/missing-approvals/choices": {
    groups: [{ department: "legal", level: 2, role: null, label: "Legal L2", people: 2 }],
    people: [{ id: "u2", name: "Ravi", email: "ravi@example.test", why_not: "They did this work, or approved another step of it" }, { id: "u3", name: "Dev Shah", email: "dev@example.test", why_not: null }],
  },
};

/** The API, from ANSWERS; a list for anything else, as for an empty client. */
async function answer(page: Page, others: Record<string, unknown> = {}): Promise<{ key: string; body: unknown }[]> {
  const sent: { key: string; body: unknown }[] = [];
  await page.route(/^http:\/\/localhost:8000\//, async (route) => {
    const r = route.request();
    const cors = { "access-control-allow-origin": new URL(page.url()).origin, "access-control-allow-credentials": "true", "access-control-allow-headers": "*, authorization, content-type, idempotency-key", "access-control-allow-methods": "*" };
    if (r.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    const key = `${r.method()} ${decodeURIComponent(new URL(r.url()).pathname)}`;
    if (r.method() !== "GET") sent.push({ key, body: r.postDataJSON() as unknown });
    const ids = (r.postDataJSON() as { ids?: string[] } | null)?.ids ?? [];
    return route.fulfill({ status: 200, headers: cors, json: others[key] ?? ANSWERS[key] ?? ids.map((id) => ({ id, case_code: null, problem: null })) });
  });
  return sent;
}

const wide = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);

/** One screen: a picture, no blocking accessibility finding, and no sideways scroll. */
async function check(page: Page, name: string, picture: string) {
  await settle(page);
  await page.screenshot({ path: picture, fullPage: true });
  expect(describe((await audit(page)).violations.filter(blocking)), name).toEqual([]);
  expect(await wide(page), `${name}: no sideways scroll`).toBeLessThanOrEqual(0);
}

for (const [device, viewport] of [["desktop", { width: 1280, height: 900 }], ["phone", { width: 375, height: 812 }]] as const)
  for (const scheme of ["light", "dark"] as const) {
    test(`approval missing · ${device} · ${scheme}`, async ({ page }, info) => {
      await page.setViewportSize(viewport);
      await page.emulateMedia({ colorScheme: scheme });
      const sent = await answer(page);
      const look = (name: string) => check(page, name, info.outputPath(`approvals-${name}-${device}-${scheme}.png`));

      await page.goto("/app");
      const locked = page.getByRole("region", { name: "Waiting for an approval" });
      await expect(locked.getByText("Start the fit-out")).toBeVisible();
      await expect(locked.getByRole("link")).toHaveCount(0); // it says why, and can't be opened
      await look("my-work");

      await page.goto(`/app/cases/${CODE}`);
      await expect(page.getByRole("alert", { name: "Fit-out waits for an approval" })).toContainText("Asked: Legal · L3");
      await look("site");

      await page.goto("/app/admin/attention");
      await page.getByRole("button", { name: new RegExp(`${NAME}.*3 sites`) }).click();
      await expect(page.getByRole("checkbox", { name: "MX-0002" })).toBeChecked();
      await look("attention");
      await page.getByRole("checkbox", { name: "MX-0002" }).uncheck();

      await page.getByRole("button", { name: /^Ask another level or person/ }).click();
      await page.getByRole("combobox", { name: "Ask" }).click();
      await expect(page.getByRole("option", { name: /^Ravi: They did this work/ })).toBeVisible();
      await look("ask");
      await page.getByRole("option", { name: "Dev Shah" }).click();
      await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();

      await page.getByRole("button", { name: /^Go on without it/ }).click();
      await page.getByLabel(/Reason/).fill("Checked on paper");
      await look("waive");
      await page.getByRole("dialog").getByRole("button", { name: "Go on without it" }).click();
      await expect.poll(() => sent.at(-1)).toEqual({ key: "POST /app/admin/missing-approvals/waive", body: { ids: ["a1", "a3"], reason: "Checked on paper" } });

      await expect(page.getByRole("dialog")).toHaveCount(0);
      await page.getByRole("button", { name: "Ask Legal · L3" }).click();
      await expect.poll(() => sent.at(-1)).toEqual({ key: "POST /app/admin/missing-approvals/ask", body: { ids: ["a1", "a3"] } });
    });

    test(`asked for an approval · ${device} · ${scheme}`, async ({ page }, info) => {
      await page.setViewportSize(viewport);
      await page.emulateMedia({ colorScheme: scheme });
      const sent = await answer(page, {
        "GET /app/tasks": [DETAIL.task],
        "GET /app/missing-approvals/waiting": [],
        [`GET /app/cases/${CODE}`]: { ...CASE, tasks: [MINE] },
        [`GET /app/tasks/${MINE.id}`]: DETAIL,
        "GET /app/missing-approvals/a1": request(1, { status: "open", entries: [ENTRY] }),
        [`POST /app/tasks/${MINE.id}/submit`]: { submission_id: "s1", status: "committed", case_id: "c1", release_version: 5, message: null },
      });
      await page.goto("/app");
      await expect(page.getByText("Approval missing").first()).toBeVisible();
      await check(page, "asked", info.outputPath(`approvals-asked-${device}-${scheme}.png`));
      await page.getByText(NAME).first().click();
      await expect(page.getByText("The approval is new. Release v5 asks for it.")).toBeVisible();
      await expect(page.getByRole("button", { name: "Take" })).toHaveCount(0);
      await check(page, "decide", info.outputPath(`approvals-decide-${device}-${scheme}.png`));
      await page.getByRole("button", { name: "Approve" }).click();
      await expect.poll(() => sent.at(-1)).toMatchObject({ key: `POST /app/tasks/${MINE.id}/submit`, body: { values: { ok_outcome: "approve" } } });
    });

    // issue 747: a step that was submitted and waits to be sent on
    test(`a submit on its way · ${device} · ${scheme}`, async ({ page }, info) => {
      await page.setViewportSize(viewport);
      await page.emulateMedia({ colorScheme: scheme });
      const said = "Saved. It's being sent to the next step, so you can close this page";
      const task = { ...DETAIL.task, id: "t1", name: "Rent check", kind: "step", sending: "waiting" };
      const answers: Record<string, unknown> = {
        "GET /app/tasks": [task],
        "GET /app/missing-approvals/waiting": [],
        [`GET /app/cases/${CODE}`]: { ...CASE, tasks: [{ ...MINE, id: "t1", name: "Rent check", kind: "step" }] },
        "GET /app/tasks/t1": { ...DETAIL, task, editable: false, read_only_reason: said },
      };
      const sent = await answer(page, answers);
      await page.goto("/app");
      await expect(page.getByText("Sending…")).toBeVisible();
      await page.getByText("Rent check").first().click();
      await expect(page.getByText(said)).toBeVisible();
      await expect(page.getByRole("button", { name: "Approve" })).toHaveCount(0);
      await check(page, "sending", info.outputPath(`sending-${device}-${scheme}.png`));
      answers["GET /app/tasks/t1"] = { ...DETAIL, task: { ...task, sending: null }, prefill: { ok_comment: "Checked with the landlord" } };
      await page.getByRole("button", { name: "Edit" }).click();
      await expect(page.getByRole("textbox", { name: "Comment", exact: true })).toHaveValue("Checked with the landlord");
      expect(sent.at(-1)?.key).toBe("POST /app/tasks/t1/take-back");
    });
  }
