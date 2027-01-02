// The Configure tab: the draft's flows on a canvas (Flows.tsx), and beside it the agent dock (#41, S2-07):
// an owner's conversations with a client's agent, a chip per change it makes (click: what that change did),
// what the draft changes against the live release, Undo, and Preview/Publish. A turn streams as server-sent
// events (stream.ts). A dropped stream can't be resumed (the API stops the turn and keeps its done
// edits), so the dock reads the conversation back, with backoff and offline too, until the API says
// no turn is running in it, then shows what was kept; the turn stays locked until then.
import { ActionIcon, Button, Code, Group, List, Loader, Modal, NativeSelect, Paper, Popover, ScrollArea, SegmentedControl, Stack, Text, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import type { Mention, View } from "@zm/blocks/canvas";
import { Composer, formatNum, Notice, StatusPill, timeText, Workbench } from "@zm/ui";
import { ChevronDown, PanelRightClose, Sparkles } from "lucide-react";
import { lazy, Suspense, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { PreviewPanel } from "../Preview";
import { PublishDialog } from "../Publish";
import { api, must, type OwnerMe } from "../session";
import { Rounds } from "./Rounds";
import { EMPTY, readEvents, step, type Chat, type Entry, type Usage } from "./stream";

// React Flow: loaded when Configure opens, not with the console
const FlowCanvas = lazy(() => import("./Flows").then((m) => ({ default: m.FlowCanvas })));
const Changes = lazy(() => import("@zm/blocks/canvas").then((m) => ({ default: m.Changes })));

type Mode = components["schemas"]["ConversationOut"]["mode"];

const MODES: Record<Mode, string> = { configure: "Configure", edit: "Edit" };
const LOST = "The connection dropped. This is what the conversation kept; the draft keeps every change the agent finished.";
const UNREAD = "The connection dropped, and the conversation couldn't be read back.";
const OFFLINE = "Can't reach Z-Matrix right now. Check your connection and try again.";
const CANVAS_TOP = 150; // px above the canvas: the console's header, the client's name and its tabs
const NOT_SENT = "Your message wasn't sent.";
const WAITING = "The connection dropped. Waiting for the agent's turn to end…";
const RETRY_MS = 1000; // a dropped turn's read-back: 1 s, 2 s, 4 s… up to MAX_RETRY_MS apart
const MAX_RETRY_MS = 30_000;

const sleep = (ms: number) => new Promise((done) => setTimeout(done, ms));

/** A read the API answered with an error. */
class ReadFailed extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}
/** Whose change it is and from where, for the question before it is undone. */
function madeBy(c: components["schemas"]["ChangeOut"], me: string | undefined): string {
  const who = me === undefined ? "" : c.author_owner_id === me ? "by you " : "by another owner ";
  return who + (c.tool.startsWith("mcp:") ? "over an assistant" : c.conversation_id !== null ? "in another conversation" : "outside a conversation");
}

/** A 4xx but 408 and 429 won't pass by reading again (a session gone, a conversation not found). */
const final = (e: unknown) => e instanceof ReadFailed && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 429;

const tokens = (u: Usage) =>
  `${formatNum(u.input_tokens + u.cache_creation_input_tokens)} in, ${formatNum(u.cache_read_input_tokens)} cached, ${formatNum(u.output_tokens)} out`;
// fetch rejects with a TypeError when there's no connection
const reason = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);

/** A button whose long text runs over lines instead of being cut. */
const WRAPS = { maw: "100%", h: "auto", py: 4, styles: { label: { whiteSpace: "normal", textAlign: "start", lineHeight: 1.4, height: "auto" } } } as const;

type Op = { op?: unknown; path?: unknown; value?: unknown };
const DID: Record<string, string> = { add: "Added", remove: "Removed", replace: "Changed", move: "Moved", copy: "Copied" };
/** A unit id as words: `sq_ft` → "sq ft" (issue 339). */
const unitWords = (u: unknown) => String(u).replaceAll("_", " ");

