import { Button, CloseButton, FileButton, Group, Input, Paper, Progress, Stack, Text, VisuallyHidden } from "@mantine/core";
import { timeText } from "@zm/ui";
import { useEffect, useId, useRef, useState, type DragEvent, type ReactNode } from "react";

/** A `document` field's value: what `POST /app/files/{id}/confirm` answers (#51). */
export type DocumentValue = { key: string; sha256: string; name: string };
/** The slot's rule, `x-zm-document` in the compiled schema. */
export type DocumentRule = { accept: string[]; max_mb: number; keep_versions?: boolean; min_files?: number; max_files?: number };
/** One confirmed version, as `GET /app/cases/{code}/files` lists it. */
export type FileVersion = {
  id: string;
  field: string;
  version: number;
  name: string;
  size_bytes: number;
  content_type: string | null;
  uploaded_by: string;
  uploaded_by_name: string | null;
  uploaded_at: string;
  /** Whether the field's value on the case holds it now (issue 733). */
  current: boolean;
};

/** What a file call rejects with: the API's status, its message and its problem `code` (S3-11), e.g. `preview` or
 * `storage_not_configured`, which tell apart answers the status alone can't. */
export class FileApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  constructor(status: number, message: string, code: string | null = null) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

/** How a form's document slots reach the API; the shell binds it to a task or a start form. Each call rejects with a FileApiError. */
export type FileApi = {
  /** `POST /app/files/upload`: a pending upload and the signed URL to PUT the file to. */
  upload: (field: string, file: File) => Promise<{ file_id: string; upload_url: string }>;
  /** `POST /app/files/{id}/confirm`: the field's value, once the API has checked the stored file. */
  confirm: (fileId: string) => Promise<DocumentValue>;
  /** `GET /app/cases/{code}/files?field=`: the slot's versions, newest first; absent before the case exists. */
  versions?: (field: string) => Promise<FileVersion[]>;
  /** `GET /app/files/{id}/download`: a URL that works for 60 seconds, as a download or to show inline. */
  url: (fileId: string, attachment: boolean) => Promise<string>;
};

export type FileSlotProps = {
  name: string;
  label: string;
  rule: DocumentRule;
  value: unknown;
  /** A slot for several files (issue 733): how many it has. It takes many at once, and `onChange` gets each one. */
  held?: number;
  /** A confirmed upload, or null when the user removes an optional field's file. */
  onChange: (value: DocumentValue | null) => void;
  error?: ReactNode;
  withAsterisk?: boolean;
  readOnly?: boolean;
  files?: FileApi;
  /** True as each file starts on its way, false once it is through or failed, so the form can hold its submit. */
  onUploading?: (uploading: boolean) => void;
};

const MB = 1024 * 1024;
const AT_ONCE = 3; // uploads of one slot side by side
const extension = (name: string) => (name.includes(".") ? (name.split(".").pop() ?? "").toLowerCase() : "");
const accepted = (rule: DocumentRule) => rule.accept.map((a) => a.toLowerCase().replace(/^\./, ""));
export const isDocument = (v: unknown): v is DocumentValue => typeof v === "object" && v !== null && "name" in v && "key" in v;
const PREVIEWS: Record<string, "pdf" | "image"> = { "application/pdf": "pdf", "image/png": "image", "image/jpeg": "image" };
/** The one type, besides `application/octet-stream`, each extension may be stored as (`zm_api.storage.STORED_TYPES`): the API
 * refuses any other, and the bucket's `allowed_mime_types` too. The browser's own `file.type` is never sent: it can be empty, a
 * vendor type, or something Storage would serve as a page. */
const STORED_TYPES: Record<string, string> = {
  pdf: "application/pdf",
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  doc: "application/msword",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xls: "application/vnd.ms-excel",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  ppt: "application/vnd.ms-powerpoint",
  pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  zip: "application/zip",
};

/** The Content-Type a file is PUT with: its extension's own type, else `application/octet-stream`. */
export const storedType = (name: string): string => STORED_TYPES[extension(name)] ?? "application/octet-stream";
const AGAIN = "Something went wrong. Check your connection and try again.";

/** Storage refusing the PUT itself (an expired signed URL, a hiccup): never an API answer, so never "uploads are off". */
class UploadFailed extends Error {}

const messageOf = (e: unknown) => (e instanceof FileApiError || e instanceof UploadFailed ? e.message : AGAIN);

/** Why a file breaks the slot's rule, or null; the API checks the same (`zm_api.files.rule_error`). */
export function ruleError(rule: DocumentRule, file: File): string | null {
  const accept = accepted(rule);
  if (!accept.includes(extension(file.name))) return `Only ${accept.map((a) => a.toUpperCase()).join(", ")} files go here`;
  if (file.size > rule.max_mb * MB) return `The file is larger than ${rule.max_mb} MB`;
  if (file.size === 0) return "The file is empty";
  return null;
}

