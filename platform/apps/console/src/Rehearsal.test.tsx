import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { RehearsalTab, Release } from "./Rehearsal";

type Member = components["schemas"]["UserOut"];

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const member = (id: string, name: string, department: string, level: number, is_client_admin = false): Member => ({
  id,
  email: `${department}.l${level}@matrix.rehearsal.test`,
  name,
  status: "active",
  is_client_admin,
  unassigned: false, returned_steps: 0,
  memberships: [{ department, level, scope: "own", retired: false }],
  roles: [],
  role_regions: {},
  rehearsal: true,
  created_at: "2026-12-16T09:00:00Z",
});
const MEMBERS = [member("m1", "Legal L1", "legal", 1), member("m2", "Management L1", "management", 1, true)];
const ORG = {
  departments: [
    { key: "legal", name: "Legal", levels: [{ n: 1, name: "Legal Executive" }, { n: 2 }] },
    { key: "bd", name: "Business development", levels: [{ n: 1 }] },
  ],
  roles: [{ key: "cfo", name: "CFO" }],
};

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const BATCH = {
  id: "b1",
  kind: "cases",
  target: "store_launch",
  file_name: "Sample 5 Sites",
  status: "done",
  total: 5,
  imported: 5,
  skipped: 0,
  failed: 0,
  created_at: "2026-12-17T09:00:00Z",
  by: "Management L1",
};

function draw(scheme?: "light" | "dark") {
  const sent: { call: string; body: unknown }[] = [];
  const batches: (typeof BATCH)[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const call = `${r.method} ${new URL(r.url).pathname.replace(`/owner/clients/${ID}`, "")}`;
      sent.push({ call, body: r.method === "POST" ? await r.json().catch(() => null) : null });
      if (call === "GET /rehearsal/members") return json(MEMBERS);
      if (call === "GET /rehearsal/password") return json({ password: "test-pw" });
      if (call === "GET /draft") return json({ workflow: { org: ORG, flows: [{ key: "store_launch", name: "Sites" }] }, sha256: "x", template_key: null, base_version: null, updated_at: null });
      if (call === "GET /rehearsal/sites") return json(batches);
      if (call === "POST /rehearsal/sites") {
        batches.unshift(BATCH);
        return json(BATCH, 201);
      }
      if (call === `POST /rehearsal/sites/${BATCH.id}/undo`) {
        batches[0] = { ...BATCH, status: "undone" };
        return json({ count: 5 });
      }
      if (call === "POST /rehearsal/members") return json(member("m3", "Asha", "legal", 2), 201);
      return json({}, 404);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RehearsalTab clientId={ID} workspaceCode="MATRIX-7Q2K" go={() => {}} />
    </QueryClientProvider>,
    { scheme },
  );
  return sent;
}

afterEach(() => vi.unstubAllGlobals());

test.each(["light", "dark"] as const)("the Members panel passes axe in %s", async (scheme) => {
  draw(scheme);
  await screen.findByRole("link", { name: "Open the app as Legal L1" });
  expect(screen.getByText("client admin")).toBeDefined(); // the test client admin is marked
  await expectNoAxeViolations();
});

test("the keyboard reaches each member's Open the app as link", async () => {
  draw();
  await screen.findByRole("link", { name: "Open the app as Management L1" });
  const user = userEvent.setup();
  for (let i = 0; i < 12 && document.activeElement?.getAttribute("aria-label") !== "Open the app as Legal L1"; i++) await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("link", { name: "Open the app as Legal L1" }));
});

