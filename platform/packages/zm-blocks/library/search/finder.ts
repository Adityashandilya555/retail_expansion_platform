// What a search looks through, and what it finds. One `Finder` per page: the search, its filters, the cards, charts and
// tables below it all read the same one, so a filter chosen anywhere filters everything.
import { formatNum } from "@zm/ui";
import { useMemo, useState } from "react";
import { filterValue, isHidden, shortName, stagesOf, startFieldText, STATUS, type CaseRow, type FlowOf } from "../../src/cases";
import { NOTHING_PICKED } from "../../src/kept";
import { cityOf } from "../photos/photos";

export type ChoiceField = { key: string; label: string; kind: "choice"; options: string[]; /** Its options are cities: they can show photos. */ place?: boolean; /** What each option is kept as, in a link: a stage's key, a choice's id. */ ids?: Map<string, string> };
export type NumberField = { key: string; label: string; kind: "number"; min: number; max: number; step: number; format?: { currency?: boolean; decimals?: number; compact?: boolean }; unit?: string };
export type SearchField = ChoiceField | NumberField;
export type SearchRow = { key: string; title: string; note?: string; side?: string; city?: string; /** Everything its words can match, in lower case. */ words: string; /** A list: it counts under each (a case in two stages at once). */ values: Record<string, string | number | string[] | undefined> };
export type SearchSource = { /** What a row is called: "site", "sites". */ one: string; many: string; fields: SearchField[]; rows: SearchRow[] };

export type SearchState = { words: string; picked: Record<string, string | undefined>; ranges: Record<string, [number, number] | undefined> };
export { NOTHING_PICKED };

const SMALL = new Set(["a", "and", "at", "for", "in", "of", "on", "the", "to", "with"]);
/** `sites`, `malls` and `ready` find "site", "mall" and "ready to open". */
const holds = (words: string, w: string) => words.includes(w) || (w.length > 3 && w.endsWith("s") && words.includes(w.slice(0, -1)));

/** Whether a row has this option. */
export const has = (r: SearchRow, key: string, option: string) => [r.values[key]].flat().includes(option);

/** The rows that match, leaving out one field's own filter when asked (to count its other options). */
export function found(source: SearchSource, state: SearchState, except?: string): SearchRow[] {
  const need = state.words.toLowerCase().split(/\s+/).filter((w) => w && !SMALL.has(w));
  return source.rows.filter(
    (r) =>
      need.every((w) => holds(r.words, w)) &&
      source.fields.every((f) => {
        if (f.key === except) return true;
        const picked = state.picked[f.key];
        if (f.kind === "choice") return !picked || has(r, f.key, picked);
        const v = r.values[f.key];
        const range = state.ranges[f.key];
        return !range || (typeof v === "number" && v >= range[0] && v <= range[1]);
      }),
  );
}
/** How many rows each option of a field would leave. */
export function tally(source: SearchSource, state: SearchState, key: string): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const r of found(source, state, key)) {
    for (const v of [r.values[key]].flat()) if (v !== undefined) counts[v] = (counts[v] ?? 0) + 1;
  }
  return counts;
}
export const countText = ({ one, many }: Pick<SearchSource, "one" | "many">, n: number) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
export const sayNumber = (f: NumberField, n: number) => `${formatNum(n, f.format)}${f.unit ? ` ${f.unit}` : ""}`;

export function useFinder(source: SearchSource, start: SearchState = NOTHING_PICKED) {
  const [state, setState] = useState(start);
  return useFinderOf(source, state, setState);
}
/** A finder whose state is kept elsewhere: `case_search` keeps it in the page's address. */
export function useFinderOf(source: SearchSource, state: SearchState, setState: (next: (was: SearchState) => SearchState) => void) {
  return useMemo(() => {
    const change = (next: Partial<SearchState>) => setState((s) => ({ ...s, ...next }));
    const put = (key: string, value: string | undefined) => setState((s) => ({ ...s, picked: { ...s.picked, [key]: value } }));
    return {
      source,
      state,
      rows: found(source, state),
      any: state.words !== "" || Object.values(state.picked).some(Boolean) || Object.values(state.ranges).some(Boolean),
      type: (words: string) => change({ words }),
      put,
      /** A suggestion taken: the words became a filter. */
      take: (key: string, value: string) => setState((s) => ({ ...s, words: "", picked: { ...s.picked, [key]: value } })),
      range: (key: string, value: [number, number] | undefined) => setState((s) => ({ ...s, ranges: { ...s.ranges, [key]: value } })),
      drop: (key: string) => setState((s) => ({ ...s, picked: { ...s.picked, [key]: undefined }, ranges: { ...s.ranges, [key]: undefined } })),
      clear: () => setState(() => NOTHING_PICKED),
    };
  }, [source, state, setState]);
}
export type Finder = ReturnType<typeof useFinder>;

const STEPS = [1, 2, 5, 10];
/** A round step that splits a range into 20 to 50 parts. */
function stepOf(span: number): number {
  const power = 10 ** Math.floor(Math.log10(Math.max(span, 1) / 25));
  return (STEPS.find((s) => span / (s * power) <= 50) ?? 10) * power;
}

/** A flow's cases as something to search: by stage, status and the fields named (start and step fields; a number becomes a
 * range). A value the person may not see is neither found nor counted. `asked`: what a link filters by (field, id): that field
 * is there, with that option, though the cases alone wouldn't make it a filter. */
