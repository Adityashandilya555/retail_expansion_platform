// Rehearsal outbox (#361): while a client rehearses (#358) its people have made-up addresses, so the
// worker sends no mail and settles each due one as suppressed. The owner sees here what would have
// gone. Self-contained: it moves into the Rehearsal tab (#359) once that lands.
import { Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { DataTable, timeText } from "@zm/ui";
import { api, must } from "./session";

export function Outbox({ clientId }: { clientId: string }) {
  const found = useQuery({
    queryKey: ["rehearsal-outbox", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/rehearsal/outbox", { params: { path: { client_id: clientId } } })),
  });
  return (
    <Stack gap="sm" id="outbox" tabIndex={-1}>
      <Title order={2} size="h3">
        Outbox
      </Title>
      <Text size="sm" c="dimmed">
        Mail isn't sent during a rehearsal. This is what would have gone; the app's notifications still show.
      </Text>
      <DataTable
        caption="Suppressed mail"
        rows={found.data ?? []}
        rowKey={(m) => String(m.id)}
        loading={found.isPending}
        error={found.isError ? "Couldn't load the outbox." : null}
        onRetry={() => void found.refetch()}
        emptyText="No mail held back yet"
        columns={[
          { key: "to", header: "To", render: (m) => m.to },
          { key: "subject", header: "Subject", render: (m) => m.subject },
          { key: "suppressed_at", header: "When", render: (m) => timeText(m.suppressed_at) },
        ]}
      />
    </Stack>
  );
}
