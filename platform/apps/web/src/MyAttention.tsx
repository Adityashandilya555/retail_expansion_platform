// Needs attention for everyone (issue 720): the requests for more time that wait for my decision, the steps I hold or may act on
// that are late, about to end by themselves or not taken, and what I asked. Each leaves the list once dealt with. Its own page
// (`/app/needs-attention`) for everyone; the client admin's Attention.tsx shows it above the stuck cases.
import { Anchor, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { AnswerMoreTime, BlocksApi, MoreTime } from "@zm/blocks";
import type { components } from "@zm/api-client";
import { DataTable, PageHeader, timeText } from "@zm/ui";
import { Link } from "react-router";
import { api } from "./session";

type Item = components["schemas"]["MyAttentionItem"];

const myAttention = {
  queryKey: ["app", "attention"],
  queryFn: async () => {
    const { data } = await api.GET("/app/attention");
    if (!data) throw new Error("attention");
    return data;
  },
  refetchInterval: 60_000, // a request may arrive while the page is open
};

const said = (i: Item) => {
  const until = i.request ? timeText(i.request.due) : "";
  const waits = i.request?.answer_by ? `. Waits for an answer until ${timeText(i.request.answer_by)}` : "";
  const ends = i.ending ? `. Without more time it ends by itself${new Date(i.ending) > new Date() ? ` ${timeText(i.ending)}` : ""}` : "";
  if (i.kind === "decide") return `${i.request?.by_name ?? "Someone"} asks for more time, until ${until}: ${i.request?.reason}${waits}${ends}`;
  if (i.kind === "asked") return `You asked for more time, until ${until}. Nobody has answered yet${waits}${ends}`;
  if (i.kind === "ending") return i.ending && new Date(i.ending) > new Date() ? `Ends by itself ${timeText(i.ending)}` : "Ends by itself soon";
  return i.kind === "late" ? "Late" : "Nobody has taken it for a working day";
};

export function MyAttentionList() {
  const found = useQuery(myAttention);
  return (
    <BlocksApi value={api}>
      <DataTable
        caption="Waiting for you"
        rows={found.data ?? []}
        rowKey={(i) => `${i.kind} ${i.task_id}`}
        loading={found.isPending}
        error={found.isError ? "Couldn't load what waits for you." : null}
        onRetry={() => void found.refetch()}
        emptyText="Nothing waits for you"
        columns={[
          {
            key: "step",
            header: "Step",
            render: (i) => (
              <>
                <Anchor component={Link} to={`/app/cases/${i.case_code}?tab=tasks&task=${i.task_id}`} size="sm">
                  {i.item ? `${i.name} · ${i.item}` : i.name}
                </Anchor>
                <Text size="sm" c="dimmed">
                  {i.case_code}
                </Text>
              </>
            ),
          },
          { key: "why", header: "Why", render: (i) => (i.mine && i.kind !== "asked" ? `${said(i)} · Yours` : said(i)) },
          { key: "due", header: "Due", render: (i) => (i.due ? timeText(i.due) : "—") },
          {
            key: "action",
            header: "Action",
            render: (i) => {
              const task = { id: i.task_id, name: i.name };
              if (i.kind === "decide") return <AnswerMoreTime task={task} />;
              return i.due && i.kind !== "asked" ? <MoreTime task={task} /> : null;
            },
          },
        ]}
      />
    </BlocksApi>
  );
}

export function MyAttention() {
  return (
    <Stack gap="lg">
      <PageHeader title="Needs attention" description="What waits for you: requests to decide, and steps that are late, about to end by themselves or that nobody has taken." />
      <MyAttentionList />
    </Stack>
  );
}
