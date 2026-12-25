import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { expect, test, vi } from "vitest";
import type { FormSchema } from "./validate";
import { ZmForm, type ZmFormProps } from "./ZmForm";

// S2-12: checklist, line items and computed fields in a compiled form.
const FORM: FormSchema = {
  type: "object",
  required: ["readiness"],
  properties: {
    readiness: {
      type: "object",
      title: "Site readiness",
      "x-zm-type": "checklist",
      "x-zm-options": [
        { id: "power", label: "Power connected" },
        { id: "water", label: "Water connected" },
      ],
      properties: { power: { enum: ["yes", "no", "na"] }, water: { enum: ["yes", "no", "na"] } },
      additionalProperties: false,
    },
    capex: {
      type: "array",
      title: "Capex",
      "x-zm-type": "line_items",
      "x-zm-template-rows": ["Civil", "MEP"],
      items: {
        type: "object",
        properties: { label: { type: "string" }, amount: { type: "number" } },
        required: ["label", "amount"],
        additionalProperties: false,
      },
    },
    gst_rate: { type: "number", title: "GST %", "x-zm-type": "number" },
    capex_total: { type: "number", readOnly: true, title: "Capex with GST", "x-zm-type": "computed", "x-zm-formula": "sum(capex) * (1 + gst_rate / 100)" },
    // reads another computed field: worked out after it
    capex_two_years: { type: "number", readOnly: true, title: "Two years", "x-zm-type": "computed", "x-zm-formula": "capex_total * 2" },
  },
};
const LAYOUT = [
  { key: "s", title: "Fit-out", rows: [[{ field: "readiness" }], [{ field: "capex" }], [{ field: "gst_rate" }], [{ field: "capex_total" }], [{ field: "capex_two_years" }]] },
];

function render(props: Partial<ZmFormProps> = {}, scheme?: "light" | "dark") {
  const onSubmit = vi.fn<ZmFormProps["onSubmit"]>(async () => undefined);
  const view = renderWithZm(<ZmForm schema={FORM} layout={LAYOUT} onSubmit={onSubmit} {...props} />, { scheme });
  return { ...view, onSubmit, user: userEvent.setup() };
}

test("line items start from the template rows; amounts, a new row and a removed one make the value and the total", async () => {
  const { user, onSubmit } = render();
  expect(screen.getByLabelText<HTMLInputElement>("Item 1").value).toBe("Civil");
  expect(screen.getByLabelText<HTMLInputElement>("Item 2").value).toBe("MEP");
  await user.type(screen.getByLabelText("Amount 1"), "1000");
  await user.type(screen.getByLabelText("Amount 2"), "500");
  await user.click(screen.getByRole("button", { name: "Add item" }));
  await user.type(screen.getByLabelText("Item 3"), "Signage");
  await user.type(screen.getByLabelText("Amount 3"), "250");
  await user.click(screen.getByRole("button", { name: "Remove item 2" }));
  expect(screen.getByText("₹1,250")).toBeDefined();
  // the computed field follows the form as it is typed
  await user.type(screen.getByLabelText("GST %"), "18");
  expect(screen.getByLabelText<HTMLInputElement>("Capex with GST").value).toBe("1,475");
  expect(screen.getByLabelText<HTMLInputElement>("Two years").value).toBe("2,950");

  const power = screen.getByRole("radiogroup", { name: "Power connected" });
  await user.click(within(power).getByRole("radio", { name: "Yes" }));
  const water = screen.getByRole("radiogroup", { name: "Water connected" });
  await user.click(within(water).getByRole("radio", { name: "N/A" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() =>
    expect(onSubmit).toHaveBeenCalledWith({
      readiness: { power: "yes", water: "na" },
      capex: [
        { label: "Civil", amount: 1000 },
        { label: "Signage", amount: 250 },
      ],
      gst_rate: 18,
    }),
  );
}, 20_000); // many user-event steps: slow under a full parallel run

test("an optional list left as its template rows isn't sent; a required one stops the submit; a seed replaces the template", async () => {
  const answer = async (user: ReturnType<typeof render>["user"]) => {
    for (const item of ["Power connected", "Water connected"]) await user.click(within(screen.getByRole("radiogroup", { name: item })).getByRole("radio", { name: "No" }));
  };
  const optional = render();
  await answer(optional.user);
  await optional.user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(optional.onSubmit).toHaveBeenCalledWith({ readiness: { power: "no", water: "no" } }));
  optional.unmount();

  const required = render({ schema: { ...FORM, required: ["readiness", "capex"] } });
  await answer(required.user);
  await required.user.click(screen.getByRole("button", { name: "Submit" }));
  expect(required.onSubmit).not.toHaveBeenCalled();
  required.unmount();
  render({ values: { capex: [{ label: "Budgeted civil", amount: 900 }] } });
  expect(screen.getByLabelText<HTMLInputElement>("Item 1").value).toBe("Budgeted civil");
  expect(screen.queryByLabelText("Item 2")).toBeNull();
  expect(screen.getByLabelText<HTMLInputElement>("Capex with GST").value).toBe(""); // GST not given yet
});

test("issue 338: a line item's amount takes 25 L shorthand, shows it in words, and the total follows", async () => {
  const { user, onSubmit } = render({ values: { capex: [{ label: "Civil" }] } });
  await user.type(screen.getByLabelText("Amount 1"), "3L");
  expect(screen.getByLabelText<HTMLInputElement>("Amount 1").value).toBe("₹ 3,00,000");
  expect(screen.getByText("₹3,00,000", { selector: "th" })).toBeDefined(); // the total
  expect(screen.getByText("₹3 lakh")).toBeDefined();
  await user.click(screen.getByLabelText("Amount 1"));
  await user.paste("about 2 lakh");
  expect(screen.getByText("Enter an amount, like 25,00,000 or 25 L")).toBeDefined();
  for (const item of ["Power connected", "Water connected"]) await user.click(within(screen.getByRole("radiogroup", { name: item })).getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ readiness: { power: "yes", water: "yes" }, capex: [{ label: "Civil", amount: 300000 }] }));
});

