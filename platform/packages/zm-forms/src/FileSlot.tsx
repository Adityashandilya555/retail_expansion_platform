import { Button, CloseButton, FileButton, Group, Input, Paper, Progress, Stack, Text, VisuallyHidden } from "@mantine/core";
import { timeText } from "@zm/ui";
import { useEffect, useId, useRef, useState, type DragEvent, type ReactNode } from "react";

/** A `document` field's value: what `POST /app/files/{id}/confirm` answers (#51). */
export type DocumentValue = { key: string; sha256: string; name: string };
/** The slot's rule, `x-zm-document` in the compiled schema. */
export type DocumentRule = { accept: string[]; max_mb: number; keep_versions?: boolean };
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
  /** Who opened it, newest first and at most 50; only a client admin is told (issue 804). */
  opens?: { name: string; kind: "preview" | "download"; at: string }[] | null;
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
  /** A confirmed upload, or null when the user removes an optional field's file. */
  onChange: (value: DocumentValue | null) => void;
  error?: ReactNode;
  withAsterisk?: boolean;
  readOnly?: boolean;
  files?: FileApi;
  /** True while a file is on its way, so the form can hold its submit. */
  onUploading?: (uploading: boolean) => void;
};

const MB = 1024 * 1024;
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

/** Downloads a stored file, the one way every page does (issue 804); `say` gets why it can't, in words, and the
 * answer is whether it could. Storage answers with `Content-Disposition: attachment`, so the page stays. */
export async function downloadFile(files: Pick<FileApi, "url">, fileId: string, say: (problem: string) => void): Promise<boolean> {
  try {
    const a = document.createElement("a");
    a.href = await files.url(fileId, true);
    a.rel = "noopener";
    a.click();
    return true;
  } catch (e) {
    say(messageOf(e));
    return false;
  }
}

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

/** "Opened 3 times" under a file, and by whom once opened up: nothing where the API doesn't say, or nobody has (issue 804). */
export function FileOpens({ name, opens }: { name: string; opens: FileVersion["opens"] }) {
  if (!opens?.length) return null;
  const times = opens.length >= 50 ? "50+ times" : opens.length === 1 ? "once" : `${opens.length} times`;
  return (
    <Text component="details" size="xs" c="dimmed" w="100%">
      <summary aria-label={`${name} opened ${times}`}>Opened {times}</summary>
      <Stack component="ul" gap={2} m={0} pl="md" style={{ listStyle: "none" }} aria-label={`Who opened ${name}`}>
        {opens.map((o) => (
          <li key={`${o.name} ${o.at}`}>
            {o.name} {o.kind === "download" ? "downloaded it" : "previewed it"} · {timeText(o.at)}
          </li>
        ))}
      </Stack>
    </Text>
  );
}

/** A slot's versions on the case, with preview and download: under its slot, and in a task's case data panel (where the
 * approver opens what they approve). `uploads` lists them again; `onUnavailable` gets why this workspace has no files. */
