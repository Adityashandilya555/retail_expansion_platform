import { expect, test } from "vitest";
import { ajv, formErrors, hiddenFields, type FormSchema } from "./validate";

// Shared with the API: packages/schema/tests/test_form_fixtures.py runs the same cases (#28).
type Case = { name: string; values: Record<string, unknown>; paths: string[]; messages?: Record<string, string> };
const DIR = "../../schema/tests/fixtures/";
const schemas = import.meta.glob<FormSchema>("../../schema/tests/fixtures/*.schema.json", { eager: true, import: "default" });
const caseFiles = import.meta.glob<Case[]>("../../schema/tests/fixtures/*.cases.json", { eager: true, import: "default" });

const cases = Object.entries(caseFiles).flatMap(([path, list]) => {
  const form = path.slice(DIR.length, -".cases.json".length);
  const schema = schemas[`${DIR}${form}.schema.json`];
  if (!schema) throw new Error(`missing ${form}.schema.json`);
  return list.map((c) => ({ ...c, schema, label: `${form}: ${c.name}` }));
});

test("every fixture has cases", () => {
  expect(cases.length).toBeGreaterThanOrEqual(15);
});

test.each(cases)("$label", ({ schema, values, paths, messages }) => {
  const errors = formErrors(schema, values);
  expect(errors.map((e) => e.path)).toEqual(paths);
  expect(errors.every((e) => e.message)).toBe(true);
  // issue 221: the rules' own words, the same as the API's
  for (const [path, message] of Object.entries(messages ?? {})) expect(errors.find((e) => e.path === path)?.message).toBe(message);
});

test("the exported Ajv knows the x-zm vocabulary and checks formats", () => {
  const date = { type: "string", format: "date", "x-zm-type": "date", "x-zm-options": [] };
  expect(ajv.validate(date, "2026-02-28")).toBe(true);
  expect(ajv.validate(date, "2026-02-30")).toBe(false);
});

test("a required address's empty text is Required (S3-55), as the API says", () => {
  const where = { type: "object", "x-zm-type": "address", required: ["text"], properties: { text: { type: "string", minLength: 1 } } };
  const schema: FormSchema = { type: "object", properties: { where }, required: ["where"] };
  expect(formErrors(schema, { where: { text: "" } })).toEqual([{ path: "/where/text", message: "Required" }]);
  expect(formErrors(schema, { where: { text: "12 SV Road" } })).toEqual([]);
});

test("pointers escape ~ and /", () => {
  const schema: FormSchema = { type: "object", properties: {}, additionalProperties: false };
  expect(formErrors(schema, { "a/b~c": 1 }).map((e) => e.path)).toEqual(["/a~1b~0c"]);
});

test("issue 221: a date bound of an offset from today, as the API reads it", () => {
  const schema: FormSchema = {
    type: "object",
    properties: { due: { type: "string", format: "date", "x-zm-type": "date", "x-zm-validate": { min_date: "today", max_date: "P1M" } } },
  };
  const today = new Date(2026, 0, 31);
  expect(formErrors(schema, { due: "2026-03-01" }, today)).toEqual([{ path: "/due", message: "On or before 2026-02-28" }]);
  expect(formErrors(schema, { due: "2026-01-30" }, today)).toEqual([{ path: "/due", message: "On or after 2026-01-31" }]);
  expect(formErrors(schema, { due: "2026-02-28" }, today)).toEqual([]);
});

test("issue 492: a date asked for is held to the case's own dates (`given`), as the API reads it", () => {
  const limits = { min_date: { field: "signed" }, max_date: { field: "expires" } };
  const schema: FormSchema = { type: "object", properties: { starts: { type: "string", format: "date", "x-zm-type": "date", "x-zm-validate": limits } } };
  const given = { signed: "2026-03-10", expires: "2026-09-30" };
  const messages = (starts: string, known = {}) => formErrors(schema, { starts }, undefined, false, known).map((e) => e.message);
  expect(messages("2026-03-09", given)).toEqual(["On or after 2026-03-10"]);
  expect(messages("2026-10-01", given)).toEqual(["On or before 2026-09-30"]);
  expect(messages("2026-03-10", given)).toEqual([]);
  expect(messages("1999-01-01")).toEqual([]);
});

