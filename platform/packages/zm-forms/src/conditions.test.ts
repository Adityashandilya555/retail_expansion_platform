import { expect, test } from "vitest";
import vectors from "../../schema/tests/condition_vectors.json";
import today from "../../schema/tests/today_vectors.json";
import { dayFrom, evaluate, todayIn, type Condition } from "./conditions";

// The same vectors run through zm_schema.conditions.evaluate (test_conditions.py) and the engine (test_deploy.py).
type Vector = { name: string; condition: Condition; values: Record<string, unknown>; expected: boolean };
const types = Object.fromEntries(Object.entries(vectors.fields).map(([k, f]) => [k, f.type]));

test("every vector is here", () => {
  expect(vectors.vectors.length).toBeGreaterThanOrEqual(80);
});

/** As zm_schema.conditions.engine_value: lists and checklists as `,a,b,`, a document as its key. */
function engineValue(v: unknown): unknown {
  if (Array.isArray(v)) return v.every((x) => typeof x === "string") ? `,${v.join(",")},` : null;
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    if (typeof o.key === "string" && "sha256" in o) return o.key;
    const answers = Object.values(o);
    if (answers.length === 0) return null; // nobody answered
    if (answers.every((a) => a === "yes" || a === "no" || a === "na")) return `,${Object.keys(o).filter((k) => o[k] === "yes").sort().join(",")},`;
    return Object.values(o).some(Boolean) ? "filled" : null; // the engine can't take it whole
  }
  return v;
}

test.each(vectors.vectors as Vector[])("$name", ({ condition, values, expected }) => {
  expect(evaluate(condition, values, types, vectors.levels)).toBe(expected);
  // the same values as the engine holds them, but for line_items rows (it holds only their `_sum` and `_count`)
  const engine = Object.fromEntries(Object.entries(values).map(([k, v]) => [k, types[k] === "line_items" ? v : engineValue(v)]));
  expect(evaluate(condition, engine, types, vectors.levels)).toBe(expected);
});

test("a legacy rule runs only in the engine", () => {
  expect(() => evaluate({ legacy: "a > 1" }, {}, {})).toThrow(/legacy/);
});

// issue 497: test_conditions.py holds the API to the same moments
test.each(today.vectors as (Vector & { now: string; zone: string })[])("today: $name", ({ now, zone, condition, values, expected }) => {
  expect(evaluate(condition, values, { expiry: "date" }, {}, todayIn(zone, new Date(now)))).toBe(expected);
});

test("a rule on today is never answered without the date, and a calendar date is no offset", () => {
  expect(() => evaluate({ field: "expiry", op: "before", value: "today" }, { expiry: "2026-01-01" }, { expiry: "date" })).toThrow(/today/);
  expect(dayFrom("2026-01-01", "2026-12-26")).toBeNull();
});
