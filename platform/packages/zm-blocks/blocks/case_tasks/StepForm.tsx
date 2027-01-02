import { Alert, Button, Group, Stack, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { ZmForm, type FormHandle, type FormSchema, type ZmFormProps } from "@zm/forms";
import { Notice, notifyError, timeText } from "@zm/ui";
import { useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { useBlocksApi } from "../../src/api";
import { GONE } from "../../src/cases";
import { senderOf } from "../../src/sender";
import { ANSWER_MS, unclear } from "../../src/untilAnswered";
import { CONFLICT, DraftSaver, SAVING, type SaveResult } from "./draftSaver";
import { asked as unwrapped, changedOn, merged, SyncBar, type Choice, type News } from "./Sync";

/** How often an open form asks whether what it shows is still so. */
export const LOOK_MS = 30_000;

type TaskDetail = components["schemas"]["TaskDetail"];
type Draft = NonNullable<TaskDetail["draft"]>;

/** Characters of a save the browser may finish after the page is gone: it allows 64 KiB in all, and one can take 3 bytes. */
const KEEPALIVE_MAX = 20_000;

export type StepFormProps = Pick<ZmFormProps, "caseLabel" | "files" | "loadPeople" | "loadPicks" | "checkUnique"> & {
  detail: TaskDetail;
  /** Reading the step again found it isn't theirs any more. */
  gone: boolean;
  /** `seen`: what the case held as the form was opened; `watched`: the rows of what the page shows, none from an API that tells none; `saver`: this form's;
   * `ready`: what stops it before it is sent; `version`: of the saved answers, once all of them are saved.
   * Resolves with the API's 422 errors; false when the step wasn't submitted for another reason. */
  onSubmit: (over: { ready: () => Promise<{ path: string; message: string }[] | undefined>; version: () => Promise<number>; seen: TaskDetail["seen"]; watched?: Record<string, number | null>; saver: DraftSaver }, ...args: Parameters<ZmFormProps["onSubmit"]>) => Promise<Exclude<Awaited<ReturnType<ZmFormProps["onSubmit"]>>, void> | false | undefined>;
  /** The open form's saver, for the actions that hand the step on. */
  saverRef: RefObject<DraftSaver | null>;
};

/** A step's form with its saved answers (issue 478): saved as its holder types, on Save, and before the step moves; they
 * stay with the step whoever holds it next. */
export function StepForm({ detail: t, gone, onSubmit, saverRef, files, ...form }: StepFormProps) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const id = t.task.id;
  const sender = senderOf(api);
  const props = (t.form.schema as FormSchema).properties;
  const [closed] = useState(() => (t.editable && sender.get(id)?.closed) || null); // this form as it was closed, with answers that are nowhere else
  const [every] = useState(() => LOOK_MS * (0.85 + Math.random() * 0.3)); // open pages don't all ask at once
  const draft = t.draft ?? null;
  const holds = t.editable && t.task.assignee !== null;
  const waiting = draft !== null && !draft.visible; // saved answers taking the step opens: nothing to fill over them
  // I am the colleague asked to help; a cover for someone away does the whole step
  const asked = holds && t.delegation?.resolved_at === null && t.delegation.kind !== "away" ? t.delegation : null;
  const mine = Object.entries(draft?.fields ?? {}).flatMap(([k, f]) => (f.by === t.task.assignee ? [k] : []));
  const earlier = t.earlier; // issue 474
  const sent = earlier && `Earlier answers: ${earlier.by_name}, ${timeText(earlier.at)}`;
  const [state, setState] = useState(closed?.saver.state ?? "");
  // issue 477: the task may be fetched again under the open form, whose values stay as it was opened, or last synced
  const [page, setPage] = useState(closed?.page ?? t);
  const answers = useRef<FormHandle>(null);
  const [news, setNews] = useState<News[]>([]);
  const [choices, setChoices] = useState<Choice[]>(closed?.choices ?? []);
  const [syncing, setSyncing] = useState(false);
  // apart from the task's own query, which draws the form: this one only tells what changed, so it never takes the form away
  const now = useQuery({
    queryKey: ["app", "task-now", id],
    queryFn: async () => {
      const { data, response } = await api.GET("/app/tasks/{task_id}", { params: { path: { task_id: id } } });
      if (!data) throw new Error(response.status === 404 ? GONE : `GET /app/tasks/${id} answered ${response.status}`);
      return data;
    },
    enabled: t.editable,
    initialData: t,
    staleTime: LOOK_MS,
    gcTime: 0,
    refetchInterval: (q) => (q.state.error?.message === GONE ? false : every),
  });
  // which fields are locked goes with the values on the page, so it changes as they do: with Sync
  const schema = useMemo(() => lockedAs(t.form.schema as FormSchema, page.form.schema as FormSchema), [t.form.schema, page.form.schema]);
  const newer = t.editable ? ([t, now.data].map((d) => changedOn(page, d, props)).find((c) => c.length > 0) ?? []) : [];
  const [saver] = useState(() => {
    if (closed) return closed.saver;
    const send = async (values: Record<string, unknown>, version: number, over: TaskDetail["seen"]): Promise<SaveResult> => {
      const abort = new AbortController();
      const timer = setTimeout(() => abort.abort(), ANSWER_MS / 2);
      const { data, error, response } = await api.PATCH("/app/tasks/{task_id}/draft", {
        params: { path: { task_id: id } },
        body: { values, version, seen: over },
        keepalive: JSON.stringify({ values, seen: over }).length < KEEPALIVE_MAX, // the last save, as the page closes
        signal: abort.signal,
      }).finally(() => clearTimeout(timer));
      if (!data) {
        if (unclear({ error, response })) throw new Error(`the save was answered ${response.status}`); // it may have landed: as without a reply
        if (error?.code === "draft_changed") return { conflict: true };
        // it may be someone else's step by now: draw it as it is
        if (response.status === 409) void queries.invalidateQueries({ queryKey: ["app", "task", id] });
        return { message: error?.errors?.[0]?.message ?? error?.detail ?? "Try again." };
      }
      // the form reads its values when it opens: opened again from the cache, it must have these
      queries.setQueryData<TaskDetail>(["app", "task", id], (was) => {
        if (!was) return was;
        const prefill = Object.fromEntries(Object.entries({ ...was.prefill, ...values }).filter(([, v]) => v !== null));
        // issue 477: a fetch since may have brought a newer `seen`, which these answers weren't given over; `*` is one for
        // all the fields this user can't see
        const saved = ([k]: [string, number]) => k === "*" || k in values;
        const shown = Object.fromEntries([...Object.entries(was.seen).filter((e) => !saved(e)), ...Object.entries(over).filter(saved)]);
        return { ...was, prefill, draft: data, seen: shown };
      });
      return { version: data.version };
    };
    return new DraftSaver(draft?.version ?? 0, send, setState, t.seen, sender.ended);
  });

  useEffect(() => saver.allow(holds), [saver, holds]);
  const left = useRef({ page, saver, choices });
  useEffect(() => {
    left.current = { page, saver, choices };
  }, [page, saver, choices]);
  /** The saver knows them at once: who waits for a save goes by them before the page is drawn again. */
  const open = (list: Choice[]) => {
    saver.choose(list);
    setChoices(list);
  };
  useEffect(() => {
    saverRef.current = saver;
    saver.tellTo(setState);
    sender.reopened(id);
    const hidden = () => document.visibilityState === "hidden" && void saver.flush(); // a closed tab or a locked phone
    const ask = (e: BeforeUnloadEvent) => void (saver.unsaved && e.preventDefault());
    document.addEventListener("visibilitychange", hidden);
    window.addEventListener("beforeunload", ask);
    return () => {
      window.removeEventListener("beforeunload", ask);
      document.removeEventListener("visibilitychange", hidden);
      saverRef.current = null; // a form that takes its place sets its own after this
      sender.close(id, left.current); // what isn't saved yet is saved
    };
  }, [saver, saverRef, sender, id]);

  /** Before it is sent: why it can't be. */
  const ready = async () => {
    if (syncing) return [{ path: "", message: "The new values are still on their way. Look at them, then submit." }];
    await saver.pause(true);
    // a colleague's answer leaves out what is empty (issue 554): what they cleared is saved as cleared first
    if (asked) await saver.settle(true).catch(() => {}); // without a reply it goes with the answer, which is sent until it has one
    // submitting would put these older answers over the ones saved elsewhere
    if (saver.conflicted) return [{ path: "", message: "These answers changed elsewhere. Sync, then submit." }];
    if (asked && saver.stuck) return [{ path: "", message: saver.state }];
    return choices.length > 0 ? choices.map((c) => ({ path: `/${c.field}`, message: "Choose which value to keep" })) : undefined;
  };
  const submit: ZmFormProps["onSubmit"] = async (values, extra) => {
    const failed = () => void saver.pause(false); // still open: what they type next is saved again
    const version = async () => {
      await saver.settle(asked !== null);
      return saver.version;
    };
    const errors = await onSubmit({ ready, version, saver, seen: saver.over, watched: page.watched && Object.fromEntries(Object.entries(page.watched).map(([k, w]) => [k, w?.id ?? null] as const)) }, values, extra).catch((e: unknown) => {
      failed();
      throw e;
    });
    if (errors !== undefined) failed();
    return errors || undefined;
  };

  /** The page takes the values saved since it was opened. Of the form's own fields one the person changed too stays as they
   * typed it until they choose; nothing else they typed is touched. */
  const sync = async () => {
    if (sender.get(id)?.busy) return; // its own saves don't wait for this
    setSyncing(true);
    await saver.apart(take).finally(() => setSyncing(false));
  };
  const take = async () => {
    const { data, isSuccess } = await now.refetch(); // `data` of a failed one is the read before
    const form = answers.current;
    if (!isSuccess || !form) return notifyError("Couldn't get the new values. Try again.");
    if (form.uploading()) return notifyError("A file is still uploading. Sync once it is there."); // it would go over what this brings
    const typed = form.values();
    const found = merged({ page, now: data, props, typed, base: saver.base(typed), version: saver.version, open: left.current.choices });
    saver.rebase(data.draft?.visible ? data.draft.version : saver.version, found.saved, typed, found.seen);
    form.set(found.take);
    setNews((was) => [...was.filter((w) => !found.news.some((n) => n.field === w.field)), ...found.news]);
    open(found.choices);
    setPage(data);
    if (data.task.kind === "missing_approval") void queries.invalidateQueries({ queryKey: ["app", "missing-approval"] }); // its entries, above the form
  };
  const choose = (c: Choice, theirs: boolean) => {
    // over the value they saw: keeping mine is a change to save, taking theirs isn't one when the step's answers have it
    const typed = answers.current?.values() ?? {};
    saver.rebase(saver.version, c.saved ? { [c.field]: unwrapped(props[c.field], c.theirs) } : {}, typed, c.seen === undefined ? {} : { [c.field]: c.seen });
    if (theirs) answers.current?.set({ [c.field]: unwrapped(props[c.field], c.theirs) ?? "" });
    open(left.current.choices.filter((x) => x.field !== c.field));
  };
  // with each field's type and unit, so a value reads as its type does (a currency with ₹, issue 338; 1,200 sq ft, issue 339)
  const caseData = Object.fromEntries(Object.keys({ ...page.show_labels, ...page.show }).map((key) => [key, { label: page.show_labels[key] ?? key, value: page.show[key], type: page.show_types[key], unit: page.show_units[key] }]));

  // while it is being sent, that is likely this very submit, whose reply is on its way
  const ended = !sender.get(id)?.busy && (gone || now.error?.message === GONE);

  return (
    <Stack gap="sm">
      {ended && <Notice tone="warning" title={GONE} />}
      <SyncBar changed={newer} conflict={state === CONFLICT} news={news} choices={choices} busy={syncing || !!sender.get(id)?.busy} onSync={() => void sync()} onChoose={choose} />
      {state !== CONFLICT && (
        <Group gap="sm">
          {holds && (
            <Button size="compact-sm" variant="default" disabled={!state} loading={state === SAVING} onClick={() => void saver.flush()}>
              Save
            </Button>
          )}
          <Text size="sm" c="dimmed" role="status">
            {state || saidOf(draft, t.editable && t.task.kind !== "missing_approval", holds)}
          </Text>
        </Group>
      )}
      {t.returned && (
        <Alert title={`Sent back by ${t.returned.by_name}, ${timeText(t.returned.at)}`}>{t.returned.comment}</Alert>
      )}
      {earlier?.form ? (
        <details>
          <summary>{sent}</summary>
          <ZmForm {...form} caseData={caseData} files={files} schema={earlier.form.schema as FormSchema} layout={earlier.form.layout as ZmFormProps["layout"]} values={earlier.values} readOnly onSubmit={async () => {}} />
        </details>
      ) : (
        earlier && <Text size="sm">{earlier.latest ? "Filled in with the case's latest values" : sent}</Text>
      )}
      {draft && <DraftFiles draft={draft} schema={t.form.schema as FormSchema} files={files} />}
      <ZmForm
        {...form}
        caseData={caseData}
        handle={answers}
        files={files}
        schema={schema}
        layout={t.form.layout as ZmFormProps["layout"]}
        readOnly={!t.editable || waiting}
        // a line items list seeded from the case's earlier one, to fill (S2-12), the answers of a step that came back
        // (issue 474), and those saved so far
        values={t.editable || draft?.visible || earlier ? (closed ? (closed.saver.typed ?? closed.page.prefill) : page.prefill) : undefined}
        given={page.given}
        onChange={(values, before) => saver.change(values, before)}
        onSubmit={submit}
        approval={t.approval ? { reasons: t.approval.reasons } : undefined}
        partial={asked ? { only: asked.fields, mine } : undefined}
        submitLabel={asked ? "Send your answer" : undefined}
      />
    </Stack>
  );
}

const lockedAs = (schema: FormSchema, shown: FormSchema): FormSchema => ({
  ...schema,
  properties: Object.fromEntries(Object.entries(schema.properties).map(([k, p]) => [k, { ...p, readOnly: (shown.properties[k] ?? p).readOnly }])),
});

function saidOf(draft: Draft | null, editable: boolean, holds: boolean): string {
  if (draft && !draft.visible) return "Take this step to open its saved answers";
  if (draft?.saved_at) return `Last saved${draft.saved_by_name ? ` by ${draft.saved_by_name},` : ""} ${timeText(draft.saved_at)}`;
  return holds ? "Saved as you go" : editable ? "Take this step to save as you go" : "";
}

/** The draft's uploads, which nobody has submitted yet, so the case's versions don't list them. */
function DraftFiles({ draft, schema, files }: { draft: Draft; schema: FormSchema; files: ZmFormProps["files"] }) {
  if (draft.files.length === 0 || !files) return null;
  // Storage answers with an attachment, so the page stays
  const open = (fileId: string) => files.url(fileId, true).then((url) => location.assign(url), (e: Error) => notifyError(e.message));
  return (
    <Group gap="xs">
      {draft.files.map((f) => (
        <Button key={f.id} variant="subtle" size="compact-xs" onClick={() => void open(f.id)}>
          Download {f.name} ({[schema.properties[f.field]?.title ?? f.field, f.uploaded_by_name].filter(Boolean).join(", ")})
        </Button>
      ))}
    </Group>
  );
}
