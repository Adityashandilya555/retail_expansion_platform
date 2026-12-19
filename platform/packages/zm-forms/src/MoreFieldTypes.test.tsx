// S3-55: the six types the app draws now (multi_select, date_range, percent, rating, address, info) and `help`, on the
// compiler's own output (packages/schema/tests/fixtures/site_types.schema.json, kept fresh by test_golden.py).
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { describe, expect, test, vi } from "vitest";
import siteTypes from "../../schema/tests/fixtures/site_types.schema.json";
import type { FormSchema } from "./validate";
import { pickDate } from "./test/pickDate";
import { ZmForm, type ZmFormProps } from "./ZmForm";

const SITE = siteTypes as FormSchema;

function renderForm(props: Partial<ZmFormProps> = {}, scheme?: "light" | "dark") {
  const onSubmit = props.onSubmit ?? vi.fn<ZmFormProps["onSubmit"]>(async () => undefined);
  const view = renderWithZm(<ZmForm schema={SITE} layout={SITE["x-zm-layout"] ?? []} {...props} onSubmit={onSubmit} />, { scheme });
  return { ...view, onSubmit, user: userEvent.setup() };
}

const BASE = { site_name: "Andheri West", facilities: ["parking"] };
const group = (name: RegExp) => screen.getByRole("group", { name });
const submit = (user: ReturnType<typeof userEvent.setup>) => user.click(screen.getByRole("button", { name: "Submit" }));

describe("multi_select", () => {
  test("a searchable, clearable MultiSelect of the options; submits their ids", async () => {
    const { user, onSubmit } = renderForm({ values: { site_name: "Andheri West" } });
    const input = screen.getByLabelText(/Facilities/, { selector: "input" });
    await user.click(input);
    await user.click(await screen.findByRole("option", { name: "Parking" }));
    await user.type(input, "sign");
    expect(screen.queryByRole("option", { name: "Loading bay" })).toBeNull(); // searchable
    await user.click(await screen.findByRole("option", { name: "Signage" }));
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({ site_name: "Andheri West", facilities: ["parking", "signage"] });
  });

  test("a required one with no choice stops at the field", async () => {
    const { user, onSubmit } = renderForm({ values: { site_name: "Andheri West", facilities: [] } });
    expect(screen.getByText(/Facilities/, { selector: "label" }).textContent).toContain("*");
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(within(screen.getByText(/Facilities/, { selector: "label" }).closest(".mantine-InputWrapper-root") as HTMLElement).getByText("Required")).toBeTruthy();
  });

  test("read-only: the chosen labels, nothing to change", () => {
    renderForm({ readOnly: true, values: { ...BASE, facilities: ["parking", "loading_bay"] } });
    const input = screen.getByLabelText(/Facilities/, { selector: "input" }) as HTMLInputElement;
    expect(input.readOnly).toBe(true);
    const root = input.closest(".mantine-InputWrapper-root") as HTMLElement;
    expect(within(root).getByText("Parking")).toBeTruthy();
    expect(within(root).getByText("Loading bay")).toBeTruthy();
  });
});

describe("date_range", () => {
  test("one range picker; stores {from, to} as YYYY-MM-DD and shows the length", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    const picker = screen.getByLabelText(/^Lease lock-in/);
    expect(picker.tagName).toBe("BUTTON"); // @mantine/dates' DatePickerInput
    await user.click(picker);
    await pickDate(user, "2027-04-01");
    await pickDate(user, "2030-03-31");
    expect(picker.textContent).toBe("1 Apr 2027 – 31 Mar 2030");
    expect(screen.getByText("3 yrs")).toBeTruthy();
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({ ...BASE, lease_lock_in: { from: "2027-04-01", to: "2030-03-31" } });
  }, 20_000);

  test("an end before the start stops at the field", async () => {
    const { user, onSubmit } = renderForm({ values: { ...BASE, lease_lock_in: { from: "2030-03-31", to: "2027-04-01" } } });
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("The end is before the start")).toBeTruthy();
  });

  test("a start with no end stops at the field", async () => {
    const { user, onSubmit } = renderForm({ values: { ...BASE, lease_lock_in: { from: "2027-04-01" } } });
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/^Lease lock-in/).getAttribute("aria-invalid")).toBe("true");
  });

  test("read-only shows the dates and can't change them", async () => {
    const { user } = renderForm({ readOnly: true, values: { ...BASE, lease_lock_in: { from: "2027-04-01", to: "2030-03-31" } } });
    const picker = screen.getByLabelText(/^Lease lock-in/);
    expect(picker.textContent).toBe("1 Apr 2027 – 31 Mar 2030");
    await user.click(picker);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("percent", () => {
  test("a NumberInput with a % suffix; stored as the number shown", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    await user.type(screen.getByLabelText(/Rent escalation/), "12.5");
    expect((screen.getByLabelText(/Rent escalation/) as HTMLInputElement).value).toBe("12.5 %");
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({ ...BASE, rent_escalation: 12.5 });
  });

  test("0 to 100 with no validate; its validate's bounds otherwise", async () => {
    const { user, onSubmit } = renderForm({ values: { ...BASE, rent_escalation: 120, fit_out_share: 5 } });
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("At most 100")).toBeTruthy();
    expect(screen.getByText("At least 10")).toBeTruthy();
  });

  test("read-only", () => {
    renderForm({ readOnly: true, values: { ...BASE, rent_escalation: 5 } });
    const input = screen.getByLabelText(/Rent escalation/) as HTMLInputElement;
    expect([input.value, input.readOnly]).toEqual(["5 %", true]);
  });
});

