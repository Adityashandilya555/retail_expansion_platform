import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import amounts from "../../schema/tests/fixtures/amount_cases.json";
import caEntry from "../../schema/tests/fixtures/fin_ca_entry.schema.json";
import vendorRules from "../../schema/tests/fixtures/vendor_rules.schema.json";
import { sampleAllocate as ALLOC, sampleApproval as APPR, sampleDdChecklist as DD } from "./samples";
import { pickDate } from "./test/pickDate";
import { regionsTyped, type FormSchema } from "./validate";
import { ZmForm, type ZmFormProps } from "./ZmForm";

const CA = caEntry as FormSchema;

afterEach(() => vi.unstubAllGlobals());
const OUTCOME = "qsr_licences__appr_legal_L3_outcome";
const COMMENT = "qsr_licences__appr_legal_L3_comment";

function renderForm(props: Partial<ZmFormProps> & { schema: FormSchema }, scheme?: "light" | "dark") {
  const onSubmit = props.onSubmit ?? vi.fn<ZmFormProps["onSubmit"]>(async () => undefined);
  const view = renderWithZm(<ZmForm layout={props.schema["x-zm-layout"] ?? []} {...props} onSubmit={onSubmit} />, { scheme });
  return { ...view, onSubmit, user: userEvent.setup() };
}

/** The CSS Mantine generated for the column holding `label`'s field, base rule and `sm` rule. */
function columnCss(label: string): { base: string; sm: string } {
  const col = screen.getByText(new RegExp(`^${label}`), { selector: ".mantine-InputWrapper-label" }).closest<HTMLElement>(".mantine-Grid-col");
  const cls = [...(col?.classList ?? [])].find((c) => c.startsWith("__m__"));
  const css = [...document.querySelectorAll("style")].map((s) => s.textContent).join("\n");
  const rules = [...css.matchAll(new RegExp(`(@media[^{]*\\{)?\\s*\\.${cls}\\{([^}]*)\\}`, "g"))];
  return {
    base: rules.find((r) => !r[1])?.[2] ?? "",
    sm: rules.find((r) => r[1]?.includes("48em"))?.[2] ?? "",
  };
}

