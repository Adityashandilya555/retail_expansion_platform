// `/app/admin/change-requests` (S2-24a): the client admin asks us for a field or document change and
// follows its review. A fixed route of the shell for client admins, like People (D19).
import { ActionIcon, Anchor, Button, Group, Loader, Modal, NativeSelect, Paper, SegmentedControl, Stack, Text, Textarea, TextInput, Title } from "@mantine/core";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { DataTable, dayText, Notice, notifyError, notifyInfo, PageHeader, StatusPill, type StatusTone, timeText } from "@zm/ui";
import { Plus, X } from "lucide-react";
import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router";
import { must, save, type Errors } from "./People";
import { api } from "./session";

type ChangeRequest = components["schemas"]["ChangeRequestOut"];
/** Requests per page; the API's default and what decides "there may be more". */
const PAGE = 100;
type Draft = components["schemas"]["ChangeRequestIn"];
type Payload = Draft["payload"];
type Kind = ChangeRequest["kind"];
type Targets = components["schemas"]["ChangeTargets"];
type FieldType = Targets["field_types"][number];
/** A new field as typed: its choices on one line, comma-separated. */
type FieldRow = { label: string; type: FieldType; options: string };

const FLOW = "change_flow"; // drawn on the Workflow page, not asked for here
const KINDS: Record<Exclude<Kind, typeof FLOW>, string> = {
  add_field: "Add fields to a form",
  add_document_type: "Add a document type",
  rename_field_label: "Rename a field",
  set_required: "Make a field required or optional",
  add_select_option: "Add a choice to a list",
  other: "Something else",
};
export const STATUS: Record<ChangeRequest["status"], [StatusTone, string]> = {
  submitted: ["queued", "Submitted"],
  in_review: ["open", "In review"],
  waiting: ["warning", "Waiting for you"],
  approved: ["done", "Approved"],
  rejected: ["closed", "Rejected"],
  shipped: ["done", "Shipped"],
  withdrawn: ["closed", "Withdrawn"],
};
/** Until we approve it, they may take a request back. */
const OPEN: ChangeRequest["status"][] = ["submitted", "in_review", "waiting"];
/** Its status in words: what we answered, and whether part of a rejected one was used all the same (issue 700). */
export function statusText(r: ChangeRequest): string {
  if (r.status === "shipped" && r.shipped_in_version !== null) return `Shipped in v${r.shipped_in_version}`;
  return r.edits_kept ? "Rejected; part of it was used" : STATUS[r.status][1];
}
const LISTS: string[] = ["select", "multi_select"];
const SHOWN = ["/payload/form", "/payload/field"]; // errors shown under their selector
const NEW_ROW: FieldRow = { label: "", type: "text", options: "" };
const typeName = (type: string) => type.replaceAll("_", " ");

/** One line per request, in the release's names (ids for what the release no longer has). A
 * request sent under older rules may not read as a `Payload`; it shows as its kind. */
function describe(r: Pick<ChangeRequest, "kind" | "payload">, targets: Targets | undefined): string {
  const forms = targets?.forms ?? [];
  const form = (id: string) => forms.find((f) => f.id === id)?.title ?? id;
  const field = (key: string) => forms.flatMap((f) => f.fields).find((f) => f.key === key)?.label ?? key;
  if (r.kind === FLOW) {
    const [first = "changed", ...more] = (r.payload as { changes?: string[] }).changes ?? [];
    return `Workflow: ${first}${more.length > 0 ? `, and ${more.length} more` : ""}`;
  }
  const p = r.payload as Payload;
  try {
    switch (p.kind) {
      case "add_field":
        return `${form(p.form)}: add ${p.fields.map((f) => `${f.label} (${typeName(f.type)})`).join(", ")}`;
      case "add_document_type":
        return `${form(p.form)}: add document ${p.label}`;
      case "rename_field_label":
        return `Rename ${field(p.field)} to ${p.label}`;
      case "set_required":
        return `Make ${field(p.field)} ${p.required ? "required" : "optional"}`;
      case "add_select_option":
        return `${field(p.field)}: add choice ${p.label}`;
      case "other":
        return p.title;
    }
  } catch {
    return KINDS[r.kind];
  }
}

