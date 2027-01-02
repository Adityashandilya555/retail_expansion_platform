import { Chip, Group, MultiSelect, ScrollArea, SegmentedControl, Select, Stack, Tabs, Text, TextInput, VisuallyHidden } from "@mantine/core";
import { CountPill, DataTable, Num, StageTracker, StatusPill, type Column } from "@zm/ui";
import { lazy, Suspense, useState } from "react";
import { useNavigate } from "react-router";
import {
  filterParam,
  filterValue,
  CaseCode,
  ageStage,
  CaseStatus,
  currentStage,
  daysSince,
  DEFAULT_TABS,
  fieldOf,
  FieldValue,
  flowOf,
  type FlowOf,
  HiddenValue,
  holderText,
  inTableScope,
  inTile,
  kpiTileOf,
  isHidden,
  LEVELS,
  Loading,
  PRIORITY,
  PriorityMark,
  shortName,
  stagesOf,
  startFieldText,
  stillLoads,
  tileKey,
  businessStatuses,
  tileOf,
  trackerStages,
  useCases,
  useKpis,
  type CaseRow,
  type Tab,
} from "../../src/cases";
import { prefixOf, usePicks, type Picks } from "../../src/address";
import { useKept, WORDS } from "../../src/kept";
import type { BlockProps } from "../../src/registry";
import { StartCase } from "../../src/StartCase";

// the cards view (S3-40) loads only when a page asks for it
const CaseCards = lazy(() => import("./CaseCards").then((m) => ({ default: m.CaseCards })));

type View = "table" | "cards";
const VIEWS: Record<View, string> = { cards: "Cards", table: "Table" };

/** What the person picked last for a list, on this browser. Storage a browser refuses only forgets it. */
const keptView = (key: string) => {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
};
function useChosenView(key: string): [string | null, (view: string) => void] {
  const [now, setNow] = useState<{ key: string; view: string } | null>(null); // by its key: one page's list may be drawn as the next one's
  return [
    now?.key === key ? now.view : keptView(key),
    (view) => {
      setNow({ key, view });
      try {
        localStorage.setItem(key, view);
      } catch {
        // for this visit only
      }
    },
  ];
}

/** `props` as manifest.v7.json allows them (v1 has no `tabs`, v2 no `view` or `subtitle_fields`, v3 no
 * `filters`, v4 no `status_of`, v5 no `case_priority` column, v6 no `views`; the renderer has already validated them). */
type Props = {
  flow?: string;
  columns?: string[];
  stages?: string[];
  tabs?: Tab[];
  view?: View;
  views?: View[];
  subtitle_fields?: string[];
  filters?: string[];
  status_of?: string;
};

/** The filters of the `holders` column (issue 460): `?department=<key>` and `?holder=<user id>`, or `none` for a step
 * nobody has taken. Both read the same step: Design and Not taken lists the cases with an untaken Design step. */
const NOT_TAKEN = "none";

/** Up to this many stages (after `stages`) the stage filter is chips; past it, a dropdown (S3-36). */
const MAX_CHIPS = 5;

const NUMBERS = new Set(["number", "currency", "percent", "rating", "computed"]);

/** The columns the block draws itself; any other is a field of the flow (issue 462). */
const BUILT_IN = new Set(["code", "title", "stage", "status", "status_label", "age", "open_tasks", "my_tasks", "holders"]);
/** Those a card draws in its own place, whatever the columns. */
const ON_EVERY_CARD = new Set(["code", "title", "stage", "status"]);

/** The key of the block's own Priority column (issue 558). A flow's field called `case_priority` keeps the column
 * pages name so: the block's then goes by a key no field can have. */
const priorityKey = (flow: FlowOf) => (fieldOf(flow, "case_priority") ? "case_priority:level" : "case_priority");

/** What a field's column sorts by (S3-55): a number by itself (no answer first), a date range by its start
 * (YYYY-MM-DD sorts as text), the rest by the text shown. One kind per column, so the order is consistent. */
function sortable(flow: FlowOf, key: string, value: unknown): number | string {
  const type = fieldOf(flow, key)?.type;
  if (type && NUMBERS.has(type)) return typeof value === "number" ? value : Number.NEGATIVE_INFINITY;
  if (type === "date_range") return value && typeof value === "object" && "from" in value && typeof value.from === "string" ? value.from : "";
  return startFieldText(flow, key, value);
}