describe("legal_dd_checklist", () => {
  test("renders 6 yes/no fields, the textarea and the document slot in the grid", () => {
    renderForm({ schema: DD });
    const section = screen.getByRole("group", { name: "Fill DD checklist" });
    expect(within(section).getAllByRole("radiogroup")).toHaveLength(6);
    for (const label of ["Title document clear", "Sanctioned plan", "OC / CC", "Commercial use permitted", "Property tax paid", "Electricity load OK"]) {
      const group = within(section).getByRole("radiogroup", { name: label });
      expect(within(group).getAllByRole("radio").map((r) => r.getAttribute("value"))).toEqual(["yes", "no"]);
      expect(columnCss(label)).toEqual({ base: expect.stringContaining("100%"), sm: expect.stringContaining("100%") });
    }
    expect(within(section).getByLabelText("Notes").tagName).toBe("TEXTAREA");
    // no file API passed (as in /dev/ui): the slot shows its rule and says why it can't upload
    const slot = within(section).getByRole("group", { name: "DD report" });
    expect(within(slot).getByText("PDF, JPG, PNG · up to 25 MB")).toBeDefined();
    expect(within(slot).getByText("Uploads aren't available here")).toBeDefined();
  });

  test("an uploaded document goes into the submitted values as {key, sha256, name}", async () => {
    const value = { key: "cases/MX-0001/legal_dd_checklist/dd_report/1-dd.pdf", sha256: "a".repeat(64), name: "dd.pdf" };
    const files = { upload: vi.fn(async () => ({ file_id: "f1", upload_url: "http://storage.test/put" })), confirm: vi.fn(async () => value), url: vi.fn() };
    class Xhr {
      upload = {};
      onload: (() => void) | null = null;
      status = 200;
      open() {}
      setRequestHeader() {}
      send() {
        queueMicrotask(() => this.onload?.());
      }
    }
    vi.stubGlobal("XMLHttpRequest", Xhr);
    const { user, onSubmit, container } = renderForm({ schema: DD, files });
    await user.upload(container.querySelector("input[type=file]") as HTMLInputElement, new File(["%PDF-"], "dd.pdf", { type: "application/pdf" }));
    expect(await screen.findByText("Attached: dd.pdf")).toBeDefined();
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ dd_report: value });
  });

  test("a failed submit focuses a document slot's button when it is the first with an error", async () => {
    const files = { upload: vi.fn(), confirm: vi.fn(), url: vi.fn() };
    const schema: FormSchema = { type: "object", required: ["noc"], properties: { noc: { type: "object", title: "NOC", "x-zm-type": "document", "x-zm-document": { accept: ["pdf"], max_mb: 5 } } } };
    const { user } = renderForm({ schema, layout: [{ key: "s", title: "Files", rows: [[{ field: "noc" }]] }], files });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Choose file" }));
  });

  test("a failed submit focuses a slot that can't upload: its group, so the error is still reached (S3-11)", async () => {
    const schema: FormSchema = { type: "object", required: ["noc"], properties: { noc: { type: "object", title: "NOC", "x-zm-type": "document", "x-zm-document": { accept: ["pdf"], max_mb: 5 } } } };
    const { user } = renderForm({ schema, layout: [{ key: "s", title: "Files", rows: [[{ field: "noc" }]] }] });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(document.activeElement).toBe(screen.getByRole("group", { name: /NOC/ }));
  });

  test("a removed optional file isn't submitted (S3-11)", async () => {
    const value = { key: "cases/MX-0001/t/noc/1-noc.pdf", sha256: "a".repeat(64), name: "noc.pdf" };
    const files = { upload: vi.fn(), confirm: vi.fn(), url: vi.fn() };
    const schema: FormSchema = {
      type: "object",
      properties: {
        noc: { type: "object", title: "NOC", "x-zm-type": "document", "x-zm-document": { accept: ["pdf"], max_mb: 5 } },
        note: { type: "string", title: "Note", "x-zm-type": "text" },
      },
    };
    const { user, onSubmit } = renderForm({ schema, layout: [{ key: "s", title: "Files", rows: [[{ field: "noc" }], [{ field: "note" }]] }], files, values: { noc: value, note: "ok" } });
    await user.click(screen.getByRole("button", { name: "Remove noc.pdf" }));
    expect(screen.queryByText("Attached: noc.pdf")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ note: "ok" });
  });

  test("Submit is off while a file uploads, so the task can't complete without it", async () => {
    let stored = () => {};
    class Xhr {
      upload = {};
      onload: (() => void) | null = null;
      status = 200;
      open() {}
      setRequestHeader() {}
      send() {
        stored = () => act(() => this.onload?.());
      }
    }
    vi.stubGlobal("XMLHttpRequest", Xhr);
    const value = { key: "k", sha256: "a".repeat(64), name: "dd.pdf" };
    const files = { upload: vi.fn(async () => ({ file_id: "f1", upload_url: "http://storage.test/put" })), confirm: vi.fn(async () => value), url: vi.fn() };
    const { user, onSubmit, container } = renderForm({ schema: DD, files });
    const submit = screen.getByRole<HTMLButtonElement>("button", { name: "Submit" });
    await user.upload(container.querySelector("input[type=file]") as HTMLInputElement, new File(["%PDF-"], "dd.pdf", { type: "application/pdf" }));
    expect(submit.disabled).toBe(true);
    fireEvent.submit(container.querySelector("form") as HTMLFormElement); // Enter in a text input
    expect(onSubmit).not.toHaveBeenCalled();
    stored();
    await screen.findByText("Attached: dd.pdf");
    expect(submit.disabled).toBe(false);
  });

  test("outcome buttons are off while a file uploads, and on again if it fails", async () => {
    let fail = () => {};
    const files = { upload: vi.fn(() => new Promise<never>((_, reject) => (fail = () => reject(new Error("down"))))), confirm: vi.fn(), url: vi.fn() };
    const schema: FormSchema = { ...APPR, properties: { ...APPR.properties, noc: { title: "NOC", "x-zm-type": "document", "x-zm-document": { accept: ["pdf"], max_mb: 5 } } } };
    const layout = [{ key: "s", title: "Files", rows: [[{ field: "noc" }]] }];
    const { user, container } = renderForm({ schema, layout, files });
    const buttons = () => (APPR.properties[OUTCOME]?.["x-zm-options"] ?? []).map((o) => screen.getByRole<HTMLButtonElement>("button", { name: o.label }));
    await user.upload(container.querySelector("input[type=file]") as HTMLInputElement, new File(["%PDF-"], "noc.pdf", { type: "application/pdf" }));
    expect(buttons().map((b) => b.disabled)).not.toContain(false);
    await act(async () => fail());
    expect(buttons().map((b) => b.disabled)).not.toContain(true);
  });

  test("an approver previews and downloads a document from the case data panel", async () => {
    const version = { id: "f1", field: "loi_file", version: 1, name: "loi.pdf", size_bytes: 10, content_type: "application/pdf", uploaded_by: "u", uploaded_by_name: "BD", uploaded_at: "2026-11-20T10:00:00Z", current: true };
    const files = { upload: vi.fn(), confirm: vi.fn(), url: vi.fn(async () => "http://storage.test/f1"), versions: vi.fn(async () => [version]) };
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const { user } = renderForm({
      schema: { ...APPR, "x-zm-show": ["loi_file", "city"] },
      readOnly: true,
      caseLabel: "Site",
      caseData: { loi_file: { label: "Signed LOI", value: { key: "k", sha256: "0".repeat(64), name: "loi.pdf" } }, city: { label: "City", value: "Pune" } },
      files,
    });
    const panel = screen.getByRole("region", { name: "Site data" });
    expect(await within(panel).findByRole("button", { name: "Preview loi.pdf v1" })).toBeDefined();
    await user.click(within(panel).getByRole("button", { name: "Download loi.pdf v1" }));
    expect(files.url).toHaveBeenCalledWith("f1", true);
    expect(files.versions).toHaveBeenCalledTimes(1); // only for the document, not the city
  });

  test("shows the case data panel from x-zm-show, read-only", () => {
    renderForm({
      schema: DD,
      caseLabel: "Site",
      caseData: { loi_file: { label: "Signed LOI", value: { key: "sites/MX-0001/bd/loi/1-loi.pdf", sha256: "0".repeat(64), name: "loi.pdf" } } },
    });
    const panel = screen.getByRole("region", { name: "Site data" });
    expect(within(panel).getByText("Signed LOI")).toBeDefined();
    expect(within(panel).getByText("loi.pdf")).toBeDefined();
    expect(within(panel).queryByRole("textbox")).toBeNull();
  });

  test("a shown field another step fills later says so while it is empty (issue 483)", () => {
    const schema: FormSchema = { type: "object", properties: {}, "x-zm-show": ["score", "note", "secret"], "x-zm-show-unfilled": ["score", "note", "secret"] };
    renderForm({ schema, layout: [], caseLabel: "Site", caseData: { score: { label: "Score", value: 40 }, note: { label: "Note", value: undefined } } });
    const said = within(screen.getByRole("region", { name: "Site data" })).getAllByRole("definition").map((d) => d.textContent);
    expect(said.slice(0, 2)).toEqual(["40", "Not filled yet"]);
    expect(said[2]).not.toBe("Not filled yet"); // hidden from this person: never says whether it is filled
  });

  test("a yes/no answer submits as a boolean and an unanswered one is left out", async () => {
    const { user, onSubmit } = renderForm({ schema: DD, values: { dd_oc_cc: false } });
    expect((within(screen.getByRole("radiogroup", { name: "OC / CC" })).getByRole("radio", { name: "No" }) as HTMLInputElement).checked).toBe(true);
    await user.click(within(screen.getByRole("radiogroup", { name: "Title document clear" })).getByRole("radio", { name: "Yes" }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ dd_oc_cc: false, dd_title_doc: true });
  });

  test.each(["light", "dark"] as const)("has no axe violations (%s)", async (scheme) => {
    const { container } = renderForm({ schema: DD, caseLabel: "Site", caseData: { loi_file: { label: "Signed LOI", value: null } } }, scheme);
    await expectNoAxeViolations(container);
  });

  test("case data shows each value shape as text, never raw JSON", () => {
    const shapes: Record<string, unknown> = {
      owner: { id: "u-17", name: "Asha Rao" },
      where: { text: "12th Main, Indiranagar" },
      lease: { from: "2026-11-01", to: "2027-10-31" },
      costs: [
        { label: "Rent", amount: 90000 },
        { label: "Deposit", amount: 180000 },
      ],
      tags: ["corner", "metro"],
      checks: { fire: "yes", noc: "na" },
    };
    const caseData = Object.fromEntries(Object.entries(shapes).map(([k, value]) => [k, { label: k, value }]));
    renderForm({ schema: { type: "object", properties: {}, "x-zm-show": Object.keys(shapes) }, layout: [], caseLabel: "Site", caseData });
    const panel = screen.getByRole("region", { name: "Site data" });
    const shown = [...panel.querySelectorAll("dd")].map((dd) => dd.textContent);
    expect(shown).toEqual(["Asha Rao", "12th Main, Indiranagar", "1 Nov 2026 – 31 Oct 2027 (1 yr)", "Rent: 90,000, Deposit: 1,80,000", "corner, metro", "1 yes · 0 no · 1 N/A"]);
  });
});

describe("validation", () => {
  test("a missing required field shows the error and sends no request", async () => {
    const { user, onSubmit } = renderForm({ schema: CA });
    await user.type(screen.getByLabelText(/CA code/), "CA-17");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).not.toHaveBeenCalled();
    const amount = screen.getByLabelText(/Amount \(INR\)/);
    expect(amount.getAttribute("aria-invalid")).toBe("true");
    expect(document.activeElement).toBe(amount);
    expect(screen.getAllByText("Required")).toHaveLength(1);
  });

  test("a cleared text field counts as missing", async () => {
    const { user, onSubmit } = renderForm({ schema: CA, values: { ca_code: "CA-17", ca_amount: 10 } });
    await user.clear(screen.getByLabelText(/CA code/));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/CA code/).getAttribute("aria-invalid")).toBe("true");
  });

  test("a server 422 appears under the right field; unknown paths go to the form", async () => {
    const onSubmit = vi.fn(async () => [
      { path: "/ca_code", message: "CA code already used" },
      { path: "", message: "Release changed, reload" },
    ]);
    const { user } = renderForm({ schema: CA, values: { ca_code: "CA-17", ca_amount: 10 }, onSubmit });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ ca_code: "CA-17", ca_amount: 10 });
    const code = screen.getByLabelText(/CA code/);
    expect(code.getAttribute("aria-invalid")).toBe("true");
    const described = (code.getAttribute("aria-describedby") ?? "").split(" ").map((id) => document.getElementById(id)?.textContent);
    expect(described).toContain("CA code already used");
    expect(screen.getByRole("alert").textContent).toContain("Release changed, reload");
  });

  test("a failed request shows a form alert and re-enables submit", async () => {
    const onSubmit = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    const { user } = renderForm({ schema: CA, values: { ca_code: "CA-17", ca_amount: 10 }, onSubmit });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(screen.getByRole("alert").textContent).toContain("try again");
    expect((screen.getByRole("button", { name: "Submit" }) as HTMLButtonElement).disabled).toBe(false);
  });

  test("submit is disabled while the request is pending", async () => {
    let resolve: () => void = () => {};
    const onSubmit = vi.fn(() => new Promise<void>((r) => (resolve = r)));
    const { user } = renderForm({ schema: CA, values: { ca_code: "CA-17", ca_amount: 10 }, onSubmit });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect((screen.getByRole("button", { name: "Submit" }) as HTMLInputElement).disabled).toBe(true);
    await act(async () => resolve());
    expect((screen.getByRole("button", { name: "Submit" }) as HTMLButtonElement).disabled).toBe(false);
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  test("Enter twice before the first answer submits once; after it, Enter submits again", async () => {
    let resolve: () => void = () => {};
    const onSubmit = vi.fn(() => new Promise<void>((r) => (resolve = r)));
    const { user } = renderForm({ schema: CA, values: { ca_code: "CA-17", ca_amount: 10 }, onSubmit });
    const code = screen.getByLabelText(/CA code/);
    // two submits in one tick, before the disabled button renders
    fireEvent.submit(code);
    fireEvent.submit(code);
    await user.click(code);
    await user.keyboard("{Enter}");
    expect(onSubmit).toHaveBeenCalledTimes(1);
    await act(async () => resolve());
    await user.keyboard("{Enter}");
    expect(onSubmit).toHaveBeenCalledTimes(2);
  });

  test("two outcome clicks in one tick submit once", async () => {
    const onSubmit = vi.fn(() => new Promise<void>(() => {}));
    renderForm({ schema: APPR, onSubmit });
    const approve = screen.getByRole("button", { name: "Approve" });
    fireEvent.click(approve);
    fireEvent.click(approve);
    await act(async () => {});
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });
});