/** Why the slot can't upload at all, by the API's problem `code` (S3-11), never its status alone: a workspace without
 * Storage, or a preview (#42). Any other refusal (a flow the user can't start, Storage failing once) is an error the
 * user can act on or retry, shown with the API's own message. */
const UNAVAILABLE: Record<string, string> = {
  storage_not_configured: "Uploads aren't available in this workspace",
  preview: "Uploads are off in preview",
};
function unavailableFor(e: unknown): string | null {
  return e instanceof FileApiError && e.code ? (UNAVAILABLE[e.code] ?? null) : null;
}

/** PUT the file to Storage's signed URL: XMLHttpRequest, since fetch reports no upload progress. */
export function put(url: string, file: File, onProgress: (fraction: number) => void): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", url);
    // the type Storage keeps and serves, from the extension (the API checks it), whatever the OS reported
    xhr.setRequestHeader("Content-Type", storedType(file.name));
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(e.loaded / e.total);
    };
    xhr.onload = () =>
      xhr.status < 300
        ? resolve()
        : reject(new UploadFailed(xhr.status === 413 ? "The file is larger than storage allows" : "The upload didn't go through; try again"));
    xhr.onerror = () => reject(new UploadFailed(AGAIN));
    xhr.send(file);
  });
}

/** A slot's versions on the case, with preview and download: under its slot, and in a task's case data panel (where the
 * approver opens what they approve). `onUnavailable` gets why this workspace has no files. */
export function FileVersions({ name, label, files, onUnavailable }: { name: string; label: string; files: FileApi; onUnavailable?: (why: string) => void }) {
  const [versions, setVersions] = useState<FileVersion[]>([]);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    if (!files.versions) return;
    let live = true;
    files.versions(name).then(
      (found) => live && setVersions(found),
      (e: unknown) => {
        if (!live) return;
        const why = unavailableFor(e);
        if (why) onUnavailable?.(why);
        else setProblem(messageOf(e));
      },
    );
    return () => {
      live = false;
    };
  }, [files, name, onUnavailable]);

  return (
    <>
      {problem && <Input.Error role="alert">{problem}</Input.Error>}
      <FileRows label={`${label} versions`} rows={versions} url={files.url} />
    </>
  );
}

/** Stored files, each with its preview (PDF, JPG, PNG) and download, the open preview below them: a slot's versions, and
 * the documents tab (issue 733). */
export function FileRows({ label, rows, url: urlOf }: { label: string; rows: FileVersion[]; url: FileApi["url"] }) {
  const [problem, setProblem] = useState<string | null>(null);
  const [preview, setPreview] = useState<{ id: string; url: string; name: string; kind: "pdf" | "image" } | null>(null);

  useEffect(() => {
    if (!preview) return;
    return () => URL.revokeObjectURL(preview.url); // on the next preview, close or unmount
  }, [preview]);

  async function open(v: FileVersion, attachment: boolean) {
    setProblem(null);
    try {
      const url = await urlOf(v.id, attachment);
      const type = v.content_type ?? "";
      const kind = PREVIEWS[type];
      if (!attachment && kind) {
        // a local copy typed as the file's own type: the browser renders it only as a PDF or an image, whatever Storage
        // answers, and it keeps working after the 60-second URL ends (an iframe `sandbox` would block Chrome's PDF viewer)
        const got = await fetch(url);
        if (!got.ok) throw new UploadFailed("Couldn't load the preview; try again");
        const blob = new Blob([await got.arrayBuffer()], { type });
        return setPreview({ id: v.id, url: URL.createObjectURL(blob), name: v.name, kind });
      }
      // Storage answers with `Content-Disposition: attachment`, so this downloads and the page stays
      const a = document.createElement("a");
      a.href = url;
      a.rel = "noopener";
      a.click();
    } catch (e) {
      setProblem(messageOf(e));
    }
  }

  return (
    <>
      {problem && <Input.Error role="alert">{problem}</Input.Error>}
      {rows.length > 0 && (
        <Stack component="ul" gap={4} m={0} p={0} style={{ listStyle: "none" }} aria-label={label}>
          {rows.map((v) => (
            <Group component="li" key={v.id} gap="xs" wrap="wrap">
              <Text size="sm">
                v{v.version} · {v.name}
              </Text>
              <Text size="xs" c="dimmed">
                {timeText(v.uploaded_at)}
                {v.uploaded_by_name ? ` · ${v.uploaded_by_name}` : ""}
              </Text>
              {PREVIEWS[v.content_type ?? ""] && (
                <Button variant="subtle" size="compact-xs" aria-label={`Preview ${v.name} v${v.version}`} onClick={() => void open(v, false)}>
                  Preview
                </Button>
              )}
              <Button variant="subtle" size="compact-xs" aria-label={`Download ${v.name} v${v.version}`} onClick={() => void open(v, true)}>
                Download
              </Button>
            </Group>
          ))}
        </Stack>
      )}
      {preview && (
        <Paper withBorder p="xs">
          <Group justify="space-between" mb={4}>
            <Text size="sm">{preview.name}</Text>
            <CloseButton aria-label="Close preview" onClick={() => setPreview(null)} />
          </Group>
          {preview.kind === "pdf" ? (
            <iframe src={preview.url} title={`Preview of ${preview.name}`} style={{ width: "100%", height: 480, border: 0 }} />
          ) : (
            <img src={preview.url} alt={preview.name} style={{ maxWidth: "100%" }} />
          )}
        </Paper>
      )}
    </>
  );
}

