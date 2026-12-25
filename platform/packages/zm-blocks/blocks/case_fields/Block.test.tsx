import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { problem, sampleCase } from "../../src/test";
import type { CaseDetail } from "../../src/cases";
import { casePage, drawPage } from "../../src/test/render";

const PATH = "/app/cases/MX-0001";
const overview = (props: Record<string, unknown> = {}) => casePage({ overview: [{ block: "case_fields", props }] });

// Legal L1's view: the API already left out the start form's section hidden below Legal L2.
const withDocuments = () =>
  sampleCase({
    sections: [
      ...sampleCase().sections,
      {
        key: "documents",
        title: "Documents",
        fields: [
          { key: "loi_file", label: "Signed LOI", type: "file", value: { name: "loi-mx-0001.pdf" }, since: null, can_correct: false },
          { key: "dd_title_doc", label: "Title document clear", type: "yes_no", value: true, since: null, can_correct: false },
          { key: "frontage_ft", label: "Frontage (ft)", type: "number", value: null, since: null, can_correct: false },
          // added by release 2, after this site started on release 1 (#35)
          { key: "gst_certificate", label: "GST certificate", type: "document", value: null, since: 2, can_correct: false },
        ],
      },
    ],
  });

/** The case with the Correct button on those of its fields, as the API decides for each. */
const correctable = (c: CaseDetail, ...keys: string[]): CaseDetail => ({
  ...c,
  sections: c.sections.map((s) => ({ ...s, fields: s.fields.map((f) => ({ ...f, can_correct: keys.includes(f.key) })) })),
});

const value = (label: string) => screen.getByText(label).nextElementSibling?.textContent;

afterEach(() => vi.restoreAllMocks());

test("Legal L1 sees the sections the API sent, read-only; the one hidden below L2 isn't there", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments } });
  await screen.findByText("Site name");
  expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual(["Site", "Documents"]);
  expect(screen.queryByText("Partner review")).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull(); // values, not inputs
  expect([value("Site name"), value("City")]).toEqual(["Indiranagar", "Bengaluru"]);
  expect([value("Signed LOI"), value("Title document clear"), value("Frontage (ft)")]).toEqual(["loi-mx-0001.pdf", "Yes", "—"]);
});

test("a field the site's release didn't have reads — with the release that added it", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments } });
  await screen.findByText("GST certificate");
  expect(value("GST certificate")).toBe("— added in v2");
  expect(value("Frontage (ft)")).toBe("—"); // empty, but the site's release had it: no hint
});

test("a value on no form shows only in a block that names Other details (issue 476)", async () => {
  const other = (named_only: boolean) => () =>
    sampleCase({
      sections: [
        ...sampleCase().sections,
        { key: "_other", title: "Other details", fields: [{ key: "score", label: "Credit score", type: "number", value: 712, since: null, can_correct: false, named_only }] },
      ],
    });
  const draw = async (props: Record<string, unknown>, named_only: boolean) => {
    cleanup();
    drawPage(overview(props), { path: PATH, routes: { "GET /app/cases/MX-0001": other(named_only) } });
    await screen.findByText(props.sections ? "Credit score" : "Site name");
    return screen.queryByText("Credit score") !== null;
  };
  expect(await draw({}, true)).toBe(false);
  expect(screen.queryByText("Other details")).toBeNull();
  expect(await draw({ sections: ["_other"] }, true)).toBe(true);
  expect(await draw({}, false)).toBe(true); // a client admin
});

test("`sections` keeps only those sections; no values says so", async () => {
  drawPage(overview({ sections: ["documents"] }), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments } });
  await screen.findByText("Signed LOI");
  expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual(["Documents"]);
});

test("a case without start values says so", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ sections: [] }) } });
  expect(await screen.findByText("No details yet")).toBeDefined();
});

