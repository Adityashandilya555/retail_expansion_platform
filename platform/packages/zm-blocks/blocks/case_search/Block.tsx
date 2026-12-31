// case_search draws with the design library: loaded through lazy.tsx only.
import { Button, Group, Stack, Text } from "@mantine/core";
import { Backdrop, Ground, type BackdropKind, type DitherPattern } from "@zm/ui/kit";
import { X } from "lucide-react";
import { useMemo } from "react";
import { useNavigate } from "react-router";
import { SiteCards } from "../../library/cards/SiteCard";
import { photoUrl } from "../../library/photos/files";
import { PhotoFiles } from "../../library/photos/photos";
import { casesSource, useFinderOf } from "../../library/search/finder";
import { SearchBlock } from "../../library/search/SearchBlock";
import type { SearchSettings } from "../../library/settings";
import { prefixOf, usePicks } from "../../src/address";
import { Failed, flowOf, inTableScope, inTile, kpiTileKey, kpiTileOf, Loading, stagesOf, stillLoads, tileKey, tileOf, useCases, useKpis, type CaseRow, type KpiTile, type Tile } from "../../src/cases";
import { isKpi, tileLabel } from "../../src/metrics";
import { nameOf, useKept } from "../../src/kept";
import type { AppUi, BlockProps, UiPage } from "../../src/registry";
import { StartButton } from "../../src/StartButton";

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = {
  flow?: string;
  layout: "one_line" | "photo_search" | "filter_rail";
  title?: string;
  hint?: string;
  filters: string[];
  range?: string;
  stages?: string[];
  photos?: "city" | "none";
  ground?: "bold" | "light";
  behind?: BackdropKind;
  pattern?: DitherPattern;
  subtitle_fields?: string[];
  detail_fields?: string[];
  most?: number;
};
type Found = Omit<Props, "flow"> & { rows: CaseRow[]; /** The cases a number pressed on the page counts; undefined: none is. */ counted?: ReadonlySet<string>; flow: AppUi["flows"][number]; prefix: string };

/** What a strip of the page calls the number pressed, when it gives it a name of its own. A count is its strip's flow's; a KPI
 * has a flow itself. */
function nameOnPage(page: UiPage, ui: AppUi, flow: string, key: string): string | undefined {
  const strips = Object.values(page.regions ?? {}).flat().flatMap((ref) => (ref.block === "kpi_strip" ? [ref.props as { flow?: string; tiles: (Tile | KpiTile)[] }] : []));
  return strips.flatMap((s) => s.tiles.filter((t) => isKpi(t) || flowOf(ui, s.flow)?.key === flow)).find((t) => (isKpi(t) ? kpiTileKey(t.kpi) : tileKey(t)) === key)?.label;
}

/** case_search v1: the design library's search bar over a flow's cases, with its filters and what it finds. Its words and
 * filters are in the page's address (issue 734, `src/kept.ts`). A number pressed on the page (`?kpi=`) keeps it to the cases it
 * counts, as it does a case_table: a chip says which, and the filters narrow those. */
