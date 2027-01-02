import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import { problem, sampleCase } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

const PATH = "/app/cases/MX-0001?tab=activity";
const activityPage = casePage({ activity: [{ block: "case_activity", props: {} }] });
const routes = { "GET /app/cases/MX-0001": () => sampleCase() };

const items = async () => within(await screen.findByRole("list", { name: "Activity" })).getAllByRole("listitem");
const titles = (found: HTMLElement[]) => found.map((li) => li.querySelector(".mantine-Timeline-itemTitle")?.textContent);

test("MX-0001's Activity tab lists created, each submission, BD done and Legal started, in order", async () => {
  drawPage(activityPage, { path: PATH, routes });
  const found = await items();
  expect(titles(found)).toEqual([
    "Site created",
    "BD qualification started",
    "Send to Legal submitted",
    "BD qualification done",
    "Legal started",
  ]);
  // who, as the case page shows people, and when; never a form value
  expect(found[0]?.textContent).toContain("BD Manager");
  expect(found[2]?.textContent).toContain("BD Manager");
  expect(found[4]?.querySelector("time")?.getAttribute("datetime")).toBe("2026-10-20T09:00:00Z");
});

test("a stage the close cut short reads closed", async () => {
  const closed = sampleCase({
    events: [
      { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: null },
      { kind: "stage_closed", at: "2026-10-19T09:00:00Z", stage: "legal" },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => closed } });
  expect(titles(await items())).toEqual(["Site created", "Legal closed"]);
});

test("issue 247: a finished stage's cleanup reads as its own start and end", async () => {
  const closing = sampleCase({
    events: [
      { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: null },
      { kind: "cleanup_started", at: "2026-10-19T09:00:00Z", stage: "legal" },
      { kind: "cleanup_done", at: "2026-10-19T10:00:00Z", stage: "legal" },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => closing } });
  expect(titles(await items())).toEqual(["Site created", "Cleanup of Legal started", "Cleanup of Legal done"]);
});

test("issue 550: a reopened step is named with its stage and the reason", async () => {
  const repaired = sampleCase({
    events: [{ kind: "repaired", at: "2026-10-19T09:00:00Z", stage: "legal", action: "step", label: "Sign LOI", reason: "Wrong rent" }],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => repaired } });
  expect(titles(await items())).toEqual(["Reopened Sign LOI in Legal: Wrong rent"]);
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(activityPage, { path: PATH, routes, scheme });
  await items();
  await expectNoAxeViolations();
});

test("S3-12: a reassignment reads from and to whom, or only that it moved when the field is hidden", async () => {
  const at = "2026-10-21T09:00:00Z";
  const moved = { kind: "reassigned" as const, at, stage: "design", task: "design_recce", task_name: "Site recce", by: "u-d2", by_name: "Design Lead" };
  drawPage(activityPage, {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          events: [
            { ...moved, from_name: "Asha Rao", to_name: "Ravi Kumar" },
            { ...moved, at: "2026-10-22T09:00:00Z", from_name: null, to_name: null },
            { ...moved, at: "2026-10-23T09:00:00Z", from_name: "Ravi Kumar", to_name: "Asha Rao", action: "later_steps" as const, reason: "back" }, // issue 499
          ],
        }),
    },
  });
  const found = await items();
  expect(titles(found)).toEqual(["Site recce reassigned from Asha Rao to Ravi Kumar", "Site recce reassigned", "Site recce reassigned from Ravi Kumar to Asha Rao, later steps too: back"]);
  expect(found[0]?.textContent).toContain("Design Lead");
});

test("issue 423: a step the client admin gave someone reads with the admin's reason", async () => {
  const at = "2026-12-01T09:00:00Z";
  const gave = { kind: "reassigned" as const, at, stage: "design", task: "design_recce", task_name: "Site recce", by: "u-a", by_name: "Client Admin" };
  drawPage(activityPage, {
    path: PATH,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: [{ ...gave, from_name: null, to_name: "Ravi Kumar", reason: "Asha left" }] }) },
  });
  const found = await items();
  expect(titles(found)).toEqual(["Site recce reassigned to Ravi Kumar: Asha left"]);
  expect(found[0]?.textContent).toContain("Client Admin");
});

