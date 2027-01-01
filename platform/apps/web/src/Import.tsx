// `/app/admin/import` (S3-59): the client admin brings in work already in progress from a sheet (.xlsx or .csv; a
// Google Sheet is File → Download → .xlsx): sites placed at their real stage, people invited, or a data list's rows.
// A wizard (#356, #357): what and file → a column per field → each select value's option → (sites) one choice per
// status, and the stages' end dates → the dry run, problems grouped by kind, which writes nothing → import, in
// batches with progress, then the past imports with undo while nothing has been done on the sites since. Back and
// Next keep what was chosen. The API reads the sheet; this page only sends the file, so no
// spreadsheet parser is loaded here.
import { Alert, Badge, Button, FileInput, Group, Modal, MultiSelect, Select, Stack, Stepper, Table, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, PageHeader, timeText, TONE_COLORS } from "@zm/ui";
import { Download, Upload } from "lucide-react";
import { useRef, useState, type ReactNode } from "react";
import { must } from "./People";
import { api, type AppUi } from "./session";
import { caseNouns } from "./nouns";

type ImportOut = components["schemas"]["ImportOut"];
type SheetOut = components["schemas"]["SheetOut"];
type SheetIn = components["schemas"]["SheetIn"];
type ImportMapping = components["schemas"]["ImportMapping"];
type DryRunOut = components["schemas"]["DryRunOut"];
type ProgressOut = components["schemas"]["ProgressOut"];
type StatusMap = components["schemas"]["StatusMap"];
type PastImport = components["schemas"]["PastImport"];
type RowPlan = DryRunOut["rows"][number];
type ValueColumn = components["schemas"]["ValueColumn"];
type ImportStage = components["schemas"]["ImportStage"];
type Kind = ImportOut["kind"];

const COMPLETED = "completed";
const CLOSED = "closed:";

/** A file's bytes as base64, which the API reads the sheet from. */
async function base64(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let raw = "";
  for (let i = 0; i < bytes.length; i += 0x8000) raw += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(raw);
}

const OPEN = "open:";
const SEVERAL = "several";

/** A status's one choice (#357): "open:legal", "completed", "closed:legal", or SEVERAL for parallel stages. */
export function whereOf(m: StatusMap | undefined, several = false): string | null {
  if (!m) return several ? SEVERAL : null;
  if (m.outcome === "completed") return COMPLETED;
  if (m.outcome === "closed") return `${CLOSED}${m.stages?.[0] ?? ""}`;
  return several || (m.stages?.length ?? 0) !== 1 ? SEVERAL : `${OPEN}${m.stages?.[0] ?? ""}`;
}

/** Where a case with this status is, for a choice; "several" keeps the stages already picked. */
export function statusFor(choice: string, before?: StatusMap): StatusMap {
  if (choice === COMPLETED) return { outcome: "completed", stages: [] };
  if (choice.startsWith(CLOSED)) return { outcome: "closed", stages: [choice.slice(CLOSED.length)] };
  if (choice === SEVERAL) return { outcome: "open", stages: before?.outcome === "open" ? (before.stages ?? []) : [] };
  return { outcome: "open", stages: [choice.slice(OPEN.length)] };
}

/** The stages a "several stages" pick may hold: those picked, and those that run at the same time as every one of them. */
export function canJoin(stages: ImportStage[], picked: string[]): ImportStage[] {
  return stages.filter((s) => picked.includes(s.key) || picked.every((p) => s.parallel?.includes(p)));
}

/** A downloaded file saved by the browser under `name`. */
function save(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 0); // revoked at once, some browsers cancel the download
}

/** `record` with `key` set to `value`, or without `key` when `value` is null. */
function put<T>(record: Record<string, T>, key: string, value: T | null): Record<string, T> {
  const rest = Object.fromEntries(Object.entries(record).filter(([k]) => k !== key));
  return value === null ? rest : { ...rest, [key]: value };
}