// S3-55: each of the new types reads as people say it, by its `property` (or its `type` alone)
test("a multi-select as chips, a range with its length, a percent, a rating, an address with its PIN", async () => {
  const facilities = { type: "array", "x-zm-type": "multi_select", "x-zm-options": [{ id: "parking", label: "Parking" }, { id: "signage", label: "Signage" }] };
  const typed = () =>
    sampleCase({
      sections: [
        {
          key: "site",
          title: "Site",
          fields: [
            { key: "facilities", label: "Facilities", type: "multi_select", value: ["parking", "signage"], since: null, can_correct: false, property: facilities },
            { key: "lock_in", label: "Lease lock-in", type: "date_range", value: { from: "2027-04-01", to: "2030-03-31" }, since: null, can_correct: false },
            { key: "escalation", label: "Rent escalation", type: "percent", value: 5, since: null, can_correct: false },
            { key: "footfall", label: "Footfall potential", type: "rating", value: 4, since: null, can_correct: false },
            { key: "addr", label: "Site address", type: "address", value: { text: "12 SV Road, Mumbai, Maharashtra 400058", pin: "400058" }, since: null, can_correct: false },
            { key: "old_addr", label: "Old address", type: "address", value: { text: "12th Main, Indiranagar" }, since: null, can_correct: false },
          ],
        },
      ],
    });
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": typed } });
  await screen.findByText("Facilities");
  const chips = screen.getByText("Parking").parentElement?.parentElement as HTMLElement;
  expect(within(chips).getAllByText(/^(Parking|Signage)$/).map((c) => c.textContent)).toEqual(["Parking", "Signage"]);
  expect(value("Lease lock-in")).toBe("1 Apr 2027 – 31 Mar 2030 (3 yrs)");
  expect(value("Rent escalation")).toBe("5 %");
  expect(value("Footfall potential")).toBe("★ 4/5");
  expect(value("Site address")).toBe("12 SV Road, Mumbai, Maharashtra 400058");
  expect(value("Old address")).toBe("12th Main, Indiranagar"); // stored as {text} before S3-55: still shows
});

// issue 338: an amount reads with ₹, by its property or its type alone
test("a currency reads ₹25,00,000", async () => {
  const typed = () =>
    sampleCase({
      sections: [
        {
          key: "site",
          title: "Site",
          fields: [
            { key: "rent", label: "Monthly rent", type: "currency", value: 2500000, since: null, can_correct: false, property: { type: "number", "x-zm-type": "currency" } },
            { key: "capex", label: "Capex", type: "currency", value: 150000.5, since: null, can_correct: false },
          ],
        },
      ],
    });
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": typed } });
  await screen.findByText("Monthly rent");
  expect([value("Monthly rent"), value("Capex")]).toEqual(["₹25,00,000", "₹1,50,000.5"]);
});

// issue 339: a measured value reads with its unit, by its property, or its type and unit (a computed field has no property)
test("a carpet area reads 1,200 sq ft and a computed lease 3 years", async () => {
  const measured = () =>
    sampleCase({
      sections: [
        {
          key: "site",
          title: "Site",
          fields: [
            { key: "carpet_area", label: "Carpet area", type: "number", value: 1200, since: null, can_correct: false, property: { type: "number", "x-zm-type": "number", "x-zm-unit": "sq_ft" } },
            { key: "lease", label: "Lease", type: "computed", value: 3, since: null, can_correct: false, property: null, unit: "years" },
            { key: "floors", label: "Floors", type: "number", value: 1200, since: null, can_correct: false },
          ],
        },
      ],
    });
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": measured } });
  await screen.findByText("Carpet area");
  expect([value("Carpet area"), value("Lease"), value("Floors")]).toEqual(["1,200 sq ft", "3 years", "1200"]);
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments }, scheme });
  await screen.findByText("Signed LOI");
  await expectNoAxeViolations();
});