describe("rating", () => {
  test("one to five stars; an optional one can be cleared", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    const stars = group(/Footfall potential/);
    // Mantine sets a star by its label's click or Enter on its radio
    within(stars).getByLabelText("4 of 5").focus();
    await user.keyboard("{Enter}");
    await submit(user);
    expect(onSubmit).toHaveBeenLastCalledWith({ ...BASE, footfall: 4 });
    await user.click(within(stars).getByRole("button", { name: "Clear" }));
    await submit(user);
    expect(onSubmit).toHaveBeenLastCalledWith(BASE);
  });

  test("read-only: the stars and their number in words, nothing to change", () => {
    renderForm({ readOnly: true, values: { ...BASE, footfall: 3 } });
    const stars = group(/Footfall potential/);
    expect(within(stars).queryByRole("button", { name: "Clear" })).toBeNull();
    expect(within(stars).queryByRole("radio")).toBeNull(); // nothing to change
    expect(stars.textContent).toContain("3 of 5");
  });
});

describe("address", () => {
  test("its parts make the one-line text; the state is a select of India's states", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    const address = group(/Site address/);
    await user.type(within(address).getByLabelText("Line 1"), "12 SV Road");
    await user.type(within(address).getByLabelText("City"), "Mumbai");
    await user.click(within(address).getByLabelText("State", { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: "Maharashtra" }));
    await user.type(within(address).getByLabelText("PIN code"), "4000a58");
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({
      ...BASE,
      site_address: { line1: "12 SV Road", city: "Mumbai", state: "Maharashtra", pin: "400058", text: "12 SV Road, Mumbai, Maharashtra 400058" },
    });
  });

  test("a PIN that starts with 0 stops at the field", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    await user.type(within(group(/Site address/)).getByLabelText("Line 1"), "12 SV Road");
    await user.type(within(group(/Site address/)).getByLabelText("PIN code"), "012345");
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("Enter a 6-digit PIN code")).toBeTruthy();
  });

  test("an address stored as {text} before its parts still shows, and submits unchanged", async () => {
    const old = { text: "12th Main, Indiranagar", lat: 12.97, lng: 77.64 };
    const { user, onSubmit } = renderForm({ values: { ...BASE, site_address: old } });
    expect((within(group(/Site address/)).getByLabelText("Line 1") as HTMLInputElement).value).toBe("12th Main, Indiranagar");
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({ ...BASE, site_address: old });
  });

  test("on a form compiled before its parts, one line of text that keeps lat/lng", async () => {
    // a running case keeps its release's forms: `{text, lat, lng}` and nothing else (review of S3-55)
    const old = { type: "object", title: "Shop address", "x-zm-type": "address", additionalProperties: false, required: ["text"], properties: { text: { type: "string" }, lat: { type: "number" }, lng: { type: "number" } } };
    const schema: FormSchema = { type: "object", additionalProperties: false, properties: { where: old } };
    const onSubmit = vi.fn<ZmFormProps["onSubmit"]>(async () => undefined);
    renderWithZm(<ZmForm schema={schema} layout={[{ key: "s", title: "Site", rows: [[{ field: "where" }]] }]} values={{ where: { text: "12th Main", lat: 12.97, lng: 77.64 } }} onSubmit={onSubmit} />);
    const user = userEvent.setup();
    const input = (await screen.findByLabelText("Shop address")) as HTMLInputElement;
    expect(screen.queryByLabelText("PIN code")).toBeNull();
    await user.clear(input);
    await user.type(input, "14th Main, Indiranagar");
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({ where: { lat: 12.97, lng: 77.64, text: "14th Main, Indiranagar" } });
  });

  test("another country's parts come from its compiled form: Emirate from a list, a P.O. Box as typed", async () => {
    // packages/compiler field_schema("where", address, "AE"): the names and lists are the client's country's
    const where = {
      type: "object",
      title: "Shop address",
      "x-zm-type": "address",
      additionalProperties: false,
      required: ["text"],
      properties: {
        text: { type: "string" },
        line1: { type: "string" },
        line2: { type: "string" },
        city: { type: "string" },
        state: { type: "string", title: "Emirate", enum: ["Abu Dhabi", "Dubai", "Sharjah"] },
        pin: { type: "string", title: "P.O. Box" },
      },
    };
    const schema: FormSchema = { type: "object", additionalProperties: false, properties: { where } };
    const onSubmit = vi.fn<ZmFormProps["onSubmit"]>(async () => undefined);
    renderWithZm(<ZmForm schema={schema} layout={[{ key: "s", title: "Shop", rows: [[{ field: "where" }]] }]} values={{}} onSubmit={onSubmit} />);
    const user = userEvent.setup();
    const address = group(/Shop address/);
    expect(within(address).queryByLabelText("PIN code")).toBeNull();
    await user.type(within(address).getByLabelText("Line 1"), "Shop 4, Al Wasl Road");
    await user.click(within(address).getByLabelText("Emirate", { selector: "input" }));
    await user.click(await screen.findByRole("option", { name: "Dubai" }));
    await user.type(within(address).getByLabelText("P.O. Box"), "PO-123");
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({
      where: { line1: "Shop 4, Al Wasl Road", state: "Dubai", pin: "PO-123", text: "Shop 4, Al Wasl Road, Dubai PO-123" },
    });
  });

  test("read-only", () => {
    renderForm({ readOnly: true, values: { ...BASE, site_address: { text: "x", line1: "12 SV Road", pin: "400058" } } });
    const pin = within(group(/Site address/)).getByLabelText("PIN code") as HTMLInputElement;
    expect([pin.value, pin.readOnly]).toEqual(["400058", true]);
  });
});