/** Step 1: what to import, and the file. */
function PickFile({ ui, onDone }: { ui: AppUi | null; onDone: (found: SheetOut, sent: SheetIn) => void }) {
  const lists = useQuery({ queryKey: ["admin", "lists"], queryFn: () => must(api.GET("/app/admin/lists")) });
  const [what, setWhat] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const choices = [
    ...(ui?.flows ?? []).map((f) => ({
      value: `cases:${f.key}`,
      label: `${f.case_label_plural} (${f.name})`,
    })),
    { value: "people:", label: "People" },
    ...(lists.data ?? []).map((l) => ({ value: `list:${l.key}`, label: `List: ${l.label}` })),
  ];

  const [wantKind, wantTarget] = (what ?? "").split(":");
  const sheetFor = wantKind === "cases" || wantKind === "list" ? choices.find((c) => c.value === what)?.label : undefined;

  async function template() {
    const query = wantKind === "cases" ? { flow: wantTarget } : { list: wantTarget };
    try {
      const blob = await must(api.GET("/app/admin/imports/template", { params: { query }, parseAs: "blob" }));
      save(blob as Blob, `${wantTarget}-import.xlsx`);
    } catch (err) {
      notifyError(err instanceof Error ? err.message : "Couldn't make the sheet.");
    }
  }

  async function picked(file: File | null) {
    if (!file || !what) return;
    const [kind, target] = what.split(":") as [Kind, string];
    setBusy(true);
    try {
      const body = { kind, target: target || null, file_name: file.name, content: await base64(file) };
      onDone(await must(api.POST("/app/admin/imports", { body })), body);
    } catch (err) {
      notifyError(err instanceof Error ? err.message : "Couldn't read the sheet.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Stack gap="sm" maw={420}>
      <Select label="What to import" data={choices} value={what} onChange={setWhat} allowDeselect={false} />
      {sheetFor && (
        <Button variant="subtle" leftSection={<Download size={16} aria-hidden />} onClick={() => void template()} w="fit-content">
          {`Download a sheet for ${sheetFor}`}
        </Button>
      )}
      <FileInput
        label="Sheet (.xlsx or .csv)"
        description="A Google Sheet: File → Download → Microsoft Excel (.xlsx). Up to 5,000 rows."
        placeholder={what ? "Choose a file" : "First pick what to import"}
        accept=".xlsx,.csv"
        leftSection={<Upload size={16} aria-hidden />}
        disabled={!what || busy}
        onChange={(file) => void picked(file)}
      />
    </Stack>
  );
}

type FieldRow = { key: string; label: string; required: boolean };
const ID = "\u0000id";
const STATUS = "\u0000status";

/** The rows of the columns step: for sites the ID and Status columns, then every field, required ones first. */
export function fieldRows(found: ImportOut): FieldRow[] {
  const sites: FieldRow[] =
    found.kind === "cases"
      ? [
          { key: ID, label: "ID", required: true },
          { key: STATUS, label: "Status", required: true },
        ]
      : [];
  const fields = found.fields.map((f) => ({ key: f.key, label: f.label, required: !!f.required }));
  return [...sites, ...fields.filter((f) => f.required), ...fields.filter((f) => !f.required)];
}

/** The sheet column a field comes from. */
export function columnOf(m: ImportMapping, key: string): string | null {
  if (key === ID) return m.id_column ?? null;
  if (key === STATUS) return m.status_column ?? null;
  return Object.entries(m.columns ?? {}).find(([, k]) => k === key)?.[0] ?? null;
}

/** The mapping with `key` coming from `column` (null: from none). A column feeds one field, so it leaves any other. */
export function withColumn(m: ImportMapping, key: string, column: string | null): ImportMapping {
  const columns = Object.fromEntries(Object.entries(m.columns ?? {}).filter(([h, k]) => k !== key && h !== column));
  const out: ImportMapping = {
    ...m,
    columns,
    id_column: m.id_column === column ? null : m.id_column,
    status_column: m.status_column === column ? null : m.status_column,
  };
  if (key === ID) return { ...out, id_column: column };
  if (key === STATUS) return { ...out, status_column: column };
  return column === null ? out : { ...out, columns: { ...columns, [column]: key } };
}

/** "Site name needs a column", for each required field with none: Next waits for them. */
export function missingColumns(found: ImportOut, m: ImportMapping): string[] {
  return fieldRows(found)
    .filter((f) => f.required && !columnOf(m, f.key))
    .map((f) => `${f.label} needs a column`);
}

/** The tab and the row of headers the sheet was read by, each the person's to change: the file is read again (#744). */
function ReadAs({ found, busy, onChange }: { found: SheetOut; busy: boolean; onChange: (as: Pick<SheetIn, "tab" | "header_row">) => void }) {
  return (
    <Group align="flex-end" gap="sm">
      {found.tabs.length > 1 && (
        <Select
          label="Tab"
          data={found.tabs}
          value={found.tab}
          allowDeselect={false}
          disabled={busy}
          onChange={(tab) => tab && tab !== found.tab && onChange({ tab })}
        />
      )}
      <Select
        label="Row with the headers"
        data={found.first_lines.map((l) => ({ value: String(l.row), label: `Row ${l.row}: ${l.text}` }))}
        value={String(found.header_row)}
        allowDeselect={false}
        disabled={busy}
        onChange={(row) => row && Number(row) !== found.header_row && onChange({ tab: found.tab, header_row: Number(row) })}
        flex={1}
        maw={560}
      />
    </Group>
  );
}

/** Step 2: one row per field with the column it comes from, three sample values, and whether the API matched it by
 * name; the columns left over are listed as not imported. */
function Columns({ found, mapping, onChange }: { found: ImportOut; mapping: ImportMapping; onChange: (m: ImportMapping) => void }) {
  const headers = found.headers.map((h) => ({ value: h, label: h }));
  const rows = fieldRows(found);
  const dates = Object.values(mapping.dates ?? {}).flatMap((d) => [d.started, d.ended]);
  const used = new Set([...rows.map((f) => columnOf(mapping, f.key)), ...dates].filter((h): h is string => !!h));
  const left = found.headers.filter((h) => !used.has(h));
  return (
    <Stack gap="sm">
      <Table.ScrollContainer minWidth={640}>
        <Table aria-label="Columns">
          <Table.Thead>
            <Table.Tr>
              <Table.Th>Field</Table.Th>
              <Table.Th>Column</Table.Th>
              <Table.Th>Examples</Table.Th>
              <Table.Th>Match</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {rows.map((f) => {
              const column = columnOf(mapping, f.key);
              const guessed = column !== null && columnOf(found.mapping, f.key) === column;
              return (
                <Table.Tr key={f.key}>
                  <Table.Td>
                    <Group gap={6} wrap="nowrap">
                      <Text size="sm">{f.label}</Text>
                      {f.required && (
                        <Badge size="xs" variant="light">
                          Required
                        </Badge>
                      )}
                    </Group>
                  </Table.Td>
                  <Table.Td>
                    <Select
                      aria-label={`${f.label} comes from`}
                      placeholder="Not imported"
                      data={headers}
                      value={column}
                      clearable
                      onChange={(v) => onChange(withColumn(mapping, f.key, v))}
                    />
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm" c="dimmed">
                      {column
                        ? found.sample
                            .slice(0, 3)
                            .map((r) => r[column] ?? "")
                            .filter(Boolean)
                            .join(" · ")
                        : ""}
                    </Text>
                  </Table.Td>
                  <Table.Td>{guessed ? <Badge variant="light">Matched by name</Badge> : column ? <Badge variant="default">Chosen</Badge> : null}</Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      {left.length > 0 && <Text size="sm" c="dimmed">{`Not imported: ${left.join(", ")}`}</Text>}
    </Stack>
  );
}

const EMPTY = "\u0000empty";
/** Options a drop-down shows at once; a longer list (a data list's rows, #744) is searched. */
const LONG = 100;

/** The mapping with `value` of `field` matched to `option` (EMPTY: leave the field empty; null: no choice). */
export function withValue(m: ImportMapping, field: string, value: string, option: string | null): ImportMapping {
  const chosen = put(m.values?.[field] ?? {}, value, option === null ? null : option === EMPTY ? null : option);
  const kept = option === EMPTY ? { ...chosen, [value]: null } : chosen;
  return { ...m, values: put(m.values ?? {}, field, Object.keys(kept).length ? kept : null) };
}

/** The mapping with each value's suggested option chosen, where nothing was chosen for it yet; an exact match is sent
 * too when it isn't the option's id ("Level 1" is level 1), so what the page shows selected is what is imported. */
export function withSuggestions(m: ImportMapping, columns: ValueColumn[]): ImportMapping {
  let out = m;
  for (const c of columns)
    for (const v of c.values)
      if (v.suggested && v.suggested !== v.value && !(v.value in (out.values?.[c.field] ?? {}))) out = withValue(out, c.field, v.value, v.suggested);
  return out;
}

/** The mapped select columns' values (`POST …/values`), for the values step. */
function useValueColumns(found: ImportOut, mapping: ImportMapping, enabled: boolean) {
  return useQuery({
    enabled,
    queryKey: ["admin", "imports", found.id, "values", mapping.columns],
    queryFn: () => must(api.POST("/app/admin/imports/{import_id}/values", { params: { path: { import_id: found.id } }, body: mapping })),
  });
}

/** Step 3: each distinct value of a select, department or level column with its rows and the option it becomes,
 * those that aren't an option first; pre-filled with the API's suggestion. */
function Values({ columns, mapping, onChange }: { columns: ValueColumn[]; mapping: ImportMapping; onChange: (m: ImportMapping) => void }) {
  if (columns.length === 0) return <Text c="dimmed">No column here has a fixed list of options: nothing to match.</Text>;
  return (
    <Stack gap="lg">
      {columns.map((c) => {
        const options = [{ value: EMPTY, label: "Leave empty" }, ...c.options.map((o) => ({ value: o.id, label: o.label }))];
        return (
          <Stack key={c.column} gap="xs">
            <Text fw={600}>{`${c.label} (column ${c.column})`}</Text>
            <Table aria-label={`Values of ${c.column}`}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>In the sheet</Table.Th>
                  <Table.Th>Rows</Table.Th>
                  <Table.Th>Becomes</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {c.values.map((v) => {
                  const chosen = mapping.values?.[c.field];
                  const picked = chosen && v.value in chosen ? (chosen[v.value] ?? EMPTY) : v.exact ? v.suggested : null;
                  return (
                    <Table.Tr key={v.value}>
                      <Table.Td>
                        <Group gap={6}>
                          <Text size="sm">{v.value}</Text>
                          {!v.exact && (
                            <Badge size="xs" color="yellow" variant="light">
                              Not an option
                            </Badge>
                          )}
                        </Group>
                      </Table.Td>
                      <Table.Td>{v.rows}</Table.Td>
                      <Table.Td>
                        <Select
                          aria-label={`${v.value} becomes`}
                          placeholder="Pick an option"
                          data={options}
                          searchable={options.length > LONG}
                          limit={LONG}
                          value={picked ?? null}
                          onChange={(o) => onChange(withValue(mapping, c.field, v.value, o))}
                        />
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </Stack>
        );
      })}
    </Stack>
  );
}

/** Step 4 (sites): one row per status value with its rows, and one choice of where such a case is. */
function Statuses({ found, mapping, onChange }: { found: ImportOut; mapping: ImportMapping; onChange: (m: ImportMapping) => void }) {
  const [several, setSeveral] = useState<string[]>([]);
  const column = mapping.status_column;
  if (!column) return <Text c="dimmed">Pick the Status column first, on Columns.</Text>;
  const choices = [
    { group: "In a stage", items: found.stages.map((s) => ({ value: `${OPEN}${s.key}`, label: `In ${s.name}` })) },
    {
      group: "Ended",
      items: [{ value: COMPLETED, label: "Completed" }, ...found.stages.map((s) => ({ value: `${CLOSED}${s.key}`, label: `Closed in ${s.name}` }))],
    },
    { group: "Parallel work", items: [{ value: SEVERAL, label: "In several stages…" }] },
  ];
  // "several" with no stage picked yet isn't written: the dry run would refuse the whole mapping
  const set = (value: string, m: StatusMap) => onChange({ ...mapping, statuses: put(mapping.statuses ?? {}, value, m.outcome === "open" && !m.stages?.length ? null : m) });
  return (
    <Table.ScrollContainer minWidth={560}>
      <Table aria-label="Statuses">
        <Table.Thead>
          <Table.Tr>
            <Table.Th>Status in the sheet</Table.Th>
            <Table.Th>Rows</Table.Th>
            <Table.Th>Such a case is</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {(found.values[column] ?? []).map((value) => {
            const m = mapping.statuses?.[value];
            const choice = whereOf(m, several.includes(value));
            return (
              <Table.Tr key={value}>
                <Table.Td>{value}</Table.Td>
                <Table.Td>{found.counts?.[column]?.[value] ?? ""}</Table.Td>
                <Table.Td>
                  <Stack gap={6}>
                    <Select
                      aria-label={`${value} is`}
                      placeholder="Pick where it is"
                      data={choices}
                      value={choice}
                      allowDeselect={false}
                      onChange={(c) => {
                        if (!c) return;
                        setSeveral((x) => (c === SEVERAL ? [...x, value] : x.filter((v) => v !== value)));
                        set(value, statusFor(c, m));
                      }}
                    />
                    {choice === SEVERAL && (
                      <MultiSelect
                        aria-label={`${value}: its stages`}
                        placeholder="The stages running at once"
                        data={canJoin(found.stages, m?.stages ?? []).map((s) => ({ value: s.key, label: s.name }))}
                        value={m?.stages ?? []}
                        onChange={(stages) => set(value, { outcome: "open", stages })}
                      />
                    )}
                  </Stack>
                </Table.Td>
              </Table.Tr>
            );
          })}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

/** Step 5 (sites): per stage, the column holding the date it finished, if the sheet has one. */
function Dates({ found, mapping, onChange }: { found: ImportOut; mapping: ImportMapping; onChange: (m: ImportMapping) => void }) {
  const headers = found.headers.map((h) => ({ value: h, label: h }));
  return (
    <Group gap="sm">
      {found.stages.map((s) => (
        <Select
          key={s.key}
          label={`${s.name} finished on`}
          placeholder="No column"
          data={headers}
          clearable
          value={mapping.dates?.[s.key]?.ended ?? null}
          onChange={(v) => onChange({ ...mapping, dates: put(mapping.dates ?? {}, s.key, v ? { ended: v } : null) })}
          w={220}
        />
      ))}
    </Group>
  );
}

/** Where the rows to import will land (issue 346): "5 in a stage · 2 completed · 1 closed", so an import that would
 * close every site shows before it runs. */
export function outcomeCounts(rows: RowPlan[]): string {
  const ready = rows.filter((r) => r.action === "import");
  const count = (o: RowPlan["outcome"]) => ready.filter((r) => r.outcome === o).length;
  return `${count("open")} in a stage · ${count("completed")} completed · ${count("closed")} closed`;
}

/** Step 6: what each row will become, the problems grouped by kind first (#357); nothing is written. */
function DryRun({ dry, sites, onDownload }: { dry: DryRunOut; sites: boolean; onDownload: () => void }) {
  const problems = dry.problems ?? [];
  return (
    <Stack gap="xs">
      <Text>{`${dry.ready} to import, ${dry.skipped} imported before, ${dry.refused} refused.`}</Text>
      {sites && <Text fw={600}>{outcomeCounts(dry.rows)}</Text>}
      {problems.length > 0 && (
        <>
          <Table aria-label="Problems">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>Problem</Table.Th>
                <Table.Th>Rows</Table.Th>
                <Table.Th>First rows</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {problems.map((p) => (
                <Table.Tr key={`${p.kind}:${p.message}`}>
                  <Table.Td>{p.message}</Table.Td>
                  <Table.Td>{p.count}</Table.Td>
                  <Table.Td>{p.rows.join(", ") + (p.count > p.rows.length ? "…" : "")}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
          <Button variant="default" leftSection={<Download size={16} aria-hidden />} onClick={onDownload} w="fit-content">
            Download with problems
          </Button>
        </>
      )}
      {dry.warnings.map((w) => (
        <Alert key={w} color="yellow">
          {w}
        </Alert>
      ))}
      <Table.ScrollContainer minWidth={480}>
        <Table>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>Row</Table.Th>
              <Table.Th>ID</Table.Th>
              <Table.Th>Will</Table.Th>
              <Table.Th>Stage</Table.Th>
              <Table.Th>Problems</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {dry.rows.map((r) => (
              <Table.Tr key={r.row}>
                <Table.Td>{r.row}</Table.Td>
                <Table.Td>{r.ref ?? ""}</Table.Td>
                <Table.Td>{r.action === "import" ? (r.outcome ?? "import") : r.action}</Table.Td>
                <Table.Td>{(r.stages ?? []).join(", ")}</Table.Td>
                <Table.Td>{(r.errors ?? []).join("; ")}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </Stack>
  );
}

/** What an import brought in, as the page names it: "Sites", "People", "List: cities". */
function whatOf(ui: AppUi | null, i: PastImport): string {
  if (i.kind === "people") return "People";
  if (i.kind === "list") return `List: ${i.target ?? ""}`;
  const flow = ui?.flows.find((f) => f.key === i.target);
  return flow ? flow.case_label_plural : (i.target ?? "");
}

/** The latest imports (issue 346), each with Undo for a sites or list import that ran or was cut off midway, after a
 * confirmation: Undo is refused by the API once a site has had work, or for people, and that refusal is shown as it
 * says it. */
function PastImports({ ui }: { ui: AppUi | null }) {
  const queryClient = useQueryClient();
  const past = useQuery({ queryKey: ["admin", "imports"], queryFn: () => must(api.GET("/app/admin/imports")) });
  const [busy, setBusy] = useState<string | null>(null);
  const [asking, setAsking] = useState<PastImport | null>(null);
  if (past.isError) {
    return (
      <Alert color={TONE_COLORS.error} title="Couldn't load past imports">
        <Button variant="default" size="xs" onClick={() => void past.refetch()}>
          Retry
        </Button>
      </Alert>
    );
  }
  if (!past.data?.length) return null;

  async function undo(id: string) {
    setAsking(null);
    setBusy(id);
    try {
      await must(api.POST("/app/admin/imports/{import_id}/undo", { params: { path: { import_id: id } } }));
    } catch (e) {
      notifyError(e instanceof Error ? e.message : "Couldn't undo the import.");
    } finally {
      setBusy(null);
      await queryClient.invalidateQueries({ queryKey: ["admin", "imports"] });
    }
  }

  return (
    <Stack gap="xs">
      <Text fw={600}>Past imports</Text>
      <Table.ScrollContainer minWidth={640}>
        <Table aria-label="Past imports">
          <Table.Thead>
            <Table.Tr>
              <Table.Th>File</Table.Th>
              <Table.Th>What</Table.Th>
              <Table.Th>Rows</Table.Th>
              <Table.Th>When</Table.Th>
              <Table.Th>By</Table.Th>
              <Table.Th />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {past.data.map((i) => (
              <Table.Tr key={i.id}>
                <Table.Td>{i.file_name}</Table.Td>
                <Table.Td>{whatOf(ui, i)}</Table.Td>
                <Table.Td>{`${i.imported} imported · ${i.skipped} skipped · ${i.failed} failed`}</Table.Td>
                <Table.Td>{timeText(i.created_at)}</Table.Td>
                <Table.Td>{i.by ?? ""}</Table.Td>
                <Table.Td>
                  {i.status === "undone" ? (
                    <Text size="sm" c="dimmed">
                      Undone
                    </Text>
                  ) : (
                    (i.status === "done" || i.status === "running") &&
                    i.kind !== "people" && (
                      <Button variant="default" size="xs" loading={busy === i.id} onClick={() => setAsking(i)} aria-label={`Undo ${i.file_name}`}>
                        Undo
                      </Button>
                    )
                  )}
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      <Modal opened={asking !== null} onClose={() => setAsking(null)} title={`Undo ${asking?.file_name ?? ""}?`}>
        {asking && (
          <Stack>
            <Text size="sm">
              {asking.kind === "list"
                ? `Its ${asking.imported} rows are taken off the list.`
                : `Its ${asking.imported} ${whatOf(ui, asking).toLowerCase()} are deleted with their values. Nothing is undone if any of them has had work since.`}
            </Text>
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setAsking(null)}>
                Cancel
              </Button>
              <Button color={TONE_COLORS.error} onClick={() => void undo(asking.id)}>
                Undo import
              </Button>
            </Group>
          </Stack>
        )}
      </Modal>
    </Stack>
  );
}

const SITE_STEPS = ["What and file", "Columns", "Values", "Statuses", "Dates", "Dry run", "Import"];
const OTHER_STEPS = ["What and file", "Columns", "Values", "Dry run", "Import"];

export function Import({ ui }: { ui: AppUi | null }) {
  const [found, setFound] = useState<SheetOut | null>(null);
  const [sent, setSent] = useState<SheetIn | null>(null); // the file, to read it again another way
  const [mapping, setMapping] = useState<ImportMapping>({ columns: {}, dates: {}, statuses: {}, values: {} });
  const [active, setActive] = useState(0);
  const [dry, setDry] = useState<DryRunOut | null>(null);
  const [progress, setProgress] = useState<ProgressOut | null>(null);
  const [busy, setBusy] = useState(false);
  const path = found ? { params: { path: { import_id: found.id } } } : null;
  const steps = !found || found.kind === "cases" ? SITE_STEPS : OTHER_STEPS;
  const name = steps[active];
  const values = useValueColumns(found ?? ({ id: "" } as SheetOut), mapping, !!found && active >= 2);
  const missing = found ? missingColumns(found, mapping) : [];
  // the API's likely matches count as chosen until the admin picks otherwise, so they need no click
  const chosen = values.data ? withSuggestions(mapping, values.data) : mapping;

  // a dry run answered after the mapping changed is dropped: its choices are no longer the page's
  const asked = useRef(0);
  const change = (m: ImportMapping) => {
    asked.current++;
    setMapping(m);
    setDry(null);
  };

  async function step<T>(call: () => Promise<T>): Promise<T | null> {
    setBusy(true);
    try {
      return await call();
    } catch (e) {
      notifyError(e instanceof Error ? e.message : "Something went wrong.");
      return null;
    } finally {
      setBusy(false);
    }
  }

  // a new reading of the file: what was mapped, and the last one's dry run and import, no longer apply
  const start = (f: SheetOut) => {
    asked.current++;
    setFound(f);
    setMapping(f.mapping);
    setDry(null);
    setProgress(null);
  };

  const readAs = (as: Pick<SheetIn, "tab" | "header_row">) =>
    step(async () => {
      if (sent) start(await must(api.POST("/app/admin/imports", { body: { ...sent, ...as } })));
    });

  const dryRun = () =>
    step(async () => {
      if (!path) return;
      const n = asked.current;
      const got = await must(api.POST("/app/admin/imports/{import_id}/dry-run", { ...path, body: chosen }));
      if (n === asked.current) setDry(got);
    });

  const run = () =>
    step(async () => {
      if (!path) return;
      let now: ProgressOut;
      do {
        now = await must(api.POST("/app/admin/imports/{import_id}/run", path));
        setProgress(now);
      } while (!now.done);
    });

  const download = () =>
    step(async () => {
      if (!path || !found) return;
      const blob = await must(api.GET("/app/admin/imports/{import_id}/problems.xlsx", { ...path, parseAs: "blob" }));
      save(blob as Blob, `${found.file_name.replace(/\.[^.]+$/, "")}-problems.xlsx`);
    });

  // no step changes once the import runs, nor while its first batch is on its way: leaving then would strand its
  // progress and Undo on a step the page no longer shows (a first batch that failed lets the admin go back)
  const locked = !!progress || (name === "Import" && busy);

  const go = (to: number) => {
    setActive(to);
    if (steps[to] === "Dry run" && !dry) void dryRun();
  };

  const restart = () => {
    setFound(null);
    setSent(null);
    setActive(0);
    setDry(null);
    setProgress(null);
  };

  function content(): ReactNode {
    if (name === "What and file")
      return (
        <Stack gap="xl">
          <PickFile
            ui={ui}
            onDone={(f, body) => {
              setSent(body);
              start(f);
              setActive(1);
            }}
          />
          <PastImports ui={ui} />
        </Stack>
      );
    if (!found) return null;
    if (name === "Columns")
      return (
        <Stack gap="md">
          <Text size="sm" c="dimmed">{`${found.file_name}: ${found.total} rows.`}</Text>
          <ReadAs found={found} busy={busy} onChange={(as) => void readAs(as)} />
          {found.header_problem && (
            <Alert color="yellow">
              {`The row that looked most like the headers can't be them (${found.header_problem}), so row ${found.header_row} was read. Pick the right row, or correct the sheet and upload it again.`}
            </Alert>
          )}
          <Columns found={found} mapping={mapping} onChange={change} />
          {missing.map((m) => (
            <Alert key={m} color="yellow">
              {m}
            </Alert>
          ))}
        </Stack>
      );
    if (name === "Values")
      return values.isError ? (
        <Alert color={TONE_COLORS.error} title="Couldn't read the sheet's values">
          <Button variant="default" size="xs" onClick={() => void values.refetch()}>
            Retry
          </Button>
        </Alert>
      ) : values.isPending ? (
        <Text c="dimmed">Reading the values…</Text>
      ) : (
        <Values columns={values.data} mapping={chosen} onChange={change} />
      );
    if (name === "Statuses") return <Statuses found={found} mapping={chosen} onChange={change} />;
    if (name === "Dates") return <Dates found={found} mapping={chosen} onChange={change} />;
    if (name === "Dry run")
      return dry ? (
        <DryRun dry={dry} sites={found.kind === "cases"} onDownload={() => void download()} />
      ) : (
        <Button variant="default" loading={busy} onClick={() => void dryRun()} w="fit-content">
          Dry run
        </Button>
      );
    return progress ? (
      <Stack gap="sm">
        <Text fw={600}>{progress.done ? "Done" : `Importing… ${Math.round((100 * progress.position) / Math.max(progress.total, 1))}%`}</Text>
        <Text>{`${progress.imported} imported, ${progress.skipped} skipped, ${progress.failed} failed of ${progress.total}.`}</Text>
        {progress.errors.map((e) => (
          <Text key={e} size="sm" c="red">
            {e}
          </Text>
        ))}
        {progress.done && <PastImports ui={ui} />}
      </Stack>
    ) : (
      // the first batch failed (its error is shown): try again here
      <Button loading={busy} onClick={() => void run()} w="fit-content">
        {`Import ${dry?.ready ?? 0} rows`}
      </Button>
    );
  }

  return (
    <Stack gap="md">
      <PageHeader
        title="Import"
        description={`Bring in ${caseNouns().many} already under way, people or list rows from a sheet. A dry run shows what each row will become; nothing is written until you import.`}
        actions={found && <Button variant="default" onClick={restart}>Start over</Button>}
      />
      <Stepper active={active} onStepClick={(to) => !locked && go(to)} allowNextStepsSelect={false} size="sm">
        {steps.map((label, i) => (
          <Stepper.Step key={label} label={label}>
            {i === active && content()}
          </Stepper.Step>
        ))}
      </Stepper>
      {found && !locked && (
        <Group>
          {active > 0 && (
            <Button variant="default" onClick={() => go(active - 1)}>
              Back
            </Button>
          )}
          {name === "Dry run" ? (
            <Button
              loading={busy}
              disabled={!dry || dry.ready === 0}
              onClick={() => {
                go(active + 1);
                void run();
              }}
            >
              {`Import ${dry?.ready ?? 0} rows`}
            </Button>
          ) : (
            name !== "Import" && (
              <Button disabled={(name === "Columns" && missing.length > 0) || (name === "Values" && !values.isSuccess)} onClick={() => go(active + 1)}>
                Next
              </Button>
            )
          )}
        </Group>
      )}
    </Stack>
  );
}
