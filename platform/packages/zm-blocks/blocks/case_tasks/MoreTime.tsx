import { Button, Checkbox, Group, SegmentedControl, Stack, Text, Textarea, TextInput } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { dateFormat, notifyError, notifyInfo, timeText } from "@zm/ui";
import { useEffect, useState, type ReactNode } from "react";
import { useBlocksApi } from "../../src/api";
import { Failed, Loading } from "../../src/cases";
import type { StepDialogForm } from "./Block";

type Time = components["schemas"]["MoreTimeOut"];
type Preview = components["schemas"]["MoreTimePreview"];
type Request = components["schemas"]["MoreTimeRequest"];

/** What a step's ending does. */
const ENDS: Record<NonNullable<Time["ending_does"]>, string> = {
  approve: "it is approved by itself",
  reject: "it is rejected by itself",
  send_back: "it is sent back by itself",
  outcome: "it is answered by itself",
  end_stage: "its stage ends",
  reject_case: "the case is rejected",
  close_case: "the case is closed",
};
const day = (at: string) => dateFormat({ day: "numeric", month: "short" }).format(new Date(at));
const days = (n: number) => `${n} day${n === 1 ? "" : "s"}`;
/** A whole level may decide: a few by name, and how many more. */
const or = (names: string[]) =>
  (names.length > 4 ? [...names.slice(0, 3), `${names.length - 3} others`] : names).join(" or ") || "whoever decides on it";

function useMoreTime(task: string) {
  const api = useBlocksApi();
  return useQuery({
    queryKey: ["app", "task", task, "more-time"],
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/more-time", { params: { path: { task_id: task } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't load this step's deadline.");
      return data;
    },
  });
}

const asked = (r: Request) => `${r.mine ? "You" : (r.by_name ?? "Someone")} asked for more time, until ${day(r.due)}: ${r.reason}`;

/** Until when its request is waited for, and what happens to the step if nobody gives more time. */
function Waits({ time }: { time: Time }) {
  const ends = ENDS[time.ending_does ?? "close_case"];
  return (
    <Text size="sm">
      {time.request?.answer_by && `Waits for an answer until ${timeText(time.request.answer_by)}. `}
      {time.ending && `Without more time, ${ends}${new Date(time.ending) > new Date() ? ` ${timeText(time.ending)}` : ""}.`}
    </Text>
  );
}

/** Issue 720: on an opened step, its agreed date and who gave it, and a request that waits. `give` and `answer` are the
 * buttons for whoever may. */
export function TimeLine({ task, give, answer }: { task: string; give: ReactNode; answer: ReactNode }) {
  const { data: time } = useMoreTime(task);
  if (!time) return null; // a line beside the step: without it, the step works as ever
  return (
    <Group justify="space-between" align="flex-start">
      <Stack gap={2}>
        {time.agreed && (
          <Text size="sm">
            Due {day(time.agreed.due)}, was {day(time.agreed.was)}. Agreed{time.agreed.by_name ? ` by ${time.agreed.by_name}` : ""}: {time.agreed.reason}
            {time.agreed.checking && " (checking that the step hasn't ended)"}
          </Text>
        )}
        {time.request && <Text size="sm">{asked(time.request)}</Text>}
        {time.request && <Waits time={time} />}
      </Stack>
      {time.request ? time.request.may_answer && answer : time.may && !time.why_not && give}
    </Group>
  );
}

interface When {
  by: "days" | "date";
  days: string;
  date: string;
  skip: boolean;
}
type WhenBody = components["schemas"]["MoreTimeWhen"];

const bodyOf = (w: When): WhenBody | null => {
  if (w.by === "date") return w.date ? { date: w.date, skip_days_off: w.skip } : null;
  const n = Number(w.days);
  return Number.isInteger(n) && n > 0 ? { days: n, skip_days_off: w.skip } : null;
};