describe("approval task", () => {
  test("outcomes are buttons: the first is primary, reject is red", () => {
    renderForm({ schema: APPR });
    const approve = screen.getByRole("button", { name: "Approve" });
    const sendBack = screen.getByRole("button", { name: "Send back" });
    const reject = screen.getByRole("button", { name: "Reject" });
    expect(approve.getAttribute("data-variant")).toBe("filled");
    expect(sendBack.getAttribute("data-variant")).not.toBe("filled");
    expect(reject.getAttribute("style")).toContain("red");
    expect(approve.getAttribute("style") ?? "").not.toContain("red");
    expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
  });

  test("send back without a comment is rejected and focuses the comment until it has text", async () => {
    const { user, onSubmit } = renderForm({ schema: APPR });
    await user.click(screen.getByRole("button", { name: "Send back" }));
    expect(onSubmit).not.toHaveBeenCalled();
    const comment = screen.getByLabelText("Comment");
    expect(document.activeElement).toBe(comment);
    expect(comment.getAttribute("aria-invalid")).toBe("true");
    await user.type(comment, "Fire NOC is missing.");
    expect(comment.hasAttribute("aria-invalid")).toBe(false);
    await user.click(screen.getByRole("button", { name: "Send back" }));
    expect(onSubmit).toHaveBeenCalledWith({ [OUTCOME]: "send_back", [COMMENT]: "Fire NOC is missing." });
  });

  test("approve needs no comment", async () => {
    const { user, onSubmit } = renderForm({ schema: APPR });
    await user.click(screen.getByRole("button", { name: "Approve" }));
    expect(onSubmit).toHaveBeenCalledWith({ [OUTCOME]: "approve" });
  });

  test.each(["light", "dark"] as const)("has no axe violations (%s)", async (scheme) => {
    const { container } = renderForm({ schema: APPR, caseLabel: "Store", caseData: { store_name: { label: "Store name", value: "Indiranagar" } } }, scheme);
    await expectNoAxeViolations(container);
  });
});