/** One file on its way: its progress, 0 while it waits its turn. */
type Upload = { id: number; file: File; progress: number };

/** A `document` field (#51): pick or drop a file (several, in a slot that takes them), checked against the rule here and
 * again by the API, uploaded straight to the client's bucket with its progress announced, then confirmed into the form; the
 * case's versions with download and preview. */
export function FileSlot({ name, label, rule, value, held, onChange, error, withAsterisk, readOnly = false, files, onUploading }: FileSlotProps) {
  const id = useId();
  const [unavailable, setUnavailable] = useState<string | null>(files ? null : "Uploads aren't available here");
  const [active, setActive] = useState<Upload[]>([]);
  const [status, setStatus] = useState("");
  const [problems, setProblems] = useState<string[]>([]);
  const [had, setHad] = useState(held);
  const busy = useRef(false); // set at once: a slot for one starts one upload, whatever is dropped meanwhile
  const waiting = useRef<Upload[]>([]);
  const running = useRef(0);
  const nextId = useRef(0);
  const through = useRef(0); // files uploaded since the slot was last idle
  const gone = useRef(false); // the form was left: files still waiting never start
  const picker = useRef<HTMLButtonElement>(null); // after Remove, keyboard focus lands here
  const slot = useRef<HTMLDivElement>(null); // or on the slot, if it can't upload any more

  const many = held !== undefined;
  // both from the same render: a file moves from `active` to the value in one update, so none is counted twice or missed
  const room = many ? Math.max(0, (rule.max_files ?? Infinity) - held - active.length) : 1;

  useEffect(() => {
    gone.current = false;
    return () => {
      gone.current = true;
    };
  }, []);

  if (held !== had) {
    setHad(held);
    // a file taken off the list gives a place back: "Not added" is no longer true
    if ((held ?? 0) < (had ?? 0)) setProblems((before) => before.filter((p) => !p.startsWith("At most ")));
  }

  function pick(picked: File[]) {
    if (picked.length === 0 || !files || busy.current) return;
    if (!many && picked.length > 1) return setProblems(["Only one file goes here"]);
    const refused: string[] = [];
    const fit: File[] = [];
    for (const file of picked) {
      const why = ruleError(rule, file);
      if (why) refused.push(many ? `${file.name}: ${why}` : why);
      else fit.push(file);
    }
    const taken = fit.slice(0, room);
    if (taken.length < fit.length) refused.push(`At most ${rule.max_files} files. Not added: ${fit.slice(room).map((f) => f.name).join(", ")}`);
    // what went wrong with files picked a moment ago stays until all of them are done
    setProblems((before) => (active.length > 0 ? [...before, ...refused] : refused));
    if (taken.length === 0) return;
    busy.current = !many;
    const started = taken.map((file) => ({ id: nextId.current++, file, progress: 0 }));
    started.forEach(() => onUploading?.(true));
    setActive((before) => [...before, ...started]);
    setStatus(taken.length === 1 ? `Uploading ${taken[0]?.name}` : `Uploading ${taken.length} files`);
    waiting.current.push(...started);
    next();
  }

  function next() {
    if (gone.current) return waiting.current.splice(0).forEach(() => onUploading?.(false));
    while (running.current < AT_ONCE) {
      const upload = waiting.current.shift();
      if (!upload) return;
      running.current++;
      void send(upload).finally(() => {
        running.current--;
        if (many && running.current === 0 && waiting.current.length === 0 && through.current > 0) {
          setStatus(`${through.current} ${through.current === 1 ? "file" : "files"} uploaded`);
          through.current = 0;
        }
        next();
      });
    }
  }

  async function send({ id: mine, file }: Upload) {
    if (!files) return;
    try {
      const started = await files.upload(name, file);
      await put(started.upload_url, file, (fraction) => {
        setActive((before) => before.map((u) => (u.id === mine ? { ...u, progress: fraction } : u)));
        if (!many) setStatus(`Uploading ${file.name}: ${Math.floor(fraction * 4) * 25}%`); // several would talk over each other
      });
      onChange(await files.confirm(started.file_id));
      through.current++;
      setStatus(`Uploaded ${file.name}`);
    } catch (e) {
      setStatus("");
      const why = unavailableFor(e);
      if (why) setUnavailable(why); // API answers only: a failed PUT leaves the picker for a retry
      setProblems((before) => [...before, many ? `${file.name}: ${messageOf(e)}` : messageOf(e)]);
    } finally {
      busy.current = false;
      onUploading?.(false);
      setActive((before) => before.filter((u) => u.id !== mine));
    }
  }

  function drop(e: DragEvent) {
    e.preventDefault();
    pick([...e.dataTransfer.files]);
  }

  // full, with nothing left to say; one that filled up here stays, for the focus and the last status message
  if (room === 0 && active.length === 0 && problems.length === 0 && !status) return null;
  const shown = problems.length > 0 ? problems.map((p, i) => <div key={i}>{p}</div>) : error;
  const current = isDocument(value) ? value : null;
  const describedBy = [`${id}-rule`, shown ? `${id}-error` : null].filter(Boolean).join(" ");
  const types = accepted(rule);
  return (
    // focusable from script only: a failed submit focuses the slot when it has no button to focus (S3-11)
    <Stack ref={slot} gap={6} role="group" tabIndex={-1} data-zm-slot aria-labelledby={`${id}-label`} aria-describedby={describedBy}>
      <div>
        <Input.Label id={`${id}-label`} required={withAsterisk}>
          {label}
        </Input.Label>
        <Input.Description id={`${id}-rule`}>
          {types.map((a) => a.toUpperCase()).join(", ")} · up to {rule.max_mb} MB
        </Input.Description>
      </div>
      {current && (
        <Group gap="xs">
          <Text size="sm">Attached: {current.name}</Text>
          {/* an optional field's wrong file can be taken off; stored versions stay (S3-D1) */}
          {!withAsterisk && !readOnly && !unavailable && active.length === 0 && (
            <Button
              variant="subtle"
              size="compact-xs"
              aria-label={`Remove ${current.name}`}
              onClick={() => {
                setProblems([]);
                onChange(null);
                setStatus(`Removed ${current.name}`);
                // once the form has re-rendered without the file (the Remove button is gone): "Choose file", else the slot
                requestAnimationFrame(() => (picker.current ?? slot.current)?.focus());
              }}
            >
              Remove
            </Button>
          )}
        </Group>
      )}
      {unavailable ? (
        <Text size="sm" c="dimmed">
          {unavailable}
        </Text>
      ) : (
        !readOnly && (
          <Paper withBorder p="sm" style={{ borderStyle: "dashed" }} onDragOver={(e) => e.preventDefault()} onDrop={drop} data-zm-drop>
            <Group gap="sm">
              <FileButton multiple={many} onChange={(f: File | File[] | null) => pick(f ? [f].flat() : [])} accept={types.map((a) => `.${a}`).join(",")} disabled={room === 0 || (!many && active.length > 0)}>
                {(props) => (
                  <Button ref={picker} variant="default" size="xs" {...props} disabled={!many && active.length > 0} {...(room === 0 && { "data-disabled": true, "aria-disabled": true })}>
                    {many ? "Choose files" : current ? "Replace file" : "Choose file"}
                  </Button>
                )}
              </FileButton>
              {room > 0 && (
                <Text size="sm" c="dimmed">
                  or drop {many ? "them" : "it"} here
                </Text>
              )}
            </Group>
          </Paper>
        )
      )}
      {active.map((u) => (
        <div key={u.id}>
          {many && (
            <Text size="xs" c="dimmed">
              {u.file.name}
            </Text>
          )}
          <Progress.Root>
            <Progress.Section value={Math.round(u.progress * 100)} aria-label={`Uploading ${u.file.name}`} />
          </Progress.Root>
        </div>
      ))}
      <VisuallyHidden role="status">{status}</VisuallyHidden>
      {shown && (
        <Input.Error id={`${id}-error`} role={problems.length > 0 ? "alert" : undefined}>
          {shown}
        </Input.Error>
      )}
      {files && <FileVersions name={name} label={label} files={files} onUnavailable={setUnavailable} />}
    </Stack>
  );
}
