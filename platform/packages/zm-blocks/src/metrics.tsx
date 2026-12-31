// What kpi_strip's tiles and welcome_hero's metric cards share (S3-40): a tile's default label, a
// KPI's change against the period before and whose cases it counts, the figures of a set of tiles,
// and the metric card that draws one.
import { Box, Group, Paper, Skeleton, Text, ThemeIcon, UnstyledButton } from "@mantine/core";
import { unitWord } from "@zm/forms";
import { formatNum, Num, stageIcon, TONE_COLORS } from "@zm/ui";
import { ArrowDownRight, ArrowUpRight } from "lucide-react";
import { lazy, Suspense, useState, type ReactNode } from "react";
import { flowOf, inTableScope, inTile, shortName, tableOf, tableStages, useCases, useKpis, type KpiTile, type KpiValue, type KpiView, type Tile } from "./cases";
import type { AppUi, UiPage } from "./registry";

type Flow = AppUi["flows"][number];

export const isKpi = (t: Tile | KpiTile): t is KpiTile => t.kind === "kpi";

/** A count tile's label: its own `label`, else one named after its kind and stage. */
export function tileLabel(t: Tile, flow: Flow): string {
  const at = t.stage && shortName(flow, t.stage);
  const named = {
    open_cases: at ? `In ${at}` : `Open ${flow.case_label_plural.toLowerCase()}`,
    in_stage: `In ${at}`,
    awaiting_me: at ? `Awaiting me in ${at}` : "Awaiting me",
    overdue: at ? `Overdue in ${at}` : "Overdue",
    done: at ? `Past ${at}` : "Completed",
  };
  return t.label ?? named[t.kind];
}

/** What a count tile counts, in a sentence (a KPI says its own: `KpiValue.definition`). */
export function countsWhat(t: Tile, flow: Flow): string {
  const at = t.stage && shortName(flow, t.stage);
  const said = {
    open_cases: at ? `open in ${at} now` : "open now",
    in_stage: `in ${at} now`,
    awaiting_me: at ? `with a task in ${at} waiting for you` : "with a task waiting for you",
    overdue: `that have been in ${at || "a stage"} longer than its target`,
    done: at ? `past ${at}` : "that are completed",
  };
  return `${flow.case_label_plural} ${said[t.kind]}.`;
}

/** A change against the period before: "+4" (days: one decimal), which way, and whether that is good news. */
type Change = { text: string; up: boolean | null; good: boolean | null };
/** How a figure is written: short (₹6L, 12.5), an amount in the thousands in full (₹45,000, 1,250), days to one decimal. */
export function written(value: number, unit: KpiValue["unit"] | undefined) {
  const thousands = (unit === "currency" || unit === "number") && Math.abs(value) >= 1000 && Math.abs(value) < 100000;
  const decimals = unit === "days" ? 1 : thousands && !Number.isInteger(value) ? 2 : 0;
  return { currency: unit === "currency", decimals, compact: unit !== "days" && !thousands };
}

/** Null without a value or a previous one (an average of nothing is null). More finished is good, more days or more overdue isn't, and more open, or more of an
 * amount (issue 457), is neither. */
function change(k: KpiValue): Change | null {
  if (k.value == null || k.previous == null) return null;
  const amount = k.type === "sum" || k.type === "average";
  const to = amount ? 100 : 10; // an amount to the paisa, as the API rounds it
  const d = Math.round((k.value - k.previous) * to) / to;
  const size = amount ? formatNum(Math.abs(d), written(d, k.unit)) : Math.abs(d);
  const good = d === 0 || amount || k.type === "open" ? null : (k.type === "count") === d > 0;
  return { text: `${d > 0 ? "+" : d < 0 ? "−" : "±"}${size}${k.unit === "percent" ? " %" : ""}`, up: d === 0 ? null : d > 0, good };
}

/** Whose cases a figure wider than the user's own counts: "All sites", "Legal sites" (S3-41). */
export function over(kpi: KpiValue | undefined, cases: string): string | null {
  if (kpi?.scope === "client") return `All ${cases}`;
  if (kpi?.scope === "department") return `${kpi.departments.join(" & ")} ${cases}`;
  return null;
}