/** case_table v1 (S1-25, #92) and v2 (S3-36): a flow's cases, e.g. the Sites list. A row opens the
 * case page. Tabs with counts (`?tab=`, default Active / Completed / Rejected / Closed) split the cases as
 * kpi_strip tiles count them; the stage filter (`?stage=`) is chips with counts for a short flow and
 * a searchable Stage dropdown of the stages holding the tab's cases for a long one; a case counts
 * and filters under every stage it is open in (parallel lanes). The `status_label` column
 * and a status Select (`?status=<key>`) show the business status (S3-33): what the flow's `status_from` shows, or the
 * department `status_of` names (issue 465). A kpi_strip tile picked in
 * the URL (`?kpi=`, #94) shows the cases it counts instead of the tab and stage filter, so the table
 * and the tile agree; the table's own `stages` still apply. A picked `kpi` tile (issue 458) shows the cases the API
 * says it counts, and how many of them aren't here. A user who may start the flow gets
 * "New <case>" (S3-02). `view: cards` (v3, S3-40) draws the same rows as cards with a stage strip, the chosen
 * columns and a "Sort by". Columns, subtitle and filters take any field of the flow (issue 462); the search looks in
 * those shown and in the flow's unique fields. The `holders` column (issue 460) names who holds each open step and
 * brings the Department and Held by filters. A flow with a `priority` (issue 558) marks its urgent, high and low cases
 * and gets a Priority filter (`?priority=`). A field the user may not see reads "Hidden": the API never sent its
 * values, so nothing here can match, order or count by them. */
