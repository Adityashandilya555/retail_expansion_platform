import { Accordion, Button, Group, Modal, Select, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { ZmForm, type FormSchema, type ZmFormProps } from "@zm/forms";
import { DataTable, notifyError, notifyInfo, StatusPill } from "@zm/ui";
import { useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import { fileApi, peopleLoader, useBlocksApi } from "../../src/api";
import { Failed, flowOf, Loading, WithCase, type CaseDetail } from "../../src/cases";
import type { BlockProps } from "../../src/registry";

type Decision = CaseDetail["history"][number];
type OpenTask = CaseDetail["tasks"][number];

/** S3-12: hand an open step assigned from a person field to someone else that field could pick;
 * offered to the step's stage level 2 (`can_reassign`). */
function Reassign({ task }: { task: OpenTask }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [picked, setPicked] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const people = useQuery({
    queryKey: ["app", "task", task.id, "assignee-candidates"],
    enabled: opened,
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/assignee/candidates", { params: { path: { task_id: task.id } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't load who can take this step.");
      return data;
    },
  });
  const now = people.data?.holder_name;
  const send = async () => {
    if (!picked || sending) return;
    setSending(true);
    try {
      const { data, error } = await api.POST("/app/tasks/{task_id}/assignee", { params: { path: { task_id: task.id } }, body: { user_id: picked } });
      if (!data) {
        notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't reassign this step.");
        return;
      }
      notifyInfo("Reassigned", `${task.name} is now ${data.assignee_name}'s.`);
      setOpened(false);
      setPicked(null);
      await Promise.all([queries.invalidateQueries({ queryKey: ["app", "case"] }), queries.invalidateQueries({ queryKey: ["app", "tasks"] })]);
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpened(true)} aria-label={`Reassign ${task.name}`}>
        Reassign
      </Button>
      <Modal
        opened={opened}
        onClose={() => !sending && setOpened(false)} // never mid-request: its answer would land unseen
        closeOnEscape={!sending}
        closeOnClickOutside={!sending}
        title={`Reassign ${task.name}`}
        closeButtonProps={{ "aria-label": "Close", disabled: sending }}
      >
        <Stack gap="sm">
          {people.isError ? (
            <Failed message={people.error.message} onRetry={() => void people.refetch()} />
          ) : (
            <>
              {now && <Text size="sm">Now with {now}.</Text>}
              <Select
                label={people.data?.department ? `Who takes it (${people.data.department})` : "Who takes it"}
                placeholder={people.isPending ? "Loading…" : "Pick a person"}
                searchable
                data={(people.data?.people ?? []).filter((p) => p.id !== task.assignee).map((p) => ({ value: p.id, label: `${p.name} · ${p.email}` }))}
                value={picked}
                onChange={setPicked}
                disabled={people.isPending}
              />
              {people.data && (
                <Text size="xs" c="dimmed">
                  {people.data.moves_field
                    ? "Their other open steps from the same person field, and the later ones, go to them too."
                    : "Only this step moves: the later steps stay with whoever the case names for them."}
                </Text>
              )}
              <Group justify="flex-end">
                <Button onClick={() => void send()} disabled={!picked} loading={sending}>
                  Reassign
                </Button>
              </Group>
            </>
          )}
        </Stack>
      </Modal>
    </>
  );
}

/** One task's form, inline: submitting closes it and refreshes the case and the inboxes. */
function TaskForm({ id, caseLabel }: { id: string; caseLabel: string }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [, setParams] = useSearchParams();
  const loadPeople = useMemo(() => peopleLoader(api, { task_id: id }), [api, id]);
  const task = useQuery({
    queryKey: ["app", "task", id],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/tasks/{task_id}", { params: { path: { task_id: id } } });
      if (!data) throw new Error(`GET /app/tasks/${id} answered ${response.status}`);
      return data;
    },
  });
  const code = task.data?.case.code;
  const files = useMemo(() => fileApi(api, { task_id: id }, code), [api, id, code]);
  if (task.isPending) return <Loading />;
  if (task.isError) return <Failed message="Couldn't load this task." onRetry={() => void task.refetch()} />;

  const t = task.data;
  const caseData = Object.fromEntries(Object.entries(t.show).map(([key, value]) => [key, { label: t.show_labels[key] ?? key, value }]));
  const submit: ZmFormProps["onSubmit"] = async (values, extra) => {
    const { data, error, response } = await api.POST("/app/tasks/{task_id}/submit", {
      params: { path: { task_id: id }, header: { "Idempotency-Key": crypto.randomUUID() } },
      body: { values, ...(extra?.reason !== undefined && { reason: extra.reason }) },
    });
    if (!data) {
      if (response.status === 422 && error?.errors) return error.errors;
      notifyError(error?.detail ?? "Couldn't submit this task.");
      return;
    }
    notifyInfo("Submitted", `${t.task.name} is done.`);
    setParams(
      (p) => {
        p.delete("task");
        return p;
      },
      { replace: true },
    );
    await Promise.all([
      queries.invalidateQueries({ queryKey: ["app", "case"] }),
      queries.invalidateQueries({ queryKey: ["app", "tasks"] }),
    ]);
  };
  return (
    <Stack gap="sm">
      {t.approval && <ChainProgress chain={t.approval.chain} />}
      <ZmForm
        key={id}
        schema={t.form.schema as FormSchema}
        layout={t.form.layout as ZmFormProps["layout"]}
        readOnly={!t.editable}
        values={t.editable ? t.prefill : undefined} // a line items list seeded from the case's earlier one, to fill (S2-12)
        caseLabel={caseLabel}
        caseData={caseData}
        onSubmit={submit}
        files={files}
        loadPeople={loadPeople}
        approval={t.approval ? { reasons: t.approval.reasons } : undefined}
      />
    </Stack>
  );
}

