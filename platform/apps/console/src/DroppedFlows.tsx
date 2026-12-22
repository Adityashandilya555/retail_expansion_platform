// Flows the draft drops that still have open cases (issue 526): Publish waits until the owner closes them, moves them to
// a stage of another flow or, while the client rehearses, deletes them. Sent a few at a time, each case answering for
// itself, so one that fails doesn't stop the rest.
import { Button, Checkbox, Group, List, Progress, Radio, Select, Stack, Text, Textarea } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { Notice, TONE_COLORS } from "@zm/ui";
import { useState } from "react";
import { cap, useCaseNouns } from "./nouns";
import { api, must } from "./session";

type Dropped = components["schemas"]["DroppedFlowsOut"];
type Flow = Dropped["flows"][number];
type Failure = components["schemas"]["DroppedFailure"];
type Action = components["schemas"]["DroppedCasesIn"]["action"];

const SHOWN = 10;
/** The most cases one request takes. */
const AT_ONCE = 20;
const VERBS: Record<Action, string> = { close: "Close", move: "Move", delete: "Delete" };

export function DroppedFlows({ clientId, found }: { clientId: string; found: Dropped }) {
  const nouns = useCaseNouns(clientId);
  return (
    <Stack gap="sm" role="group" aria-label="Flows this draft drops">
      <Text size="sm" fw={600}>
        {`Open ${nouns.many} of flows this draft drops`}
      </Text>
      {found.flows.map((f) => (
        <DroppedFlow key={f.flow} clientId={clientId} flow={f} found={found} />
      ))}
    </Stack>
  );
}

function DroppedFlow({ clientId, flow, found }: { clientId: string; flow: Flow; found: Dropped }) {
  const queries = useQueryClient();
  const nouns = useCaseNouns(clientId);
  const [action, setAction] = useState<Action>("close");
  const [reason, setReason] = useState("");
  const [skip, setSkip] = useState(false);
  const [toFlow, setToFlow] = useState<string | null>(null);
  const [toStage, setToStage] = useState<string | null>(null);
  const [sent, setSent] = useState<number | null>(null);
  const [failed, setFailed] = useState<Failure[]>([]);
  const [error, setError] = useState<string | null>(null);

  const cleaning = flow.cases.filter((c) => c.closing);
  // a case that is closing already only ends sooner, or is deleted; one whose delete stopped half-way is only deleted
  const targets = action === "delete" ? flow.cases : flow.cases.filter((c) => !c.half_deleted && (!c.closing || (action === "close" && skip)));
  const count = (n: number) => `${n} ${n === 1 ? nouns.one : nouns.many}`;
  const ready = targets.length > 0 && (action === "delete" || reason.trim() !== "") && (action !== "move" || (toFlow !== null && toStage !== null));
  const busy = sent !== null;

  async function go() {
    if (busy) return;
    setFailed([]);
    setError(null);
    const ids = targets.map((c) => c.instance_id);
    const why = action === "delete" ? {} : { reason: reason.trim() };
    const where = action === "move" ? { to_flow: toFlow, to_stage: toStage } : {};
    try {
      for (let i = 0; i < ids.length; i += AT_ONCE) {
        setSent(i);
        const body = { action, instances: ids.slice(i, i + AT_ONCE), skip_cleanup: action === "close" && skip, ...why, ...where };
        const done = await must(
          api.POST("/owner/clients/{client_id}/draft/dropped-flows/{flow}/cases", { params: { path: { client_id: clientId, flow: flow.flow } }, body }),
        );
        setFailed((was) => [...was, ...done.failed]);
      }
    } catch (e) {
      setError(e instanceof Error && e.message !== "Request failed" ? e.message : `Couldn't ${action} them all.`);
    } finally {
      // some may be done even after an error: show what is left
      await Promise.all(
        [["dropped-flows", clientId], ["validate", clientId], ["migration", clientId], ["clients", "overview"]].map((queryKey) =>
          queries.invalidateQueries({ queryKey }),
        ),
      );
      setSent(null);
    }
  }

  return (
    <Stack gap="xs">
      <Text size="sm">{`${flow.name}: ${count(flow.cases.length)} open`}</Text>
      <List size="sm" aria-label={`Open ${nouns.many} of ${flow.name}`}>
        {flow.cases.slice(0, SHOWN).map((c) => (
          <List.Item key={c.instance_id}>
            {c.code}
            {c.half_deleted ? " (its delete stopped half-way: delete it to finish)" : c.leftover ? " (a leftover process, removed with the rest)" : c.closing && " (clean-up steps running)"}
          </List.Item>
        ))}
        {flow.cases.length > SHOWN && <List.Item>{`and ${flow.cases.length - SHOWN} more`}</List.Item>}
      </List>
      <Radio.Group label={`What happens to the ${nouns.many} of ${flow.name}`} value={action} onChange={(v) => setAction(v as Action)}>
        <Stack gap="xs" mt="xs">
          <Radio value="close" label="Close them" description="They end as closed and keep their data." disabled={busy} />
          <Radio
            value="move"
            label="Move them to another flow"
            description="They go on there, with their data."
            disabled={busy || found.targets.length === 0}
          />
          {found.can_delete && (
            <Radio value="delete" label="Delete them" description="Everything about them goes. This can't be undone." disabled={busy} />
          )}
        </Stack>
      </Radio.Group>
      {action === "move" && (
        <Group grow>
          <Select
            label="Flow"
            data={found.targets.map((t) => ({ value: t.flow, label: t.name }))}
            value={toFlow}
            disabled={busy}
            allowDeselect={false}
            onChange={(v) => {
              setToFlow(v);
              setToStage(null);
            }}
          />
          <Select
            label="Stage"
            data={(found.targets.find((t) => t.flow === toFlow)?.stages ?? []).map((s) => ({ value: s.key, label: s.name }))}
            value={toStage}
            allowDeselect={false}
            disabled={busy || toFlow === null}
            onChange={setToStage}
          />
        </Group>
      )}
      {action === "close" && (
        <Checkbox
          label="Skip their clean-up steps"
          description={cleaning.length > 0 ? `${cap(count(cleaning.length))} still running clean-up steps: finish those, or skip them.` : "Otherwise a finished stage's clean-up runs before they close."}
          checked={skip}
          disabled={busy}
          onChange={(e) => setSkip(e.currentTarget.checked)}
        />
      )}
      {action !== "delete" && (
        <Textarea label="Reason" description="Shown in each one's activity." required maxLength={1000} value={reason} disabled={busy} onChange={(e) => setReason(e.currentTarget.value)} />
      )}
      {busy && <Progress value={(100 * sent) / Math.max(targets.length, 1)} aria-label={`${VERBS[action]} ${nouns.many}`} />}
      {failed.length > 0 && (
        <Notice tone="error" title={`${count(failed.length)} not done`}>
          <List size="sm" aria-label={`Not done in ${flow.name}`}>
            {failed.map((f) => (
              <List.Item key={f.code}>{`${f.code}: ${f.reason}`}</List.Item>
            ))}
          </List>
        </Notice>
      )}
      {error && (
        <Notice tone="error" title="Stopped">
          <Text size="sm">{error}</Text>
        </Notice>
      )}
      <Group justify="flex-end">
        <Button size="compact-sm" variant="default" {...(action === "delete" ? { color: TONE_COLORS.error, variant: "filled" } : {})} loading={busy} disabled={!ready} onClick={() => void go()}>
          {`${VERBS[action]} ${count(targets.length)}`}
        </Button>
      </Group>
    </Stack>
  );
}
