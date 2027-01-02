import { Anchor, Paper, Stack, Text, Title, VisuallyHidden } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, StatusPill, type Column } from "@zm/ui";
import { useId } from "react";
import { Link, useParams } from "react-router";
import { useBlocksApi } from "../../src/api";
import { STATUS } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type OwnedCase = components["schemas"]["OwnedCase"];
/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow: string };

const COLUMNS: Column<OwnedCase>[] = [
  {
    key: "code",
    header: "Code",
    render: (c) => (
      <Anchor component={Link} to={`/app/cases/${encodeURIComponent(c.code)}`} inherit underline="always">
        {c.code}
      </Anchor>
    ),
    sortValue: (c) => c.code,
  },
  { key: "title", header: "Title", sortValue: (c) => c.title },
  { key: "stage", header: "Stage", render: (c) => c.stages.join(", ") || "—", sortValue: (c) => c.stages.join(", ") },
  { key: "status", header: "Status", render: (c) => <StatusPill tone={STATUS[c.status][0]}>{STATUS[c.status][1]}</StatusPill>, sortValue: (c) => STATUS[c.status][1] },
];

/** owned_cases v1 (issue 728): the cases of one flow that belong to the open case. */
export function OwnedCases({ props, ui }: BlockProps) {
  const { flow: key } = props as Props;
  const { code = "" } = useParams();
  const api = useBlocksApi();
  const headingId = useId();
  // one answer for every list on the page, asked again with the case's own
  const owned = useQuery({
    queryKey: ["app", "case", code, "owned"],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/cases/{code}/owned", { params: { path: { code } } });
      if (!data) throw new Error(`GET /app/cases/${code}/owned answered ${response.status}`);
      return data;
    },
  });
  const flow = ui.flows.find((f) => f.key === key);
  const name = flow?.case_label_plural ?? key;
  const list = owned.data?.find((o) => o.flow === key);
  return (
    <Paper withBorder p="md" component="section" aria-labelledby={headingId}>
      <Stack gap="sm">
        <Title order={3} size="h4" id={headingId}>
          {name}
        </Title>
        <DataTable
          caption={<VisuallyHidden>{name}</VisuallyHidden>}
          columns={COLUMNS}
          rows={list?.cases ?? []}
          rowKey={(c) => c.code}
          loading={owned.isPending}
          error={owned.isError ? `Couldn't load the ${name.toLowerCase()}.` : null}
          onRetry={() => void owned.refetch()}
          emptyText={`No ${name.toLowerCase()} yet`}
        />
        {list?.truncated && (
          <Text size="xs" c="dimmed">
            {`Showing the newest ${list.cases.length} ${name.toLowerCase()}.`}
          </Text>
        )}
      </Stack>
    </Paper>
  );
}
