import { expect, test } from "vitest";
import { startFieldText } from "./cases";
import { startableUi } from "./test";

// design QA (S2-19, #59 review): a start field shows labels, never the stored ids
const flow = startableUi.flows[0];
const withMulti = flow && {
  ...flow,
  start_form: {
    ...flow.start_form,
    schema: { properties: { formats: { type: "array", "x-zm-options": [{ id: "btc_cafe", label: "BTC Cafe" }, { id: "qsr", label: "QSR" }] } } },
  },
};

test("a select shows its option's label, a multi-select its labels joined", () => {
  expect(startFieldText(withMulti as typeof flow, "formats", "btc_cafe")).toBe("BTC Cafe");
  expect(startFieldText(withMulti as typeof flow, "formats", ["btc_cafe", "qsr"])).toBe("BTC Cafe, QSR");
});

test("an id the form doesn't know, or any other value, shows as it is drawn", () => {
  expect(startFieldText(withMulti as typeof flow, "formats", ["btc_cafe", "gone"])).toBe("BTC Cafe, gone");
  expect(startFieldText(withMulti as typeof flow, "formats", "gone")).toBe("gone");
  expect(startFieldText(undefined, "city", "Bengaluru")).toBe("Bengaluru");
});
