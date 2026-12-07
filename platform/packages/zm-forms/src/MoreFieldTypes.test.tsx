// S3-55: the six types the app draws now (multi_select, date_range, percent, rating, address, info) and `help`, on the
// compiler's own output (packages/schema/tests/fixtures/site_types.schema.json, kept fresh by test_golden.py).
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { describe, expect, test, vi } from "vitest";
import siteTypes from "../../schema/tests/fixtures/site_types.schema.json";
import type { FormSchema } from "./validate";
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
  test("from and to keep YYYY-MM-DD, store as {from, to}, and show the length", async () => {
    const { user, onSubmit } = renderForm({ values: BASE });
    const range = group(/Lease lock-in/);
    await user.type(within(range).getByLabelText("From"), "2027-04-01");
    await user.type(within(range).getByLabelText("To"), "2030-03-31");
    expect(screen.getByText("3 yrs")).toBeTruthy();
    await submit(user);
    expect(onSubmit).toHaveBeenCalledWith({ ...BASE, lease_lock_in: { from: "2027-04-01", to: "2030-03-31" } });
  });

  test("an end before the start stops at the field", async () => {
    const { user, onSubmit } = renderForm({ values: { ...BASE, lease_lock_in: { from: "2030-03-31", to: "2027-04-01" } } });
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText("The end is before the start")).toBeTruthy();
  });

  test("a start with no end asks for the end", async () => {
    const { user, onSubmit } = renderForm({ values: { ...BASE, lease_lock_in: { from: "2027-04-01" } } });
    await submit(user);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(within(group(/Lease lock-in/)).getByLabelText("To").getAttribute("aria-invalid")).toBe("true");
  });

  test("read-only shows the dates and can't change them", () => {
    renderForm({ readOnly: true, values: { ...BASE, lease_lock_in: { from: "2027-04-01", to: "2030-03-31" } } });
    const from = within(group(/Lease lock-in/)).getByLabelText("From") as HTMLInputElement;
    expect([from.value, from.readOnly]).toEqual(["2027-04-01", true]);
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

  test("a field's help shows under its input", async () => {
    renderForm({ values: BASE });
    const input = screen.getByLabelText(/Site name/);
    const help = await screen.findByText("lease", { selector: "strong" });
    expect(input.compareDocumentPosition(help) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  test("a link in help is a link; anything else stays text", async () => {
    const schema: FormSchema = {
      type: "object",
      properties: { a: { type: "string", title: "A", "x-zm-type": "text", description: "See [the guide](https://example.com/guide) or [this](javascript:alert(1))." } },
    };
    renderWithZm(<ZmForm schema={schema} layout={[{ key: "s", title: "S", rows: [[{ field: "a" }]] }]} onSubmit={vi.fn()} />);
    expect((await screen.findByRole("link", { name: "the guide" })).getAttribute("href")).toBe("https://example.com/guide");
    expect(screen.queryByRole("link", { name: "this" })).toBeNull();
  });
});

test.each(["light", "dark"] as const)("the six types have no axe violations, with errors shown (%s)", async (scheme) => {
  const { container, user } = renderForm({ values: { ...BASE, facilities: [], lease_lock_in: { from: "2030-01-01", to: "2027-01-01" } } }, scheme);
  await submit(user);
  await expectNoAxeViolations(container);
});
