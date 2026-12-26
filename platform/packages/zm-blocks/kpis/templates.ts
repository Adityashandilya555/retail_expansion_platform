// The KPI template library: what each card is for, which drawing it takes and which KPIs it suits (templates.json, the
// same file the compiler and the agent read), and the choice of templates for a KPI of a release.
import type { DrawingName } from "./drawings";
import type { DrawingOptions, KpiData } from "./drawings/shared";
import library from "./templates.json";

/** A part of `KpiData` beyond the value. */
export type KpiNeed = "of" | "series" | "groups";
export type KpiTemplate = {
  key: string;
  /** One of the library's purposes. */
  purpose: string;
  /** For the agent: what the card answers. */
  description: string;
  /** `{case}`, `{cases}`, `{Case}`, `{Cases}` stand for the client's own word. */
  label: string;
  unit?: string;
  /** As `label`, and `{value}`, `{of}`, `{left}`, `{min}`, `{max}`, `{top}` (the largest group), `{at}`; left out when one is missing. */
  caption?: string;
  period?: string;
  icon: string;
  drawing: DrawingName;
  options?: DrawingOptions;
  format?: { currency?: boolean; decimals?: number; compact?: boolean };
  /** The KPI types (`Kpi.type` in workflow.json) it suits, the best first. */
  fits: string[];
  /** What its drawing can't do without. */
  needs: KpiNeed[];
  /** Whether more is good news, less is, or neither. */
  better?: "more" | "less";
  /** Made-up figures, for galleries and previews. */
  sample: KpiData & { delta?: number };
};
export type KpiPurpose = { key: string; label: string; description: string };

export const KPI_PURPOSES: KpiPurpose[] = library.purposes;
export const KPI_TEMPLATES = library.templates as unknown as KpiTemplate[];
export const kpiTemplate = (key: string): KpiTemplate | undefined => KPI_TEMPLATES.find((t) => t.key === key);

/** What the client calls its cases (`case_label`, `case_label_plural` of the flow). */
export type Nouns = { one: string; many: string };
const SITES: Nouns = { one: "site", many: "sites" };
const capital = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

export function words(text: string | undefined, { one, many }: Nouns = SITES): string | undefined {
  const [a, b] = [one.toLowerCase(), many.toLowerCase()];
  return text?.replaceAll("{case}", a).replaceAll("{cases}", b).replaceAll("{Case}", capital(a)).replaceAll("{Cases}", capital(b));
}

/** A template's caption with the figures in it; undefined when it speaks of one the data doesn't have. */
export function captionOf(template: KpiTemplate, data: KpiData, nouns?: Nouns): string | undefined {
  const groups = (data.groups ?? []).filter((g) => g.value !== null);
  const values = groups.map((g) => g.value as number);
  const known: Record<string, string | number | null | undefined> = {
    value: data.value,
    of: data.of,
    left: data.of != null && data.value !== null ? Math.max(data.of - data.value, 0) : null,
    min: values.length ? Math.min(...values) : null,
    max: values.length ? Math.max(...values) : null,
    top: groups.reduce<(typeof groups)[number] | undefined>((a, b) => (!a || (b.value as number) > (a.value as number) ? b : a), undefined)?.label ?? null,
    at: groups.find((g) => g.key === data.at)?.label,
  };
  let missing = false;
  const text = words(template.caption, nouns)?.replace(/\{(\w+)\}/g, (_, name: string) => {
    const v = known[name];
    if (v == null) missing = true;
    return typeof v === "number" ? v.toLocaleString() : String(v);
  });
  return missing ? undefined : text;
}

/** The part of a release's KPI (`Kpi` in workflow.json) the choice depends on. */
export type KpiShape = { type: string; by?: unknown; per?: string | null; of?: unknown };

/** The templates a KPI can take, the best first: those made for its type whose drawing has all it needs. */
export function templatesFor(kpi: KpiShape): KpiTemplate[] {
  const has: Record<KpiNeed, boolean> = { of: !!kpi.of, series: !!kpi.per, groups: !!kpi.by || kpi.type === "stage_duration" };
  return KPI_TEMPLATES.filter((t) => t.fits.includes(kpi.type) && t.needs.every((n) => has[n]))
    .map((t, i) => ({ t, rank: t.fits.indexOf(kpi.type) - t.needs.length + i / 1000 }))
    .sort((a, b) => a.rank - b.rank)
    .map(({ t }) => t);
}
