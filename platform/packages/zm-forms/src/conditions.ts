// The Condition evaluator (issue 221) for live show, hide and require in the form: one meaning with zm_schema.conditions.evaluate
// (the API, which stays authoritative) and the engine's JUEL. packages/schema/tests/condition_vectors.json holds the cases all agree on.

import { compute } from "./formula";

type Json = Record<string, unknown>;
/** A workflow.json rule: `{field, op, value?, if_empty?}`, `{sum, op, value}` or `{count, op, value}` of a line_items field, `{all}`, `{any}`, `{not}`, `{initiator_at_least}`, `{initiator_in}` or `{outcome}`. */
export type Condition = Json;

/** `today`, or an offset from it (issue 497): zm_schema.conditions.from_today. */
const FROM_TODAY = /^(?:today|([+-]?)P(\d{1,4})([DWMY]))$/;

/** The date `today` (YYYY-MM-DD) moved as `today`, `P30D`, `-P2W`, `P1M` or `-P1Y` says; null for anything else, a calendar
 * date too. A month from 31 January is the last day of February. */
export function dayFrom(x: unknown, today: string): string | null {
  const m = typeof x === "string" ? FROM_TODAY.exec(x) : null;
  if (!m) return null;
  const n = Number(m[2] ?? 0) * (m[1] === "-" ? -1 : 1);
  const [y, month, day] = today.split("-").map(Number) as [number, number, number];
  const at = new Date(0); // in UTC, which has no day of 23 or 25 hours
  if (m[3] === "M" || m[3] === "Y") {
    const months = month - 1 + n * (m[3] === "Y" ? 12 : 1);
    at.setUTCFullYear(y, months + 1, 0);
    at.setUTCDate(Math.min(day, at.getUTCDate()));
  } else at.setUTCFullYear(y, month - 1, day + n * (m[3] === "W" ? 7 : 1));
  return `${String(at.getUTCFullYear()).padStart(4, "0")}-${String(at.getUTCMonth() + 1).padStart(2, "0")}-${String(at.getUTCDate()).padStart(2, "0")}`;
}

const clocks = new Map<string, Intl.DateTimeFormat>();
/** One formatter for each timezone: making one is slow, and every rule of a form asks on each render. */
function clock(zone = ""): Intl.DateTimeFormat {
  let made = clocks.get(zone);
  if (!made) {
    made = new Intl.DateTimeFormat("en", { timeZone: zone || undefined, calendar: "gregory", numberingSystem: "latn", year: "numeric", month: "2-digit", day: "2-digit" });
    clocks.set(zone, made);
  }
  return made;
}

/** The date it is in the client's timezone at `now`, wherever the person is; without a zone (no compiled rule on today lacks
 * one), where they are. */
export function todayIn(zone: string | undefined, now: Date = new Date()): string {
  const parts = clock(zone).formatToParts(now);
  const part = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}

const LIST = new Set(["multi_select", "checklist"]);

/** A multi_select or checklist value as its items: a list, a checklist object (`{item: yes|no|na}`) or the engine's `,a,b,`. */
function items(v: unknown): Set<string> | null {
  if (v === null || v === undefined) return null;
  if (typeof v === "string") return new Set(v.split(",").filter(Boolean));
  if (Array.isArray(v)) return new Set(v.map(String));
  if (typeof v === "object") return new Set(Object.entries(v as Json).flatMap(([k, a]) => (a === "yes" ? [k] : [])));
  return new Set([String(v)]);
}

/** Filled: a list with something in it, an object with a part that is filled (an address may be `{text: ""}`), else not null or "". */
const filled = (v: unknown): boolean => {
  if (v instanceof Set) return v.size > 0;
  if (Array.isArray(v)) return v.length > 0;
  if (v && typeof v === "object") return Object.values(v).some(filled);
  return v !== null && v !== undefined && v !== "";
};

/** The groups of a department's level and every level above it (zm_schema.groups.level_groups). */
const groupsFrom = (levels: Record<string, number[]>, department: string, level: number) =>
  (levels[department] ?? []).filter((n) => n >= level).map((n) => `${department}__L${n}`);

