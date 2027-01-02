import { Anchor, Badge, Button, Group, Menu, Modal, Stack, Text, Textarea, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { notifyError, notifyInfo, RepairDialog, StageTracker, StatusPill, TONE_COLORS } from "@zm/ui";
import { lazy, Suspense, useState } from "react";
import { Link } from "react-router";
import { useBlocksApi } from "../../src/api";
import { businessStatuses, CaseCode, type CaseDetail, fieldOf, FieldValue, flowOf, HiddenValue, isHidden, PriorityMark, rejectedText, runsOf, startFieldText, STATUS, trackerStages, WithCase } from "../../src/cases";
import { FieldHistory } from "../../src/FieldHistory";
import { PlainInput } from "../../src/PlainInput";
import type { BlockProps } from "../../src/registry";

// what few cases need, in the page's on-demand chunk (the initial JS budget): the Start menu of a flow with
// start rules (issue 394), closing (issue 526), its priority (issue 558), archiving and an archived case's notice
// (issue 555), going on without a late team (issue 775)
const StartMenu = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.StartMenu })));
const CloseCase = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.CloseCase })));
const GoOn = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.GoOn })));
const ArchiveCase = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.ArchiveCase })));
const SetPriority = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.SetPriority })));
const Overwritten = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.Overwritten }))); // issue 644
const Archived = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.Archived })));
const CaseApprovals = lazy(() => import("../../src/onDemand").then((m) => ({ default: m.CaseApprovals })));

/** `props` as manifest.json allows them (the renderer has already validated them). */
type Props = { title_field?: string; fields?: string[] };

type Action = "move" | "skip" | "step" | "reopen";
const ACTIONS: Record<Action, string> = { move: "Move to stage", skip: "Skip stage", step: "Reopen a step", reopen: "Reopen" };

/** repair a case (move it to a stage, skip a running stage, reopen one step (issue 550), reopen a closed or rejected case) behind a confirmation
 * that lists what will be cancelled and asks for a reason; offered when the API says `can_repair`. */
