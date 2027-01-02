// Ajv 2020 for compiled forms (#19). Paths match the API's (zm_schema.submission_errors) by the shared fixtures.
import { Ajv2020, type ErrorObject } from "ajv/dist/2020.js";
import { dayFrom, evaluate, todayIn, type Condition } from "./conditions";

export type FieldSchema = {
  type?: string;
  title?: string;
  format?: string;
  enum?: string[];
  readOnly?: boolean;
  "x-zm-type"?: string;
  /** `reasons`: a button that rejects the case (issue 552), with the reasons to pick one of (may be none). */
  "x-zm-options"?: { id: string; label: string; reasons?: { id: string; label: string }[] }[];
  /** A number or computed field's unit (issue 339), shown after its value. */
  "x-zm-unit"?: string;
  /** The client's timezone, when a rule of the field compares a date with today (issue 497). */
  "x-zm-timezone"?: string;
  [keyword: string]: unknown;
};

/** A `Section` of workflow.json as compiled into `x-zm-layout` (the API may drop sections, so `rows` can be empty). */
export type FormSection = { key: string; title: string; rows: { field: string; span?: number }[][]; visible_if?: Condition; required_if?: Condition; /** Whose today a rule on it reads (issue 497), as a field's `x-zm-timezone`. */ timezone?: string };

/** A compiled form: `FormSpec.schema` from the compiler. */
export type FormSchema = {
  type: "object";
  properties: Record<string, FieldSchema>;
  required?: string[];
  additionalProperties?: boolean;
  "x-zm-layout"?: FormSection[];
  "x-zm-show"?: string[];
  /** Those of `x-zm-show` a step still open elsewhere may fill later (issue 483): empty reads "Not filled yet". */
  "x-zm-show-unfilled"?: string[];
  /** Fields no two cases may share (issue 481): checked as the person leaves them. */
  "x-zm-unique"?: string[];
  /** `info` fields (S3-55): guidance the form shows where the layout places them, with no value. */
  "x-zm-info"?: Record<string, { title: string; description?: string; visible_if?: Condition; timezone?: string }>;
  /** The decisions an approver's own fields go with (issue 505): with another one they are neither asked for nor sent. */
  "x-zm-asked-for"?: string[];
  [keyword: string]: unknown;
};

/** One error at a JSON Pointer: `/field`, `/field/sub`, or `""` for the whole form. A 422 from the API has the same shape. */
export type FieldError = { path: string; message: string };

/** Shared with @zm/blocks (manifest props). `strictTypes` off: compiled `then` branches carry `minLength` without `type`. */
export const ajv = new Ajv2020({
  allErrors: true,
  strictTypes: false,
  verbose: true,
}); // verbose: an error's schema, for `x-zm-message`
/** The one format a compiled form has: a day of the calendar. */
ajv.addFormat("date", (v: string) => {
  const day = /^\d{4}-\d\d-\d\d$/.test(v) ? new Date(`${v}T00:00:00Z`) : null;
  return day !== null && !Number.isNaN(day.getTime()) && day.toISOString().startsWith(v);
});
ajv.addVocabulary(["x-zm-type", "x-zm-options", "x-zm-layout", "x-zm-show", "x-zm-show-unfilled", "x-zm-unique", "x-zm-document", "x-zm-template-rows", "x-zm-seed-from", "x-zm-default-from", "x-zm-formula", "x-zm-validate", "x-zm-visible-if", "x-zm-required-if", "x-zm-pick-from", "x-zm-multiple", "x-zm-info", "x-zm-lookup", "x-zm-options-from", "x-zm-unit", "x-zm-timezone", "x-zm-message", "x-zm-numeric", "x-zm-holds", "x-zm-or", "x-zm-asked-for"]);

const escape = (key: string) => key.replaceAll("~", "~0").replaceAll("/", "~1");

/** What a postal code that doesn't match its country's pattern is told: the compiled schema's message, else "Enter a
 * valid <its name>", else (a form compiled before countries) India's, as `zm_schema.forms` says it. */
