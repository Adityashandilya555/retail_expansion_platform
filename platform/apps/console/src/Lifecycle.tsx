// A client's lifecycle from its page: revoke (an unpaid bill: access off, every byte kept), resume,
// and delete (the worker removes its Railway service, Supabase project and registry row; can't be undone).
import { Button, Group, List, Modal, Stack, Text, TextInput, Title } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { Notice, notifyError, notifyInfo } from "@zm/ui";
import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router";
import { useCodeAgain } from "./SecondStep";
import { api, must } from "./session";

type ClientDetail = components["schemas"]["ClientDetail"];

export function Lifecycle({ client }: { client: ClientDetail }) {
  const queries = useQueryClient();
  const navigate = useNavigate();
  const [open, setOpen] = useState<"revoke" | "delete" | null>(null);
  const [typed, setTyped] = useState("");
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
        <Notice tone="warning" title="Access revoked">
          <Text size="sm">Nobody at {client.name} can sign in or use the app. Everything they have is kept: Resume turns it back on as it was.</Text>
          <Button
            mt="sm"
            loading={busy}
            onClick={() =>
              void run(
                () => must(api.POST("/owner/clients/{client_id}/resume", path)),
                "Couldn't resume access.",
                () => notifyInfo(`Access resumed for ${client.name}`, "Its people can sign in again."),
              )
            }
          >
            Resume
          </Button>
        </Notice>
      ) : (
        <Group justify="space-between" wrap="nowrap" align="flex-start">
          <Text size="sm" maw={560}>
            Revoke access when a bill is unpaid: nobody at the client can sign in or use the app, and all their data is kept until you resume it.
          </Text>
          <Button variant="default" disabled={client.status !== "ready"} onClick={() => setOpen("revoke")}>
            Revoke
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

      <Modal opened={open === "revoke"} onClose={close} title={`Revoke access for ${client.name}?`}>
        <Stack gap="sm">
          <List size="sm" spacing={4}>
            <List.Item>Nobody at {client.name} can sign in; anyone signed in is cut off within a minute.</List.Item>
            <List.Item>Their assistants' tokens stop working, and no reminders or notifications go out.</List.Item>
            <List.Item>Every case, user, file and setting is kept. Resume turns it all back on.</List.Item>
          </List>
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button
              loading={busy}
              onClick={() =>
                void run(
                  () => must(api.POST("/owner/clients/{client_id}/revoke", path)),
                  "Couldn't revoke access.",
                  () => {
                    close();
                    notifyInfo(`Access revoked for ${client.name}`, "Its people can't sign in until you resume it.");
                  },
                )
              }
            >
              Revoke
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
            <Text size="sm">To keep the data, revoke access instead.</Text>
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
