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
  },
};
const LAYOUT = [{ key: "s", title: "Fit-out", rows: [[{ field: "readiness" }], [{ field: "capex" }], [{ field: "gst_rate" }], [{ field: "capex_total" }]] }];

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
  expect(screen.getByText("₹ 1,250")).toBeDefined();
  // the computed field follows the form as it is typed
  await user.type(screen.getByLabelText("GST %"), "18");
  expect(screen.getByLabelText<HTMLInputElement>("Capex with GST").value).toBe("1,475");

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
});

test("a template row left without an amount stops the submit; a seed in values replaces the template", async () => {
  const { user, onSubmit, unmount } = render();
  await user.click(within(screen.getByRole("radiogroup", { name: "Power connected" })).getByRole("radio", { name: "No" }));
  await user.click(screen.getByRole("button", { name: "Submit" }));
  expect(onSubmit).not.toHaveBeenCalled();
  unmount();
  render({ values: { capex: [{ label: "Budgeted civil", amount: 900 }] } });
  expect(screen.getByLabelText<HTMLInputElement>("Item 1").value).toBe("Budgeted civil");
  expect(screen.queryByLabelText("Item 2")).toBeNull();
  expect(screen.getByLabelText<HTMLInputElement>("Capex with GST").value).toBe(""); // GST not given yet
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