function postalMessage(schema: unknown): string {
  const s = (schema ?? {}) as { title?: string; "x-zm-message"?: string };
  return s["x-zm-message"] ?? (s.title ? `Enter a valid ${s.title.toLowerCase()}` : "Enter a 6-digit PIN code");
}

function toFieldError(e: ErrorObject): FieldError | null {
  const p = e.params as { missingProperty?: string; additionalProperty?: string; limit?: number; pattern?: string };
  if (e.keyword === "if") return null; // the failing `then` branch is reported on its own
  if (e.keyword === "required") return { path: `${e.instancePath}/${escape(p.missingProperty ?? "")}`, message: "Required" };
  if (e.keyword === "additionalProperties")
    return {
      path: `${e.instancePath}/${escape(p.additionalProperty ?? "")}`,
      message: "Not a field of this form",
    };
  if ((e.keyword === "minLength" || e.keyword === "minItems") && p.limit === 1) return { path: e.instancePath, message: "Required" };
  if (e.keyword === "pattern" && p.pattern === "\\S") return { path: e.instancePath, message: "Required" }; // only spaces
  if (e.keyword === "pattern" && e.instancePath.endsWith("/pin")) return { path: e.instancePath, message: postalMessage(e.parentSchema) }; // an address's (S3-55)
  if (e.keyword === "format" && e.params.format === "date") return { path: e.instancePath, message: "Enter a valid date" };
  if (e.keyword === "enum") return { path: e.instancePath, message: "Choose one of the options" };
  return { path: e.instancePath, message: e.message ?? "Invalid" };
}

/** Errors sorted by path (code points, like Python's `sorted`), one per path: the schema's, then the form rules' (issue 221), none
 * at a field its rule hides. `today`: now, whose local date a date bound of `today` or an offset reads; a rule reads the client's (issue 497). `given`: the case's values, and this
 * form's computed ones, that a limit may read (issue 480). */
export function formErrors(schema: FormSchema, values: Record<string, unknown>, today: Date = new Date(), partial = false, given: Values = {}): FieldError[] {
  const validate = ajv.compile(schema); // cached per schema object
  const hidden = hiddenFields(schema, values, today);
  const filled = fillTargets(schema);
  // a lookup's fill target is the server's to fill (S3-56 review): left empty here, it isn't "Required" yet
  const serverFills = (f: FieldError) => f.message === "Required" && filled.has(unescape(f.path.split("/")[1] ?? ""));
  const byPath = new Map<string, FieldError>();
  for (const e of validate(values) ? [] : (validate.errors ?? [])) {
    const f = toFieldError(e);
    if (f && !byPath.has(f.path) && !hidden.has(unescape(f.path.split("/")[1] ?? "")) && !serverFills(f)) byPath.set(f.path, f);
  }
  for (const [path, message] of Object.entries(ruleErrors(schema, values, hidden, today, given))) {
    if (!byPath.has(path) && !serverFills({ path, message })) byPath.set(path, { path, message });
  }
  // a partial answer (issue 554): a field left empty is for whoever submits the step
  const left = (f: FieldError) => partial && empty(values[unescape(f.path.split("/")[1] ?? "")]);
  return [...byPath.values()].filter((f) => !left(f)).sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0));
}

/** The fields a lookup on this form fills from its pick (`x-zm-lookup.fills`, S3-56): the API copies the picked record's
 * values into them at submit, so the form shows them read-only and never asks for them. */
export function fillTargets(schema: FormSchema): Set<string> {
  const out = new Set<string>();
  for (const p of Object.values(schema.properties)) {
    const fills = (p["x-zm-lookup"] as { fills?: unknown } | undefined)?.fills;
    if (Array.isArray(fills)) for (const f of fills) if (typeof f === "string" && f in schema.properties) out.add(f);
  }
  return out;
}

