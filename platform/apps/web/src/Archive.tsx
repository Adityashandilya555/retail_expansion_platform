// `/app/admin/archive` (issue 555): the cases taken out of every list, with who archived each, when and why, and
// Restore. For whoever some flow lets archive or restore (client admins by default); the API lists what each may see.
import { Anchor, Button, Group, Stack } from "@mantine/core";
import { useInfiniteQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { archivedAt, useRestore } from "@zm/blocks/archive";
import { DataTable, PageHeader, StatusPill, type Column, type StatusTone } from "@zm/ui";
import { Link } from "react-router";
import { api, type AppUi } from "./session";

type ArchivedOut = components["schemas"]["ArchivedOut"];

const ENDED: Record<ArchivedOut["status"], [StatusTone, string]> = {
  open: ["warning", "Paused"],
  closing: ["warning", "Closing (cleanup)"],
  completed: ["done", "Completed"],
  closed: ["closed", "Closed"],
  withdrawn: ["closed", "Withdrawn"],
};

export function Archive({ ui }: { ui: AppUi }) {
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
      header: "Restore",
      align: "right",
      render: (c) =>
        c.can_restore && (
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
        ),
    },
  ];

  return (
    <Stack gap="md">
      <PageHeader title="Archive" description="Cases taken out of every list, search and count. Nothing of them is deleted. Restoring one brings it back as it was." />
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
    </Stack>
  );
}
