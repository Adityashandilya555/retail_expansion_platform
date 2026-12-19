import { setLocale } from "@zm/ui";
import { expect, test } from "vitest";
import amounts from "../../schema/tests/fixtures/amount_cases.json";
import workflowSchema from "../../schema/workflow.schema.json";
import { addressText, amountOf, amountWords, composeAddress, currencyText, dateText, isScaleStart, rangeLength, rangeText, typedText, unitText, unitWord } from "./format";

// S3-55: how the six types' values read wherever a value is shown
test("a date range: both dates and how long it lasts, both days counted", () => {
  expect(rangeText({ from: "2027-04-01", to: "2030-03-31" })).toBe("1 Apr 2027 – 31 Mar 2030 (3 yrs)");
  expect(rangeLength("2027-04-01", "2028-09-30")).toBe("1 yr 6 mos");
  expect(rangeLength("2027-01-31", "2027-02-27")).toBe("28 days");
  expect(rangeLength("2027-04-01", "2027-04-01")).toBe("1 day");
  expect(rangeLength("2027-04-01", "2027-05-31")).toBe("2 mos");
  expect(rangeLength("2027-04-02", "2027-04-01")).toBeNull();
  expect(rangeText({ from: "2027-04-01" })).toBe("1 Apr 2027 – …");
  expect(dateText("2027-12-09")).toBe("9 Dec 2027");
});

test("an address on one line with its PIN; one stored as {text} reads as before", () => {
  const parts = { line1: "12 SV Road", line2: "Andheri West", city: "Mumbai", state: "Maharashtra", pin: "400058" };
  expect(composeAddress(parts)).toBe("12 SV Road, Andheri West, Mumbai, Maharashtra 400058");
  expect(addressText({ ...parts, text: composeAddress(parts) })).toBe("12 SV Road, Andheri West, Mumbai, Maharashtra 400058");
  expect(addressText({ text: "12th Main, Indiranagar" })).toBe("12th Main, Indiranagar");
  expect(addressText({ text: "12th Main", pin: "560038" })).toBe("12th Main 560038");
});

test("each type by its x-zm-type; other types are left to the caller", () => {
  const options = [
    { id: "parking", label: "Parking" },
    { id: "signage", label: "Signage" },
  ];
  expect(typedText({ "x-zm-type": "percent" }, 5)).toBe("5 %");
  expect(typedText({ "x-zm-type": "percent" }, 12.5)).toBe("12.5 %");
  expect(typedText({ "x-zm-type": "rating" }, 4)).toBe("★ 4/5");
  expect(typedText({ "x-zm-type": "multi_select", "x-zm-options": options }, ["parking", "gone"])).toBe("Parking, gone");
  expect(typedText({ "x-zm-type": "date_range" }, { from: "2027-04-01", to: "2030-03-31" })).toBe("1 Apr 2027 – 31 Mar 2030 (3 yrs)");
  expect(typedText({ "x-zm-type": "address" }, { text: "12th Main" })).toBe("12th Main");
  expect(typedText({ "x-zm-type": "currency" }, 2500000)).toBe("₹25,00,000");
  expect(typedText({ "x-zm-type": "currency" }, "x")).toBeNull();
  expect(typedText({ "x-zm-type": "text" }, "x")).toBeNull();
  expect(typedText(undefined, 5)).toBeNull();
  expect(typedText({ "x-zm-type": "percent" }, null)).toBeNull();
});

// issue 338: the cases zm_api.sheets.number is held to, so a typed amount is the amount an import reads
test.each(amounts.cases)("amountOf($text) is $amount", ({ text, amount }) => {
  expect(amountOf(text)).toBe(amount);
});