/** What the form holds now of the fields that say the case's region, for a person field limited to it (`x-zm-pick-from`,
 * issue 508), as `<field>:<value>`: a region field's option (empty when it has none or is hidden: the API keeps it empty,
 * as the submit does), or the pick of a lookup that fills one. That lookup's pick alone says a field it fills while the
 * field shows. None for a field without such a limit. */
export function regionsTyped(schema: FormSchema, name: string, values: Record<string, unknown>, hidden: ReadonlySet<string>): string[] {
  const rule = schema.properties[name]?.["x-zm-pick-from"];
  const regions = new Set((Array.isArray(rule) ? rule : [rule]).flatMap((e) => (e as { region_from?: string } | undefined)?.region_from ?? []));
  const now = (k: string) => (hidden.has(k) ? undefined : values[k]);
  const text = (v: unknown) => (typeof v === "string" ? v : typeof v === "object" && v !== null && "id" in v && typeof v.id === "string" ? v.id : "");
  const fills = (p: FieldSchema) => (p["x-zm-lookup"] as { fills?: string[] } | undefined)?.fills ?? [];
  const picked = new Set(Object.entries(schema.properties).flatMap(([k, p]) => (text(now(k)) ? fills(p).filter((f) => !hidden.has(f)) : [])));
  return Object.entries(schema.properties).flatMap(([k, p]) =>
    (regions.has(k) && !picked.has(k)) || fills(p).some((f) => regions.has(f)) ? [`${k}:${text(now(k))}`] : [],
  );
}

const unescape = (part: string) => part.replaceAll("~1", "/").replaceAll("~0", "~");

// ── form rules (issue 221): as zm_schema.forms, which the API runs on every submit ──

type Values = Record<string, unknown>;
const typesOf = (schema: FormSchema) => Object.fromEntries(Object.entries(schema.properties).map(([k, p]) => [k, p["x-zm-type"] ?? ""]));
/** A rule over the form now; `clock`: the field, section or guidance it is of, which says the timezone its `today` is in. */
const holds = (rule: unknown, values: Values, types: Record<string, string>, clock: { timezone?: string } | FieldSchema, now: Date) => {
  const zone = clock["x-zm-timezone" as keyof typeof clock] ?? clock.timezone;
  return evaluate(rule as Condition, values, types, {}, todayIn(typeof zone === "string" ? zone : undefined, now));
};
const cells = (s: FormSection) => s.rows.flat().map((c) => c.field);
const empty = (v: unknown) =>
  v === null || v === undefined || v === "" || (Array.isArray(v) && v.length === 0) || (typeof v === "object" && !Array.isArray(v) && Object.keys(v as object).length === 0);

/** The fields an approver's form doesn't ask for with the decision `values` hold (issue 505), as `zm_schema.forms` says it. */
function unaskedFields(schema: FormSchema, values: Values): string[] {
  const wanted = schema["x-zm-asked-for"];
  const key = Object.keys(schema.properties).find((k) => schema.properties[k]?.["x-zm-type"] === "outcome");
  const chosen = key && values[key];
  if (!wanted || !key || typeof chosen !== "string" || wanted.includes(chosen)) return [];
  return Object.keys(schema.properties).filter((k) => k !== key && k !== key.replace(/_outcome$/, "_comment"));
}

/** The fields the decision leaves unasked, those a `visible_if` (the field's, or its section's) hides, over `values` with the hidden ones taken out; and
 * the `info` fields it hides (S3-55), which hold no value: only the form's drawing reads those. */
