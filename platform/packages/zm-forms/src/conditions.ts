// The Condition evaluator (issue 221) for live show, hide and require in the form: one meaning with zm_schema.conditions.evaluate
// (the API, which stays authoritative) and the engine's JUEL. packages/schema/tests/condition_vectors.json holds the cases all agree on.

import { compute } from "./formula";

type Json = Record<string, unknown>;
/** A workflow.json rule: `{field, op, value?, if_empty?}`, `{sum, op, value}` or `{count, op, value}` of a line_items field, `{all}`, `{any}`, `{not}`, `{initiator_at_least}`, `{initiator_in}` or `{outcome}`. */
export type Condition = Json;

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
 * `levels`: each department's level numbers. A `legacy` rule runs only in the engine: it throws. */
export function evaluate(cond: Condition, values: Json, types: Record<string, string>, levels: Record<string, number[]> = {}): boolean {
  if (Array.isArray(cond.all)) return (cond.all as Condition[]).every((c) => evaluate(c, values, types, levels));
  if (Array.isArray(cond.any)) return (cond.any as Condition[]).some((c) => evaluate(c, values, types, levels));
  if (cond.not && typeof cond.not === "object") return !evaluate(cond.not as Condition, values, types, levels);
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
  return leaf(cond, values[cond.field as string], values, types[cond.field as string] ?? "");
}

/** `c`'s op on `v`, the value of what it tests. */
function leaf(c: Condition, v: unknown, values: Json, type: string): boolean {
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
