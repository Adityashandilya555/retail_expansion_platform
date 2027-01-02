import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { problem, sampleCase, sampleUi, startableUi } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

const PATH = "/app/cases/MX-0001";
const header = (props: Record<string, unknown> = { title_field: "site_name", fields: ["city"] }) =>
  casePage({ header: [{ block: "case_header", props }] });

afterEach(() => vi.restoreAllMocks());

test("MX-0001 with BD done and Legal open: the tracker says so, with a text label per stage", async () => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  const tracker = await screen.findByRole("list", { name: "Site stages" });
  expect(within(tracker).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "BD qualification: done",
    "Legal: open",
    "Design: queuedWaits for DD checklist in Legal", // issue 549: Sign LOI, the other step it waits for, is approved
  ]);
  expect(screen.getByRole("heading", { level: 1, name: "Indiranagar" })).toBeDefined();
  expect(screen.getByText("MX-0001")).toBeDefined();
  expect(screen.getByText("Open")).toBeDefined(); // the status pill
  expect(screen.getByText("City").nextElementSibling?.textContent).toBe("Bengaluru");
});

test("without title_field the case's own title heads the page", async () => {
  drawPage(header({}), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ title: "Indiranagar 12th Main" }) } });
  expect(await screen.findByRole("heading", { level: 1, name: "Indiranagar 12th Main" })).toBeDefined();
});

test("a case opened by another links back to it, and shows the cases it opened", async () => {
  const linked = sampleCase({
    started_from: { id: "c-7", code: "MX-0007", step: "open_vendor", result: null, archived: false },
    linked: [{ id: "c-9", code: "VN-0001", step: "open_vendor", result: "completed", archived: false }],
  });
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => linked } });
  const from = await screen.findByRole("link", { name: "MX-0007" });
  expect(from.getAttribute("href")).toBe("/app/cases/MX-0007");
  expect(screen.getByText("Started from").textContent).toContain("MX-0007");
  expect(screen.getByRole("link", { name: "VN-0001" }).parentElement?.textContent).toContain("completed");
});

test("S3-48: started automatically", async () => {
  const auto = sampleCase({
    started_automatically: { kind: "schedule", key: "audit", label: "Every P3M" },
    started_from: { id: "c-7", code: "ST-0007", step: "schedule:audit", result: null, archived: false },
  });
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => auto } });
  expect(await screen.findByText("Started automatically: Every P3M")).toBeDefined();
  expect(screen.getByRole("link", { name: "ST-0007" }).getAttribute("href")).toBe("/app/cases/ST-0007");
});

test("a case a person started doesn't say it started automatically", async () => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findByRole("heading", { level: 1 });
  expect(screen.queryByText(/Started automatically/)).toBeNull();
});

test("every case block on the page shares one GET /app/cases/{code}", async () => {
  const calls = drawPage(
    casePage({
      header: [{ block: "case_header", props: {} }],
      overview: [{ block: "case_fields", props: {} }],
      tasks: [{ block: "case_tasks", props: {} }],
    }),
    { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } },
  );
  await screen.findByRole("heading", { level: 1 });
  await screen.findByText("Site name");
  expect(calls.map((c) => `${c.method} ${new URL(c.url).pathname}`).filter((c) => !c.endsWith("/missing-approvals"))).toEqual(["GET /app/cases/MX-0001"]); // issue 844: those have a request of their own
});

test("an error shows Retry, and Retry loads the case", async () => {
  let up = false;
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => (up ? sampleCase() : problem(500)) } });
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("Couldn't load this site.");
  up = true;
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { level: 1, name: "Indiranagar" })).toBeDefined();
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() }, scheme });
  await screen.findByRole("list", { name: "Site stages" });
  await expectNoAxeViolations();
});