export function CaseTable({ props, ui, page }: BlockProps) {
  const {
    flow: flowKey,
    columns: chosen,
    stages: only,
    tabs = DEFAULT_TABS,
    views = [],
    view: first = views[0] ?? "table",
    subtitle_fields: subtitleFields = [],
    filters = [],
    status_of: statusOf,
  } = props as Props;
  const flow = flowOf(ui, flowKey);
  const navigate = useNavigate();
  const picks = usePicks();
  const own = prefixOf(page, ui, props); // this list's names, another list on the page has others (issue 750)
  const params = picks.of(own);
  // issue 731: the person's own choice, where the page offers one; on this browser, for this list
  const [chose, choose] = useChosenView(`zm:list-view:${page.key}:${own}${flow?.key ?? ""}`);
  const view = views.find((v) => v === chose) ?? first;
  const change = (edit: (p: Picks) => void) => picks.change([{ list: own, edit }]);
  const [{ words: search }, setKept, keep] = useKept(own, WORDS); // `?q=`, so Back from a case has it (issue 750)
  const cases = useCases(flow?.key, params.get("status"), true, statusOf ?? (flow?.status_from === "per_department" ? "*" : undefined));
  const all = cases.data?.rows ?? [];
  // issue 558: a flow whose cases have a priority; by default its column shows once one isn't normal, as in the inbox
  const rated = all.some((c) => c.priority);
  const standsOut = all.some((c) => c.priority && c.priority !== "normal");
  const priority = priorityKey(flow);
  const columns = chosen ?? ["code", "title", "stage", "status", ...(standsOut ? [priority] : []), "open_tasks"];
  const asked = kpiTileOf(params.get("kpi"));
  const kpis = useKpis(asked ? [asked.kpi] : [], asked?.view, true);
  if (!flow) throw new Error("the release has no flow");

  const label = flow.case_label;
  const plural = flow.case_label_plural.toLowerCase();
  const plus = cases.data?.truncated ? "+" : "";
  const choices = flow.stages.filter((s) => !only || only.includes(s.key));
  const picked = params.getAll("stage");
  const tile = tileOf(params.get("kpi"));
  // a KPI the user may not see, one in days or one of another flow filters nothing
  const kpi = asked && kpis.data?.find((k) => k.key === asked.kpi && k.cases && (!k.flow || k.flow === flow.key));
  const finding = !!asked && stillLoads(kpis, asked.kpi);
  const byTile = !!tile || !!kpi || finding;
  const term = search.trim().toLowerCase();
  // the flow's business statuses (S3-33): one Select option each; the API filters by the chosen one
  const statuses = flow.statuses.map((x) => ({ value: x.key, label: x.label }));
  const business = params.get("status");

  // tabs (S3-36): the one in `?tab=`, else the first; none while a kpi_strip tile has taken over
  const stageName = (key: string) => flow.stages.find((s) => s.key === key)?.name ?? key;
  const tabLabel = (t: Tab) => {
    const at = t.stage && shortName(flow, t.stage);
    const named = {
      open_cases: at ? `In ${at}` : "Active",
      in_stage: `In ${at}`,
      awaiting_me: at ? `Awaiting me in ${at}` : "Awaiting me",
      overdue: at ? `Overdue in ${at}` : "Overdue",
      done: at ? `Past ${at}` : "Completed",
      rejected: at ? `Rejected in ${at}` : "Rejected",
      closed: at ? `Closed in ${at}` : "Closed",
    };
    return t.label ?? named[t.kind];
  };
  const tab = tabs.find((t) => tileKey(t) === params.get("tab")) ?? tabs[0];
  const scoped = all.filter((c) => inTableScope(c, only));
  /** Hidden on every case: nothing to sort or filter by. */
  const unseen = (key: string) => all.length > 0 && all.every((c) => isHidden(c, key));
  // issue 552: a page made before the Rejected tab shows its rejected cases under Closed
  const closedToo = !tabs.some((t) => t.kind === "rejected");
  const inOne = (t: Tab, c: CaseRow) => inTile(t, c) || (closedToo && t.kind === "closed" && inTile({ ...t, kind: "rejected" }, c));
  const inTab = scoped.filter((c) => !tab || inOne(tab, c));
  const listed = new Set(kpi?.cases);
  const inView = byTile ? scoped.filter((c) => (tile ? inTile(tile, c) : listed.has(c.code))) : inTab;
  const elsewhere = kpi && !cases.isPending ? listed.size + kpi.others - inView.length : 0;
  // stage counts are the tab's, even under a picked tile: picking a stage clears the tile and shows them.
  // A case counts under every stage it is open in (parallel lanes), so they can add up past the tab's.
  const held = new Map<string, number>();
  for (const c of inTab) for (const key of stagesOf(c)) held.set(key, (held.get(key) ?? 0) + 1);
  const counted = (key: string) => `${stageName(key)} (${held.get(key) ?? 0}${plus})`;
  // issue 256: one dropdown per listed field, of the values the tab's cases hold
  const fieldFilters = filters
    .filter((key) => fieldOf(flow, key) && !unseen(key))
    .map((key) => {
      const options = new Map<string, string>();
      for (const c of inTab) {
        const v = filterValue(c.fields[key]);
        if (v !== null && !options.has(v)) options.set(v, startFieldText(flow, key, c.fields[key]));
      }
      const value = params.get(filterParam(key));
      if (value && !options.has(value)) options.set(value, value);
      return { key, label: fieldOf(flow, key)?.label ?? key, chosen: value, options };
    });
  // issue 460: who the tab's cases are with, by department and by person
  const withHolders = columns.includes("holders");
  const department = withHolders ? params.get("department") : null;
  const holder = withHolders ? params.get("holder") : null;
  const departments = new Map<string, string>();
  const people = new Map<string, string>();
  if (withHolders)
    for (const h of inTab.flatMap((c) => c.holders ?? [])) {
      for (const d of h.departments) departments.set(d.key, d.name);
      if (h.state === "taken" && h.user_id) people.set(h.user_id, holderText(h));
    }
  // one picked in the URL that no case of the tab has
  const holdersOfAll = all.flatMap((c) => c.holders ?? []);
  if (department && !departments.has(department))
    departments.set(department, holdersOfAll.flatMap((h) => h.departments).find((d) => d.key === department)?.name ?? department);
  if (holder && holder !== NOT_TAKEN && !people.has(holder))
    people.set(holder, holdersOfAll.find((h) => h.user_id === holder)?.name ?? "Unknown person");
  const heldAsPicked = (c: CaseRow) =>
    (!department && !holder) ||
    (c.holders ?? []).some(
      (h) =>
        (!department || h.departments.some((d) => d.key === department)) &&
        (!holder || (holder === NOT_TAKEN ? h.state === "not_taken" : h.user_id === holder)),
    );
  const level = rated ? params.get("priority") : null;
  const levels = LEVELS.filter((l) => l === level || inView.some((c) => c.priority === l));
  const byName = (options: Map<string, string>) =>
    [...options].sort((a, b) => a[1].localeCompare(b[1])).map(([value, text]) => ({ value, label: text }));
  const pick = (param: string) => (value: string | null) =>
    change((p) => {
      if (value) p.set(param, value);
      else p.delete(param);
    });
  // the fields the search looks in, besides the code and the title: those the page shows, and the flow's unique fields
  // (issue 481) shown or not. The API leaves out the ones hidden from the user
  const unique = (flow.unique_fields ?? []).map((f) => f.key);
  const searched = [...new Set([...columns.filter((key) => !BUILT_IN.has(key) && key !== priority), ...subtitleFields, ...unique])];
  const found = (c: CaseRow, key: string) => {
    const value = c.fields[key];
    if (value === null || value === undefined || value === "") return false; // no answer, or hidden: never sent
    // a number as people read it (1,20,000) and as they type it (120000)
    return startFieldText(flow, key, value).toLowerCase().includes(term) || (typeof value === "number" && String(value).includes(term));
  };
  const rows = inView.filter(
    (c) =>
      (byTile || picked.length === 0 || stagesOf(c).some((key) => picked.includes(key))) &&
      heldAsPicked(c) &&
      (!level || c.priority === level) &&
      fieldFilters.every((f) => !f.chosen || filterValue(c.fields[f.key]) === f.chosen) &&
      (!term || c.code.toLowerCase().includes(term) || c.title.toLowerCase().includes(term) || searched.some((key) => found(c, key))),
  );
  const pickTab = (key: string | null) =>
    change((p) => {
      // a tab takes over from a picked tile, and starts with every stage
      p.delete("kpi");
      p.delete("stage");
      if (key && tabs[0] && key !== tileKey(tabs[0])) p.set("tab", key);
      else p.delete("tab");
    });
  const pickStages = (keys: string[]) =>
    change((p) => {
      p.delete("stage");
      p.delete("kpi"); // the stage filter takes over from a picked tile
      for (const key of keys) p.append("stage", key);
    });

  /** Whole days in the stage the case is overdue in, else in its current stage (of this table's). */
  const daysIn = (c: CaseRow): number | null => {
    const s = ageStage(c, only);
    return s?.started_at ? daysSince(s.started_at, s.paused_seconds) : null;
  };
  /** "+ 10 paused" under the days: what they leave out (issue 521). */
  const onHold = (c: CaseRow) => {
    const days = Math.floor((ageStage(c, only)?.paused_seconds ?? 0) / 86_400);
    return days > 0 && <Text size="xs" c="dimmed">{`+ ${days} paused`}</Text>;
  };
  const order = (c: CaseRow) => flow.stages.findIndex((s) => s.key === currentStage(c, only)?.key);
  // issue 558: a case is marked whatever the columns: in its own, else beside the status, the code, the title or the first
  const marked = [priority, "status", "code", "title"].find((key) => columns.includes(key)) ?? columns[0];
  const ownerName = all.flatMap((c) => c.statuses ?? []).find((s) => s.department === statusOf)?.name;
  const known: Record<string, Column<CaseRow>> = {
    code: { key: "code", header: "Code", render: (c) => <CaseCode code={c.code} business={c.business_code} />, sortValue: (c) => c.code },
    title: { key: "title", header: label, render: (c) => c.title, sortValue: (c) => c.title },
    stage: {
      key: "stage",
      header: "Stage",
      render: (c) => (
        <Stack gap={2} miw={160}>
          <Text size="sm">{currentStage(c, only)?.name ?? "—"}</Text>
          <StageTracker compact stages={trackerStages(c.stages)} label={`${c.code} stages`} />
        </Stack>
      ),
      sortValue: order,
    },
    status: {
      key: "status",
      header: "Status",
      render: (c) => <CaseStatus c={c} flow={flow} />,
      sortValue: (c) => c.status,
    },
    [priority]: {
      key: priority,
      header: "Priority",
      render: (c) => (c.priority ? <StatusPill tone={PRIORITY[c.priority][0]}>{PRIORITY[c.priority][1]}</StatusPill> : "—"),
      sortValue: (c) => (c.priority ? LEVELS.indexOf(c.priority) : LEVELS.length), // the most urgent first
    },
    status_label: {
      key: "status_label",
      header: statusOf ? `${ownerName ?? "Business"} status` : "Business status",
      render: (c) => {
        const said = businessStatuses(c, flow, statusOf);
        return said.length > 0 ? (
          <Stack component="span" gap={2}>
            {said.map((x) => (
              <span key={x}>{x}</span>
            ))}
          </Stack>
        ) : (
          "—"
        );
      },
      sortValue: (c) => businessStatuses(c, flow, statusOf).join(", "),
    },
    age: { key: "age", header: "Days in stage", align: "right", render: (c) => <><Num value={daysIn(c)} />{onHold(c)}</>, sortValue: (c) => daysIn(c) ?? -1 },
    open_tasks: { key: "open_tasks", header: "Open tasks", align: "right", render: (c) => <Num value={c.open_tasks} />, sortValue: (c) => c.open_tasks },
    my_tasks: { key: "my_tasks", header: "My tasks", align: "right", render: (c) => <Num value={c.my_tasks} />, sortValue: (c) => c.my_tasks },
    holders: {
      key: "holders",
      header: "Held by",
      render: (c) =>
        c.holders?.length ? (
          <Stack component="span" gap={2}>
            {c.holders.map((h, i) => (h.state === "hidden" ? <HiddenValue key={i} /> : <span key={i}>{holderText(h)}</span>))}
          </Stack>
        ) : (
          "—"
        ),
      sortValue: (c) => (c.holders ?? []).map(holderText).join(", "),
    },
  };
  // any other column is a field of the flow
  const shown = columns.map(
    (key): Column<CaseRow> =>
      known[key] ?? {
        key,
        header: fieldOf(flow, key)?.label ?? key,
        render: (c) => (isHidden(c, key) ? <HiddenValue /> : <FieldValue flow={flow} field={key} value={c.fields[key]} />),
        sortValue: unseen(key) ? undefined : (c) => sortable(flow, key, c.fields[key]),
      },
  );
  const withMark = shown.map(
    (col): Column<CaseRow> =>
      col.key !== marked || col.key === priority
        ? col
        : {
            ...col,
            render: (c) => (
              <Group gap={4}>
                {col.render?.(c)}
                <PriorityMark level={c.priority} />
              </Group>
            ),
          },
  );

  const tabKey = byTile ? null : tab ? tileKey(tab) : null;
  const emptyText = scoped.length === 0 ? `No ${plural} yet` : `No ${plural} here`;
  const failed = cases.isError ? cases : asked && kpis.isError ? kpis : null;
  const error = failed && `Couldn't load the ${plural}.`;
  const retry = () => void failed?.refetch();
  const loading = cases.isPending || finding;
  const body = (
    <>
      {view === "cards" ? (
        <Suspense fallback={<Loading />}>
          <CaseCards
            rows={rows}
            flow={flow}
            stages={only}
            subtitleFields={subtitleFields}
            columns={rated && known[priority] && !columns.includes(priority) ? [...shown, known[priority]] : shown}
            details={chosen ? shown.filter((x) => !ON_EVERY_CARD.has(x.key) && x.key !== priority && !subtitleFields.includes(x.key)) : []}
            loading={loading}
            error={error}
            onRetry={retry}
            emptyText={emptyText}
            onLeave={keep}
          />
        </Suspense>
      ) : (
        <DataTable
          caption={<VisuallyHidden>{flow.case_label_plural}</VisuallyHidden>}
          columns={withMark}
          rows={rows}
          rowKey={(c) => c.code}
          onRowClick={(c) => {
            keep();
            void navigate(`/app/cases/${encodeURIComponent(c.code)}`);
          }}
          loading={loading}
          error={error}
          onRetry={retry}
          emptyText={emptyText}
        />
      )}
      {elsewhere > 0 && (
        <Text size="xs" c="dimmed">
          {elsewhere === 1 ? `1 more ${label.toLowerCase()} is counted, but isn't in this list.` : `${elsewhere} more ${plural} are counted, but aren't in this list.`}
        </Text>
      )}
      {cases.data?.truncated && (
        <Text size="xs" c="dimmed">
          {`Showing the newest ${cases.data.rows.length} ${plural}.`}
        </Text>
      )}
    </>
  );

  let stageFilter = null;
  if (choices.length > 1 && choices.length <= MAX_CHIPS) {
    stageFilter = (
      <Chip.Group multiple value={picked} onChange={pickStages}>
        <Group gap="xs">
          {choices.map((s) => (
            <Chip key={s.key} value={s.key} size="sm">
              {counted(s.key)}
            </Chip>
          ))}
        </Group>
      </Chip.Group>
    );
  } else if (choices.length > MAX_CHIPS) {
    // only the stages holding the tab's cases (and any still picked), in flow order
    const listed = choices.filter((s) => held.has(s.key) || picked.includes(s.key));
    stageFilter = (
      <MultiSelect
        label="Stage"
        placeholder={picked.length ? undefined : "Any stage"}
        data={listed.map((s) => ({ value: s.key, label: counted(s.key) }))}
        value={picked}
        onChange={pickStages}
        clearable
        searchable
        miw={180} maw={320}
      />
    );
  }

  return (
    <Tabs value={tabKey} onChange={pickTab}>
      <Stack gap="sm">
        {/* at phone width the tabs scroll sideways (S3-36) */}
        <ScrollArea scrollbars="x" type="auto" offsetScrollbars="x">
          <Tabs.List style={{ flexWrap: "nowrap" }}>
            {tabs.map((t) => {
              const n = `${scoped.filter((c) => inOne(t, c)).length}${plus}`;
              return (
                // the count is part of the tab's own text ("Active 30"), so its accessible name is
                // exactly what it shows: no separate label that could differ from it (axe
                // label-content-name-mismatch)
                <Tabs.Tab key={tileKey(t)} value={tileKey(t)} style={{ whiteSpace: "nowrap", flexShrink: 0 }}>
                  <Group component="span" gap={10} wrap="nowrap">
                    {`${tabLabel(t)} `}
                    <CountPill>{n}</CountPill>
                  </Group>
                </Tabs.Tab>
              );
            })}
          </Tabs.List>
        </ScrollArea>
        <Group justify="space-between" align="flex-end" gap="sm">
          <Group gap="sm" align="flex-end">
            {stageFilter}
            {fieldFilters.map((f) => (
              <Select
                key={f.key}
                label={f.label}
                placeholder={`Any ${f.label.toLowerCase()}`}
                data={byName(f.options)}
                value={f.chosen}
                clearable
                searchable
                onChange={pick(filterParam(f.key))}
                w={180}
              />
            ))}
            {withHolders && (
              <>
                <Select
                  label="Department"
                  placeholder="Any department"
                  data={byName(departments)}
                  value={department}
                  clearable
                  searchable
                  onChange={pick("department")}
                  w={180}
                />
                <Select
                  label="Held by"
                  placeholder="Anyone"
                  data={[{ value: NOT_TAKEN, label: "Not taken" }, ...byName(people)]}
                  value={holder}
                  clearable
                  searchable
                  onChange={pick("holder")}
                  w={180}
                />
              </>
            )}
            {rated && (
              <Select
                label="Priority"
                placeholder="Any priority"
                data={levels.map((l) => ({ value: l, label: PRIORITY[l][1] }))}
                value={level}
                clearable
                onChange={pick("priority")}
                w={180}
              />
            )}
            {statuses.length > 0 && (
              <Select
                label="Status"
                aria-label="Filter by business status"
                placeholder="Any status"
                data={statuses}
                value={business}
                clearable
                onChange={pick("status")}
                w={180}
              />
            )}
          </Group>
          <Group gap="sm" align="flex-end">
            <TextInput
              type="search"
              aria-label={`Search ${plural}`}
              placeholder={searched.length > 0 ? "Search by code, name or details" : "Search by code or name"}
              value={search}
              onChange={(e) => {
                const words = e.currentTarget.value;
                setKept((s) => ({ ...s, words }));
              }}
              w={240}
            />
            {views.length > 1 && <SegmentedControl aria-label={`Show the ${plural} as`} size="sm" data={views.map((v) => ({ value: v, label: VIEWS[v] }))} value={view} onChange={choose} />}
            <StartCase flow={flow} />
          </Group>
        </Group>
        {/* one table for every tab (no Tabs.Panel: the tabs filter it), so its sort survives a tab change */}
        {body}
      </Stack>
    </Tabs>
  );
}