describe("user field", () => {
  const PEOPLE = {
    department: "Design",
    people: [
      { id: "u-asha", name: "Asha Rao", email: "asha@matrix.test" },
      { id: "u-asha-b", name: "Asha Rao", email: "asha.b@matrix.test" },
      { id: "u-dev", name: "Dev Menon", email: "dev@matrix.test" },
    ],
  };
  type Loader = NonNullable<ZmFormProps["loadPeople"]>;
  const loader = () => vi.fn<Loader>(async () => PEOPLE);
  const picker = () => screen.getByLabelText(/Design executive/, { selector: "input" }) as HTMLInputElement;
  const dropdown = async () => (await screen.findByRole("listbox")).textContent;

  test("a multiple user field is a multi-select of people and submits a list of ids (S3-52)", async () => {
    const schema = {
      type: "object",
      properties: {
        reviewers: { type: "array", items: { type: "string" }, uniqueItems: true, title: "Reviewers", "x-zm-type": "user", "x-zm-multiple": true },
      },
      "x-zm-layout": [{ key: "s", title: "Who", rows: [[{ field: "reviewers" }]] }],
    } as unknown as typeof ALLOC;
    const loadPeople = loader();
    const { user, onSubmit } = renderForm({ schema, loadPeople });
    expect(loadPeople).toHaveBeenCalledWith("reviewers");
    await user.click(screen.getByLabelText("Reviewers", { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: /Dev Menon/ }));
    await user.click(screen.getByRole("option", { name: /asha\.b@matrix\.test/ }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ reviewers: ["u-dev", "u-asha-b"] });
  });

  test("a searchable picker; two people of one name are told apart by email; submits the picked id", async () => {
    const loadPeople = loader();
    const { user, onSubmit } = renderForm({ schema: ALLOC, loadPeople });
    expect(loadPeople).toHaveBeenCalledWith("design_exec");
    expect(screen.getByText("Design executive").closest("label")?.textContent).toContain("*"); // withAsterisk
    await user.type(picker(), "ash");
    expect((await screen.findAllByRole("option")).map((o) => o.textContent)).toEqual(["Asha Raoasha@matrix.test", "Asha Raoasha.b@matrix.test"]);
    await user.click(screen.getByRole("option", { name: /asha\.b@matrix\.test/ }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ design_exec: "u-asha-b" });
  });

  const LIMITED = {
    type: "object",
    properties: {
      zone: { type: "string", title: "Zone", "x-zm-type": "select", "x-zm-options": [{ id: "west", label: "West" }, { id: "east", label: "East" }] },
      design_exec: { type: "string", title: "Design executive", "x-zm-type": "user", "x-zm-pick-from": [{ role: "cfo" }, { region_from: "zone" }] },
    },
    "x-zm-layout": [{ key: "s", title: "Who", rows: [[{ field: "zone" }], [{ field: "design_exec" }]] }],
  } as unknown as typeof ALLOC;

  test("a field limited to the case's region asks again as the region changes, and says what it waits for (issue 508)", async () => {
    const loadPeople = vi.fn<Loader>(async (_, typed) => (typed?.[0] === "zone:west" ? PEOPLE : { department: "CFO", people: [], waits_for: "Zone" }));
    const { user } = renderForm({ schema: LIMITED, loadPeople });
    await waitFor(() => expect(screen.getAllByText("Fill in Zone to see who you can pick.").length).toBeGreaterThan(0)); // under the field, and in the list
    expect(loadPeople).toHaveBeenCalledWith("design_exec", ["zone:"]);
    await user.click(screen.getByLabelText("Zone", { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: "West" }));
    await waitFor(() => expect(loadPeople).toHaveBeenLastCalledWith("design_exec", ["zone:west"]));
    await waitFor(() => expect(screen.queryAllByText(/Fill in Zone/)).toEqual([]));
    expect(loadPeople).toHaveBeenCalledTimes(2); // not on other keystrokes
  });

  test("what the form holds of the region: hidden is empty, and a lookup that fills it sends its pick", () => {
    const schema = { ...LIMITED, properties: { ...LIMITED.properties, city: { type: "object", "x-zm-type": "lookup", "x-zm-lookup": { source: "list:cities", show: ["name"], fills: ["zone"] } } } } as unknown as typeof ALLOC;
    const values = { zone: "west", city: { id: "row-1" } };
    expect(regionsTyped(schema, "design_exec", values, new Set())).toEqual(["city:row-1"]); // the pick fills the zone
    expect(regionsTyped(schema, "design_exec", { zone: "west", city: null }, new Set())).toEqual(["zone:west", "city:"]);
    expect(regionsTyped(schema, "design_exec", values, new Set(["city"]))).toEqual(["zone:west", "city:"]);
    expect(regionsTyped(schema, "design_exec", values, new Set(["zone"]))).toEqual(["zone:", "city:row-1"]);
    expect(regionsTyped(ALLOC, "design_exec", values, new Set())).toEqual([]);
  });

  test("while loading the list says so; a search that matches nobody says that", async () => {
    let answer: (found: typeof PEOPLE) => void = () => {};
    const { user } = renderForm({ schema: ALLOC, loadPeople: () => new Promise((r) => (answer = r)) });
    await user.click(picker());
    expect(await dropdown()).toBe("Loading people…");
    await act(async () => answer(PEOPLE));
    await user.type(picker(), "zz");
    expect(await dropdown()).toBe("Nobody by that name");
  });

  test.each([
    ["Design", "No one in Design can be picked yet. Ask your client admin to add someone."],
    [null, "No one can be picked yet. Ask your client admin to add someone."],
  ])("nobody to pick (%s): the field says why, in the list too, beside a Required error", async (department, why) => {
    const { user, onSubmit } = renderForm({ schema: ALLOC, loadPeople: async () => ({ department, people: [] }) });
    const described = () => (picker().getAttribute("aria-describedby") ?? "").split(" ").map((id) => document.getElementById(id)?.textContent);
    await waitFor(() => expect(described()).toContain(why)); // the description, read with the field
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("Required")).toBeDefined();
    await user.click(picker());
    expect(await dropdown()).toBe(why);
  });

  test("read-only: disabled, nothing fetched, nothing to explain", () => {
    const loadPeople = loader();
    renderForm({ schema: ALLOC, readOnly: true, loadPeople });
    expect(picker().disabled).toBe(true);
    expect(loadPeople).not.toHaveBeenCalled();
    expect(screen.queryByText("Can't load people here")).toBeNull();
  });

  test("an editable form without loadPeople says it can't load people, beside the field's error", async () => {
    const { user, onSubmit } = renderForm({ schema: ALLOC });
    expect(picker().disabled).toBe(true);
    expect(screen.getByText("Can't load people here")).toBeDefined();
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("Required")).toBeDefined();
  });

  test.each([
    ["read-only, {id, name} from the API", { readOnly: true, values: { design_exec: { id: "u-asha", name: "Asha Rao" } } }, "Asha Rao"],
    ["read-only, an id alone", { readOnly: true, values: { design_exec: "u-asha" } }, "Someone picked earlier"],
    ["an id on the list", { loadPeople: loader(), values: { design_exec: "u-dev" } }, "Dev Menon"],
    ["an id no longer on the list", { loadPeople: loader(), values: { design_exec: "u-gone" } }, "Someone no longer on the list"],
  ] as const)("the value it holds shows (%s)", async (_, props, shown) => {
    renderForm({ schema: ALLOC, ...props });
    await waitFor(() => expect(picker().value).toBe(shown));
  });

  test("the API's 422 shows on the picker", async () => {
    const onSubmit = vi.fn(async () => [{ path: "/design_exec", message: "Pick someone from the list" }]);
    const { user } = renderForm({ schema: ALLOC, loadPeople: loader(), values: { design_exec: "u-gone" }, onSubmit });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(await screen.findByText("Pick someone from the list")).toBeDefined();
    expect(picker().getAttribute("aria-invalid")).toBe("true");
  });

  test("a list that doesn't load says so, and Try again works with the list open", async () => {
    const loadPeople = vi.fn<Loader>().mockRejectedValueOnce(new Error("503")).mockResolvedValue(PEOPLE);
    const { user } = renderForm({ schema: ALLOC, loadPeople });
    expect(await screen.findByText(/Couldn't load the people to pick from\./)).toBeDefined();
    await user.click(picker());
    expect(await dropdown()).toBe("Couldn't load the people to pick from");
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await user.click(picker());
    expect(await screen.findByRole("option", { name: /dev@matrix\.test/ })).toBeDefined();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(loadPeople).toHaveBeenCalledTimes(2);
  });

  test("a failed load keeps Try again beside a Required error", async () => {
    const { user } = renderForm({ schema: ALLOC, loadPeople: async () => Promise.reject(new Error("503")) });
    await screen.findByRole("button", { name: "Try again" });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(screen.getByText(/^Required\./)).toBeDefined();
    expect(screen.getByRole("button", { name: "Try again" })).toBeDefined();
  });

  test.each(["light", "dark"] as const)("has no axe violations (%s)", async (scheme) => {
    const { container } = renderForm({ schema: ALLOC, loadPeople: loader() }, scheme);
    await screen.findByLabelText(/Design executive/, { selector: "input" });
    await expectNoAxeViolations(container);
  });
});

