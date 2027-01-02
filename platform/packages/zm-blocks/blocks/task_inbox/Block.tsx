import { ActionIcon, Button, Group, Menu, Modal, Paper, SegmentedControl, Select, Stack, Text, TextInput, Title, UnstyledButton, VisuallyHidden } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CaughtUp, type Column, DataTable, dayText, notifyError, StatusPill } from "@zm/ui";
import { lazy, Suspense, useId, useState } from "react";
import { Link, useNavigate } from "react-router";
import { tasksQuery, useBlocksApi } from "../../src/api";
import { CaseCode, Failed, LEVELS, Loading, PRIORITY } from "../../src/cases";
import type { BlockProps } from "../../src/registry";
import { TakenSteps } from "../../src/Taken";
import { askedApart, byUrgency, levelOf, priorityOf, taskName, taskPath, type TaskItem } from "./order";

// drawn with the design library: loads only for a page that asks for the cards
const WorkCards = lazy(() => import("./Cards"));
const WaitingSteps = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.WaitingSteps })));

/** Below the user's own work: what would be theirs next, in cases that wait for an approval (issue 844), and what others took. */
function Below({ flow, ui }: { flow?: string; ui: BlockProps["ui"] }) {
  return (
    <>
      <Suspense fallback={null}>
        <WaitingSteps flow={flow} ui={ui} />
      </Suspense>
      <TakenSteps flow={flow} />
    </>
  );
}

type ColumnKey = "case" | "task" | "stage" | "created" | "due" | "assignee" | "priority";
/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { scope?: "mine" | "team"; flow?: string; group_by?: "case" | "none"; columns?: ColumnKey[]; view?: "table" | "panel" | "cards" };

/** task_inbox v1 (S1-14, #30): open tasks by case; a row opens the task on its case page (D19). v2 adds
 * `view: panel` (S3-40), v3 `view: cards`. */
export function TaskInbox(block: BlockProps) {
  const { scope = "mine", flow, view } = block.props as Props;
  if (view !== "cards") return <TaskList {...block} />;
  return (
    <Stack gap="sm">
      <Suspense fallback={<Loading />}>
        <WorkCards scope={scope} flow={flow} ui={block.ui} />
      </Suspense>
      {scope === "mine" && <Below flow={flow} ui={block.ui} />}
    </Stack>
  );
}

