import { Group, SegmentedControl, SimpleGrid, Stack, UnstyledButton } from "@mantine/core";
import { useState } from "react";
import { useSearchParams } from "react-router";
import { Failed, kpiTileKey, kpiTileOf, tileKey, type KpiTile, type KpiValue, type KpiView, type Tile } from "../../src/cases";
import { isKpi, MetricCard, metricCols, useMetrics } from "../../src/metrics";
import type { BlockProps } from "../../src/registry";

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow?: string; tiles: (Tile | KpiTile)[]; view?: "tiles" | "cards" };

/** Whose cases the figures count, when the client's `kpi_scope` lets the user pick (`switchable`). */
function ScopeSwitch({ kpis, view, onChange }: { kpis: KpiValue[] | undefined; view: KpiView | undefined; onChange: (v: KpiView) => void }) {
  const switchable = kpis?.find((k) => k.scopes.length > 1);
  if (!switchable) return null;
  return (
    <Group justify="flex-end">
      <SegmentedControl
        size="xs"
        aria-label="Whose figures"
        value={view ?? switchable.scope}
        onChange={(v) => onChange(v as KpiView)}
        data={[
          { value: "mine", label: "Mine" },
          { value: "department", label: "Department" },
          { value: "client", label: "All" },
        ]}
      />
    </Group>
  );
}

/** kpi_strip v1 (S2-29, #94): counts over a flow's cases (within the `stages` of the page's
 * case_table over that flow); a tile picks (or clears) `?kpi=`, which filters that table to the
 * cases the tile counts. A `kpi` tile shows one of the release's KPIs (S3-41) and lists the cases it counts the same
 * way (issue 458), unless it counts days or the page has no such table; one the user may not see (its `visible_to`)
 * shows no tile. `view: cards` (v2, S3-40): the same figures, filtering nothing. */
// ponytail: counted in the browser from GET /app/cases, the request case_table makes anyway. It
// sends the newest 500, so past that a tile shows "N+" (at least N); a `kpi` tile is exact
export function KpiStrip({ props, ui, page }: BlockProps) {
  const { flow, tiles, view: look } = props as Props;
  const [params, setParams] = useSearchParams();
  const picked = params.get("kpi");
  const asked = kpiTileOf(picked);
  const shown = tiles.some((t) => isKpi(t) && t.kpi === asked?.kpi) ? asked : null; // this strip's, not another's
  const [view, setView] = useState<KpiView | undefined>(shown?.view); // a link's own
  const [seen, setSeen] = useState(picked);
  if (picked !== seen) {
    // a link followed while the page stays open: the table lists what it says, so the strip counts that
    setSeen(picked);
    if (shown) setView(shown.view);
  }
  const { metrics, kpis, failed } = useMetrics(ui, page, flow, tiles, view);
  if (failed) return <Failed message="Couldn't load the figures." onRetry={failed.retry} />;
  const pick = (key: string) =>
    setParams(
      (p) => {
        p.delete("stage"); // the tile takes over from the table's stage chips
        if (key === picked) p.delete("kpi");
        else p.set("kpi", key);
        return p;
      },
      { replace: true },
    );
  const switchView = (to: KpiView) => {
    setView(to);
    // a picked KPI lists the cases of the view it now counts
    if (shown) setParams((p) => (p.set("kpi", kpiTileKey(shown.kpi, to)), p), { replace: true });
  };
  return (
    <Stack gap="xs">
      <ScopeSwitch kpis={kpis} view={view} onChange={switchView} />
      <SimpleGrid type="container" cols={metricCols(metrics.length)}>
        {metrics.map((m, i) => {
          if (look === "cards" || (isKpi(m.tile) && !m.lists)) return <MetricCard key={i} metric={m} icon />;
          const key = isKpi(m.tile) ? kpiTileKey(m.tile.kpi, view) : tileKey(m.tile);
          return (
            <UnstyledButton key={i} aria-pressed={key === picked} onClick={() => pick(key)}>
              <MetricCard metric={m} icon on={key === picked} />
            </UnstyledButton>
          );
        })}
      </SimpleGrid>
    </Stack>
  );
}
