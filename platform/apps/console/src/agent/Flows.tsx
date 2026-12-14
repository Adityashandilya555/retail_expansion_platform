// The draft on the workflow canvas, beside the assistant (Dock.tsx loads this lazily: React Flow). The canvas edits
// nothing itself: Add, Link and drawing a line write a message for the assistant, which the owner reads and sends.
import { Button, Group, Menu, Modal, NativeSelect, NumberInput, Paper, Stack, Switch, Text } from "@mantine/core";
import { ChangeList, changeRows, downloadJson, elsewhere, NodePanel, read, Tool, WorkflowCanvas, type Level, type Picked, type Workflow } from "@zm/blocks/canvas";
import { Download, Link2, PanelRightOpen, Plus, SquarePlus } from "lucide-react";
import { useMemo, useState } from "react";

type Doc = Record<string, unknown>;
export type { Picked };
export type View = { level: Level; picked?: Picked };
export type Live = { version: number; workflow: Doc } | null;

export function FlowCanvas({ draft, live, file, view, onView, onAsk, onMention, onOpenSide }: { draft: Doc; live: Live; file: string; view: View; onView: (view: View) => void; onAsk: (message: string) => void; onMention: (picked: Picked) => void; onOpenSide?: () => void }) {
  const workflow = useMemo(() => read(draft), [draft]);
  const published = useMemo(() => (live ? read(live.workflow) : undefined), [live]);
  const changed = useMemo(() => !!published && changeRows(published, workflow).length > 0, [published, workflow]);
  const [marked, setMarked] = useState(true);
  const [linking, setLinking] = useState(false);
  const compare = marked && changed ? published : undefined;
  const onPick = (picked?: Picked) => onView({ ...view, picked });

  return (
    <WorkflowCanvas
      workflow={workflow}
      compare={compare}
      level={view.level}
      onLevel={(level) => onView({ level })}
      picked={view.picked?.id}
      onPick={onPick}
      onJoin={(a, b) =>
        onAsk(
          a.flow.key === b.flow.key
            ? `In ${a.flow.name}, start “${b.title}” after “${a.title}” finishes.`
            : `When “${a.title}” finishes in ${a.flow.name}, open a new ${b.flow.case_label} in ${b.flow.name} and copy the details it needs.`,
        )
      }
      tools={
        <>
          {changed && (
            <Paper withBorder radius="md" px="sm" h={34} style={{ display: "flex", alignItems: "center" }} shadow="xs">
              <Switch size="xs" label="Show changes" checked={marked} onChange={(e) => setMarked(e.currentTarget.checked)} />
            </Paper>
          )}
          <Menu position="bottom-end">
            <Menu.Target>
              <Button size="sm" h={34} radius="md" variant="default" leftSection={<Plus size={16} aria-hidden />}>
                Add
              </Button>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Item leftSection={<SquarePlus size={15} aria-hidden />} onClick={() => onAsk("Add a new flow called ")}>
                New flow
              </Menu.Item>
              <Menu.Item leftSection={<Plus size={15} aria-hidden />} onClick={() => onAsk(`Add a stage to ${(view.picked?.flow ?? workflow.flows[0])?.name ?? "the flow"} called `)}>
                New stage
              </Menu.Item>
              <Menu.Item leftSection={<Link2 size={15} aria-hidden />} disabled={workflow.flows.length < 2} onClick={() => setLinking(true)}>
                Link two flows
              </Menu.Item>
            </Menu.Dropdown>
          </Menu>
          <Tool label="Download the whole workflow (JSON)" icon={Download} onClick={() => downloadJson(draft, file)} />
          {onOpenSide && <Tool label="Open the assistant" icon={PanelRightOpen} onClick={onOpenSide} />}
        </>
      }
    >
      {view.picked && (
        <NodePanel picked={view.picked} workflow={workflow} compare={compare} onClose={() => onPick()} onPick={onPick} askLabel="Change this with the assistant" onAsk={onMention} />
      )}
      {linking && <LinkFlows workflow={workflow} first={view.picked?.flow.key} onClose={() => setLinking(false)} onAsk={onAsk} />}
    </WorkflowCanvas>
  );
}

const MONTHS = ["1", "2", "3", "6", "12"];