export function hiddenFields(schema: FormSchema, values: Values, at: Date = new Date()): Set<string> {
  const props = schema.properties;
  const info = schema["x-zm-info"] ?? {};
  const types = typesOf(schema);
  let hidden = new Set<string>();
  for (let i = 0; i <= Object.keys(props).length; i++) {
    const seen = Object.fromEntries(Object.entries(values).filter(([k]) => !hidden.has(k)));
    const now = new Set(Object.entries(props).flatMap(([k, p]) => ("x-zm-visible-if" in p && !holds(p["x-zm-visible-if"], seen, types, p, at) ? [k] : [])));
    for (const [k, note] of Object.entries(info)) if (note.visible_if && !holds(note.visible_if, seen, types, note, at)) now.add(k);
    for (const section of schema["x-zm-layout"] ?? []) if (section.visible_if && !holds(section.visible_if, seen, types, section, at)) cells(section).forEach((f) => now.add(f));
    const same = now.size === hidden.size && [...now].every((k) => hidden.has(k));
    hidden = now;
    if (same) break;
  }
  return new Set([...[...hidden].filter((k) => k in props || k in info), ...unaskedFields(schema, values)]);
}

/** The fields a `required_if` (the field's, or its section's) makes required now. */
export function requiredNow(schema: FormSchema, values: Values, hidden: Set<string> = hiddenFields(schema, values), at: Date = new Date()): Set<string> {
  const types = typesOf(schema);
  const seen = Object.fromEntries(Object.entries(values).filter(([k]) => !hidden.has(k)));
  const out = new Set(Object.entries(schema.properties).flatMap(([k, p]) => ("x-zm-required-if" in p && holds(p["x-zm-required-if"], seen, types, p, at) ? [k] : [])));
  for (const section of schema["x-zm-layout"] ?? []) if (section.required_if && holds(section.required_if, seen, types, section, at)) cells(section).forEach((f) => out.add(f));
  return out;
}

const iso = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

/** A date bound as YYYY-MM-DD: `today`, an offset from it (`P30D`, `-P1Y`), or a date field's value. */
function bound(b: unknown, values: Values, today: Date): string | null {
  if (b && typeof b === "object") {
    const v = values[(b as { field: string }).field];
    return typeof v === "string" && v ? v : null;
  }
  return dayFrom(b, iso(today));
}

/** The dates a date field's picker offers now (S3-55): its `min_date`/`max_date` over `values`; null for no bound. */
export function dateBounds(field: FieldSchema, values: Values, today: Date = new Date()): { minDate: string | null; maxDate: string | null } {
  const rule = (field["x-zm-validate"] ?? {}) as Checks;
  return { minDate: rule.min_date === undefined ? null : bound(rule.min_date, values, today), maxDate: rule.max_date === undefined ? null : bound(rule.max_date, values, today) };
}

/** The whole value matches; a pattern this browser can't read passes here (the API checks it on submit). */
function matches(pattern: string, v: string): boolean {
  try {
    return new RegExp(`^(?:${pattern})$`).test(v);
  } catch {
    return true;
  }
}

type Checks = { min?: unknown; max?: unknown; min_length?: number; max_length?: number; pattern?: string; min_date?: unknown; max_date?: unknown; message?: string };

/** A number's bound: the number, or a field's value (issue 480); null while that field has none. */
function amount(b: unknown, values: Values): number | null {
  const n = b && typeof b === "object" ? values[(b as { field: string }).field] : b;
  return typeof n === "number" ? n : null;
}
/** A field's: with the answers it accepts, and a table's fewest rows and checks on each row (issue 479). */
type FieldChecks = Checks & { must_be?: string[]; min_rows?: number; columns?: Record<string, Checks> };

function check(rule: Checks, v: unknown, values: Values, today: Date): string | null {
  if (typeof v === "number") {
    const [least, most] = [amount(rule.min, values), amount(rule.max, values)];
    if (least !== null && v < least) return `At least ${least}`;
    if (most !== null && v > most) return `At most ${most}`;
  }
  if (typeof v !== "string") return null;
  const length = [...v].length; // code points, as Python's len
  if (rule.min_length !== undefined && length < rule.min_length) return `At least ${rule.min_length} characters`;
  if (rule.max_length !== undefined && length > rule.max_length) return `At most ${rule.max_length} characters`;
  if (rule.pattern !== undefined && !matches(rule.pattern, v)) return rule.message ?? "Not in the expected format";
  const low = rule.min_date === undefined ? null : bound(rule.min_date, values, today);
  if (low && v < low) return `On or after ${low}`;
  const high = rule.max_date === undefined ? null : bound(rule.max_date, values, today);
  if (high && v > high) return `On or before ${high}`;
  return null;
}

