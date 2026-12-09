// trend_chart draws with @mantine/charts (recharts): loaded through lazy.tsx, so a page without it
// never requests the chart chunk (S3-40).
import { AreaChart } from "@mantine/charts";
import "@mantine/charts/styles.css";
import { Group, Paper, SegmentedControl, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";
import { Failed, flowOf, Loading, useCases, useKpis } from "../../src/cases";
import type { BlockProps } from "../../src/registry";
import { caseTrend, kpiTrend, type Measure, type Trend } from "./trend";

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow?: string; measure: Measure; planned_field?: string; ranges?: number[]; title?: string };

/** trend_chart v1 (S3-40): a flow's cases per month that finished a stage (or started), or a KPI's
 * monthly series; planned ones dashed into the months ahead, "Today" marked, a range toggle and a
 * text summary that says what the chart shows. */
export function TrendChart({ props, ui, page }: BlockProps) {
  const { flow: flowKey, measure, planned_field: plannedField, ranges = [3, 6, 12], title } = props as Props;
  const flow = flowOf(ui, flowKey ?? page.flow);
  const kpiKey = "kpi" in measure ? measure.kpi : null;
  const cases = useCases(flow?.key, undefined, !kpiKey);
  const kpis = useKpis(kpiKey ? [kpiKey] : []);
  const sorted = [...ranges].sort((a, b) => b - a);
  const [months, setMonths] = useState(sorted[0] ?? 12);
  if (!flow) throw new Error("the release has no flow");

  const plural = `${flow.case_label}s`;
  const stage = "stage_done" in measure ? (flow.stages.find((s) => s.key === measure.stage_done)?.name ?? measure.stage_done) : null;
  const kpi = kpis.data?.find((k) => k.key === kpiKey);
  const heading = title ?? (stage ? `${plural} through ${stage}` : kpiKey ? (kpi?.label ?? kpiKey) : `${plural} opened`);
  const query = kpiKey ? kpis : cases;
  const now = new Date();

  let body;
  if (query.isError) body = <Failed message="Couldn't load the chart." onRetry={() => void query.refetch()} />;
  else if (query.isPending) body = <Loading />;
  else {
    const trend: Trend = kpiKey ? kpiTrend(kpi, months, now) : caseTrend(cases.data?.rows ?? [], measure, plannedField, months, now);
    const what = stage ? ` through ${stage}` : kpiKey ? "" : " opened";
    const summary =
      `${trend.total}${!kpiKey && cases.data?.truncated ? "+" : ""}${what} in the last ${months} months` +
      (plannedField && !kpiKey ? ` · ${trend.planned} planned` : "");
    const empty = trend.total === 0 && trend.planned === 0;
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
              gridAxis="y"
              series={[
                { name: "done", label: kpiKey ? heading : stage ? `Through ${stage}` : "Opened", color: "var(--mantine-primary-color-filled)" },
                ...(plannedField && !kpiKey ? [{ name: "planned", label: "Planned", color: "gray.6", strokeDasharray: "5 5" }] : []),
              ]}
              // "Today" is often the last month: its label sits left of the line, and a right margin keeps the
              // chart's top layer (labels, last tick) inside the card on a phone
              areaChartProps={{ margin: { right: 16 } }}
              referenceLines={[{ x: trend.today, label: "Today", labelPosition: "insideTopLeft", color: "gray.6" }]}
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
          <Title order={3} size="h4">
            {heading}
          </Title>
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