describe("info and help", () => {
  test("an info field shows its text, formatted, and stores no value", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    const note = screen.getByRole("note", { name: "Landlord's NOC" });
    expect(within(note).getByText("on letterhead").tagName).toBe("STRONG");
    expect(within(note).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["Signed", "Dated"]);
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith(BASE);
  });

  test("a field's help shows under its input, which it describes", () => {
    renderForm({ values: BASE });
    const input = screen.getByLabelText(/Site name/);
    const help = screen.getByText("lease", { selector: "strong" });
    expect(input.compareDocumentPosition(help) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // announced with the input (review of S3-55): its aria-describedby names the help
    const described = (input.getAttribute("aria-describedby") ?? "").split(" ").map((id) => document.getElementById(id));
    expect(described.some((el) => el?.contains(help))).toBe(true);
  });

  test("an info field's own visible_if hides it until it holds", async () => {
    const { user } = renderForm({ values: BASE });
    expect(screen.queryByRole("note", { name: "High escalation" })).toBeNull();
    await user.type(screen.getByLabelText(/Rent escalation/), "12");
    expect(screen.getByRole("note", { name: "High escalation" })).toBeTruthy();
  });

  test("a section's visible_if hides its info field, and the section with it", async () => {
    const { user } = renderForm({ values: BASE });
    expect(screen.queryByRole("note", { name: "Landlord meeting" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Landlord" })).toBeNull(); // no legend over nothing
    within(group(/Footfall potential/)).getByLabelText("4 of 5").focus();
    await user.keyboard("{Enter}");
    expect(within(screen.getByRole("group", { name: "Landlord" })).getByRole("note", { name: "Landlord meeting" })).toBeTruthy();
  });

  test("a link in help is a link; anything else stays text", () => {
    const schema: FormSchema = {
      type: "object",
      properties: { a: { type: "string", title: "A", "x-zm-type": "text", description: "See [the guide](https://example.com/guide) or [this](javascript:alert(1))." } },
    };
    renderWithZm(<ZmForm schema={schema} layout={[{ key: "s", title: "S", rows: [[{ field: "a" }]] }]} onSubmit={vi.fn()} />);
    expect(screen.getByRole("link", { name: "the guide" }).getAttribute("href")).toBe("https://example.com/guide");
    expect(screen.queryByRole("link", { name: "this" })).toBeNull();
  });
});

test.each(["light", "dark"] as const)("the six types have no axe violations, with errors shown (%s)", async (scheme) => {
  const { container, user } = renderForm({ values: { ...BASE, facilities: [], lease_lock_in: { from: "2030-01-01", to: "2027-01-01" } } }, scheme);
  await submit(user);
  await expectNoAxeViolations(container);
});
