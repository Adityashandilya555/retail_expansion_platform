import { Alert, Button, Group, Stack, Text } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { ZmForm, type FormSchema, type ZmFormProps } from "@zm/forms";
import { notifyError, timeText } from "@zm/ui";
import { useEffect, useState, type RefObject } from "react";
import { useBlocksApi } from "../../src/api";
import { CONFLICT, DraftSaver, SAVING, type SaveResult } from "./draftSaver";

type TaskDetail = components["schemas"]["TaskDetail"];
type Draft = NonNullable<TaskDetail["draft"]>;

/** Characters of a save the browser may finish after the page is gone: it allows 64 KiB in all, and one can take 3 bytes. */
const KEEPALIVE_MAX = 20_000;

export type StepFormProps = Pick<ZmFormProps, "caseLabel" | "caseData" | "files" | "loadPeople" | "loadPicks" | "checkUnique"> & {
  detail: TaskDetail;
  /** `seen`: what the case held as the form was opened. Resolves with the API's 422 errors; false when the step wasn't
   * submitted for another reason. */
  onSubmit: (seen: TaskDetail["seen"], ...args: Parameters<ZmFormProps["onSubmit"]>) => Promise<Exclude<Awaited<ReturnType<ZmFormProps["onSubmit"]>>, void> | false | undefined>;
  /** The open form's saver, for the actions that hand the step on. */
  saverRef: RefObject<DraftSaver | null>;
  onReload: () => Promise<void>;
};

/** A step's form with its saved answers (issue 478): saved as its holder types, on Save, and before the step moves; they
 * stay with the step whoever holds it next. */
export function StepForm({ detail: t, onSubmit, saverRef, onReload, files, ...form }: StepFormProps) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const id = t.task.id;
  const draft = t.draft ?? null;
  const holds = t.editable && t.task.assignee !== null;
  const waiting = draft !== null && !draft.visible; // saved answers taking the step opens: nothing to fill over them
  // I am the colleague asked to help; a cover for someone away does the whole step
  const asked = holds && t.delegation?.resolved_at === null && t.delegation.kind !== "away" ? t.delegation : null;
  const mine = Object.entries(draft?.fields ?? {}).flatMap(([k, f]) => (f.by === t.task.assignee ? [k] : []));
  const earlier = t.earlier; // issue 474
  const sent = earlier && `Earlier answers: ${earlier.by_name}, ${timeText(earlier.at)}`;
  const [state, setState] = useState("");
  // issue 477: the task may be fetched again under the open form, whose values stay as it was opened
  const [seen] = useState(t.seen);
  const [saver] = useState(() => {
    const send = async (values: Record<string, unknown>, version: number): Promise<SaveResult> => {
      const { data, error, response } = await api.PATCH("/app/tasks/{task_id}/draft", {
        params: { path: { task_id: id } },
        body: { values, version, seen },
        keepalive: JSON.stringify({ values, seen }).length < KEEPALIVE_MAX, // the last save, as the page closes
      });
      if (!data) {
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
        const shown = Object.fromEntries([...Object.entries(was.seen).filter((e) => !saved(e)), ...Object.entries(seen).filter(saved)]);
        return { ...was, prefill, draft: data, seen: shown };
      });
      return { version: data.version };
    };
    return new DraftSaver(draft?.version ?? 0, send, setState);
  });

  useEffect(() => saver.allow(holds), [saver, holds]);
  useEffect(() => {
    saverRef.current = saver;
    const hidden = () => document.visibilityState === "hidden" && void saver.flush(); // a closed tab or a locked phone
    document.addEventListener("visibilitychange", hidden);
    return () => {
      document.removeEventListener("visibilitychange", hidden);
      saverRef.current = null; // a form that takes its place sets its own after this
      void saver.flush();
    };
  }, [saver, saverRef]);

  const submit: ZmFormProps["onSubmit"] = async (values, extra) => {
    // a colleague's answer leaves out what is empty (issue 554): what they cleared is saved as cleared first
    if (asked && !(await saver.flush())) return;
    await saver.pause(true);
    // submitting would put these older answers over the ones saved elsewhere
    if (saver.conflicted) return [{ path: "", message: "These answers changed elsewhere. Reload them, then submit." }];
    const failed = () => void saver.pause(false); // still open: what they type next is saved again
    const errors = await onSubmit(seen, values, extra).catch((e: unknown) => {
      failed();
      throw e;
    });
    if (errors !== undefined) failed();
    return errors || undefined;
  };

  return (
    <Stack gap="sm">
      {state === CONFLICT ? (
        <Alert title="These answers changed elsewhere">
          <Text size="sm">Reload to see them. What you typed since your last save isn't kept.</Text>
          <Button onClick={() => void onReload()}>Reload</Button>
        </Alert>
      ) : (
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
          <ZmForm {...form} files={files} schema={earlier.form.schema as FormSchema} layout={earlier.form.layout as ZmFormProps["layout"]} values={earlier.values} readOnly onSubmit={async () => {}} />
        </details>
      ) : (
        earlier && <Text size="sm">{earlier.latest ? "Filled in with the case's latest values" : sent}</Text>
      )}
      {draft && <DraftFiles draft={draft} schema={t.form.schema as FormSchema} files={files} />}
      <ZmForm
        {...form}
        files={files}
        schema={t.form.schema as FormSchema}
        layout={t.form.layout as ZmFormProps["layout"]}
        readOnly={!t.editable || waiting}
        // a line items list seeded from the case's earlier one, to fill (S2-12), the answers of a step that came back
        // (issue 474), and those saved so far
        values={t.editable || draft?.visible || earlier ? t.prefill : undefined}
        given={t.given}
        onChange={(values, before) => saver.change(values, before)}
        onSubmit={submit}
        approval={t.approval ? { reasons: t.approval.reasons } : undefined}
        partial={asked ? { only: asked.fields, mine } : undefined}
        submitLabel={asked ? "Send your answer" : undefined}
      />
    </Stack>
  );
}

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
