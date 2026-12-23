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

export type StepFormProps = Pick<ZmFormProps, "caseLabel" | "caseData" | "files" | "loadPeople" | "loadPicks"> & {
  detail: TaskDetail;
  /** Resolves with the API's 422 errors; false when the step wasn't submitted for another reason. */
  onSubmit: (...args: Parameters<ZmFormProps["onSubmit"]>) => Promise<Exclude<Awaited<ReturnType<ZmFormProps["onSubmit"]>>, void> | false | undefined>;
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
  const [state, setState] = useState("");
  const [saver] = useState(() => {
    const send = async (values: Record<string, unknown>, version: number): Promise<SaveResult> => {
      const { data, error, response } = await api.PATCH("/app/tasks/{task_id}/draft", { params: { path: { task_id: id } }, body: { values, version } });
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
        return { ...was, prefill, draft: data };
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
      if (saverRef.current === saver) saverRef.current = null;
      void saver.flush();
    };
  }, [saver, saverRef]);

  const submit: ZmFormProps["onSubmit"] = async (values, extra) => {
    await saver.pause(true);
    let done: Awaited<ReturnType<typeof onSubmit>> = false;
    try {
      done = await onSubmit(values, extra);
    } finally {
      if (done !== undefined) void saver.pause(false); // still open: what they type next is saved again
    }
    return done || undefined;
  };

  return (
    <Stack gap="sm">
      {state === CONFLICT ? (
        <Alert color="yellow" title="These answers changed elsewhere">
          <Text size="sm">Reload to see what was saved. What you typed since your last save isn't kept.</Text>
          <Button mt="xs" size="compact-sm" variant="default" onClick={() => void onReload()}>
            Reload
          </Button>
        </Alert>
      ) : (
        <Group gap="sm">
          {holds && (
            <Button size="compact-sm" variant="default" disabled={!state} loading={state === SAVING} onClick={() => void saver.flush()}>
              Save
            </Button>
          )}
          <Text size="sm" c="dimmed" role="status">
            {state || saidOf(draft, t.editable, holds)}
          </Text>
        </Group>
      )}
      {draft && <DraftFiles draft={draft} schema={t.form.schema as FormSchema} files={files} />}
      <ZmForm
        {...form}
        files={files}
        schema={t.form.schema as FormSchema}
        layout={t.form.layout as ZmFormProps["layout"]}
        readOnly={!t.editable || waiting}
        // a line items list seeded from the case's earlier one, to fill (S2-12), and the answers saved so far
        values={t.editable || draft?.visible ? t.prefill : undefined}
        onChange={(values, before) => saver.change(values, before)}
        onSubmit={submit}
        approval={t.approval ? { reasons: t.approval.reasons } : undefined}
      />
    </Stack>
  );
}

function saidOf(draft: Draft | null, editable: boolean, holds: boolean): string {
  if (draft && !draft.visible) return "Answers are saved for this step. Take it to open them.";
  const last = draft?.saved_at ? `${draft.saved_by_name ?? "someone"}, ${timeText(draft.saved_at)}` : null;
  if (!editable) return last ? `Saved, not submitted yet: ${last}` : "";
  if (last) return `Last saved by ${last}`;
  return holds ? "Your answers are saved as you go." : "Take this step to save your answers as you go.";
}

/** The draft's uploads, which nobody has submitted yet, so the case's versions don't list them. */
function DraftFiles({ draft, schema, files }: { draft: Draft; schema: FormSchema; files: ZmFormProps["files"] }) {
  if (draft.files.length === 0 || !files) return null;
  const open = (fileId: string) =>
    files.url(fileId, true).then(
      (url) => window.location.assign(url), // Storage answers with an attachment, so the page stays
      (e: Error) => notifyError(e.message),
    );
  return (
    <Stack gap={4} role="list" aria-label="Files saved with these answers">
      {draft.files.map((f) => (
        <Group role="listitem" key={f.id} gap="xs">
          <Text size="sm">
            {schema.properties[f.field]?.title ?? f.field}: {f.name} · {f.uploaded_by_name}
          </Text>
          <Button variant="subtle" size="compact-xs" aria-label={`Download ${f.name}`} onClick={() => void open(f.id)}>
            Download
          </Button>
        </Group>
      ))}
    </Stack>
  );
}
