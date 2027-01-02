// What the case blocks share (#92): one `GET /app/cases/{code}` per page (the code comes from the
// route), its loading and error states, and how stages, statuses and values read; one
// `GET /app/cases` per flow, and which cases a KPI tile counts (#94).
import { Alert, Anchor, Badge, Button, Code, Group, Skeleton, Stack, Text, VisuallyHidden } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { typedText, type FieldSchema } from "@zm/forms";
import { StatusPill, TONE_COLORS, type Stage, type StatusTone } from "@zm/ui";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useParams } from "react-router";
import { caseQuery, useBlocksApi } from "./api";
import type { AppUi, UiPage } from "./registry";

export type CaseRow = components["schemas"]["CaseRow"];
export type CaseDetail = components["schemas"]["CaseDetail"];
type StageOut = components["schemas"]["StageOut"];
export type Holder = components["schemas"]["HolderOut"];
type Flow = AppUi["flows"][number];
export type FlowOf = Flow | undefined;

/** The page's flow (or the release's first), and what it calls a case, e.g. "Site". */
export function flowOf(ui: AppUi, key: string | null | undefined): Flow | undefined {
  return ui.flows.find((f) => f.key === key) ?? ui.flows[0];
}

export const STATUS: Record<CaseRow["status"], [StatusTone, string]> = {
  open: ["open", "Open"],
  closing: ["warning", "Closing (cleanup)"],
  completed: ["done", "Completed"],
  rejected: ["closed", "Rejected"],
  closed: ["closed", "Closed"],
  withdrawn: ["closed", "Withdrawn"],
};

export type PriorityLevel = NonNullable<CaseRow["priority"]>;
/** The levels of a case or a step (issue 558), the most urgent first. */
export const LEVELS = ["urgent", "high", "normal", "low"] as const satisfies readonly PriorityLevel[];
export const PRIORITY: Record<PriorityLevel, [StatusTone, string]> = {
  urgent: ["closed", "Urgent"],
  high: ["warning", "High"],
  normal: ["queued", "Normal"],
  low: ["open", "Low"],
};

/** Marks a case that isn't of normal priority, wherever no "Priority" heading says what the word is about. */
export function PriorityMark({ level }: { level: CaseRow["priority"] }) {
  if (!level || level === "normal") return null;
  const [tone, label] = PRIORITY[level];
  return <StatusPill tone={tone}>{level === "urgent" ? label : `${label} priority`}</StatusPill>;
}

type CaseEvent = CaseDetail["events"][number];
/** Why a case was rejected (issue 552): "Rejected at Title check: Title not clear. Two owners"; with no step (issue 546),
 * by a stage that can't start any more: "Rejected before Design: Title not clear". */
export const rejectedText = (e: CaseEvent, stages: { key: string; name: string }[] = []) => {
  const why = [e.label, e.reason].filter(Boolean).join(". ");
  const before = stages.find((s) => s.key === e.stage)?.name ?? e.stage;
  return `Rejected ${e.task ? `at ${e.task_name ?? e.task}` : `before ${before}`}${why ? `: ${why}` : ""}`;
};

/** What a stage that hasn't started still waits for (issue 549), on an open case's own page; undefined: nothing, or
 * nobody told us. */
