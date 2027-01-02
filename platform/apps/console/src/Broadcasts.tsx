// Broadcasts (issue 248) on the client page: the owner sends one of the live release's broadcast steps to the client's
// running cases, to every case in its stages or only those of one stage and a start-form value (e.g. city Bengaluru).
// Each case reached records the owner in its activity.
import { Button, Group, Modal, Select, Stack, Text, TextInput, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type BroadcastDef = components["schemas"]["BroadcastDef"];

function Send({ clientId, broadcast }: { clientId: string; broadcast: BroadcastDef }) {
  const [open, setOpen] = useState(false);
  const [stage, setStage] = useState<string | null>(null);
  const [field, setField] = useState("");
  const [value, setValue] = useState("");
  const [sending, setSending] = useState(false);
  const send = async () => {
    setSending(true);
    try {
      const fields = field.trim() && value.trim() ? { [field.trim()]: value.trim() } : {};
      const { data, error } = await api.POST("/owner/clients/{client_id}/broadcasts/{key}", {
        params: { path: { client_id: clientId, key: broadcast.key } },
        body: { flow: broadcast.flow, stage, fields },
      });
      if (!data) {
        notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't send the step.");
        return;
      }
      notifyInfo("Sent", data.cases.length ? `${broadcast.label} opened in ${data.cases.join(", ")}.` : "No case was in those stages.");
      if (data.skipped?.length) notifyError(data.skipped.map((s) => `${s.code}: ${s.why}`).join("; "));
      setOpen(false);
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpen(true)} aria-label={`Send ${broadcast.label}`}>
        Send
      </Button>
      <Modal opened={open} onClose={() => !sending && setOpen(false)} title={`Send ${broadcast.label}`} closeButtonProps={{ "aria-label": "Close" }}>
        <Stack gap="sm">
          <Text size="sm">Without a filter, every case now in its stages gets the step. A held case doesn't.</Text>
          <Select label="Stage (optional)" placeholder="All its stages" clearable data={broadcast.stages} value={stage} onChange={setStage} />
          <Group grow>
            <TextInput label="Start field (optional)" placeholder="city" value={field} onChange={(e) => setField(e.currentTarget.value)} />
            <TextInput label="Value" placeholder="Bengaluru" value={value} onChange={(e) => setValue(e.currentTarget.value)} />
          </Group>
          <Group justify="flex-end">
            <Button onClick={() => void send()} loading={sending}>
              Send
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

export function Broadcasts({ clientId }: { clientId: string }) {
  const path = { params: { path: { client_id: clientId } } };
  const found = useQuery({ queryKey: ["broadcasts", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/broadcasts", path)) });
  if (found.data?.length === 0) return null; // the live release has none
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Broadcasts
      </Title>
      <DataTable
        caption="Broadcast steps"
        rows={found.data ?? []}
        rowKey={(b) => `${b.flow}:${b.key}`}
        loading={found.isPending}
        error={found.isError ? "Couldn't load the broadcasts." : null}
        onRetry={() => void found.refetch()}
        emptyText="No broadcasts"
        columns={[
          { key: "label", header: "Step", render: (b) => b.label },
          { key: "flow", header: "Flow", render: (b) => b.flow },
          { key: "stages", header: "Stages", render: (b) => b.stages.join(", ") },
          { key: "send", header: "Action", render: (b) => <Send clientId={clientId} broadcast={b} /> },
        ]}
      />
    </Stack>
  );
}
