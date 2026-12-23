// Events from outside (issue 244) on the client page: each event's webhook URL and its secret, which only the owner
// sets here (the API keeps it sealed and never shows it again; the agent never sees it), and the deliveries nothing
// waited for, to review.
import { Button, Code, Group, Modal, PasswordInput, SegmentedControl, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, notifyError, notifyInfo, timeText } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type WebhookOut = components["schemas"]["WebhookOut"];
type Kind = "hmac" | "bearer";

/** The webhook's full URL: the API's base (absolute even when VITE_API_BASE_URL is a path) and the event's path. */
export const hookUrl = (path: string) =>
  new URL(`${(import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "")}${path}`, window.location.origin).href;

function SetSecret({ clientId, event }: { clientId: string; event: WebhookOut }) {
  const queries = useQueryClient();
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<Kind>(event.secret_kind ?? "hmac");
  const [secret, setSecret] = useState("");
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const close = () => {
    setOpen(false);
    setSecret("");
    setRefused(undefined);
  };
  const save = async () => {
    setSending(true);
    try {
      const { error, response } = await api.PUT("/owner/clients/{client_id}/events/{key}/secret", {
        params: { path: { client_id: clientId, key: event.key } },
        body: { kind, secret },
      });
      if (!response.ok) {
        const message = error?.detail ?? "Couldn't set the secret.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo("Secret set", `${event.label}: the sender must use the new secret now.`);
      close();
      await queries.invalidateQueries({ queryKey: ["events", clientId] });
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpen(true)}>
        {event.secret_kind ? "Replace secret" : "Set secret"}
      </Button>
      <Modal opened={open} onClose={close} title={`Secret: ${event.label}`}>
        <Stack gap="sm">
          <SegmentedControl
            aria-label="How the sender proves it"
            value={kind}
            onChange={(v) => setKind(v as Kind)}
            data={[
              { value: "hmac", label: "Signature (HMAC)" },
              { value: "bearer", label: "Bearer token" },
            ]}
          />
          <Text size="sm" c="dimmed">
            {kind === "hmac"
              ? "The sender signs each delivery: X-Zm-Signature: sha256=<HMAC-SHA256 of \"<X-Zm-Timestamp>.<X-Zm-Delivery>.<body>\", hex>, with X-Zm-Timestamp the Unix time (within five minutes)."
              : "The sender sends Authorization: Bearer <secret>, for systems that can't sign. A captured delivery can be replayed: prefer a signature."}
          </Text>
          <PasswordInput label="Secret" description="16 to 256 characters; not shown again" value={secret} onChange={(e) => setSecret(e.currentTarget.value)} error={refused} />
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button disabled={secret.length < 16} loading={sending} onClick={() => void save()}>
              Save secret
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

type DeliveryOut = components["schemas"]["DeliveryOut"];

/** Deliver an unmatched delivery again: once its case resumed, or reached the wait. */
function DeliverAgain({ clientId, delivery }: { clientId: string; delivery: DeliveryOut }) {
  const queries = useQueryClient();
  const [sending, setSending] = useState(false);
  const send = async () => {
    setSending(true);
    try {
      const { data, error, response } = await api.POST("/owner/clients/{client_id}/events/deliveries/{delivery}/deliver", {
        params: { path: { client_id: clientId, delivery: delivery.id } },
      });
      if (!response.ok) {
        notifyError(error?.detail ?? "Couldn't deliver it again.");
        return;
      }
      if (data?.status === "matched") notifyInfo("Delivered", `${delivery.case_code ?? "The case"} took it.`);
      else notifyInfo("Still unmatched", "Nothing of the case waits for it yet.");
      await queries.invalidateQueries({ queryKey: ["events", clientId, "deliveries"] });
    } finally {
      setSending(false);
    }
  };
  return (
    <Button variant="default" size="compact-sm" loading={sending} onClick={() => void send()}>
      Deliver again
    </Button>
  );
}

export function Events({ clientId }: { clientId: string }) {
  const path = { params: { path: { client_id: clientId } } };
  const events = useQuery({ queryKey: ["events", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/events", path)) });
  const deliveries = useQuery({
    queryKey: ["events", clientId, "deliveries"],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/events/deliveries", path)),
  });
  if (events.data?.length === 0) return null; // the live release has no events
  return (
    <Stack gap="sm" id="events" tabIndex={-1}>
      <Title order={2} size="h3">
        Events from outside
      </Title>
      <DataTable
        caption="Webhooks"
        rows={events.data ?? []}
        rowKey={(e) => e.key}
        loading={events.isPending}
        error={events.isError ? "Couldn't load the events." : null}
        onRetry={() => void events.refetch()}
        emptyText="No events"
        columns={[
          { key: "label", header: "Event", render: (e) => e.label },
          { key: "path", header: "Webhook URL", render: (e) => <Code>{hookUrl(e.path)}</Code> },
          { key: "secret", header: "Secret", render: (e) => (e.secret_kind ? `${e.secret_kind === "hmac" ? "Signature" : "Bearer"}, set` : "Not set: refused") },
          { key: "set", header: "", render: (e) => <SetSecret clientId={clientId} event={e} /> },
        ]}
      />
      <DataTable
        caption="Unmatched deliveries"
        rows={deliveries.data ?? []}
        rowKey={(d) => String(d.id)}
        loading={deliveries.isPending}
        error={deliveries.isError ? "Couldn't load the deliveries." : null}
        onRetry={() => void deliveries.refetch()}
        emptyText="None: every delivery found its case"
        columns={[
          { key: "received_at", header: "Received", render: (d) => timeText(d.received_at) },
          { key: "event", header: "Event", render: (d) => d.event },
          { key: "case_code", header: "Case", render: (d) => d.case_code ?? "none in the payload" },
          { key: "reason", header: "Why", render: (d) => d.reason ?? d.status },
          { key: "again", header: "", render: (d) => (d.status === "unmatched" ? <DeliverAgain clientId={clientId} delivery={d} /> : null) },
        ]}
      />
    </Stack>
  );
}
