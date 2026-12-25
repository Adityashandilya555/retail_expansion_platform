import { Button, Group, Select, Text, Textarea } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import { Failed } from "../../src/cases";
import type { StepDialogForm } from "./Block";

type TargetOut = components["schemas"]["TargetOut"];
type Target = TargetOut["target"];

/** What escalating does to the step (issue 506): before it is sent, and once it is. */
const SAYS: Record<TargetOut["action"], { before: string; after: (to: string, step: string) => string }> = {
  note: {
    before: "The step stays open with whoever holds it. The person you escalate to answers with a note.",
    after: (to, step) => `${to} got an escalation of ${step}. The step stays open.`,
  },
  add: {
    before: "Whoever you escalate to may do the step too. Nobody holds it until one of you takes it.",
    after: (to, step) => `${to} may now do ${step} too. It is open for whoever takes it first.`,
  },
  reassign: {
    before: "This hands the step over: only whoever you escalate to can do it from then on.",
    after: (to, step) => `${step} is now with ${to}.`,
  },
};

const keyOf = (t: Target) => (typeof t === "string" ? t : "role" in t ? `role:${t.role}` : `${t.department}:${t.level}`);

/** Issue 248: raise an open step to the level above, a department level or a role, with a reason.
 * The step stays open with whoever holds it and the target gets an "Escalation" task, unless the
 * flow lets the target do the step, too or alone (issue 506). Offered on a step whose flow lists
 * `escalate_to` (`can_escalate`); the targets load when the dialog opens. */
export function EscalateForm({ task, busy, setBusy, done, beforeMove }: StepDialogForm) {
  const api = useBlocksApi();
  const [picked, setPicked] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const targets = useQuery({
    queryKey: ["app", "task", task.id, "escalate"],
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/escalate", { params: { path: { task_id: task.id } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't load who this step can be escalated to.");
      return data;
    },
  });
  const target = targets.data?.find((t) => keyOf(t.target) === picked);
  const send = async () => {
    if (!target || !reason.trim()) return;
    setBusy(true);
    try {
      // what was typed goes with the step: once it is handed on, its holder may no longer save
      if (target.action !== "note" && beforeMove && !(await beforeMove([task.id]))) return notifyError("Save your answers, or reload, first.");
      const { data, error } = await api.POST("/app/tasks/{task_id}/escalate", {
        params: { path: { task_id: task.id } },
        body: { target: target.target, reason: reason.trim() },
      });
      if (!data) {
        notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't escalate this step.");
        return;
      }
      notifyInfo("Escalated", SAYS[data.action].after(data.target_label, task.name));
      await done();
    } finally {
      setBusy(false);
    }
  };
  if (targets.isError) return <Failed message={targets.error.message} onRetry={() => void targets.refetch()} />;
  return (
    <>
      {/* one setting for the flow, so every target says the same */}
      {targets.data?.[0] && <Text size="sm">{SAYS[targets.data[0].action].before}</Text>}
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
        <Button onClick={() => void send()} disabled={!target || !reason.trim()} loading={busy}>
          Escalate
        </Button>
      </Group>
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
