// case_chart draws with the design library: loaded through lazy.tsx only.
import { Stack, Text } from "@mantine/core";
import { Chart } from "../../library/charts/Chart";
import { REST } from "../../library/charts/data";
import { cityOf } from "../../library/photos/photos";
import type { ChartSettings } from "../../library/settings";
import { Failed, fieldOf, flowOf, isHidden, Loading, shortName, stagesOf, startFieldText, STATUS, useCases, useKpis, type CaseRow } from "../../src/cases";
import { over } from "../../src/metrics";
import type { AppUi, BlockProps } from "../../src/registry";
import { caseTrend, kpiTrend, type Measure } from "../trend_chart/trend";

type Look = Pick<ChartSettings, "tone" | "accent" | "fill" | "blend">;
/** `props` as manifest.json allows them (the renderer has already validated them): a `measure` over time, or cases `by`
 * something. */
type Props = Look & { flow?: string; title?: string } & (
    | { design: "skyline" | "line"; measure: Measure; months?: number; by?: never; count?: never }
    | { design: "ranked" | "map"; by: string; count?: "open" | "all"; measure?: never; months?: never }
  );
type Flow = AppUi["flows"][number];

/** The names a case counts under: each stage it is open in (a finished one: what became of it), its status, or a field's value; none when it is empty or hidden. */
function namesOf(c: CaseRow, by: string, flow: Flow): string[] {
  if (by === "stage" && c.status === "open") return stagesOf(c).flatMap((s) => (s ? [shortName(flow, s)] : []));
  if (by === "stage" || by === "status") return [STATUS[c.status][1]];
  const v = c.fields[by];
  return isHidden(c, by) || v === null || v === undefined || v === "" ? [] : [startFieldText(flow, by, v)];
}

const MOST = 8;
/** Cases per name, the most first; past eight the rest are one bar. On a map, one point per city whatever it is called. */
export function countBy(rows: CaseRow[], by: string, flow: Flow, map: boolean) {
  const n = new Map<string, number>();
  for (const c of rows) for (const name of namesOf(c, by, flow)) {
    const label = (map && cityOf(name)?.name) || name;
    n.set(label, (n.get(label) ?? 0) + 1);
  }
  const points = [...n].map(([label, value]) => ({ key: label, label, value })).sort((a, b) => b.value - a.value);
  if (map || points.length <= MOST) return points;
  const rest = points.slice(MOST - 1);
  return [...points.slice(0, MOST - 1), { key: REST, label: `${rest.length} others`, value: rest.reduce((sum, p) => sum + p.value, 0) }];
}

/** case_chart v1: a flow's cases in one of the design library's charts. */
// ponytail: counted in the browser from GET /app/cases (the newest 500), as trend_chart; past that it says so
export function CaseChart({ props, ui }: BlockProps) {
  const { flow: flowKey, title, design, measure, months = 12, by, count = "open", ...look } = props as Props;
  const flow = flowOf(ui, flowKey);
  const kpiKey = measure && "kpi" in measure ? measure.kpi : null;
  const cases = useCases(flow?.key, undefined, !kpiKey);
  const kpis = useKpis(kpiKey ? [kpiKey] : []);
  if (!flow) throw new Error("the release has no flow");
  const plural = flow.case_label_plural;
  const query = kpiKey ? kpis : cases;
  if (query.isError) return <Failed message="Couldn't load the chart." onRetry={() => void query.refetch()} />;
  if (query.isPending) return <Loading />;

  const kpi = kpis.data?.find((k) => k.key === kpiKey);
  if (kpiKey && !kpi) return null; // one the user may not see
  let named: string;
  let points;
  if (measure) {
    const trend = kpiKey ? kpiTrend(kpi, months, new Date()) : caseTrend(cases.data?.rows ?? [], measure, undefined, months, new Date());
    points = trend.total ? trend.points.map((p) => ({ key: p.month, label: p.month, value: p.done })) : [];
    const wide = over(kpi, plural.toLowerCase());
    named = kpi ? `${kpi.label}${wide ? ` (${wide})` : ""}` : "stage_done" in measure ? `${plural} through ${shortName(flow, measure.stage_done)}` : `${plural} opened`;
  } else {
    points = countBy((cases.data?.rows ?? []).filter((c) => count === "all" || c.status === "open"), by, flow, design === "map");
    const what = by === "stage" ? "stage" : by === "status" ? "status" : (fieldOf(flow, by)?.label ?? by).toLowerCase();
    named = `${count === "open" ? `Open ${plural.toLowerCase()}` : plural} by ${what}`;
  }
  return (
    <Stack gap="xs">
      <Chart settings={{ block: "chart", design, title: title ?? named, value_label: plural, ...look }} data={{ points }} />
      {!kpiKey && cases.data?.truncated && (
        <Text size="xs" c="dimmed">
          {`Counts the newest ${cases.data.rows.length} ${plural.toLowerCase()}.`}
        </Text>
      )}
    </Stack>
  );
}
