// What we did to clients (issue 704): who, what, when and why. It keeps the name of a client that is gone.
import { Anchor, Button, Group, Stack, Text } from "@mantine/core";
import { useInfiniteQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, PageHeader, timeText } from "@zm/ui";
import { Link } from "react-router";
import { api, must } from "./session";

type Line = components["schemas"]["LogLine"];
const PAGE = 100;
const WHAT: Record<Line["what"], string> = {
  created: "Created",
  paused: "Paused",
  resumed: "Resumed",
  released: "Released to the client",
  published: "Published",
  delete_asked: "Asked to delete it",
  delete_cancelled: "Cancelled its deletion",
  deleted: "Deleted for good",
  try_started: "Began to try a change on a copy",
  try_given_up: "Gave the try up",
  urgent: "Released without a try",
  restored: "Moved to a restored database",
  cleanup_allowed: "Allowed its cleanup again",
};

export function ClientLog() {
  const log = useInfiniteQuery({
    queryKey: ["client-log"],
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam }) => must(api.GET("/owner/client-log", { params: { query: { limit: PAGE, ...(pageParam && { before: pageParam }) } } })),
    getNextPageParam: (last) => (last.length === PAGE ? last.at(-1)?.id : undefined),
  });
  return (
    <Stack gap="lg">
      <PageHeader title="What was done to clients" description="Kept also after a client is gone. Nothing here can be changed." />
      <DataTable<Line>
        caption="What was done to clients"
        rows={log.data?.pages.flat() ?? []}
        rowKey={(l) => String(l.id)}
        loading={log.isPending}
        error={log.isError ? "Couldn't load this list." : null}
        onRetry={() => void log.refetch()}
        emptyText="Nothing yet"
        columns={[
          { key: "at", header: "When", render: (l) => timeText(l.at) },
          {
            key: "name",
            header: "Client",
            render: (l) =>
              l.here ? (
                <Anchor component={Link} to={`/clients/${l.client_id}`} size="sm">
                  {l.name}
                </Anchor>
              ) : (
                <span>
                  {l.name}{" "}
                  <Text span size="xs" c="dimmed">
                    ({l.slug}, gone)
                  </Text>
                </span>
              ),
          },
          { key: "what", header: "What", render: (l) => WHAT[l.what] },
          { key: "by_name", header: "Who" },
          { key: "detail", header: "Why, or which version", render: (l) => l.detail ?? "—" },
        ]}
      />
      {log.hasNextPage && (
        <Group justify="center">
          <Button variant="default" loading={log.isFetchingNextPage} onClick={() => void log.fetchNextPage()}>
            Load older lines
          </Button>
        </Group>
      )}
    </Stack>
  );
}