function RequestForm({ targets, onDone }: { targets: Targets; onDone: () => void }) {
  const [kind, setKind] = useState<keyof typeof KINDS>("add_field");
  const [form, setForm] = useState(targets.forms[0]?.id ?? "");
  const [field, setField] = useState("");
  const [label, setLabel] = useState("");
  const [required, setRequired] = useState("required");
  const [rows, setRows] = useState([NEW_ROW]);
  const [note, setNote] = useState("");
  const [wish, setWish] = useState("");
  const [errors, setErrors] = useState<Errors>({});
  const [pending, setPending] = useState(false);
  const [sendKey] = useState(() => crypto.randomUUID()); // a resend after a lost answer stores nothing twice
  const setRow = (i: number, change: Partial<FieldRow>) => setRows(rows.map((r, j) => (j === i ? { ...r, ...change } : r)));
  const choices = (r: FieldRow) => (LISTS.includes(r.type) ? r.options.split(",").map((o) => o.trim()).filter(Boolean) : []);
  const fieldGroups = targets.forms
    .map((f) => ({
      group: f.title,
      items: f.fields.filter((x) => kind !== "add_select_option" || LISTS.includes(x.type)).map((x) => ({ value: x.key, label: x.label })),
    }))
    .filter((g) => g.items.length > 0);

  function payload(): Payload {
    switch (kind) {
      case "add_field":
        return { kind, form, fields: rows.map((r) => ({ label: r.label, type: r.type, options: choices(r) })) };
      case "add_document_type":
        return { kind, form, label };
      case "set_required":
        return { kind, field, required: required === "required" };
      case "rename_field_label":
      case "add_select_option":
        return { kind, field, label };
      case "other":
        return { kind, title: label, text: wish };
    }
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    setPending(true);
    const failed = await save(
      api.POST("/app/admin/change-requests", {
        params: { header: { "Idempotency-Key": sendKey } },
        body: { payload: payload(), note: note.trim() || null },
      }),
    );
    setPending(false);
    if (!failed) {
      notifyInfo("Request sent", "We review every request and answer here.");
      return onDone();
    }
    setErrors(failed);
    const other = Object.entries(failed).filter(([path]) => !SHOWN.includes(path));
    if (other.length > 0) notifyError(other.map(([, message]) => message).join(" "));
  }

  const onForm = kind === "add_field" || kind === "add_document_type";
  return (
    <form onSubmit={submit}>
      <Stack>
        <NativeSelect
          label="What do you need?"
          value={kind}
          onChange={(e) => {
            setKind(e.currentTarget.value as keyof typeof KINDS);
            setField("");
            setErrors({});
          }}
          data={Object.entries(KINDS).map(([value, text]) => ({ value, label: text }))}
        />
        {onForm ? (
          <NativeSelect
            label="Form"
            required
            value={form}
            onChange={(e) => setForm(e.currentTarget.value)}
            error={errors["/payload/form"]}
            data={targets.forms.map((f) => ({ value: f.id, label: f.title }))}
          />
        ) : kind === "other" ? null : (
          <NativeSelect
            label="Field"
            required
            value={field}
            onChange={(e) => setField(e.currentTarget.value)}
            error={errors["/payload/field"]}
            data={[{ value: "", label: "Choose a field", disabled: true }, ...fieldGroups]}
          />
        )}
        {kind === "add_field" && (
          <Stack gap="xs">
            {rows.map((r, i) => (
              <Stack key={i} gap="xs">
                <Group align="flex-end" wrap="nowrap" gap="xs">
                  <TextInput flex={1} label={`Field ${i + 1}`} required maxLength={200} value={r.label} onChange={(e) => setRow(i, { label: e.currentTarget.value })} />
                  <NativeSelect
                    label="Type"
                    aria-label={`Type of field ${i + 1}`}
                    value={r.type}
                    onChange={(e) => setRow(i, { type: e.currentTarget.value as FieldType })}
                    data={targets.field_types.map((t) => ({ value: t, label: typeName(t) }))}
                  />
                  {rows.length > 1 && (
                    <ActionIcon variant="subtle" color="gray" size="lg" aria-label={`Remove field ${i + 1}`} onClick={() => setRows(rows.filter((_, j) => j !== i))}>
                      <X size={16} strokeWidth={1.5} aria-hidden />
                    </ActionIcon>
                  )}
                </Group>
                {LISTS.includes(r.type) && (
                  <TextInput
                    label={`Choices for field ${i + 1}`}
                    description="Separate them with commas."
                    required
                    value={r.options}
                    onChange={(e) => setRow(i, { options: e.currentTarget.value })}
                  />
                )}
              </Stack>
            ))}
            {rows.length < 20 && (
              <Group>
                <Button variant="subtle" leftSection={<Plus size={14} strokeWidth={1.5} aria-hidden />} onClick={() => setRows([...rows, NEW_ROW])}>
                  Add another field
                </Button>
              </Group>
            )}
          </Stack>
        )}
        {kind === "set_required" && (
          <SegmentedControl
            aria-label="Required or optional"
            value={required}
            onChange={setRequired}
            data={[
              { value: "required", label: "Required" },
              { value: "optional", label: "Optional" },
            ]}
          />
        )}
        {(kind === "add_document_type" || kind === "rename_field_label" || kind === "add_select_option") && (
          <TextInput
            label={{ add_document_type: "Document name", rename_field_label: "New name", add_select_option: "New choice" }[kind]}
            required
            maxLength={200}
            value={label}
            onChange={(e) => setLabel(e.currentTarget.value)}
          />
        )}
        {kind === "other" && (
          <>
            <TextInput label="In a few words" placeholder="A page for the finance team" required maxLength={200} value={label} onChange={(e) => setLabel(e.currentTarget.value)} />
            <Textarea
              label="What do you want to happen?"
              description="A page, a figure, a department, a notification, or something that looks wrong. Say who needs it and when."
              required
              autosize
              minRows={4}
              maxLength={8000}
              value={wish}
              onChange={(e) => setWish(e.currentTarget.value)}
            />
          </>
        )}
        <Textarea label="Note for the reviewer" autosize minRows={2} maxLength={2000} value={note} onChange={(e) => setNote(e.currentTarget.value)} />
        <Group justify="flex-end">
          <Button type="submit" loading={pending}>
            Send request
          </Button>
        </Group>
      </Stack>
    </form>
  );
}