test("a select's value reads as its option's label, here and in the case's fields (design QA, S2-19)", async () => {
  const kiosk = sampleCase();
  const fields = { ...kiosk.fields, store_model: "kiosk" };
  const sections = [{ key: "site", title: "Site", fields: [{ key: "store_model", label: "Store model", type: "select", value: "kiosk", since: null, can_correct: false }] }];
  drawPage(
    casePage({ header: [{ block: "case_header", props: { fields: ["store_model"] } }], overview: [{ block: "case_fields", props: {} }] }),
    { path: `${PATH}?tab=overview`, ui: startableUi, routes: { "GET /app/cases/MX-0001": () => sampleCase({ fields, sections }) } },
  );
  await screen.findByRole("heading", { level: 1 });
  // the header (its field isn't one of start_fields here, so it's named by key) and the overview
  expect(await screen.findAllByText("Kiosk")).toHaveLength(2);
  expect(screen.queryByText("kiosk")).toBeNull();
});

test("issue 261: between stages the header says where the case is moving, or that it's stuck", async () => {
  let n = 0;
  drawPage(header({}), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        n++ === 0
          ? sampleCase({ starting: [{ stage: "legal", name: "Legal", stuck: false }] })
          : sampleCase({ starting: [{ stage: "legal", name: "Legal", stuck: true }] }),
    },
  });
  expect(await screen.findByText("Moving to Legal…")).toBeDefined();
  // it looks again while a stage is starting: here the start failed every retry
  expect(await screen.findByText("Legal couldn't start: waiting for an admin to retry it", {}, { timeout: 5000 })).toBeDefined();
});

test("issue 261: a stage waiting on a rule step's job is continuing, then stuck", async () => {
  let n = 0;
  const rule = { stage: "legal", name: "Legal", step: "Pick the approver" };
  drawPage(header({}), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        n++ === 0 ? sampleCase({ starting: [{ ...rule, stuck: false }] }) : sampleCase({ starting: [{ ...rule, stuck: true }] }),
    },
  });
  expect(await screen.findByText("Continuing Legal…")).toBeDefined();
  // it polls while the step waits, as for a stage start
  expect(await screen.findByText("Pick the approver couldn't run: waiting for an admin to retry it", {}, { timeout: 5000 })).toBeDefined();
});

test("issue 550: Repair reopens one step, and says what else changes and who is told", async () => {
  const user = userEvent.setup();
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true }),
      "GET /app/cases/MX-0001/repair/steps": () => [{ stage: "legal", stage_name: "Legal", step: "sign_loi", name: "Sign LOI" }],
      "GET /app/cases/MX-0001/repair/preview": () => ({
        cancels: [],
        starts: [],
        notes: ["Fit-out is paused: its open steps can't be submitted until Sign LOI in Legal is done again"],
        told: ["Plan the fit-out: Asha"],
      }),
      "POST /app/cases/MX-0001/repair": () => ({ id: 1, case_code: "MX-0001", process_instance_id: "pi-2" }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Repair" }));
  await user.click(await screen.findByRole("menuitem", { name: "Reopen a step" }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen a step: MX-0001" });
  await user.click(await within(dialog).findByRole("combobox", { name: /Step/ }));
  await user.click(await screen.findByRole("option", { name: "Sign LOI (Legal)" }));
  expect(await within(dialog).findByText(/Fit-out is paused/)).toBeDefined();
  expect(within(dialog).getByRole("list", { name: "Told" }).textContent).toBe("Plan the fit-out: Asha");
  expect(within(dialog).queryByText("Stages that will start")).toBeNull();
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Wrong rent");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await vi.waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const query = new URL(calls.find((c) => c.url.includes("/repair/preview"))?.url ?? "").searchParams;
  expect(Object.fromEntries(query)).toEqual({ action: "step", stage: "legal", step: "sign_loi" });
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ action: "step", stage: "legal", step: "sign_loi", reason: "Wrong rent" });
});

test("issue 550: with no step to reopen, Repair says what to do instead", async () => {
  const user = userEvent.setup();
  drawPage(header(), {
    path: PATH,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true }), "GET /app/cases/MX-0001/repair/steps": () => [] },
  });
  await user.click(await screen.findByRole("button", { name: "Repair" }));
  await user.click(await screen.findByRole("menuitem", { name: "Reopen a step" }));
  expect(await screen.findByText(/No step can be reopened on its own now/)).toBeDefined();
});