function TaskList({ props, ui }: BlockProps) {
  const { scope = "mine", flow, group_by = "case", columns, view = "table" } = props as Props;
  const api = useBlocksApi();
  const navigate = useNavigate();
  const headingId = useId();
  const [now] = useState(() => Date.now());
  const [when, setWhen] = useState<"now" | "later">("now");
  const [only, setOnly] = useState<string | null>(null); // one priority's tasks (issue 558)
  const queries = useQueryClient();
  const [aside, setAside] = useState<TaskItem | null>(null);
  const [day, setDay] = useState("");
  const [saving, setSaving] = useState(false);
  const followUp = async (t: TaskItem, at: string | null) => {
    setSaving(true);
    try {
      const { data, error } = await api.PUT("/app/tasks/{task_id}/follow-up", { params: { path: { task_id: t.id } }, body: { at } });
      if (!data) {
        notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't set the follow-up.");
        return;
      }
      setAside(null);
      await queries.invalidateQueries({ queryKey: ["app", "tasks"] });
    } finally {
      setSaving(false);
    }
  };
  const tomorrow = new Date(now + 86_400_000).toLocaleDateString("en-CA");
  const tasks = useQuery(tasksQuery(api, scope, flow));
  // `mine` lists a task with an assignee only when it is the user's own: those can be put aside
  const mine = (tasks.data?.scope ?? scope) === "mine";

  const asked = (t: TaskItem) =>
    askedApart(t) ? (
      <Group component="span" gap={4} wrap="nowrap">
        <StatusPill tone="warning">{askedApart(t)}</StatusPill>
        {t.release_version != null && (
          <Text span size="xs" c="dimmed">
            Asked by release v{t.release_version}
          </Text>
        )}
      </Group>
    ) : null;
  // ponytail: no case title in the header until GET /app/tasks sends one (#91 defines it)
  const stageName = (t: TaskItem) =>
    ui.flows.find((f) => f.key === t.flow)?.stages.find((s) => s.key === t.stage)?.name ?? t.stage;
  const all: Record<ColumnKey, Column<TaskItem>> = {
    case: { key: "case", header: "Case", render: (t) => <CaseCode code={t.case_code} business={t.business_code} />, sortValue: (t) => t.case_code },
    task: {
      key: "task",
      header: "Task",
      render: (t) =>
        askedApart(t) ? (
          <Stack gap={2}>
            {asked(t)}
            {taskName(t)}
          </Stack>
        ) : (
          taskName(t)
        ),
      sortValue: (t) => taskName(t),
    },
    stage: { key: "stage", header: "Stage", render: (t) => stageName(t) ?? "—" },
    created: { key: "created", header: "Created", render: (t) => dayText(t.created), sortValue: (t) => Date.parse(t.created) },
    due: {
      key: "due",
      header: "Due",
      render: (t) =>
        t.due ? (
          <Group gap="xs" wrap="nowrap">
            {dayText(t.due)}
            {Date.parse(t.due) < now && <StatusPill tone="closed">Overdue</StatusPill>}
          </Group>
        ) : (
          "—"
        ),
      sortValue: (t) => (t.due ? Date.parse(t.due) : Infinity),
    },
    assignee: { key: "assignee", header: "Assignee", render: (t) => (t.assignee || t.held ? "Assigned" : "Unassigned") },
    priority: {
      key: "priority",
      header: "Priority",
      render: (t) => {
        const [tone, label] = PRIORITY[levelOf(t)];
        return <StatusPill tone={tone}>{label}</StatusPill>;
      },
      sortValue: (t) => -priorityOf(t),
    },
  };
  const actions: Column<TaskItem> = {
    key: "follow_up",
    header: "Actions",
    render: (t) =>
      mine && t.assignee ? (
        <Menu position="bottom-end">
          <Menu.Target>
            <ActionIcon variant="subtle" color="gray" aria-label={`Actions for ${t.name}`} onClick={(e) => e.stopPropagation()}>
              ⋯
            </ActionIcon>
          </Menu.Target>
          <Menu.Dropdown onClick={(e) => e.stopPropagation()}>
            <Menu.Item
              onClick={() => {
                setDay("");
                setAside(t);
              }}
            >
              Follow up…
            </Menu.Item>
            {t.follow_up && <Menu.Item onClick={() => void followUp(t, null)}>Clear follow-up</Menu.Item>}
          </Menu.Dropdown>
        </Menu>
      ) : null,
  };
  const grouped = group_by === "case";
  const title = (tasks.data?.scope ?? scope) === "team" ? "Team queue" : "My work";
  const everything = [...(tasks.data?.rows ?? [])].sort(byUrgency);
  // Now: no follow-up, or one that has come; Later: put aside until a time still ahead
  const later = (t: TaskItem) => t.follow_up != null && Date.parse(t.follow_up) > now;
  const rows = everything.filter((t) => later(t) === (when === "later") && (!only || levelOf(t) === only));
  const levels = LEVELS.filter((l) => l === only || everything.some((t) => levelOf(t) === l));
  const byCase = new Map<string, TaskItem[]>();
  for (const t of rows) byCase.set(t.case_code, [...(byCase.get(t.case_code) ?? []), t]);
  const asideCount = everything.filter(later).length;
  // Due shows by default once a task has an SLA (SLA); priority once any task is not normal
  const due: ColumnKey[] = rows.some((t) => t.due) ? ["due"] : [];
  const priority: ColumnKey[] = everything.some((t) => priorityOf(t) !== 50) ? ["priority"] : [];
  const keys = columns ?? ["task", "stage", "created", ...priority, ...due];
  // which case a task is for always shows: `columns` may leave it out only for an ungrouped list
  const shown = (keys.includes("case") || (columns && !grouped) ? keys : (["case", ...keys] as const)).map((k) => all[k]);
  if (!columns && mine && rows.some((t) => t.assignee)) shown.push(actions); // `columns` is taken as written

  /** What an empty list says, unless nothing at all waits for them. */
  const nothing = only ? "Nothing of this priority" : when === "later" ? "Nothing put aside for later" : null;
  const table = (
    <DataTable
      caption={<VisuallyHidden>{title}</VisuallyHidden>}
      columns={shown}
      rows={grouped ? [...byCase.values()].flat() : rows} // a case's tasks together, the most urgent case first
      rowKey={(t) => t.id}
      onRowClick={(t) => navigate(taskPath(t))}
      loading={tasks.isPending}
      error={tasks.isError ? "Couldn't load your tasks." : null}
      onRetry={() => void tasks.refetch()}
      emptyText={nothing ?? "Nothing waiting for you"}
    />
  );

  /** `view: panel` (v2, S3-40): one link per task, with what needs saying as pills. */
  const line = (t: TaskItem) => {
    const [tone, label] = PRIORITY[levelOf(t)];
    const late = t.due && Date.parse(t.due) < now;
    return (
      <li key={t.id} style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}>
        <UnstyledButton component={Link} to={taskPath(t)} display="block" px="sm" py="xs">
          <Group component="span" justify="space-between" wrap="nowrap" gap="xs">
            <Text span size="sm" fw={500} lineClamp={2}>
              {taskName(t)}
            </Text>
            <Group component="span" gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
              {label !== "Normal" && <StatusPill tone={tone}>{label}</StatusPill>}
              {t.due && <StatusPill tone={late ? "closed" : "queued"}>{late ? "Overdue" : `Due ${dayText(t.due)}`}</StatusPill>}
            </Group>
          </Group>
          <Text span display="block" size="xs" c="dimmed">
            {[...(grouped ? [] : [t.case_code, t.business_code]), stageName(t)].filter(Boolean).join(" · ")}
          </Text>
          {asked(t)}
        </UnstyledButton>
      </li>
    );
  };
  const panel = () => {
    if (tasks.isPending) return <Loading />;
    if (tasks.isError) return <Failed message="Couldn't load your tasks." onRetry={() => void tasks.refetch()} />;
    if (rows.length === 0)
      return (
        <Group gap="xs" wrap="nowrap">
          {!nothing && <CaughtUp height={28} />}
          <Text c={nothing ? "dimmed" : undefined} fw={nothing ? undefined : 600}>
            {nothing ?? "You're all caught up"}
          </Text>
        </Group>
      );
    return (grouped ? [...byCase] : [["", rows] as const]).map(([code, items]) => (
      <Paper withBorder key={code} style={{ overflow: "hidden" }}>
        {code && (
          <Text size="sm" fw={600} px="sm" py="xs" ff="monospace">
            {code}
            {items[0]?.business_code && (
              <Text span size="xs" fw={400} c="dimmed" ff="text">
                {" "}
                {items[0].business_code}
              </Text>
            )}
          </Text>
        )}
        <ul aria-label={code ? `Tasks of ${code}` : title} style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {items.map(line)}
        </ul>
      </Paper>
    ));
  };

  return (
    <Stack component="section" aria-labelledby={headingId} gap="sm">
      <Group justify="space-between" gap="xs">
        <Title order={2} size="h3" id={headingId}>
          {title}
        </Title>
        <Group gap="xs">
          {levels.length > 1 && (
            <Select
              size="xs"
              aria-label="Filter by priority"
              placeholder="Any priority"
              data={levels.map((l) => ({ value: l, label: PRIORITY[l][1] }))}
              value={only}
              onChange={setOnly}
              clearable
              w={130}
            />
          )}
          <SegmentedControl
            size="xs"
            aria-label="When"
            value={when}
            onChange={(v) => setWhen(v === "later" ? "later" : "now")}
            data={[
              { value: "now", label: "Now" },
              { value: "later", label: asideCount > 0 ? `Later (${asideCount})` : "Later" },
            ]}
          />
        </Group>
      </Group>
      <Modal opened={aside !== null} onClose={() => setAside(null)} title={aside ? `Follow up: ${aside.name}` : ""}>
        <Stack>
          <TextInput type="date" label="Bring it back on" min={tomorrow} value={day} onChange={(e) => setDay(e.currentTarget.value)} />
          <Button
            disabled={day === "" || day < tomorrow}
            loading={saving}
            onClick={() => aside && void followUp(aside, new Date(`${day}T09:00:00`).toISOString())}
          >
            Confirm
          </Button>
        </Stack>
      </Modal>
      {view === "panel" ? panel() : table}
      {scope === "mine" && <Below flow={flow} ui={ui} />}
    </Stack>
  );
}
