import { Accordion, Anchor, Button, Group, Modal, MultiSelect, Select, Stack, Text, Textarea, Title } from "@mantine/core";
import { useIsFetching, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components, Problem } from "@zm/api-client";
import type { FieldSchema, FormSchema, ZmFormProps } from "@zm/forms";
import { DataTable, Notice, notifyError, notifyInfo, StatusPill, timeText } from "@zm/ui";
import { lazy, Suspense, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ComponentType, type RefObject } from "react";
import { Link, Navigate, useSearchParams } from "react-router";
import { fileApi, peopleLoader, picksLoader, SENDING_POLL, uniqueChecker, useBlocksApi } from "../../src/api";
import { CommentThread } from "../../src/CommentThread";
import { Failed, FieldValue, flowOf, GONE, HiddenValue, holderText, Loading, UNSEEN, WithCase, type CaseDetail } from "../../src/cases";
import type { BlockProps } from "../../src/registry";
import { TakenSteps } from "../../src/Taken";
import { senderOf } from "../../src/sender";
import type { Waiting } from "../../src/untilAnswered";
import type { DraftSaver } from "./draftSaver";
import type { StepFormProps } from "./StepForm";

// issue 248: each step dialog's form loads when it first opens, outside the initial bundle
const forms = () => import("../../src/onDemand");
const EscalateForm = lazy(() => forms().then((m) => ({ default: m.EscalateForm })));
const StepForm = lazy(() => forms().then((m) => ({ default: m.StepForm })));
const ReassignForm = lazy(() => forms().then((m) => ({ default: m.ReassignForm })));
const EscalationNote = lazy(() => forms().then((m) => ({ default: m.EscalationNote })));
const MoreTimeForm = lazy(() => forms().then((m) => ({ default: m.MoreTimeForm })));
const AnswerForm = lazy(() => forms().then((m) => ({ default: m.AnswerForm })));
const TimeLine = lazy(() => forms().then((m) => ({ default: m.TimeLine })));
const MissedApproval = lazy(() => forms().then((m) => ({ default: m.MissedApproval })));
const WaitsAfter = lazy(() => forms().then((m) => ({ default: m.WaitsAfter })));

type Decision = CaseDetail["history"][number];
type OpenStep = CaseDetail["open_steps"][number];

const named = (t: Pick<OpenStep, "name" | "item">) => (t.item ? `${t.name} · ${t.item}` : t.name);
const With = ({ step }: { step: OpenStep }) => (step.holder.state === "hidden" ? <HiddenValue /> : holderText(step.holder));
const Due = ({ step }: { step: OpenStep }) => (step.due_hidden ? <HiddenValue /> : step.due ? timeText(step.due) : "—");

type Step = { id: string; name: string; assignee?: string | null };

/** What a step dialog's form gets: `busy` while its request runs (the dialog can't close under it),
 * and `done` to close it and reload what shows the step. */
export interface StepDialogForm {
  task: Step;
  busy: boolean;
  setBusy: (busy: boolean) => void;
  done: () => Promise<unknown>;
  /** Saves what is typed in the open form when it is one of the steps `ids`; false: it couldn't (issue 478). */
  beforeMove?: BeforeMove;
}
type BeforeMove = (ids: string[]) => Promise<boolean>;

