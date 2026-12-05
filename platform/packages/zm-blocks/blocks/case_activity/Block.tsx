import { Text, Timeline } from "@mantine/core";
import { flowOf, WithCase, type CaseDetail } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type CaseEvent = CaseDetail["events"][number];
const ENDS = { stage_started: "started", stage_done: "done", stage_closed: "closed" } as const;

const REPAIRS = { move: "Moved to", skip: "Skipped", reopen: "Reopened at" } as const;

/** case_activity v1 (S2-29, #94): the case's events from `GET /app/cases/{code}`, oldest first:
 * what, who and when; the API sends no values (a reassignment's names only to those who may see
 * the person field). */
export function CaseActivity({ ui, page }: BlockProps) {
  const flow = flowOf(ui, page.flow);
  const stageName = (key: string | null | undefined) => flow?.stages.find((s) => s.key === key)?.name ?? key;
  const title = (e: CaseEvent, label: string) => {
    if (e.kind === "created") return `${label} created`;
    if (e.kind === "submitted") return `${e.task_name ?? e.task} submitted`;
    // S3-12: names only when the user may see the person field; else just that it moved
    if (e.kind === "reassigned") return `${e.task_name ?? e.task} reassigned${e.to_name ? ` ${e.from_name ? `from ${e.from_name} ` : ""}to ${e.to_name}` : ""}`;
    if (e.kind === "repaired") return `${REPAIRS[e.action ?? "move"]} ${stageName(e.stage)}${e.reason ? `: ${e.reason}` : ""}`;
    return `${stageName(e.stage)} ${ENDS[e.kind]}`;
  };
  return (
    <WithCase ui={ui} page={page}>
      {(c, label) => (
        <Timeline role="list" aria-label="Activity" bulletSize={12} lineWidth={2}>
          {c.events.map((e, i) => (
            <Timeline.Item key={i} role="listitem" title={title(e, label)}>
              <Text size="sm" c="dimmed">
                {e.by_name && `${e.by_name} · `}
                <time dateTime={e.at}>{new Date(e.at).toLocaleString()}</time>
              </Text>
            </Timeline.Item>
          ))}
        </Timeline>
      )}
    </WithCase>
  );
}
