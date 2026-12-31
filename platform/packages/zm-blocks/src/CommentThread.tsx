import { Anchor, Button, FileButton, Group, MultiSelect, Paper, Stack, Text, Textarea } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { putFile } from "@zm/forms";
import { notifyError, timeText } from "@zm/ui";
import { useEffect, useRef, useState } from "react";
import { fileApi, useBlocksApi } from "./api";

type Comment = components["schemas"]["CommentOut"];

/** Comments on a case (`taskId` absent) or on one of its tasks (S3-52): the thread, oldest first, and a box to
 * add one with people to mention and files to attach. Whoever can see the case sees every comment; each person
 * mentioned gets a notice (bell and email) that opens the case's thread at the comment: `focus` names it, and the
 * thread scrolls to it and marks it. */
export function CommentThread({ code, taskId, title = "Comments", focus }: { code: string; taskId?: string; title?: string; focus?: number }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const key = ["app", "case", code, "comments", taskId ?? null];
  const [body, setBody] = useState("");
  const [mentions, setMentions] = useState<string[]>([]);
  const [files, setFiles] = useState<{ id: string; name: string }[]>([]);
  const [uploading, setUploading] = useState(false);
  const focused = useRef<HTMLLIElement>(null);

  const thread = useQuery({
    queryKey: key,
    queryFn: async () => {
      const { data, error, response } = await api.GET("/app/cases/{code}/comments", { params: { path: { code }, query: { task: taskId } } });
      if (error?.code === "preview") return []; // a sample case has none
      if (!data) throw new Error(`comments answered ${response.status}`);
      return data;
    },
  });
  const people = useQuery({
    queryKey: ["app", "case", code, "comment-people"],
    queryFn: async () => {
      const { data, error, response } = await api.GET("/app/cases/{code}/comments/people", { params: { path: { code } } });
      if (error?.code === "preview") return [];
      if (!data) throw new Error(`people answered ${response.status}`);
      return data;
    },
  });

  const attach = async (file: File | null) => {
    if (!file) return;
    setUploading(true);
    try {
      const slot = fileApi(api, { case: code });
      const started = await slot.upload("comment", file);
      await putFile(started.upload_url, file, () => undefined);
      await slot.confirm(started.file_id);
      setFiles((f) => [...f, { id: started.file_id, name: file.name }]);
    } catch (e) {
      notifyError(e instanceof Error ? e.message : "Couldn't attach the file.");
    } finally {
      setUploading(false);
    }
  };

  const post = useMutation({
    mutationFn: async () => {
      const { data, error } = await api.POST("/app/cases/{code}/comments", {
        params: { path: { code } },
        body: { body: body.trim(), ...(taskId && { task_id: taskId }), mentions, file_ids: files.map((f) => f.id) },
      });
      if (!data) throw new Error(error?.errors?.[0]?.message ?? error?.detail ?? "Couldn't post the comment.");
      return data;
    },
    onSuccess: async () => {
      setBody("");
      setMentions([]);
      setFiles([]);
      await queries.invalidateQueries({ queryKey: ["app", "case", code, "comments"] });
    },
    onError: (e) => notifyError(e.message),
  });

  // the signed URL is made per click (`GET /app/files/{id}/download`), as the form's file slots do
  const download = async (id: string) => {
    const { data, error } = await api.GET("/app/files/{file_id}/download", { params: { path: { file_id: id }, query: { attachment: true } } });
    if (!data) {
      notifyError(error?.detail ?? "Couldn't open the file.");
      return;
    }
    window.open(data.url, "_blank", "noopener");
  };
  const found = focus !== undefined && (thread.data ?? []).some((c) => c.id === focus);
  useEffect(() => {
    if (found) focused.current?.scrollIntoView?.({ block: "center" }); // jsdom has no scrollIntoView
  }, [found, focus]);

  const label = (c: Comment) => `${c.author_name}, ${timeText(c.at)}${c.edited_at ? " (edited)" : ""}`;
  return (
    <Stack gap="sm" component="section" aria-label={title}>
      {(thread.data ?? []).length > 0 && (
        <Stack gap="xs" component="ul" m={0} p={0} style={{ listStyle: "none" }}>
          {(thread.data ?? []).map((c) => (
          <Paper
            component="li"
            key={c.id}
            withBorder
            p="sm"
            {...(c.id === focus && { ref: focused, "aria-current": true, bg: "var(--mantine-primary-color-light)" })}
          >
            <Text size="xs">
              {label(c)}
              {!taskId && c.task_def_key ? ` · on ${c.task_def_key}` : ""}
            </Text>
            <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
              {c.body}
            </Text>
            {c.mentions.length > 0 && (
              <Text size="xs">
                Mentions {c.mentions.map((m) => m.name).join(", ")}
              </Text>
            )}
            {c.files.length > 0 && (
              <Group gap="xs">
                {c.files.map((f) => (
                  <Anchor key={f.id} component="button" type="button" size="xs" onClick={() => void download(f.id)}>
                    Download {f.name}
                  </Anchor>
                ))}
              </Group>
            )}
          </Paper>
          ))}
        </Stack>
      )}
      {thread.isSuccess && thread.data.length === 0 && (
        <Text size="sm">
          No comments yet
        </Text>
      )}
      {thread.isError && (
        <Text size="sm" role="alert">
          Couldn't load the comments.
        </Text>
      )}
      <Textarea label="Add a comment" value={body} onChange={(e) => setBody(e.currentTarget.value)} maxLength={5000} autosize minRows={2} />
      <MultiSelect
        label="Mention people"
        data={(people.data ?? []).map((p) => ({ value: p.id, label: p.name }))}
        value={mentions}
        onChange={setMentions}
        searchable
        clearable
        nothingFoundMessage="Nobody by that name can see this case"
      />
      <Group gap="sm" justify="space-between">
        <Group gap="xs">
          <FileButton onChange={(f) => void attach(f)}>
            {(p) => (
              <Button {...p} variant="default" size="compact-sm" loading={uploading}>
                Attach a file
              </Button>
            )}
          </FileButton>
          {files.map((f) => (
            <Text key={f.id} size="xs">
              {f.name}
            </Text>
          ))}
        </Group>
        <Button onClick={() => post.mutate()} disabled={body.trim() === "" || uploading} loading={post.isPending}>
          Post comment
        </Button>
      </Group>
    </Stack>
  );
}