/** A patch's operation in words: `Added fields › fire_noc: Fire NOC`; a field's unit as `unit: sq ft` (issue 339). */
function inWords({ op, path, value }: Op): string {
  const where = String(path ?? "").split("/").filter((p) => p && !/^(\d+|-)$/.test(p)).join(" › ");
  const named = value && typeof value === "object" ? (value as Record<string, unknown>) : undefined;
  const what = named ? (named.label ?? named.name ?? named.id ?? named.key) : where.endsWith("› unit") ? unitWords(value) : value;
  const unit = typeof named?.unit === "string" ? `, unit: ${unitWords(named.unit)}` : "";
  return `${DID[String(op)] ?? "Changed"} ${where || "the whole draft"}${typeof what === "string" || typeof what === "number" || typeof what === "boolean" ? `: ${what}${unit}` : ""}`;
}

/** `onResend` sends an unanswered message again; null while a turn runs. `onGoOn` goes on past a
 * limit; null but on the last entry. */
function Line({
  entry,
  onOpen,
  onResend,
  onGoOn,
}: {
  entry: Entry;
  onOpen: (changeId: number) => void;
  onResend: ((text: string) => void) | null;
  onGoOn: (() => void) | null;
}) {
  switch (entry.kind) {
    case "owner":
    case "agent":
      return (
        <div>
          <Text size="xs" fw={600} ta={entry.kind === "owner" ? "end" : undefined}>
            {entry.kind === "owner" ? "You" : "Agent"}
          </Text>
          {entry.kind === "owner" ? (
            <Paper bg="var(--mantine-primary-color-light)" radius="lg" px="md" py="xs" ml={40} mt={4}>
              <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
                {entry.text}
              </Text>
            </Paper>
          ) : (
            <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
              {entry.text}
            </Text>
          )}
          {entry.kind === "owner" && entry.unanswered && (
            <Group gap="xs" mt={4}>
              <Text size="sm">Not answered, so the agent won't see it. Send it again?</Text>
              <Button variant="light" size="compact-sm" disabled={!onResend} onClick={() => onResend?.(entry.text)}>
                Send again
              </Button>
            </Group>
          )}
        </div>
      );
    case "change":
    case "undo":
      return (
        <Group gap="xs">
          {entry.kind === "undo" && <StatusPill tone="queued">Undone</StatusPill>}
          <Button variant="light" size="compact-sm" {...WRAPS} onClick={() => onOpen(entry.change_id)}>
            {entry.summary}
          </Button>
        </Group>
      );
    case "refusal":
      return (
        <Notice tone="warning" title="The agent declined this request">
          Nothing in it was applied{entry.category ? ` (${entry.category})` : ""}.
        </Notice>
      );
    case "error":
      return (
        <Notice tone={entry.go_on === undefined ? "error" : "warning"} title={entry.message}>
          {entry.go_on !== undefined && onGoOn && (
            <Button mt="sm" variant="default" onClick={onGoOn}>
              Go on
            </Button>
          )}
        </Notice>
      );
  }
}

/** `onTurn` hears when a turn starts and ends, so the client page's own Publish can wait for it.
 * `next` is the version a publish would create, for the Publish dialog (#43). With `applying`
 * (a change request's id, #46), a new conversation is started for that request: the agent hears
 * of it each turn, and every edit is linked to it. `actions` is where Undo, Preview and Publish go (the
 * page's header); left out, they go above the canvas, and null while the header isn't there yet. */