export function waitsText(s: StageOut): string | undefined {
  const left = s.state === "queued" ? (s.triggers ?? []).filter((t) => t.state !== "met") : [];
  return left.length === 0 ? undefined : `Waits for ${left.map((t) => (t.state === "failed" ? `${t.waits_for} (can't happen any more)` : t.waits_for)).join(" and ")}`;
}

type Trigger = NonNullable<StageOut["triggers"]>[number];
const SO_FAR_SAID = { met: " (done)", open: " (waiting)", failed: " (can't happen any more)" };
/** A trigger in full: where, what it needs and how far the case is, each of several of which some are enough too. */
export const inFull = (t: Trigger): string => `${needed(t)}${t.state ? SO_FAR_SAID[t.state] : ""}`;
const needed = (t: Trigger): string => `${t.full}${t.any?.length ? ` (${t.any.map(inFull).join(", ")})` : ""}`;
/** What is still waited for: `inFull`, but that it waits goes without saying. */
export const leftText = (left: Trigger[]) => left.map((t) => (t.state === "failed" ? inFull(t) : needed(t))).join(" and ");

export const trackerStages = (stages: StageOut[], flow?: Flow): Stage[] =>
  stages.map((s) => {
    const own = flow?.stages.find((f) => f.key === s.key);
    return { key: s.key, label: s.name, state: s.state, short: own?.short, icon: own?.icon, note: waitsText(s) };
  });

type Grouped = { via?: string | null; via_name?: string | null };

/** Consecutive stages held by the same sub-flow use (S3-54) as one run, with the sub-flow's name as its group
 * label; stages of the flow itself make runs without a name. */
export function runsOf<T extends Grouped>(stages: T[]): { via: string | null; name: string | null; stages: T[] }[] {
  const runs: { via: string | null; name: string | null; stages: T[] }[] = [];
  for (const s of stages) {
    const via = s.via ?? null;
    const last = runs.at(-1);
    if (last && last.via === via) last.stages.push(s);
    else runs.push({ via, name: s.via_name ?? null, stages: [s] });
  }
  return runs;
}

type Placed = { stages: StageOut[]; status: CaseRow["status"] };

/** The rejected stage that ended last: a stage beside it may have ended rejected earlier, alone (`end_stage`). */
const lastRejected = (stages: StageOut[]): StageOut | undefined =>
  stages.filter((s) => s.state === "rejected").sort((a, b) => Date.parse(a.ended_at ?? "0") - Date.parse(b.ended_at ?? "0")).at(-1);

/** Where a case closed or withdrawn stopped (issue 731): the stage that closed it; when a person did, those running then;
 * when none was, the last one that began. The stages it never reached are `closed` too, and never started. */
function stoppedIn(stages: StageOut[]): StageOut[] {
  const cause = stages.filter((s) => s.ended_case);
  if (cause.length > 0) return cause;
  const begun = stages.filter((s) => s.started_at && s.state !== "skipped");
  const cut = begun.filter((s) => s.state === "closed");
  return cut.length > 0 ? cut : begun.sort((a, b) => Date.parse(a.started_at ?? "0") - Date.parse(b.started_at ?? "0")).slice(-1);
}
/** `closing`: ended, with its clean-up still to do. */
const endedEarly = (status: Placed["status"]) => ["closed", "closing", "withdrawn"].includes(status);

/** "At Legal", of a case that ended before its end "Stopped at Legal". */
export const placeText = (flow: NonNullable<FlowOf>, status: CaseRow["status"], at: StageOut | undefined) =>
  !at ? "Not started" : `${endedEarly(status) || status === "rejected" ? "Stopped at" : "At"} ${shortName(flow, at.key)}`;

/** The stage a case is in: its open one, else the one that rejected the case (issue 552: the stages beside it closed
 * with it), else, of a case closed or withdrawn, where it stopped (`stoppedIn`), else the last one that ran (a skipped
 * stage never ran). Of several the first, or the first of `of`: a list of one department's stages names its own (issue 716). */
export const currentStage = ({ stages, status }: Placed, of?: readonly string[]): StageOut | undefined => {
  const stopped = endedEarly(status) ? stoppedIn(stages) : [];
  return (
    stages.find((s) => s.state === "open" && of?.includes(s.key)) ??
    stages.find((s) => s.state === "open") ??
    (status === "rejected" ? lastRejected(stages) : (stopped.find((s) => of?.includes(s.key)) ?? stopped[0])) ?? stages.findLast((s) => s.state !== "queued" && s.state !== "skipped")
  );
};

/** The stages the case is in: every open one (parallel lanes too), else those it stopped in, else its current stage
 * (where it last ran). case_table's stage counts and stage filter read these, so a case open in two lanes
 * counts under both. */
export function stagesOf(c: Placed): string[] {
  const open = c.stages.filter((s) => s.state === "open").map((s) => s.key);
  if (open.length > 0) return open;
  const stopped = endedEarly(c.status) ? stoppedIn(c.stages).map((s) => s.key) : [];
  return stopped.length > 0 ? stopped : [currentStage(c)?.key ?? ""];
}

/** What a `filters` dropdown (v4, issue 256) matches a case's field by: a lookup's pick by its id,
 * anything else by its text; null for no answer. */
export function filterValue(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "object" && "id" in value && typeof value.id === "string") return value.id;
  return typeof value === "string" || typeof value === "number" || typeof value === "boolean" ? String(value) : JSON.stringify(value);
}
/** A field's filter in the address. */
export const filterParam = (key: string) => `f_${key}`;