/** #63: the admin says what they need and Claude drafts the requests; they check each one and send
 * it with the form's own POST. Nothing is stored before Send. Shown once something is published. */
function Assistant({ targets, onSent }: { targets: Targets; onSent: () => void }) {
  const [text, setText] = useState("");
  const [pending, setPending] = useState(false);
  const [reply, setReply] = useState<string | null>(null);
  // a key per draft: a resend after a lost answer stores nothing twice
  const [drafts, setDrafts] = useState<{ key: string; draft: Draft }[]>([]);
  const [sending, setSending] = useState<string | null>(null);

  async function ask(e: FormEvent) {
    e.preventDefault();
    setPending(true);
    try {
      const got = await must(api.POST("/app/admin/change-requests/draft", { body: { text } }));
      setReply(got.reply);
      setDrafts(got.drafts.map((draft) => ({ key: crypto.randomUUID(), draft })));
    } catch (err) {
      notifyError(err instanceof Error ? err.message : "Couldn't draft that.");
    } finally {
      setPending(false);
    }
  }

  async function send({ key, draft }: { key: string; draft: Draft }) {
    setSending(key);
    const failed = await save(api.POST("/app/admin/change-requests", { params: { header: { "Idempotency-Key": key } }, body: draft }));
    setSending(null);
    if (failed) {
      if (Object.keys(failed).length > 0) notifyError(Object.values(failed).join(" ")); // else save notified
      return;
    }
    notifyInfo("Request sent", "We review every request and answer here.");
    setDrafts((all) => all.filter((d) => d.key !== key));
    onSent();
  }

  return (
    <Paper withBorder p="md">
      <form onSubmit={ask}>
        <Stack>
          <Textarea
            label="Describe what you need"
            description="In your own words. You check each drafted request before it's sent."
            required
            autosize
            minRows={2}
            maxLength={4000}
            value={text}
            onChange={(e) => setText(e.currentTarget.value)}
          />
          <Group justify="flex-end">
            <Button type="submit" variant="default" loading={pending}>
              Draft requests
            </Button>
          </Group>
        </Stack>
      </form>
      {(reply !== null || drafts.length > 0) && (
        <section aria-label="Drafted requests">
          <Stack gap="xs" mt="md">
            {reply && <Text size="sm">{reply}</Text>}
            {drafts.map((d) => {
              const line = describe({ kind: d.draft.payload.kind, payload: d.draft.payload }, targets);
              return (
                <Paper key={d.key} withBorder p="sm">
                  <Group justify="space-between" wrap="nowrap">
                    <Stack gap={2}>
                      <Text size="sm">{line}</Text>
                      {d.draft.payload.kind === "other" && (
                        <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
                          {d.draft.payload.text}
                        </Text>
                      )}
                      {d.draft.note && (
                        <Text size="xs" c="dimmed">
                          {d.draft.note}
                        </Text>
                      )}
                    </Stack>
                    <Button size="xs" aria-label={`Send: ${line}`} loading={sending === d.key} onClick={() => void send(d)}>
                      Send
                    </Button>
                  </Group>
                </Paper>
              );
            })}
          </Stack>
        </section>
      )}
    </Paper>
  );
}