// ponytail: searched in the browser over GET /app/cases (the newest 500, as case_table); past that it says so
export function CaseSearch({ props, ui, page }: BlockProps) {
  const { flow: key, ...rest } = props as Props;
  const { stages, ground = "bold", behind = "flickering_grid", pattern } = rest;
  const flow = flowOf(ui, key);
  const cases = useCases(flow?.key);
  const picks = usePicks();
  const prefix = prefixOf(page, ui, props);
  const pressed = picks.of(prefix).get("kpi");
  const [tile, asked] = [tileOf(pressed), kpiTileOf(pressed)];
  const kpis = useKpis(asked ? [asked.kpi] : [], asked?.view, true);
  if (!flow) throw new Error("the release has no flow");
  const plural = flow.case_label_plural.toLowerCase();
  if (cases.isError) return <Failed message={`Couldn't load the ${plural}.`} onRetry={() => void cases.refetch()} />;
  if (asked && kpis.isError) return <Failed message={`Couldn't load the ${plural}.`} onRetry={() => void kpis.refetch()} />;
  if (cases.isPending || (asked && stillLoads(kpis, asked.kpi))) return <Loading />;
  // a KPI the user may not see, one in days or one of another flow filters nothing, as in case_table
  const kpi = asked && kpis.data?.find((k) => k.key === asked.kpi && k.cases && (!k.flow || k.flow === flow.key));
  // a case open in two stages at once belongs to both
  const rows = stages ? cases.data.rows.filter((c) => c.status === "open" && stagesOf(c).some((s) => stages.includes(s))) : cases.data.rows;
  const listed = new Set(kpi ? kpi.cases : []);
  const all = cases.data.rows.filter((c) => inTableScope(c, stages)); // a number counts finished ones of these stages too
  const counted = tile ? all.filter((c) => inTile(tile, c)) : kpi ? all.filter((c) => listed.has(c.code)) : undefined;
  const elsewhere = kpi && counted ? listed.size + kpi.others - counted.length : 0;
  const label = tile ? (nameOnPage(page, ui, flow.key, tileKey(tile)) ?? tileLabel(tile, flow)) : kpi && (nameOnPage(page, ui, flow.key, kpiTileKey(kpi.key)) ?? kpi.label);
  if (rows.length === 0 && !counted)
    return (
      <Ground on={ground} className="zl-one">
        <Backdrop kind={behind} pattern={pattern} />
        <h2 className="zl-title">{`No ${plural} ${cases.data.truncated ? `here among the newest ${cases.data.rows.length}` : stages ? "here" : "yet"}`}</h2>
        <StartButton flow={flow} />
      </Ground>
    );
  return (
    <Stack gap="sm">
      {counted && (
        <Group gap="xs">
          <Button
            size="compact-sm"
            variant="light"
            rightSection={<X size={14} aria-hidden />}
            aria-label={`Remove ${label}`}
            onClick={() => picks.change([{ list: prefix, edit: (p) => p.delete("kpi") }], true)}
          >
            {label}
          </Button>
          {elsewhere > 0 && (
            <Text size="xs" c="dimmed">
              {elsewhere === 1 ? `1 more ${flow.case_label.toLowerCase()} is counted, but isn't in this list.` : `${elsewhere} more ${plural} are counted, but aren't in this list.`}
            </Text>
          )}
        </Group>
      )}
      <PhotoFiles value={photoUrl}>
        <Search {...rest} rows={counted ? all : rows} counted={counted && new Set(counted.map((c) => c.code))} flow={flow} prefix={prefix} />
      </PhotoFiles>
      {cases.data.truncated && (
        <Text size="xs" c="dimmed">
          {`Searches the newest ${cases.data.rows.length} ${plural}.`}
        </Text>
      )}
    </Stack>
  );
}

function Search({ rows, counted, prefix, flow, layout, title, hint, filters, range, photos = "city", ground = "bold", behind, pattern, subtitle_fields: subtitle, detail_fields: details, most }: Found) {
  const navigate = useNavigate();
  const picks = usePicks().of(prefix);
  const said = JSON.stringify([...filters, ...(range ? [range] : [])].map((key) => [key, picks.get(nameOf(key))]));
  const source = useMemo(() => {
    const offered = JSON.parse(said) as [string, string | null][];
    const made = casesSource(rows, flow, offered.map(([key]) => key), new Map(offered.flatMap(([key, id]) => (id ? [[key, id] as const] : []))));
    // a link filters by what this search offers, as a table's: nothing would show, or clear, another filter
    return { ...made, fields: made.fields.filter((f) => offered.some(([key]) => key === f.key)) };
  }, [rows, flow, said]);
  const [state, setState, save] = useKept(prefix, source);
  const within = counted ? { ...source, rows: source.rows.filter((r) => counted.has(r.key)) } : source;
  const finder = useFinderOf(within, state, setState);
  const byCode = useMemo(() => new Map(rows.map((c) => [c.code, c])), [rows]);
  const settings: SearchSettings = { block: "search", layout, title, hint, filters, range, photos, style: ground, background: behind, pattern };
  return (
    <>
      {flow.start_form && (
        <Group justify="flex-end">
          <StartButton flow={flow} />
        </Group>
      )}
      <SearchBlock
        settings={settings}
        finder={finder}
        onOpen={(r) => {
          save();
          void navigate(`/app/cases/${encodeURIComponent(r.key)}`);
        }}
        // one line lists the first few itself: people come to open one
        show={layout === "one_line" ? undefined : (found) => <SiteCards rows={found.flatMap((r) => byCode.get(r.key) ?? [])} flow={flow} settings={{ block: "site_cards", photos, subtitle, details, most }} />}
      />
    </>
  );
}