function Repair({ c }: { c: CaseDetail }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [action, setAction] = useState<Action | null>(null);
  const [stage, setStage] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const steps = useQuery({
    queryKey: ["app", "case", c.code, "repair", "steps"],
    enabled: action === "step",
    retry: false,
    queryFn: async () => {
      const { data, error } = await api.GET("/app/cases/{code}/repair/steps", { params: { path: { code: c.code } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't read this case's steps.");
      return data;
    },
  });
  // a step is sent with its stage; `stage` holds what was picked, a step's key or a stage's
  const target = action === "step" ? { stage: steps.data?.find((s) => s.step === stage)?.stage ?? "", step: stage } : { stage: stage ?? "" };
  const none = action === "step" && steps.data?.length === 0 ? "No step can be reopened on its own now. Move the case to a stage instead." : undefined;
  // skip needs a running stage; move and reopen take any
  const stages = action === "step" ? (steps.data ?? []).map((s) => ({ value: s.step, label: `${s.name} (${s.stage_name})` })) : c.stages.filter((s) => action !== "skip" || s.state === "open").map((s) => ({ value: s.key, label: s.name }));
  const preview = useQuery({
    queryKey: ["app", "case", c.code, "repair", action, stage],
    enabled: action !== null && stage !== null,
    retry: false,
    queryFn: async () => {
      if (!action || !stage) throw new Error("nothing picked");
      const { data, error } = await api.GET("/app/cases/{code}/repair/preview", { params: { path: { code: c.code }, query: { action, ...target } } });
      if (!data) throw new Error(error?.detail ?? "Couldn't check this repair.");
      return data;
    },
  });
  const close = () => {
    setAction(null);
    setStage(null);
    setRefused(undefined);
  };
  const send = async (reason: string) => {
    if (!action || !stage || sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const { data, error } = await api.POST("/app/cases/{code}/repair", { params: { path: { code: c.code } }, body: { action, ...target, reason } });
      if (!data) {
        const message = error?.detail ?? "Couldn't repair this case.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo("Repaired", `${c.code}: ${ACTIONS[action].toLowerCase()} done.`);
      close();
      await Promise.all([queries.invalidateQueries({ queryKey: ["app", "case"] }), queries.invalidateQueries({ queryKey: ["app", "tasks"] }), queries.invalidateQueries({ queryKey: ["app", "cases"] })]);
    } finally {
      setSending(false);
    }
  };
  const pick = (a: Action) => {
    setAction(a);
    setStage(null);
  };
  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <Button variant="default" size="compact-sm">
            Repair
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          {c.status === "open" && <Menu.Item onClick={() => pick("move")}>{ACTIONS.move}</Menu.Item>}
          {c.status === "open" && <Menu.Item onClick={() => pick("skip")}>{ACTIONS.skip}</Menu.Item>}
          {c.status === "open" && !c.on_hold && <Menu.Item onClick={() => pick("step")}>{ACTIONS.step}</Menu.Item>}
          {(c.status === "closed" || c.status === "rejected") && <Menu.Item onClick={() => pick("reopen")}>{ACTIONS.reopen}</Menu.Item>}
        </Menu.Dropdown>
      </Menu>
      <RepairDialog
        opened={action !== null}
        onClose={close}
        title={action ? `${ACTIONS[action]}: ${c.code}` : "Repair"}
        stages={stages}
        picks={action === "step" ? "Step" : "Stage"}
        stage={stage}
        onStage={setStage}
        preview={preview.data}
        previewLoading={preview.isFetching}
        error={refused ?? none ?? (steps.isError ? steps.error.message : preview.isError ? preview.error.message : undefined)}
        busy={sending}
        onConfirm={(reason) => void send(reason)}
      />
    </>
  );
}

/** withdraw (behind a reason), hold or resume an open case (issue 220) and close it, or its clean-up, for good
 * (issue 526), or archive it (issue 555), as the flow's `controls` allow, and set its priority (issue 558): offered when
 * the API says `can_withdraw`, `can_hold`, `can_close`, `can_archive` or `can_set_priority`. */
function Controls({ c }: { c: CaseDetail }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [withdrawing, setWithdrawing] = useState(false);
  const [closing, setClosing] = useState(false);
  const [archiving, setArchiving] = useState(false);
  const [rating, setRating] = useState(false);
  const [reason, setReason] = useState("");
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  const open = c.status === "open";
  const canHold = open && c.can_hold;
  const canWithdraw = open && c.can_withdraw;
  const canClose = (open || c.status === "closing") && c.can_close;
  if (!canHold && !canWithdraw && !canClose && !c.can_archive && !c.can_set_priority) return null;
  const refresh = () => Promise.all(["case", "tasks", "cases"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
  const post = async (path: "withdraw" | "hold" | "resume", body: { reason?: string }) => {
    if (sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const params = { path: { code: c.code } };
      const { data, error } =
        path === "withdraw"
          ? await api.POST("/app/cases/{code}/withdraw", { params, body })
          : path === "hold"
            ? await api.POST("/app/cases/{code}/hold", { params, body })
            : await api.POST("/app/cases/{code}/resume", { params, body });
      if (!data) {
        const message = error?.detail ?? "Couldn't change this case.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo(path === "withdraw" ? "Withdrawn" : path === "hold" ? "On hold" : "Resumed", c.code);
      setWithdrawing(false);
      await refresh();
    } finally {
      setSending(false);
    }
  };
  const close = () => {
    setWithdrawing(false);
    setReason("");
    setRefused(undefined);
  };
  const needsReason = c.withdraw_reason_required && !reason.trim();
  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <Button variant="default" size="compact-sm">
            Case
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          {c.can_set_priority && <Menu.Item onClick={() => setRating(true)}>Set priority</Menu.Item>}
          {canHold && (
            <Menu.Item onClick={() => void post(c.on_hold ? "resume" : "hold", {})}>{c.on_hold ? "Resume" : "Put on hold"}</Menu.Item>
          )}
          {canWithdraw && <Menu.Item onClick={() => setWithdrawing(true)}>Withdraw</Menu.Item>}
          {canClose && <Menu.Item onClick={() => setClosing(true)}>Close case</Menu.Item>}
          {c.can_archive && <Menu.Item onClick={() => setArchiving(true)}>Archive</Menu.Item>}
        </Menu.Dropdown>
      </Menu>
      {rating && (
        <Suspense fallback={null}>
          <SetPriority c={c} onClose={() => setRating(false)} />
        </Suspense>
      )}
      {closing && (
        <Suspense fallback={null}>
          <CloseCase c={c} onClose={() => setClosing(false)} />
        </Suspense>
      )}
      {archiving && (
        <Suspense fallback={null}>
          <ArchiveCase c={c} onClose={() => setArchiving(false)} />
        </Suspense>
      )}
      <Modal opened={withdrawing} onClose={close} title={`Withdraw: ${c.code}`}>
        <Stack gap="sm">
          <Text size="sm">Every open task of this case goes, and the case ends as withdrawn.</Text>
          <Textarea
            label="Reason"
            required={c.withdraw_reason_required}
            value={reason}
            onChange={(e) => setReason(e.currentTarget.value)}
            error={refused}
          />
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button color={TONE_COLORS.error} disabled={needsReason} loading={sending} onClick={() => void post("withdraw", reason.trim() ? { reason: reason.trim() } : {})}>
              Withdraw
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

type Receivable = CaseDetail["receivable"][number];

/** mark an event from outside received by hand (issue 244): the fallback when the other system's
 * webhook doesn't come; offered for the events the API lists in `receivable`. */
function Received({ c }: { c: CaseDetail }) {
  const api = useBlocksApi();
  const queries = useQueryClient();
  const [event, setEvent] = useState<Receivable | null>(null);
  const [values, setValues] = useState<Record<string, unknown>>({});
  const [sending, setSending] = useState(false);
  const [refused, setRefused] = useState<string | undefined>();
  if (c.status !== "open" || c.receivable.length === 0) return null;
  const close = () => {
    setEvent(null);
    setValues({});
    setRefused(undefined);
  };
  const send = async () => {
    if (!event || sending) return;
    setSending(true);
    setRefused(undefined);
    try {
      const body = { values: Object.fromEntries(Object.entries(values).filter(([, v]) => v !== undefined)) } as { values: Record<string, never> };
      const { data, error } = await api.POST("/app/cases/{code}/events/{key}", { params: { path: { code: c.code, key: event.key } }, body });
      if (!data) {
        const message = error?.detail ?? "Couldn't mark this received.";
        setRefused(message);
        notifyError(message);
        return;
      }
      notifyInfo("Marked received", `${c.code}: ${event.label}`);
      close();
      await Promise.all(["case", "tasks", "cases"].map((k) => queries.invalidateQueries({ queryKey: ["app", k] })));
    } finally {
      setSending(false);
    }
  };
  return (
    <>
      <Menu position="bottom-end">
        <Menu.Target>
          <Button variant="default" size="compact-sm">
            Mark received
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          {c.receivable.map((e) => (
            <Menu.Item key={e.key} onClick={() => setEvent(e)}>
              {e.label}
            </Menu.Item>
          ))}
        </Menu.Dropdown>
      </Menu>
      <Modal opened={event !== null} onClose={close} title={event ? `${event.label}: ${c.code}` : ""}>
        <Stack gap="sm">
          <Text size="sm">Records it as received now, as you, and moves on the step waiting for it.</Text>
          {event?.fields.map((f) => <PlainInput key={f.key} f={f} value={values[f.key]} set={(v) => setValues((was) => ({ ...was, [f.key]: v }))} />)}
          {refused && (
            <Text size="sm" c="red">
              {refused}
            </Text>
          )}
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Cancel
            </Button>
            <Button loading={sending} onClick={() => void send()}>
              Mark received
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  );
}

/** Issue 261: a stage waiting to start, or (a rule step's job) a stage continuing; stuck once its
 * job failed every retry. */
function startingText(s: CaseDetail["starting"][number]): string {
  if (s.step) return s.stuck ? `${s.step} couldn't run: waiting for an admin to retry it` : `Continuing ${s.name}…`;
  return s.stuck ? `${s.name} couldn't start: waiting for an admin to retry it` : `Moving to ${s.name}…`;
}

const RESULT = { completed: "completed", rejected: "rejected", withdrawn: "withdrawn" } as const;

/** the cases a case opened and the one that opened it (issue 223), each a link to its page */
function Linked({ c }: { c: CaseDetail }) {
  const to = (code: string) => `/app/cases/${encodeURIComponent(code)}`;
  if (!c.started_from && c.linked.length === 0) return null;
  return (
    <Stack gap={2}>
      {c.started_from && (
        <Text size="sm">
          Started from{" "}
          <Anchor component={Link} to={to(c.started_from.code)}>
            {c.started_from.code}
          </Anchor>
          {c.started_from.archived && " (archived)"}
        </Text>
      )}
      {c.linked.map((l) => (
        <Text key={`${l.step}-${l.id}`} size="sm">
          Opened{" "}
          <Anchor component={Link} to={to(l.code)}>
            {l.code}
          </Anchor>{" "}
          <Text component="span" size="sm" c="dimmed">
            {l.result ? RESULT[l.result] : "in progress"}
            {l.archived && ", archived"}
          </Text>
        </Text>
      ))}
    </Stack>
  );
}

/** case_header v1 (S1-25, #92): code, title, status, header fields (any field of the flow, issue 462) and the full
 * stage tracker,
 * and the stages the case is moving to (issue 261). */
export function CaseHeader({ props, ui, page }: BlockProps) {
  const { title_field, fields = [] } = props as Props;
  const flow = flowOf(ui, page.flow);
  return (
    <WithCase ui={ui} page={page}>
      {(c, label) => {
        const named = title_field ? c.fields[title_field] : undefined;
        const [tone, status] = STATUS[c.status];
        const rejected = c.status === "rejected" ? c.events.findLast((e) => e.kind === "rejected") : undefined;
        return (
          <Stack gap="sm">
            <Group gap="xs">
              <CaseCode code={c.code} business={c.business_code} />
              <StatusPill tone={tone}>{status}</StatusPill>
              <PriorityMark level={c.priority} />
              {businessStatuses(c, flow).map((x) => (
                <Badge key={x} variant="light" color="gray" aria-label={`Business status: ${x}`}>
                  {x}
                </Badge>
              ))}
              {c.on_hold && (
                <Badge variant="light" color={TONE_COLORS.warning}>
                  On hold
                </Badge>
              )}
              {c.can_repair && c.status !== "closing" && <Repair c={c} />}
              <Received c={c} />
              {c.go_on.length > 0 && (
                <Suspense fallback={null}>
                  <GoOn c={c} />
                </Suspense>
              )}
              {c.start_rules && c.status === "open" && !c.on_hold && (
                <Suspense fallback={null}>
                  <StartMenu c={c} />
                </Suspense>
              )}
              <Controls c={c} />
            </Group>
            <Title order={1} size="h2">{title_field && named !== undefined && named !== null && named !== "" ? startFieldText(flow, title_field, named) : c.title}</Title>
            {rejected && (
              <Text size="sm">
                {rejectedText(rejected, c.stages)}
                {rejected.by_name && ` (${rejected.by_name})`}
              </Text>
            )}
            {c.archived && (
              <Suspense fallback={null}>
                <Archived c={c} />
              </Suspense>
            )}
            {/* issue 844: approvals a newer release added to a step this case had done */}
            <Suspense fallback={null}>
              <CaseApprovals code={c.code} label={label} />
            </Suspense>
            {fields.length > 0 && (
              <Group component="dl" gap="lg" m={0}>
                {fields.map((key) => {
                  const label = fieldOf(flow, key)?.label ?? key;
                  const hidden = isHidden(c, key);
                  return (
                  <Group key={key} gap={6} wrap="nowrap">
                    <Text component="dt" size="sm" c="dimmed">
                      {label}
                    </Text>
                    <Group component="dd" gap={4} m={0} wrap="nowrap">
                      <Text size="sm" component="div">
                        {hidden ? <HiddenValue /> : <FieldValue flow={flow} field={key} value={c.fields[key]} caseCode={c.code} />}
                      </Text>
                      {!hidden && <FieldHistory code={c.code} field={key} label={label} flow={flow} />}
                    </Group>
                  </Group>
                  );
                })}
              </Group>
            )}
            {c.started_automatically && (
              <Text size="sm" c="dimmed">
                Started automatically: {c.started_automatically.label}
              </Text>
            )}
            {c.overwrites?.length > 0 && ( // an API deployed before this app sends none
              <Suspense fallback={null}>
                <Overwritten c={c} ui={ui} />
              </Suspense>
            )}
            <Linked c={c} />
            {c.starting.map((s) => (
              <Text key={`${s.stage}:${s.step ?? ""}`} size="sm" c={s.stuck ? TONE_COLORS.warning : "dimmed"} role="status">
                {startingText(s)}
              </Text>
            ))}
            {c.stages.some((s) => s.via_name) ? (
              // a sub-flow's stages group under its name (S3-54)
              <Group gap="md" align="flex-start">
                {runsOf(c.stages).map((run) => (
                  <Stack key={run.stages[0]?.key} gap={2}>
                    {run.name && (
                      <Text size="xs" fw={600}>
                        {run.name}
                      </Text>
                    )}
                    <StageTracker stages={trackerStages(run.stages, flow)} label={`${run.name ?? label} stages`} />
                  </Stack>
                ))}
              </Group>
            ) : (
              <StageTracker stages={trackerStages(c.stages, flow)} label={`${label} stages`} />
            )}
          </Stack>
        );
      }}
    </WithCase>
  );
}