/** A value as text: Yes/No, a file's name, an em dash when empty. */
export function display(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) return value.map(display).join(", ");
  if (typeof value === "object") return "name" in value ? String(value.name) : JSON.stringify(value);
  return String(value);
}

/** A field a list, card or case header may show: a start field, or one a later step fills that the release's pages
 * name (issue 462). Else a unique field, which a list only searches. */
export const fieldOf = (flow: Flow | undefined, key: string) =>
  flow?.start_fields.find((f) => f.key === key) ?? flow?.step_fields?.find((f) => f.key === key) ?? flow?.unique_fields?.find((f) => f.key === key);

/** Whether the user may not see the field on this case (issue 462): the API sent no value and says so, whether or
 * not the case has one. */
export const isHidden = (c: CaseRow, key: string): boolean => c.hidden?.includes(key) ?? false;

/** What stands for a value the user may not see. */
export const HiddenValue = () => (
  <Text component="span" size="sm" c="dimmed" fs="italic">
    Hidden
  </Text>
);

/** Who holds an open step, in words (issue 460): the person, or the group it waits for while nobody has taken it. */
export function holderText(h: Holder): string {
  if (h.state === "hidden") return "Hidden";
  if (h.state === "taken") return h.name ?? "Unknown person";
  return h.group ? `${h.group} (not taken)` : "Not taken";
}

/** Who has a step of the team, or may take it. */
export const heldBy = (t: { assignee_name?: string | null; offered_to?: string[] }) =>
  t.assignee_name ?? (t.offered_to?.length ? `${t.offered_to.join(" or ")} (not taken)` : "Unassigned");

/** A field as the flow lists it: its type, options and unit, which every viewer gets (issue 346); the start
 * form itself only comes to those who may start the flow. */
function listedField(flow: Flow | undefined, key: string): FieldSchema | undefined {
  const f = fieldOf(flow, key);
  if (!f) return undefined;
  return { "x-zm-type": f.type, ...(f.options && { "x-zm-options": f.options }), ...(f.unit && { "x-zm-unit": f.unit }) };
}

/** The field's schema: `property` when the caller has it (a step form's field), else the start form's, else the flow's
 * listed field (a viewer who may not start the flow, issue 346; a step's field, issue 462), else just its workflow `type` and `unit` (a value
 * from a release before the API sent properties, a computed field: issue 339). */
const propertyOf = (flow: Flow | undefined, key: string, property?: FieldSchema | null, type?: string | null, unit?: string | null): FieldSchema | undefined =>
  property ??
  (flow?.start_form?.schema as { properties?: Record<string, FieldSchema> } | undefined)?.properties?.[key] ??
  listedField(flow, key) ??
  (type ? { "x-zm-type": type, ...(unit && { "x-zm-unit": unit }) } : undefined);

/** A start field's value as people read it: a select's option label (the start form's
 * `x-zm-options`), not its id, and a multi-select's labels joined (design QA, S2-19); a percent,
 * rating, date range and address by their type (S3-55, `typedText`); anything else as `display`
 * draws it. `property` and `type`: see `propertyOf`. */
export function startFieldText(flow: Flow | undefined, key: string, value: unknown, property?: FieldSchema | null, type?: string | null): string {
  const field = propertyOf(flow, key, property, type);
  const typed = typedText(field, value);
  if (typed !== null) return typed;
  const options = field?.["x-zm-options"];
  const label = (id: unknown) => (typeof id === "string" ? options?.find((o) => o.id === id)?.label : undefined);
  if (Array.isArray(value) && value.length > 0) return value.map((id) => label(id) ?? display(id)).join(", ");
  return label(value) ?? display(value);
}

