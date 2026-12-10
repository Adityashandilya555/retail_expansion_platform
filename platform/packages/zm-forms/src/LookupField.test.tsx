// S3-56: a lookup searches the server and sends `{id}`; a select whose options come from a list offers the list's rows.
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { describe, expect, test, vi } from "vitest";
import type { LoadPicks, Picks } from "./LookupField";
import { fillTargets, formErrors, type FormSchema } from "./validate";
import { ZmForm, type ZmFormProps } from "./ZmForm";

const pick = { type: "object", properties: { source: { type: "string" }, id: { type: "string", minLength: 1 }, label: { type: "string" } }, required: ["id"], additionalProperties: false };
const SCHEMA: FormSchema = {
  type: "object",
  properties: {
    vendor: { ...pick, title: "Vendor", "x-zm-type": "lookup", "x-zm-lookup": { source: "flow:vendor", show: ["vendor_name", "city"], fills: ["gstin"] } },
    city: { type: "string", title: "City", "x-zm-type": "select", "x-zm-options-from": { list: "cities", label: "name" } },
    towns: { type: "array", items: { type: "string" }, title: "Towns", "x-zm-type": "multi_select", "x-zm-options-from": { list: "cities", label: "name" } },
  },
  required: ["vendor"],
  additionalProperties: false,
};
const LAYOUT = [{ key: "s", title: "Vendor", rows: [[{ field: "vendor" }], [{ field: "city" }], [{ field: "towns" }]] }];

const VENDORS: Picks = {
  items: [
    { id: "VN-0012", label: "Acme Interiors", columns: { vendor_name: "Acme Interiors", city: "Pune" } },
    { id: "VN-0013", label: "Bolt Electricals", columns: { vendor_name: "Bolt Electricals", city: null } },
  ],
  next_cursor: null,
};
const CITIES: Picks = { items: [{ id: "Mysuru", label: "Mysuru", columns: { name: "Mysuru" } }], next_cursor: null };

function renderForm(props: Partial<ZmFormProps> = {}) {
  const loadPicks = vi.fn<LoadPicks>(async (field, q) => (field === "vendor" ? { ...VENDORS, items: VENDORS.items.filter((p) => p.label.toLowerCase().includes(q.toLowerCase())) } : CITIES));
  const onSubmit = vi.fn<ZmFormProps["onSubmit"]>(async () => undefined);
  const view = renderWithZm(<ZmForm schema={SCHEMA} layout={LAYOUT} loadPicks={loadPicks} onSubmit={onSubmit} {...props} />);
  return { ...view, onSubmit, loadPicks, user: userEvent.setup() };
}

describe("lookup", () => {
  test("searches the server as you type, shows the other columns, and sends the pick's id", async () => {
    const { user, onSubmit, loadPicks } = renderForm();
    const input = screen.getByLabelText(/Vendor/, { selector: "input" });
    await user.click(input);
    expect(await screen.findByRole("option", { name: /Acme Interiors/ })).toBeTruthy();
    expect(screen.getByText("Pune")).toBeTruthy(); // the second show column under the label
    await user.type(input, "bolt");
    await vi.waitFor(() => expect(loadPicks).toHaveBeenCalledWith("vendor", "bolt"));
    await user.click(await screen.findByRole("option", { name: /Bolt Electricals/ }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect((screen.getByLabelText(/Vendor/, { selector: "input" }) as HTMLInputElement).value).toBe("Bolt Electricals");
    await vi.waitFor(() => expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ vendor: { id: "VN-0013", label: "Bolt Electricals" } })));
  });

  test("a required lookup with no pick stops at the field", async () => {
    const { user, onSubmit } = renderForm();
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(onSubmit).not.toHaveBeenCalled();
  });

  test("the pick a case holds shows by its label, read-only, with no search", () => {
    const { loadPicks } = renderForm({ readOnly: true, values: { vendor: { source: "flow:vendor", id: "VN-0001", label: "Old Vendor" } } });
    expect(screen.getByDisplayValue("Old Vendor")).toBeTruthy();
    expect(loadPicks).not.toHaveBeenCalled();
  });

  test("says when the search fails, and when it can't search here", async () => {
    const failing: LoadPicks = async () => {
      throw new Error("down");
    };
    const { user } = renderForm({ loadPicks: failing });
    await user.click(screen.getByLabelText(/Vendor/, { selector: "input" }));
    expect(await screen.findByText("Couldn't search. Try again.")).toBeTruthy();
  });

  test("without a loader it says it can't search here", () => {
    renderForm({ loadPicks: undefined });
    expect(screen.getByText("Can't search here")).toBeTruthy();
  });
});

describe("fill targets (S3-56 review)", () => {
  // `gstin` is required and filled from the vendor pick: the server fills it, so the browser neither edits nor asks for it
  const FILLED: FormSchema = { ...SCHEMA, properties: { ...SCHEMA.properties, gstin: { type: "string", minLength: 1, title: "GSTIN", "x-zm-type": "text" } }, required: ["vendor", "gstin"] };
  const FILLED_LAYOUT = [{ key: "s", title: "Vendor", rows: [[{ field: "vendor" }], [{ field: "gstin" }]] }];

  test("are the lookup's fills that the form has, and aren't Required in the browser", () => {
    expect([...fillTargets(FILLED)]).toEqual(["gstin"]);
    expect(fillTargets(SCHEMA).size).toBe(0); // a fill to a field the form doesn't have
    expect(formErrors(FILLED, { vendor: { id: "VN-0012" } })).toEqual([]);
    expect(formErrors(FILLED, { vendor: { id: "VN-0012" }, gstin: 5 }).map((e) => e.path)).toEqual(["/gstin"]); // only Required is the server's
  });

  test("render read-only, without the asterisk, and don't block the submit", async () => {
    const { user, onSubmit } = renderForm({ schema: FILLED, layout: FILLED_LAYOUT, values: { vendor: { id: "VN-0012", label: "Acme Interiors" } } });
    const gstin = screen.getByLabelText("GSTIN") as HTMLInputElement;
    expect(gstin.readOnly).toBe(true);
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await vi.waitFor(() => expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ vendor: { id: "VN-0012", label: "Acme Interiors" } })));
  });
});

describe("options from a list", () => {
  test("a select and a multi-select offer the list's rows and send their text", async () => {
    const { user, onSubmit } = renderForm({ values: { vendor: { id: "VN-0012", label: "Acme Interiors" } } });
    await user.click(screen.getByLabelText(/^City/, { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: "Mysuru" }));
    await user.click(screen.getByLabelText(/Towns/, { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: "Mysuru" }));
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await vi.waitFor(() => expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ city: "Mysuru", towns: ["Mysuru"] })));
  });

  test("a value whose row is no longer offered still shows", () => {
    renderForm({ values: { vendor: { id: "VN-0012" }, city: "Old Town" } });
    expect(screen.getAllByDisplayValue("Old Town").length).toBeGreaterThan(0);
  });

  test("passes axe", async () => {
    const { container } = renderForm();
    await expectNoAxeViolations(container);
  });
});
