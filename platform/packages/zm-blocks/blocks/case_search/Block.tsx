// case_search draws with the design library: loaded through lazy.tsx only.
import { Group, Stack, Text } from "@mantine/core";
import { Backdrop, Ground, type BackdropKind, type DitherPattern } from "@zm/ui/kit";
import { useMemo } from "react";
import { useNavigate } from "react-router";
import { SiteCards } from "../../library/cards/SiteCard";
import { photoUrl } from "../../library/photos/files";
import { PhotoFiles } from "../../library/photos/photos";
import { casesSource, useFinder } from "../../library/search/finder";
import { SearchBlock } from "../../library/search/SearchBlock";
import type { SearchSettings } from "../../library/settings";
import { Failed, flowOf, Loading, stagesOf, useCases, type CaseRow } from "../../src/cases";
import type { AppUi, BlockProps } from "../../src/registry";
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
type Found = Omit<Props, "flow"> & { rows: CaseRow[]; flow: AppUi["flows"][number] };

/** case_search v1: the design library's search bar over a flow's cases, with its filters and what it finds. */
// ponytail: searched in the browser over GET /app/cases (the newest 500, as case_table); past that it says so
export function CaseSearch({ props, ui }: BlockProps) {
  const { flow: key, ...rest } = props as Props;
  const { stages, ground = "bold", behind = "flickering_grid", pattern } = rest;
  const flow = flowOf(ui, key);
  const cases = useCases(flow?.key);
  if (!flow) throw new Error("the release has no flow");
  const plural = flow.case_label_plural.toLowerCase();
  if (cases.isError) return <Failed message={`Couldn't load the ${plural}.`} onRetry={() => void cases.refetch()} />;
  if (cases.isPending) return <Loading />;
  // a case open in two stages at once belongs to both
  const rows = stages ? cases.data.rows.filter((c) => c.status === "open" && stagesOf(c).some((s) => stages.includes(s))) : cases.data.rows;
  if (rows.length === 0)
    return (
      <Ground on={ground} className="zl-one">
        <Backdrop kind={behind} pattern={pattern} />
        <h2 className="zl-title">{`No ${plural} ${cases.data.truncated ? `here among the newest ${cases.data.rows.length}` : stages ? "here" : "yet"}`}</h2>
        <StartButton flow={flow} />
      </Ground>
    );
  return (
    <Stack gap="sm">
      <PhotoFiles value={photoUrl}>
        <Search {...rest} rows={rows} flow={flow} />
      </PhotoFiles>
      {cases.data.truncated && (
        <Text size="xs" c="dimmed">
          {`Searches the newest ${cases.data.rows.length} ${plural}.`}
        </Text>
      )}
    </Stack>
  );
}

function Search({ rows, flow, layout, title, hint, filters, range, photos = "city", ground = "bold", behind, pattern, subtitle_fields: subtitle, detail_fields: details, most }: Found) {
  const navigate = useNavigate();
  const source = useMemo(() => casesSource(rows, flow, [...filters, ...(range ? [range] : [])]), [rows, flow, filters, range]);
  const finder = useFinder(source);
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
        onOpen={(r) => void navigate(`/app/cases/${encodeURIComponent(r.key)}`)}
        // one line lists the first few itself: people come to open one
        show={layout === "one_line" ? undefined : (found) => <SiteCards rows={found.flatMap((r) => byCode.get(r.key) ?? [])} flow={flow} settings={{ block: "site_cards", photos, subtitle, details, most }} />}
      />
    </>
  );
}
