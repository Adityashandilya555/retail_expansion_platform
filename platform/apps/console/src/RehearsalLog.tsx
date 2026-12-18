// Versions in a rehearsal (#362): Running sites (the release change and its moves, as for any client) and the rehearsal log: releases,
// sample batches and imports, moves with their changed decisions (#366/#367, once moves record them) and the purge
// (#363), newest first. Made for the Rehearsal tab (#359); until it exists the client page shows it while not live.
import { Button, List, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { Notice, StatusPill, timeText, type StatusTone } from "@zm/ui";
import { RunningSites } from "./RunningSites";
import { api, must } from "./session";

type LogEntryOut = components["schemas"]["LogEntryOut"];

const STATUS: Record<string, [StatusTone, string]> = {
  running: ["open", "Running"],
  pending: ["queued", "Pending"],
  ready: ["queued", "Ready"],
  done: ["done", "Done"],
  failed: ["warning", "Failed"],
  needs_human: ["warning", "Needs a person"],
  undone: ["closed", "Undone"],
};

export function RehearsalLog({ clientId }: { clientId: string }) {
  const log = useQuery({
    // under ["migration", clientId]: Running sites refreshes it when a move finishes
    queryKey: ["migration", clientId, "rehearsal-log"],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/log", { params: { path: { client_id: clientId } } })),
  });
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Rehearsal log
      </Title>
      {log.isPending && (
        <Text size="sm" c="dimmed">
          Loading…
        </Text>
      )}
      {log.isError && (
        <Notice tone="warning" title="Couldn't load the rehearsal log.">
          <Button mt="sm" variant="default" loading={log.isFetching} onClick={() => void log.refetch()}>
            Retry
          </Button>
        </Notice>
      )}
      {log.data?.length === 0 && (
        <Text size="sm" c="dimmed">
          Nothing yet: releases, sample sites and moves show here.
        </Text>
      )}
      {!!log.data?.length && (
        <List aria-label="Rehearsal log" listStyleType="none" spacing="xs">
          {log.data.map((e: LogEntryOut, i) => {
            const [tone, label] = (e.status && STATUS[e.status]) || ["queued", e.status];
            return (
              <List.Item key={i}>
                <Text size="sm">
                  <span data-entry>{e.text}</span>{" "}
                  <Text span size="xs" c="dimmed">
                    {timeText(e.at)}
                  </Text>{" "}
                  {e.status && <StatusPill tone={tone}>{label}</StatusPill>}
                </Text>
                {e.changed_decisions.length > 0 && (
                  <List size="sm" withPadding aria-label="Changed decisions">
                    {e.changed_decisions.map((d) => (
                      <List.Item key={d}>{d}</List.Item>
                    ))}
                  </List>
                )}
              </List.Item>
            );
          })}
        </List>
      )}
    </Stack>
  );
}

/** What the Rehearsal tab shows for versions: Running sites (the release change, moves) and the log. */
export function RehearsalVersions({ clientId }: { clientId: string }) {
  return (
    <Stack gap="xl">
      <RunningSites clientId={clientId} />
      <RehearsalLog clientId={clientId} />
    </Stack>
  );
}
