// What kpi_strip's tiles and welcome_hero's metric cards share (S3-40): a tile's default label, a
// KPI's change against the period before and whose cases it counts, the figures of a set of tiles,
// and the metric card that draws one.
import { Group, Paper, Skeleton, Text } from "@mantine/core";
import { Num } from "@zm/ui";
import { lazy, Suspense } from "react";
import { flowOf, inTableScope, inTile, tableStages, useCases, useKpis, type KpiTile, type KpiValue, type Tile } from "./cases";
import type { AppUi, UiPage } from "./registry";

type Flow = AppUi["flows"][number];

export const isKpi = (t: Tile | KpiTile): t is KpiTile => t.kind === "kpi";

/** A count tile's label: its own `label`, else one named after its kind and stage. */
export function tileLabel(t: Tile, flow: Flow): string {
  const at = t.stage && (flow.stages.find((s) => s.key === t.stage)?.name ?? t.stage);
  const named = {
    open_cases: at ? `In ${at}` : `Open ${flow.case_label.toLowerCase()}s`,
    in_stage: `In ${at}`,
    awaiting_me: at ? `Awaiting me in ${at}` : "Awaiting me",
    overdue: at ? `Overdue in ${at}` : "Overdue",
    done: at ? `Past ${at}` : "Completed",
  };
  return t.label ?? named[t.kind];
}

/** "+4 vs the period before" (days: one decimal); null without a previous value. */
export function change(k: KpiValue): string | null {
  if (k.previous == null) return null;
  const d = Math.round((k.value - k.previous) * 10) / 10;
  return `${d > 0 ? "+" : d < 0 ? "−" : "±"}${Math.abs(d)} vs the period before`;
}

/** Whose cases a figure wider than the user's own counts: "All sites", "Legal sites" (S3-41). */
export function over(kpi: KpiValue | undefined, cases: string): string | null {
  if (kpi?.scope === "client") return `All ${cases}`;
  if (kpi?.scope === "department") return `${kpi.departments.join(" & ")} ${cases}`;
  return null;
}

/** One figure as a metric card draws it. `value` undefined: still loading. */
export type Metric = {
  label: string;
  value: number | undefined;
  /** The count is a minimum (more cases than the API sends). */
  plus?: boolean;
  days?: boolean;
  /** Whose cases, when wider than the user's own. */
  wide?: string | null;
  delta?: string | null;
  /** One point per month or week, oldest first (a KPI with `per`). */
  series?: number[];
};

/** The figures of a set of tiles over a flow's cases (as kpi_strip counts them: within the page's
 * case_table's `stages`), and the client's KPIs for the `kpi` tiles; a KPI the user may not see
 * has no figure. One `GET /app/cases` and one `GET /app/kpis` at most, shared with the page. */
export function useMetrics(ui: AppUi, page: UiPage, flowKey: string | undefined, tiles: (Tile | KpiTile)[]) {
  const flow = flowOf(ui, flowKey);
  const keys = tiles.filter(isKpi).map((t) => t.kpi);
  const cases = useCases(flow?.key, undefined, tiles.some((t) => !isKpi(t)));
  const kpis = useKpis(keys);
  if (!flow) throw new Error("the release has no flow");
  const noun = `${flow.case_label.toLowerCase()}s`;
  const scope = tableStages(page, ui, flow);
  const scoped = cases.data?.rows.filter((c) => inTableScope(c, scope));
  const byKey = new Map(kpis.data?.map((k) => [k.key, k]));
  const metrics: Metric[] = tiles
    .filter((t) => !isKpi(t) || !kpis.data || byKey.has(t.kpi))
    .map((t) => {
      if (!isKpi(t)) {
        return { label: tileLabel(t, flow), value: scoped?.filter((c) => inTile(t, c, flow)).length, plus: cases.data?.truncated };
      }
      const k = byKey.get(t.kpi);
      return {
        label: t.label ?? k?.label ?? t.kpi,
        value: k?.value,
        days: k?.unit === "days",
        wide: over(k, noun),
        delta: k && change(k),
        series: k?.series.map((p) => p.value),
      };
    });
  const failed = cases.isError ? cases : kpis.isError ? kpis : null;
  return { metrics, failed: failed && { retry: () => void failed.refetch() } };
}

// @mantine/charts and recharts load only when a card has a series to draw (S3-40)
const LazySparkline = lazy(() => import("./sparkline"));

/** A metric card (Mantine UI's StatsGrid): the label, the figure (counted up; compact, e.g.
 * ₹1.2Cr, with the full value in its title), the change against the period before and a sparkline. */
export function MetricCard({ metric }: { metric: Metric }) {
  const { label, value, plus, days, wide, delta, series } = metric;
  return (
    <Paper withBorder p="md" h="100%">
      <Text span display="block" size="sm" c="dimmed">
        {label}
      </Text>
      {wide && (
        <Text span display="block" size="xs" c="dimmed">
          {wide}
        </Text>
      )}
      <Group justify="space-between" align="flex-end" wrap="nowrap" gap="xs">
        {value === undefined ? (
          <Skeleton height={32} width={64} mt={4} />
        ) : (
          <Text span display="block" fz="h2" fw={650}>
            <Num value={value} decimals={days ? 1 : 0} compact={!days} animate />
            {plus && "+"}
            {days && (
              <Text span size="sm" c="dimmed">
                {" "}
                days
              </Text>
            )}
          </Text>
        )}
        {series && series.length > 1 && (
          <Suspense fallback={null}>
            <LazySparkline data={series} />
          </Suspense>
        )}
      </Group>
      {delta && (
        <Text span display="block" size="xs" c="dimmed">
          {delta}
        </Text>
      )}
    </Paper>
  );
}
