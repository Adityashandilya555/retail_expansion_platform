// A client's lifecycle from its page: pause (an unpaid bill: access off, every case on hold, every byte kept),
// resume, and delete (the worker removes its Railway service, Supabase project and registry row; can't be undone).
import { Button, Group, List, Modal, Stack, Text, Textarea, TextInput, Title } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { Notice, notifyError, notifyInfo } from "@zm/ui";
import { useState, type FormEvent, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { useCodeAgain } from "./SecondStep";
import { api, must } from "./session";

type ClientDetail = components["schemas"]["ClientDetail"];

export function Lifecycle({ client }: { client: ClientDetail }) {
  const queries = useQueryClient();
  const navigate = useNavigate();
  const [open, setOpen] = useState<"pause" | "delete" | null>(null);
  const [typed, setTyped] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const code = useCodeAgain();
  const path = { params: { path: { client_id: client.id } } };

  async function run(call: () => Promise<unknown>, failure: string, after: () => void) {
    setBusy(true);
    try {
      await call();
      await queries.invalidateQueries({ queryKey: ["client", client.id] });
      await queries.invalidateQueries({ queryKey: ["clients"] });
      after();
    } catch (e) {
      notifyError(e instanceof Error && e.message !== "Request failed" ? e.message : failure);
    } finally {
      setBusy(false);
    }
  }

  function close() {
    setOpen(null);
    setTyped("");
    setReason("");
  }

  function pause(e: FormEvent) {
    e.preventDefault();
    if (!reason.trim()) return;
    void run(
      () => must(api.POST("/owner/clients/{client_id}/revoke", { ...path, body: { reason } })),
      "Couldn't pause this client.",
      () => {
        close();
        notifyInfo(`Pausing ${client.name}`, "Nobody can sign in any more. Its running cases are being put on hold.");
      },
    );
  }

  function remove(e: FormEvent) {
    e.preventDefault();
    if (typed !== client.slug) return;
    void run(
      () => must(code.run((header) => api.POST("/owner/clients/{client_id}/delete", { params: { ...path.params, header }, body: { confirm: typed } }))),
      "Couldn't delete this client.",
      () => {
        close();
        notifyInfo(`Deleting ${client.name}`, "Its engine, database and files are being removed. It leaves the list when that's done.");
        navigate("/");
      },
    );
  }

  if (client.status === "deleting") {
    return (
      <Notice tone="warning" title={`Deleting ${client.name}`}>
        <Text size="sm">The worker is removing its engine, database and files, then this client. The Provisioning table above shows how far it is.</Text>
      </Notice>
    );
  }

  return (
    <Stack gap="sm">
      {code.dialog}
      <Title order={2} size="h3">
        Access
      </Title>
      {client.status === "revoked" ? (
        <Paused client={client}>
          <Button
            mt="sm"
            loading={busy}
            onClick={() =>
              void run(
                () => must(api.POST("/owner/clients/{client_id}/resume", path)),
                "Couldn't resume this client.",
                () => notifyInfo(`Resuming ${client.name}`, "Its people can sign in once every case goes on."),
              )
            }
          >
            Resume
          </Button>
        </Paused>
      ) : (
        <Group justify="space-between" wrap="nowrap" align="flex-start">
          <Text size="sm" maw={560}>
            Pause a client when a bill is unpaid: nobody there can sign in, its running cases and their deadlines stand still, and all its data is kept until you resume it.
          </Text>
          <Button variant="default" disabled={client.status !== "ready"} onClick={() => setOpen("pause")}>
            Pause
          </Button>
        </Group>
      )}
      <Group justify="space-between" wrap="nowrap" align="flex-start">
        <Text size="sm" maw={560}>
          Delete removes the client from everywhere: its engine, its database with every case, user and file, and its record here. It can't be undone.
        </Text>
        <Button color="red" variant="light" onClick={() => setOpen("delete")}>
          Delete client
        </Button>
      </Group>

      <Modal opened={open === "pause"} onClose={close} title={`Pause ${client.name}?`}>
        <Stack component="form" onSubmit={pause} gap="sm">
          <List size="sm" spacing={4}>
            <List.Item>Nobody at {client.name} can sign in; anyone signed in is cut off within a minute.</List.Item>
            <List.Item>Their assistants' tokens stop working, and no reminders or notifications go out.</List.Item>
            <List.Item>Every running case is put on hold: no deadline passes, and nothing happens by itself. A step due within seconds may still go through.</List.Item>
            <List.Item>Every case, user, file and setting is kept. Resume moves the deadlines by the length of the pause, except dates a person typed.</List.Item>
          </List>
          <Textarea label="Reason" description="For us: the client doesn't see it" required maxLength={1000} autosize value={reason} onChange={(e) => setReason(e.currentTarget.value)} data-autofocus />
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button type="submit" loading={busy} disabled={!reason.trim()}>
              Pause
            </Button>
          </Group>
        </Stack>
      </Modal>

      <Modal opened={open === "delete"} onClose={close} title={`Delete ${client.name}?`}>
        <form onSubmit={remove}>
          <Stack gap="sm">
            <Text size="sm">This removes, for good:</Text>
            <List size="sm" spacing={4}>
              <List.Item>its process engine on Railway;</List.Item>
              <List.Item>its Supabase project: every case, user, answer and file;</List.Item>
              <List.Item>its record here: releases, change requests, tokens and history.</List.Item>
            </List>
            <Text size="sm">To keep the data, pause the client instead.</Text>
            <TextInput label={`Type ${client.slug} to confirm`} value={typed} onChange={(e) => setTyped(e.currentTarget.value)} autoComplete="off" data-autofocus />
            <Group justify="flex-end">
              <Button variant="default" onClick={close}>
                Cancel
              </Button>
              <Button type="submit" color="red" loading={busy} disabled={typed !== client.slug}>
                Delete for good
              </Button>
            </Group>
          </Stack>
        </form>
      </Modal>
    </Stack>
  );
}

/** How far the worker is (#732), and Resume until it is pressed. */
function Paused({ client, children }: { client: ClientDetail; children: ReactNode }) {
  const { total = null, done = 0, error, reason, resume_at } = client.pause ?? {};
  const far = total === null ? "" : ` ${done} of ${total} running cases done.`;
  const title = resume_at ? "Resuming" : total === null || done < total ? "Pausing" : "Paused";
  return (
    <Notice tone="warning" title={title}>
      {resume_at ? (
        <Text size="sm">
          The deadlines are being moved by the length of the pause.{far} Nobody at {client.name} can sign in until every case goes on; after that it can take another minute.
        </Text>
      ) : (
        <Text size="sm">
          Nobody at {client.name} can sign in or use the app, and everything they have is kept.
          {title === "Paused" ? " Its running cases are on hold." : ` Its running cases are being put on hold.${far}`}
        </Text>
      )}
      {reason && <Text size="sm">Reason: {reason}</Text>}
      {error && <Text size="sm">Last problem: {error}. It is tried again every few seconds.</Text>}
      {!resume_at && children}
    </Notice>
  );
}
