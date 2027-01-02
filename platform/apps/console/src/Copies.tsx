// The nightly copies (issue 701), above the clients: only what somebody has to look at. A client with no good copy
// for two days and why, and one whose database was restored, whose cleanup waits until a person allows it.
import { Button, Group, List, Stack, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { dayText, Notice, notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

export function CopiesNotice() {
  const queries = useQueryClient();
  const copies = useQuery({ queryKey: ["copies"], queryFn: () => must(api.GET("/owner/copies")) });
  const [busy, setBusy] = useState(false);
  if (copies.isError) {
    return (
      <Notice tone="warning" title="Couldn't see whether clients are copied">
        <Text size="sm">A copy that failed, or a client whose database was restored, would be named here.</Text>
        <Button size="xs" variant="default" mt="sm" loading={copies.isFetching} onClick={() => void copies.refetch()}>
          Try again
        </Button>
      </Notice>
    );
  }
  if (!copies.data) return null;
  const { made, clients, platform_late, platform_error } = copies.data;
  const held = clients.filter((c) => c.held_since);
  const late = clients.filter((c) => c.late);
  const ours = made && platform_late; // without any set up, the clients are what matters
  const shown = late.length > 0 || ours;

  async function allow(id: string, name: string) {
    setBusy(true);
    try {
      const { error } = await api.POST("/owner/clients/{client_id}/allow-cleanup", { params: { path: { client_id: id } } });
      if (error) throw new Error(error.detail ?? "Request failed");
      notifyInfo(`${name} is cleaned up again`, "Files with no record are deleted from tomorrow on.");
      await queries.invalidateQueries({ queryKey: ["copies"] });
    } catch (e) {
      notifyError(e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : "Couldn't allow it. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Stack gap="sm" mb={held.length > 0 || shown ? "md" : undefined}>
      {held.map((c) => (
        <Notice key={c.client_id} tone="warning" title={`${c.name}'s database was restored to an earlier moment`}>
          <Text size="sm">
            Seen on {dayText(c.held_since ?? "")}. Nothing of theirs is cleaned up, since every file uploaded after that moment has no record now. Bring back what is missing first.
          </Text>
          <Group mt="sm">
            <Button size="xs" variant="default" loading={busy} onClick={() => void allow(c.client_id, c.name)}>
              Everything is back: allow the cleanup
            </Button>
          </Group>
        </Notice>
      ))}
      {shown && (
        <Notice tone={made ? "error" : "warning"} title={made ? "No good copy for two days" : "Clients' files and databases aren't copied yet"}>
          {made ? (
            <List size="sm" aria-label="What has no good copy">
              {ours && <List.Item>Our own database{platform_error && `: ${platform_error}`}</List.Item>}
              {late.map((c) => (
                <List.Item key={c.client_id}>
                  {c.name}
                  {c.error ? `: ${c.error}` : ""}
                </List.Item>
              ))}
            </List>
          ) : (
            <Text size="sm">{`Live without one: ${late.map((c) => c.name).join(", ")}. docs/SECURITY.md, Copies, says how to set them up.`}</Text>
          )}
        </Notice>
      )}
    </Stack>
  );
}