test("issue 480: a limit another field gives, of an earlier step (`given`) or of this form, as the API reads it", () => {
  const schema: FormSchema = {
    type: "object",
    properties: {
      ends: { type: "string", format: "date", "x-zm-type": "date", "x-zm-validate": { min_date: { field: "starts" } } },
      cost: { type: "number", "x-zm-type": "currency", "x-zm-validate": { min: 5, max: { field: "budget" } } },
    },
  };
  const messages = (values: Record<string, unknown>, given = {}) => formErrors(schema, values, undefined, false, given).map((e) => e.message);
  expect(messages({ ends: "2026-01-05" }, { starts: "2026-01-10" })).toEqual(["On or after 2026-01-10"]);
  expect(messages({ ends: "2026-01-10" }, { starts: "2026-01-10" })).toEqual([]);
  expect(messages({ cost: 101 }, { budget: 100 })).toEqual(["At most 100"]);
  expect(messages({ cost: 90, budget: 80 }, { budget: 100 })).toEqual(["At most 80"]);
  expect(messages({ ends: "2026-01-05", cost: 101 })).toEqual([]);
});

test("issue 339: a form with x-zm-unit compiles in strict mode and validates the value as a number", () => {
  const schema: FormSchema = {
    type: "object",
    additionalProperties: false,
    required: ["carpet_area"],
    properties: {
      carpet_area: { type: "number", title: "Carpet area", "x-zm-type": "number", "x-zm-unit": "sq_ft", "x-zm-validate": { min: 200, max: 5000 } },
      lease: { type: "number", readOnly: true, title: "Lease", "x-zm-type": "computed", "x-zm-unit": "years" },
    },
  };
  expect(() => ajv.compile(schema)).not.toThrow();
  expect(formErrors(schema, { carpet_area: 1200 })).toEqual([]);
  expect(formErrors(schema, { carpet_area: "1,200 sq ft" }).map((e) => e.path)).toEqual(["/carpet_area"]);
  expect(formErrors(schema, { carpet_area: 100 }).map((e) => e.path)).toEqual(["/carpet_area"]);
});

// issue 497: the client's day, whatever the browser's own zone; test_form_rules.py asserts the same moments
test("a form rule reads today in the client's timezone, at the moment it is asked", () => {
  const soon = { field: "expiry", op: "before", value: "P30D" };
  const schema: FormSchema = {
    type: "object",
    properties: {
      expiry: { type: "string", "x-zm-type": "date" },
      renewal: { type: "string", "x-zm-type": "text", "x-zm-visible-if": soon, "x-zm-required-if": soon, "x-zm-timezone": "Asia/Kolkata" },
      note: { type: "string", "x-zm-type": "text" },
    },
    "x-zm-layout": [{ key: "n", title: "N", rows: [[{ field: "note" }]], visible_if: { ...soon, value: "today" }, timezone: "America/New_York" }],
  };
  const before = new Date("2026-12-01T18:29:59Z"); // 23:59:59 on 1 December in Kolkata
  const after = new Date("2026-12-01T18:30:00Z");
  const values = { expiry: "2026-12-31" }; // 30 days from 1 December
  expect([...hiddenFields(schema, values, before)].sort()).toEqual(["note", "renewal"]);
  expect([...hiddenFields(schema, values, after)]).toEqual(["note"]);
  expect(formErrors(schema, values, before)).toEqual([]);
  expect(formErrors(schema, values, after)).toEqual([{ path: "/renewal", message: "Required" }]);
  const late = { expiry: "2026-12-01" };
  expect(hiddenFields(schema, late, new Date("2026-12-02T04:59:59Z")).has("note")).toBe(true); // still 1 December in New York
  expect(hiddenFields(schema, late, new Date("2026-12-02T05:00:00Z")).has("note")).toBe(false);
});

test("a date is a day of the calendar", () => {
  const day = (v: string) => ajv.validate({ type: "string", format: "date" }, v);
  expect(["2026-12-31", "2028-02-29", "2000-02-29"].map(day)).toEqual([true, true, true]);
  expect(["2026-02-29", "2026-02-30", "1900-02-29", "2026-13-01", "2026-00-10", "2026-04-31", "26-01-01", "2026-1-1", "2026-01-01T00:00", ""].map(day)).toEqual(Array(10).fill(false));
});