/** The exact dates a choice makes, or why it can't be; read a moment after the last key. */
function usePreview(task: string, when: When, enabled = true) {
  const api = useBlocksApi();
  const [settled, setSettled] = useState(when);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(when), 250);
    return () => clearTimeout(timer);
  }, [when]);
  const body = bodyOf(settled);
  const found = useQuery({
    queryKey: ["app", "task", task, "more-time", "preview", body],
    enabled: enabled && body !== null,
    retry: false,
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/more-time/preview", { params: { path: { task_id: task }, query: body ?? {} } });
      if (!data) throw new Error(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't work out the date.");
      return data;
    },
  });
  // never the answer to what was typed before
  return settled === when ? { data: found.data, error: found.error?.message } : { data: undefined, error: undefined };
}

function WhenPicker({ value, set, error }: { value: When; set: (w: When) => void; error?: string }) {
  return (
    <>
      <SegmentedControl
        aria-label="How to pick the date"
        data={[
          { value: "days", label: "Days from today" },
          { value: "date", label: "A date" },
        ]}
        value={value.by}
        onChange={(by) => set({ ...value, by: by === "date" ? "date" : "days" })}
      />
      {value.by === "days" ? (
        <>
          <TextInput label="Days from today" type="number" min={1} max={730} value={value.days} onChange={(e) => set({ ...value, days: e.currentTarget.value })} error={error} />
          <Checkbox label="Don't count weekends and holidays" checked={value.skip} onChange={(e) => set({ ...value, skip: e.currentTarget.checked })} />
        </>
      ) : (
        <TextInput label="New due date" type="date" value={value.date} onChange={(e) => set({ ...value, date: e.currentTarget.value })} error={error} />
      )}
    </>
  );
}

/** What the choice does, in words, before anyone confirms. Its region is there from the start, so a screen reader says what comes into it. */
function Says({ preview }: { preview: Preview | undefined }) {
  return (
    <div role="status">{preview && <Dates preview={preview} />}</div>
  );
}

