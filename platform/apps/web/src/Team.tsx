// `/app/team` (S3-34, #501): the open steps the flows' policies let the user act on (by default those
// of the departments they lead), with who holds each and for how long, and what they may do: take a
// free one when the policy names them, reassign (or send back to its group) and release.
// A fixed route of the shell for whoever leads (`leads`), like People (D19).
import { Button, Group, Stack } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CaseCode, Reassign } from "@zm/blocks";
import type { components } from "@zm/api-client";
import { DataTable, notifyError, notifyInfo, PageHeader } from "@zm/ui";
import { useState } from "react";
import { api } from "./session";

type TeamTask = components["schemas"]["TeamTaskOut"];

/** `3d` from 72 hours, `5h` from 5. */
export const age = (hours: number) => (hours >= 48 ? `${Math.floor(hours / 24)}d` : `${hours}h`);

/** Take a free step, or release one to its group. */
function Move({ task, take }: { task: TeamTask; take: boolean }) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const label = take ? "Take" : "Release";
  return (
    <Button
      size="compact-sm"
      variant="default"
      loading={busy}
      aria-label={`${label} ${task.name}`}
      onClick={async () => {
        setBusy(true);
        try {
          const params = { path: { task_id: task.id } };
          const { data, error } = await (take
            ? api.POST("/app/tasks/{task_id}/claim", { params })
            : api.POST("/app/tasks/{task_id}/unclaim", { params }));
          if (!data) return notifyError(error?.detail ?? `Couldn't ${label.toLowerCase()} this step.`);
          if (take) notifyInfo("Taken", `${task.name} is yours, under My work.`);
          else notifyInfo("Released", `${task.name} is back with its group.`);
          await Promise.all(["team", "tasks", "case"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
        } finally {
          setBusy(false);
        }
      }}
    >
      {label}
    </Button>
  );
}

export function Team() {
  const team = useQuery({
    queryKey: ["app", "team"],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/team/tasks");
      if (!data) throw new Error(`GET /app/team/tasks answered ${response.status}`);
      return data;
    },
  });
  return (
    <Stack gap="md">
      <PageHeader title="Team" description="Open steps you may take over or reassign." />
      <DataTable
        caption="Team steps"
        rows={team.data ?? []}
        rowKey={(t) => t.id}
        loading={team.isPending}
        error={team.isError ? "Couldn't load the team's steps." : null}
        onRetry={() => void team.refetch()}
        emptyText="No open steps to take over or reassign."
        columns={[
          { key: "case_code", header: "Case", render: (t) => <CaseCode code={t.case_code} business={t.business_code} />, sortValue: (t) => t.case_code },
          { key: "name", header: "Step" },
          { key: "stage", header: "Stage", render: (t) => t.stage ?? "—" },
          { key: "holder", header: "Held by", render: (t) => t.assignee_name ?? "Unassigned", sortValue: (t) => t.assignee_name ?? "" },
          { key: "age", header: "Open", render: (t) => age(t.age_hours), sortValue: (t) => t.age_hours },
          {
            key: "actions",
            header: "Actions",
            render: (t) => (
              <Group gap="xs" wrap="nowrap">
                {t.can_take && <Move task={t} take />}
                <Reassign task={t} />
                {t.assignee && <Move task={t} take={false} />}
              </Group>
            ),
          },
        ]}
      />
      {/* #219: the overdue filter waits for the SLA escalation */}
    </Stack>
  );
}