type Pick = { id: string; label?: string; source?: string };
const isPick = (v: unknown): v is Pick => !!v && typeof v === "object" && typeof (v as Pick).id === "string";
const plain = (v: unknown) => (v === null || v === undefined || v === "" ? "—" : typeof v === "boolean" ? (v ? "Yes" : "No") : String(v));

/** A lookup's pick on a case page (S3-56): its label, a link when it is a case the viewer may open, and the record's
 * `show` columns as they are now ("Current values"), beside the snapshot the case kept. The API answers for the case
 * that holds the pick (`caseCode`, S3-56 review); without one (a list of cases) it is the label only. */
export function LookupValue({ field, value, caseCode }: { field: string; value: Pick; caseCode?: string }) {
  const api = useBlocksApi();
  const [open, setOpen] = useState(false);
  const current = useQuery({
    queryKey: ["app", "lookups", field, value.id, caseCode],
    enabled: !!caseCode,
    queryFn: async () => {
      const { data, response } = await api.GET("/app/lookups/{field}/current/{record_id}", {
        params: { path: { field, record_id: value.id }, query: { case: caseCode ?? "" } },
      });
      if (!data) throw new Error(`GET /app/lookups/${field}/current answered ${response.status}`);
      return data;
    },
  });
  const label = value.label || value.id;
  const columns = Object.entries(current.data?.columns ?? {});
  return (
    <Stack gap={2} component="span">
      <Group component="span" gap="xs" wrap="wrap">
        {current.data?.may_open ? (
          <Anchor component={Link} to={`/app/cases/${encodeURIComponent(value.id)}`}>
            {label}
          </Anchor>
        ) : (
          <span>{label}</span>
        )}
        {columns.length > 0 && (
          <Button variant="subtle" size="compact-xs" onClick={() => setOpen((x) => !x)} aria-expanded={open}>
            Current values
          </Button>
        )}
      </Group>
      {open && (
        <Text component="span" size="xs" c="dimmed">
          {columns.map(([, v]) => plain(v)).join(" · ")}
        </Text>
      )}
    </Stack>
  );
}

/** A start field's value as `startFieldText` reads it, a multi-select's choices as chips (S3-55), a lookup's pick with
 * its current values when the case holding it is named (`caseCode`, S3-56). */
export function FieldValue({ flow, field, value, property, type, unit, caseCode }: { flow: Flow | undefined; field: string; value: unknown; property?: FieldSchema | null; type?: string | null; unit?: string | null; caseCode?: string }) {
  const schema = propertyOf(flow, field, property, type, unit);
  if (schema?.["x-zm-type"] === "lookup" && isPick(value)) return <LookupValue field={field} value={value} caseCode={caseCode} />;
  if (schema?.["x-zm-type"] === "multi_select" && Array.isArray(value) && value.length > 0) {
    const label = (id: unknown) => schema["x-zm-options"]?.find((o) => o.id === id)?.label ?? String(id);
    return (
      <Group component="span" gap={4} wrap="wrap">
        {value.map((id) => (
          <Badge key={String(id)} variant="light" size="sm" tt="none">
            {label(id)}
          </Badge>
        ))}
      </Group>
    );
  }
  return <>{startFieldText(flow, field, value, schema)}</>;
}

/** A flow's cases (`GET /app/cases`): case_table and kpi_strip on one page share this request.
 * `truncated`: more matched than the newest 500 the API sends, so counts over `rows` are minimums.
 * `statusOf`: whose business status `status` is, a department's (`*`: any one's) instead of the main one. */
export function useCases(flow: string | undefined, status?: string | null, enabled = true, statusOf?: string) {
  const api = useBlocksApi();
  return useQuery({
    enabled,
    queryKey: ["app", "cases", flow ?? null, status ?? null, (status && statusOf) || null],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/cases", { params: { query: { flow, status_key: status ?? undefined, status_of: status ? statusOf : undefined } } });
      if (!data) throw new Error(`GET /app/cases answered ${response.status}`);
      return { rows: data, truncated: response.headers.get("X-Truncated") === "true" };
    },
  });
}