test("an amount in words: crore, lakh, thousand, and the rupees below ₹1,000", () => {
  expect(amountWords(2500000)).toBe("₹25 lakh");
  expect(amountWords(25000000)).toBe("₹2.5 crore");
  expect(amountWords(50000)).toBe("₹50 thousand");
  expect(amountWords(25)).toBe("₹25");
  expect(amountWords(100000)).toBe("₹1 lakh");
  expect(amountWords(1000)).toBe("₹1 thousand");
  expect(amountWords(999.5)).toBe("₹999.5");
  expect(amountWords(0)).toBe("₹0");
  expect(amountWords(-2500000)).toBe("-₹25 lakh");
  // never more than it is: two decimals at most, cut, not rounded up to the next unit
  expect(amountWords(257399)).toBe("₹2.57 lakh");
  expect(amountWords(99999999)).toBe("₹9.99 crore");
  expect(amountWords(1e11)).toBe("₹10,000 crore");
});

test("a currency read-only: ₹ and lakh grouping", () => {
  expect(currencyText(2500000)).toBe("₹25,00,000");
  expect(currencyText(150000.5)).toBe("₹1,50,000.5");
});

test("the start of a scale word, as it is typed", () => {
  for (const w of ["l", "la", "lak", "lakh", "lakhs", "lac", "lacs", "c", "cr", "cro", "crore", "crores", "k"]) expect(isScaleStart(w)).toBe(true);
  for (const w of ["", "x", "lx", "lakhss", "kk", "m"]) expect(isScaleStart(w)).toBe(false);
});

// issue 339: a measured number reads with its unit, wherever a value is shown
test.each([
  ["sq_ft", 1200, "1,200 sq ft"],
  ["sq_ft", 1, "1 sq ft"],
  ["months", 1, "1 month"],
  ["months", 3, "3 months"],
  ["years", 2.5, "2.5 years"],
  ["days", 1, "1 day"],
  ["people", 1, "1 person"],
  ["people", 12, "12 people"],
  ["acre", 1, "1 acre"],
  ["acre", 1.5, "1.5 acres"],
  ["km", 1, "1 km"],
  ["litre", 200, "200 litres"],
  ["sq_m", 150000, "1,50,000 sq m"],
])("%s: %d reads %s", (unit, n, reads) => {
  expect(unitText(n, unit)).toBe(reads);
});

test("issue 339: typedText reads a number or computed value with its unit; without one, as before", () => {
  expect(typedText({ "x-zm-type": "number", "x-zm-unit": "sq_ft" }, 1200)).toBe("1,200 sq ft");
  expect(typedText({ "x-zm-type": "computed", "x-zm-unit": "years" }, 3)).toBe("3 years");
  expect(typedText({ "x-zm-type": "number" }, 1200)).toBeNull(); // the caller draws it
  expect(typedText({ "x-zm-type": "number", "x-zm-unit": "sq_ft" }, null)).toBeNull();
});

test("issue 339: every unit the schema lists reads as words; one a later release adds reads as its name", () => {
  const unit = (workflowSchema as { $defs: { FieldDef: { properties: { unit: { anyOf: { enum?: string[] }[] } } } } }).$defs.FieldDef.properties.unit;
  const listed = unit.anyOf.flatMap((s) => s.enum ?? []);
  expect(listed.length).toBe(12);
  for (const u of listed) expect(unitWord(u, 2)).not.toContain("_");
  expect(unitWord("cubic_ft", 2)).toBe("cubic ft");
});

test("another client's currency: its sign, Western grouping and words, and its sign read back", () => {
  setLocale({ currency: "AED", number_format: "en-AE", country: "AE", timezone: "Asia/Dubai" });
  try {
    expect(currencyText(2500000)).toMatch(/^AED\s2,500,000$/);
    expect(amountWords(2500000)).toBe("AED 2.5 million");
    expect(amountWords(50000)).toBe("AED 50 thousand");
    expect(amountWords(1200000000)).toBe("AED 1.2 billion");
    expect(amountOf("AED 1,500")).toBe(1500);
  } finally {
    setLocale(null);
  }
  expect(amountWords(2500000)).toBe("₹25 lakh");
});