test("the owner adds a member from the draft's departments and levels, with a manager, as a client admin", async () => {
  const sent = draw();
  const user = userEvent.setup();
  await screen.findByRole("link", { name: "Open the app as Legal L1" });
  await user.click(screen.getByRole("button", { name: "Add a member" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Add a member" }));
  await user.type(dialog.getByLabelText(/^Name/), "Asha");
  await dialog.findByRole("option", { name: "Legal" });
  await user.selectOptions(dialog.getByLabelText("Level"), "2");
  await user.selectOptions(dialog.getByLabelText("Manager"), "m2");
  await user.click(dialog.getByRole("checkbox", { name: /Client admin/ }));
  await user.click(dialog.getByRole("button", { name: "Add" }));
  await vi.waitFor(() =>
    expect(sent.find((s) => s.call === "POST /rehearsal/members")?.body).toEqual({ name: "Asha", memberships: [{ department: "legal", level: 2, region: null }], roles: [], manager: "m2", admin: true }),
  );
});

test("a member may hold several departments and roles, or only a role", async () => {
  const sent = draw();
  const user = userEvent.setup();
  await screen.findByRole("link", { name: "Open the app as Legal L1" });
  await user.click(screen.getByRole("button", { name: "Add a member" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Add a member" }));
  await user.type(dialog.getByLabelText(/^Name/), "Head");
  await dialog.findByRole("option", { name: "Legal" });
  await user.click(dialog.getByRole("button", { name: "Add department" }));
  expect(dialog.queryByRole("button", { name: "Add department" })).toBeNull(); // every department is held
  await user.click(dialog.getByRole("checkbox", { name: "CFO" }));
  await user.click(dialog.getByRole("button", { name: "Add" }));
  await vi.waitFor(() =>
    expect(sent.find((s) => s.call === "POST /rehearsal/members")?.body).toEqual({
      name: "Head",
      memberships: [
        { department: "legal", level: 1, region: null },
        { department: "bd", level: 1, region: null },
      ],
      roles: ["cfo"],
      manager: null,
      admin: false,
    }),
  );
});

test("a member holding only a role has no department, and one holding nothing can't be added", async () => {
  const sent = draw();
  const user = userEvent.setup();
  await screen.findByRole("link", { name: "Open the app as Legal L1" });
  await user.click(screen.getByRole("button", { name: "Add a member" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Add a member" }));
  await user.type(dialog.getByLabelText(/^Name/), "Auditor");
  await dialog.findByRole("option", { name: "Legal" });
  await user.click(dialog.getByRole("button", { name: "Remove Legal" }));
  expect(dialog.getByRole("button", { name: "Add" }).hasAttribute("disabled")).toBe(true);
  await user.click(dialog.getByRole("checkbox", { name: "CFO" }));
  await user.click(dialog.getByRole("button", { name: "Add" }));
  await vi.waitFor(() =>
    expect(sent.find((s) => s.call === "POST /rehearsal/members")?.body).toEqual({ name: "Auditor", memberships: [], roles: ["cfo"], manager: null, admin: false }),
  );
});

const PREVIEW = {
  users: 13,
  cases: [
    { version: 1, cases: 12 },
    { version: 2, cases: 8 },
  ],
  instances: 20,
  imports: 1,
  notifications: 31,
  list_rows: 5,
  lists: [
    { key: "vendors", label: "Vendors", imported: 40, imported_active: 38, files: ["our-vendors.xlsx"], typed: 0, typed_active: 0, typed_rows: [], compulsory: true },
    { key: "cities", label: "Cities", imported: 0, imported_active: 0, files: [], typed: 12, typed_active: 12, typed_rows: ["Pune", "test"], compulsory: true },
    { key: "zones", label: "Zones", imported: 0, imported_active: 0, files: [], typed: 0, typed_active: 0, typed_rows: [], compulsory: true },
    { key: "old", label: "old", imported: 0, imported_active: 0, files: [], typed: 2, typed_active: 2, typed_rows: [], compulsory: false },
  ],
  schedule_runs: 2,
  date_rule_runs: 1,
};

type CheckOut = components["schemas"]["CheckOut"];
const UNPROVED: CheckOut = {
  rule: "paths_proved",
  title: "Paths not proved",
  phase: 7,
  phase_name: "Proof",
  stops: true,
  passable: true,
  problems: Array.from({ length: 38 }, (_, i) => `path p${i} isn't simulated`),
  seen: "abc",
  passed: [],
};

function drawRelease(checks: CheckOut[] = []) {
  const passes: unknown[] = [];
  const went: unknown[] = [];
  const sent: string[] = [];
  const released: unknown[] = [];
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const call = `${r.method} ${new URL(r.url).pathname.replace(`/owner/clients/${ID}`, "")}`;
      sent.push(call);
      if (call === "GET /release/preview") return json(PREVIEW);
      if (call === "GET /checks") return json({ checks, settings: [] });
      if (call === "PUT /checks/paths_proved/pass") {
        passes.push(await r.json());
        checks = [{ ...UNPROVED, stops: false, passable: false, problems: [], passed: [{ summary: "38 paths", reason: "Tried by hand", by_name: "Asha", at: "2026-12-22T09:00:00Z" }] }];
        return json({ checks, settings: [] });
      }
      if (call === "POST /release") {
        released.push(await r.json());
        return json({ id: ID, stage: "releasing", steps: [{ seq: 7, step: "release_to_client", status: "pending" }] }, 202);
      }
      return json({}, 404);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={queries}>
      <Release clientId={ID} go={(to) => went.push(to)} />
    </QueryClientProvider>,
  );
  return { sent, queries, passes, went, released };
}

test("#363: Release confirms with what the rehearsal made, then queues the release", async () => {
  const user = userEvent.setup();
  const { sent, queries } = drawRelease();
  expect(sent).toEqual([]); // nothing is counted until the owner asks
  await user.click(screen.getByRole("button", { name: "Release…" }));
  const dialog = await screen.findByRole("dialog", { name: "Release to client?" });
  for (const line of ["13 test users;", "12 cases on v1;", "8 cases on v2;", "20 running processes in the engine, with their history;"]) {
    expect(await within(dialog).findByText(line)).toBeTruthy();
  }
  expect(within(dialog).getByText("1 import and 5 list rows of samples, undone imports and test people;")).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "Release" }));
  expect(sent).toEqual(["GET /release/preview", "GET /checks", "POST /release"]);
  expect(queries.getQueryData(["client", ID])).toMatchObject({ stage: "releasing" }); // the client page goes on from it
});

test("issue 736: the client's lists stay unless switched to go, and a list left empty that a compulsory field needs is named", async () => {
  const user = userEvent.setup();
  const { released } = drawRelease();
  const open = async () => {
    await user.click(screen.getByRole("button", { name: "Release…" }));
    return within(await screen.findByRole("dialog", { name: "Release to client?" }));
  };
  let dialog = await open();
  await dialog.findByText(/Vendors: keep 40 from our-vendors.xlsx \(2 switched off\)/);
  expect(dialog.getByText("Cities: keep 12 typed by hand (Pune; test; and 10 more)")).toBeDefined();
  expect(dialog.getByText(/1 import and 5 list rows of samples, undone imports and test people/)).toBeDefined();
  expect(dialog.getByText("old: keep 2 typed by hand")).toBeDefined(); // not in the release: nothing says which column names a row
  expect(dialog.getByText("Data lists:")).toBeDefined();
  expect(dialog.getAllByRole("switch")).toHaveLength(1); // rows typed by hand always stay
  expect(dialog.getByText(/^Zones will have no rows to pick/)).toBeDefined();
  expect(dialog.queryByText(/^(Vendors|Cities) will have no rows/)).toBeNull();
  await expectNoAxeViolations();

  await user.click(dialog.getByRole("switch", { name: "Delete the imported rows of Vendors" }));
  expect(dialog.getByText(/Vendors: delete 40 from our-vendors.xlsx/)).toBeDefined();
  expect(dialog.getByText(/^Vendors will have no rows to pick/)).toBeDefined();

  await user.click(dialog.getByRole("button", { name: "Cancel" })); // opened again, it keeps them all
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  dialog = await open();
  const vendors = await dialog.findByRole("switch", { name: "Delete the imported rows of Vendors" });
  expect((vendors as HTMLInputElement).checked).toBe(false);
  await user.click(vendors);
  await user.click(dialog.getByRole("button", { name: "Release" })); // advice, not a blocker
  await vi.waitFor(() => expect(released).toEqual([{ delete_lists: ["vendors"] }]));
});

test("#363: Cancel releases nothing", async () => {
  const user = userEvent.setup();
  const { sent } = drawRelease();
  await user.click(screen.getByRole("button", { name: "Release…" }));
  const dialog = await screen.findByRole("dialog", { name: "Release to client?" });
  await within(dialog).findByText("13 test users;");
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  expect(sent).toEqual(["GET /release/preview", "GET /checks"]);
});

test("the owner adds 5 sample sites of a flow and undoes the batch", async () => {
  const sent = draw();
  const user = userEvent.setup();
  expect((await screen.findByRole("link", { name: "open the app as Management L1" })).getAttribute("href")).toContain("management.l1");
  const count = screen.getByLabelText("How many");
  await user.clear(count);
  await user.type(count, "5");
  await user.click(await screen.findByRole("button", { name: "Add 5 sample Sites" }));
  expect(sent.find((s) => s.call === "POST /rehearsal/sites")?.body).toEqual({ flow: "store_launch", count: 5 });
  await user.click(await screen.findByRole("button", { name: "Undo Sample 5 Sites" }));
  await screen.findByText("Undone");
  expect(sent.some((s) => s.call === "POST /rehearsal/sites/b1/undo")).toBe(true);
});

test("issue 539: a check that stops the release is passed with a reason, for exactly what is on screen", async () => {
  const user = userEvent.setup();
  const { sent, passes } = drawRelease([UNPROVED]);
  await user.click(screen.getByRole("button", { name: "Release…" }));
  const dialog = await screen.findByRole("dialog", { name: "Release to client?" });
  await within(dialog).findByText("path p2 isn't simulated");
  expect(within(dialog).queryByText("path p3 isn't simulated")).toBeNull(); // the first few, and how many
  expect(within(dialog).getByRole("button", { name: "Show all 38" })).toBeDefined();
  const release = within(dialog).getByRole("button", { name: "Release" }) as HTMLButtonElement;
  expect(release.disabled).toBe(true);
  await user.click(within(dialog).getByRole("button", { name: "Pass: Paths not proved" }));
  const pass = within(dialog).getByRole("button", { name: "Pass with this reason" }) as HTMLButtonElement;
  expect(pass.disabled).toBe(true);
  await user.type(within(dialog).getByRole("textbox", { name: "Why may it go on?" }), " Tried by hand ");
  await expectNoAxeViolations();
  await user.click(pass);
  expect(await within(dialog).findByText("Paths not proved: 38 paths. Passed by Asha: Tried by hand")).toBeDefined();
  expect(passes).toEqual([{ step: "release", seen: "abc", reason: "Tried by hand" }]);
  await vi.waitFor(() => expect(release.disabled).toBe(false));
  await user.click(release);
  expect(sent.at(-1)).toBe("POST /release");
});

const found = (rule: string, title: string, phase: number, problem: string, stops = true): CheckOut => ({
  ...UNPROVED,
  rule,
  title,
  phase,
  phase_name: phase === 8 ? "Rehearse" : "Release",
  stops,
  passable: stops,
  problems: [problem],
});
const NO_CASE = found("rehearsal_case", "No full case run in rehearsal", 8, "No case started on v1 was run to its end");
const NO_LEVEL = found("real_person", "Levels and roles with no real person", 9, 'Legal L2 has no real person: approval of step "Licences"', false);
const NO_MAIL = found("email_unchecked", "Email not checked", 9, "Whether email works can't be seen from here", false);
const DRAFT_ADVICE = { ...found("home_hero", "Home and KPI tiles", 6, "no hero", false), phase_name: "Views" };

test("issue 542: each check links to where it is fixed, and what only warns is told apart", async () => {
  const user = userEvent.setup();
  const { went } = drawRelease([NO_CASE, UNPROVED, NO_LEVEL, NO_MAIL, DRAFT_ADVICE]);
  const open = async () => {
    await user.click(screen.getByRole("button", { name: "Release…" }));
    return within(await screen.findByRole("dialog", { name: "Release to client?" }));
  };
  let dialog = await open();
  await dialog.findByText(/^Legal L2 has no real person/);
  expect((dialog.getByRole("button", { name: "Release" }) as HTMLButtonElement).disabled).toBe(true);
  const people = within(dialog.getByRole("group", { name: "Levels and roles with no real person (Release)" }));
  expect(people.getByText(/can be invited only after Release/)).toBeDefined(); // no link: nothing adds them before that
  expect(people.queryByRole("button", { name: /^Pass/ })).toBeNull(); // it only warns
  const mail = within(dialog.getByRole("group", { name: "Email not checked (Release)" }));
  expect(mail.queryByRole("button", { name: /^Pass/ })).toBeNull();
  expect(dialog.queryByText("no hero")).toBeNull(); // about the draft, not going live
  await expectNoAxeViolations();

  await user.click(within(dialog.getByRole("group", { name: "No full case run in rehearsal (Rehearse)" })).getByRole("button", { name: /^Open the members/ }));
  await vi.waitFor(() => expect(went).toEqual([{ tab: "rehearsal", id: "members" }]));
  expect(screen.queryByRole("dialog")).toBeNull();
  dialog = await open();
  await user.click(await dialog.findByRole("button", { name: "Open Configure" }));
  await vi.waitFor(() => expect(went.at(-1)).toEqual({ tab: "configure" }));
  await open();
  await user.keyboard("{Escape}"); // closing it goes nowhere
  await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(went).toHaveLength(2);
});

test("issue 529: a cast that is refused reads the members again, as some may have been retired", async () => {
  const sent = draw(); // the API refuses it here
  await screen.findByRole("table", { name: "Rehearsal members" });
  const reads = () => sent.filter((x) => x.call === "GET /rehearsal/members").length;
  expect(reads()).toBe(1);
  await userEvent.setup().click(screen.getByRole("button", { name: "Create the cast" }));
  await waitFor(() => expect(reads()).toBe(2));
});
