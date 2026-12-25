// trend_chart draws with @mantine/charts (recharts): loaded through lazy.tsx, so a page without it
// never requests the chart chunk (S3-40).
import { AreaChart } from "@mantine/charts";
import "@mantine/charts/styles.css";
import { Group, Paper, SegmentedControl, Stack, Text, Title } from "@mantine/core";
import { TONE_COLORS } from "@zm/ui";
import { useState } from "react";
import { Failed, flowOf, Loading, useCases, useKpis } from "../../src/cases";
import { over } from "../../src/metrics";
import type { BlockProps } from "../../src/registry";
import { caseTrend, kpiTrend, type Measure, type Trend } from "./trend";

/** The planned series and the Today line: the look's neutral (theme.ts), not a colour of their own. */
const NEUTRAL = `${TONE_COLORS.neutral}.6`;

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow?: string; measure: Measure; planned_field?: string; ranges?: number[]; title?: string };

/** trend_chart v1 (S3-40): a flow's cases per month that finished a stage (or started), or a KPI's
 * monthly series; planned ones dashed into the months ahead, "Today" marked, a range toggle and a
 * text summary that says what the chart shows. */
export function TrendChart({ props, ui }: BlockProps) {
  const { flow: flowKey, measure, planned_field: plannedField, ranges = [3, 6, 12], title } = props as Props;
  // the flow the release's validation checks `measure` against: `flow`, else the first (as kpi_strip)
  const flow = flowOf(ui, flowKey);
  const kpiKey = "kpi" in measure ? measure.kpi : null;
  const cases = useCases(flow?.key, undefined, !kpiKey);
  const kpis = useKpis(kpiKey ? [kpiKey] : []);
  const sorted = [...ranges].sort((a, b) => b - a);
  const [months, setMonths] = useState(sorted[0] ?? 12);
  if (!flow) throw new Error("the release has no flow");

  const plural = flow.case_label_plural;
  const stage = "stage_done" in measure ? (flow.stages.find((s) => s.key === measure.stage_done)?.name ?? measure.stage_done) : null;
  const kpi = kpis.data?.find((k) => k.key === kpiKey);
  const heading = title ?? (stage ? `${plural} through ${stage}` : kpiKey ? (kpi?.label ?? kpiKey) : `${plural} opened`);
  // a KPI over more than the viewer's own cases says whose (ADR-002): "All sites"
  const wide = kpiKey ? over(kpi, plural.toLowerCase()) : null;
  const query = kpiKey ? kpis : cases;
  const now = new Date();

  let body;
  if (query.isError) body = <Failed message="Couldn't load the chart." onRetry={() => void query.refetch()} />;
  else if (query.isPending) body = <Loading />;
  else {
    const trend: Trend = kpiKey ? kpiTrend(kpi, months, now) : caseTrend(cases.data?.rows ?? [], measure, plannedField, months, now);
    const what = stage ? ` through ${stage}` : kpiKey ? "" : " opened";
    const summary =
      `${trend.total ?? "—"}${!kpiKey && cases.data?.truncated ? "+" : ""}${what} in the last ${months} months` +
      (plannedField && !kpiKey ? ` · ${trend.planned} planned` : "") +
      (wide ? ` · ${wide}` : "");
    const empty = !trend.total && trend.planned === 0;
    body = (
      <Stack gap="xs">
        {empty ? (
          <Text c="dimmed" size="sm" py="xl" ta="center">
            {`Nothing in the last ${months} months yet`}
          </Text>
        ) : (
          <div role="img" aria-label={`${heading}: ${summary}`}>
            <AreaChart
              h={220}
              data={trend.points}
              dataKey="month"
              curveType="monotone"
              connectNulls={false}
              withLegend={!!plannedField && !kpiKey}
              withGradient
              tickLine="none"
              series={[
                { name: "done", label: kpiKey ? heading : stage ? `Through ${stage}` : "Opened", color: "var(--mantine-color-anchor)" },
                ...(plannedField && !kpiKey ? [{ name: "planned", label: "Planned", color: NEUTRAL, strokeDasharray: "5 5" }] : []),
              ]}
              // whole cases have no halves on the axis
              yAxisProps={{ allowDecimals: false, width: 36 }}
              // "Today" is often the last month: its label sits left of the line (recharts calls that the right), and
              // a right margin keeps the chart's last tick inside the card on a phone
              areaChartProps={{ margin: { right: 16 } }}
              referenceLines={[{ x: trend.today, label: "Today", labelPosition: "insideTopRight", color: NEUTRAL }]}
            />
          </div>
        )}
        <Text size="sm" c="dimmed" data-testid="trend-summary">
          {summary}
        </Text>
      </Stack>
    );
  }

  return (
    <Paper withBorder p="md">
      <Stack gap="sm">
        <Group justify="space-between" gap="xs">
          <div>
            <Title order={3} size="h4">
              {heading}
            </Title>
            {wide && (
              <Text size="xs" c="dimmed">
                {wide}
              </Text>
            )}
          </div>
          {sorted.length > 1 && (
            <SegmentedControl
              size="xs"
              aria-label="Range"
              value={String(months)}
              onChange={(v) => setMonths(Number(v))}
              data={sorted.map((m) => ({ value: String(m), label: `${m} months` }))}
            />
          )}
        </Group>
        {body}
      </Stack>
    </Paper>
  );
}
