// /dev/spotlight (dev server only): a Sites page whose top block is one big control. Its picks, the search and the
// filters narrow the KPI cards and the list below it together. A sample to agree on, not a block yet.
import { Group, Paper, Select, Text, UnstyledButton } from "@mantine/core";
import { KpiCard, kpiTemplate, type KpiData } from "@zm/blocks/kpis";
import { AppFrame, DataTable, Num, PageHeader, PRESETS, StatusPill, ZmProvider, type Column } from "@zm/ui";
import { Building2, ChartNoAxesColumn, House, Inbox, MapPin } from "lucide-react";
import { useMemo, useState } from "react";
import { FORMATS, SITES, STAGES, type Site } from "./spotlight/sites";
import { FilterBar, SplitBy, Spotlight, type Part, type Photo } from "./spotlight/Spotlight";

type Split = "city" | "format" | "stage";
type Picks = Record<Split, string | null>;
const SPLITS: { value: Split; label: string; all: string; options: readonly string[] }[] = [
  { value: "city", label: "City", all: "All cities", options: [...new Set(SITES.map((s) => s.city))].sort((a, b) => a.localeCompare(b)) },
  { value: "format", label: "Format", all: "All formats", options: FORMATS },
  { value: "stage", label: "Stage", all: "All stages", options: STAGES },
];
const NONE: Picks = { city: null, format: null, stage: null };
const PER_PAGE = 8;

const COLUMNS: Column<Site>[] = [
  { key: "name", header: "Site", sortValue: (s) => s.name, render: (s) => <Text size="sm" fw={600}>{s.name}</Text> },
  { key: "city", header: "City", sortValue: (s) => s.city },
  { key: "format", header: "Format", sortValue: (s) => s.format },
  { key: "stage", header: "Stage", sortValue: (s) => STAGES.findIndex((x) => x === s.stage), render: (s) => <StatusPill tone={s.stage === "Opened" ? "done" : s.overdue ? "warning" : "open"}>{s.overdue ? `${s.stage}, overdue` : s.stage}</StatusPill> },
  { key: "days", header: "Days in stage", align: "right", sortValue: (s) => s.days ?? -1, render: (s) => <Num value={s.days} /> },
  { key: "rent", header: "Rent / sq ft", align: "right", sortValue: (s) => s.rent, render: (s) => <Num value={s.rent} currency /> },
];