test("S3-45: Repair shows what will be cancelled and needs a reason", async () => {
  const user = userEvent.setup();
  const sent: unknown[] = [];
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true }),
      "GET /app/cases/MX-0001/repair/preview": () => ({
        cancels: [{ task_id: "t-dd", name: "Fill DD checklist", stage: "legal" }],
        starts: ["design"],
        notes: ["Design finished before: its cleanup will run twice if the case closes"],
      }),
      "POST /app/cases/MX-0001/repair": (req) => {
        sent.push(req);
        return { id: 1, case_code: "MX-0001", process_instance_id: "pi-2" };
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Repair" }));
  expect(screen.queryByRole("menuitem", { name: "Reopen" })).toBeNull(); // only a closed case reopens
  await user.click(await screen.findByRole("menuitem", { name: "Move to stage" }));
  const dialog = await screen.findByRole("dialog", { name: "Move to stage: MX-0001" });
  await user.click(within(dialog).getByRole("combobox", { name: /Stage/ }));
  await user.click(await screen.findByRole("option", { name: "Design" }));
  expect(await within(dialog).findByText("Fill DD checklist (Legal)")).toBeDefined();
  expect(within(dialog).getByRole("list", { name: "Started stages" }).textContent).toBe("Design");
  // issue 247: what the move means for the cleanup
  expect(within(dialog).getByText("Design finished before: its cleanup will run twice if the case closes")).toBeDefined();
  const confirm = within(dialog).getByRole("button", { name: "Confirm" });
  expect(confirm.hasAttribute("disabled")).toBe(true); // no reason yet
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Sent on by mistake");
  await user.click(confirm);
  await vi.waitFor(() => expect(sent).toHaveLength(1));
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ action: "move", stage: "design", reason: "Sent on by mistake" });
});

test("without can_repair there is no Repair menu", async () => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findByRole("heading", { level: 1, name: "Indiranagar" });
  expect(screen.queryByRole("button", { name: "Repair" })).toBeNull();
});

test("issue 552: a rejected case says at which step, why and by whom, and offers Reopen as a closed one does", async () => {
  const at = "2026-12-20T09:00:00Z";
  const rejected = { kind: "rejected", at, stage: "legal", task: "title_check", task_name: "Title check", by: "u-l1", by_name: "Priya" };
  const events = [{ ...rejected, label: "Title not clear", reason: "Two owners" }];
  drawPage(header(), {
    path: PATH,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true, status: "rejected", events: events as never }) },
  });
  expect(await screen.findByText("Rejected at Title check: Title not clear. Two owners (Priya)")).toBeDefined();
  await userEvent.setup().click(screen.getByRole("button", { name: "Repair" }));
  expect(await screen.findByRole("menuitem", { name: "Reopen" })).toBeDefined();
});

test("a closed case offers Reopen, and a refused repair keeps the dialog open with the reason", async () => {
  const user = userEvent.setup();
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true, status: "closed" }),
      "GET /app/cases/MX-0001/repair/preview": () => ({ cancels: [], starts: ["legal"] }),
      "POST /app/cases/MX-0001/repair": () => problem(409),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Repair" }));
  expect(screen.queryByRole("menuitem", { name: "Move to stage" })).toBeNull(); // closed: only Reopen
  expect(screen.queryByRole("menuitem", { name: "Skip stage" })).toBeNull();
  await user.click(await screen.findByRole("menuitem", { name: "Reopen" }));
  const dialog = await screen.findByRole("dialog", { name: "Reopen: MX-0001" });
  await user.click(within(dialog).getByRole("combobox", { name: /Stage/ }));
  await user.click(await screen.findByRole("option", { name: "Legal" }));
  expect((await within(dialog).findAllByText("None.")).length).toBe(1); // nothing to cancel
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Closed too early");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect(await within(dialog).findByText("Can't do this")).toBeDefined();
  expect(screen.getByRole("dialog", { name: "Reopen: MX-0001" })).toBeDefined();
});