function StepDialog({ verb, name = verb, task, form: Form, beforeMove }: { verb: string; name?: string; task: Step; form: ComponentType<StepDialogForm>; beforeMove?: BeforeMove }) {
  const queries = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [busy, setBusy] = useState(false);
  const done = () => {
    setOpened(false);
    // "task" too: whoever took the step may have it open, still drawn as the old holder's
    return Promise.all(["task", "case", "tasks", "team", "attention"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
  };
  return (
    <>
      <Button variant="default" size="compact-sm" onClick={() => setOpened(true)} aria-label={`${name} ${task.name}`}>
        {verb}
      </Button>
      <Modal
        opened={opened}
        onClose={() => !busy && setOpened(false)} // never mid-request: its answer would land unseen
        closeOnEscape={!busy}
        closeOnClickOutside={!busy}
        title={`${name} ${task.name}`}
        closeButtonProps={{ "aria-label": "Close", disabled: busy }}
      >
        <Stack gap="sm">
          <Suspense fallback={<Loading />}>
            <Form task={task} busy={busy} setBusy={setBusy} done={done} beforeMove={beforeMove} />
          </Suspense>
        </Stack>
      </Modal>
    </>
  );
}

/** Offered to whoever the flow's policy lets move the step (`can_reassign`). */
export const Reassign = ({ task, beforeMove }: { task: Step; beforeMove?: BeforeMove }) => (
  <StepDialog verb="Give to" name="Give to someone:" task={task} form={ReassignForm} beforeMove={beforeMove} />
);

/** Issue 720: offered where the API says so (`more_time`); what sending it does, the dialog says. */
export const MoreTime = ({ task }: { task: Step }) => <StepDialog verb="More time" name="More time for" task={task} form={MoreTimeForm} />;
export const AnswerMoreTime = ({ task }: { task: Step }) => <StepDialog verb="Answer" name="Answer about more time for" task={task} form={AnswerForm} />;

type TaskDetail = components["schemas"]["TaskDetail"];

/** S3-34: take an unassigned step, give back one I hold, ask a colleague about it, and who has it
 * when it isn't me. The answers of a colleague asked arrive prefilled in the form. */
function TaskActions({ detail, beforeMove }: { detail: TaskDetail; beforeMove: () => Promise<boolean> }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [asking, setAsking] = useState(false);
  const [colleague, setColleague] = useState<string | null>(null);
  const [why, setWhy] = useState("");
  const [fields, setFields] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const id = detail.task.id;
  const props = detail.form.schema.properties as FormSchema["properties"];
  const names = (keys: string[]) => keys.map((k) => props[k]?.title ?? k).join(", ");
  const held = detail.editable && detail.task.assignee !== null;
  const delegation = detail.delegation ?? null;
  const asked = held && delegation !== null && delegation.resolved_at === null && delegation.kind !== "away"; // I am the colleague
  const colleagues = useQuery({
    queryKey: ["app", "task", id, "colleagues"],
    enabled: asking,
    queryFn: async () => {
      const { data, error } = await api.GET("/app/tasks/{task_id}/colleagues", { params: { path: { task_id: id } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't load your colleagues.");
      return data;
    },
  });
  const refresh = () =>
    Promise.all(["task", "case", "tasks"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
  async function run(call: () => Promise<{ error?: Problem; data?: unknown }>, done: string) {
    setBusy(true);
    try {
      // issue 478: what was typed goes with the step, so it is saved before the step changes hands
      if (!(await beforeMove())) return notifyError("Save your answers, or reload, first.");
      const { data, error } = await call();
      if (data === undefined) return notifyError(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't do that.");
      notifyInfo(done, detail.task.name);
      setAsking(false);
      setColleague(null);
      setWhy("");
      setFields([]);
      await refresh();
    } finally {
      setBusy(false);
    }
  }
  const path = { params: { path: { task_id: id } } };
  return (
    <Stack gap="xs">
      {!detail.editable && detail.task.assignee_name && <Text size="sm">With {detail.task.assignee_name}</Text>}
      {!detail.editable && detail.task.held && <Text size="sm">Someone has this step</Text>}
      {detail.read_only_reason && <Text size="sm">{detail.read_only_reason}</Text>}
      {asked && (
        <Text size="sm">
          You were asked to help{delegation.fields ? ` with ${names(delegation.fields)}` : ""}. Fill in what you can: your answers go back to the person who asked.
        </Text>
      )}
      {/* a question the step's release or reassign ended has no answers */}
      {delegation?.resolved_at && delegation.values && (
        <Text size="sm">
          {delegation.by_name} {delegation.filled.length ? `filled in ${delegation.filled.join(", ")}.` : "sent it back without an answer."}
          {delegation.missing.length > 0 && ` Still to fill in: ${delegation.missing.join(", ")}.`}
        </Text>
      )}
      <Group gap="xs">
        {detail.editable && detail.task.assignee === null && detail.task.kind !== "missing_approval" && (
          <Button size="compact-sm" variant="default" loading={busy} onClick={() => void run(() => api.POST("/app/tasks/{task_id}/claim", path), "Taken")}>
            Take
          </Button>
        )}
        {/* issue 692: also for a holder who may not do it any more, or nobody else could take it */}
        {((held && !asked) || detail.can_release) && (
          <Button size="compact-sm" variant="default" loading={busy} onClick={() => void run(() => api.POST("/app/tasks/{task_id}/unclaim", path), "Released")}>
            Release
          </Button>
        )}
        {held && !asked && (
          <Button size="compact-sm" variant="default" onClick={() => setAsking(true)}>
            Ask a colleague
          </Button>
        )}
      </Group>
      <Modal opened={asking} onClose={() => !busy && setAsking(false)} title={`Ask a colleague about ${detail.task.name}`} closeButtonProps={{ "aria-label": "Close" }}>
        <Stack gap="sm">
          {colleagues.isError ? (
            <Failed message={colleagues.error.message} onRetry={() => void colleagues.refetch()} />
          ) : (
            <>
              <Select
                label="Colleague"
                placeholder={colleagues.isPending ? "Loading…" : "Pick a person"}
                searchable
                data={(colleagues.data ?? []).map((p) => ({ value: p.id, label: `${p.name} · ${p.email}` }))}
                value={colleague}
                onChange={setColleague}
                disabled={colleagues.isPending}
              />
              <MultiSelect
                label="Which fields? (optional)"
                description="They can fill in any if you pick none."
                data={(detail.form.layout as ZmFormProps["layout"]).flatMap((s) => s.rows.flat().map((c) => c.field)).filter((k) => props[k] && props[k]["x-zm-type"] !== "computed").map((k) => ({ value: k, label: names([k]) }))}
                value={fields}
                onChange={setFields}
              />
              <Textarea label="What do you need? (optional)" value={why} onChange={(e) => setWhy(e.currentTarget.value)} autosize minRows={2} />
              <Group justify="flex-end">
                <Button
                  disabled={!colleague}
                  loading={busy}
                  onClick={() => colleague && void run(() => api.POST("/app/tasks/{task_id}/delegate", { ...path, body: { to: colleague, ...(why.trim() && { reason: why.trim() }), ...(fields.length > 0 && { fields }) } }), "Asked")}
                >
                  Ask
                </Button>
              </Group>
            </>
          )}
        </Stack>
      </Modal>
    </Stack>
  );
}

const WAITING: Record<Waiting | "sending", string> = {
  sending: "Your answers are on their way, keep this page open.",
  weak: "Weak connection. Still sending your answers, keep this page open.",
  offline: "You're offline. Your answers go when you're back, keep this page open.",
  busy: "The app is busy. Still sending your answers, keep this page open.",
};

/** `answer`: why, or no words where none are needed; null: go back. */
type Asking = { changed: NonNullable<Problem["changed"]>; answer: (replace: { why?: string } | null) => void };

/** Someone saved another value of a field since this form was opened (issue 477): theirs and the user's, to choose. */
function Changed({ changed, answer, fields }: Asking & { fields: Record<string, FieldSchema> }) {
  const value = (field: string, v: unknown) => <FieldValue flow={undefined} field={field} property={fields[field]} value={v} />;
  const [why, setWhy] = useState("");
  const needed = changed.some((c) => c.needs_reason); // issue 644: a rule goes by it
  return (
    <Modal opened onClose={() => answer(null)} title={needed ? "Someone else answered this too" : "Changed since you opened this step"}>
      <Stack gap="md">
        {changed.map((c) => (
          <Stack key={c.field} gap={4} role="group" aria-label={c.label}>
            <Text fw={600}>{c.label}</Text>
            <Text size="sm">
              Saved{c.by_name && ` by ${c.by_name}`}, {timeText(c.at)}: {value(c.field, c.saved)}
            </Text>
            <Text size="sm">Yours: {value(c.field, c.yours)}</Text>
          </Stack>
        ))}
        {needed && <Textarea label="Why is yours right?" description="A rule goes by this answer. The other person is told, and your admin sees both." required maxLength={1000} autosize value={why} onChange={(e) => setWhy(e.currentTarget.value)} />}
        <Group justify="flex-end">
          <Button variant="default" onClick={() => answer(null)}>
            Go back
          </Button>
          <Button disabled={needed && !why.trim()} onClick={() => answer(needed ? { why: why.trim() } : {})}>
            Replace with mine
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}

/** What was typed goes with the step (issue 478): true once the open form's answers are saved. */
const saved = async (saver: RefObject<DraftSaver | null>) => (await saver.current?.flush()) ?? true;

/** Said once the site's steps are read again: a kept copy may be from before a new step. Never while its answers are on their
 * way, which may be why it isn't there. */
function Gone({ id }: { id: string }) {
  const sender = senderOf(useBlocksApi());
  const busy = useSyncExternalStore(sender.subscribe, () => sender.get(id)?.busy);
  const reading = useIsFetching({ queryKey: ["app", "case"] }) > 0;
  useEffect(() => void (!busy && !reading && sender.forget(id)), [sender, id, busy, reading]);
  if (busy) return <OnTheirWay id={id} />;
  return reading ? <Loading /> : <Notice tone="warning" title={GONE} />;
}

/** Where the step's answers are, once that takes a while or the form that sent them is gone. */
function OnTheirWay({ id }: { id: string }) {
  const sender = senderOf(useBlocksApi());
  const step = useSyncExternalStore(sender.subscribe, () => sender.get(id));
  const said = step?.busy && (step.closed || step.waiting) ? WAITING[step.waiting ?? "sending"] : "";
  return (
    <Text size="sm" role="status" style={said ? undefined : UNSEEN}>
      {said}
    </Text>
  );
}
const requestPath = (id: string) => `/app/missing-details/${encodeURIComponent(id)}`;

/** One task's form, inline: submitting closes it and refreshes the case and the inboxes. */
function TaskForm({ id, caseLabel, saver }: { id: string; caseLabel: string; saver: RefObject<DraftSaver | null> }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const sender = senderOf(api);
  const step = useSyncExternalStore(sender.subscribe, () => sender.get(id));
  const [before, setBefore] = useState(step?.busy ?? false); // sent from this form as it was opened before
  if (before && !step?.busy) setBefore(false);
  const here = useRef(false);
  const asked = useRef<Asking["answer"]>(null);
  const lost = useRef(false); // the step is no longer theirs to submit
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
      asked.current?.(null); // nobody is left to choose
    };
  }, []);
  const loadPeople = useMemo(() => peopleLoader(api, { task_id: id }), [api, id]);
  const task = useQuery({
    queryKey: ["app", "task", id],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/tasks/{task_id}", { params: { path: { task_id: id } } }).catch(() => {
        throw new Error("Couldn't reach the server.");
      });
      if (data) return data;
      if (response.status !== 404) throw new Error("Couldn't load this task.");
      sender.forget(id);
      // the steps the site has now; with a form open its text can still be copied
      const had = queries.getQueryData<TaskDetail>(["app", "task", id]);
      if (!had || had.task.sending) void queries.invalidateQueries({ queryKey: ["app", "case"] });
      throw new Error(GONE);
    },
    // issue 747: on its way, it is gone from here once it was sent, or theirs again if that failed
    refetchInterval: (q) => (q.state.data?.task.sending ? SENDING_POLL : false),
  });
  const code = task.data?.case.code;
  const files = useMemo(() => fileApi(api, { task_id: id }, code), [api, id, code]);
  // the release's form key is the task's: Operaton's `zm:<task id>` without its prefix (S3-56)
  const formKey = (task.data?.task.form_key ?? "").replace(/^zm:/, "");
  const loadPicks = useMemo(() => picksLoader(api, formKey, id), [api, formKey, id]);
  const checkUnique = useMemo(() => uniqueChecker(api, { task_id: id }), [api, id]);
  const why = useRef<HTMLTextAreaElement>(null); // why a clash is accepted (issue 481)
  const [unsaid, setUnsaid] = useState(false);
  const [asking, setAsking] = useState<Asking | null>(null);
  const [taking, setTaking] = useState(false);
  const takeBack = async () => {
    setTaking(true);
    try {
      const { error } = await api.POST("/app/tasks/{task_id}/take-back", { params: { path: { task_id: id } } });
      if (error) notifyError(error.detail ?? "Couldn't open it again.");
      await Promise.all(["task", "tasks", "case"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } catch {
      notifyError("Couldn't reach the server.");
    } finally {
      setTaking(false);
    }
  };
  if (before) return <OnTheirWay id={id} />;
  if (task.isPending) return <Loading />;
  // one that only couldn't be read again stays open
  if (!task.data) return task.error?.message === GONE ? <Gone id={id} /> : <Failed message={task.error?.message ?? ""} onRetry={() => void task.refetch()} />;

  const t = task.data;
  const clashing = (t.clashes ?? []).some((c) => !c.accepted_at);
  const props = (t.form.schema as FormSchema).properties;
  const name = t.task.name;
  const submit: StepFormProps["onSubmit"] = async (over, values, extra) => {
    const approving = Object.entries(values).some(([k, v]) => props[k]?.["x-zm-type"] === "outcome" && v === "approve");
    const reason = why.current?.value.trim() ?? "";
    setUnsaid(clashing && approving && !reason);
    if (clashing && approving && !reason) {
      why.current?.focus();
      return false;
    }
    const said = await sender.press(id, async () => (await over.ready()) ?? deliver(over, values, extra, approving ? reason : ""));
    if (lost.current) sender.forget(id);
    // the form is gone, and with it where it would say why
    if (said !== undefined && !here.current && !sender.ended.aborted) notifyError(`${name} wasn't submitted. ${lost.current ? GONE : "Open it again: your answers are still there."}`);
    return said;
  };
  const deliver = async ({ seen: opened, watched, version, saver: own }: Parameters<StepFormProps["onSubmit"]>[0], values: Record<string, unknown>, extra: { reason?: string } | undefined, reason: string) => {
    let seen = opened;
    let replacing: string | undefined; // why it replaces someone else's answer (issue 644)
    const send = () =>
      sender.send(
        id,
        { values, seen, watched, ...(extra?.reason !== undefined && { reason: extra.reason }), ...(clashing && reason && { clash_reason: reason }), ...(replacing && { replace_reason: replacing }) },
        version,
      );
    let { sent, earlier } = await send();
    // issue 477: someone saved another value meanwhile; asked again when a newer one still comes in
    while (sent?.error?.changed) {
      const { changed } = sent.error;
      if (!here.current) return false;
      const replace = await new Promise<{ why?: string } | null>((answer) => {
        asked.current = answer;
        setAsking({ changed, answer });
      });
      asked.current = null;
      setAsking(null);
      if (!replace) return false;
      replacing = replace.why ?? replacing;
      seen = { ...seen, ...Object.fromEntries(changed.map((c) => [c.field, c.seen])) };
      ({ sent, earlier } = await send());
    }
    if (sender.ended.aborted) return false;
    if (!sent) return [{ path: "", message: "We couldn't send this for an hour. Your answers are still here: try again." }];
    const { data, error, response } = sent;
    if (!data) {
      if (response.status === 422 && error?.errors) {
        // a clash that came up after the step was opened: load it, with its reason to fill
        if (error.errors.some((e) => e.path === "/clash_reason")) void task.refetch();
        return error.errors;
      }
      if (error?.code === "draft_changed") {
        own.lost(); // the form says so, with Sync
        return false;
      }
      if (error?.code === "shown_changed") {
        void queries.refetchQueries({ queryKey: ["app", "task-now", id] }); // the form shows what changed, with Sync
        return [{ path: "", message: error.detail ?? "Something changed. Sync, then decide" }]; // the bar may be out of sight above a long form
      }
      lost.current = response.status === 404;
      if (here.current) notifyError(error?.detail ?? "Couldn't submit this task.");
      // issue 446: a 409 may say an earlier step's details are still being saved; the step then waits
      if (response.status === 409) await queries.invalidateQueries({ queryKey: ["app", "task", id] });
      return false;
    }
    // 202 (issue 446): the engine took the step, its details are still being saved
    if (earlier) notifyInfo("Submitted", "Your earlier answers had gone through. What you changed since wasn't sent.");
    else if (own.typedSince) notifyInfo("Submitted", `${name} is done with the answers you sent. What you changed since wasn't sent.`);
    else if (response.status === 202) notifyInfo(data.status === "pending" ? "Saved" : "Taken", data.message ?? "Its details are being saved.");
    else if (data.status === "resolved") notifyInfo("Sent", "Your answers went back to the person who asked.");
    else notifyInfo("Submitted", `${name} is done.`);
    if (data.status === "pending") queries.removeQueries({ queryKey: ["app", "task", id] }); // opened again, it shows no form first
    sender.done(id);
    await Promise.all([
      queries.invalidateQueries({ queryKey: ["app", "case"] }),
      queries.invalidateQueries({ queryKey: ["app", "tasks"] }),
    ]);
  };
  return (
    <Stack gap="sm">
      {asking && <Changed {...asking} fields={props} />}
      <TaskActions detail={t} beforeMove={() => saved(saver)} />
      {t.approval && <ChainProgress chain={t.approval.chain} />}
      {(t.clashes ?? []).length > 0 && (
        <Notice tone="warning" title="Another case has the same details">
          <Stack gap="xs">
            {(t.clashes ?? []).map((c) => (
              <Text key={c.message} size="sm">
                {c.message}.{c.accepted_reason && ` ${c.accepted_by ?? "An approver"} accepted it: ${c.accepted_reason}`}
              </Text>
            ))}
            {clashing && t.editable && (
              <Textarea
                ref={why}
                label="Why may both have it?"
                description="Needed to approve; not to send back or reject."
                error={unsaid ? "Say why, or send it back" : undefined}
                onChange={() => setUnsaid(false)}
                maxLength={1000}
                autosize
                minRows={2}
              />
            )}
          </Stack>
        </Notice>
      )}
      <OnTheirWay id={id} />
      {t.task.sending ? (
        // the message is read_only_reason too
        t.task.sending === "waiting" && (
          <Group>
            <Button size="compact-sm" variant="default" loading={taking} onClick={() => void takeBack()}>
              Edit
            </Button>
          </Group>
        )
      ) : t.saving ? (
        // issue 446: the message (read_only_reason, in TaskActions) instead of a form missing the earlier step's values
        <Group>
          <Button size="compact-sm" variant="default" onClick={() => void task.refetch()}>
            Check again
          </Button>
        </Group>
      ) : (
        <Suspense fallback={<Loading />}>
          <StepForm
            // the form reads its values once: start over when the step becomes theirs, and when taking it opens the answers
            // saved for it
            key={`${id}:${t.editable}:${t.draft?.visible === false}`}
            detail={t}
            gone={task.error?.message === GONE}
            saverRef={saver}
            caseLabel={caseLabel}
            onSubmit={submit}
            files={files}
            loadPeople={loadPeople}
            loadPicks={loadPicks}
            checkUnique={checkUnique}
          />
        </Suspense>
      )}
    </Stack>
  );
}

type Link = NonNullable<components["schemas"]["TaskDetail"]["approval"]>["chain"][number];
const STATUS: Record<Link["status"], { word: string; tone: "done" | "open" | "queued" | "closed" }> = {
  approved: { word: "approved", tone: "done" },
  pending: { word: "pending", tone: "queued" },
  sent_back: { word: "sent back", tone: "open" },
  rejected: { word: "rejected", tone: "closed" },
  skipped: { word: "not needed", tone: "queued" },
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
            {link.name} {STATUS[link.status].word}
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
 * inline (`?task=<id>` opens one directly), and the case's decision history. v2 (issue 463): `open_steps` says whose
 * other open steps are listed too, as lines to read: `all` (the default), `own_department` or `mine` (none). */
export function CaseTasks({ props, ui, page }: BlockProps) {
  const [params, setParams] = useSearchParams();
  const open = params.get("task");
  const saver = useRef<DraftSaver | null>(null); // the open form's saved answers (issue 478)
  const api = useBlocksApi();
  const sender = senderOf(api);
  const sending = (id: string) => sender.get(id)?.busy;
  // the step that is open closes once it is submitted, whichever form sent it; nobody is brought back to a page they left
  useEffect(
    () =>
      sender.onDone((id) => {
        if (id !== open) return;
        setParams(
          (p) => {
            p.delete("task");
            return p;
          },
          { replace: true },
        );
      }),
    [sender, open, setParams],
  );
  const flow = flowOf(ui, page.flow);
  const stageName = (key: string | null) => flow?.stages.find((s) => s.key === key)?.name ?? key;
  return (
    <WithCase ui={ui} page={page}>
      {(c, label) => {
        // a lead opening a teammate's task from the team inbox (`?task=`) reads it
        const listed = c.tasks.filter((t) => t.can_act || t.id === open);
        // not steps: a request for missing details has its own page (issue 718)
        const requests = listed.filter((t) => t.kind === "missing_details");
        if (requests.some((t) => t.can_act && t.id === open)) return <Navigate to={requestPath(open ?? "")} replace />;
        const shown = listed.filter((t) => t.kind !== "missing_details");
        const movable = c.tasks.filter((t) => t.can_reassign);
        const above = new Set([...shown, ...movable].map((t) => t.id));
        const openSteps = c.open_steps ?? []; // an API deployed before this app sends none
        const others = openSteps.filter(
          (s) => props.open_steps !== "mine" && (props.open_steps !== "own_department" || s.own_department) && !(s.task && above.has(s.task)),
        );
        return (
          <Stack gap="xl">
            <Stack gap="sm">
              <Title order={2} size="h4">
                Your tasks
              </Title>
              {open && !listed.some((t) => t.id === open) && <Gone id={open} />}
              {requests.map((t) => (
                <Group key={t.id} gap="sm">
                  <StatusPill tone="warning">Details are missing</StatusPill>
                  {t.can_act ? (
                    <Anchor component={Link} to={requestPath(t.id)}>
                      {t.name}
                    </Anchor>
                  ) : (
                    <Text>{t.name}</Text>
                  )}
                </Group>
              ))}
              {listed.length === 0 ? (
                <Text size="sm" c="dimmed">
                  Nothing for you to do on this {label.toLowerCase()}
                </Text>
              ) : shown.length > 0 && (
                <Accordion
                  variant="separated"
                  // no height animation: a panel's comments, form and people load after it opens, so
                  // the height measured on open is too short and the panel clips its own fields
                  // (overflow hidden) until a second animation catches up. A field focused or
                  // clicked meanwhile scrolls the clipped panel and then jumps back, and a picker's
                  // dropdown hides while its input is out of view.
                  transitionDuration={0}
                  value={open}
                  onChange={(id) => {
                    if (open && sending(open)) return notifyInfo("Still sending", "This step closes once your answers have arrived.");
                    setParams(
                      (p) => {
                        if (id) p.set("task", id);
                        else p.delete("task");
                        return p;
                      },
                      { replace: true },
                    );
                  }}
                >
                  {shown.map((t) => (
                    <Accordion.Item key={t.id} value={t.id}>
                      <Accordion.Control>
                        <Group gap="sm">
                          <Text>{named(t)}</Text>
                          {t.stage && <StatusPill tone="open">{stageName(t.stage)}</StatusPill>}
                          {t.kind === "missing_approval" && <StatusPill tone="warning">Approval missing</StatusPill>}
                          {t.sending && <StatusPill tone="warning">Sending…</StatusPill>}
                          {!t.can_act && <StatusPill tone="queued">View only</StatusPill>}
                        </Group>
                      </Accordion.Control>
                      <Accordion.Panel>
                        {open === t.id && (
                          <Stack gap="lg">
                            <Suspense fallback={null}>
                              {openSteps.find((s) => s.task === t.id)?.more_time && <TimeLine task={t.id} give={<MoreTime task={t} />} answer={<AnswerMoreTime task={t} />} />}
                              {t.name.startsWith("Escalation:") && <EscalationNote taskId={t.id} />}
                              {t.can_escalate && (
                                <Group justify="flex-end">
                                  <StepDialog verb="Escalate" task={t} form={EscalateForm} beforeMove={() => saved(saver)} />
                                </Group>
                              )}
                            </Suspense>
                            {/* above the form: its Submit stays the panel's last button */}
                            {t.kind !== "missing_approval" && <CommentThread code={c.code} taskId={t.id} title="Task comments" />}
                            {t.kind === "missing_approval" ? (
                              <Suspense fallback={<Loading />}>
                                <MissedApproval id={t.id}>
                                  <TaskForm id={t.id} caseLabel={label} saver={saver} />
                                </MissedApproval>
                              </Suspense>
                            ) : (
                              <>
                                <Suspense fallback={null}>{t.can_act && <WaitsAfter code={c.code} stage={t.stage} />}</Suspense>
                                <TaskForm id={t.id} caseLabel={label} saver={saver} />
                              </>
                            )}
                          </Stack>
                        )}
                      </Accordion.Panel>
                    </Accordion.Item>
                  ))}
                </Accordion>
              )}
              <TakenSteps code={c.code} />
            </Stack>
            {movable.length > 0 && (
              <Stack gap="sm">
                <Title order={2} size="h4">
                  Assigned steps you can reassign
                </Title>
                {movable.map((t) => {
                  const step = openSteps.find((s) => s.task === t.id);
                  return (
                    <Group key={t.id} gap="sm" justify="space-between">
                      <Group gap="sm">
                        <Text>{named(t)}</Text>
                        {t.stage && <StatusPill tone="open">{stageName(t.stage)}</StatusPill>}
                        {step && (
                          <Text size="sm" c="dimmed">
                            <With step={step} /> · Due <Due step={step} />
                          </Text>
                        )}
                      </Group>
                      <Group gap="sm">
                        {step?.more_time && <MoreTime task={t} />}
                        <Reassign task={t} beforeMove={async (ids) => !open || !ids.includes(open) || saved(saver)} />
                      </Group>
                    </Group>
                  );
                })}
              </Stack>
            )}
            {others.length > 0 && (
              <DataTable<OpenStep>
                caption="Other open steps"
                rows={others}
                rowKey={(s) => String(others.indexOf(s))} // a step the user can't open has no id
                columns={[
                  { key: "step", header: "Step", render: named },
                  { key: "department", header: "Department", render: (s) => s.holder.departments.map((d) => d.name).join(", ") || "—" },
                  { key: "with", header: "With", render: (s) => <With step={s} /> },
                  { key: "due", header: "Due", render: (s) => <Due step={s} /> },
                  // issue 720: whoever decides on its time, e.g. a client admin, may not have the step itself
                  ...(others.some((s) => s.more_time) ? [{ key: "time", header: "Action", render: (s: OpenStep) => s.more_time && <MoreTime task={{ id: s.more_time, name: named(s) }} /> }] : []),
                ]}
              />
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
                { key: "at", header: "When", render: (d) => timeText(d.at), sortValue: (d) => d.at },
              ]}
            />
          </Stack>
        );
      }}
    </WithCase>
  );
}