type Link = NonNullable<components["schemas"]["TaskDetail"]["approval"]>["chain"][number];
const STATUS: Record<Link["status"], { word: string; tone: "done" | "open" | "queued" | "closed" }> = {
  approved: { word: "approved", tone: "done" },
  pending: { word: "pending", tone: "queued" },
  sent_back: { word: "sent back", tone: "open" },
  rejected: { word: "rejected", tone: "closed" },
};

/** An approval's progress in this round, e.g. "Legal L2 approved · Legal L3 pending" (S2-11). */
function ChainProgress({ chain }: { chain: Link[] }) {
  return (
    <Group gap="xs" aria-label="Approval progress" role="list">
      {chain.map((link, i) => (
        <Group key={i} gap={4} role="listitem">
          {i > 0 && (
            <Text size="sm" c="dimmed" aria-hidden>
              ·
            </Text>
          )}
          <StatusPill tone={STATUS[link.status].tone}>
            {link.department_name} L{link.level} {STATUS[link.status].word}
          </StatusPill>
          {link.by_name && (
            <Text size="xs" c="dimmed">
              {link.by_name}
            </Text>
          )}
        </Group>
      ))}
    </Group>
  );
}

/** case_tasks v1 (S1-25, #92): the case's open tasks the user can act on, each opening its form
 * inline (`?task=<id>` opens one directly), and the case's decision history. */
export function CaseTasks({ ui, page }: BlockProps) {
  const [params, setParams] = useSearchParams();
  const open = params.get("task");
  const flow = flowOf(ui, page.flow);
  const stageName = (key: string | null) => flow?.stages.find((s) => s.key === key)?.name ?? key;
  return (
    <WithCase ui={ui} page={page}>
      {(c, label) => {
        // a lead opening a teammate's task from the team inbox (`?task=`) reads it
        const shown = c.tasks.filter((t) => t.can_act || t.id === open);
        const movable = c.tasks.filter((t) => t.can_reassign);
        return (
          <Stack gap="xl">
            <Stack gap="sm">
              <Title order={2} size="h4">
                Your tasks
              </Title>
              {shown.length === 0 ? (
                <Text size="sm" c="dimmed">
                  Nothing for you to do on this {label.toLowerCase()}
                </Text>
              ) : (
                <Accordion
                  variant="separated"
                  value={open}
                  onChange={(id) =>
                    setParams(
                      (p) => {
                        if (id) p.set("task", id);
                        else p.delete("task");
                        return p;
                      },
                      { replace: true },
                    )
                  }
                >
                  {shown.map((t) => (
                    <Accordion.Item key={t.id} value={t.id}>
                      <Accordion.Control>
                        <Group gap="sm">
                          <Text>{t.name}</Text>
                          {t.stage && <StatusPill tone="open">{stageName(t.stage)}</StatusPill>}
                          {!t.can_act && <StatusPill tone="queued">View only</StatusPill>}
                        </Group>
                      </Accordion.Control>
                      <Accordion.Panel>{open === t.id && <TaskForm id={t.id} caseLabel={label} />}</Accordion.Panel>
                    </Accordion.Item>
                  ))}
                </Accordion>
              )}
            </Stack>
            {movable.length > 0 && (
              <Stack gap="sm">
                <Title order={2} size="h4">
                  Assigned steps you can reassign
                </Title>
                {movable.map((t) => (
                  <Group key={t.id} gap="sm" justify="space-between">
                    <Group gap="sm">
                      <Text>{t.name}</Text>
                      {t.stage && <StatusPill tone="open">{stageName(t.stage)}</StatusPill>}
                    </Group>
                    <Reassign task={t} />
                  </Group>
                ))}
              </Stack>
            )}
            <DataTable<Decision>
              caption="Decision history"
              rows={c.history}
              rowKey={(d) => `${d.task}:${d.at}`}
              emptyText="No decisions yet"
              columns={[
                { key: "task", header: "Task", render: (d) => d.task_name },
                { key: "by", header: "Who", render: (d) => d.by_name ?? "—" },
                { key: "outcome", header: "Outcome", render: (d) => d.outcome_label ?? d.outcome ?? "—" },
                { key: "reason", header: "Reason", render: (d) => d.reason_label ?? "" },
                { key: "comment", header: "Comment", render: (d) => d.comment ?? "" },
                { key: "at", header: "When", render: (d) => new Date(d.at).toLocaleString(), sortValue: (d) => d.at },
              ]}
            />
          </Stack>
        );
      }}
    </WithCase>
  );
}
