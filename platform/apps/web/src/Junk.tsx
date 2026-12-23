// The Junk and Deleted views of the Archive page (issue 556): take a case out again, or delete it for good with all its
// data. The API says what each person may do with each case; nobody deletes until the flow names who.
import { Alert, Anchor, Button, Group, Modal, Skeleton, Stack, Text, Textarea, TextInput } from "@mantine/core";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { archivedAt } from "@zm/blocks/archive";
import { DataTable, notifyInfo, StatusPill, type Column } from "@zm/ui";
import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import { must } from "./People";
import { api, type AppUi } from "./session";

type JunkedOut = components["schemas"]["JunkedOut"];
type DeletedOut = components["schemas"]["DeletedOut"];
type Act = "junk" | "out" | "delete" | "agree";

const some = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;
const flowName = (ui: AppUi, key: string) => ui.flows.find((f) => f.key === key)?.name ?? key;

const FAILED = "That didn't work. Try again.";
const TITLE: Record<Act, (code: string) => string> = {
  junk: (code) => `Move ${code} to Junk`,
  out: (code) => `Take ${code} out of Junk`,
  delete: (code) => `Delete ${code} for good`,
  agree: (code) => `Delete ${code} for good`,
};
const SEND: Record<Act, string> = { junk: "Move to Junk", out: "Take out", delete: "Ask to delete", agree: "Agree and delete" };

/** A list the API gives 500 at a time, last moved first (`at`), and the button for the next ones: those moved before
 * the last one shown. */
export function useOlder<Row>(key: string, at: (row: Row) => string, get: (before?: string) => Promise<{ data?: Row[]; error?: { detail?: string | null }; response: Response }>) {
  const found = useInfiniteQuery({
    queryKey: ["app", key],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }) => {
      const { data, error, response } = await get(pageParam);
      if (!data) throw new Error(error?.detail ?? "Request failed");
      return { rows: data, more: response.headers.get("X-Truncated") === "true" };
    },
    getNextPageParam: (last) => (last.more ? last.rows.slice(-1).map(at)[0] : undefined),
  });
  const older = found.hasNextPage && (
    <Group justify="center">
      <Button variant="default" loading={found.isFetchingNextPage} onClick={() => void found.fetchNextPage()}>
        Load older ones
      </Button>
    </Group>
  );
  return { found, rows: found.data?.pages.flatMap((p) => p.rows) ?? [], older };
}

