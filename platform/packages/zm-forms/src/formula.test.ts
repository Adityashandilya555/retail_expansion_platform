import { expect, test } from "vitest";
import cases from "../../schema/tests/fixtures/formula_cases.json";
import { compute, FormulaError } from "./formula";

// S2-12: the same cases zm_schema.formula is held to, so the form shows the value the API stores.
test.each(cases.cases)("$formula", (c) => {
  if ("error" in c && c.error !== undefined) {
    expect(() => compute(c.formula, cases.values)).toThrow(FormulaError);
    try {
      compute(c.formula, cases.values);
    } catch (e) {
      expect((e as Error).message.startsWith(c.error)).toBe(true);
    }
  } else {
    expect(compute(c.formula, cases.values)).toBe(c.value);
  }
});
