import { afterEach, expect, test } from "vitest";
import { caseNouns, setCaseNouns } from "./nouns";

afterEach(() => setCaseNouns(undefined));

test("the one flow's words for its cases; neutral ones with none or several", () => {
  expect(caseNouns()).toEqual({ one: "case", many: "cases" });
  setCaseNouns([{ case_label: "Work order", case_label_plural: "Work orders" }]);
  expect(caseNouns()).toEqual({ one: "work order", many: "work orders" });
  setCaseNouns([
    { case_label: "Site", case_label_plural: "Sites" },
    { case_label: "Vendor", case_label_plural: "Vendors" },
  ]);
  expect(caseNouns()).toEqual({ one: "case", many: "cases" });
});