const AT = "/app/admin/change-requests/{change_request_id}";

/** One request at its own address (issue 699): what was asked, by whom, and everything said on it. An answer to
 * our question puts it back in our queue; until it is approved they may withdraw it. */
export function RequestPage({ id }: { id: string }) {
  const queries = useQueryClient();
  const navigate = useNavigate();
  const path = { params: { path: { change_request_id: id } } };
  const request = useQuery({ queryKey: ["change-request", id], queryFn: () => must(api.GET(AT, path)) });
  const messages = useQuery({ queryKey: ["change-request", id, "messages"], queryFn: () => must(api.GET(`${AT}/messages`, path)) });
  const targets = useQuery({ queryKey: ["change-targets"], queryFn: () => must(api.GET("/app/admin/change-requests/targets")) });
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [withdrawing, setWithdrawing] = useState(false);

  async function act(what: () => Promise<unknown>) {
    setBusy(true);
    try {
      await what();
      await Promise.all([queries.invalidateQueries({ queryKey: ["change-request", id] }), queries.invalidateQueries({ queryKey: ["change-requests"] })]);
    } catch (e) {
      notifyError(e instanceof Error && !(e instanceof TypeError) ? e.message : "Couldn't save that. Try again.");
    } finally {
      setBusy(false);
    }
  }
  const send = (e: FormEvent) => {
    e.preventDefault();
    void act(async () => {
      await must(api.POST(`${AT}/messages`, { ...path, body: { body: body.trim() } }));
      setBody("");
    });
  };
  const withdraw = () =>
    void act(async () => {
      setWithdrawing(false);
      await must(api.POST(`${AT}/withdraw`, path));
      notifyInfo("Request withdrawn", "We stop working on it.");
    });

  if (request.isPending) return <Loader aria-label="Loading the request" />;
  const back = { onBack: () => void navigate("/app/admin/change-requests"), backLabel: "Back to change requests" };
  if (!request.data) {
    return (
      <>
        <PageHeader title="Change request" {...back} />
        <Notice tone="warning" title="Couldn't load this request." />
      </>
    );
  }
  const r = request.data;
  const waiting = r.status === "waiting";
  const closed = ["rejected", "shipped", "withdrawn"].includes(r.status);
  return (
    <Stack gap="lg" maw={720}>
      <PageHeader
        title={describe(r, targets.data)}
        description={`Sent ${r.submitted_name ? `by ${r.submitted_name}, ` : ""}${timeText(r.created_at)}`}
        actions={<StatusPill tone={STATUS[r.status][0]}>{statusText(r)}</StatusPill>}
        {...back}
      />
      {r.kind === FLOW && (
        <Anchor component={Link} to={`/app/admin/workflow?request=${r.id}`} size="sm">
          See it drawn
        </Anchor>
      )}
      {r.kind === "other" && (
        <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
          {(r.payload as { text?: string }).text}
        </Text>
      )}
      {[
        ["Your note", r.note],
        ["Our answer", r.review_note],
      ].map(
        ([title, said]) =>
          said && (
            <Stack key={title} gap={4}>
              <Title order={2} size="h5">
                {title}
              </Title>
              <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
                {said}
              </Text>
            </Stack>
          ),
      )}
      <Stack component="section" aria-label="Conversation" gap="sm">
        <Title order={2} size="h5">
          Conversation
        </Title>
        {waiting && <Notice tone="warning" title="We asked you something. We go on once you answer." />}
        {messages.isError && <Text size="sm">Couldn't load the conversation.</Text>}
        {messages.data?.length === 0 && <Text size="sm">Nothing said yet.</Text>}
        {messages.data?.map((m) => (
          <Paper key={m.id} withBorder p="sm">
            <Text size="xs" c="dimmed">
              {m.author}
              {m.side === "us" && ", Z-Matrix"}, {timeText(m.created_at)}
            </Text>
            <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
              {m.body}
            </Text>
          </Paper>
        ))}
        {!closed && (
          <form onSubmit={send}>
            <Stack gap="xs">
              <Textarea label={waiting ? "Your answer" : "Write to us"} required autosize minRows={2} maxLength={4000} value={body} onChange={(e) => setBody(e.currentTarget.value)} />
              <Group justify="space-between">
                {OPEN.includes(r.status) ? (
                  <Button variant="default" disabled={busy} onClick={() => setWithdrawing(true)}>
                    Withdraw the request
                  </Button>
                ) : (
                  <span />
                )}
                <Button type="submit" loading={busy} disabled={!body.trim()}>
                  Send
                </Button>
              </Group>
            </Stack>
          </form>
        )}
      </Stack>
      <Modal opened={withdrawing} onClose={() => setWithdrawing(false)} title="Withdraw this request?">
        <Stack>
          <Text size="sm">We stop working on it. To ask again, send a new request.</Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setWithdrawing(false)}>
              Keep it
            </Button>
            <Button onClick={withdraw}>Withdraw</Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}

export function ChangeRequests() {
  const queries = useQueryClient();
  const [requesting, setRequesting] = useState(false);
  // a page at a time, newest first: a full page means there may be older ones
  const requests = useInfiniteQuery({
    queryKey: ["change-requests"],
    initialPageParam: 0,
    queryFn: ({ pageParam }) =>
      must(api.GET("/app/admin/change-requests", { params: { query: { limit: PAGE, offset: pageParam } } })),
    getNextPageParam: (last, pages) => (last.length === PAGE ? pages.length * PAGE : undefined),
  });
  const targets = useQuery({ queryKey: ["change-targets"], queryFn: () => must(api.GET("/app/admin/change-requests/targets")) });
  // offset pages shift by one when someone sends a request between two loads: keep the first copy
  const rows = [...new Map((requests.data?.pages.flat() ?? []).map((r) => [r.id, r] as const)).values()];
  const done = () => {
    setRequesting(false);
    void queries.invalidateQueries({ queryKey: ["change-requests"] });
  };

  return (
    <Stack gap="lg">
      <PageHeader
        title="Change requests"
        description={
          <>
            Ask for anything you need changed or added. To change steps, stages or approvals, use{" "}
            <Anchor component={Link} to="/app/admin/workflow" size="sm" underline="always">
              Workflow
            </Anchor>
            . We review every request and ship it in a new version.
          </>
        }
        actions={<Button onClick={() => setRequesting(true)}>Request a change</Button>}
      />
      {targets.data && targets.data.forms.length > 0 && <Assistant targets={targets.data} onSent={done} />}
      <DataTable
        caption="Change requests"
        rows={rows}
        rowKey={(r) => r.id}
        loading={requests.isPending}
        error={requests.isError ? "Couldn't load the change requests." : null}
        onRetry={() => void requests.refetch()}
        emptyText="No requests yet"
        columns={[
          {
            key: "payload",
            header: "Request",
            render: (r) => (
              <Anchor component={Link} to={`/app/admin/change-requests/${r.id}`} size="sm">
                {describe(r, targets.data)}
              </Anchor>
            ),
          },
          {
            key: "status",
            header: "Status",
            render: (r) => (
              <StatusPill tone={STATUS[r.status][0]}>
                {statusText(r)}
              </StatusPill>
            ),
          },
          { key: "review_note", header: "Review note", render: (r) => r.review_note ?? "—" },
          { key: "submitted_name", header: "Sent by", render: (r) => r.submitted_name ?? "—" },
          { key: "created_at", header: "Sent", render: (r) => dayText(r.created_at), sortValue: (r) => r.created_at },
        ]}
      />
      {requests.hasNextPage && (
        <Group justify="center">
          <Button variant="default" loading={requests.isFetchingNextPage} onClick={() => void requests.fetchNextPage()}>
            Load older requests
          </Button>
        </Group>
      )}
      <Modal opened={requesting} onClose={() => setRequesting(false)} title="Request a change">
        {targets.data ? (
          <RequestForm targets={targets.data} onDone={done} />
        ) : targets.isError ? (
          <Stack align="flex-start">
            <Text size="sm">Couldn't load your forms.</Text>
            <Button variant="default" onClick={() => void targets.refetch()}>
              Retry
            </Button>
          </Stack>
        ) : (
          <Loader aria-label="Loading your forms" />
        )}
      </Modal>
    </Stack>
  );
}
