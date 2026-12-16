// `/app/admin/import` (S3-59): the client admin brings in work already in progress from a sheet (.xlsx or .csv; a
// Google Sheet is File → Download → .xlsx): sites placed at their real stage, people invited, or a data list's rows.
// Upload → map columns (and, for sites, each status to a stage) → dry run, which writes nothing → import, in batches
// with progress → summary, with undo while nothing has been done on the sites since. The API reads the sheet; this
// page only sends the file, so no spreadsheet parser is loaded here.
import { Alert, Button, Checkbox, FileInput, Group, Modal, Select, Stack, Table, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, PageHeader, timeText, TONE_COLORS } from "@zm/ui";
import { Upload } from "lucide-react";
import { useState } from "react";
import { must } from "./People";
import { api, type AppUi } from "./session";

type ImportOut = components["schemas"]["ImportOut"];
type ImportMapping = components["schemas"]["ImportMapping"];
type DryRunOut = components["schemas"]["DryRunOut"];
type ProgressOut = components["schemas"]["ProgressOut"];
type StatusMap = components["schemas"]["StatusMap"];
type PastImport = components["schemas"]["PastImport"];
type RowPlan = DryRunOut["rows"][number];
type Kind = ImportOut["kind"];

const SKIP = "";
const COMPLETED = "completed";
const CLOSED = "closed:";

/** A file's bytes as base64, which the API reads the sheet from. */
async function base64(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let raw = "";
  for (let i = 0; i < bytes.length; i += 0x8000) raw += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(raw);
}

/** A status's picks in the multi-select ("legal", "completed", "closed:legal") as where the case is. */
export function statusOf(picks: string[]): StatusMap | null {
  if (picks.includes(COMPLETED)) return { outcome: "completed", stages: [] };
  const closed = picks.find((p) => p.startsWith(CLOSED));
  if (closed) return { outcome: "closed", stages: [closed.slice(CLOSED.length)] };
  return picks.length ? { outcome: "open", stages: picks } : null;
}

/** `record` with `key` set to `value`, or without `key` when `value` is null. */
function put<T>(record: Record<string, T>, key: string, value: T | null): Record<string, T> {
  const rest = Object.fromEntries(Object.entries(record).filter(([k]) => k !== key));
  return value === null ? rest : { ...rest, [key]: value };
}

/** The ticks of one status row after a click: the box just ticked wins. "Completed" and "Closed in …" each stand
 * alone, so ticking one clears the rest; ticking a stage clears them, but keeps other stages (parallel work). */
export function nextPicks(before: string[], after: string[]): string[] {
  const added = after.find((p) => !before.includes(p));
  if (added === undefined) return after; // a box was unticked
  if (added === COMPLETED || added.startsWith(CLOSED)) return [added];
  return after.filter((p) => p !== COMPLETED && !p.startsWith(CLOSED));
}

function picksOf(m: StatusMap | undefined): string[] {
  if (!m) return [];
  if (m.outcome === "completed") return [COMPLETED];
  if (m.outcome === "closed") return m.stages?.map((s) => `${CLOSED}${s}`) ?? [];
  return m.stages ?? [];
}