test("read-only: the answers and rows show, nothing can be changed", () => {
  render({ readOnly: true, values: { readiness: { power: "yes" }, capex: [{ label: "Civil", amount: 10 }] } });
  expect(screen.queryByRole("button", { name: "Add item" })).toBeNull();
  expect(screen.queryByRole("button", { name: /Remove item/ })).toBeNull();
  expect(screen.getByLabelText<HTMLInputElement>("Item 1").readOnly).toBe(true);
});

test.each(["light", "dark"] as const)("axe passes (%s)", async (scheme) => {
  const { container } = render({}, scheme);
  await expectNoAxeViolations(container);
});

test("issue 492: a date asked for alone is held to the case's own date, which is no part of the answer", async () => {
  const starts = { type: "string", title: "Starts", format: "date", "x-zm-type": "date", "x-zm-validate": { min_date: { field: "signed" } } };
  const schema = { type: "object" as const, properties: { starts } };
  const layout = [{ key: "s", title: "Dates", rows: [[{ field: "starts" }]] }];
  const early = render({ schema, layout, values: { starts: "2026-03-09" }, given: { signed: "2026-03-10" } });
  await early.user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("On or after 2026-03-10")).toBeTruthy();
  expect(early.onSubmit).not.toHaveBeenCalled();
  early.unmount();
  const on = render({ schema, layout, values: { starts: "2026-03-10" }, given: { signed: "2026-03-10" } });
  await on.user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(on.onSubmit.mock.calls[0]?.[0]).toEqual({ starts: "2026-03-10" }));
});

test("issue 475: a computed field reads an earlier step's value, and a locked field is read-only", async () => {
  const schema = {
    type: "object" as const,
    properties: {
      rent: { type: "number", title: "Rent at launch", "x-zm-type": "number", "x-zm-default-from": { field: "loi_rent", edit: "locked" }, readOnly: true },
      actual: { type: "number", title: "Actual", "x-zm-type": "number" },
      variance: { type: "number", readOnly: true, title: "Variance", "x-zm-type": "computed", "x-zm-formula": "actual - budget" },
    },
  };
  const layout = [{ key: "s", title: "Launch", rows: [[{ field: "rent" }], [{ field: "actual" }], [{ field: "variance" }]] }];
  const { user, onSubmit } = render({ schema, layout, values: { rent: 100 }, given: { budget: 50 } });
  expect(screen.getByLabelText<HTMLInputElement>("Rent at launch").readOnly).toBe(true);
  expect(screen.getByText("From an earlier step")).toBeTruthy();
  await user.type(screen.getByLabelText("Actual"), "60");
  expect(screen.getByLabelText<HTMLInputElement>("Variance").value).toBe("10");
  await user.click(screen.getByRole("button", { name: "Submit" }));
  // what the earlier step filled isn't an answer of this one
  await waitFor(() => expect(onSubmit.mock.calls[0]?.[0]).toEqual({ rent: 100, actual: 60 }));
});

