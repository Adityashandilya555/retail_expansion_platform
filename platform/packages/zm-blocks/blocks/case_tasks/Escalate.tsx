import { Button, Group, Modal, Select, Stack, Text, Textarea } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import { Failed } from "../../src/cases";

type Target = components["schemas"]["TargetOut"]["target"];

const keyOf = (t: Target) => (typeof t === "string" ? t : "role" in t ? `role:${t.role}` : `${t.department}:${t.level}`);

/** Issue 248: raise an open step to the level above, a department level or a role, with a reason.
 * The step stays open with whoever holds it; the target gets an "Escalation" task. Offered on a step
 * whose flow lists `escalate_to` (`can_escalate`); the targets load when the dialog opens. */
export function Escalate({ task }: { task: { id: string; name: string } }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [picked, setPicked] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const targets = useQuery({
    queryKey: ["app", "task", task.id, "escalate"],
    enabled: opened,
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/escalate", { params: { path: { task_id: task.id } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't load who this step can be escalated to.");
      return data;
    },
  });
  const target = targets.data?.find((t) => keyOf(t.target) === picked);
  const send = async () => {
    if (!target || !reason.trim() || sending) return;
    setSending(true);
    try {
      const { data, error } = await api.POST("/app/tasks/{task_id}/escalate", {
        params: { path: { task_id: task.id } },
        body: { target: target.target, reason: reason.trim() },
      });
      if (!data) {
        notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't escalate this step.");
        return;
      }
      notifyInfo("Escalated", `${data.target_label} got an escalation of ${task.name}. The step stays open.`);
      setOpened(false);
      setPicked(null);
      setReason("");
      await Promise.all(["case", "tasks", "team"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpened(true)} aria-label={`Escalate ${task.name}`}>
        Escalate
      </Button>
      <Modal
        opened={opened}
        onClose={() => !sending && setOpened(false)}
        closeOnEscape={!sending}
        closeOnClickOutside={!sending}
        title={`Escalate ${task.name}`}
        closeButtonProps={{ "aria-label": "Close", disabled: sending }}
      >
        <Stack gap="sm">
          {targets.isError ? (
            <Failed message={targets.error.message} onRetry={() => void targets.refetch()} />
          ) : (
            <>
              <Text size="sm">The step stays open with whoever holds it. The person you escalate to answers with a note.</Text>
              <Select
                label="Escalate to"
                placeholder={targets.isPending ? "Loading…" : "Pick who"}
                data={(targets.data ?? []).map((t) => ({ value: keyOf(t.target), label: t.label }))}
                value={picked}
                onChange={setPicked}
                disabled={targets.isPending}
              />
              <Textarea label="Why" required value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
              <Group justify="flex-end">
                <Button onClick={() => void send()} disabled={!target || !reason.trim()} loading={sending}>
                  Escalate
                </Button>
              </Group>
            </>
          )}
        </Stack>
      </Modal>
    </>
  );
}

/** Issue 248: on an escalation task, the step it was raised on, by whom and why. Nothing when the
 * task isn't one (404) or the record can't be read. */
export function EscalationNote({ taskId }: { taskId: string }) {
  const api = useBlocksApi();
  const found = useQuery({
    queryKey: ["app", "task", taskId, "escalation"],
    retry: false,
    queryFn: async () => {
      const { data } = await api.GET("/app/tasks/{task_id}/escalation", { params: { path: { task_id: taskId } } });
      return data ?? null;
    },
  });
  if (!found.data) return null;
  const e = found.data;
  return (
    <Text size="sm">
      {e.by_name ?? "Someone"} escalated {e.step} on {e.case_code} to {e.target_label}: {e.reason}. Answer with a note, or reassign it.
    </Text>
  );
}
