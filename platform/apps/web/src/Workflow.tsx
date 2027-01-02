// `/app/admin/workflow`: the client admin sees every flow as it runs, on the canvas, and asks for a change: our assistant
// (or their own Claude, Assistants.tsx) draws it on a private copy, they look at it, then send it as a change request.
// Nothing here touches the live workflow. `?request=<id>` draws one they sent.
import { ActionIcon, Anchor, Button, Group, Loader, Modal, Paper, ScrollArea, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import type { Mention, View } from "@zm/blocks/canvas";
import { Composer, Notice, notifyError, PageHeader, StatusPill, Workbench } from "@zm/ui";
import { Bot, Download, PanelRightClose, PanelRightOpen, Sparkles } from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { STATUS, statusText } from "./ChangeRequests";
import { must } from "./People";
import { api } from "./session";

// React Flow: loaded when this page opens, not with the other admin pages
const FlowView = lazy(() => import("@zm/blocks/canvas").then((m) => ({ default: m.FlowView })));
const Changes = lazy(() => import("@zm/blocks/canvas").then((m) => ({ default: m.Changes })));

type Said = components["schemas"]["AskIn"]["messages"][number];
/** A message as shown; `about` is what was pointed at, which only the assistant reads. */
type Turn = Said & { about?: string };

const KEY = ["admin-workflow"];
const TOP = 176; // px above the canvas: the app's header and the page's
const MOST = 19; // messages sent along: the API takes 20
const LONGEST = 4000;
const ASIDE = { borderTop: "1px solid var(--mantine-color-default-border)" };
const words = (e: unknown, fallback: string) => (e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : fallback);

/** The conversation as the API takes it: the latest messages, one of the admin's first. */
function history(turns: Turn[]): Said[] {
  const last = turns.slice(-MOST);
  return last.slice(last.findIndex((t) => t.who === "me")).map(({ who, text, about }) => ({ who, text: `${text}${about ?? ""}`.slice(0, LONGEST) }));
}

export function Workflow() {
  const [params] = useSearchParams();
  const request = params.get("request");
  return request ? <Requested key={request} id={request} /> : <Live />;
}

function Live() {
  const queries = useQueryClient();
  const navigate = useNavigate();
  const workflow = useQuery({ queryKey: KEY, queryFn: () => must(api.GET("/app/admin/workflow")) });
  const [view, setView] = useState<View>({ level: "stages" });
  const [side, setSide] = useState(true);
  const [turns, setTurns] = useState<Turn[]>([]); // kept by this page only: the drawn change is what's stored
  const [text, setText] = useState("");
  const [mentions, setMentions] = useState<Mention[]>([]);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState<"ask" | "send" | "discard" | null>(null);
  const [sent, setSent] = useState(false);
  const [discarding, setDiscarding] = useState(false);
  const box = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [turns, busy]);

  if (workflow.isPending) return <Loader aria-label="Loading your workflow" />;
  if (!workflow.data) {
    return (
      <>
        <PageHeader title="Workflow" />
        <Notice tone="warning" title={words(workflow.error, "Couldn't load your workflow.")}>
          <Button mt="sm" variant="default" onClick={() => void workflow.refetch()}>
            Retry
          </Button>
        </Notice>
      </>
    );
  }
  const { version, published_at, workflow: live, changed } = workflow.data;
  const shown = changed?.workflow ?? live;
  const write = (message: string) => {
    setSide(true);
    setText(message);
    setTimeout(() => box.current?.focus());
  };

  async function ask() {
    const typed = text.trim();
    if (!typed || busy) return;
    const asked = mentions;
    const about = asked.length > 0 ? `\n\nAbout ${asked.map((m) => m.about).join(", ")}.` : undefined;
    const next: Turn[] = [...turns, { who: "me", text: typed, about }];
    setTurns(next);
    setText("");
    setMentions([]);
    setSent(false);
    setBusy("ask");
    try {
      const { reply, ...found } = await must(api.POST("/app/admin/workflow/ask", { body: { messages: history(next) } }));
      queries.setQueryData(KEY, found);
      setTurns([...next, { who: "assistant", text: reply }]);
    } catch (e) {
      notifyError(words(e, "Couldn't reach the assistant. Try again."));
      setTurns(next.slice(0, -1)); // not answered: back in the box, to send again
      setText(typed);
      setMentions(asked);
      void workflow.refetch(); // it may have drawn some of it
    } finally {
      setBusy(null);
    }
  }

  async function send() {
    setBusy("send");
    try {
      await must(api.POST("/app/admin/workflow/send", { body: { note: note.trim() || null } }));
      setTurns([]);
      setNote("");
      setView({ level: view.level });
      setSent(true);
      void queries.invalidateQueries({ queryKey: ["change-requests"] });
    } catch (e) {
      notifyError(words(e, "Couldn't send it. Try again."));
    } finally {
      await workflow.refetch();
      setBusy(null);
    }
  }

  async function discard() {
    setDiscarding(false);
    setBusy("discard");
    try {
      const { error } = await api.DELETE("/app/admin/workflow/changes"); // a 204 has no body, so not `must`
      if (error) throw new Error(error.detail ?? "Request failed");
      setTurns([]);
      setView({ level: view.level });
    } catch (e) {
      notifyError(words(e, "Couldn't throw the changes away. Try again."));
    } finally {
      await workflow.refetch();
      setBusy(null);
    }
  }

  const first = (live.flows as { stages?: { name?: string }[] }[] | undefined)?.flatMap((f) => f.stages ?? [])[0]?.name;
  const panel = (
    <>
      <Group justify="space-between" wrap="nowrap" px="md" py="xs" style={{ borderBottom: ASIDE.borderTop }}>
        <Group gap={8} wrap="nowrap">
          <Sparkles size={16} aria-hidden />
          <Title order={2} size="h5">
            Ask for a change
          </Title>
        </Group>
        <ActionIcon variant="subtle" color="gray" aria-label="Close the assistant" onClick={() => setSide(false)}>
          <PanelRightClose size={16} aria-hidden />
        </ActionIcon>
      </Group>
      <ScrollArea flex={1} mih={160} type="auto" scrollbars="y" px="md" viewportRef={log} viewportProps={{ tabIndex: 0, role: "region", "aria-label": "Conversation and changes" }}>
        <Stack gap="md" py="md">
          {sent && (
            <Paper withBorder radius="lg" p="md" role="status">
              <StatusPill tone={STATUS.submitted[0]}>{STATUS.submitted[1]}</StatusPill>
              <Text size="sm" mt="xs">
                We have your change. Follow it on{" "}
                <Anchor component={Link} to="/app/admin/change-requests" size="sm" underline="always">
                  Change requests
                </Anchor>
                . Your live workflow stays as it is until we publish it.
              </Text>
            </Paper>
          )}
          <Stack gap="md" role="log" aria-live="polite" aria-label="Chat">
            {turns.length === 0 && !changed && !sent && (
              <>
                <Text size="sm">
                  Say what should be different, or pick a step on the canvas to point at it. You see the new flow here first, then send it to us to review. Your live
                  workflow doesn't change until we publish it.
                </Text>
                <Button variant="light" size="sm" style={{ alignSelf: "flex-start" }} onClick={() => write(`After ${first ?? "the first stage"}, add a step where someone checks the documents again.`)}>
                  Use an example
                </Button>
                <Paper withBorder radius="lg" p="md">
                  <Group wrap="nowrap" align="flex-start">
                    <Bot size={20} strokeWidth={1.6} aria-hidden />
                    <Stack gap={6} align="flex-start">
                      <Text size="sm">Already use Claude? Connect it and ask from there instead.</Text>
                      <Button size="compact-sm" variant="default" onClick={() => void navigate("/app/admin/assistants")}>
                        Connect Claude
                      </Button>
                    </Stack>
                  </Group>
                </Paper>
              </>
            )}
            {turns.map((t, i) =>
              t.who === "me" ? (
                <Paper key={i} bg="var(--mantine-primary-color-light)" radius="lg" px="md" py="xs" ml={40}>
                  <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
                    {t.text}
                  </Text>
                </Paper>
              ) : (
                <Text key={i} size="sm" style={{ whiteSpace: "pre-wrap" }}>
                  {t.text}
                </Text>
              ),
            )}
          </Stack>
          {busy === "ask" && (
            <Group gap="xs" role="status">
              <Loader size="xs" aria-hidden />
              <Text size="sm">Drawing your change. It can take a minute.</Text>
            </Group>
          )}
          {changed && (
            <Suspense>
              <Changes before={live} after={changed.workflow} since="not sent yet" view={view} onView={setView} />
            </Suspense>
          )}
          {changed && changed.problems.length > 0 && (
            <Notice tone="error" title="It can't be sent like this">
              {changed.problems.map((p) => (
                <Text key={`${p.path} ${p.message}`} size="sm">
                  {p.message}
                </Text>
              ))}
            </Notice>
          )}
        </Stack>
      </ScrollArea>
      {changed && (
        <Stack gap="xs" p="md" style={ASIDE}>
          <Textarea label="Note for the reviewer" description="Why you need it (optional)" value={note} onChange={(e) => setNote(e.currentTarget.value)} autosize minRows={1} maxRows={5} maxLength={2000} />
          <Group grow gap="xs">
            <Button loading={busy === "send"} disabled={busy !== null || changed.problems.length > 0} onClick={() => void send()}>
              Send for review
            </Button>
            <Button variant="default" loading={busy === "discard"} disabled={busy !== null} onClick={() => setDiscarding(true)}>
              Start over
            </Button>
          </Group>
        </Stack>
      )}
      <Composer ref={box} label="What should change?" placeholder={changed ? "Change something else" : "What should change?"} value={text} onChange={setText} mentions={mentions} onMentions={setMentions} busy={busy === "ask"} onSend={() => void ask()} />
    </>
  );

  return (
    <>
      <PageHeader
        title="Workflow"
        description={`How your work moves today. Version ${version}, live since ${new Date(published_at).toLocaleDateString(undefined, { dateStyle: "long" })}.`}
        actions={
          <Button variant="default" leftSection={<Download size={15} aria-hidden />} onClick={() => void import("@zm/blocks/canvas").then((m) => m.downloadJson(shown, changed ? "workflow-with-my-changes.json" : `workflow-v${version}.json`))}>
            Download JSON
          </Button>
        }
      />
      <Workbench top={TOP} sideLabel="Ask for a change" side={side && panel}>
        <Suspense fallback={<Loader m="xl" aria-label="Loading the canvas" />}>
          <FlowView
            doc={shown}
            against={changed ? live : undefined}
            view={view}
            onView={setView}
            askLabel="Ask for a change here"
            onAsk={(m) => {
              setMentions((all) => (all.some((x) => x.id === m.id) ? all : [...all, m]));
              setSide(true);
              setTimeout(() => box.current?.focus());
            }}
            tools={
              !side && (
                <ActionIcon variant="default" size="lg" radius="md" aria-label="Ask for a change" onClick={() => setSide(true)}>
                  <PanelRightOpen size={17} strokeWidth={1.8} aria-hidden />
                </ActionIcon>
              )
            }
          />
        </Suspense>
      </Workbench>
      <Modal opened={discarding} onClose={() => setDiscarding(false)} title="Throw these changes away?">
        <Stack>
          <Text size="sm">The canvas goes back to your live workflow. What you already sent stays sent.</Text>
          <Group justify="flex-end" gap="xs">
            <Button variant="default" onClick={() => setDiscarding(false)}>
              Keep them
            </Button>
            <Button onClick={() => void discard()}>Throw away</Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

/** A changed flow as it was sent, over the version it was drawn on. */
function Requested({ id }: { id: string }) {
  const navigate = useNavigate();
  const path = { params: { path: { change_request_id: id } } };
  const request = useQuery({ queryKey: ["change-request", id], queryFn: () => must(api.GET("/app/admin/change-requests/{change_request_id}", path)) });
  const drawn = useQuery({ queryKey: ["change-request", id, "workflow"], queryFn: () => must(api.GET("/app/admin/change-requests/{change_request_id}/workflow", path)) });
  const [view, setView] = useState<View>({ level: "stages" });
  const header = (description?: string) => (
    <PageHeader
      title="Requested change"
      description={description}
      actions={request.data && <StatusPill tone={STATUS[request.data.status][0]}>{statusText(request.data)}</StatusPill>}
      onBack={() => void navigate("/app/admin/change-requests")}
      backLabel="Back to change requests"
    />
  );
  if (request.isPending || drawn.isPending) return <Loader aria-label="Loading the request" />;
  if (!request.data || !drawn.data) {
    return (
      <>
        {header()}
        <Notice tone="warning" title={words(request.error ?? drawn.error, "Couldn't load this request.")} />
      </>
    );
  }
  const { before, after, version } = drawn.data;
  return (
    <>
      {header(`Sent ${new Date(request.data.created_at).toLocaleDateString(undefined, { dateStyle: "long" })}, drawn on version ${version}.`)}
      <Workbench
        top={TOP}
        sideLabel="Request"
        side={
          <ScrollArea flex={1} type="auto" scrollbars="y" px="md" viewportProps={{ tabIndex: 0, role: "region", "aria-label": "About the request" }}>
            <Stack gap="lg" py="md">
              {[
                ["Your note", request.data.note],
                ["Our answer", request.data.review_note],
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
              <Suspense>
                <Changes before={before} after={after} since="asked for" view={view} onView={setView} />
              </Suspense>
            </Stack>
          </ScrollArea>
        }
      >
        <Suspense fallback={<Loader m="xl" aria-label="Loading the canvas" />}>
          <FlowView doc={after} against={before} file="requested-workflow.json" view={view} onView={setView} />
        </Suspense>
      </Workbench>
    </>
  );
}
