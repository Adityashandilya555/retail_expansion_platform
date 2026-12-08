// Who changed a value, from what and when (S3-53): the history icon beside a value opens a
// drawer with its timeline, and case_activity's "Changes" filter lists the all-fields history.
import { ActionIcon, Drawer, Text, Timeline } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import type { FieldSchema } from "@zm/forms";
import { HistoryIcon } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "./api";
import { Failed, Loading, startFieldText, type FlowOf } from "./cases";

export type FieldChange = components["schemas"]["FieldChangeOut"];

/** `GET /app/cases/{code}/history`: one field's changes, or every visible field's. */
export function useFieldHistory(
  code: string,
  field: string | undefined,
  enabled = true,
) {
  const api = useBlocksApi();
  return useQuery({
    queryKey: ["app", "case", code, "history", field ?? null],
    enabled,
    queryFn: async () => {
      const { data, response } = await api.GET("/app/cases/{code}/history", {
        params: { path: { code }, query: { field } },
      });
      if (!data)
        throw new Error(
          `GET /app/cases/${code}/history answered ${response.status}`,
        );
      return data.entries;
    },
  });
}

/** A history icon for `field`; its drawer reads the timeline only once opened. */
export function FieldHistory({
  code,
  field,
  label,
  flow,
  property,
  type,
}: {
  code: string;
  field: string;
  label: string;
  flow: FlowOf;
  /** The field's schema or workflow type, for a field the start form doesn't have (S3-55): its values read by type. */
  property?: FieldSchema | null;
  type?: string | null;
}) {
  const [opened, setOpened] = useState(false);
  const found = useFieldHistory(code, field, opened);
  return (
    <>
      <ActionIcon
        variant="subtle"
        size="sm"
        aria-label={`History of ${label}`}
        onClick={() => setOpened(true)}
      >
        <HistoryIcon size={14} aria-hidden />
      </ActionIcon>
      <Drawer
        opened={opened}
        onClose={() => setOpened(false)}
        position="right"
        title={`${label} history`}
      >
        {found.isPending ? (
          <Loading />
        ) : found.isError ? (
          <Failed
            message="Couldn't load this history."
            onRetry={() => void found.refetch()}
          />
        ) : found.data.length === 0 ? (
          <Text size="sm" c="dimmed">
            No changes recorded
          </Text>
        ) : (
          <Timeline
            role="list"
            aria-label={`${label} history`}
            bulletSize={12}
            lineWidth={2}
          >
            {found.data.map((e, i) => (
              <Timeline.Item
                key={i}
                role="listitem"
                title={`${e.old === null ? "—" : startFieldText(flow, field, e.old, property, type)} → ${startFieldText(flow, field, e.new, property, type)}`}
              >
                <Text size="sm" c="dimmed">
                  {e.by_name ?? "The system"}
                  {e.step_name && ` · ${e.step_name}`}
                  {e.reason && ` · ${e.reason}`} ·{" "}
                  <time dateTime={e.at}>{new Date(e.at).toLocaleString()}</time>
                </Text>
              </Timeline.Item>
            ))}
          </Timeline>
        )}
      </Drawer>
    </>
  );
}
