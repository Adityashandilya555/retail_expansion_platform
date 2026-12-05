// `/app/team` (S3-34): the open steps of the departments where the user leads, with who holds each
// and for how long, and the actions a lead has: reassign (or send back to its group) and release.
// A fixed route of the shell for level 2 and above, like People (D19).
import { Button, Group, Loader, Stack, Table, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Reassign } from "@zm/blocks";
import type { components } from "@zm/api-client";
import { notifyError, notifyInfo, PageHeader } from "@zm/ui";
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
      {team.isPending ? (
        <Loader aria-label="Loading the team's steps" />
      ) : team.isError ? (
        <Group>
          <Text c="red">Couldn't load the team's steps.</Text>
          <Button variant="default" onClick={() => void team.refetch()}>
            Retry
          </Button>
        </Group>
      ) : team.data.length === 0 ? (
        <Text c="dimmed">No open steps in your departments.</Text>
      ) : (
        <Table aria-label="Team steps" highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>Case</Table.Th>
              <Table.Th>Step</Table.Th>
              <Table.Th>Stage</Table.Th>
              <Table.Th>Held by</Table.Th>
              <Table.Th>Open</Table.Th>
              <Table.Th>Actions</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {team.data.map((t) => (
              <Table.Tr key={t.id}>
                <Table.Td>{t.case_code}</Table.Td>
                <Table.Td>{t.name}</Table.Td>
                <Table.Td>{t.stage ?? "—"}</Table.Td>
                <Table.Td>{t.assignee_name ?? "Unassigned"}</Table.Td>
                <Table.Td>{age(t.age_hours)}</Table.Td>
                <Table.Td>
                  <Group gap="xs" wrap="nowrap">
                    <Reassign task={t} />
                    {t.assignee && <Release task={t} />}
                  </Group>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      )}
      {/* #219: the overdue filter waits for the SLA escalation */}
    </Stack>
  );
}