/** The business statuses a case shows (issue 465): department `of`'s own, else each department's ("Design:
 * Drawings") when the flow shows them side by side, else its main one. */
export function businessStatuses(c: CaseRow, flow: Flow | undefined, of?: string): string[] {
  const own = c.statuses ?? [];
  if (of) return own.filter((s) => s.department === of).map((s) => s.label);
  if (flow?.status_from === "per_department" && own.length > 0) return own.map((s) => `${s.name}: ${s.label}`);
  return c.status_label ? [c.status_label] : [];
}

/** Whole days since `at`, without the seconds the case stood still (archived while it ran, issue 555, or on hold, issue 521). */
export const daysSince = (at: string, paused = 0) => Math.floor((Date.now() - Date.parse(at) - paused * 1000) / 86_400_000);

/** The open stage the case has run longer than its target (S2-29; `due_at`, which counts working
 * days where the target does), checking every open stage (parallel ones too) or only `stage` when
 * given; the first such in flow order. The kpi_strip `overdue` tiles and case_table's Overdue pill
 * both read this. */
export const overdueStage = (c: CaseRow, stage?: string): StageOut | undefined =>
  c.stages.find((s) => s.state === "open" && (!stage || s.key === stage) && !!s.due_at && Date.parse(s.due_at) < Date.now());

/** The stage case_table's "Days in stage" counts: the overdue one if any, else the current one (of its `stages`). */
export const ageStage = (c: CaseRow, of?: readonly string[]): StageOut | undefined => overdueStage(c) ?? currentStage(c, of);

/** What a stage is called where room is short (a pill, a tab, a metric card). */
export const shortName = (flow: Flow, key: string): string => {
  const s = flow.stages.find((x) => x.key === key);
  return s?.short ?? s?.name ?? key;
};

/** A case's status, or the stage it is late in (which says it's open too). */
export function CaseStatus({ c, flow }: { c: CaseRow; flow: Flow }) {
  const late = overdueStage(c);
  if (!late) return <StatusPill tone={STATUS[c.status][0]}>{STATUS[c.status][1]}</StatusPill>;
  return <StatusPill tone="warning">{`Overdue in ${shortName(flow, late.key)}`}</StatusPill>;
}

/** A case_table's `stages` scope: cases in one of them (all without one), also when another stage is open beside it
 * (issue 716), as the stage filter and stage_pipeline count them. */
export const inTableScope = (c: CaseRow, stages: readonly string[] | undefined): boolean =>
  !stages || stagesOf(c).some((key) => stages.includes(key));

/** The blocks that list cases and keep what is picked in the address. A page's tables come first: a page with both keeps the
 * links it had before its search kept anything (issue 734). */
export const LISTS = ["case_table", "case_search"];
/** The page's blocks that list cases, in that order. */
export const listBlocks = (page: UiPage) => {
  const placed = Object.values(page.regions ?? {}).flat();
  return LISTS.flatMap((block) => placed.filter((ref) => ref.block === block));
};

/** The `stages` of the page's list over `flow` (the one a picked tile filters), so a tile
 * counts exactly the rows the list shows once picked. */
export const tableStages = (page: UiPage, ui: AppUi, flow: Flow): string[] | undefined => tableOf(page, ui, flow.key)?.stages;

/** The props of the page's (first) list over the flow, or undefined without one. */
export function tableOf(page: UiPage, ui: AppUi, flowKey: string): { stages?: string[] } | undefined {
  return listBlocks(page)
    .map((ref) => (ref.props ?? {}) as { flow?: string; stages?: string[] })
    .find((props) => flowOf(ui, props.flow)?.key === flowKey);
}

export const TILE_KINDS = ["open_cases", "in_stage", "awaiting_me", "overdue", "done"] as const;
/** A kpi_strip tile (#94), as its manifest allows it. */
export type Tile = { kind: (typeof TILE_KINDS)[number]; stage?: string; label?: string };

/** A kpi_strip tile showing one of the release's KPIs (S3-41): computed by the API, never in the
 * browser; picked, the table asks the API which cases it counts (issue 458). */