describe("field types", () => {
  const ALL: FormSchema = {
    type: "object",
    additionalProperties: false,
    required: ["name"],
    properties: {
      name: { type: "string", title: "Name", "x-zm-type": "text" },
      area: { type: "number", title: "Area", "x-zm-type": "number" },
      rent: { type: "number", title: "Rent", "x-zm-type": "currency" },
      opened: { type: "string", format: "date", title: "Opened", "x-zm-type": "date" },
      model: { type: "string", enum: ["kiosk", "cafe"], title: "Model", "x-zm-type": "select", "x-zm-options": [{ id: "kiosk", label: "Kiosk" }, { id: "cafe", label: "Café" }] },
      checks: { type: "object", title: "Checks", "x-zm-type": "map" }, // a type this app doesn't know
    },
  };
  const layout = [
    { key: "a", title: "Basics", rows: [[{ field: "name", span: 6 }, { field: "area", span: 6 }], [{ field: "rent", span: 4 }, { field: "opened", span: 4 }, { field: "model", span: 4 }], [{ field: "checks" }]] },
  ];

  test("each type gets its Mantine input and the configured span from sm up", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { user, onSubmit } = renderForm({ schema: ALL, layout, values: { rent: 250000 } });
    expect((screen.getByLabelText(/Rent/) as HTMLInputElement).value).toBe("₹ 2,50,000");
    expect((await screen.findByLabelText(/Opened/)).tagName).toBe("BUTTON"); // @mantine/dates' DatePickerInput (S3-55)
    expect(screen.getByLabelText("Checks").getAttribute("placeholder")).toBe("Not available in the app yet");
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("map"));
    expect(columnCss("Name")).toEqual({ base: expect.stringContaining("100%"), sm: expect.stringContaining("50%") });
    expect(columnCss("Rent").sm).toContain("33.3");

    await user.type(screen.getByLabelText(/Name/), "Indiranagar");
    await user.type(screen.getByLabelText(/Area/), "1200");
    await user.click(screen.getByLabelText(/Model/, { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: "Café" }));
    await user.click(screen.getByLabelText(/Opened/));
    await pickDate(user, "2026-11-01");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ name: "Indiranagar", area: 1200, rent: 250000, opened: "2026-11-01", model: "cafe" });
    warn.mockRestore();
  });

  test("decimals and negative numbers can be typed and submit as numbers", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { user, onSubmit } = renderForm({ schema: ALL, layout, values: { name: "Indiranagar" } });
    await user.type(screen.getByLabelText(/Area/), "-0.5");
    await user.type(screen.getByLabelText(/Rent/), "150000.50");
    expect((screen.getByLabelText(/Area/) as HTMLInputElement).value).toBe("-0.5");
    expect((screen.getByLabelText(/Rent/) as HTMLInputElement).value).toBe("₹ 1,50,000.50");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ name: "Indiranagar", area: -0.5, rent: 150000.5 });
    warn.mockRestore();
  });

  // every workflow.json type is drawn since S3-55: these stand for a type a newer release could bring
  describe("a required field of a type the app doesn't know", () => {
    const CANT: FormSchema = {
      type: "object",
      additionalProperties: false,
      required: ["where", "rooms"],
      properties: {
        where: { type: "object", title: "Shop address", "x-zm-type": "map" },
        rooms: { type: "object", title: "Room list", "x-zm-type": "floor_plan" },
      },
    };
    const rows = [{ key: "a", title: "Site", rows: [[{ field: "where" }], [{ field: "rooms" }]] }];
    beforeEach(() => void vi.spyOn(console, "warn").mockImplementation(() => {}));
    afterEach(() => vi.restoreAllMocks());

    test("shows Required on submit and sends nothing", async () => {
      const { user, onSubmit } = renderForm({ schema: CANT, layout: rows });
      for (const label of ["Shop address", "Room list"]) expect(screen.getByText(label, { selector: "label", exact: false }).textContent).toContain("*");
      await user.click(screen.getByRole("button", { name: "Submit" }));
      expect(onSubmit).not.toHaveBeenCalled();
      for (const label of [/Shop address/, /Room list/]) expect(screen.getByLabelText(label).getAttribute("aria-invalid")).toBe("true");
      expect(screen.getAllByText("Required")).toHaveLength(2);
      expect(document.activeElement).toBe(screen.getByLabelText(/Shop address/)); // the first with an error
    });

    test("shows a stored value read-only, and the placeholder when there is none", () => {
      renderForm({ schema: CANT, layout: rows, values: { where: { text: "12th Main, Indiranagar" } } });
      const where = screen.getByLabelText(/Shop address/) as HTMLInputElement;
      expect([where.value, where.readOnly]).toEqual(["12th Main, Indiranagar", true]);
      expect((screen.getByLabelText(/Room list/) as HTMLInputElement).value).toBe("");
    });

    test.each(["light", "dark"] as const)("has no axe violations with the errors shown (%s)", async (scheme) => {
      const { container, user } = renderForm({ schema: CANT, layout: rows }, scheme);
      await user.click(screen.getByRole("button", { name: "Submit" }));
      await expectNoAxeViolations(container);
    });
  });

  test("read-only shows values without actions", () => {
    renderForm({ schema: APPR, readOnly: true, values: { [OUTCOME]: "approve", [COMMENT]: "ok" } });
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByLabelText("Comment").hasAttribute("readonly")).toBe(true);
  });

  // The Codex review worried readOnly reaches Radio.Group but not its radios. Mantine 9.7.2's Radio.Group
  // ignores changes while readOnly (RadioGroup.mjs: `!readOnly && setValue(...)`); this pins that.
  test("read-only yes/no answers can't be changed by click or keyboard", async () => {
    renderForm({ schema: DD, readOnly: true, values: { dd_title_doc: true } });
    const group = screen.getByRole("radiogroup", { name: "Title document clear" });
    const yes = within(group).getByRole("radio", { name: "Yes" }) as HTMLInputElement;
    const no = within(group).getByRole("radio", { name: "No" }) as HTMLInputElement;
    const user = userEvent.setup();
    await user.click(no);
    expect([yes.checked, no.checked]).toEqual([true, false]);
    yes.focus();
    await user.keyboard("{ArrowRight}");
    expect([yes.checked, no.checked]).toEqual([true, false]);
  });
});

