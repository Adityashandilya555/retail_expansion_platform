// Connectors in a rehearsal (#364): while the client isn't live, no connector step reaches another system. The
// worker answers in its place as the owner sets here per step, and records what it did instead.
import { Select, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, notifyError } from "@zm/ui";
import { api, must } from "./session";

type Step = components["schemas"]["RehearsalStep"];
type Answer = Step["answer"];

const ANSWERS: { value: Answer; label: string }[] = [
  { value: "done", label: "Done, with a sample answer" },
  { value: "refused", label: "Refused by the other system" },
  { value: "stop", label: "Stop: Needs attention" },
];

function Pick({ clientId, step }: { clientId: string; step: Step }) {
  const queries = useQueryClient();
  const set = async (answer: Answer) => {
    try {
      await must(
        api.PUT("/owner/clients/{client_id}/rehearsal/connectors/{flow_key}/{step_id}", {
          params: { path: { client_id: clientId, flow_key: step.flow_key, step_id: step.step_id } },
          body: { answer },
        }),
      );
      await queries.invalidateQueries({ queryKey: ["rehearsal-connectors", clientId] });
    } catch {
      notifyError("Couldn't save the answer.");
    }
  };
  return (
    <Select
      aria-label={`Answer for ${step.name}`}
      size="xs"
      allowDeselect={false}
      data={ANSWERS}
      value={step.answer}
      onChange={(v) => v && void set(v as Answer)}
    />
  );
}

export function RehearsalConnectors({ clientId }: { clientId: string }) {
  const found = useQuery({
    queryKey: ["rehearsal-connectors", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/connectors", { params: { path: { client_id: clientId } } })),
  });
  if (found.data?.steps.length === 0) return null; // no connector steps
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Connectors in the rehearsal
      </Title>
      <Text size="sm" c="dimmed">
        Nothing is sent to another system until the client is live. Each step answers as set here; a refusal without "If it fails" becomes Needs attention. Letters are still made.
      </Text>
      <DataTable
        caption="Connector answers"
        rows={found.data?.steps ?? []}
        rowKey={(s) => `${s.flow_key}/${s.step_id}`}
        loading={found.isPending}
        error={found.isError ? "Couldn't load the connector steps." : null}
        onRetry={() => void found.refetch()}
        emptyText="No connector steps"
        columns={[
          { key: "name", header: "Step", render: (s) => s.name },
          { key: "connector", header: "Connector", render: (s) => s.connector },
          {
            key: "answer",
            header: "Answer",
            // a letter reaches no other system: it is made as usual, into the case's files
            render: (s) => (s.connector === "pdf_letter" ? "Makes the file as usual" : <Pick clientId={clientId} step={s} />),
          },
        ]}
      />
      {(found.data?.runs.length ?? 0) > 0 && (
        <DataTable
          caption="Recent stand-in runs"
          rows={found.data?.runs ?? []}
          rowKey={(r) => `${r.case_code}/${r.step_id}/${r.at}`}
          emptyText="No runs yet"
          columns={[
            { key: "case", header: "Case", render: (r) => r.case_code },
            { key: "step", header: "Step", render: (r) => r.step_id },
            { key: "outcome", header: "Outcome", render: (r) => r.outcome ?? "" },
            { key: "comment", header: "What happened", render: (r) => r.comment ?? "" },
            { key: "at", header: "When", render: (r) => new Date(r.at).toLocaleString() },
          ]}
        />
      )}
    </Stack>
  );
}