test("issue 247: a closing case shows Closing (cleanup) and offers no repair while its cleanup runs", async () => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true, status: "closing" }) } });
  expect(await screen.findByText("Closing (cleanup)")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Repair" })).toBeNull(); // until the cleanup is done
});

test("a preview the API refuses is shown in the dialog, and Skip lists only running stages", async () => {
  const user = userEvent.setup();
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true }),
      "GET /app/cases/MX-0001/repair/preview": () => problem(409),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Repair" }));
  await user.click(await screen.findByRole("menuitem", { name: "Skip stage" }));
  const dialog = await screen.findByRole("dialog", { name: "Skip stage: MX-0001" });
  await user.click(within(dialog).getByRole("combobox", { name: /Stage/ }));
  expect(screen.queryByRole("option", { name: "Design" })).toBeNull(); // queued
  await user.click(await screen.findByRole("option", { name: "Legal" }));
  expect(await within(dialog).findByText("Can't do this")).toBeDefined();
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

test("the dialog opens with an empty reason each time", async () => {
  const user = userEvent.setup();
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ can_repair: true }) } });
  await user.click(await screen.findByRole("button", { name: "Repair" }));
  await user.click(await screen.findByRole("menuitem", { name: "Move to stage" }));
  let dialog = await screen.findByRole("dialog", { name: "Move to stage: MX-0001" });
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "First reason");
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await user.click(screen.getByRole("button", { name: "Repair" }));
  await user.click(await screen.findByRole("menuitem", { name: "Move to stage" }));
  dialog = await screen.findByRole("dialog", { name: "Move to stage: MX-0001" });
  expect((within(dialog).getByRole("textbox", { name: /Reason/ }) as HTMLTextAreaElement).value).toBe("");
});

test("S3-54: a sub-flow's stages group under its name in the tracker", async () => {
  const base = sampleCase();
  const stage = (key: string, name: string, via?: string) => ({ key, name, department: "legal", state: "queued" as const, started_at: null, ended_at: null, paused_seconds: 0, ...(via ? { via, via_name: "KYC" } : {}) });
  drawPage(header(), {
    path: PATH,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ stages: [stage("bd", "BD"), stage("id_check", "ID check", "kyc_step"), stage("aml", "AML", "kyc_step"), ...base.stages.slice(2)] }) },
  });
  const group = await screen.findByRole("list", { name: "KYC stages" });
  expect(within(group).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["ID check: queued", "AML: queued"]);
  expect(screen.getAllByText("KYC")).toHaveLength(1);
  expect(screen.getAllByRole("list", { name: "Site stages" })).toHaveLength(2); // before and after it
});

test("S3-33: the business status shows beside the status pill, and only when there is one", async () => {
  drawPage(header(), {
    path: PATH,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ status_key: "vendor_changes", status_label: "Vendor requested changes" }) },
  });
  expect(await screen.findByLabelText("Business status: Vendor requested changes")).toBeDefined();
  expect(screen.getByText("Open")).toBeDefined();
});

test("issue 465: a flow with a status per department shows each one's", async () => {
  drawPage(header(), {
    path: PATH,
    ui: { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, status_from: "per_department" as const })) },
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          status_key: "token",
          status_label: "Token paid",
          statuses: [
            { department: "design", name: "Design", key: "drawings", label: "Drawings" },
            { department: "finance", name: "Finance", key: "token", label: "Token paid" },
          ],
        }),
    },
  });
  expect(await screen.findByLabelText("Business status: Design: Drawings")).toBeDefined();
  expect(screen.getByLabelText("Business status: Finance: Token paid")).toBeDefined();
  expect(screen.queryByText("Token paid")).toBeNull();
});

