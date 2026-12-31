import { Group, SegmentedControl, SimpleGrid, Stack, Title, UnstyledButton } from "@mantine/core";
import type { Accent, KpiTone } from "@zm/ui";
import { lazy, Suspense, useId, useState } from "react";
import { Failed, flowOf, kpiTileKey, kpiTileOf, tileKey, type KpiTile, type KpiValue, type KpiView, type Tile } from "../../src/cases";
import { isKpi, MetricCard, metricCols, OpensSources, useMetrics, type Metric } from "../../src/metrics";
import { prefixesOn, prefixFor, usePicks, type Picks } from "../../src/address";
import type { BlockProps } from "../../src/registry";

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Designed = { card?: string; tone?: KpiTone; accent?: Accent };
type Props = { flow?: string; title?: string; tiles: ((Tile | KpiTile) & Designed)[]; view?: "tiles" | "cards" };

// the design library's KPI cards load only with a tile that names one
const DesignedCard = lazy(() => import("./DesignedCard"));

/** The library's cards need room for their drawing beside the figure: two side by side in a page's main column, four across the page. */
const designedCols = (n: number) => ({ base: 1, "496px": Math.min(n, 2), "1010px": Math.min(n, 4) });

/** A tile as it is asked for: one of the library's cards when it names one, else the plain metric card. */
function Card({ metric, noun, on, opens }: { metric: Metric; noun: string; on?: boolean; opens?: boolean }) {
  const { card, tone, accent } = metric.tile as Designed;
  const plain = <MetricCard metric={metric} icon on={on} />;
  if (!card) return plain;
  return (
    <Suspense fallback={plain}>
      <DesignedCard metric={metric} noun={noun} card={card} tone={tone} accent={accent} on={on} opens={opens} />
    </Suspense>
  );
}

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
 * case_table or case_search over that flow); a tile picks (or clears) `?kpi=`, which filters that list to the
 * cases the tile counts; without one it opens them. A `kpi` tile shows one of the release's KPIs (S3-41) and lists the cases it counts the same
 * way (issue 458), unless it counts days or the page has no such table; one the user may not see (its `visible_to`)
 * shows no tile. `view: cards` (v2, S3-40): the same figures, filtering nothing: a card opens the cases behind its figure. `title` (v3, issue 459) names the group. A tile's `card` (v4) draws it as one of the design library's. */
// ponytail: counted in the browser from GET /app/cases, the request case_table makes anyway. It
// sends the newest 500, so past that a tile shows "N+" (at least N); a `kpi` tile is exact
export function KpiStrip({ props, ui, page }: BlockProps) {
  const { flow, title, tiles, view: look } = props as Props;
  const headingId = useId();
  const picks = usePicks();
  // each list has a pick of its own (issue 750): the KPIs they show that are this strip's, not another's
  const listed = prefixesOn(page, ui).flatMap((list) => {
    const asked = kpiTileOf(picks.of(list).get("kpi"));
    return asked && tiles.some((t) => isKpi(t) && t.kpi === asked.kpi) ? [{ list, ...asked }] : [];
  });
  const [shown] = listed;
  const picked = listed.map((k) => k.list + kpiTileKey(k.kpi, k.view)).join(" ");
  const [view, setView] = useState<KpiView | undefined>(shown?.view); // a link's own
  const [seen, setSeen] = useState(picked);
  if (picked !== seen) {
    // a link followed while the page stays open: the table lists what it says, so the strip counts that
    setSeen(picked);
    if (shown) setView(shown.view);
  }
  // a link, or another strip, may show two lists in two views: a picked figure counts what its own list lists
  const own = new Map([...listed].reverse().map((k) => [k.kpi, k.view] as const));
  const viewOf = (kpi: string) => (own.has(kpi) ? own.get(kpi) : view);
  const { metrics, kpis, failed } = useMetrics(ui, page, flow, tiles, view, own);
  const shownFlow = flowOf(ui, flow);
  if (!shownFlow || failed) return <Failed message="Couldn't load the figures." onRetry={() => failed?.retry()} />;
  const pick = (list: string, key: string) => {
    const edit = (p: Picks) => {
      p.delete("stage"); // the tile takes over from the table's stage chips
      p.delete("state"); // and from a search's open or finished, which a count is about itself
      if (key === p.get("kpi")) p.delete("kpi");
      else p.set("kpi", key);
    };
    picks.change([{ list, edit }], true); // a step of its own: Back returns to the list as it was (issue 734)
  };
  const switchView = (to: KpiView) => {
    setView(to);
    // each picked KPI lists the cases of the view it now counts
    picks.change(listed.map((k) => ({ list: k.list, edit: (p) => p.set("kpi", kpiTileKey(k.kpi, to)) })));
  };
  const scopeSwitch = <ScopeSwitch kpis={kpis} view={view} onChange={switchView} />;
  const titled = !!title && metrics.length > 0; // no title over nothing: the user may see none of its KPIs
  return (
    <Stack gap="xs" component={titled ? "section" : "div"} aria-labelledby={titled ? headingId : undefined}>
      {titled ? (
        <Group justify="space-between" gap="xs">
          <Title order={2} size="h4" id={headingId}>
            {title}
          </Title>
          {scopeSwitch}
        </Group>
      ) : (
        scopeSwitch
      )}
      <SimpleGrid type="container" cols={metrics.some((m) => (m.tile as Designed).card) ? designedCols(metrics.length) : metricCols(metrics.length)}>
        {metrics.map((m, i) => {
          const about = m.flow ?? shownFlow;
          const noun = about.case_label_plural.toLowerCase();
          const list = prefixFor(page, ui, about.key);
          // nothing to filter: the card opens its cases
          if (look === "cards" || !m.lists || list === undefined)
            return (
              <OpensSources key={i} metric={m} flow={about} view={isKpi(m.tile) ? viewOf(m.tile.kpi) : view}>
                <Card metric={m} noun={noun} opens />
              </OpensSources>
            );
          const key = isKpi(m.tile) ? kpiTileKey(m.tile.kpi, viewOf(m.tile.kpi)) : tileKey(m.tile);
          const on = key === picks.of(list).get("kpi");
          return (
            <UnstyledButton key={i} h="100%" aria-pressed={on} onClick={() => pick(list, key)}>
              <Card metric={m} noun={noun} on={on} opens />
            </UnstyledButton>
          );
        })}
      </SimpleGrid>
    </Stack>
  );
}