/** One figure as a metric card draws it. `value` undefined: still loading; null: there is none (an average of nothing). */
export type Metric = {
  label: string;
  value: number | null | undefined;
  /** The count is a minimum (more cases than the API sends). */
  plus?: boolean;
  /** What the figure is in; a plain number unless given. */
  unit?: KpiValue["unit"];
  /** The unit of a field it adds up, e.g. `sq_ft`. */
  fieldUnit?: string | null;
  /** The cases a count is part of: the open ones, or all of them for `done`; for a KPI with a `plan`, how many were planned. */
  of?: number;
  /** What there is to say under the figure: "Of 5 planned", or why there is none. */
  note?: string;
  /** What it means, in a sentence. */
  definition?: string;
  /** The cases a count tile counts (a KPI's come from the API, when they are asked for). */
  codes?: string[];
  /** The `stages` of the list it counts within: a case open in several is shown in one of these (issue 716). */
  within?: string[];
  /** The figure per department, status or option (a KPI with `by`, issue 457). */
  groups?: KpiValue["groups"];
  /** Whose cases, when wider than the user's own. */
  wide?: string | null;
  delta?: Change | null;
  /** One point per month or week, oldest first (a KPI with `per`). */
  series?: (number | null)[];
  /** An icon's name (the stages' set), for a card that shows one. */
  icon: string;
  /** The tile it draws. */
  tile: Tile | KpiTile;
  /** The flow whose cases it counts: a KPI's own, else its strip's (issue 750). */
  flow?: Flow;
  /** Over cases, not days, with a case_table of theirs on the page to list them (issue 458). */
  lists?: boolean;
};

// in_stage draws its stage's own icon when the client gave it one; open_cases the flow's, picked for what its cases are
const ICON: Record<Exclude<Tile["kind"], "open_cases">, string> = { in_stage: "map-pin", awaiting_me: "clipboard-check", overdue: "calendar", done: "badge-check" };
const tileIcon = (kind: Tile["kind"], flow: Flow) => (kind === "open_cases" ? flow.icon : ICON[kind]);

/** The figures of a set of tiles over a flow's cases (as kpi_strip counts them: within the page's
 * case_table's `stages`), and the client's KPIs for the `kpi` tiles; a KPI the user may not see
 * has no figure. One `GET /app/cases` and one `GET /app/kpis`, shared with the page; one more for each view that `own` gives a
 * KPI and the others don't have. `own`: a picked KPI counts the view its list shows, whatever the others count (issue 750). */