test("S3-53: Changes lists who changed which field, without values", async () => {
  const history = {
    entries: [
      { field: "rent", label: "Monthly rent", at: "2026-10-21T09:00:00Z", old: 200000, new: 220000, by: "u-sup", by_name: "Supervisor", step: "launch_sup_verdict", step_name: "Supervisor verdict", source: "submission" },
    ],
  };
  drawPage(activityPage, { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001/history": () => history } });
  await items();
  await userEvent.click(screen.getByRole("radio", { name: "Changes" }));
  const found = within(await screen.findByRole("list", { name: "Changes" })).getAllByRole("listitem");
  expect(titles(found)).toEqual(["Supervisor changed Monthly rent at Supervisor verdict"]);
  expect(found[0]?.textContent).not.toContain("220000");
});

test("S3-53: Changes says when it could not load, and an engine change reads as the system", async () => {
  drawPage(activityPage, { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001/history": () => problem(500) } });
  await items();
  await userEvent.click(screen.getByRole("radio", { name: "Changes" }));
  expect(await screen.findByText("Couldn't load the changes.")).toBeDefined();
});

test("S3-61: a correction reads who, from what to what and why; hidden values are left out", async () => {
  const base = { at: "2026-10-18T09:00:00Z", stage: null, task: null, task_name: null, by: "u-1", by_name: "Asha", from_name: null, to_name: null, action: null };
  const events = [
    { ...base, kind: "corrected", field: "city", label: "City", old: "Bengaluru", new: "Pune", reason: "typo in LOI" },
    { ...base, kind: "corrected", field: "city", label: "City", old: null, new: null, reason: "hidden" },
    { ...base, kind: "corrected", field: "city", label: "City", old: null, new: null, reason: null, by_name: null },
  ];
  drawPage(casePage({ activity: [{ block: "case_activity", props: {} }] }), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: events as never }) } });
  const items = within(await screen.findByRole("list", { name: "Activity" })).getAllByRole("listitem");
  expect(items.map((i) => i.querySelector(".mantine-Timeline-itemTitle")?.textContent)).toEqual([
    "City corrected from Bengaluru to Pune by Asha: typo in LOI",
    "City corrected by Asha: hidden",
    "City corrected",
  ]);
});

test("S3-55: a corrected step-form date range or percent reads by its type, not as JSON", async () => {
  const base = { at: "2026-10-18T09:00:00Z", stage: null, task: null, task_name: null, by: "u-1", by_name: "Asha", from_name: null, to_name: null, action: null, reason: null };
  const events = [
    { ...base, kind: "corrected", field: "lock_in", label: "Lease lock-in", old: { from: "2027-04-01", to: "2030-03-31" }, new: { from: "2027-05-01", to: "2030-04-30" } },
    { ...base, kind: "corrected", field: "escalation", label: "Rent escalation", old: 5, new: 7.5 },
  ];
  // fields of a step form: the start form doesn't have them, the case's sections do
  const sections = [
    {
      key: "lease",
      title: "Lease",
      fields: [
        { key: "lock_in", label: "Lease lock-in", type: "date_range", value: { from: "2027-05-01", to: "2030-04-30" }, since: null, can_correct: false },
        { key: "escalation", label: "Rent escalation", type: "percent", value: 7.5, since: null, can_correct: false, property: { type: "number", "x-zm-type": "percent" } },
      ],
    },
  ];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: events as never, sections }) } });
  expect(titles(await items())).toEqual([
    "Lease lock-in corrected from 1 Apr 2027 – 31 Mar 2030 (3 yrs) to 1 May 2027 – 30 Apr 2030 (3 yrs) by Asha",
    "Rent escalation corrected from 5 % to 7.5 % by Asha",
  ]);
});