describe("issue 338: currency shorthand, the amount in words, ₹ on read-only amounts", () => {
  const LEASE: FormSchema = {
    type: "object",
    additionalProperties: false,
    properties: {
      rent: { type: "number", title: "Monthly rent", "x-zm-type": "currency", description: "Before GST" },
      deposit: { type: "number", title: "Deposit", "x-zm-type": "currency" },
    },
  };
  const rows = [{ key: "lease", title: "Lease", rows: [[{ field: "rent" }], [{ field: "deposit" }]] }];
  const rent = () => screen.getByLabelText<HTMLInputElement>(/Monthly rent/);
  const deposit = () => screen.getByLabelText<HTMLInputElement>(/Deposit/);
  /** What a screen reader reads with the input after its name: its description and error. */
  const described = (input: HTMLElement) => (input.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean).map((id) => document.getElementById(id)?.textContent);
  const sheetReads = (text: string) => amounts.cases.find((c) => c.text === text)?.amount;

  test.each(["25L", "25 lakh", "25 lac"])("typing %s shows ₹ 25,00,000 and submits 2500000", async (text) => {
    const { user, onSubmit } = renderForm({ schema: LEASE, layout: rows });
    await user.type(rent(), text);
    expect(rent().value).toBe("₹ 25,00,000");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ rent: 2500000 });
  });

  test.each([
    ["2.5 cr", 25000000],
    ["2.5 crore", 25000000],
    ["50k", 50000],
  ])("typing %s submits %d", async (text, amount) => {
    const { user, onSubmit } = renderForm({ schema: LEASE, layout: rows });
    await user.type(rent(), text);
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ rent: amount });
  });

  test.each(["25L", "2.5 cr", "2.5 crore", "Rs. 1.5 L", "₹ 2,20,000", "2 Cr"])("pasting %s submits what the sheet import reads for it", async (text) => {
    const { user, onSubmit } = renderForm({ schema: LEASE, layout: rows, values: { rent: 40000 } });
    await user.click(rent());
    await user.paste(text);
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(sheetReads(text)).toEqual(expect.any(Number));
    expect(onSubmit).toHaveBeenCalledWith({ rent: sheetReads(text) });
  });

  test("a paste that isn't an amount leaves the value as it was and says how to write one", async () => {
    const { user, onSubmit } = renderForm({ schema: LEASE, layout: rows, values: { rent: 40000 } });
    await user.click(rent());
    await user.paste("about 25 lakhs approx");
    expect(rent().value).toBe("₹ 40,000");
    expect(rent().getAttribute("aria-invalid")).toBe("true");
    expect(described(rent())).toContain("Enter an amount, like 25,00,000 or 25 L");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ rent: 40000 });
    await user.type(rent(), "0"); // the next change clears it
    expect(screen.queryByText("Enter an amount, like 25,00,000 or 25 L")).toBeNull();
  });

  test("a plain number pasted goes in where the cursor is, as before", async () => {
    const { user, onSubmit } = renderForm({ schema: LEASE, layout: rows });
    await user.click(rent());
    await user.paste("2,50,000");
    expect(rent().value).toBe("₹ 2,50,000");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ rent: 250000 });
  });

  test("the amount in words is part of the description, after the help, and not a live region", () => {
    const { container } = renderForm({ schema: LEASE, layout: rows, values: { rent: 2500000, deposit: 25 } });
    expect(described(rent())).toEqual(["Before GST₹25 lakh"]);
    const words = screen.getByText("₹25 lakh");
    expect(screen.getByText("Before GST").compareDocumentPosition(words) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(described(deposit())).toEqual(["₹25"]);
    expect(container.querySelector("[aria-live]")).toBeNull();
  });

  test("the words follow what is typed; an empty box has none", async () => {
    const { user } = renderForm({ schema: LEASE, layout: rows });
    expect(deposit().hasAttribute("aria-describedby")).toBe(false);
    await user.type(deposit(), "25");
    expect(described(deposit())).toEqual(["₹25"]);
    await user.type(deposit(), "L");
    expect(described(deposit())).toEqual(["₹25 lakh"]);
    await user.clear(deposit());
    expect(deposit().hasAttribute("aria-describedby")).toBe(false);
  });

  test("an earlier step's amount reads ₹25,00,000 in the case data panel", () => {
    renderForm({
      schema: { type: "object", properties: {}, "x-zm-show": ["rent", "area"] },
      layout: [],
      caseLabel: "Site",
      caseData: { rent: { label: "Monthly rent", value: 2500000, type: "currency" }, area: { label: "Carpet area", value: 1200, type: "number" } },
    });
    const panel = screen.getByRole("region", { name: "Site data" });
    expect([...panel.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual(["₹25,00,000", "1,200"]);
  });

  test.each(["light", "dark"] as const)("has no axe violations with the words and a refused paste (%s)", async (scheme) => {
    const { container, user } = renderForm({ schema: LEASE, layout: rows, values: { rent: 2500000 } }, scheme);
    await user.click(deposit());
    await user.paste("soon");
    expect(screen.getByText("Enter an amount, like 25,00,000 or 25 L")).toBeDefined();
    await expectNoAxeViolations(container);
  });
});

describe("issue 339: a number field's unit", () => {
  const SITE: FormSchema = {
    type: "object",
    additionalProperties: false,
    properties: {
      carpet_area: { type: "number", title: "Carpet area", "x-zm-type": "number", "x-zm-unit": "sq_ft", description: "Inside the walls" },
      lock_in: { type: "number", title: "Lock-in", "x-zm-type": "number", "x-zm-unit": "months" },
      floors: { type: "number", title: "Floors", "x-zm-type": "number" },
      lease: { type: "number", readOnly: true, title: "Lease", "x-zm-type": "computed", "x-zm-unit": "years", "x-zm-formula": "lock_in / 12" },
    },
  };
  const rows = [{ key: "site", title: "Site", rows: [[{ field: "carpet_area" }], [{ field: "lock_in" }], [{ field: "floors" }], [{ field: "lease" }]] }];
  const box = (label: RegExp) => screen.getByLabelText<HTMLInputElement>(label);
  const described = (input: HTMLElement) => (input.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean).map((id) => document.getElementById(id)?.textContent);

  test("typing 1200 shows 1,200 sq ft and submits 1200", async () => {
    const { user, onSubmit } = renderForm({ schema: SITE, layout: rows });
    await user.type(box(/Carpet area/), "1200");
    expect(box(/Carpet area/).value).toBe("1,200 sq ft");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ carpet_area: 1200 });
  });

  test("a plural unit reads 1 month, then 12 months as it is typed", async () => {
    const { user, onSubmit } = renderForm({ schema: SITE, layout: rows });
    await user.type(box(/Lock-in/), "1");
    expect(box(/Lock-in/).value).toBe("1 month");
    await user.type(box(/Lock-in/), "2");
    expect(box(/Lock-in/).value).toBe("12 months");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).toHaveBeenCalledWith({ lock_in: 12 });
  });

  test("the unit is said under the box, after the help, before anything is typed; a number without one is as before", async () => {
    const { user } = renderForm({ schema: SITE, layout: rows });
    expect(described(box(/Carpet area/))).toEqual(["Inside the wallsUnit: sq ft"]);
    expect(described(box(/Lock-in/))).toEqual(["Unit: months"]);
    expect(box(/Floors/).hasAttribute("aria-describedby")).toBe(false);
    await user.type(box(/Floors/), "1200");
    expect(box(/Floors/).value).toBe("1200");
  });

  test("a computed field shows its value with its unit", () => {
    renderForm({ schema: SITE, layout: rows, values: { lock_in: 36 } });
    expect(box(/Lease/).value).toBe("3 years");
  });

  test("an earlier step's measured value reads 1,200 sq ft in the case data panel", () => {
    renderForm({
      schema: { type: "object", properties: {}, "x-zm-show": ["carpet_area", "lock_in", "floors"] },
      layout: [],
      caseLabel: "Site",
      caseData: {
        carpet_area: { label: "Carpet area", value: 1200, type: "number", unit: "sq_ft" },
        lock_in: { label: "Lock-in", value: 1, type: "number", unit: "months" },
        floors: { label: "Floors", value: 3, type: "number" },
      },
    });
    const panel = screen.getByRole("region", { name: "Site data" });
    expect([...panel.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual(["1,200 sq ft", "1 month", "3"]);
  });

  test.each(["light", "dark"] as const)("has no axe violations with units (%s)", async (scheme) => {
    const { container } = renderForm({ schema: SITE, layout: rows, values: { carpet_area: 1200, lock_in: 36 } }, scheme);
    await expectNoAxeViolations(container);
  });
});