/** Whether an answer is one `must_be` takes (issue 479): a list ticks each of them, a checklist answers every item with one. */
function accepted(must: string[], v: unknown, field: FieldSchema): boolean {
  if (typeof v === "boolean") return must.includes(v ? "yes" : "no");
  if (Array.isArray(v)) return must.every((m) => v.includes(m));
  if (v && typeof v === "object") return Object.keys((field.properties as object | undefined) ?? {}).every((item) => must.includes(String((v as Values)[item])));
  return must.includes(String(v));
}

/** A date range whose `to` is before its `from` (S3-55): JSON Schema can't compare the two. */
function backwards(v: unknown): boolean {
  if (!v || typeof v !== "object") return false;
  const { from, to } = v as { from?: unknown; to?: unknown };
  return typeof from === "string" && typeof to === "string" && !!from && !!to && to < from;
}

/** JSON Pointer → the first form rule the value there breaks: required_if, then its checks (`x-zm-validate`; a table's, in
 * each row too), then a list of files: each once, and its counts. */
export function ruleErrors(schema: FormSchema, values: Values, hidden: Set<string>, today: Date, given: Values = {}): Record<string, string> {
  const known = { ...given, ...values };
  const needed = requiredNow(schema, values, hidden, today);
  const out: Record<string, string> = {};
  for (const [name, p] of Object.entries(schema.properties)) {
    const v = values[name];
    const k = `/${escape(name)}`;
    if (hidden.has(name) || p.readOnly) continue;
    if (empty(v)) {
      if (needed.has(name)) out[k] = "Required";
      continue;
    }
    const checks = (p["x-zm-validate"] ?? {}) as FieldChecks;
    const problem = checks.must_be && !accepted(checks.must_be, v, p) ? (checks.message ?? "Not an accepted answer") : check(checks, v, known, today);
    if (problem) out[k] = problem;
    const rows = Array.isArray(v) ? (v as (Values | null)[]) : [];
    if (Array.isArray(v) && checks.min_rows !== undefined && rows.length < checks.min_rows) out[k] = `Add at least ${checks.min_rows} rows`;
    for (const [col, rule] of Object.entries(checks.columns ?? {}))
      rows.forEach((row, i) => {
        const cell = row?.[col];
        const wrong = cell === "" && rule.min_length ? "Required" : check(rule, cell, values, today);
        if (wrong) out[`${k}/${i}/${escape(col)}`] = wrong;
      });
    if (p["x-zm-type"] === "date_range" && backwards(v)) out[k] = "The end is before the start";
    const files = (p["x-zm-document"] ?? {}) as { min_files?: number; max_files?: number };
    const keys = Array.isArray(v) ? v.flatMap((f) => (f && typeof f === "object" ? [(f as { key?: unknown }).key] : [])) : [];
    // one upload twice must not make up a count
    if (p["x-zm-document"] && new Set(keys).size < keys.length) out[k] ??= "Add each file only once";
    if (Array.isArray(v) && files.min_files !== undefined && v.length < files.min_files) out[k] ??= `Add at least ${files.min_files} files`;
    if (Array.isArray(v) && files.max_files !== undefined && v.length > files.max_files) out[k] ??= `At most ${files.max_files} files`;
  }
  return out;
}

/** `values` without the fields the form's rules hide: what a submit sends (the API drops them too). */
export function visibleValues(schema: FormSchema, values: Values): Values {
  const hidden = hiddenFields(schema, values);
  return Object.fromEntries(Object.entries(values).filter(([k]) => !hidden.has(k)));
}