/** Step 1: what to import, and the file. */
function PickFile({ ui, onDone }: { ui: AppUi | null; onDone: (found: ImportOut) => void }) {
  const lists = useQuery({ queryKey: ["admin", "lists"], queryFn: () => must(api.GET("/app/admin/lists")) });
  const [what, setWhat] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const choices = [
    ...(ui?.flows ?? []).map((f) => ({ value: `cases:${f.key}`, label: `${f.case_label}s (${f.name})` })),
    { value: "people:", label: "People" },
    ...(lists.data ?? []).map((l) => ({ value: `list:${l.key}`, label: `List: ${l.label}` })),
  ];

  async function picked(file: File | null) {
    if (!file || !what) return;
    const [kind, target] = what.split(":") as [Kind, string];
    setBusy(true);
    try {
      const body = { kind, target: target || null, file_name: file.name, content: await base64(file) };
      onDone(await must(api.POST("/app/admin/imports", { body })));
    } catch (err) {
      notifyError(err instanceof Error ? err.message : "Couldn't read the sheet.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Stack gap="sm" maw={420}>
      <Select label="What to import" data={choices} value={what} onChange={setWhat} allowDeselect={false} />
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

/** Step 2: map columns, and for sites the ID, status and date columns. */
function Mapping({ found, mapping, onChange }: { found: ImportOut; mapping: ImportMapping; onChange: (m: ImportMapping) => void }) {
  const fields = [{ value: SKIP, label: "Don't import" }, ...found.fields.map((f) => ({ value: f.key, label: f.label }))];
  const headers = found.headers.map((h) => ({ value: h, label: h }));
  const stages = found.stages.map((s) => ({ value: s.key, label: s.name }));
  // in one or more stages (parallel work), or ended: completed, or closed in a stage
  const outcomes = [
    ...stages,
    { value: COMPLETED, label: "Completed" },
    ...found.stages.map((s) => ({ value: `${CLOSED}${s.key}`, label: `Closed in ${s.name}` })),
  ];
  const sites = found.kind === "cases";
  const used = new Set([mapping.id_column, mapping.status_column]);
  const set = (part: Partial<ImportMapping>) => onChange({ ...mapping, ...part });

  return (
    <Stack gap="md">
      {sites && (
        <Group gap="sm">
          <Select label="ID column" data={headers} value={mapping.id_column ?? null} onChange={(v) => set({ id_column: v })} w={240} />
          <Select label="Status column" data={headers} value={mapping.status_column ?? null} onChange={(v) => set({ status_column: v })} w={240} />
        </Group>
      )}
      <Table.ScrollContainer minWidth={480}>
        <Table>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>Column</Table.Th>
              <Table.Th>Example</Table.Th>
              <Table.Th>Goes to</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {found.headers
              .filter((h) => !used.has(h))
              .map((h) => (
                <Table.Tr key={h}>
                  <Table.Td>{h}</Table.Td>
                  <Table.Td>{found.sample[0]?.[h] ?? ""}</Table.Td>
                  <Table.Td>
                    <Select
                      aria-label={`${h} goes to`}
                      data={fields}
                      value={mapping.columns?.[h] ?? SKIP}
                      onChange={(v) => set({ columns: put(mapping.columns, h, v || null) })}
                    />
                  </Table.Td>
                </Table.Tr>
              ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      {sites && mapping.status_column && (
        <Stack gap="xs">
          <Text fw={600}>Where each status is</Text>
          {(found.values[mapping.status_column] ?? []).map((value) => (
            <Checkbox.Group
              key={value}
              label={value}
              value={picksOf(mapping.statuses?.[value])}
              onChange={(picks) => set({ statuses: put(mapping.statuses, value, statusOf(nextPicks(picksOf(mapping.statuses?.[value]), picks))) })}
            >
              <Group gap="sm" mt={4}>
                {outcomes.map((o) => (
                  <Checkbox key={o.value} value={o.value} label={o.label} />
                ))}
              </Group>
            </Checkbox.Group>
          ))}
          <Text fw={600} mt="sm">
            When stages finished (optional)
          </Text>
          <Group gap="sm">
            {found.stages.map((s) => (
              <Select
                key={s.key}
                label={`${s.name} finished on`}
                data={headers}
                clearable
                value={mapping.dates?.[s.key]?.ended ?? null}
                onChange={(v) => set({ dates: put(mapping.dates, s.key, v ? { ended: v } : null) })}
                w={220}
              />
            ))}
          </Group>
        </Stack>
      )}
    </Stack>
  );
}

/** Where the rows to import will land (issue 346): "5 in a stage · 2 completed · 1 closed", so an import that would
 * close every site shows before it runs. */
export function outcomeCounts(rows: RowPlan[]): string {
  const ready = rows.filter((r) => r.action === "import");
  const count = (o: RowPlan["outcome"]) => ready.filter((r) => r.outcome === o).length;
  return `${count("open")} in a stage · ${count("completed")} completed · ${count("closed")} closed`;
}

function DryRun({ dry, sites }: { dry: DryRunOut; sites: boolean }) {
  return (
    <Stack gap="xs">
      <Text>{`${dry.ready} to import, ${dry.skipped} imported before, ${dry.refused} refused.`}</Text>
      {sites && <Text fw={600}>{outcomeCounts(dry.rows)}</Text>}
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
  return flow ? `${flow.case_label}s` : (i.target ?? "");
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

export function Import({ ui }: { ui: AppUi | null }) {
  const [found, setFound] = useState<ImportOut | null>(null);
  const [mapping, setMapping] = useState<ImportMapping>({ columns: {}, dates: {}, statuses: {}, values: {} });
  const [dry, setDry] = useState<DryRunOut | null>(null);
  const [progress, setProgress] = useState<ProgressOut | null>(null);
  const [busy, setBusy] = useState(false);
  const [undone, setUndone] = useState<number | null>(null);
  const path = found ? { params: { path: { import_id: found.id } } } : null;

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

  const dryRun = () =>
    step(async () => {
      if (!path) return;
      setDry(await must(api.POST("/app/admin/imports/{import_id}/dry-run", { ...path, body: mapping })));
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

  const undo = () =>
    step(async () => {
      if (!path) return;
      setUndone((await must(api.POST("/app/admin/imports/{import_id}/undo", path))).count);
    });

  const restart = () => {
    setFound(null);
    setDry(null);
    setProgress(null);
    setUndone(null);
  };

  return (
    <Stack gap="md">
      <PageHeader
        title="Import"
        description="Bring in sites already under way, people or list rows from a sheet. A dry run shows what each row will become; nothing is written until you import."
        actions={found && <Button variant="default" onClick={restart}>Start over</Button>}
      />
      {!found ? (
        <Stack gap="xl">
          <PickFile
            ui={ui}
            onDone={(f) => {
              setFound(f);
              setMapping(f.mapping);
            }}
          />
          <PastImports ui={ui} />
        </Stack>
      ) : progress ? (
        <Stack gap="sm">
          <Text fw={600}>{progress.done ? "Done" : `Importing… ${Math.round((100 * progress.position) / Math.max(progress.total, 1))}%`}</Text>
          <Text>{`${progress.imported} imported, ${progress.skipped} skipped, ${progress.failed} failed of ${progress.total}.`}</Text>
          {progress.errors.map((e) => (
            <Text key={e} size="sm" c="red">
              {e}
            </Text>
          ))}
          {progress.done && found.kind !== "people" && undone === null && (
            <Group>
              <Button variant="default" loading={busy} onClick={() => void undo()}>
                Undo this import
              </Button>
            </Group>
          )}
          {undone !== null && <Text>{`Undone: ${undone} removed.`}</Text>}
        </Stack>
      ) : (
        <Stack gap="md">
          <Text size="sm" c="dimmed">{`${found.file_name}: ${found.total} rows.`}</Text>
          <Mapping
            found={found}
            mapping={mapping}
            onChange={(m) => {
              setMapping(m);
              setDry(null);
            }}
          />
          <Group>
            <Button variant="default" loading={busy && !dry} onClick={() => void dryRun()}>
              Dry run
            </Button>
            {dry && (
              <Button loading={busy} disabled={dry.ready === 0} onClick={() => void run()}>
                {`Import ${dry.ready} rows`}
              </Button>
            )}
          </Group>
          {dry && <DryRun dry={dry} sites={found.kind === "cases"} />}
        </Stack>
      )}
    </Stack>
  );
}