export function casesSource(rows: CaseRow[], flow: NonNullable<FlowOf>, fields: string[] = [], asked: ReadonlyMap<string, string> = new Map()): SearchSource {
  // two stages may share a short name: then each goes by its full one; a name still shared gets the key too (issue 734)
  const apart = (names: [string, string][], other: (key: string) => string) => names.map(([key, name]): [string, string] => [key, names.filter(([, n]) => n === name).length > 1 ? other(key) : name]);
  const full = (key: string) => flow.stages.find((s) => s.key === key)?.name ?? key;
  const named = new Map(apart(apart(flow.stages.map((s) => [s.key, shortName(flow, s.key)]), full), (key) => `${full(key)} (${key})`));
  // a case that is over is in no stage: its status says what became of it
  const stages = (c: CaseRow) => (c.status === "open" ? stagesOf(c).flatMap((key) => (key ? [named.get(key) ?? shortName(flow, key)] : [])) : []);
  const known = fields.flatMap((key) => {
    const f = [...flow.start_fields, ...(flow.step_fields ?? [])].find((x) => x.key === key);
    return f ? [f] : [];
  });
  const textOf = (c: CaseRow, key: string) => {
    const v = c.fields[key];
    if (isHidden(c, key) || v === null || v === undefined || v === "") return undefined;
    return typeof v === "number" ? v : startFieldText(flow, key, v);
  };
  // each option of a field by what it is kept as: a record's id, a choice's. Two records of one name are two options, told
  // apart by their ids as the stages are, and one record renamed since is one
  const offered = new Map(
    known.map((f) => {
      const texts = new Map(rows.flatMap((c) => {
        const [text, id] = [textOf(c, f.key), filterValue(c.fields[f.key])];
        return typeof text === "string" && id !== null ? [[id, text] as const] : [];
      }));
      return [f.key, new Map(apart([...texts], (id) => `${texts.get(id)} (${id})`))] as const;
    }),
  );
  const valueOf = (c: CaseRow, key: string) => {
    const text = textOf(c, key);
    return typeof text === "string" ? (offered.get(key)?.get(filterValue(c.fields[key]) ?? "") ?? text) : text;
  };
  const made = rows.map((c): SearchRow => {
    const texts: SearchRow["values"] = { stage: stages(c), status: STATUS[c.status][1], ...Object.fromEntries(known.map((f) => [f.key, textOf(c, f.key)])) };
    const values: SearchRow["values"] = { ...texts, ...Object.fromEntries(known.map((f) => [f.key, valueOf(c, f.key)])) };
    const city = Object.values(texts).find((v) => typeof v === "string" && cityOf(v)) as string | undefined;
    const names = Object.values(texts).flat().filter((v) => typeof v === "string");
    return {
      key: c.code,
      title: c.title,
      note: known.flatMap((f) => (typeof texts[f.key] === "string" && texts[f.key] !== c.title ? [texts[f.key]] : [])).join(", "),
      side: stages(c).join(", ") || STATUS[c.status][1],
      city,
      words: [c.code, c.title, ...names, ...(cityOf(city)?.also ?? []), cityOf(city)?.state ?? ""].join(" ").toLowerCase(),
      values,
    };
  });
  const statusLabels = new Map<string, string>(Object.entries(STATUS).map(([key, [, label]]) => [key, label]));
  /** What each option is kept as; the one a link asks for goes by its own text when no case has it. */
  const ids = (key: string) => {
    const known = key === "status" ? statusLabels : (offered.get(key) ?? new Map<string, string>());
    const id = asked.get(key);
    return id === undefined || known.has(id) ? known : new Map([...known, [id, startFieldText(flow, key, id)] as const]);
  };
  const options = (key: string) => {
    const linked = ids(key).get(asked.get(key) ?? "");
    // last, and only when no case has it: a chip pressed stays where it is
    return [...new Set([...made.flatMap((r) => (typeof r.values[key] === "string" ? [r.values[key]] : [])), ...(linked === undefined ? [] : [linked])])];
  };
  const inOrder = [...named.values()].filter((s) => made.some((r) => has(r, "stage", s)));
  return {
    one: flow.case_label.toLowerCase(),
    many: (flow.case_label_plural ?? `${flow.case_label}s`).toLowerCase(),
    rows: made,
    fields: [
      ...known.flatMap((f): SearchField[] => {
        const numbers = made.flatMap((r) => (typeof r.values[f.key] === "number" ? [r.values[f.key] as number] : []));
        if (numbers.length > 0) {
          const [lo, hi] = [Math.min(...numbers), Math.max(...numbers)];
          const step = stepOf(hi - lo);
          return [{ key: f.key, label: f.label, kind: "number", min: Math.floor(lo / step) * step, max: Math.max(Math.ceil(hi / step) * step, lo + step), step, ...(f.type === "currency" && { format: { currency: true } }), ...(f.unit && { unit: f.unit }) }];
        }
        const all = options(f.key);
        const place = all.some((o) => cityOf(o));
        // a field that names each case ("Site name") is searched by its words, not a filter
        return asked.has(f.key) || (all.length > 1 && all.length < Math.max(8, rows.length * 0.6)) ? [{ key: f.key, label: f.label, kind: "choice", options: [...all].sort((a, b) => a.localeCompare(b)), ids: ids(f.key), ...(place && { place }) }] : [];
      }),
      { key: "stage", label: "Stage", kind: "choice", options: inOrder, ids: named },
      ...(asked.has("status") || options("status").length > 1 ? [{ key: "status", label: "Status", kind: "choice" as const, options: options("status"), ids: ids("status") }] : []),
    ],
  };
}