export function Dock({
  clientId,
  clientName,
  next,
  applying = null,
  onTurn,
  actions,
}: {
  clientId: string;
  clientName: string;
  next: number;
  applying?: string | null;
  onTurn?: (turning: boolean) => void;
  actions?: HTMLElement | null;
}) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const conversations = useQuery({
    queryKey: ["conversations", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/agent/conversations", path)),
  });
  const problems = useQuery({ queryKey: ["validate", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/validate", path)) });
  const [current, setCurrent] = useState<string | null>(null); // null: a new conversation, started by its first message
  const changes = useQuery({
    queryKey: ["changes", clientId],
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/changes", { params: { ...path.params, query: { limit: 500 } } })),
  });
  // this conversation's last change that stands, though the log above no longer reaches it (issue 534)
  const older = useQuery({
    queryKey: ["changes", clientId, "standing", current],
    enabled: current !== null,
    queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/changes", { params: { ...path.params, query: { limit: 1, standing_of: current } } })),
  });
  const draft = useQuery({ queryKey: ["draft", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft", path)) });
  // what the canvas marks changes against: by version, so a publish reads the new one
  const live = useQuery({ queryKey: ["live", clientId, next], queryFn: async () => (await must(api.GET("/owner/clients/{client_id}/draft/live", path))) ?? null, enabled: next > 1 });
  const [view, setView] = useState<View>({ level: "stages" });
  const [mentions, setMentions] = useState<Mention[]>([]); // picked on the canvas, named in the next message
  const [side, setSide] = useState(true);
  const box = useRef<HTMLTextAreaElement>(null);
  // the picker's choices (#40); the list is the one the new-client form already loaded
  const templates = useQuery({ queryKey: ["templates"], queryFn: () => must(api.GET("/owner/templates")) });
  const [asked, setAsked] = useState<number | null>(null); // a change of another session, before it is undone
  const showing = useRef<string | null>(null); // the same, for a read landing after the owner moved on
  const [mode, setMode] = useState<Mode>(applying ? "edit" : "configure"); // a request changes a live client
  // where the guided setup is (issue 689): none for a client nobody guides
  const setup = useQuery({ queryKey: ["setup", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/setup", path)), enabled: mode === "configure" });
  const request = useQuery({
    queryKey: ["review", applying],
    queryFn: () => must(api.GET("/owner/change-requests/{change_request_id}", { params: { path: { change_request_id: applying ?? "" } } })),
    enabled: applying !== null,
  });
  const [chat, setChat] = useState<Chat>(EMPTY);
  const [said, setSaid] = useState("");
  const [running, setRunning] = useState<string | null>(null); // a turn: "" thinking, else the tool it runs
  const [waiting, setWaiting] = useState(false); // its stream dropped: reading back until it ends
  const sending = useRef(false); // `running`, already set for a second click in the same render
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => void (mounted.current = false);
  }, []);
  const [busy, setBusy] = useState(false);
  const [shown, setShown] = useState<number | null>(null); // the change whose patch is open
  const [confirming, setConfirming] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  // the newest message sits at the bottom: keep it in view as the chat grows and as the change
  // summaries above it load or change height
  useEffect(() => {
    if (end.current) end.current.scrollTop = end.current.scrollHeight;
  }, [chat, running, changes.data, draft.data, live.data]);
  const ids = { invalid: useId(), turning: useId(), unchecked: useId(), assistant: useId() };

  const add = (entry: Entry) => setChat((c) => ({ ...c, open: false, entries: [...c.entries, entry] }));
  const refresh = () => Promise.all(["changes", "validate", "draft", "diff", "checks", "setup"].map((key) => queries.invalidateQueries({ queryKey: [key, clientId] })));
  const read = async (id: string): Promise<{ chat: Chat; running: boolean }> => {
    const conversation = { params: { path: { client_id: clientId, conversation_id: id } } };
    const { data: stored, error, response } = await api.GET("/owner/clients/{client_id}/agent/conversations/{conversation_id}", conversation);
    if (!stored) throw new ReadFailed(error?.detail ?? "Request failed", response.status);
    return { chat: { ...EMPTY, entries: stored.entries, usage: stored.usage, readBack: stored.read_back }, running: stored.running };
  };
  /** The conversation once no turn runs in it: what a dropped turn kept, all stored. Null if the dock
   * went away; rejects on an error reading again won't fix. */
  const settled = async (id: string): Promise<Chat | null> => {
    for (let wait = RETRY_MS; mounted.current; wait = Math.min(wait * 2, MAX_RETRY_MS)) {
      try {
        const stored = await read(id);
        if (!stored.running) return stored.chat;
      } catch (e) {
        if (final(e)) throw e;
        // offline, or the API is: read again
      }
      await sleep(wait);
    }
    return null;
  };

  async function open(id: string | null, as: Mode) {
    showing.current = id;
    setCurrent(id);
    setMode(as);
    setChat(EMPTY);
    if (!id) return;
    try {
      const { chat: stored } = await read(id);
      if (showing.current === id) setChat(stored);
    } catch (e) {
      if (showing.current === id) add({ kind: "error", message: reason(e, "Couldn't load this conversation.") });
    }
  }

  /** Sends the message box, or `again`: an unanswered message, the box left as it is. `goOn` allows
   * the client as many tokens again. */
  async function send(again?: string, goOn = false) {
    const typed = (again ?? said).trim();
    if (!typed || running !== null || sending.current) return;
    const text = again === undefined && mentions.length > 0 ? `${typed}\n\nAbout ${mentions.map((m) => m.about).join(", ")}.` : typed;
    sending.current = true;
    setRunning("");
    onTurn?.(true);
    let id = current;
    let streaming = false;
    try {
      if (!id) {
        const linked = applying ? { change_request_id: applying } : {};
        id = (await must(api.POST("/owner/clients/{client_id}/agent/conversations", { ...path, body: { mode, ...linked } }))).id;
        showing.current = id;
        setCurrent(id);
        void queries.invalidateQueries({ queryKey: ["conversations", clientId] });
      }
      const { data, error } = await api.POST("/owner/clients/{client_id}/agent/conversations/{conversation_id}/messages", {
        params: { path: { client_id: clientId, conversation_id: id } },
        // only when true: an older API refuses a field it doesn't know
        body: { text, ...(goOn && { go_on: true }) } as components["schemas"]["MessageIn"],
        parseAs: "stream",
      });
      if (!data) return add({ kind: "error", message: error?.detail ?? "Couldn't send the message." }); // 409: busy or crowded
      streaming = true;
      if (again === undefined) {
        setSaid("");
        setMentions([]);
      }
      setChat((c) => ({ ...c, open: false, readBack: false, entries: [...c.entries, { kind: "owner", text, unanswered: false }] }));
      let done = false;
      await readEvents(data, (event) => {
        done ||= event.event === "done";
        setChat((c) => step(c, event));
        setRunning(event.event === "tool_call" ? event.data.name : "");
        if (event.event === "change") void refresh();
      });
      if (!done) throw new Error("The stream ended before the turn did");
    } catch (e) {
      if (!id || !streaming) return add({ kind: "error", message: `${NOT_SENT} ${reason(e, OFFLINE)}` });
      // the turn may still be running and editing the draft: Send and Publish wait until it ends
      setWaiting(true);
      try {
        const stored = await settled(id);
        if (stored && showing.current === id) setChat({ ...stored, entries: [...stored.entries, { kind: "error", message: LOST }] });
      } catch (failed) {
        add({ kind: "error", message: `${UNREAD} ${reason(failed, OFFLINE)}` });
      }
    } finally {
      setWaiting(false);
      sending.current = false;
      setRunning(null);
      onTurn?.(false);
      void refresh();
    }
  }

  /** Past a limit: the message again if no reply to it was saved (the agent won't see it), else the rest of its turn. */
  const goOn = () => {
    const stopped = chat.entries.at(-1);
    if (stopped?.kind !== "error") return;
    const asked = chat.entries.findLast((e) => e.kind === "owner");
    void send(asked && !stopped.answered ? asked.text : "Go on.", stopped.go_on);
  };

  const undone = new Set((changes.data ?? []).flatMap((c) => (c.undoes === null ? [] : [c.undoes])));
  // this conversation's last change; without one, the draft's, once the owner has seen whose it is (issue 534)
  const standing = (changes.data ?? []).filter((c) => c.undoes === null && !undone.has(c.id));
  const own = current === null ? undefined : (standing.find((c) => c.conversation_id === current) ?? older.data?.[0]);
  const last = own ?? standing[0];
  const me = queries.getQueryData<OwnerMe>(["owner"])?.id;
  const asking = standing.find((c) => c.id === asked); // null once someone else undid it meanwhile
  async function undo(change_id: number) {
    setAsked(null);
    setBusy(true);
    try {
      const { error } = await api.POST("/owner/clients/{client_id}/draft/undo", { params: { ...path.params, query: { change_id } } });
      if (error) return add({ kind: "error", message: error.detail ?? "Couldn't undo." }); // 409: nothing to undo, or a published field
      // the undo route answers the draft: its change is the log's newest undo (another edit may have landed since)
      const rows = await must(api.GET("/owner/clients/{client_id}/draft/changes", { params: { ...path.params, query: { limit: 10 } } }));
      const row = rows.find((r) => r.undoes === change_id);
      if (row) add({ kind: "undo", change_id: row.id, summary: row.summary });
      await refresh();
    } catch (e) {
      add({ kind: "error", message: reason(e, OFFLINE) });
    } finally {
      setBusy(false);
    }
  }

  /** Writes a message for the owner to finish and send. */
  function write(message: string) {
    setSide(true);
    setSaid(message);
    setTimeout(() => box.current?.focus());
  }
  function mention(picked: Mention) {
    setMentions((m) => (m.some((x) => x.id === picked.id) ? m : [...m, picked]));
    setSide(true);
    setTimeout(() => box.current?.focus());
  }

  const rounds = mode === "configure" ? (setup.data ?? []) : [];
  // the assistant says when it reads answers back (`read_back`): only then is a button a yes to them (issue 689)
  const readBack = rounds.length > 0 && running === null && chat.readBack && chat.entries.at(-1)?.kind === "agent";
  const first = problems.data?.[0];
  const unchecked = problems.isError ? reason(problems.error, OFFLINE) : null;
  const diff = changes.data?.find((c) => c.id === shown);
  // edits an outside assistant made over /mcp (#179, #181): logged as `mcp:<tool>`, undone like any other
  const viaAssistant = (changes.data ?? []).filter((c) => c.tool.startsWith("mcp:")).slice(0, 20).reverse(); // the API sends newest first; shown oldest first, like the chat
  const turning = running !== null;
  // an empty draft (#40): nothing published, nothing changed; a configure session opens with the template picker
  const untouched = next === 1 && mode === "configure" && current === null && changes.data?.length === 0;
  // the request this dock applies, while the conversation shown is (or will be) its own
  const appliesTo = current === null ? applying : (conversations.data?.find((c) => c.id === current)?.change_request_id ?? null);
  const shownRequest = appliesTo !== null && appliesTo === applying ? request.data : undefined;

  const file = `${clientName.toLowerCase().replace(/[^a-z0-9]+/g, "-")}-workflow.json`;
  const bar = (
    <Group gap="xs">
      <Button variant="default" loading={busy} disabled={turning || !last || (current !== null && !own && older.isPending)} onClick={() => last && (own ? void undo(last.id) : setAsked(last.id))}>
        Undo last change
      </Button>
      {/* kept mounted: Compare opens a window of its own, and a click there closes this */}
      <Popover position="bottom-end" width={340} shadow="md" withinPortal={false} keepMounted>
        <Popover.Target>
          <Button variant="default" rightSection={<ChevronDown size={15} aria-hidden />}>
            Preview as
          </Button>
        </Popover.Target>
        <Popover.Dropdown>
          <PreviewPanel clientId={clientId} disabled={turning} />
        </Popover.Dropdown>
      </Popover>
      <Button
        disabled={turning || problems.isFetching || !problems.data || problems.data.length > 0 || unchecked !== null}
        aria-describedby={turning ? ids.turning : unchecked !== null ? ids.unchecked : first && ids.invalid}
        onClick={() => setConfirming(true)}
      >
        Publish
      </Button>
    </Group>
  );

  const panel = (
    <>
      <Stack gap="xs" px="md" py="xs" style={{ borderBottom: "1px solid var(--mantine-color-default-border)" }}>
        <Group justify="space-between" wrap="nowrap">
          <Group gap={8} wrap="nowrap">
            <Sparkles size={16} aria-hidden />
            <Title order={2} size="h5">
              Assistant
            </Title>
          </Group>
          <Group gap={4} wrap="nowrap">
            <SegmentedControl
              size="xs"
              aria-label="Mode"
              value={mode}
              disabled={turning}
              onChange={(m) => void open(null, m as Mode)}
              data={Object.entries(MODES).map(([value, label]) => ({ value, label }))}
            />
            <ActionIcon variant="subtle" color="gray" aria-label="Close the assistant" onClick={() => setSide(false)}>
              <PanelRightClose size={16} aria-hidden />
            </ActionIcon>
          </Group>
        </Group>
        <NativeSelect
          size="xs"
          aria-label="Conversation"
          value={current ?? ""}
          disabled={turning}
          onChange={(e) => {
            const picked = conversations.data?.find((c) => c.id === e.currentTarget.value);
            void open(picked?.id ?? null, picked?.mode ?? mode);
          }}
          data={[
            { value: "", label: "New conversation" },
            ...(conversations.data ?? []).map((c) => ({ value: c.id, label: `${timeText(c.started_at)} · ${MODES[c.mode]}` })),
          ]}
        />
        {mode === "configure" && setup.isError ? (
          <Group gap="xs" role="alert">
            <Text size="sm">Couldn't read where the setup is.</Text>
            <Button size="compact-sm" variant="default" loading={setup.isFetching} onClick={() => void setup.refetch()}>
              Retry
            </Button>
          </Group>
        ) : (
          rounds.length > 0 && <Rounds rounds={rounds} />
        )}
      </Stack>
      <ScrollArea flex={1} mih={160} type="auto" scrollbars="y" px="md" viewportRef={end} viewportProps={{ tabIndex: 0, role: "region", "aria-label": "Conversation and changes" }}>
        <Stack gap="md" py="md">
          {/* what the draft holds first, the conversation last: new messages land right above the composer, like any chat */}
          {draft.data && live.data && (
            <Suspense>
              <Changes before={live.data.workflow} after={draft.data.workflow} since={`since v${live.data.version}`} view={view} onView={setView} />
            </Suspense>
          )}
          {viaAssistant.length > 0 && (
            <Stack gap={4}>
              <Text size="sm" fw={600} id={ids.assistant}>
                Via assistant
              </Text>
              <Group gap="xs" role="list" aria-labelledby={ids.assistant}>
                {viaAssistant.map((c) => (
                  <Group key={c.id} gap={4} role="listitem" maw="100%">
                    {undone.has(c.id) && <StatusPill tone="queued">Undone</StatusPill>}
                    <Button variant="light" size="compact-sm" {...WRAPS} onClick={() => setShown(c.id)}>
                      {c.summary}
                    </Button>
                  </Group>
                ))}
              </Group>
            </Stack>
          )}
          <Stack gap="sm" role="log" aria-live="polite" aria-label="Chat">
            {chat.entries.length === 0 && <Text size="sm">Describe the client's process, or what to change; the agent edits the draft. Pick a step on the canvas to point at it.</Text>}
            {untouched && chat.entries.length === 0 && (templates.data?.length ?? 0) > 0 && (
              <Group gap="xs" role="group" aria-label="Start from a template">
                <Text size="sm">Or start from a template:</Text>
                {templates.data?.map((t) => (
                  <Button key={t.key} size="xs" variant="default" disabled={turning} onClick={() => void send(`Start from the ${t.name} template (${t.key}).`)}>
                    {t.name}
                  </Button>
                ))}
              </Group>
            )}
            {chat.entries.map((entry, i) => (
              <Line
                key={"change_id" in entry ? `change-${entry.change_id}` : i}
                entry={entry}
                onOpen={setShown}
                onResend={turning ? null : (text) => void send(text)}
                onGoOn={turning || i < chat.entries.length - 1 ? null : goOn}
              />
            ))}
          </Stack>
          {readBack && (
            <Group gap="xs" role="group" aria-label="Answer the read-back">
              <Button size="xs" onClick={() => void send("Yes, save it.")}>
                Yes, save it
              </Button>
              <Button size="xs" variant="default" onClick={() => write("Change this: ")}>
                Change something
              </Button>
            </Group>
          )}
          {turning && (
            <Group gap="xs" role="status">
              <Loader size="xs" aria-hidden />
              <Text size="sm">{waiting ? WAITING : running ? `Running ${running}…` : "The agent is working…"}</Text>
            </Group>
          )}
        </Stack>
      </ScrollArea>
      {chat.budget && chat.budget.used >= 0.8 * chat.budget.limit && (
        <Notice tone="warning" title={`The assistant has used ${Math.floor((100 * chat.budget.used) / chat.budget.limit)}% of the tokens set aside for this client.`}>
          <Text size="sm">At the limit it stops and asks you whether to go on.</Text>
        </Notice>
      )}
      <Composer ref={box} label="Message" placeholder="Describe a change" value={said} onChange={setSaid} mentions={mentions} onMentions={setMentions} busy={turning} onSend={() => void send()} />
      <Text size="xs" c="dimmed" px="md" pb="xs">
        Tokens: {chat.last && `last turn ${tokens(chat.last)}; `}this conversation {tokens(chat.usage)}.
      </Text>
    </>
  );

  return (
    <Stack gap="xs">
      {actions ? createPortal(bar, actions) : actions === undefined && <Group justify="flex-end">{bar}</Group>}
      {shownRequest && (
        <Notice tone="warning" title={`Applying change request: ${shownRequest.summary}`}>
          <Text size="sm">
            {shownRequest.note ? `The client admin's note: ${shownRequest.note} ` : ""}Ask the agent to apply it; each of its edits is linked to
            the request. Approve it under Change requests once the edits are right, then publish.
          </Text>
        </Notice>
      )}
      {turning && (
        <Text id={ids.turning} size="sm">
          Publish waits until the agent's turn ends.
        </Text>
      )}
      {unchecked !== null && (
        <Text id={ids.unchecked} size="sm">
          Couldn't check the draft, so it can't be published yet. {unchecked}
        </Text>
      )}
      {first && (
        <Text id={ids.invalid} size="sm">
          The draft can't be published yet: <Code>{first.path}</Code> {first.message}
        </Text>
      )}

      <Workbench top={CANVAS_TOP} sideLabel="Assistant" side={side && panel}>
        {draft.isError ? (
          <Notice tone="error" title="Couldn't load the draft.">
            <Button mt="sm" variant="default" onClick={() => void draft.refetch()}>
              Retry
            </Button>
          </Notice>
        ) : (
          draft.data && (
            <Suspense fallback={<Loader m="xl" aria-label="Loading the canvas" />}>
              <FlowCanvas
                draft={draft.data.workflow}
                live={live.data ?? null}
                file={file}
                view={view}
                onView={setView}
                onAsk={write}
                onMention={mention}
                onOpenSide={side ? undefined : () => setSide(true)}
              />
            </Suspense>
          )
        )}
      </Workbench>

      <Modal opened={shown !== null} onClose={() => setShown(null)} title={diff ? `${diff.tool.startsWith("mcp:") ? "Via assistant: " : ""}${diff.summary}` : "Change"}>
        {diff ? (
          <Stack gap="sm">
            <List size="sm">
              {diff.patch.map((op, i) => (
                <List.Item key={i}>{inWords(op)}</List.Item>
              ))}
            </List>
            <details>
              <summary>Technical details</summary>
              <Code block>{JSON.stringify(diff.patch, null, 2)}</Code>
            </details>
          </Stack>
        ) : (
          <Text size="sm">This change isn't among the latest 500.</Text>
        )}
      </Modal>
      <Modal opened={asking !== undefined} onClose={() => setAsked(null)} title="Undo a change made elsewhere?" closeButtonProps={{ "aria-label": "Close" }}>
        {asking && (
          <Stack gap="md">
            <Text size="sm">
              {`This conversation has nothing to undo. The draft's last change is "${asking.summary}", made ${madeBy(asking, me)} at ${timeText(asking.at)}.`}
            </Text>
            <Group justify="flex-end" gap="xs">
              <Button variant="default" onClick={() => setAsked(null)}>
                Keep it
              </Button>
              <Button onClick={() => void undo(asking.id)}>Undo this change</Button>
            </Group>
          </Stack>
        )}
      </Modal>
      <PublishDialog clientId={clientId} clientName={clientName} next={next} opened={confirming} onClose={() => setConfirming(false)} />
    </Stack>
  );
}
