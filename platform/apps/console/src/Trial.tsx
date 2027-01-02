// A live client's change is tried on a copy before it is released (issue 748): in the Publish dialog, where the try is,
// what Release still waits for, and the way around it for an urgent fix.
import { Anchor, Button, Checkbox, Group, List, Paper, Stack, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { dayText, Notice, notifyError, notifyInfo } from "@zm/ui";
import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import { api, must } from "./session";

export type Try = components["schemas"]["TryOut"];

export function useTry(clientId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["try", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/try", { params: { path: { client_id: clientId } } })),
    enabled,
    refetchInterval: (q) => (q.state.data?.trial?.state === "making" ? 10_000 : false),
  });
}

/** As a Notice, for what is neither wrong nor in the way. */
function Plain({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Paper withBorder p="md">
      <Text fw={600} mb="xs">
        {title}
      </Text>
      {children}
    </Paper>
  );
}

export function TryFirst({ clientId, clientName, now }: { clientId: string; clientName: string; now: Try }) {
  const queries = useQueryClient();
  const [lists, setLists] = useState(false);
  const [busy, setBusy] = useState(false);
  const path = { params: { path: { client_id: clientId } } };
  const { trial, missing, copies } = now;

  async function act(call: () => Promise<Try>, said?: [string, string]) {
    setBusy(true);
    try {
      queries.setQueryData(["try", clientId], await call());
      if (said) notifyInfo(...said);
    } catch (e) {
      notifyError(e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : "Couldn't do that. Try again.");
    } finally {
      setBusy(false);
    }
  }

  if (!trial) {
    return (
      <Plain title="Try it on a copy first">
        <Stack gap="sm">
          <Text size="sm">
            {`A copy of ${clientName} is made with the live version, test people and sample cases. Then you publish the change there and click through it. People at ${clientName} notice nothing, and the copy mails nobody.`}
          </Text>
          <Text size="sm">{`Each copy costs a database project and an engine until it is removed: after the release, or after 7 days. There ${copies === 1 ? "is 1 copy" : `are ${copies} copies`} now.`}</Text>
          <Checkbox label="Copy the rows of their lists too (real data)" checked={lists} onChange={(e) => setLists(e.currentTarget.checked)} />
          <Group>
            <Button size="xs" loading={busy} onClick={() => void act(() => must(api.POST("/owner/clients/{client_id}/try", { ...path, body: { lists } })), ["The copy is being made", "It takes some minutes."])}>
              Try it
            </Button>
          </Group>
        </Stack>
      </Plain>
    );
  }
  const title = { making: `The copy is being made: step ${Math.min(trial.steps_done + 1, trial.steps)} of ${trial.steps}`, failed: "The copy couldn't be made", ready: missing.length > 0 ? "Not tried whole yet" : "Tried" }[trial.state];
  const tone = trial.state === "failed" ? "error" : trial.state === "ready" && missing.length > 0 ? "warning" : null;
  const body = (
      <Stack gap="sm">
        {trial.state === "failed" && <Text size="sm">{`${trial.error ?? "It is gone."} ${clientName} is as it was, and what was made of the copy is removed.`}</Text>}
        {trial.state === "ready" && missing.length > 0 && (
          <List size="sm" aria-label="What the release waits for">
            {missing.map((m) => (
              <List.Item key={m}>{m}</List.Item>
            ))}
          </List>
        )}
        {trial.state === "ready" && missing.length === 0 && <Text size="sm">{`${trial.tried_by ?? "Someone"} published it on the copy on ${dayText(trial.tried_at ?? "")}, and a case of each changed flow ran to its end.`}</Text>}
        {trial.copy_id && (
          <Text size="sm">
            <Anchor component={Link} to={`/clients/${trial.copy_id}`} size="sm">
              {`Open ${trial.copy_name}`}
            </Anchor>
            {trial.ends_at ? `. Removed on ${dayText(trial.ends_at)}, or after the release.` : ". Kept until you remove it."}
          </Text>
        )}
        <Group gap="xs">
          {trial.state === "ready" && (
            <>
              <Button size="xs" variant="default" disabled={busy} onClick={() => void act(() => must(api.POST("/owner/clients/{client_id}/try/draft", path)), ["The copy has the draft as it is now", "Publish it there next."])}>
                Take the draft over again
              </Button>
              <Button size="xs" variant="default" disabled={busy} onClick={() => void act(() => must(api.POST("/owner/clients/{client_id}/try/keep", { ...path, body: { keep: !trial.keep } })))}>
                {trial.keep ? "Remove it after its week" : "Keep it longer"}
              </Button>
            </>
          )}
          <Button size="xs" variant="default" disabled={busy} onClick={() => void act(() => must(api.POST("/owner/clients/{client_id}/try/end", path)), ["The copy is being removed", "The draft stays as it is."])}>
            Remove the copy
          </Button>
        </Group>
      </Stack>
  );
  return tone ? (
    <Notice tone={tone} title={title}>
      {body}
    </Notice>
  ) : (
    <Plain title={title}>{body}</Plain>
  );
}
