import { Badge, Code, Group, SegmentedControl, Stack, Title, VisuallyHidden } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, StatusPill, type Column } from "@zm/ui";
import { useId, useState, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { tasksQuery, useBlocksApi } from "../../src/api";
import type { BlockProps } from "../../src/registry";

type TaskItem = components["schemas"]["TaskItem"];
type ColumnKey = "case" | "task" | "stage" | "created" | "due" | "assignee" | "priority";
/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { scope?: "mine" | "team"; flow?: string; group_by?: "case" | "none"; columns?: ColumnKey[] };

/** task_inbox v1 (S1-14, #30): open tasks by case; a row opens the task on its case page (D19). */
/** The inbox's word for an Operaton priority (`zm_api.tasks.priority_label`). */
export function priorityLabel(priority: number): "Urgent" | "High" | "Normal" | "Low" {
  if (priority >= 100) return "Urgent";
  if (priority >= 75) return "High";
  return priority <= 25 ? "Low" : "Normal";
}
const PRIORITY_COLOR = { Urgent: "red", High: "orange", Normal: "gray", Low: "blue" } as const;

/** Most urgent first, then the earlier due date (none last), then the oldest (the API sorts the same way). */
const priorityOf = (t: TaskItem) => t.priority ?? 50;
const byUrgency = (a: TaskItem, b: TaskItem) =>
  priorityOf(b) - priorityOf(a) ||
  (a.due ? Date.parse(a.due) : Infinity) - (b.due ? Date.parse(b.due) : Infinity) ||
  Date.parse(a.created) - Date.parse(b.created) ||
  a.id.localeCompare(b.id);

export function TaskInbox({ props, ui }: BlockProps) {
  const { scope = "mine", flow, group_by = "case", columns } = props as Props;
  const api = useBlocksApi();
  const navigate = useNavigate();
  const headingId = useId();
  const [now] = useState(() => Date.now());
  const [when, setWhen] = useState<"now" | "later">("now");
  const tasks = useQuery(tasksQuery(api, scope, flow));

  // ponytail: no case title in the header until GET /app/tasks sends one (#91 defines it)
  const stageName = (t: TaskItem) =>
    ui.flows.find((f) => f.key === t.flow)?.stages.find((s) => s.key === t.stage)?.name ?? t.stage;
  const all: Record<ColumnKey, Column<TaskItem>> = {
    case: { key: "case", header: "Case", render: (t) => <Code style={{ whiteSpace: "nowrap" }}>{t.case_code}</Code>, sortValue: (t) => t.case_code },
    task: { key: "task", header: "Task", render: (t) => t.name, sortValue: (t) => t.name },
    stage: { key: "stage", header: "Stage", render: (t) => stageName(t) ?? "—" },
    created: { key: "created", header: "Created", render: (t) => new Date(t.created).toLocaleDateString(), sortValue: (t) => Date.parse(t.created) },
    due: {
      key: "due",
      header: "Due",
      render: (t) =>
        t.due ? (
          <Group gap="xs" wrap="nowrap">
            {new Date(t.due).toLocaleDateString()}
            {Date.parse(t.due) < now && <StatusPill tone="closed">Overdue</StatusPill>}
          </Group>
        ) : (
          "—"
        ),
      sortValue: (t) => (t.due ? Date.parse(t.due) : Infinity),
    },
    assignee: { key: "assignee", header: "Assignee", render: (t) => (t.assignee ? "Assigned" : "Unassigned") },
    priority: {
      key: "priority",
      header: "Priority",
      render: (t) => {
        const label = priorityLabel(priorityOf(t));
        return <Badge color={PRIORITY_COLOR[label]} variant="light">{label}</Badge>;
      },
      sortValue: (t) => -priorityOf(t),
    },
  };
  const grouped = group_by === "case";
  const title = (tasks.data?.scope ?? scope) === "team" ? "Team queue" : "My work";
  const everything = [...(tasks.data?.rows ?? [])].sort(byUrgency);
  // Now: no follow-up, or one that has come; Later: put aside until a time still ahead
  const later = (t: TaskItem) => t.follow_up != null && Date.parse(t.follow_up) > now;
  const rows = everything.filter((t) => later(t) === (when === "later"));
  const aside = everything.filter(later).length;
  // Due shows by default once a task has an SLA (SLA); priority once any task is not normal
  const due: ColumnKey[] = rows.some((t) => t.due) ? ["due"] : [];
  const priority: ColumnKey[] = everything.some((t) => priorityOf(t) !== 50) ? ["priority"] : [];
  const shown = (columns ?? [...(grouped ? [] : (["case"] as const)), "task", "stage", "created", ...priority, ...due]).map((k) => all[k]);

  const table = (caption: ReactNode, items: TaskItem[], key?: string) => (
    <DataTable
      key={key}
      caption={caption}
      columns={shown}
      rows={items}
      rowKey={(t) => t.id}
      onRowClick={(t) => navigate(`/app/cases/${encodeURIComponent(t.case_code)}?tab=tasks&task=${encodeURIComponent(t.id)}`)}
      loading={tasks.isPending}
      error={tasks.isError ? "Couldn't load your tasks." : null}
      onRetry={() => void tasks.refetch()}
      emptyText={when === "later" ? "Nothing put aside for later" : "Nothing waiting for you"}
    />
  );

  const byCase = new Map<string, TaskItem[]>();
  for (const t of rows) byCase.set(t.case_code, [...(byCase.get(t.case_code) ?? []), t]);

  return (
    <Stack component="section" aria-labelledby={headingId} gap="sm">
      <Title order={2} size="h3" id={headingId}>
        {title}
      </Title>
      <SegmentedControl
        size="xs"
        aria-label="When"
        value={when}
        onChange={(v) => setWhen(v === "later" ? "later" : "now")}
        data={[
          { value: "now", label: "Now" },
          { value: "later", label: aside > 0 ? `Later (${aside})` : "Later" },
        ]}
      />
      {grouped && rows.length > 0
        ? [...byCase].map(([code, items]) => {
            const stages = [...new Set(items.map(stageName))].filter((s): s is string => s !== null);
            const header = (
              <Group gap="xs">
                <Code>{code}</Code>
                {stages.map((s) => (
                  <StatusPill key={s} tone="open">
                    {s}
                  </StatusPill>
                ))}
              </Group>
            );
            return table(header, items, code);
          })
        : table(<VisuallyHidden>{title}</VisuallyHidden>, rows)}
    </Stack>
  );
}