describe("issue 221: form and document rules", () => {
  const RULES = vendorRules as FormSchema;

  test("visible_if: the MSME certificate and the MSME section show only once MSME registered is yes", async () => {
    const { user } = renderForm({ schema: RULES });
    expect(screen.queryByRole("group", { name: "MSME certificate" })).toBeNull();
    expect(screen.queryByRole("group", { name: "MSME" })).toBeNull();
    await user.click(within(screen.getByRole("radiogroup", { name: "MSME registered" })).getByRole("radio", { name: "Yes" }));
    expect(screen.getByRole("group", { name: "MSME certificate" })).toBeDefined();
    expect(screen.getByRole("group", { name: "MSME" })).toBeDefined();
  });

  test("required_if: with yes and no file the submit stops at the certificate; with no it goes, without the hidden value", async () => {
    const { user, onSubmit } = renderForm({ schema: RULES, values: { site_name: "Acme Traders", udyam_no: "UDYAM-1" } });
    const msme = screen.getByRole("radiogroup", { name: "MSME registered" });
    await user.click(within(msme).getByRole("radio", { name: "Yes" }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(await screen.findByText("Required")).toBeDefined();
    expect(onSubmit).not.toHaveBeenCalled();
    await user.click(within(msme).getByRole("radio", { name: "No" }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledOnce());
    // the MSME section is hidden: its stale value is cleared, never sent
    expect(onSubmit).toHaveBeenCalledWith({ site_name: "Acme Traders", msme_registered: false });
  });

  test("a pattern's own message shows at the field", async () => {
    const { user, onSubmit } = renderForm({ schema: RULES, values: { site_name: "Acme Traders" } });
    await user.type(screen.getByLabelText("GSTIN"), "27AAAPL");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(await screen.findByText("Enter a 15-character GSTIN")).toBeDefined();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  test("a slot with file counts lists its files and says how many it takes", () => {
    const doc = (n: string) => ({ key: `c/${n}.jpg`, sha256: "0".repeat(64), name: `${n}.jpg` });
    renderForm({ schema: RULES, values: { site_photos: [doc("front"), doc("back")] } });
    expect(screen.getByText("2 added: at least 2, at most 3")).toBeDefined();
    expect(screen.getByRole("button", { name: "Remove front.jpg" })).toBeDefined();
  });
});

describe("a colleague's part of the form (issue 554)", () => {
  const schema = {
    type: "object",
    properties: { name: { type: "string", title: "Name", minLength: 1 }, rent: { type: "number", title: "Rent", maximum: 10, "x-zm-type": "number" } },
    required: ["name", "rent"],
    "x-zm-layout": [{ key: "s", title: "S", rows: [[{ field: "name" }, { field: "rent" }]] }],
  } as unknown as FormSchema;

  test("an empty required field doesn't stop them, a wrong value does", async () => {
    const { onSubmit, user } = renderForm({ schema, partial: {}, submitLabel: "Send your answer" });
    const rent = screen.getByLabelText("Rent"); // no asterisk
    await user.type(rent, "11");
    await user.click(screen.getByRole("button", { name: "Send your answer" }));
    expect(onSubmit).not.toHaveBeenCalled();
    await user.clear(rent);
    await user.type(rent, "9");
    await user.click(screen.getByRole("button", { name: "Send your answer" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ rent: 9 }));
  });

  test("what the owner left half done is neither checked nor sent", async () => {
    const values = { name: "Site 4", rent: 11 }; // over the limit
    const { onSubmit, user } = renderForm({ schema, values, partial: {}, submitLabel: "Send your answer" });
    await user.type(screen.getByLabelText("Name"), "B");
    await user.click(screen.getByRole("button", { name: "Send your answer" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ name: "Site 4B" }));
  });

  test("what they saved before is still theirs", async () => {
    const values = { name: "Site 4", rent: 9 };
    const { onSubmit, user } = renderForm({ schema, values, partial: { mine: ["rent"] }, submitLabel: "Send your answer" });
    await user.click(screen.getByRole("button", { name: "Send your answer" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ rent: 9 }));
  });

  test("asked for one field, the others are read-only", () => {
    renderForm({ schema, partial: { only: ["rent"] } });
    expect(screen.getByLabelText("Name").hasAttribute("readonly")).toBe(true);
    expect(screen.getByLabelText("Rent").hasAttribute("readonly")).toBe(false);
  });

  test("an approval step's decision isn't theirs", () => {
    renderForm({ schema: APPR as FormSchema, partial: {}, submitLabel: "Send your answer" });
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Send your answer"]);
  });
});

describe("unique fields (issue 481)", () => {
  const schema: FormSchema = {
    type: "object",
    properties: {
      name: { type: "string", title: "Site name", "x-zm-type": "text" },
      ca_code: { type: "string", title: "CA code", "x-zm-type": "text" },
      city: { type: "string", title: "City", "x-zm-type": "text" },
    },
    "x-zm-unique": ["ca_code", "city"],
    "x-zm-layout": [{ key: "s", title: "Site", rows: [[{ field: "name" }], [{ field: "ca_code" }], [{ field: "city" }]] }],
  };
  const taken = { fields: ["ca_code"], message: "CA code is already used by MX-0001", refused: true };

  test("leaving a unique field asks, and says on it which case has the value; a free one clears it", async () => {
    const checkUnique = vi.fn(async (v: Record<string, unknown>) => (v.ca_code === "ca 101" ? [taken] : []));
    const { user } = renderForm({ schema, checkUnique });
    await user.type(screen.getByLabelText("Site name"), "Koramangala");
    await user.tab();
    expect(checkUnique).not.toHaveBeenCalled(); // not a unique field, and none is filled
    await user.type(screen.getByLabelText("CA code"), "ca 101");
    expect(checkUnique).not.toHaveBeenCalled(); // not while typing
    await user.tab();
    expect(await screen.findByText(taken.message)).toBeDefined();
    expect(checkUnique).toHaveBeenCalledWith({ ca_code: "ca 101" });
    expect(screen.getByLabelText("CA code").getAttribute("aria-invalid")).toBe("true");
    await expectNoAxeViolations();
    await user.clear(screen.getByLabelText("CA code"));
    await user.type(screen.getByLabelText("CA code"), "CA-102");
    await user.tab();
    await waitFor(() => expect(checkUnique).toHaveBeenLastCalledWith({ ca_code: "CA-102" }));
    expect(screen.queryByText(taken.message)).toBeNull();
  });

  test("a rule that only warns says so and doesn't mark the field wrong", async () => {
    const { user, onSubmit } = renderForm({ schema, checkUnique: async () => [{ ...taken, refused: false }] });
    await user.type(screen.getByLabelText("CA code"), "ca 101");
    await user.tab();
    expect((await screen.findByRole("status")).textContent).toBe(`${taken.message}. You can go on: an approver will have to accept it.`);
    expect(screen.getByLabelText("CA code").getAttribute("aria-invalid")).not.toBe("true");
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ ca_code: "ca 101" }));
  });

  test("an answer for a value since changed, and a check that fails, say nothing", async () => {
    let answer: (found: (typeof taken)[]) => void = () => undefined;
    const checkUnique = vi.fn().mockImplementationOnce(() => new Promise((r) => (answer = r))).mockRejectedValue(new Error("down"));
    const { user } = renderForm({ schema, checkUnique });
    await user.type(screen.getByLabelText("CA code"), "ca 101");
    await user.tab();
    await user.type(screen.getByLabelText("CA code"), "2");
    await act(async () => answer([taken]));
    expect(screen.queryByText(taken.message)).toBeNull();
    await user.tab();
    await waitFor(() => expect(checkUnique).toHaveBeenLastCalledWith({ ca_code: "ca 1012" }));
    expect(screen.queryByText(taken.message)).toBeNull();
  });
});

describe("a slot for many files (issue 733)", () => {
  const slot = (rule: Record<string, unknown>) =>
    ({
      type: "object",
      properties: { photos: { title: "Site photos", type: rule.max_files === 1 ? "object" : "array", "x-zm-type": "document", "x-zm-document": { accept: ["jpg"], max_mb: 5, ...rule } } },
      "x-zm-layout": [{ key: "s", title: "S", rows: [[{ field: "photos" }]] }],
    }) as unknown as FormSchema;
  const jpg = (name: string, mb = 1) => Object.defineProperty(new File(["x"], name, { type: "image/jpeg" }), "size", { value: mb * 1024 * 1024 });
  const stored = (name: string) => ({ key: `c/${name}`, sha256: "0".repeat(64), name });

  /** Storage's side of each PUT, by file name; the test says when one goes through or fails. */
  let puts: Map<string, { progress: (fraction: number) => void; answer: (status: number) => void }>;
  beforeEach(() => {
    puts = new Map();
    class Xhr {
      upload: { onprogress?: (e: object) => void } = {};
      onload: (() => void) | null = null;
      status = 0;
      open() {}
      setRequestHeader() {}
      send(file: File) {
        puts.set(file.name, {
          progress: (fraction) => act(() => this.upload.onprogress?.({ lengthComputable: true, loaded: fraction, total: 1 })),
          answer: (status) => {
            this.status = status;
            act(() => this.onload?.());
          },
        });
      }
    }
    vi.stubGlobal("XMLHttpRequest", Xhr);
  });
  const files = () => ({
    upload: vi.fn(async (_: string, file: File) => ({ file_id: file.name, upload_url: "http://storage.test/put" })),
    confirm: vi.fn(async (id: string) => stored(id)),
    url: vi.fn(),
  });
  const input = (c: HTMLElement) => c.querySelector("input[type=file]") as HTMLInputElement;
  const drop = (c: HTMLElement, dropped: File[]) => fireEvent.drop(c.querySelector("[data-zm-drop]") as HTMLElement, { dataTransfer: { files: dropped } });
  const choose = () => screen.getByRole("button", { name: "Choose files" });
  const going = () => screen.queryAllByRole("progressbar").map((b) => b.getAttribute("aria-label"));
  const answerAll = async (names: string[]) => {
    for (const n of names) {
      await waitFor(() => expect(puts.has(n)).toBe(true));
      puts.get(n)?.answer(200);
    }
  };

  test("ten photos picked, one too large: nine go in, three at a time, and the tenth says why", async () => {
    const api = files();
    const { container, onSubmit, user } = renderForm({ schema: slot({ max_files: 20 }), files: api });
    expect(input(container).multiple).toBe(true);
    const names = Array.from({ length: 10 }, (_, i) => `p${i}.jpg`);
    await user.upload(input(container), names.map((n, i) => jpg(n, i === 4 ? 6 : 1)));
    expect((await screen.findByRole("alert")).textContent).toBe("p4.jpg: The file is larger than 5 MB");
    await waitFor(() => expect(puts.size).toBe(3));
    expect(api.upload).toHaveBeenCalledTimes(3);
    expect(going()).toHaveLength(9); // each with its own bar, those still waiting too
    puts.get("p1.jpg")?.progress(0.5);
    expect(screen.getByRole("progressbar", { name: "Uploading p1.jpg" }).getAttribute("aria-valuenow")).toBe("50");
    expect(screen.getByRole("progressbar", { name: "Uploading p0.jpg" }).getAttribute("aria-valuenow")).toBe("0");
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Submit" }).disabled).toBe(true);

    const nine = names.filter((n) => n !== "p4.jpg");
    await answerAll(nine);
    expect(await screen.findByText("9 added: at most 20")).toBeDefined();
    expect(going()).toEqual([]);
    expect(screen.getByRole("alert").textContent).toContain("p4.jpg"); // it still says why
    await user.click(screen.getByRole("button", { name: "Submit" }));
    const sent = vi.mocked(onSubmit).mock.calls[0]?.[0].photos as { name: string }[];
    expect(sent.map((f) => f.name).sort()).toEqual(nine);
  });

  test("three dropped that finish at the same moment, last first, are all kept", async () => {
    const { container } = renderForm({ schema: slot({ min_files: 2 }), files: files(), values: { photos: [stored("old.jpg")] } });
    drop(container, [jpg("a.jpg"), jpg("b.jpg"), jpg("c.jpg")]);
    await waitFor(() => expect(puts.size).toBe(3));
    await act(async () => ["c.jpg", "a.jpg", "b.jpg"].forEach((n) => puts.get(n)?.answer(200)));
    expect(await screen.findByText("4 added: at least 2")).toBeDefined();
    for (const n of ["old.jpg", "a.jpg", "b.jpg", "c.jpg"]) expect(screen.getByRole("button", { name: `Remove ${n}` })).toBeDefined();
  });

  test("over max_files the first ones are taken, counting those still on their way, and a line says which weren't", async () => {
    const api = files();
    const { container } = renderForm({ schema: slot({ max_files: 4 }), files: api, values: { photos: [stored("old.jpg")] } });
    drop(container, [jpg("a.jpg"), jpg("b.jpg")]);
    await waitFor(() => expect(puts.size).toBe(2));
    drop(container, [jpg("c.jpg"), jpg("d.jpg"), jpg("e.jpg")]); // room for one: two are still uploading
    expect((await screen.findByRole("alert")).textContent).toBe("At most 4 files. Not added: d.jpg, e.jpg");
    await answerAll(["a.jpg", "b.jpg", "c.jpg"]);
    expect(await screen.findByText("4 added: at most 4")).toBeDefined();
    expect(api.upload).toHaveBeenCalledTimes(3);
    expect(screen.getByRole("alert").textContent).toContain("d.jpg, e.jpg"); // the full slot keeps the line
    expect(choose().getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Remove old.jpg" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull()); // there is room again
  });

  test("one that fails says so by name, and gives its place back", async () => {
    const { container } = renderForm({ schema: slot({ max_files: 2 }), files: files() });
    drop(container, [jpg("a.jpg"), jpg("b.jpg")]);
    await waitFor(() => expect(puts.size).toBe(2));
    expect(choose().getAttribute("aria-disabled")).toBe("true"); // both places are taken
    puts.get("a.jpg")?.answer(500);
    puts.get("b.jpg")?.answer(200);
    expect(await screen.findByText("1 added: at most 2")).toBeDefined();
    expect(screen.getByRole("alert").textContent).toBe("a.jpg: The upload didn't go through; try again");
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Submit" }).disabled).toBe(false);
    drop(container, [jpg("a2.jpg")]);
    await answerAll(["a2.jpg"]);
    expect(await screen.findByText("2 added: at most 2")).toBeDefined();
  });

  test("a pick that fills the slot keeps the keyboard focus on its button, and the end is announced", async () => {
    const { container, user } = renderForm({ schema: slot({ max_files: 2 }), files: files() });
    choose().focus();
    await user.upload(input(container), [jpg("a.jpg"), jpg("b.jpg")]);
    choose().focus();
    expect(document.activeElement).toBe(choose()); // still there and focusable, though it opens nothing
    await answerAll(["a.jpg", "b.jpg"]);
    expect(await screen.findByText("2 added: at most 2")).toBeDefined();
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("2 files uploaded"));
    expect(document.activeElement).toBe(choose());
  });

  test("a slot that opens full offers no upload", () => {
    renderForm({ schema: slot({ max_files: 1, min_files: 1 }), files: files(), values: {} });
    expect(screen.queryByRole("button", { name: "Choose files" })).toBeNull();
    renderForm({ schema: slot({ max_files: 2 }), files: files(), values: { photos: [stored("a.jpg"), stored("b.jpg")] } });
    expect(screen.queryByRole("button", { name: "Choose files" })).toBeNull();
  });

  test("leaving the form starts none of the files still waiting", async () => {
    const api = files();
    const { container, unmount } = renderForm({ schema: slot({}), files: api });
    drop(container, Array.from({ length: 9 }, (_, i) => jpg(`p${i}.jpg`)));
    await waitFor(() => expect(puts.size).toBe(3));
    unmount();
    await answerAll(["p0.jpg", "p1.jpg", "p2.jpg"]);
    await waitFor(() => expect(api.confirm).toHaveBeenCalledTimes(3));
    await act(async () => new Promise((done) => setTimeout(done, 20)));
    expect(api.upload).toHaveBeenCalledTimes(3);
  });

  test("a slot a rule hides while files wait lets the form be submitted", async () => {
    const schema = slot({});
    Object.assign(schema.properties, { more: { title: "More", type: "string", "x-zm-type": "text" } });
    Object.assign(schema.properties.photos as object, { "x-zm-visible-if": { field: "more", op: "eq", value: "y" } });
    schema["x-zm-layout"]?.[0]?.rows.unshift([{ field: "more" }]);
    const { container, user } = renderForm({ schema, files: files(), values: { more: "y" } });
    drop(container, Array.from({ length: 5 }, (_, i) => jpg(`p${i}.jpg`)));
    await waitFor(() => expect(puts.size).toBe(3));
    await user.type(screen.getByLabelText("More"), "es");
    await waitFor(() => expect(container.querySelector("[data-zm-slot]")).toBeNull());
    await answerAll(["p0.jpg", "p1.jpg", "p2.jpg"]);
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "Submit" }).disabled).toBe(false));
  });

  test("a slot for one that gets several takes none and says so", async () => {
    const api = files();
    const { container } = renderForm({ schema: slot({ max_files: 1 }), files: api });
    expect(input(container).multiple).toBe(false);
    drop(container, [jpg("a.jpg"), jpg("b.jpg"), jpg("c.jpg")]);
    expect((await screen.findByRole("alert")).textContent).toBe("Only one file goes here");
    expect(api.upload).not.toHaveBeenCalled();
  });

  test.each(["light", "dark"] as const)("axe passes with uploads on their way and refused (%s)", async (scheme) => {
    const { container } = renderForm({ schema: slot({ max_files: 3 }), files: files(), values: { photos: [stored("old.jpg")] } }, scheme);
    drop(container, [jpg("a.jpg"), jpg("big.jpg", 9), jpg("b.jpg"), jpg("c.jpg")]);
    await waitFor(() => expect(puts.size).toBe(2));
    await expectNoAxeViolations(container);
  });
});
