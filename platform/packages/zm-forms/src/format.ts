// How a stored value reads (S3-55), by its field's compiled schema: the form's case data panel and @zm/blocks'
// case_fields, case_table, case_header and activity all draw values with these.
import type { FieldSchema } from "./validate";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

const number = (n: number) => new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 }).format(n);

/** `YYYY-MM-DD` as its parts, or null for anything else. */
function parts(iso: unknown): [number, number, number] | null {
  const m = typeof iso === "string" ? /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso) : null;
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
}

/** `2027-04-01` → "1 Apr 2027" (the same everywhere, whatever the browser's locale); anything else as it is. */
export function dateText(iso: unknown): string {
  const p = parts(iso);
  return p ? `${p[2]} ${MONTHS[p[1] - 1]} ${p[0]}` : String(iso ?? "");
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** How long a range lasts, both days counted: "3 yrs", "1 yr 6 mos", "2 mos", "10 days". */
export function rangeLength(from: string, to: string): string | null {
  const a = parts(from);
  const b = parts(to);
  if (!a || !b || to < from) return null;
  const end = new Date(Date.UTC(b[0], b[1] - 1, b[2] + 1)); // the day after the last
  const start = new Date(Date.UTC(a[0], a[1] - 1, a[2]));
  let months = (end.getUTCFullYear() - start.getUTCFullYear()) * 12 + end.getUTCMonth() - start.getUTCMonth();
  if (end.getUTCDate() < start.getUTCDate()) months -= 1;
  if (months <= 0) return plural(Math.round((end.getTime() - start.getTime()) / 86_400_000), "day", "days");
  const years = Math.floor(months / 12);
  const rest = months % 12;
  return [years && plural(years, "yr", "yrs"), rest && plural(rest, "mo", "mos")].filter(Boolean).join(" ");
}

/** A date range `{from, to}`: "1 Apr 2027 – 31 Mar 2030 (3 yrs)". */
export function rangeText(v: { from?: unknown; to?: unknown }): string {
  const length = typeof v.from === "string" && typeof v.to === "string" ? rangeLength(v.from, v.to) : null;
  return `${dateText(v.from) || "…"} – ${dateText(v.to) || "…"}${length ? ` (${length})` : ""}`;
}

export type Address = { text?: string; line1?: string; line2?: string; city?: string; state?: string; pin?: string; lat?: number; lng?: number };

/** The one line an address's parts make: "12 SV Road, Andheri West, Mumbai, Maharashtra 400058". */
export function composeAddress(a: Address): string {
  const region = [a.state, a.pin].filter(Boolean).join(" ");
  return [a.line1, a.line2, a.city, region].map((s) => (s ?? "").trim()).filter(Boolean).join(", ");
}

/** An address on one line with its PIN: its `text` (an address stored before its parts has only that). */
export function addressText(a: Address): string {
  const line = a.text || composeAddress(a);
  return a.pin && !line.includes(a.pin) ? `${line} ${a.pin}` : line;
}

/** A rating out of 5: "★ 4/5". */
export const ratingText = (n: number) => `★ ${n}/5`;

/** A percent as stored (12.5 means 12.5 %): "12.5 %". */
export const percentText = (n: number) => `${number(n)} %`;

/** A currency as stored (rupees): "₹25,00,000". */
export const currencyText = (n: number) => `₹${number(n)}`;

// --- amounts as people write them (issue 338) -----------------------------------------------
// A port of zm_api.sheets.number() for text: both are held to packages/schema/tests/fixtures/amount_cases.json.

/** The scale words an amount may end with, and what each multiplies it by. */
export const SCALE: Readonly<Record<string, number>> = {
  l: 100_000,
  lakh: 100_000,
  lakhs: 100_000,
  lac: 100_000,
  lacs: 100_000,
  cr: 10_000_000,
  crore: 10_000_000,
  crores: 10_000_000,
  k: 1_000,
};
const AMOUNT = /^(-?\d+(?:\.\d+)?)\s*([a-z]*)$/;

/** An amount in rupees from text as people write it: "2,20,000", "₹ 2,20,000", "Rs. 1.5 L", "25 lakh", "2.5 cr",
 * "50k", "(500)"; null when it isn't one (never part of it: "about 25 lakhs" is null, not 25). */
export function amountOf(text: string): number | null {
  let s = text.trim().toLowerCase();
  const negative = s.startsWith("(") && s.endsWith(")");
  s = s.replace(/^[()]+|[()]+$/g, "");
  for (const sign of ["₹", "rs.", "rs", "inr"]) if (s.startsWith(sign)) s = s.slice(sign.length).trim();
  s = s.replaceAll(",", "").replaceAll(" ", "");
  const m = AMOUNT.exec(s);
  const word = m?.[2] ?? "";
  const scale = word === "" ? 1 : Object.hasOwn(SCALE, word) ? SCALE[word] : undefined; // never "constructor"
  if (!m || scale === undefined) return null;
  const found = Number(m[1]) * scale;
  return negative ? -found : found;
}

/** Whether `word` is how a scale word starts ("la" of lakh, "c" of crore): one being typed letter by letter. */
export const isScaleStart = (word: string) => word !== "" && Object.keys(SCALE).some((w) => w.startsWith(word));

const UNITS: [number, string][] = [
  [10_000_000, "crore"],
  [100_000, "lakh"],
  [1_000, "thousand"],
];
// two decimals at most, cut rather than rounded, so the words never say more than the amount is
const words = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2, roundingMode: "trunc" });