test("issue 220: withdraw asks for the reason the flow requires, and posts it", async () => {
  const user = userEvent.setup();
  const sent: unknown[] = [];
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_withdraw: true, withdraw_reason_required: true }),
      "POST /app/cases/MX-0001/withdraw": (req) => {
        sent.push(req);
        return { code: "MX-0001", status: "withdrawn" };
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Case" }));
  expect(screen.queryByRole("menuitem", { name: "Put on hold" })).toBeNull(); // no can_hold
  await user.click(await screen.findByRole("menuitem", { name: "Withdraw" }));
  const dialog = await screen.findByRole("dialog", { name: "Withdraw: MX-0001" });
  const confirm = within(dialog).getByRole("button", { name: "Withdraw" });
  expect(confirm.hasAttribute("disabled")).toBe(true); // no reason yet
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Landlord backed out");
  await user.click(confirm);
  await vi.waitFor(() => expect(sent).toHaveLength(1));
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ reason: "Landlord backed out" });
});

test("issue 220: a held case shows On hold and offers Resume", async () => {
  const user = userEvent.setup();
  const sent: string[] = [];
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_hold: true, on_hold: true }),
      "POST /app/cases/MX-0001/resume": () => {
        sent.push("resume");
        return { code: "MX-0001", status: "open" };
      },
    },
  });
  expect(await screen.findByText("On hold")).toBeDefined();
  await user.click(await screen.findByRole("button", { name: "Case" }));
  await user.click(await screen.findByRole("menuitem", { name: "Resume" }));
  await vi.waitFor(() => expect(sent).toEqual(["resume"]));
});

test("issue 220: a withdrawn case reads Withdrawn, with no Case menu", async () => {
  drawPage(header(), {
    path: PATH,
    routes: { "GET /app/cases/MX-0001": () => sampleCase({ status: "withdrawn", can_withdraw: true, can_hold: true }) },
  });
  expect(await screen.findByText("Withdrawn")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Case" })).toBeNull();
});

test("issue 244: Mark received sends the event's values by their field types", async () => {
  const user = userEvent.setup();
  const sent: unknown[] = [];
  const event = {
    key: "vendor_signed",
    label: "Vendor signed",
    fields: [
      { key: "vendor_signed_on", label: "Signed on", type: "date", options: [] },
      { key: "copies", label: "Copies", type: "number", options: [] },
    ],
  };
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ receivable: [event] }),
      "POST /app/cases/MX-0001/events/vendor_signed": (req) => {
        sent.push(req);
        return { code: "MX-0001", event: "vendor_signed" };
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Mark received" }));
  await user.click(await screen.findByRole("menuitem", { name: "Vendor signed" }));
  const dialog = await screen.findByRole("dialog", { name: "Vendor signed: MX-0001" });
  await user.type(within(dialog).getByLabelText("Signed on"), "2026-12-01");
  await user.type(within(dialog).getByRole("spinbutton", { name: "Copies" }), "2");
  await user.click(within(dialog).getByRole("button", { name: "Mark received" }));
  await vi.waitFor(() => expect(sent).toHaveLength(1));
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ values: { vendor_signed_on: "2026-12-01", copies: 2 } });
});

test("issue 244: no receivable event, no Mark received", async () => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  expect(await screen.findByText("Open")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Mark received" })).toBeNull();
});

test("issue 394: Start offers the case's start rules, and a stage starts once confirmed", async () => {
  const user = userEvent.setup();
  const sent: string[] = [];
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ start_rules: true }),
      "GET /app/cases/MX-0001/start-rules": () => [{ rule: "design_now", label: "Start Design now", opens: "stage", stages: ["design"] }],
      "POST /app/cases/MX-0001/start-rules/design_now": () => {
        sent.push("design_now");
        return { rule: "design_now", label: "Start Design now", opens: "stage", stages: ["design"] };
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Start" }));
  await user.click(await screen.findByRole("menuitem", { name: "Start Design now" }));
  const dialog = await screen.findByRole("dialog", { name: "Start Design now: MX-0001" });
  expect(within(dialog).getByText(/Design starts now, beside the stages it normally waits for/)).toBeDefined();
  expect(sent).toEqual([]); // nothing until confirmed
  await user.click(within(dialog).getByRole("button", { name: "Start" }));
  await vi.waitFor(() => expect(sent).toEqual(["design_now"]));
});