function Dates({ preview }: { preview: Preview }) {
  return (
    <Stack gap={2}>
      <Text size="sm">
        New due date: {timeText(preview.due)} ({days(preview.days)} more)
      </Text>
      {preview.ending && (
        <Text size="sm">
          If it isn't done by {timeText(preview.ending)}, {ENDS[preview.ending_does ?? "close_case"]}.
        </Text>
      )}
      {preview.handed_on && <Text size="sm">It was passed on already because it was late. More time doesn't take that back.</Text>}
      {preview.moves_with_hold && <Text size="sm">The case is on hold: the date moves on by the rest of the hold.</Text>}
    </Stack>
  );
}

/** Issue 720: give an open step a new due date, or ask whoever decides for it, with a reason. */
export function MoreTimeForm({ task, busy, setBusy, done }: StepDialogForm) {
  const time = useMoreTime(task.id);
  if (time.isError) return <Failed message={time.error.message} onRetry={() => void time.refetch()} />;
  if (time.isPending) return <Loading />;
  if (time.data.why_not) return <Text size="sm">{time.data.why_not}.</Text>;
  // who decides may come here from the case page: they can't open the step itself
  if (time.data.request?.may_answer) return <Answer request={time.data.request} time={time.data} task={task} busy={busy} setBusy={setBusy} done={done} />;
  if (time.data.request)
    return (
      <>
        <Text size="sm">{asked(time.data.request)}. That is answered first.</Text>
        <Waits time={time.data} />
      </>
    );
  if (!time.data.may) return <Text size="sm">You can't ask for more time on this step.</Text>;
  return <Give task={task} time={time.data} busy={busy} setBusy={setBusy} done={done} />;
}

function Give({ task, time, busy, setBusy, done }: StepDialogForm & { time: Time }) {
  const api = useBlocksApi();
  const [when, setWhen] = useState<When>({ by: "days", days: "", date: "", skip: time.skip_days_off });
  const [reason, setReason] = useState("");
  const { data: preview, error } = usePreview(task.id, when);
  const send = async () => {
    const body = bodyOf(when);
    if (!body) return;
    setBusy(true);
    try {
      const { data, error } = await api.POST("/app/tasks/{task_id}/more-time", { params: { path: { task_id: task.id } }, body: { ...body, reason: reason.trim() } });
      if (!data) return notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't give more time.");
      if (data.state === "too_late") notifyError(`Too late: ${task.name} has ended already.`);
      else if (data.state === "asked") notifyInfo("Asked", `${or(data.deciders ?? [])} will answer. The step is due as before until then.`);
      else if (data.state === "agreed") notifyInfo("Saved", `${task.name} was about to end. Checking that it hasn't.`);
      else notifyInfo("More time given", `${task.name} is due ${day(data.due)} now.`);
      await done();
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      {time.due && <Text size="sm">Due {timeText(time.due)} now.</Text>}
      {time.left !== null && time.left > 0 && <Text size="sm">You can give {days(time.left)} more yourself. For more than that it is asked higher up.</Text>}
      <WhenPicker value={when} set={setWhen} error={error} />
      <Says preview={preview} />
      {preview && !preview.gives && <Text size="sm">{or(preview.deciders)} will be asked to decide.</Text>}
      <Textarea label="Why" required value={reason} maxLength={500} onChange={(e) => setReason(e.currentTarget.value)} autosize minRows={2} />
      <Group justify="flex-end">
        <Button onClick={() => void send()} disabled={!preview || !reason.trim()} loading={busy}>
          {preview?.gives === false ? "Ask for more time" : "Give more time"}
        </Button>
      </Group>
    </>
  );
}

/** Issue 720: yes, another date, or no with a reason, to the request that waits. */
export function AnswerForm({ task, busy, setBusy, done }: StepDialogForm) {
  const time = useMoreTime(task.id);
  if (time.isError) return <Failed message={time.error.message} onRetry={() => void time.refetch()} />;
  if (time.isPending) return <Loading />;
  if (!time.data.request?.may_answer) return <Text size="sm">Nothing waits for your answer any more.</Text>;
  return <Answer request={time.data.request} time={time.data} task={task} busy={busy} setBusy={setBusy} done={done} />;
}

function Answer({ request, time, task, busy, setBusy, done }: StepDialogForm & { request: Request; time: Time }) {
  const api = useBlocksApi();
  const [say, setSay] = useState<"yes" | "other" | "no">("yes");
  const [when, setWhen] = useState<When>({ by: "days", days: "", date: "", skip: time.skip_days_off });
  const [note, setNote] = useState("");
  const { data: preview, error } = usePreview(task.id, when, say === "other");
  const send = async () => {
    setBusy(true);
    try {
      const { data, error } = await api.POST("/app/more-time/{request}/answer", {
        params: { path: { request: request.id } },
        body: { yes: say !== "no", ...(say === "other" && { when: bodyOf(when) }), ...(note.trim() && { note: note.trim() }) },
      });
      if (!data) return notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't send your answer.");
      if (data.state === "too_late") notifyError(`Too late: ${task.name} has ended already.`);
      else notifyInfo("Answered", data.state === "refused" ? `${task.name} is due as before.` : `${task.name} is due ${day(data.due)} now.`);
      await done();
    } finally {
      setBusy(false);
    }
  };
  const ready = say === "yes" || (say === "other" ? preview?.gives === true : note.trim() !== "");
  return (
    <>
      <Text size="sm">{asked(request)}</Text>
      {time.due && <Text size="sm">Due {timeText(time.due)} now.</Text>}
      <Waits time={time} />
      <SegmentedControl
        aria-label="Your answer"
        data={[
          { value: "yes", label: "Yes" },
          { value: "other", label: "Another date" },
          { value: "no", label: "No" },
        ]}
        value={say}
        onChange={(v) => setSay(v === "other" || v === "no" ? v : "yes")}
      />
      {say === "other" && <WhenPicker value={when} set={setWhen} error={error} />}
      {say === "other" && <Says preview={preview} />}
      {say === "other" && preview?.gives === false && <Text size="sm">That is more than you can give. Pick an earlier date.</Text>}
      <Textarea label={say === "no" ? "Why not" : "Note (optional)"} required={say === "no"} value={note} maxLength={500} onChange={(e) => setNote(e.currentTarget.value)} autosize minRows={2} />
      <Group justify="flex-end">
        <Button onClick={() => void send()} disabled={!ready} loading={busy}>
          Send answer
        </Button>
      </Group>
    </>
  );
}