test("S3-53: the history icon opens the field's timeline, old → new", async () => {
  const history = {
    entries: [
      { field: "city", label: "City", at: "2026-10-21T09:00:00Z", old: "Pune", new: "Bengaluru", by: "u-sup", by_name: "Supervisor", step: "launch_sup_verdict", step_name: "Supervisor verdict", source: "submission" },
      { field: "city", label: "City", at: "2026-10-18T09:00:00Z", old: null, new: "Pune", by: "u-bd2", by_name: "BD Manager", step: "start", step_name: "Start", source: "start" },
    ],
  };
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/history": () => history } });
  await userEvent.click(await screen.findByRole("button", { name: "History of City" }));
  const found = within(await screen.findByRole("list", { name: "City history" })).getAllByRole("listitem");
  expect(found[0]?.textContent).toContain("Pune → Bengaluru");
  expect(found[0]?.textContent).toContain("Supervisor · Supervisor verdict");
  expect(found[1]?.textContent).toContain("— → Pune");
});

test("S3-55: a step-form date range's history reads by its type, not as JSON", async () => {
  const lockIn = { key: "lock_in", label: "Lease lock-in", type: "date_range", value: { from: "2027-05-01", to: "2030-04-30" }, since: null, can_correct: false };
  const history = {
    entries: [{ field: "lock_in", label: "Lease lock-in", at: "2026-10-21T09:00:00Z", old: { from: "2027-04-01", to: "2030-03-31" }, new: lockIn.value, by: "u-1", by_name: "Asha", step: "legal_lease", step_name: "Lease", source: "submission" }],
  };
  const routes = { "GET /app/cases/MX-0001": () => sampleCase({ sections: [{ key: "lease", title: "Lease", fields: [lockIn] }] }), "GET /app/cases/MX-0001/history": () => history };
  drawPage(overview(), { path: PATH, routes });
  await userEvent.click(await screen.findByRole("button", { name: "History of Lease lock-in" }));
  const found = within(await screen.findByRole("list", { name: "Lease lock-in history" })).getAllByRole("listitem");
  expect(found[0]?.textContent).toContain("1 Apr 2027 – 31 Mar 2030 (3 yrs) → 1 May 2027 – 30 Apr 2030 (3 yrs)");
});

test("S3-53: the drawer says loading, then that nothing changed, or offers a retry", async () => {
  let release: (v: unknown) => void = () => undefined;
  const slow = new Promise((resolve) => (release = resolve));
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/history": () => slow.then(() => ({ entries: [] })) } });
  await userEvent.click(await screen.findByRole("button", { name: "History of City" }));
  expect(await screen.findByText("Loading…")).toBeDefined();
  release(undefined);
  expect(await screen.findByText("No changes recorded")).toBeDefined();
});

test("S3-53: a failed history offers Retry", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/history": () => problem(500) } });
  await userEvent.click(await screen.findByRole("button", { name: "History of City" }));
  expect(await screen.findByText("Couldn't load this history.")).toBeDefined();
  await userEvent.click(screen.getByRole("button", { name: "Retry" })); // asks again
  expect(await screen.findByText("Couldn't load this history.")).toBeDefined();
  await userEvent.keyboard("{Escape}"); // closes the drawer
  await waitFor(() => expect(screen.queryByText("Couldn't load this history.")).toBeNull());
});