/** How one flow starts another, as a message: after a stage, around a date, or every so often. */
function LinkFlows({ workflow, first, onClose, onAsk }: { workflow: Workflow; first?: string; onClose: () => void; onAsk: (message: string) => void }) {
  const flows = workflow.flows.map((f) => ({ value: f.key, label: f.name }));
  const dates = Object.entries(workflow.fields).flatMap(([value, f]) => (f.type === "date" ? [{ value, label: f.label ?? value }] : []));
  const [from, setFrom] = useState(first ?? flows[0]?.value ?? "");
  const [to, setTo] = useState(flows.find((f) => f.value !== from)?.value ?? "");
  const [when, setWhen] = useState("stage");
  const source = workflow.flows.find((f) => f.key === from);
  const target = workflow.flows.find((f) => f.key === to);
  const [stage, setStage] = useState("");
  const [date, setDate] = useState(dates[0]?.value ?? "");
  const [days, setDays] = useState<number | string>(30);
  const [months, setMonths] = useState("3");
  const after = source?.stages.find((s) => s.key === stage) ?? source?.stages.at(-1);

  function ask() {
    if (!source || !target) return;
    const opens = `open a new ${target.case_label} in ${target.name} and copy the details it needs.`;
    const says: Record<string, string> = {
      stage: `When “${after?.name}” finishes in ${source.name}, ${opens}`,
      date: `${days} days before “${dates.find((d) => d.value === date)?.label}” of a ${source.case_label}, ${opens}`,
      every: `Every ${months === "1" ? "month" : `${months} months`} for each finished ${source.case_label}, ${opens}`,
    };
    onAsk(says[when] ?? "");
    onClose();
  }

  return (
    <Modal opened onClose={onClose} title="Link two flows">
      <Stack>
        <NativeSelect label="From" value={from} onChange={(e) => (setFrom(e.currentTarget.value), setStage(""), e.currentTarget.value === to && setTo(from))} data={flows} />
        <NativeSelect
          label="When"
          value={when}
          onChange={(e) => setWhen(e.currentTarget.value)}
          data={[{ value: "stage", label: "A stage finishes" }, { value: "date", label: "A date comes near", disabled: !dates.length }, { value: "every", label: "Every so often" }]}
        />
        {when === "stage" && <NativeSelect label="Stage" value={after?.key} onChange={(e) => setStage(e.currentTarget.value)} data={(source?.stages ?? []).map((s) => ({ value: s.key, label: s.name }))} />}
        {when === "date" && (
          <Group grow align="flex-end">
            <NumberInput label="Days before" min={0} max={999} value={days} onChange={setDays} />
            <NativeSelect label="Date" value={date} onChange={(e) => setDate(e.currentTarget.value)} data={dates} />
          </Group>
        )}
        {when === "every" && <NativeSelect label="Every" value={months} onChange={(e) => setMonths(e.currentTarget.value)} data={MONTHS.map((m) => ({ value: m, label: m === "1" ? "Month" : `${m} months` }))} />}
        <NativeSelect label="Open a new case of" value={to} onChange={(e) => setTo(e.currentTarget.value)} data={flows.filter((f) => f.value !== from)} />
        <Group justify="space-between">
          <Text size="sm" c="dimmed">
            You can edit the message before you send it.
          </Text>
          <Button onClick={ask}>Write the message</Button>
        </Group>
      </Stack>
    </Modal>
  );
}

/** What publishing the draft changes: each row opens its step on the canvas. */
export function DraftChanges({ draft, live, view, onView }: { draft: Doc; live: NonNullable<Live>; view: View; onView: (view: View) => void }) {
  const workflow = useMemo(() => read(draft), [draft]);
  const rows = useMemo(() => changeRows(read(live.workflow), workflow), [live, workflow]);
  const also = useMemo(() => elsewhere(live.workflow, draft), [live, draft]);
  if (!rows.length && !also.length) return null;
  return (
    <Paper withBorder radius="lg" p="xs" component="section" aria-label={`Changes since v${live.version}`}>
      <Text size="sm" fw={600} px={8} pb={4}>
        {rows.length ? `${rows.length} ${rows.length === 1 ? "change" : "changes"} since v${live.version}` : `Changes since v${live.version}`}
      </Text>
      <ChangeList rows={rows} workflow={workflow} picked={view.picked?.id} onPick={(picked) => onView({ level: picked.stage ? "steps" : "stages", picked })} />
      {also.length > 0 && (
        <Text size="sm" c="dimmed" px={8} py={4}>
          {rows.length ? "Also changed" : "Changed"}: {also.join(", ")}.
        </Text>
      )}
    </Paper>
  );
}
