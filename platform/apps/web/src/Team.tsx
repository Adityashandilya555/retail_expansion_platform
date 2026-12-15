// `/app/team` (S3-34): the open steps of the departments where the user leads, with who holds each
// and for how long, and the actions a lead has: reassign (or send back to its group) and release.
// A fixed route of the shell for level 2 and above, like People (D19).
import { Button, Code, Group, Stack } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Reassign } from "@zm/blocks";
import type { components } from "@zm/api-client";
import { DataTable, notifyError, notifyInfo, PageHeader } from "@zm/ui";
import { useState } from "react";
import { api } from "./session";

type TeamTask = components["schemas"]["TeamTaskOut"];

/** `3d` from 72 hours, `5h` from 5. */
export const age = (hours: number) => (hours >= 48 ? `${Math.floor(hours / 24)}d` : `${hours}h`);

function Release({ task }: { task: TeamTask }) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  return (
    <Button
      size="compact-sm"
      variant="default"
      loading={busy}
      aria-label={`Release ${task.name}`}
      onClick={async () => {
        setBusy(true);
        try {
          const { data, error } = await api.POST("/app/tasks/{task_id}/unclaim", { params: { path: { task_id: task.id } } });
          if (!data) return notifyError(error?.detail ?? "Couldn't release this step.");
          notifyInfo("Released", `${task.name} is back with its group.`);
          await Promise.all(["team", "tasks", "case"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
        } finally {
          setBusy(false);
        }
      }}
    >
      Release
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
      <PageHeader title="Team" description="Open steps in the departments you lead." />
      <DataTable
        caption="Team steps"
        rows={team.data ?? []}
        rowKey={(t) => t.id}
        loading={team.isPending}
        error={team.isError ? "Couldn't load the team's steps." : null}
        onRetry={() => void team.refetch()}
        emptyText="No open steps in your departments."
        columns={[
          { key: "case_code", header: "Case", render: (t) => <Code>{t.case_code}</Code>, sortValue: (t) => t.case_code },
          { key: "name", header: "Step" },
          { key: "stage", header: "Stage", render: (t) => t.stage ?? "—" },
          { key: "holder", header: "Held by", render: (t) => t.assignee_name ?? "Unassigned", sortValue: (t) => t.assignee_name ?? "" },
          { key: "age", header: "Open", render: (t) => age(t.age_hours), sortValue: (t) => t.age_hours },
          {
            key: "actions",
            header: "Actions",
            render: (t) => (
              <Group gap="xs" wrap="nowrap">
                <Reassign task={t} />
                {t.assignee && <Release task={t} />}
              </Group>
            ),
          },
        ]}
      />
      {/* #219: the overdue filter waits for the SLA escalation */}
    </Stack>
  );
}