test("S3-61: Correct value needs a reason and shows the routing warning", async () => {
  const user = userEvent.setup();
  const sent: unknown[] = [];
  const asked: string[] = [];
  const calls = drawPage(overview(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => correctable(sampleCase(), "city"),
      "GET /app/cases/MX-0001/fields/city/correct/preview": (req) => {
        asked.push(new URL(req.url).searchParams.get("value") ?? "");
        return { routing: true, already_ran: ["Legal"], warning: "Rules in Legal already went by the old value. Use Repair to move the case." };
      },
      "POST /app/cases/MX-0001/fields/city/correct": (req) => {
        sent.push(req);
        return { id: 1, field: "city", old: "Bengaluru", new: "Pune" };
      },
    },
  });
  await user.click(await screen.findByRole("button", { name: "Options for City" }));
  await user.click(await screen.findByRole("menuitem", { name: "Correct value" }));
  const dialog = await screen.findByRole("dialog", { name: "Correct value: City" });
  const city = await within(dialog).findByRole("textbox", { name: /City/ }); // the form loads when first shown
  await user.clear(city);
  await user.type(city, "Pune");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect(await within(dialog).findAllByText("Required")).toHaveLength(1); // no reason: nothing is asked or sent
  expect(asked).toEqual([]);
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "typo in LOI");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect(await within(dialog).findByText(/Use Repair to move the case/)).toBeDefined(); // the warning waits for a second Confirm
  expect(asked).toEqual(['"Pune"']);
  expect(sent).toHaveLength(0);
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await vi.waitFor(() => expect(sent).toHaveLength(1));
  const post = calls.find((c) => c.method === "POST");
  expect(await post?.clone().json()).toEqual({ value: "Pune", reason: "typo in LOI" });
});

test("a refused correction keeps the dialog open with the field's error; a field the user may not correct has no menu", async () => {
  const user = userEvent.setup();
  drawPage(overview(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => correctable(withDocuments(), "city"),
      "GET /app/cases/MX-0001/fields/city/correct/preview": () => ({ routing: false, already_ran: [], warning: null }),
      "POST /app/cases/MX-0001/fields/city/correct": () => problem(422, [{ path: "/value", message: "No change" }]),
    },
  });
  await screen.findByText("Signed LOI");
  expect(screen.getAllByRole("button", { name: /^Options for/ })).toHaveLength(1); // issue 476: City's, not its neighbours'
  await user.click(await screen.findByRole("button", { name: "Options for City" }));
  await user.click(await screen.findByRole("menuitem", { name: "Correct value" }));
  const dialog = await screen.findByRole("dialog", { name: "Correct value: City" });
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "same");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  expect(await within(dialog).findByText("No change")).toBeDefined();
  expect(screen.getByRole("dialog", { name: "Correct value: City" })).toBeDefined();
});

test("without can_correct there is no menu", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase() } });
  await screen.findByText("Site name");
  expect(screen.queryByRole("button", { name: /Options for/ })).toBeNull();
});

// monthly_rent is a currency field of a step form (site_details): the step's own section, after the start form's
const withStepRent = () =>
  correctable(
    sampleCase({
      sections: [
        ...sampleCase().sections,
        {
          key: "step.site_details",
          title: "Fill site details",
          fields: [
            { key: "monthly_rent", label: "Monthly rent", type: "currency", value: 120000, since: null, can_correct: false },
            { key: "rent_total", label: "Rent total", type: "computed", value: 1440000, since: null, can_correct: false },
          ],
        },
      ],
    }),
    "monthly_rent",
  );

test("issue 476: what a step filled in shows under its name, with its history; `_steps` keeps only those", async () => {
  const routes = { "GET /app/cases/MX-0001": withStepRent };
  const headings = () => screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
  drawPage(overview(), { path: PATH, routes });
  await screen.findByText("Monthly rent");
  expect(headings()).toEqual(["Site", "Fill site details"]);
  expect(screen.getByRole("button", { name: "History of Monthly rent" })).toBeDefined();
  cleanup();
  drawPage(overview({ sections: ["_steps"] }), { path: PATH, routes });
  await screen.findByText("Monthly rent");
  expect(headings()).toEqual(["Fill site details"]);
});