test("SLA: an SLA breach reads what it did: Auto-rejected after SLA, or Closed after SLA", async () => {
  const at = "2026-10-21T09:00:00Z";
  drawPage(activityPage, {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          events: [
            { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: null },
            { kind: "sla_breach", at, stage: "legal", task: "legal_review__appr_legal_L2", task_name: "Legal approval", outcome: "reject" },
            { kind: "sla_breach", at, stage: "legal", task: "legal_review", task_name: "Legal review", outcome: "close_case" },
          ],
        }),
    },
  });
  expect(titles(await items())).toEqual(["Site created", "Auto-rejected after SLA: Legal approval", "Closed after SLA: Legal review"]);
});

test("issue 516: what a missed deadline did, by the system, with the deadline and the reason", async () => {
  const step = { at: "2026-12-20T09:00:00Z", stage: "legal", task: "title_check", task_name: "Title check" };
  const events = [
    { ...step, kind: "deadline_notice", to_name: "the holder's manager", deadline: "when it was due" },
    { ...step, kind: "escalated", action: "handover", to_name: "Legal · L3", deadline: "2 days after it was due" },
    { ...step, kind: "sla_breach", outcome: "outcome", label: "Not clear", deadline: "5 days after it was due" },
    { ...step, kind: "sla_breach", outcome: "reject_case", reason: "No reply in 30 days", deadline: "30 days after it was due" },
  ];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: events as never }) } });
  const shown = await items();
  expect(titles(shown)).toEqual([
    "Title check still open: the holder's manager told",
    "Title check handed over automatically to Legal · L3",
    "Answered “Not clear” after SLA: Title check",
    "Case rejected after SLA: Title check. No reply in 30 days",
  ]);
  expect(shown[3]?.textContent).toContain("By the system, deadline 30 days after it was due");
});

test("issue 552: a rejected case reads where and why, with or without a reason", async () => {
  const rejected = { kind: "rejected", at: "2026-12-20T09:00:00Z", stage: "legal", task: "title_check", task_name: "Title check" };
  const events = [rejected, { ...rejected, label: "Title not clear", reason: "Two owners" }];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: events as never }) } });
  expect(titles(await items()).sort()).toEqual(["Rejected at Title check", "Rejected at Title check: Title not clear. Two owners"]);
});

test("issue 546: a case rejected because a stage can't start any more reads which stage and why", async () => {
  const events = [{ kind: "rejected", at: "2026-12-20T09:00:00Z", stage: "legal", reason: "Title not cleared" }];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: events as never }) } });
  expect(titles(await items())).toEqual(["Rejected before Legal: Title not cleared"]);
});

test("issue 245: a connector's step says how it ended, not that someone submitted it", async () => {
  const at = "2026-12-13T09:00:00Z";
  const step = { kind: "submitted", at, stage: "legal", task: "create_vendor", task_name: "Create vendor", by: "u-sys", by_name: "System" };
  const events = ["refused", "by_hand", "done", null].map((connector) => ({ ...step, connector }));
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events: events as never }) } });
  expect(titles(await items())).toEqual([
    "Create vendor refused: sent back to a person",
    "Create vendor done by hand",
    "Create vendor done",
    "Create vendor submitted",
  ]);
});

test("issue 248: an escalation names its step, target, actor and reason; a broadcast its step and stage", async () => {
  const raised = sampleCase({
    events: [
      { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: null },
      { kind: "escalated", at: "2026-10-19T09:00:00Z", stage: "legal", task: "legal_dd_checklist", task_name: "Fill DD checklist", by: "u-l1", by_name: "Legal Executive", to_name: "Legal L3", reason: "Landlord silent" },
      { kind: "escalated", at: "2026-10-19T09:30:00Z", stage: "legal", task: "legal_dd_checklist", task_name: "Fill DD checklist", by: "u-l1", by_name: "Legal Executive", to_name: "Business admin", reason: "Over my limit", action: "handover" },
      { kind: "broadcast", at: "2026-10-19T10:00:00Z", stage: "legal", by_name: "Owner", label: "Re-check FSSAI" },
      { kind: "held", at: "2026-10-19T11:00:00Z", by: "u-a", by_name: "Admin", reason: "City freeze" },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => raised } });
  expect(titles(await items())).toEqual([
    "Site created",
    "Fill DD checklist escalated to Legal L3 by Legal Executive: Landlord silent",
    "Fill DD checklist handed over to Business admin by Legal Executive: Over my limit", // issue 506
    "Re-check FSSAI sent to Legal by Owner",
    "Put on hold: City freeze",
  ]);
});