function SitesPage({ photos }: { photos: Record<string, Photo> }) {
  const [split, setSplit] = useState<Split>("city");
  const [picks, setPicks] = useState<Picks>(NONE);
  const [overdue, setOverdue] = useState(false);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const now = SPLITS.find((s) => s.value === split) ?? SPLITS[0];
  const change = (next: Partial<Picks>) => {
    setPicks((p) => ({ ...p, ...next }));
    setPage(1);
  };
  const flip = (stage: string) => change({ stage: picks.stage === stage ? null : stage });
  const flipOverdue = () => {
    setOverdue((o) => !o);
    setPage(1);
  };

  const view = useMemo(() => {
    const term = query.trim().toLowerCase();
    const says = (s: Site) => !term || `${s.name}, ${s.city} ${s.code}`.toLowerCase().includes(term);
    const holds = (s: Site, but: (Split | "overdue")[]) =>
      says(s) && (["city", "format", "stage"] as const).every((k) => but.includes(k) || !picks[k] || s[k] === picks[k]) && (but.includes("overdue") || !overdue || s.overdue);
    const groups = new Map<string, Site[]>();
    for (const s of SITES) groups.set(s[split], [...(groups.get(s[split]) ?? []), s]);
    const parts: Part[] = [...groups]
      .sort((a, b) => b[1].length - a[1].length)
      .map(([key, sites]) => ({
        key,
        // the open ones at the foot of the building
        items: sites.toSorted((a, b) => Number(a.stage === "Opened") - Number(b.stage === "Opened")).map((s) => ({ key: s.code, done: s.stage === "Opened", shown: holds(s, [split]) })),
        photo: split === "city" ? photos[key] : undefined,
      }));
    return {
      parts,
      rows: SITES.filter((s) => holds(s, [])),
      // the figures count what the stage and overdue buttons would show, so picking one doesn't empty the others
      base: SITES.filter((s) => holds(s, ["stage", "overdue"])),
    };
  }, [split, picks, overdue, query, photos]);

  const { base, rows, parts } = view;
  const count = (f: (s: Site) => boolean) => base.filter(f).length;
  const opened = count((s) => s.stage === "Opened");
  const waiting = base.filter((s) => s.stage === "Approval");
  const running = base.length - opened;
  const desks = [...new Set(waiting.map((s) => s.desk))].map((d) => ({ key: d, label: d, value: waiting.filter((s) => s.desk === d).length }));
  const cards: { key: string; data: KpiData; on: boolean; pick: () => void }[] = [
    { key: "awaiting_approval", data: { value: waiting.length, groups: desks }, on: picks.stage === "Approval", pick: () => flip("Approval") },
    { key: "cases_in_fit_out", data: { value: count((s) => s.stage === "Fit-out"), of: running }, on: picks.stage === "Fit-out", pick: () => flip("Fit-out") },
    { key: "overdue_cases", data: { value: count((s) => s.overdue), of: running }, on: overdue, pick: flipOverdue },
  ];
  const term = query.trim().toLowerCase();
  const any = !!(picks.city || picks.format || picks.stage || overdue || query);

  return (
    <div className="sp-page">
      <Spotlight
        title={`Sites by ${split}`}
        all={now?.all ?? ""}
        parts={parts}
        picked={picks[split]}
        onPick={(key) => change({ [split]: key })}
        by={<SplitBy value={split} options={SPLITS} onChange={(v) => setSplit(v as Split)} />}
        total={base.length}
        figures={[
          { key: "opened", label: "Opened", value: opened, on: picks.stage === "Opened", onPick: () => flip("Opened") },
          { key: "running", label: "On the way", value: running },
          { key: "overdue", label: "Overdue", value: count((s) => s.overdue), on: overdue, onPick: flipOverdue },
          { key: "rent", label: "Rent / sq ft", value: base.length ? Math.round(base.reduce((n, s) => n + s.rent, 0) / base.length) : null, currency: true },
        ]}
        progress={{ value: opened, of: base.length, text: `${opened} of ${base.length} opened` }}
      />
      <FilterBar
        query={query}
        onQuery={(q) => {
          setQuery(q);
          setPage(1);
        }}
        suggestions={[
          { group: "Cities", items: (SPLITS[0]?.options ?? []).filter((c) => c.toLowerCase().includes(term)) },
          { group: "Sites", items: SITES.filter((s) => `${s.name} ${s.code}`.toLowerCase().includes(term)).map((s) => `${s.name}, ${s.city}`) },
        ]}
        onSuggestion={(v) => {
          if (!SPLITS[0]?.options.includes(v)) return false;
          setSplit("city");
          change({ city: v });
          return true;
        }}
        selects={SPLITS.filter((s) => s.value !== split).map((s) => ({ key: s.value, label: s.all, options: [...s.options], value: picks[s.value], onPick: (v) => change({ [s.value]: v }) }))}
        overdue={overdue}
        onOverdue={flipOverdue}
        picked={picks[split]}
        onUnpick={() => change({ [split]: null })}
        shown={rows.length}
        total={SITES.length}
        onClear={
          any
            ? () => {
                change(NONE);
                setOverdue(false);
                setQuery("");
              }
            : null
        }
      />
      <div className="sp-kpis">
        {cards.map((c) => {
          const template = kpiTemplate(c.key);
          return (
            template && (
              <UnstyledButton key={c.key} aria-pressed={c.on} onClick={c.pick}>
                <KpiCard template={template} data={c.data} period={picks[split] ?? now?.all} play="always" opens />
              </UnstyledButton>
            )
          );
        })}
      </div>
      <Paper withBorder className="sp-list">
        <DataTable
          caption={picks[split] ? `Sites, ${picks[split]}` : "Sites"}
          columns={COLUMNS}
          rows={rows.slice((page - 1) * PER_PAGE, page * PER_PAGE)}
          rowKey={(s) => s.code}
          emptyText="No sites match. Clear a filter to see more."
          paging={{ page, total: rows.length, perPage: PER_PAGE, onPageChange: setPage }}
        />
      </Paper>
    </div>
  );
}

/** `photos`: the client's pictures by city. None on the dev server, so the town is drawn for every city. */
export default function DevSpotlight({ photos = {} }: { photos?: Record<string, Photo> }) {
  const [preset, setPreset] = useState("espresso");
  const look = PRESETS[preset];
  return (
    <ZmProvider look={{ theme: preset, accent: look?.defaultAccent, scheme: look?.overrides.scheme === "dark" ? "dark" : "light" }}>
      <AppFrame
        clientName="Matrix Retail"
        nav={[
          { key: "home", label: "Home", icon: House },
          { key: "sites", label: "Sites", icon: MapPin },
          { key: "work", label: "My work", icon: Inbox, badge: 4 },
          { key: "stores", label: "Stores", icon: Building2 },
          { key: "reports", label: "Reports", icon: ChartNoAxesColumn },
        ]}
        activeKey="sites"
        user={{ name: "Sample User" }}
      >
        <div className="sp-page">
          <Group justify="space-between" align="flex-end" gap="sm">
            <PageHeader title="Sites" description="A sample page with made-up sites." />
            <Select size="xs" w={150} label="Look" allowDeselect={false} value={preset} onChange={(v) => v && setPreset(v)} data={Object.values(PRESETS).map((p) => ({ value: p.key, label: p.label }))} />
          </Group>
          <SitesPage photos={photos} />
        </div>
      </AppFrame>
    </ZmProvider>
  );
}