export type KpiTile = { kind: "kpi"; kpi: string; label?: string };
export type KpiValue = components["schemas"]["KpiValue"];

/** Whose cases a KPI counts (S3-41): the user's own (their case list's), their departments', or all. */
export type KpiView = KpiValue["scope"];

/** `GET /app/kpis` for these keys (the user's visible ones of them), one request per strip; `view`
 * when the user picked one (the client's `kpi_scope` is `switchable`), else the client's default;
 * `cases`: with the cases each counts. */
export function useKpis(keys: readonly string[], view?: KpiView, cases = false) {
  const api = useBlocksApi();
  return useQuery({
    enabled: keys.length > 0,
    queryKey: ["app", "kpis", keys.join(","), view ?? null, cases],
    queryFn: async () => {
      const query = { keys: keys.join(","), ...(view && { scope: view }), ...(cases && { cases }) };
      const { data, response } = await api.GET("/app/kpis", { params: { query } });
      if (!data) throw new Error(`GET /app/kpis answered ${response.status}`);
      return data;
    },
    placeholderData: (previous) => previous, // the tiles keep their numbers while a new view loads
  });
}

/** Whether KPI `key`'s answer isn't here yet: while another KPI is asked for, `useKpis` keeps the one before. */
export const stillLoads = (kpis: ReturnType<typeof useKpis>, key: string): boolean => kpis.isPending || (kpis.isPlaceholderData && !kpis.data.some((k) => k.key === key));

/** case_table's tab kinds (S3-36): the tile kinds plus `rejected` (issue 552) and `closed`, cases ended early. */
export const TAB_KINDS = [...TILE_KINDS, "rejected", "closed"] as const;
/** A case_table tab (S3-36), as its v2 manifest allows it. */
export type Tab = { kind: (typeof TAB_KINDS)[number]; stage?: string; label?: string };
/** What case_table shows without `tabs`: Active, Completed, Rejected, Closed. */
export const DEFAULT_TABS: Tab[] = [
  { kind: "open_cases", label: "Active" },
  { kind: "done", label: "Completed" },
  { kind: "rejected", label: "Rejected" },
  { kind: "closed", label: "Closed" },
];

/** A tile in the URL: `?kpi=<kind>` or `?kpi=<kind>.<stage>` (stage keys have no dots); a tab as `?tab=` the same way. */
export const tileKey = (t: Tile | Tab) => (t.stage ? `${t.kind}.${t.stage}` : t.kind);
export function tileOf(key: string | null): Tile | null {
  const [name, stage] = (key ?? "").split(".");
  const kind = TILE_KINDS.find((k) => k === name);
  return kind ? { kind, stage } : null;
}

/** A picked `kpi` tile in the URL: `?kpi=kpi.<key>`, with `.<view>` when the user picked one. */
export const kpiTileKey = (key: string, view?: KpiView) => `kpi.${key}${view ? `.${view}` : ""}`;
export function kpiTileOf(key: string | null): { kpi: string; view?: KpiView } | null {
  const [kind, kpi, asked] = (key ?? "").split(".");
  if (kind !== "kpi" || !kpi) return null;
  return { kpi, view: (["mine", "department", "client"] as const).find((v) => v === asked) };
}

/** Whether a tile (or a case_table tab) counts the case; case_table shows exactly these cases while
 * the tile is picked. `stage` narrows a tile to cases in that stage; for `done`, to cases past it;
 * for `closed`, to closed cases closed in it (the close's stage, or one the close cancelled while it
 * ran), the plain Closed tab's cases narrowed to that stage; `rejected` the
 * same of the rejected cases. A stage `rejected` with `on_reject: end_stage` doesn't count: only that stage ended and the case goes on (issue 216). */