/** What goes, and the linked cases: read before anyone can confirm. */
function WhatGoes({ code, children: form }: { code: string; children: ReactNode }) {
  const found = useQuery({
    queryKey: ["app", "junk", code],
    queryFn: () => must(api.GET("/app/cases/{code}/junk/delete", { params: { path: { code } } })),
    gcTime: 0,
  });
  if (found.isPending) return <Skeleton h={120} />;
  if (found.isError) return <Alert color="red">Couldn't read what would be deleted. Close this and try again.</Alert>;
  const { steps, files, comments, parent, children, hidden_children } = found.data;
  const opened = [...children, ...(hidden_children > 0 ? [`${some(hidden_children, "case")} you can't see`] : [])];
  return (
    <>
      <Alert color="red" title="This can't be undone">
        <Text size="sm">
          {some(steps, "step")}, {some(files, "file")} and {some(comments, "comment")} go, with all the case's values and history. One line stays in the log: the code, who, when and why. Reports
          forget its dates within a day; database backups keep the data until they expire.
        </Text>
      </Alert>
      {parent && (
        <Text size="sm">
          {parent.code ?? "A case you can't see"} opened this case{parent.waiting && " and waits for it: it goes on, as when this one ended or was withdrawn"}. It isn't deleted.
        </Text>
      )}
      {opened.length > 0 && <Text size="sm">Cases it opened, which aren't deleted: {opened.join(", ")}.</Text>}
      <Text size="sm">Two people have to want this: one asks, another agrees.</Text>
      {form}
    </>
  );
}

/** One dialog for the four acts: move to Junk, take out, delete, agree. */
export function JunkDialog({ code, act, asked, onClose, onDone }: { code: string; act: Act; asked?: JunkedOut["asked"]; onClose: () => void; onDone?: () => void }) {
  const queries = useQueryClient();
  const [reason, setReason] = useState("");
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const deletes = act === "delete" || act === "agree";
  const send = async () => {
    const path = { params: { path: { code } } };
    const why = reason.trim();
    setBusy(true);
    setRefused(null);
    try {
      const { data, error } = await (act === "junk"
        ? api.POST("/app/cases/{code}/junk", { ...path, body: { reason: why } })
        : act === "out"
          ? api.POST("/app/cases/{code}/junk/restore", { ...path, body: { reason: why || null } })
          : act === "delete"
            ? api.POST("/app/cases/{code}/junk/delete", { ...path, body: { reason: why, code: typed.trim() } })
            : api.POST("/app/cases/{code}/junk/agree", { ...path, body: { code: typed.trim() } }));
      if (!data) return setRefused(error?.detail ?? FAILED);
      const begun = "state" in data && data.state === "deleting";
      notifyInfo(begun ? "Being deleted" : deletes ? "Someone else has to agree" : act === "junk" ? "In Junk" : "Back in the Archive", code);
      onClose();
      if (begun) onDone?.();
      await queries.invalidateQueries({ queryKey: ["app"] });
    } catch {
      setRefused(FAILED);
    } finally {
      setBusy(false);
    }
  };
  const ready = (act === "out" || act === "agree" || reason.trim() !== "") && (!deletes || typed.trim() === code);
  const form = (
    <>
      {act === "agree" && asked && (
        <Text size="sm">
          {asked.by_name ?? "Someone"} asked on {archivedAt(asked.at)}: {asked.reason}
        </Text>
      )}
      {act !== "agree" && (
        <Textarea
          label="Reason"
          description={act === "delete" ? "It stays in the log for good: don't write names or other personal data." : "Shown in the case's activity."}
          required={act !== "out"}
          maxLength={1000}
          value={reason}
          onChange={(e) => setReason(e.currentTarget.value)}
        />
      )}
      {deletes && <TextInput label={`Type ${code} to confirm`} required autoComplete="off" value={typed} onChange={(e) => setTyped(e.currentTarget.value)} />}
      {refused && (
        <Text size="sm" c="red" role="alert">
          {refused}
        </Text>
      )}
      <Group justify="flex-end">
        <Button variant="default" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button color={deletes ? "red" : undefined} loading={busy} disabled={!ready} onClick={() => void send()}>
          {SEND[act]}
        </Button>
      </Group>
    </>
  );
  return (
    <Modal opened onClose={() => !busy && onClose()} title={TITLE[act](code)}>
      <Stack gap="sm">{deletes ? <WhatGoes code={code}>{form}</WhatGoes> : form}</Stack>
    </Modal>
  );
}

export function Junk({ ui, onDeleted }: { ui: AppUi; onDeleted: () => void }) {
  const [open, setOpen] = useState<{ row: JunkedOut; act: Act } | null>(null);
  const { found, rows, older } = useOlder<JunkedOut>("junk", (c) => c.junked_at, (before) => api.GET("/app/junk", { params: { query: { before } } }));
  const button = (row: JunkedOut, act: Act, label: string) => (
    <Button variant="subtle" size="xs" color={act === "out" ? undefined : "red"} onClick={() => setOpen({ row, act })} aria-label={`${label} ${row.code}`}>
      {label}
    </Button>
  );
  const columns: Column<JunkedOut>[] = [
    {
      key: "code",
      header: "Code",
      render: (c) => (
        <Anchor component={Link} size="sm" to={`/app/cases/${encodeURIComponent(c.code)}`} style={{ whiteSpace: "nowrap" }}>
          {c.code}
        </Anchor>
      ),
      sortValue: (c) => c.code,
    },
    { key: "title", header: "Name", sortValue: (c) => c.title },
    ...(ui.flows.length > 1 ? [{ key: "flow", header: "Flow", render: (c: JunkedOut) => flowName(ui, c.flow) }] : []),
    { key: "by_name", header: "Moved by", render: (c) => c.by_name ?? "—" },
    { key: "junked_at", header: "When", render: (c) => archivedAt(c.junked_at), sortValue: (c) => c.junked_at },
    {
      key: "reason",
      header: "Why",
      render: (c) => (
        <>
          {c.reason ?? "—"}
          {c.asked && <Text size="xs">{c.asked.by_name ?? "Someone"} asked to delete it: someone else has to agree.</Text>}
        </>
      ),
    },
    {
      key: "act",
      header: "Actions",
      align: "right",
      render: (c) => (
        <Group gap="xs" justify="flex-end" wrap="nowrap">
          {c.can_take_out && button(c, "out", "Take out")}
          {c.can_agree && button(c, "agree", "Agree")}
          {c.can_delete && button(c, "delete", "Delete")}
        </Group>
      ),
    },
  ];
  return (
    <>
      <DataTable
        caption="Cases in Junk"
        columns={columns}
        rows={rows}
        rowKey={(c) => c.code}
        loading={found.isPending}
        error={found.isError ? "Couldn't load Junk." : null}
        onRetry={() => void found.refetch()}
        emptyText="Junk is empty"
      />
      {older}
      {open && <JunkDialog code={open.row.code} act={open.act} asked={open.row.asked} onClose={() => setOpen(null)} onDone={onDeleted} />}
    </>
  );
}

/** Being deleted, and the one line each deleted case leaves. */
export function Deleted({ ui }: { ui: AppUi }) {
  const found = useQuery({
    queryKey: ["app", "junk", "log"],
    queryFn: () => must(api.GET("/app/junk/deleted")),
    refetchInterval: (q) => (q.state.data?.some((r) => r.state === "deleting") ? 30_000 : false),
  });
  const columns: Column<DeletedOut>[] = [
    { key: "code", header: "Code", sortValue: (c) => c.code },
    ...(ui.flows.length > 1 ? [{ key: "flow", header: "Flow", render: (c: DeletedOut) => flowName(ui, c.flow) }] : []),
    { key: "state", header: "Status", render: (c) => <StatusPill tone={c.state === "done" ? "closed" : "warning"}>{c.state === "done" ? "Deleted" : "Being deleted"}</StatusPill> },
    { key: "by_name", header: "By", render: (c) => `${c.by_name ?? "Someone who left"}, agreed by ${c.agreed_by_name ?? "someone who left"}` },
    { key: "at", header: "When", render: (c) => archivedAt(c.at), sortValue: (c) => c.at },
    { key: "reason", header: "Why" },
  ];
  return (
    <DataTable
      caption="Deleted cases"
      columns={columns}
      rows={found.data ?? []}
      rowKey={(c) => `${c.code} ${c.at}`}
      loading={found.isPending}
      error={found.isError ? "Couldn't load the deleted cases." : null}
      onRetry={() => void found.refetch()}
      emptyText="Nothing was deleted"
    />
  );
}