export function useMetrics(ui: AppUi, page: UiPage, flowKey: string | undefined, tiles: (Tile | KpiTile)[], view?: KpiView, own: ReadonlyMap<string, KpiView | undefined> = new Map()) {
  const flow = flowOf(ui, flowKey);
  const keys = tiles.filter(isKpi).map((t) => t.kpi);
  const cases = useCases(flow?.key, undefined, tiles.some((t) => !isKpi(t)));
  const viewOf = (key: string) => (own.has(key) ? own.get(key) : view);
  const shared = keys.filter((key) => viewOf(key) === view);
  const apart = (of: KpiView | undefined) => (of === view ? [] : keys.filter((key) => own.has(key) && own.get(key) === of));
  const asked = [
    { of: view, answer: useKpis(shared, view) },
    { of: undefined, answer: useKpis(apart(undefined)) },
    { of: "mine" as const, answer: useKpis(apart("mine"), "mine") },
    { of: "department" as const, answer: useKpis(apart("department"), "department") },
    { of: "client" as const, answer: useKpis(apart("client"), "client") },
  ];
  /** A KPI's answer in its view; the number it had stays until that is here. */
  const read = (key: string) => {
    const mine = asked.find((q) => q.of === viewOf(key))?.answer;
    const here = mine?.data?.find((k) => k.key === key);
    return { k: here ?? asked.flatMap((q) => q.answer.data ?? []).find((k) => k.key === key), unseen: !!mine?.data && !mine.isPlaceholderData && !here };
  };
  if (!flow) throw new Error("the release has no flow");
  const scope = tableStages(page, ui, flow);
  const scoped = cases.data?.rows.filter((c) => inTableScope(c, scope));
  const metrics: Metric[] = tiles
    .filter((t) => !isKpi(t) || !read(t.kpi).unseen)
    .map((t) => {
      if (!isKpi(t)) {
        const own = t.kind === "in_stage" ? flow.stages.find((s) => s.key === t.stage)?.icon : null;
        const whole = t.kind === "done" ? scoped : t.kind === "open_cases" ? undefined : scoped?.filter((c) => c.status === "open");
        const counted = scoped?.filter((c) => inTile(t, c));
        return { tile: t, flow, lists: !!tableOf(page, ui, flow.key), label: tileLabel(t, flow), definition: countsWhat(t, flow), codes: counted?.map((c) => c.code), within: scope, value: counted?.length, of: whole?.length, plus: cases.data?.truncated, icon: own ?? tileIcon(t.kind, flow) };
      }
      const { k } = read(t.kpi);
      // days over no case at all are no figure, not 0 days
      const about = ui.flows.find((f) => f.key === k?.flow) ?? flow;
      const noun = about.case_label_plural.toLowerCase();
      const empty = !!k && (k.value === null || (k.unit === "days" && k.counted === 0));
      return {
        tile: t,
        flow: about,
        label: t.label ?? k?.label ?? t.kpi,
        value: empty ? null : k?.value,
        of: k?.planned ?? undefined,
        note: empty ? `No ${noun} to measure` : k?.planned != null ? `Of ${k.planned} planned` : undefined,
        definition: k?.definition,
        unit: k?.unit,
        fieldUnit: k?.field_unit,
        groups: k?.groups,
        wide: over(k, noun),
        delta: k && change(k),
        series: k?.series.map((p) => p.value),
        icon: "flag",
        lists: !!k && k.unit !== "days" && !!tableOf(page, ui, about.key),
      };
    });
  const failed = [cases, ...asked.map((q) => q.answer)].find((q) => q.isError);
  return { metrics, kpis: asked.flatMap((q) => q.answer.data ?? []), failed: failed && { retry: () => void failed.refetch() } };
}

// what a card opens loads on the first click
const Sources = lazy(() => import("./Sources"));

/** A card that filters nothing opens what is behind its figure: what it means, and the cases it was worked out from. */
export function OpensSources({ metric, flow, view, children }: { metric: Metric; flow: Flow; view?: KpiView; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <UnstyledButton h="100%" w="100%" aria-haspopup="dialog" title={metric.definition || undefined} onClick={() => setOpen(true)}>
        {children}
      </UnstyledButton>
      {open && (
        <Suspense fallback={null}>
          <Sources metric={metric} flow={flow} view={view} onClose={() => setOpen(false)} />
        </Suspense>
      )}
    </>
  );
}

// @mantine/charts and recharts load only when a card has a series to draw (S3-40)
const LazySparkline = lazy(() => import("./sparkline"));

const iconOf = (name: string) => {
  const Icon = stageIcon(name);
  return <Icon size={16} aria-hidden />;
};
const TINT = { true: TONE_COLORS.success, false: TONE_COLORS.warning };

/** The word after a figure: "days", "%", "sq ft". */
export const wordOf = (value: number, unit?: Metric["unit"], fieldUnit?: string | null) => (unit === "days" ? "days" : unit === "percent" ? "%" : fieldUnit ? unitWord(fieldUnit, value) : null);

/** A figure in what it is in: 6, 55.0 days, ₹6L, 12.5 %, 1,250 sq ft; an em dash alone when there is none. */
function Figure({ value, unit, fieldUnit, headline = false }: { value: number | null; unit?: Metric["unit"]; fieldUnit?: string | null; headline?: boolean }) {
  if (value === null) return <Num value={null} {...(headline && { ff: "heading" as const })} />;
  const word = wordOf(value, unit, fieldUnit);
  return (
    <>
      <Num value={value} {...written(value, unit)} {...(headline && { animate: true, ff: "heading" as const })} />
      {word && (
        <Text span size="sm" fw={400} c="dimmed">
          {" "}
          {word}
        </Text>
      )}
    </>
  );
}