/** An amount in words, as a currency field says it under its box: "₹25 lakh", "₹2.5 crore", "₹50 thousand", and
 * "₹25" below ₹1,000. */
export function amountWords(n: number): string {
  const size = Math.abs(n);
  const [unit, name] = UNITS.find(([u]) => size >= u) ?? [1, ""];
  return `${n < 0 ? "-" : ""}₹${words.format(size / unit)}${name && ` ${name}`}`;
}

// --- units (issue 339): display only, the value stays a plain number ---------------------------

/** How each unit reads after a value: one, many (an abbreviation reads the same either way). */
const UNIT_WORDS: Readonly<Record<string, readonly [string, string]>> = {
  sq_ft: ["sq ft", "sq ft"],
  sq_m: ["sq m", "sq m"],
  acre: ["acre", "acres"],
  ft: ["ft", "ft"],
  m: ["m", "m"],
  km: ["km", "km"],
  kg: ["kg", "kg"],
  litre: ["litre", "litres"],
  days: ["day", "days"],
  months: ["month", "months"],
  years: ["year", "years"],
  people: ["person", "people"],
};

/** A unit as it reads after `n`: "month" for 1, "months" otherwise; one a later release adds reads as its name. */
export function unitWord(unit: string, n: number): string {
  const words = Object.hasOwn(UNIT_WORDS, unit) ? UNIT_WORDS[unit] : undefined;
  return words ? words[n === 1 ? 0 : 1] : unit.replaceAll("_", " ");
}

/** A measured number with its unit: "1,200 sq ft", "1 month", "3 years". */
export const unitText = (n: number, unit: string) => `${number(n)} ${unitWord(unit, n)}`;

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);

/** A value as text by its field's type (`x-zm-type`) and options; null when the type doesn't decide it, so the caller
 * draws it its own way. */
export function typedText(field: FieldSchema | undefined, value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  const label = (id: unknown) => field?.["x-zm-options"]?.find((o) => o.id === id)?.label;
  switch (field?.["x-zm-type"]) {
    case "currency":
      return typeof value === "number" ? currencyText(value) : null;
    case "percent":
      return typeof value === "number" ? percentText(value) : null;
    case "number":
    case "computed": {
      const unit = field?.["x-zm-unit"]; // without one the caller draws it, as before
      return typeof value === "number" && typeof unit === "string" ? unitText(value, unit) : null;
    }
    case "rating":
      return typeof value === "number" ? ratingText(value) : null;
    case "date_range":
      return isObject(value) ? rangeText(value) : null;
    case "address":
      return isObject(value) ? addressText(value as Address) : null;
    case "lookup": // a pick (S3-56): its label, else its id
      return isObject(value) ? String(value.label || value.id || "") || null : null;
    case "multi_select":
      return Array.isArray(value) ? value.map((id) => label(id) ?? String(id)).join(", ") : null;
    default:
      return null;
  }
}
