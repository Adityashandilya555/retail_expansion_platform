import { expect, test } from "vitest";
import { addressText, composeAddress, dateText, rangeLength, rangeText, typedText } from "./format";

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
  expect(typedText({ "x-zm-type": "text" }, "x")).toBeNull();
  expect(typedText(undefined, 5)).toBeNull();
  expect(typedText({ "x-zm-type": "percent" }, null)).toBeNull();
});
