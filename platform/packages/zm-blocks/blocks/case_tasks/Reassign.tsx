import { Button, Checkbox, Group, MultiSelect, Stack, Text, Textarea } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { dateFormat, notifyError, notifyInfo } from "@zm/ui";
import { useState } from "react";
import { useBlocksApi } from "../../src/api";
import { Failed, heldBy } from "../../src/cases";
import type { StepDialogForm } from "./Block";

/** The most steps one request moves (the API's limit). */
const MAX = 50;
/** The most people one step is given to (the API's limit). */
const MAX_PEOPLE = 20;

/** A day without a time: in UTC, so no timezone moves it to the day before. */
const lastDay = (day: string) => dateFormat({ day: "numeric", month: "short", timeZone: "UTC" }).format(new Date(day));

/** S3-12, S3-34 and issue 499: hand open steps to someone who could do them (the person their field
 * could pick, or a member of their group), or back to their group, with the reason the policy asks
 * for. The opened step moves, and any other step ticked here, of this case or another; the later
 * steps from its person field only when asked. Several people (issue 712): whoever takes it first has it. */
export function ReassignForm({ task, busy, setBusy, done, beforeMove }: StepDialogForm) {
  const api = useBlocksApi();
  const [picked, setPicked] = useState<string[]>([]);
  const [reason, setReason] = useState("");
  const [picks, setPicks] = useState([task.id]);
  const [later, setLater] = useState(false);
  const people = useQuery({
    queryKey: ["app", "task", task.id, "assignee-candidates"],
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/assignee/candidates", { params: { path: { task_id: task.id } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't load who can take this step.");
      return data;
    },
  });
  // the Team page's own list: every open step this person may move; a holder gives only the one they hold
  const moreThanOne = people.data !== undefined && !people.data.holding;
  const team = useQuery({
    enabled: moreThanOne,
    queryKey: ["app", "team"],
    queryFn: async () => {
      const { data } = await api.GET("/app/team/tasks");
      if (!data) throw new Error("Couldn't load your other steps.");
      return data;
    },
  });
  // the same holder's first, otherwise in the server's order (most urgent first)
  const theirs = (t: { assignee?: string | null }) => Number(t.assignee === task.assignee);
  // switched off, the query still has what another screen loaded
  const others = (moreThanOne ? (team.data ?? []) : []).filter((t) => t.id !== task.id).sort((a, b) => theirs(b) - theirs(a));
  const steps = picks.filter((id) => id === task.id || others.some((t) => t.id === id)); // not one finished since it was ticked
  if (people.isError) return <Failed message={people.error.message} onRetry={() => void people.refetch()} />;
  const found = people.data;
  const reasoned = !found?.reason_required || reason.trim() !== "";
  const label = (p: { id: string; name: string; email: string }) => {
    const until = found?.away?.[p.id];
    return [p.name, p.email, until && `away until ${lastDay(until)}`].filter(Boolean).join(" · ");
  };
  const one = picked.length === 1;
  const unchanged = one && picked[0] === task.assignee;
  const send = async (toGroup: boolean) => {
    const more = steps.filter((id) => id !== task.id);
    setBusy(true);
    try {
      if (beforeMove && !(await beforeMove(steps))) return notifyError("Save your answers, or reload, first.");
      const { data, error } = await api.POST("/app/tasks/{task_id}/assignee", {
        params: { path: { task_id: task.id } },
        body: {
          ...(toGroup ? { to_group: true } : one ? { user_id: picked[0], ...(later && { later_steps: true }) } : { user_ids: picked }),
          ...(reason.trim() && { reason: reason.trim() }),
          ...(more.length > 0 && { task_ids: more }),
        },
      });
      if (!data) {
        const first = error?.errors?.[0];
        const who = found?.people.find((p) => p.id === picked[Number(/^\/user_ids\/(\d+)$/.exec(first?.path ?? "")?.[1])]);
        // of several steps, the detail names each that can't move
        const why = (more.length === 0 && first?.message) || (error?.detail ?? "Couldn't give this step.");
        notifyError(who ? `${who.name}: ${why}` : why);
        // whoever can't take it any more, or a step that is gone, leaves the lists: the next try can go through
        const [now] = await Promise.all([people.refetch(), found?.holding ? null : team.refetch()]);
        if (now.data) setPicked((ids) => ids.filter((id) => now.data.people.some((p) => p.id === id)));
        return;
      }
      const what = data.moved.length > 1 ? `${data.moved.length} steps are` : `${task.name} is`;
      const several = data.offered_to?.length ? `${what} for ${data.offered_to.join(" or ")}: whoever takes it first has it.` : null;
      notifyInfo("Given", several ?? (data.assignee_name ? `${what} now ${data.assignee_name}'s.` : `${what} back with ${data.moved.length > 1 ? "their" : "its"} group.`));
      if (data.not_moved.length > 0) notifyError(`Not moved: ${data.not_moved.map((n) => `${n.name} on ${n.case_code} (${n.reason})`).join(", ")}`);
      await done();
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      {found?.holder_name && <Text size="sm">Now with {found.holder_name}.</Text>}
      {!!found?.offered_to?.length && <Text size="sm">Given to {found.offered_to.join(" or ")}. Nobody has taken it yet.</Text>}
      {moreThanOne && team.isError && <Failed message={team.error.message} onRetry={() => void team.refetch()} />}
      {others.length > 0 && (
        <Checkbox.Group label="Steps to move" description={steps.length >= MAX ? `${MAX} at most at once` : undefined} value={steps} onChange={setPicks}>
          <Stack gap="xs" mah={200} style={{ overflowY: "auto" }}>
            <Checkbox value={task.id} label={task.name} disabled />
            {others.map((t) => (
              <Checkbox key={t.id} value={t.id} disabled={steps.length >= MAX && !steps.includes(t.id)} label={[t.name, t.item, t.case_code, heldBy(t)].filter(Boolean).join(" · ")} />
            ))}
          </Stack>
        </Checkbox.Group>
      )}
      <MultiSelect
        label={found?.department ? `Who takes it (${found.department})` : "Who takes it"}
        placeholder={people.isPending ? "Loading…" : picked.length ? undefined : "Pick one or more people"}
        description="Pick several and whoever takes it first has it."
        searchable
        data={(found?.people ?? []).map((p) => ({ value: p.id, label: label(p) }))}
        maxValues={MAX_PEOPLE}
        value={picked}
        onChange={setPicked}
        error={unchanged && "It is with them already. Pick someone else too."}
        disabled={people.isPending}
      />
      {found?.waits_for && <Text size="xs">The case has no {found.waits_for} yet, so people limited to it aren't listed.</Text>}
      {found?.moves_field ? (
        <Checkbox label="Also give them the later steps from this person field" description={picked.length > 1 ? "One person only" : undefined} disabled={picked.length > 1} checked={later && picked.length < 2} onChange={(e) => setLater(e.currentTarget.checked)} />
      ) : (
        found && (
          <Text size="xs" c="dimmed">
            Later steps stay with whoever the case names for them.
          </Text>
        )
      )}
      <Textarea label={found?.reason_required ? "Why" : "Why (optional)"} value={reason} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
      <Group justify="flex-end">
        {found?.has_group && (
          <Button variant="default" onClick={() => void send(true)} disabled={!reasoned} loading={busy}>
            Back to its group
          </Button>
        )}
        <Button onClick={() => void send(false)} disabled={picked.length === 0 || unchanged || !reasoned} loading={busy}>
          Give
        </Button>
      </Group>
    </>
  );
}