export function FileVersions({ name, label, files, uploads = 0, onUnavailable }: { name: string; label: string; files: FileApi; uploads?: number; onUnavailable?: (why: string) => void }) {
  const [versions, setVersions] = useState<FileVersion[]>([]);
  const [problem, setProblem] = useState<string | null>(null);
  const [opened, setOpened] = useState(0); // lists them again, for who is told who opened them
  const [preview, setPreview] = useState<{ id: string; url: string; name: string; kind: "pdf" | "image" } | null>(null);

  useEffect(() => {
    if (!preview) return;
    return () => URL.revokeObjectURL(preview.url); // on the next preview, close or unmount
  }, [preview]);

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
  }, [files, name, uploads, opened, onUnavailable]);

  async function show(v: FileVersion) {
    const type = v.content_type ?? "";
    const kind = PREVIEWS[type];
    if (!kind) return;
    setProblem(null);
    try {
      // a local copy typed as the file's own type: the browser renders it only as a PDF or an image, whatever Storage
      // answers, and it keeps working after the 60-second URL ends (an iframe `sandbox` would block Chrome's PDF viewer)
      const url = await files.url(v.id, false);
      if (v.opens) setOpened((n) => n + 1);
      const got = await fetch(url);
      if (!got.ok) throw new UploadFailed("Couldn't load the preview; try again");
      const blob = new Blob([await got.arrayBuffer()], { type });
      setPreview({ id: v.id, url: URL.createObjectURL(blob), name: v.name, kind });
    } catch (e) {
      setProblem(messageOf(e));
    }
  }

  function download(v: FileVersion) {
    setProblem(null);
    void downloadFile(files, v.id, setProblem).then((ok) => ok && v.opens && setOpened((n) => n + 1));
  }

  return (
    <>
      {problem && <Input.Error role="alert">{problem}</Input.Error>}
      {versions.length > 0 && (
        <Stack component="ul" gap={4} m={0} p={0} style={{ listStyle: "none" }} aria-label={`${label} versions`}>
          {versions.map((v) => (
            <Group component="li" key={v.id} gap="xs" wrap="wrap">
              <Text size="sm">
                v{v.version} · {v.name}
              </Text>
              <Text size="xs" c="dimmed">
                {timeText(v.uploaded_at)}
                {v.uploaded_by_name ? ` · ${v.uploaded_by_name}` : ""}
              </Text>
              {PREVIEWS[v.content_type ?? ""] && (
                <Button variant="subtle" size="compact-xs" aria-label={`Preview ${v.name} v${v.version}`} onClick={() => void show(v)}>
                  Preview
                </Button>
              )}
              <Button variant="subtle" size="compact-xs" aria-label={`Download ${v.name} v${v.version}`} onClick={() => download(v)}>
                Download
              </Button>
              <FileOpens name={`${v.name} v${v.version}`} opens={v.opens} />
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

/** A `document` field (#51): pick or drop a file, checked against the rule here and again by the API, uploaded straight to the
 * client's bucket with its progress announced, then confirmed into the form; the case's versions with download and preview. */
export function FileSlot({ name, label, rule, value, onChange, error, withAsterisk, readOnly = false, files, onUploading }: FileSlotProps) {
  const id = useId();
  const [unavailable, setUnavailable] = useState<string | null>(files ? null : "Uploads aren't available here");
  const [progress, setProgress] = useState<number | null>(null);
  const [status, setStatus] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [uploads, setUploads] = useState(0); // each confirmed upload lists the versions again
  const busy = useRef(false); // set at once: two files dropped together start one upload
  const picker = useRef<HTMLButtonElement>(null); // after Remove, keyboard focus lands here
  const slot = useRef<HTMLDivElement>(null); // or on the slot, if it can't upload any more

  async function pick(file: File | null) {
    if (!file || !files || busy.current) return;
    setProblem(null);
    const refused = ruleError(rule, file);
    if (refused) return setProblem(refused);
    busy.current = true;
    onUploading?.(true);
    setProgress(0);
    setStatus(`Uploading ${file.name}`);
    try {
      const started = await files.upload(name, file);
      await put(started.upload_url, file, (fraction) => {
        setProgress(fraction);
        setStatus(`Uploading ${file.name}: ${Math.floor(fraction * 4) * 25}%`);
      });
      onChange(await files.confirm(started.file_id));
      setStatus(`Uploaded ${file.name}`);
      setUploads((n) => n + 1);
    } catch (e) {
      setStatus("");
      setUnavailable(unavailableFor(e)); // API answers only: a failed PUT leaves the picker for a retry
      setProblem(messageOf(e));
    } finally {
      busy.current = false;
      onUploading?.(false);
      setProgress(null);
    }
  }

  function drop(e: DragEvent) {
    e.preventDefault();
    void pick(e.dataTransfer.files[0] ?? null);
  }

  const shown = problem ?? error;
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
          {!withAsterisk && !readOnly && !unavailable && progress === null && (
            <Button
              variant="subtle"
              size="compact-xs"
              aria-label={`Remove ${current.name}`}
              onClick={() => {
                setProblem(null);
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
              <FileButton onChange={(f) => void pick(f)} accept={types.map((a) => `.${a}`).join(",")} disabled={progress !== null}>
                {(props) => (
                  <Button ref={picker} variant="default" size="xs" {...props} disabled={progress !== null}>
                    {current ? "Replace file" : "Choose file"}
                  </Button>
                )}
              </FileButton>
              <Text size="sm" c="dimmed">
                or drop it here
              </Text>
            </Group>
          </Paper>
        )
      )}
      {progress !== null && (
        <Progress.Root>
          <Progress.Section value={Math.round(progress * 100)} aria-label={status.split(":")[0]} />
        </Progress.Root>
      )}
      <VisuallyHidden role="status">{status}</VisuallyHidden>
      {shown && (
        <Input.Error id={`${id}-error`} role={problem ? "alert" : undefined}>
          {shown}
        </Input.Error>
      )}
      {files && <FileVersions name={name} label={label} files={files} uploads={uploads} onUnavailable={setUnavailable} />}
    </Stack>
  );
}