test("issue 394: a refused start shows why in the dialog", async () => {
  const user = userEvent.setup();
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ start_rules: true }),
      "GET /app/cases/MX-0001/start-rules": () => [{ rule: "visit", label: "Second visit", opens: "step", stages: ["legal"] }],
      "POST /app/cases/MX-0001/start-rules/visit": () =>
        Response.json({ type: "about:blank", title: "x", status: 409, detail: "That step is already open on this case", request_id: "r", errors: null, code: null }, { status: 409 }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Start" }));
  await user.click(await screen.findByRole("menuitem", { name: "Second visit" }));
  const dialog = await screen.findByRole("dialog", { name: "Second visit: MX-0001" });
  expect(within(dialog).getByText("Opens the step in Legal.")).toBeDefined();
  await user.click(within(dialog).getByRole("button", { name: "Start" }));
  expect(await within(dialog).findByRole("alert")).toHaveProperty("textContent", "That step is already open on this case");
});

test("issue 394: no start rules, or a held case: no Start menu", async () => {
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ on_hold: true, start_rules: true }),
      "GET /app/cases/MX-0001/start-rules": () => [{ rule: "x", label: "X", opens: "step", stages: ["legal"] }],
    },
  });
  expect(await screen.findByText("On hold")).toBeDefined();
  expect(screen.queryByRole("button", { name: "Start" })).toBeNull();
});

test("issue 394: an open case whose start-rule list is empty shows no Start menu", async () => {
  let asked = 0;
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ start_rules: true }),
      "GET /app/cases/MX-0001/start-rules": () => {
        asked += 1;
        return [];
      },
    },
  });
  expect(await screen.findByText("MX-0001")).toBeDefined();
  await vi.waitFor(() => expect(asked).toBe(1)); // the list was read, and it is empty
  await new Promise((r) => setTimeout(r, 0));
  expect(screen.queryByRole("button", { name: "Start" })).toBeNull();
});

test("issue 462: the header and its title take a later step's field, and say Hidden when the user may not see it", async () => {
  const ui = { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, step_fields: [{ key: "ca_code", label: "CA code", type: "text" }] })) };
  const props = { title_field: "ca_code", fields: ["ca_code"] };
  const seen = sampleCase({ fields: { site_name: "Indiranagar", ca_code: "CA-20" } });
  drawPage(header(props), { path: PATH, ui, routes: { "GET /app/cases/MX-0001": () => seen } });
  expect(await screen.findByRole("heading", { level: 1, name: "CA-20" })).toBeDefined();
  expect(screen.getByText("CA code").nextElementSibling?.textContent).toBe("CA-20");
  expect(screen.getByRole("button", { name: "History of CA code" })).toBeDefined();
  cleanup();
  drawPage(header(props), { path: PATH, ui, routes: { "GET /app/cases/MX-0001": () => sampleCase({ hidden: ["ca_code"] }) } });
  expect(await screen.findByRole("heading", { level: 1, name: "Indiranagar" })).toBeDefined(); // the case's own title
  expect(screen.getByText("CA code").nextElementSibling?.textContent).toBe("Hidden");
  expect(screen.queryByRole("button", { name: "History of CA code" })).toBeNull(); // the API refuses it
});