export function inTile(t: Tile | Tab, c: CaseRow): boolean {
  const at = (state: StageOut["state"]) => c.stages.some((s) => s.key === t.stage && s.state === state);
  switch (t.kind) {
    case "closed":
      return c.status === "closed" && (!t.stage || at("closed"));
    case "rejected":
      return c.status === "rejected" && (!t.stage || at("rejected") || at("closed"));
    case "open_cases":
    case "in_stage":
      return t.stage ? at("open") : c.status === "open";
    case "awaiting_me":
      return c.my_tasks > 0 && (!t.stage || at("open"));
    case "overdue":
      return !!overdueStage(c, t.stage);
    case "done":
      return t.stage ? at("done") : c.status === "completed";
  }
}

/** How often the case page looks again while a stage is starting (issue 261): every 3 s for the
 * first two minutes, then every 30 s; every 30 s too once the start is stuck, so the owner's retry
 * shows without a reload. */
export const STARTING_POLL = { fast: 3000, slow: 30000, fastFor: 120000 } as const;

/** `/app/cases/:code`'s case: every case block on the page shares this one request. */
export function useCase() {
  const { code = "" } = useParams();
  const api = useBlocksApi();
  const queries = useQueryClient();
  const since = useRef<number | null>(null); // when this case was first seen moving to a stage
  const query = useQuery({
    ...caseQuery(api, code),
    // issue 261: the next stage starts seconds after the step before it; look again until it has
    refetchInterval: (q) => {
      const starting = q.state.data?.starting ?? [];
      if (starting.length === 0) {
        since.current = null;
        return false;
      }
      if (starting.every((s) => s.stuck)) return STARTING_POLL.slow;
      since.current ??= Date.now();
      return Date.now() - since.current < STARTING_POLL.fastFor ? STARTING_POLL.fast : STARTING_POLL.slow;
    },
  });
  // once a stage has started, its first task exists: My work and the case lists read it now
  const moving = (query.data?.starting?.length ?? 0) > 0;
  const wasMoving = useRef(false);
  useEffect(() => {
    if (wasMoving.current && !moving) {
      void queries.invalidateQueries({ queryKey: ["app", "tasks"] });
      void queries.invalidateQueries({ queryKey: ["app", "cases"] });
    }
    wasMoving.current = moving;
  }, [moving, queries]);
  return query;
}

/** A case's code with, once it has one, its business code beside it (issue 482): "MX-0054 CA-101". */
export function CaseCode({ code, business }: { code: string; business?: string | null | undefined }) {
  return (
    <Group component="span" gap={6} wrap="nowrap" display="inline-flex" style={{ whiteSpace: "nowrap" }}>
      <Code>{code}</Code>
      {business && (
        <Text span size="xs" c="dimmed">
          {business}
        </Text>
      )}
    </Group>
  );
}

/** An inline error with Retry, as `DataTable` shows one. */
export function Failed({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <Alert color={TONE_COLORS.error} variant="light" role="alert">
      <Group justify="space-between">
        <Text size="sm">{message}</Text>
        <Button size="xs" variant="light" color={TONE_COLORS.error} onClick={onRetry}>
          Retry
        </Button>
      </Group>
    </Alert>
  );
}

/** A block's loading state: skeleton lines where its content will be, announced once (S3-37). */
export function Loading() {
  return (
    <Stack role="status" gap="xs">
      <Skeleton height={14} width="40%" />
      <Skeleton height={10} />
      <Skeleton height={10} width="85%" />
      <VisuallyHidden>Loading…</VisuallyHidden>
    </Stack>
  );
}

/** An open step that isn't there any more, or not this person's. */
export const GONE = "This step is done or was given to someone else.";

/** An empty status takes no room between its neighbours. It is there before it has something to say: a screen reader tells what changes
 * in one it knows. */
export const UNSEEN = { position: "absolute" } as const;

/** The case once loaded (with what the flow calls a case), or its loading and error states. */
export function WithCase({ ui, page, children }: { ui: AppUi; page: UiPage; children: (c: CaseDetail, label: string) => ReactNode }) {
  const found = useCase();
  const label = flowOf(ui, page.flow)?.case_label ?? "Case";
  if (found.isPending) return <Loading />;
  // not when only reading it again failed: a form may be open on it
  if (!found.data) return <Failed message={`Couldn't load this ${label.toLowerCase()}.`} onRetry={() => void found.refetch()} />;
  return children(found.data, label);
}
