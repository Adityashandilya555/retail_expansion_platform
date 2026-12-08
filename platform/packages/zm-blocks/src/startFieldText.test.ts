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

test("S3-55: case_table, case_header and the activity read the new types by the start form's x-zm-type", () => {
  const typed = flow && {
    ...flow,
    start_form: {
      ...flow.start_form,
      schema: {
        properties: {
          escalation: { type: "number", "x-zm-type": "percent" },
          footfall: { type: "integer", "x-zm-type": "rating" },
          lock_in: { type: "object", "x-zm-type": "date_range" },
          addr: { type: "object", "x-zm-type": "address" },
        },
      },
    },
  };
  const f = typed as typeof flow;
  expect(startFieldText(f, "escalation", 5)).toBe("5 %");
  expect(startFieldText(f, "footfall", 3)).toBe("★ 3/5");
  expect(startFieldText(f, "lock_in", { from: "2027-04-01", to: "2030-03-31" })).toBe("1 Apr 2027 – 31 Mar 2030 (3 yrs)");
  expect(startFieldText(f, "addr", { text: "12th Main, Indiranagar" })).toBe("12th Main, Indiranagar");
  expect(startFieldText(undefined, "x", 5, null, "percent")).toBe("5 %"); // by its type alone
});

test("an id the form doesn't know, or any other value, shows as it is drawn", () => {
  expect(startFieldText(withMulti as typeof flow, "formats", ["btc_cafe", "gone"])).toBe("BTC Cafe, gone");
  expect(startFieldText(withMulti as typeof flow, "formats", "gone")).toBe("gone");
  expect(startFieldText(undefined, "city", "Bengaluru")).toBe("Bengaluru");
});