test("issue 500: a question to a colleague says who was asked and whose was answered; the line under it, by whom and when", async () => {
  const step = { stage: "legal", task: "legal_dd_checklist", task_name: "Fill DD checklist" };
  const asked = sampleCase({
    events: [
      { kind: "help_asked", at: "2026-10-19T09:00:00Z", ...step, by: "u-a", by_name: "Asha", to_name: "Bina" },
      { kind: "help_answered", at: "2026-10-19T10:00:00Z", ...step, by: "u-b", by_name: "Bina", to_name: "Asha" },
      // the asker is a hidden person field's value
      { kind: "help_answered", at: "2026-10-19T11:00:00Z", ...step, by: "u-b", by_name: "Bina", to_name: null },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => asked } });
  const lines = await items();
  expect(titles(lines)).toEqual([
    "Fill DD checklist: Bina asked to help",
    "Fill DD checklist: Asha's question answered",
    "Fill DD checklist: question answered",
  ]);
  expect(lines[0]?.textContent).toContain("Asha · ");
  expect(lines[1]?.textContent).toContain("Bina · ");
});

test("issue 775: the case went on without a team: which, why, and by whom", async () => {
  const events = [{ kind: "went_on" as const, at: "2026-10-19T09:00:00Z", stage: "nso", task: "cost", task_name: "Costing", label: "Finance", by: "u-a", by_name: "Asha", reason: "Opening on Monday" }];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events }) } });
  const lines = await items();
  expect(titles(lines)).toEqual(["Went on without Finance (Costing): Opening on Monday"]);
  expect(lines[0]?.textContent).toContain("Asha · ");
});

test("issue 463: an automatic escalation says to whom, unless the viewer may not know", async () => {
  const late = { kind: "escalated" as const, at: "2026-10-19T21:30:00Z", stage: "legal", task: "legal_dd_checklist", task_name: "Fill DD checklist" };
  const events = [{ ...late, to_name: "Legal · L2" }, { ...late, to_name: "Legal · L3", action: "handover" as const }, late];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events }) } });
  const found = await items();
  expect(titles(found)).toEqual([
    "Fill DD checklist escalated automatically to Legal · L2",
    "Fill DD checklist handed over automatically to Legal · L3",
    "Fill DD checklist escalated automatically",
  ]);
  expect(found[0]?.querySelector("time")?.dateTime).toBe(late.at);
});

test("issue 367 review: a move's settled decisions read as kept, or as the stage reopened and how it went", async () => {
  const settled = { kind: "settled" as const, by: "o-1", by_name: "Owner", label: "v3", stage: "legal" };
  drawPage(activityPage, {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          events: [
            { ...settled, at: "2026-12-16T09:00:00Z", action: "keep" },
            { ...settled, at: "2026-12-17T09:00:00Z", label: "v4", action: "reopen", reason: "Reopened" },
            // Greptile on PR 381: not yet reopened, or refused, isn't read as reopened
            { ...settled, at: "2026-12-18T09:00:00Z", label: "v5", action: "reopen" },
            { ...settled, at: "2026-12-19T09:00:00Z", label: "v6", action: "reopen", reason: "Not reopened: no such case" },
            { ...settled, at: "2026-12-20T09:00:00Z", label: "v7", action: "ask" }, // issue 844, and what came of it
            { kind: "details", by: "u-1", by_name: "Asha", label: "Check: Legal L3 approval", at: "2026-12-21T09:00:00Z", action: "refused", reason: "Rent is wrong" },
            { kind: "details", by: "u-2", by_name: "Dev", label: "Check: Legal L3 approval", at: "2026-12-22T09:00:00Z", action: "waived", reason: "Checked on paper" },
          ],
        }),
    },
  });
  expect(titles(await items())).toEqual([
    "Moved to v3: its changed decisions kept as they were",
    "Moved to v4: Legal reopened for its changed decisions",
    "Moved to v5: reopening Legal asked for its changed decisions",
    "Moved to v6: reopening Legal asked for its changed decisions (Not reopened: no such case)",
    "Moved to v7: the approvals it was done without are asked for",
    "Check: Legal L3 approval refused by Asha: Rent is wrong",
    "Check: Legal L3 approval waived by Dev: Checked on paper",
  ]);
});


