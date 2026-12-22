// Mail that can't go out (issue 472): the worker reports which of its mail settings are missing, and keeps why
// the mail service refused each mail. Nothing shows while mail goes out.
import { Button, Code, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { DataTable, Notice, timeText } from "@zm/ui";
import { api, must } from "./session";

/** The worker finds out later: a refused mail, or settings that were put right. */
const POLL_MS = 15_000;

export function useMail(clientId: string) {
  return useQuery({
    queryKey: ["mail", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/mail", { params: { path: { client_id: clientId } } })),
    refetchInterval: POLL_MS,
  });
}

export function Mail({ clientId }: { clientId: string }) {
  const found = useMail(clientId);
  if (found.isError) {
    return (
      <Notice tone="warning" title="Couldn't check whether email works.">
        <Button mt="sm" variant="default" onClick={() => void found.refetch()}>
          Retry
        </Button>
      </Notice>
    );
  }
  const missing = found.data?.missing ?? [];
  const unsent = found.data?.unsent ?? [];
  if (missing.length === 0 && unsent.length === 0) return null;
  return (
    <Stack gap="sm" id="email" tabIndex={-1}>
      <Title order={2} size="h3">
        Email
      </Title>
      {missing.length > 0 && (
        <Notice tone="warning" title="Email isn't set up">
          <Text size="sm">
            Invites and notices wait unsent: copy each invite's link and send it yourself. To set email up, set{" "}
            {missing.map((name, i) => (
              <span key={name}>
                {i > 0 && ", "}
                <Code>{name}</Code>
              </span>
            ))}{" "}
            on the worker in Railway.
          </Text>
        </Notice>
      )}
      {unsent.length > 0 && (
        <DataTable
          caption="Unsent mail"
          rows={unsent}
          rowKey={(m) => m.id}
          emptyText="No mail is waiting"
          columns={[
            { key: "to", header: "To" },
            { key: "subject", header: "Subject" },
            { key: "created_at", header: "Since", render: (m) => timeText(m.created_at) },
            { key: "reason", header: "Why it wasn't sent" },
          ]}
        />
      )}
    </Stack>
  );
}