const initiatorIn = (values: Json, groups: string[]) => {
  const mine = items(values.initiator_groups) ?? new Set();
  return groups.some((g) => mine.has(g));
};

/** Whether `cond` holds for `values` (by field key, as the form or the engine holds them). `types`: each field's type;
 * `levels`: each department's level numbers. `today`: the client's date now (`todayIn`), for a date
 * compared with it (issue 497); without it such a rule throws, as a `legacy` one does, which runs only in the engine. */
export function evaluate(cond: Condition, values: Json, types: Record<string, string>, levels: Record<string, number[]> = {}, today?: string): boolean {
  if (Array.isArray(cond.all)) return (cond.all as Condition[]).every((c) => evaluate(c, values, types, levels, today));
  if (Array.isArray(cond.any)) return (cond.any as Condition[]).some((c) => evaluate(c, values, types, levels, today));
  if (cond.not && typeof cond.not === "object") return !evaluate(cond.not as Condition, values, types, levels, today);
  if (cond.initiator_at_least) {
    const at = cond.initiator_at_least as { department: string; level: number };
    return initiatorIn(values, groupsFrom(levels, at.department, at.level));
  }
  if (typeof cond.initiator_in === "string") return initiatorIn(values, groupsFrom(levels, cond.initiator_in, 1));
  if (cond.outcome) {
    const o = cond.outcome as { task: string; is: string };
    return values[`${o.task}_outcome`] === o.is;
  }
  if ("legacy" in cond) throw new Error("a legacy rule runs only in the engine: rewrite it as a condition");
  if (typeof cond.sum === "string") return leaf(cond, compute("sum(rows)", { rows: values[cond.sum] }), values, "number");
  if (typeof cond.count === "string") {
    const rows = values[cond.count];
    return leaf(cond, Array.isArray(rows) ? rows.length : 0, values, "number");
  }
  return leaf(cond, values[cond.field as string], values, types[cond.field as string] ?? "", today);
}

/** `c`'s op on `v`, the value of what it tests. */
function leaf(c: Condition, v: unknown, values: Json, type: string, today?: string): boolean {
  const op = c.op as string;
  if (LIST.has(type)) v = items(v);
  else if (v === "") v = null; // "" is unset (the JUEL guards `f != ''` too)
  if (op === "is_set" || op === "is_uploaded") return filled(v);
  if (op === "is_empty") return !filled(v);
  let x: unknown = c.value;
  if (x && typeof x === "object" && !Array.isArray(x) && "field" in x) {
    x = values[(x as { field: string }).field];
    if (x === "") x = null;
  }
  const truth = op === "is_true" || op === "is_false";
  // an empty one is false, or true with `if_empty: match`; `{ask}` has a person fill it first (issue 492)
  if (!filled(v) || (!truth && (x === null || x === undefined))) return c.if_empty === "match";
  if (truth) return v === (op === "is_true");
  if (type === "date" && FROM_TODAY.test(String(x))) {
    if (today === undefined) throw new Error("a rule on today's date can't be evaluated without it");
    x = dayFrom(x, today);
  }
  const a = v as number | string;
  const b = x as number | string;
  switch (op) {
    case "eq":
      return v === x;
    case "ne":
      return v !== x;
    case "gt":
    case "after":
      return a > b;
    case "gte":
    case "on_or_after":
      return a >= b;
    case "lt":
    case "before":
      return a < b;
    case "lte":
    case "on_or_before":
      return a <= b;
    case "between": {
      const [lo, hi] = x as [number, number];
      return lo <= (v as number) && (v as number) <= hi;
    }
    case "in":
      return (x as unknown[]).includes(v);
    case "not_in":
      return !(x as unknown[]).includes(v);
    case "contains":
      return v instanceof Set ? v.has(x as string) : String(v).includes(String(x)); // an item of a list, or a substring of text
    case "contains_any":
      return (x as string[]).some((w) => (v as Set<string>).has(w));
    case "contains_all":
      return (x as string[]).every((w) => (v as Set<string>).has(w));
  }
  throw new Error(`unknown op ${op}`);
}
