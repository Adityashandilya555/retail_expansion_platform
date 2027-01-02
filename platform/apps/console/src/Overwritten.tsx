// Where one step really replaced another's answer in the client's cases (issue 644). Names and counts only: the API sends no
// value. Drawn once there is something to say.
import { Button, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, Notice, timeText } from "@zm/ui";
import { api, must } from "./session";

type Row = components["schemas"]["Overwritten"];

export function Overwritten({ clientId }: { clientId: string }) {
  const found = useQuery({
    queryKey: ["overwritten", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/overwritten", { params: { path: { client_id: clientId } } })),
    retry: false,
  });
  if (found.isError)
    return (
      <Notice tone="error" title="Couldn't look for answers one step replaced for another.">
        <Button mt="sm" variant="default" onClick={() => void found.refetch()}>
          Retry
        </Button>
      </Notice>
    );
  if (!found.data?.length) return null;
  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Answers one step replaced for another
      </Title>
      <Text size="sm">In this client's cases, most often first. Where a rule reads the field, it may have gone by either answer: give each step a field of its own, or put them in order.</Text>
      <DataTable<Row>
        caption="Answers one step replaced for another"
        rows={found.data}
        rowKey={(r) => [r.flow, r.field, r.first, r.then].join(" ")}
        columns={[
          { key: "label", header: "Field" },
          { key: "first", header: "Answered in", render: (r) => r.first_name },
          { key: "then", header: "Replaced in", render: (r) => r.then_name },
          { key: "times", header: "Times", render: (r) => `${r.times} in ${r.cases} ${r.cases === 1 ? "case" : "cases"}`, sortValue: (r) => r.times },
          { key: "last_at", header: "Last", render: (r) => timeText(r.last_at), sortValue: (r) => r.last_at },
          { key: "rules", header: "Rules that read it", render: (r) => r.rules.join(", ") || "None" },
        ]}
      />
    </Stack>
  );
}