/** How many metric cards sit side by side, by the width they have (not the screen's): all of them (more than 4: half,
 * so two rows), two, or one. */
export const metricCols = (n: number) => ({ base: 1, "300px": Math.min(n, 2), "640px": Math.max(n > 4 ? Math.ceil(n / 2) : n, 1) });

/** A metric card (Mantine UI's StatsGrid): the label, the figure (counted up; compact, e.g. ₹1.2Cr, with the full
 * value in its title) beside its sparkline, and the change against the period before, coloured by whether it's good
 * news. `icon`: with its icon. `on`: picked (kpi_strip's tiles). All in spans: a tile is a button. */
export function MetricCard({ metric, icon = false, on = false }: { metric: Metric; icon?: boolean; on?: boolean }) {
  const { label, value, plus, unit, fieldUnit, groups, wide, delta, series, note } = metric;
  const Arrow = delta?.up ? ArrowUpRight : ArrowDownRight;
  const late = metric.tile.kind === "overdue" && !!value;
  return (
    <Paper
      component="span"
      display="block"
      withBorder
      p="md"
      h="100%"
      {...(on && { bg: "var(--mantine-primary-color-light)" })}
      style={on ? { borderColor: "var(--mantine-color-anchor)" } : undefined}
    >
      <Group component="span" justify="space-between" align="flex-start" wrap="nowrap" gap="xs">
        <span>
          <Text span display="block" size="sm" c={on ? "var(--mantine-primary-color-light-color)" : "dimmed"}>
            {label}
          </Text>
          {wide && (
            <Text span display="block" size="xs" c="dimmed">
              {wide}
            </Text>
          )}
        </span>
        {icon && (
          <ThemeIcon component="span" variant="light" size="md" color={late ? TONE_COLORS.warning : undefined}>
            {iconOf(metric.icon)}
          </ThemeIcon>
        )}
      </Group>
      {/* the sparkline takes what the figure leaves, on the same line: tiles side by side stay alike */}
      <Group component="span" justify="space-between" align="center" wrap="nowrap" gap="xs" mt={4}>
        {value === undefined ? (
          <Skeleton component="span" display="block" height={34} width={64} />
        ) : (
          <Text span display="block" fz="h2" fw={650} lh={1.3} style={{ whiteSpace: "nowrap" }}>
            <Figure value={value} unit={unit} fieldUnit={fieldUnit} headline />
            {plus && "+"}
          </Text>
        )}
        {series && series.filter((n) => n !== null).length > 1 && (
          <Box component="span" display="block" h={32} flex={1} miw={0} maw={180}>
            <Suspense fallback={null}>
              <LazySparkline data={series} />
            </Suspense>
          </Box>
        )}
      </Group>
      {note && (
        <Text span display="block" size="xs" c="dimmed" mt={4}>
          {note}
        </Text>
      )}
      {delta && (
        <Text span display="block" size="xs" c="dimmed" mt={4}>
          <Text span inherit fw={600} c={delta.good === null ? undefined : `var(--mantine-color-${TINT[`${delta.good}`]}-light-color)`}>
            {delta.up !== null && <Arrow size={14} aria-hidden style={{ verticalAlign: "-2px" }} />}
            {delta.text}
          </Text>
          {" vs the period before"}
        </Text>
      )}
      {!!groups?.length && (
        <Box component="span" display="block" role="list" aria-label={`${label}, split`} mt="xs">
          {groups.map((g) => (
            <Group component="span" key={g.key ?? ""} role="listitem" justify="space-between" wrap="nowrap" gap="xs">
              <Text span size="sm" c="dimmed" truncate title={g.label}>
                {g.label}
              </Text>
              <Text span size="sm" style={{ whiteSpace: "nowrap" }}>
                <Figure value={g.value} unit={unit} fieldUnit={fieldUnit} />
              </Text>
            </Group>
          ))}
        </Box>
      )}
    </Paper>
  );
}
