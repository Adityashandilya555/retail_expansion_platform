import { Anchor, Paper, Stack, Text, Timeline, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { timeText } from "@zm/ui";
import { useId } from "react";
import { Link } from "react-router";
import { useBlocksApi } from "../../src/api";
import { Failed, Loading } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Activity = components["schemas"]["ActivityOut"];
/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { flow?: string; limit?: number };

const what = (a: Activity) =>
  a.kind === "created" ? "Started" : a.kind === "stage_done" ? `${a.stage} done` : `${a.task_name}${a.outcome ? `: ${a.outcome}` : " submitted"}`;

/** activity_feed v1 (S3-40): what happened lately across the cases the user may see, newest first, from
 * `GET /app/activity`. Each line opens its case. */
export function ActivityFeed({ props }: BlockProps) {
  const { flow, limit = 8 } = props as Props;
  const api = useBlocksApi();
  const headingId = useId();
  const feed = useQuery({
    queryKey: ["app", "activity", flow ?? null, limit],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/activity", { params: { query: { flow, limit } } });
      if (!data) throw new Error(`GET /app/activity answered ${response.status}`);
      return data;
    },
  });
  return (
    <Paper withBorder p="md" component="section" aria-labelledby={headingId}>
      <Stack gap="sm">
        <Title order={3} size="h4" id={headingId}>
          Recent activity
        </Title>
        {feed.isPending ? (
          <Loading />
        ) : feed.isError ? (
          <Failed message="Couldn't load the activity." onRetry={() => void feed.refetch()} />
        ) : feed.data.length === 0 ? (
          <Text c="dimmed">Nothing has happened yet</Text>
        ) : (
          <Timeline role="list" aria-labelledby={headingId} bulletSize={12} lineWidth={2} styles={{ itemTitle: { fontSize: "var(--mantine-font-size-sm)" } }}>
            {feed.data.map((a, i) => (
              <Timeline.Item key={i} role="listitem" title={what(a)}>
                <Text size="xs" c="dimmed">
                  <Anchor component={Link} to={`/app/cases/${encodeURIComponent(a.case_code)}`} inherit underline="always">
                    {a.case_code}
                  </Anchor>
                  {a.by_name && ` · ${a.by_name}`}
                  {" · "}
                  <time dateTime={a.at}>{timeText(a.at)}</time>
                </Text>
              </Timeline.Item>
            ))}
          </Timeline>
        )}
      </Stack>
    </Paper>
  );
}