test("issue 480: an answer is held to an earlier step's value and to what the form works out", async () => {
  const number = { type: "number", "x-zm-type": "number" };
  const schema = {
    type: "object" as const,
    properties: {
      area: { ...number, title: "Area" },
      due: { type: "number", readOnly: true, title: "Due", "x-zm-type": "computed", "x-zm-formula": "area * rate" },
      paid: { ...number, title: "Paid", "x-zm-validate": { max: { field: "due" } } },
      deposit: { ...number, title: "Deposit", "x-zm-validate": { min: { field: "least" } } },
    },
  };
  const layout = [{ key: "s", title: "Pay", rows: Object.keys(schema.properties).map((field) => [{ field }]) }];
  const { user, onSubmit } = render({ schema, layout, given: { rate: 2, least: 50 } });
  await user.type(screen.getByLabelText("Area"), "10");
  await user.type(screen.getByLabelText("Paid"), "21");
  await user.type(screen.getByLabelText("Deposit"), "49");
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("At most 20")).toBeTruthy();
  expect(screen.getByText("At least 50")).toBeTruthy();
  expect(onSubmit).not.toHaveBeenCalled();
  await user.type(screen.getByLabelText("Paid"), "{Backspace}0");
  await user.clear(screen.getByLabelText("Deposit"));
  await user.type(screen.getByLabelText("Deposit"), "50");
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(onSubmit.mock.calls[0]?.[0]).toEqual({ area: 10, paid: 20, deposit: 50 }));
});

const CHECKED: FormSchema = {
  type: "object",
  required: ["kyc"],
  properties: {
    kyc: { type: "boolean", title: "KYC complete", "x-zm-type": "yes_no", "x-zm-validate": { must_be: ["yes"], message: "Finish the KYC first" } },
    capex: { ...FORM.properties.capex, "x-zm-validate": { min_rows: 2, columns: { amount: { min: 0 } } } },
  },
};
const CHECKED_LAYOUT = [{ key: "s", title: "Budget", rows: [[{ field: "kyc" }], [{ field: "capex" }]] }];

test("issue 479: KYC complete must be Yes: No is refused with the field's message", async () => {
  const { user, onSubmit } = render({ schema: CHECKED, layout: CHECKED_LAYOUT });
  await user.click(screen.getByRole("radio", { name: "No" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("Finish the KYC first")).toBeDefined();
  expect(onSubmit).not.toHaveBeenCalled();
  await user.click(screen.getByRole("radio", { name: "Yes" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ kyc: true }));
});

test("issue 479: a table row that breaks a check shows the error at its own box, and takes the focus", async () => {
  // the untouched "Civil" row isn't sent, so the row sent first is the second one drawn
  const { user, onSubmit, container } = render({ schema: CHECKED, layout: CHECKED_LAYOUT, values: { kyc: true, capex: [{ label: "Civil" }, { label: "MEP", amount: -500 }, { label: "Signage", amount: 20 }] } });
  await user.click(screen.getByRole("button", { name: "Submit" }));
  const bad = await waitFor(() => {
    const box = screen.getByLabelText<HTMLInputElement>("Amount 2");
    expect(box.getAttribute("aria-invalid")).toBe("true");
    return box;
  });
  expect(screen.getAllByText("At least 0")).toHaveLength(1);
  expect(bad.closest("td")?.textContent).toContain("At least 0");
  expect(document.activeElement).toBe(bad);
  expect(screen.getByLabelText("Amount 1").getAttribute("aria-invalid")).not.toBe("true");
  await expectNoAxeViolations(container);
  // fixed: the error goes as it is typed over, and the form is sent
  await user.clear(bad);
  await user.type(bad, "500");
  expect(screen.queryByText("At least 0")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ kyc: true, capex: [{ label: "MEP", amount: 500 }, { label: "Signage", amount: 20 }] }));
});

test("issue 479: too few rows is said once, over the table", async () => {
  const { user, onSubmit } = render({ schema: CHECKED, layout: CHECKED_LAYOUT, values: { kyc: true, capex: [{ label: "Signage", amount: 20 }] } });
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("Add at least 2 rows")).toBeDefined();
  expect(onSubmit).not.toHaveBeenCalled();
});
