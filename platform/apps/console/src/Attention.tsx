// Needs attention (#245, #261) on the client page: the client's cases a failed step holds up, with the engine's own
// message (a client admin doesn't see that one), and Retry once the cause is fixed. Nothing shows while nothing is stuck.
import { Button, Code, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, notifyError, notifyInfo, timeText } from "@zm/ui";
import { useState } from "react";
import { api, must } from "./session";

type Item = components["schemas"]["AttentionItem"];

/** A retry runs at once: one that fails again is back within this. */
const POLL_MS = 10_000;

function Retry({ clientId, item }: { clientId: string; item: Item }) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const retry = async () => {
    setBusy(true);
    try {
      const { error, response } = await api.POST("/owner/clients/{client_id}/attention/{incident}/retry", {
        params: { path: { client_id: clientId, incident: item.id } },
      });
      if (response.ok) notifyInfo("Trying again", `${item.case_code} moves on if it works. If it fails again, it comes back to this list.`);
      else if (response.status !== 404) return notifyError(error?.detail ?? "Couldn't retry."); // 404: someone retried it already
      await queries.invalidateQueries({ queryKey: ["attention", clientId] });
    } catch {
      notifyError("Couldn't retry."); // the network
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="default" size="compact-sm" loading={busy} onClick={() => void retry()} aria-label={`Retry ${item.case_code}`}>
      Retry
    </Button>
  );
}

/** Issue 546: a stage that waits for what can't happen any more, started by hand. */
function StartAnyway({ clientId, item }: { clientId: string; item: Item }) {
  const queries = useQueryClient();
  const [busy, setBusy] = useState(false);
  const start = async () => {
    setBusy(true);
    try {
      const { error, response } = await api.POST("/owner/clients/{client_id}/attention/{instance}/start", {
        params: { path: { client_id: clientId, instance: item.id } },
        body: { stage: item.start ?? "" },
      });
      if (response.ok) notifyInfo("Started", `${item.step ?? item.stage} starts for ${item.case_code}.`);
      else notifyError(error?.detail ?? "Couldn't start it."); // e.g. it started meanwhile, or the case is on hold
      await queries.invalidateQueries({ queryKey: ["attention", clientId] });
    } catch {
      notifyError("Couldn't start it."); // the network
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="default" size="compact-sm" loading={busy} onClick={() => void start()} aria-label={`Start ${item.step ?? item.stage} anyway: ${item.case_code}`}>
      Start anyway
    </Button>
  );
}

export function Attention({ clientId }: { clientId: string }) {
  const found = useQuery({
    queryKey: ["attention", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/attention", { params: { path: { client_id: clientId } } })),
    refetchInterval: POLL_MS,
  });
  if (found.isError) {
    return (
      <Notice tone="warning" title="Couldn't check for stuck cases.">
        <Button mt="sm" variant="default" onClick={() => void found.refetch()}>
          Retry
        </Button>
      </Notice>
    );
  }
  if (!found.data?.length) return null;
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Needs attention
      </Title>
      <DataTable
        caption="Stuck cases"
        rows={found.data}
        rowKey={(i) => `${i.id} ${i.start ?? ""}`}
        emptyText="Nothing is stuck"
        columns={[
          { key: "case_code", header: "Case", render: (i) => <Code>{i.case_code}</Code> },
          { key: "stage", header: "Stage", render: (i) => i.stage ?? "" },
          {
            key: "step",
            header: "What happened",
            render: (i) => (
              <>
                {i.kind === "waiting" ? `${i.step ? `${i.step} waits` : "Waits"} for someone to start it` : i.kind === "unsaved" ? `${i.step}: its details weren't saved` : i.kind === "refused" ? `${i.step} couldn't be sent` : i.kind === "unheard" ? `${i.step}: its case ended, but this one can't go on` : i.step ? `${i.step} didn't finish` : "Couldn't start"}
                <Text size="sm" c="dimmed">
                  {i.message ?? "No message from the engine"}
                </Text>
              </>
            ),
          },
          { key: "since", header: "Since", render: (i) => timeText(i.since) },
          { key: "retry", header: "Action", render: (i) => (i.start ? <StartAnyway clientId={clientId} item={i} /> : i.kind !== "refused" && i.kind !== "unheard" && <Retry clientId={clientId} item={i} />) },
        ]}
      />
    </Stack>
  );
}