test("issue 526: someone who may close a case does so with a reason; a refusal keeps the dialog open", async () => {
  const user = userEvent.setup();
  let refuse = true;
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_close: true }),
      "GET /app/cases/MX-0001/close/preview": () => ({ tasks: ["Fill DD checklist"], cleanup: [], cleaning: false, linked: 0 }),
      "POST /app/cases/MX-0001/close": () => (refuse ? problem(409) : { code: "MX-0001", status: "closed" }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Case" }));
  expect(screen.queryByRole("menuitem", { name: "Withdraw" })).toBeNull();
  await user.click(await screen.findByRole("menuitem", { name: "Close case" }));
  const dialog = await screen.findByRole("dialog", { name: "Close MX-0001" });
  expect(await within(dialog).findByText("Fill DD checklist")).toBeDefined();
  expect(within(dialog).queryByRole("checkbox")).toBeNull(); // no clean-up to skip
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Landlord backed out");
  await user.click(within(dialog).getByRole("button", { name: "Close case" }));
  expect(await within(dialog).findByText("Can't close it")).toBeDefined();
  refuse = false;
  await user.click(within(dialog).getByRole("button", { name: "Close case" }));
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const posts = calls.filter((c) => c.method === "POST");
  expect(await posts[1]?.clone().json()).toEqual({ reason: "Landlord backed out", skip_cleanup: false });
});

test("issue 526: a connection that drops while closing is said in the dialog", async () => {
  const user = userEvent.setup();
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ can_close: true }),
      "GET /app/cases/MX-0001/close/preview": () => ({ tasks: [], cleanup: [], cleaning: false, linked: 0 }),
      "POST /app/cases/MX-0001/close": () => {
        throw new TypeError("Failed to fetch");
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Case" }));
  await user.click(await screen.findByRole("menuitem", { name: "Close case" }));
  const dialog = await screen.findByRole("dialog", { name: "Close MX-0001" });
  await user.type(await within(dialog).findByRole("textbox", { name: /Reason/ }), "x");
  const confirm = within(dialog).getByRole("button", { name: "Close case" });
  await vi.waitFor(() => expect(confirm.hasAttribute("disabled")).toBe(false));
  await user.click(confirm);
  expect(await within(dialog).findByText("Couldn't close this case.")).toBeDefined();
});

test("issue 526: a case whose clean-up runs can only be ended by skipping it; a closed one offers nothing", async () => {
  const user = userEvent.setup();
  drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ status: "closing", can_close: true, can_hold: true, can_withdraw: true }),
      "GET /app/cases/MX-0001/close/preview": () => ({ tasks: ["Refund"], cleanup: [], cleaning: true, linked: 0 }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Case" }));
  expect((await screen.findAllByRole("menuitem")).map((m) => m.textContent)).toEqual(["Close case"]);
  await user.click(screen.getByRole("menuitem", { name: "Close case" }));
  const dialog = await screen.findByRole("dialog", { name: "Close MX-0001" });
  await user.type(await within(dialog).findByRole("textbox", { name: /Reason/ }), "x");
  const confirm = within(dialog).getByRole("button", { name: "Close case" });
  expect(confirm.hasAttribute("disabled")).toBe(true);
  await user.click(await within(dialog).findByRole("checkbox"));
  expect(confirm.hasAttribute("disabled")).toBe(false);
});

test("issue 555: a case is archived with a reason; a refusal stays in the dialog", async () => {
  const user = userEvent.setup();
  let refuse = true;
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ status: "completed", can_archive: true }),
      "POST /app/cases/MX-0001/archive": () => (refuse ? problem(409) : { code: "MX-0001", archived: true }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Case" }));
  expect((await screen.findAllByRole("menuitem")).map((m) => m.textContent)).toEqual(["Archive"]);
  await user.click(screen.getByRole("menuitem", { name: "Archive" }));
  const dialog = await screen.findByRole("dialog", { name: "Archive MX-0001" });
  const send = within(dialog).getByRole("button", { name: "Archive" });
  expect(send.hasAttribute("disabled")).toBe(true); // no reason yet
  expect(within(dialog).queryByText(/It is paused/)).toBeNull(); // it has ended
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), " Opened twice ");
  await user.click(send);
  await vi.waitFor(() => expect(within(dialog).getByRole("textbox", { name: /Reason/ }).getAttribute("aria-invalid")).toBe("true"));
  refuse = false;
  await user.click(send);
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(await calls.filter((c) => c.method === "POST")[1]?.clone().json()).toEqual({ reason: "Opened twice" });
});

