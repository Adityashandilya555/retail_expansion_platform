// `/app/admin/lists` (S3-56): the client admin keeps the client's data lists (cost centres, cities, projects): adds and
// edits rows and deactivates them, never deletes them, so a case that picked one keeps showing it. A fixed route of the
// shell for client admins, like People. The lists' columns come from the release; a new row is offered at once.
import { Button, Drawer, Group, Select, Stack, Switch, Text, TextInput } from "@mantine/core";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, notifyError, PageHeader, type Column } from "@zm/ui";
import { Plus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { must, save, type Errors } from "./People";
import { api } from "./session";

type ListOut = components["schemas"]["ListOut"];
type RowOut = components["schemas"]["RowOut"];
type ColumnOut = ListOut["columns"][number];
type Values = Record<string, unknown>;

const text = (v: unknown) => (v === null || v === undefined ? "" : typeof v === "boolean" ? (v ? "Yes" : "No") : String(v));

/** One column's input, by its type. */
function ValueInput({ column, value, error, onChange }: { column: ColumnOut; value: unknown; error?: string; onChange: (v: unknown) => void }) {
  if (column.type === "number" || column.type === "currency") {
    // a plain input (NumberInput would add its own chunk to the app): the API checks it is a number
    const shown = typeof value === "number" ? String(value) : typeof value === "string" ? value : "";
    return (
      <TextInput
        label={column.label}
        inputMode="decimal"
        error={error}
        value={shown}
        onChange={(e) => {
          const raw = e.currentTarget.value.trim();
          onChange(raw === "" ? null : Number.isFinite(Number(raw)) ? Number(raw) : raw);
        }}
      />
    );
  }
  if (column.type === "yes_no") {
    return <Switch label={column.label} error={error} checked={value === true} onChange={(e) => onChange(e.currentTarget.checked)} />;
  }
  const hint = column.type === "date" ? "YYYY-MM-DD" : column.type === "user" ? "The person's id" : undefined;
  return <TextInput label={column.label} description={hint} error={error} value={text(value)} onChange={(e) => onChange(e.currentTarget.value)} />;
}

/** Adds a row, or edits one (`row`). */
function RowDrawer({ list, row, onClose }: { list: ListOut; row: RowOut | null | "new"; onClose: () => void }) {
  const queries = useQueryClient();
  const editing = row !== null && row !== "new" ? row : null;
  const [values, setValues] = useState<Values>(() => ({ ...(editing?.values ?? {}) }));
  const [errors, setErrors] = useState<Errors>({});
  const [busy, setBusy] = useState(false);
  const path = { params: { path: { key: list.key } } };

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    const body = { values };
    const failed = await save(
      editing
        ? api.PATCH("/app/admin/lists/{key}/rows/{row_id}", { params: { path: { key: list.key, row_id: editing.id } }, body })
        : api.POST("/app/admin/lists/{key}/rows", { ...path, body }),
    );
    setBusy(false);
    if (failed) return setErrors(failed);
    await queries.invalidateQueries({ queryKey: ["admin", "lists"] });
    onClose();
  }

  return (
    <Drawer opened={row !== null} onClose={onClose} position="right" title={editing ? `Edit row of ${list.label}` : `Add to ${list.label}`}>
      <form onSubmit={(e) => void submit(e)}>
        <Stack gap="sm">
          {list.columns.map((c) => (
            <ValueInput key={c.key} column={c} value={values[c.key]} error={errors[`/values/${c.key}`]} onChange={(v) => setValues((x) => ({ ...x, [c.key]: v }))} />
          ))}
          {errors["/values"] && (
            <Text size="sm" c="red">
              {errors["/values"]}
            </Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" loading={busy}>
              {editing ? "Save" : "Add row"}
            </Button>
          </Group>
        </Stack>
      </form>
    </Drawer>
  );
}

export function Lists() {
  const queries = useQueryClient();
  const lists = useQuery({ queryKey: ["admin", "lists"], queryFn: () => must(api.GET("/app/admin/lists")) });
  const [picked, setPicked] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [q, setQ] = useState("");
  const [inactive, setInactive] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [editing, setEditing] = useState<RowOut | null | "new">(null);
  const list = lists.data?.find((x) => x.key === picked) ?? lists.data?.[0];
  const rows = useQuery({
    queryKey: ["admin", "lists", list?.key, page, q, inactive],
    enabled: !!list,
    placeholderData: keepPreviousData,
    queryFn: () => must(api.GET("/app/admin/lists/{key}/rows", { params: { path: { key: list?.key ?? "" }, query: { page, q, inactive } } })),
  });
  const reset = () => {
    setPage(1);
    setSelected([]);
  };

  async function deactivate() {
    if (!list) return;
    try {
      await must(api.POST("/app/admin/lists/{key}/deactivate", { params: { path: { key: list.key } }, body: { ids: selected, active: inactive } }));
      setSelected([]);
      await queries.invalidateQueries({ queryKey: ["admin", "lists"] });
    } catch (e) {
      notifyError(e instanceof Error ? e.message : "Couldn't change the rows.");
    }
  }

  const columns: Column<RowOut>[] = (list?.columns ?? []).map((c) => ({
    key: c.key,
    header: c.label,
    align: c.type === "number" || c.type === "currency" ? "right" : "left",
    render: (r) => text(r.values[c.key]),
  }));
  const label = (r: unknown) => text(Object.values((r as RowOut).values)[0]);

  return (
    <Stack gap="md">
      <PageHeader
        title="Lists"
        description="The data your forms pick from. A row you add is offered at once; a deactivated row isn't offered, and the cases that picked it keep it."
        actions={
          list && (
            <Button leftSection={<Plus size={16} aria-hidden />} onClick={() => setEditing("new")}>
              Add row
            </Button>
          )
        }
      />
      {lists.data?.length === 0 && <Text c="dimmed">The published workflow has no lists yet.</Text>}
      {list && (
        <>
          <Group gap="sm" align="flex-end">
            <Select
              label="List"
              data={(lists.data ?? []).map((x) => ({ value: x.key, label: `${x.label} (${x.active_rows})` }))}
              value={list.key}
              allowDeselect={false}
              onChange={(v) => {
                setPicked(v);
                reset();
              }}
              w={260}
            />
            <TextInput
              type="search"
              label="Search"
              value={q}
              onChange={(e) => {
                setQ(e.currentTarget.value);
                reset();
              }}
              w={240}
            />
            <Switch
              label="Show deactivated rows"
              checked={inactive}
              onChange={(e) => {
                setInactive(e.currentTarget.checked);
                reset();
              }}
              mb={6}
            />
            {selected.length > 0 && (
              <Button variant="default" onClick={() => void deactivate()} mb={0}>
                {`${inactive ? "Reactivate" : "Deactivate"} ${selected.length}`}
              </Button>
            )}
          </Group>
          <DataTable
            caption={list.label}
            columns={columns}
            rows={rows.data?.rows ?? []}
            rowKey={(r) => r.id}
            onRowClick={(r) => setEditing(r)}
            loading={rows.isPending}
            error={rows.isError ? "Couldn't load the rows." : null}
            onRetry={() => void rows.refetch()}
            emptyText={q ? "No rows match" : inactive ? "No deactivated rows" : "No rows yet"}
            selection={{ selected, onChange: setSelected, label }}
            paging={{ page, total: rows.data?.total ?? 0, perPage: rows.data?.per_page ?? 50, onPageChange: setPage }}
          />
          {editing !== null && <RowDrawer key={editing === "new" ? "new" : editing.id} list={list} row={editing} onClose={() => setEditing(null)} />}
        </>
      )}
    </Stack>
  );
}
