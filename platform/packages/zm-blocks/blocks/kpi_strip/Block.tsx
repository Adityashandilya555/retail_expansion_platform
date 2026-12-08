import { Group, Paper, SegmentedControl, SimpleGrid, Stack, Text, UnstyledButton } from "@mantine/core";
import { useState } from "react";
import { Num } from "@zm/ui";
import { useSearchParams } from "react-router";
import {
  Failed,
  flowOf,
  inTableScope,
  inTile,
  tableStages,
  tileKey,
  useCases,
  useKpis,
  type KpiTile,
  type KpiValue,
  type KpiView,
  type Tile,
} from "../../src/cases";
import type { BlockProps } from "../../src/registry";

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow?: string; tiles: (Tile | KpiTile)[] };

const isKpi = (t: Tile | KpiTile): t is KpiTile => t.kind === "kpi";

/** "+4 vs the period before" (days: one decimal); null without a previous value. */
function change(k: KpiValue): string | null {
  if (k.previous == null) return null;
  const d = Math.round((k.value - k.previous) * 10) / 10;
  return `${d > 0 ? "+" : d < 0 ? "−" : "±"}${Math.abs(d)} vs the period before`;
}

/** Whose cases a figure wider than the user's own counts: "All sites", "Legal sites" (S3-41). */
function over(kpi: KpiValue | undefined, cases: string): string | null {
  if (kpi?.scope === "client") return `All ${cases}`;
  if (kpi?.scope === "department") return `${kpi.departments.join(" & ")} ${cases}`;
  return null;
}

/** A tile with one of the client's KPIs (S3-41), from `GET /app/kpis`: its number, its unit, and
 * its change against the period before when the KPI compares; whose cases it counts when wider
 * than the user's own. It filters nothing. A KPI the user may not see (its `visible_to`) shows no
 * tile. */
function KpiCard({ tile, kpi, cases }: { tile: KpiTile; kpi: KpiValue | undefined; cases: string }) {
  const delta = kpi && change(kpi);
  const wide = over(kpi, cases);
  return (
    <Paper withBorder p="md">
      <Text span display="block" size="sm" c="dimmed">
        {tile.label ?? kpi?.label ?? tile.kpi}
      </Text>
      {wide && (
        <Text span display="block" size="xs" c="dimmed">
          {wide}
        </Text>
      )}
      <Text span display="block" fz="h2" fw={650}>
        <Num value={kpi?.value} decimals={kpi?.unit === "days" ? 1 : 0} />
        {kpi?.unit === "days" && (
          <Text span size="sm" c="dimmed">
            {" "}
            days
          </Text>
        )}
      </Text>
      {delta && (
        <Text span display="block" size="xs" c="dimmed">
          {delta}
        </Text>
      )}
    </Paper>
  );
}

/** kpi_strip v1 (S2-29, #94): counts over a flow's cases (within the `stages` of the page's
 * case_table over that flow); a tile picks (or clears) `?kpi=`, which filters that table to the
 * cases the tile counts. A `kpi` tile shows one of the release's KPIs instead (S3-41). */
export function KpiStrip({ props, ui, page }: BlockProps) {
  const { flow: flowKey, tiles: all } = props as Props;
  const flow = flowOf(ui, flowKey);
  const keys = all.filter(isKpi).map((t) => t.kpi);
  const counted = all.some((t) => !isKpi(t));
  // ponytail: counted in the browser from GET /app/cases, the request case_table makes anyway. It
  // sends the newest 500, so past that a tile shows "N+" (at least N); a `kpi` tile is exact
  const cases = useCases(flow?.key, undefined, counted);
  const [view, setView] = useState<KpiView | undefined>(undefined);
  const kpis = useKpis(keys, view);
  const [params, setParams] = useSearchParams();
  if (!flow) throw new Error("the release has no flow");
  if (cases.isError) return <Failed message="Couldn't load the counts." onRetry={() => void cases.refetch()} />;
  if (kpis.isError) return <Failed message="Couldn't load the figures." onRetry={() => void kpis.refetch()} />;

  const label = (t: Tile) => {
    const at = t.stage && (flow.stages.find((s) => s.key === t.stage)?.name ?? t.stage);
    const named = {
      open_cases: at ? `In ${at}` : `Open ${flow.case_label.toLowerCase()}s`,
      in_stage: `In ${at}`,
      awaiting_me: at ? `Awaiting me in ${at}` : "Awaiting me",
      overdue: at ? `Overdue in ${at}` : "Overdue",
      done: at ? `Past ${at}` : "Completed",
    };
    return t.label ?? named[t.kind];
  };
  const picked = params.get("kpi");
  // counted within the page's case_table's `stages`, so a picked tile's count is the rows it shows
  const scope = tableStages(page, ui, flow);
  const scoped = cases.data?.rows.filter((c) => inTableScope(c, scope));
  const byKey = new Map(kpis.data?.map((k) => [k.key, k]));
  // the API leaves out what the user may not see: those tiles go once it has answered
  const tiles = all.filter((t) => !isKpi(t) || !kpis.data || byKey.has(t.kpi));
  // the client's `kpi_scope` is `switchable`: the user picks whose cases the figures count
  const switchable = kpis.data?.find((k) => k.scopes.length > 1);
  const noun = `${flow.case_label.toLowerCase()}s`;
  const grid = (
    <SimpleGrid cols={{ base: 2, sm: Math.max(tiles.length, 1) }}>
      {tiles.map((t, i) => {
        if (isKpi(t)) return <KpiCard key={i} tile={t} kpi={byKey.get(t.kpi)} cases={noun} />;
        const key = tileKey(t);
        const on = key === picked;
        return (
          <UnstyledButton
            key={i}
            aria-pressed={on}
            onClick={() =>
              setParams(
                (p) => {
                  p.delete("stage"); // the tile takes over from the table's stage chips
                  if (on) p.delete("kpi");
                  else p.set("kpi", key);
                  return p;
                },
                { replace: true },
              )
            }
          >
            <Paper component="span" display="block" withBorder p="md" bg={on ? "var(--mantine-primary-color-light)" : undefined}>
              <Text span display="block" size="sm" c={on ? "var(--mantine-primary-color-light-color)" : "dimmed"}>
                {label(t)}
              </Text>
              <Text span display="block" fz="h2" fw={650}>
                <Num value={scoped?.filter((c) => inTile(t, c, flow)).length} animate />
                {cases.data?.truncated && "+"}
              </Text>
            </Paper>
          </UnstyledButton>
        );
      })}
    </SimpleGrid>
  );
  if (!switchable) return grid;
  return (
    <Stack gap="xs">
      <Group justify="flex-end">
        <SegmentedControl
          size="xs"
          aria-label="Whose figures"
          value={view ?? switchable.scope}
          onChange={(v) => setView(v as KpiView)}
          data={[
            { value: "mine", label: "Mine" },
            { value: "department", label: "Department" },
            { value: "client", label: "All" },
          ]}
        />
      </Group>
      {grid}
    </Stack>
  );
}