test("issue 555: an archived case says who, when and why, and is restored by those who may", async () => {
  const user = userEvent.setup();
  let archived: { at: string; by_name: string; reason: string } | null = { at: "2026-12-01T09:00:00Z", by_name: "Boss", reason: "Opened twice" };
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ status: "completed", archived, can_restore: archived !== null }),
      "POST /app/cases/MX-0001/restore": () => {
        archived = null;
        return { code: "MX-0001", archived: false };
      },
    },
  });
  const notice = await screen.findByRole("alert");
  expect(notice.textContent).toMatch(/By Boss, .*2026.*: Opened twice/);
  expect(screen.queryByRole("button", { name: "Case" })).toBeNull();
  await user.click(within(notice).getByRole("button", { name: "Restore" }));
  await vi.waitFor(() => expect(screen.queryByText("Archived")).toBeNull());
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
});

test("issue 558: the header marks an urgent case; whoever may sets it back, with a reason", async () => {
  const user = userEvent.setup();
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ priority: "urgent", can_set_priority: true }),
      "POST /app/cases/MX-0001/priority": () => ({ code: "MX-0001", priority: "normal" }),
    },
  });
  expect(await screen.findByText("Urgent")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Case" }));
  await user.click(await screen.findByRole("menuitem", { name: "Set priority" }));
  const dialog = await screen.findByRole("dialog", { name: "Set priority: MX-0001" });
  expect(within(dialog).getAllByRole("radio")).toHaveLength(4); // nothing set by hand to give back
  await user.click(within(dialog).getByRole("radio", { name: "Normal" }));
  const confirm = within(dialog).getByRole("button", { name: "Set priority" });
  expect(confirm.hasAttribute("disabled")).toBe(true); // no reason yet
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Rent is agreed");
  await expectNoAxeViolations();
  await user.click(confirm);
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ level: "normal", reason: "Rent is agreed" });
});

test("issue 558: a level set by hand can go back to the rule; a refusal stays in the dialog", async () => {
  const user = userEvent.setup();
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ priority: "normal", priority_by_hand: true, can_set_priority: true }),
      "POST /app/cases/MX-0001/priority": () => problem(409),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Case" }));
  await user.click(await screen.findByRole("menuitem", { name: "Set priority" }));
  const dialog = await screen.findByRole("dialog", { name: "Set priority: MX-0001" });
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "As before");
  const confirm = within(dialog).getByRole("button", { name: "Set priority" });
  expect(confirm.hasAttribute("disabled")).toBe(true); // it is normal by hand already
  await user.click(within(dialog).getByRole("radio", { name: "As this flow's rule says" }));
  await user.click(confirm);
  expect((await within(dialog).findByRole("alert")).textContent).toBe("x"); // the API's own words
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ level: null, reason: "As before" });
});

test("issue 775: the case goes on without a late team, with a reason, and a refusal stays in the dialog", async () => {
  const user = userEvent.setup();
  let refuse = true;
  const calls = drawPage(header(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ go_on: [{ step: "cost", name: "Costing", team: "Finance" }] }),
      "POST /app/cases/MX-0001/go-on": () => {
        if (refuse) return new Response(JSON.stringify({ detail: "Missing: Cost (needed by Sign-off)" }), { status: 409, headers: { "content-type": "application/problem+json" } });
        return { code: "MX-0001", step: "cost" };
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Go on without Finance" }));
  const dialog = await screen.findByRole("dialog", { name: "Go on without Finance: MX-0001" });
  const confirm = within(dialog).getByRole("button", { name: "Go on" });
  expect(confirm.hasAttribute("disabled")).toBe(true); // no reason yet
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "Opening on Monday");
  await user.click(confirm);
  expect((await within(dialog).findByRole("alert")).textContent).toBe("Missing: Cost (needed by Sign-off)");
  refuse = false;
  await user.click(confirm);
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const post = calls.findLast((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ step: "cost", reason: "Opening on Monday" });
});

test("issue 775: nobody is offered a button the API doesn't offer", async () => {
  drawPage(header(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findByText("MX-0001");
  expect(screen.queryByRole("button", { name: /Go on without/ })).toBeNull();
});