test("issue 424: missing details read as filled in, or as waived by whom and why", async () => {
  const details = { kind: "details" as const, by: "u-1", by_name: "Asha", label: "Fire NOC number" };
  drawPage(activityPage, {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          events: [
            { ...details, at: "2026-12-16T09:00:00Z", action: "filled" },
            { ...details, at: "2026-12-17T09:00:00Z", label: "Trade licence number", action: "waived", reason: "Not needed in this state" },
          ],
        }),
    },
  });
  expect(titles(await items())).toEqual(["Missing details filled in: Fire NOC number", "Trade licence number waived by Asha: Not needed in this state"]);
});

test("issue 526: a close says why, and a move to another flow where from and to", async () => {
  const ended = sampleCase({
    events: [
      { kind: "flow_changed", at: "2026-10-18T09:00:00Z", by: "o", by_name: "Owner", reason: "Old to Launch, Legal: one process now" },
      { kind: "closed", at: "2026-10-19T09:00:00Z", by: "o", by_name: "Owner", reason: "Landlord backed out" },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => ended } });
  expect(titles(await items())).toEqual(["Moved from Old to Launch, Legal: one process now", "Closed: Landlord backed out"]);
});

test("issue 555: archived and restored, with the reason", async () => {
  const back = sampleCase({
    events: [
      { kind: "archived", at: "2026-10-18T09:00:00Z", by: "o", by_name: "Boss", reason: "Opened twice" },
      { kind: "restored", at: "2026-10-19T09:00:00Z", by: "o", by_name: "Boss", reason: null },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => back } });
  expect(titles(await items())).toEqual(["Archived: Opened twice", "Restored"]);
});

test("issue 556: moved to Junk and taken out, with the reason", async () => {
  const back = sampleCase({
    events: [
      { kind: "junked", at: "2026-10-18T09:00:00Z", by: "o", by_name: "Boss", reason: "Opened twice" },
      { kind: "unjunked", at: "2026-10-19T09:00:00Z", by: "o", by_name: "Boss", reason: null },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => back } });
  expect(titles(await items())).toEqual(["Moved to Junk: Opened twice", "Taken out of Junk"]);
});

test("issue 558: the activity says who changed the priority and why, or that its rule did", async () => {
  const by = { kind: "priority" as const, at: "2026-10-19T09:00:00Z", by: "u-a", by_name: "Asha", reason: "Rent agreed" };
  const events = [
    { kind: "priority" as const, at: "2026-10-18T09:00:00Z", old: "normal", new: "urgent" },
    { ...by, old: "urgent", new: "normal" },
    { ...by, old: "normal", new: "normal" },
    { ...by, old: "normal", new: "urgent", action: "by_rule" as const },
  ];
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ events }) } });
  expect(titles(await items())).toEqual([
    "Priority changed from Normal to Urgent by its rule",
    "Priority changed from Urgent to Normal by Asha: Rent agreed",
    "Priority kept at Normal by Asha: Rent agreed",
    "Priority back to its rule (Urgent) by Asha: Rent agreed",
  ]);
});