test("S3-61: a step-form currency field is corrected as a number, and a computed one has no menu", async () => {
  const user = userEvent.setup();
  const calls = drawPage(overview(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": withStepRent,
      "GET /app/cases/MX-0001/fields/monthly_rent/correct/preview": () => ({ routing: false, already_ran: [], warning: null }),
      "POST /app/cases/MX-0001/fields/monthly_rent/correct": () => ({ id: 2, field: "monthly_rent", old: 120000, new: 12000 }),
    },
  });
  await screen.findByText("Monthly rent");
  expect(screen.queryByRole("button", { name: "Options for Rent total" })).toBeNull(); // computed: it follows its inputs
  await user.click(screen.getByRole("button", { name: "Options for Monthly rent" }));
  await user.click(await screen.findByRole("menuitem", { name: "Correct value" }));
  const dialog = await screen.findByRole("dialog", { name: "Correct value: Monthly rent" });
  const rent = within(dialog).getByRole("textbox", { name: /Monthly rent/ });
  await user.clear(rent);
  await user.type(rent, "12000");
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "typo in LOI");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await vi.waitFor(() => expect(calls.find((c) => c.method === "POST")).toBeDefined());
  expect(await calls.find((c) => c.method === "POST")?.clone().json()).toEqual({ value: 12000, reason: "typo in LOI" });
});

test("S3-61: a step-form select is corrected from the options its property carries", async () => {
  const user = userEvent.setup();
  const calls = drawPage(overview(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          sections: [
            {
              key: "_other",
              title: "Other details",
              fields: [
                {
                  key: "site_type",
                  label: "Site type",
                  type: "select",
                  value: "high_street",
                  since: null,
                  can_correct: true,
                  property: { type: "string", enum: ["high_street", "mall"], "x-zm-type": "select", "x-zm-options": [{ id: "high_street", label: "High street" }, { id: "mall", label: "Mall" }] },
                },
              ],
            },
          ],
        }),
      "GET /app/cases/MX-0001/fields/site_type/correct/preview": () => ({ routing: false, already_ran: [], warning: null }),
      "POST /app/cases/MX-0001/fields/site_type/correct": () => ({ id: 3, field: "site_type", old: "high_street", new: "mall" }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Options for Site type" }));
  await user.click(await screen.findByRole("menuitem", { name: "Correct value" }));
  const dialog = await screen.findByRole("dialog", { name: "Correct value: Site type" });
  await user.click(within(dialog).getAllByLabelText(/Site type/)[0] as HTMLElement);
  await user.click(await screen.findByRole("option", { name: "Mall" }));
  await user.type(within(dialog).getByRole("textbox", { name: /Reason/ }), "wrong type");
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await vi.waitFor(() => expect(calls.find((c) => c.method === "POST")).toBeDefined());
  expect(await calls.find((c) => c.method === "POST")?.clone().json()).toEqual({ value: "mall", reason: "wrong type" });
});

test("correcting a person offers the people that field may name on this case (issue 508)", async () => {
  const user = userEvent.setup();
  const base = correctable(sampleCase(), "city");
  const sections = base.sections.map((s) => ({ ...s, fields: s.fields.map((f) => (f.key === "city" ? { ...f, type: "user", label: "Lead", value: null, property: { type: "string", "x-zm-type": "user", "x-zm-pick-from": [{ region_from: "zone" }] } } : f)) }));
  const calls = drawPage(overview(), {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () => ({ ...base, sections }),
      "GET /app/fields/city/people": () => ({ department: null, people: [{ id: "u-1", name: "Asha Rao", email: "asha@x.test" }], waits_for: null }),
    },
  });
  await user.click(await screen.findByRole("button", { name: "Options for Lead" }));
  await user.click(await screen.findByRole("menuitem", { name: "Correct value" }));
  const dialog = await screen.findByRole("dialog", { name: "Correct value: Lead" });
  await user.click(await within(dialog).findByLabelText(/Lead/, { selector: "input" }));
  expect(await screen.findByRole("option", { name: /Asha Rao/ })).toBeDefined();
  const asked = calls.find((c) => new URL(c.url).pathname === "/app/fields/city/people");
  expect(new URL(asked?.url ?? "").search).toBe("?case_code=MX-0001");
});
