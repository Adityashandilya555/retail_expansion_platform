// `/app/admin/archive` (issue 555): the cases taken out of every list, with who archived each, when and why, and
// Restore; and its Junk (issue 556). For whoever some flow lets archive, restore or delete (client admins by default);
// the API lists what each may see.
import { Anchor, Button, Group, SegmentedControl, Stack } from "@mantine/core";
import { useInfiniteQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { archivedAt, useRestore } from "@zm/blocks/archive";
import { DataTable, PageHeader, StatusPill, type Column, type StatusTone } from "@zm/ui";
import { useState } from "react";
import { Link } from "react-router";
import { Deleted, Junk, JunkDialog } from "./Junk";
import { api, type AppUi } from "./session";

type ArchivedOut = components["schemas"]["ArchivedOut"];

const ENDED: Record<ArchivedOut["status"], [StatusTone, string]> = {
  open: ["warning", "Paused"],
  closing: ["warning", "Closing (cleanup)"],
  completed: ["done", "Completed"],
  closed: ["closed", "Closed"],
  withdrawn: ["closed", "Withdrawn"],
};

const VIEWS = {
  archive: ["Archive", "Cases taken out of every list, search and count. Nothing of them is deleted. Restoring one brings it back as it was."],
  junk: ["Junk", "Archived cases nobody needs. Nothing is deleted by moving a case here, and it can be taken out again."],
  deleted: ["Deleted", "Cases deleted for good, with all their data. This line is all that is left of each."],
} as const;
type View = keyof typeof VIEWS;

export function Archive({ ui }: { ui: AppUi }) {
  const [view, setView] = useState<View>("archive");
  return (
    <Stack gap="md">
      <PageHeader title="Archive" description={VIEWS[view][1]} />
      <Group>
        <SegmentedControl
          aria-label="Show"
          value={view}
          onChange={(v) => setView(v as View)}
          data={Object.entries(VIEWS).map(([value, [label]]) => ({ value, label }))}
        />
      </Group>
      {view === "archive" ? <Archived ui={ui} /> : view === "junk" ? <Junk ui={ui} onDeleted={() => setView("deleted")} /> : <Deleted ui={ui} />}
    </Stack>
  );
}

function Archived({ ui }: { ui: AppUi }) {
  const [junking, setJunking] = useState<string | null>(null);
  const [busy, restore] = useRestore();
  // 500 at a time, last archived first: the next page is what was archived before the last one shown
  const found = useInfiniteQuery({
    queryKey: ["app", "archive"],
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam }) => {
      const { data, error, response } = await api.GET("/app/archive", { params: { query: { before: pageParam } } });
      if (!data) throw new Error(error?.detail ?? "Request failed");
      return { rows: data, more: response.headers.get("X-Truncated") === "true" };
    },
    getNextPageParam: (last) => (last.more ? last.rows.at(-1)?.archived_at : undefined),
  });

  const columns: Column<ArchivedOut>[] = [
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
    ...(ui.flows.length > 1 ? [{ key: "flow", header: "Flow", render: (c: ArchivedOut) => ui.flows.find((f) => f.key === c.flow)?.name ?? c.flow }] : []),
    { key: "status", header: "Status", render: (c) => <StatusPill tone={ENDED[c.status][0]}>{ENDED[c.status][1]}</StatusPill> },
    { key: "by_name", header: "Archived by", render: (c) => c.by_name ?? "By itself" },
    { key: "archived_at", header: "When", render: (c) => archivedAt(c.archived_at), sortValue: (c) => c.archived_at },
    { key: "reason", header: "Why", render: (c) => c.reason ?? "—" },
    {
      key: "restore",
      header: "Actions",
      align: "right",
      render: (c) => (
        <Group gap="xs" justify="flex-end" wrap="nowrap">
          {c.can_restore && (
            <Button
              variant="subtle"
              size="xs"
              loading={busy === c.code}
              disabled={busy !== null}
              onClick={() => void restore(c.code)}
              aria-label={`Restore ${c.code}`}
            >
              Restore
            </Button>
          )}
          {c.can_junk && (
            <Button variant="subtle" size="xs" onClick={() => setJunking(c.code)} aria-label={`Move ${c.code} to Junk`}>
              Junk
            </Button>
          )}
        </Group>
      ),
    },
  ];

  return (
    <>
      <DataTable
        caption="Archived cases"
        columns={columns}
        rows={found.data?.pages.flatMap((p) => p.rows) ?? []}
        rowKey={(c) => c.code}
        loading={found.isPending}
        error={found.isError ? "Couldn't load the archive." : null}
        onRetry={() => void found.refetch()}
        emptyText="Nothing is archived"
      />
      {found.hasNextPage && (
        <Group justify="center">
          <Button variant="default" loading={found.isFetchingNextPage} onClick={() => void found.fetchNextPage()}>
            Load older ones
          </Button>
        </Group>
      )}
      {junking && <JunkDialog code={junking} act="junk" onClose={() => setJunking(null)} />}
    </>
  );
}
