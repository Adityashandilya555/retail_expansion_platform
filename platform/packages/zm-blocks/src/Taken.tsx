import { Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { StatusPill } from "@zm/ui";
import { useBlocksApi } from "./api";

/** "Taken by <name>" (issue 500): steps someone else has now that were mine or are offered to me; on a case page (`code`)
 * that case's, in the inbox the ones I held. A status, never a link: the step isn't mine to open. Nothing while it loads or fails. */
export function TakenSteps({ code, flow }: { code?: string; flow?: string }) {
  const api = useBlocksApi();
  const taken = useQuery({
    queryKey: ["app", "tasks", "taken", code ?? null],
    queryFn: async () => (await api.GET("/app/tasks/taken", { params: { query: { case: code } } })).data ?? [],
  });
  const rows = (taken.data ?? []).filter((t) => !flow || t.flow === flow);
  if (rows.length === 0) return null;
  return (
    <Stack gap={4} role="list" aria-label="Taken by others">
      {rows.map((t) => (
        <Group key={t.task_id} gap="xs" role="listitem">
          <Text size="sm">{[!code && t.case_code, t.name, t.item].filter(Boolean).join(" · ")}</Text>
          <StatusPill tone="queued">Taken by {t.by_name ?? "someone else"}</StatusPill>
        </Group>
      ))}
    </Stack>
  );
}
