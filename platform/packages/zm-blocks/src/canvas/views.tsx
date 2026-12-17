// The canvas as the two apps use it, on workflows as the API gives them.
import { Paper, Text } from "@mantine/core";
import { Download } from "lucide-react";
import { useMemo, type ReactNode } from "react";
import { elsewhere, read, type Level } from "./graph";
import { ChangeList, changeRows, downloadJson, NodePanel, Tool, WorkflowCanvas, type Picked } from "./WorkflowCanvas";

type Doc = Record<string, unknown>;
/** What the canvas shows; a page keeps it, so its list of changes can open a step. */
export type View = { level: Level; picked?: Picked };
/** A step pointed at for the assistant: `about` names it by the keys its tools take. */
export type Mention = { id: string; label: string; about: string };

export const mention = ({ id, flow, stage, step, title }: Picked): Mention => ({
  id,
  label: title,
  about: `“${title}” (${step ? `step ${step.id} of stage ` : stage ? "stage " : "flow "}${[flow.key, stage?.key].filter(Boolean).join(".")})`,
});

/** A workflow to look at, with a button to download it when it has a `file` name; with `against`, what differs from that one is marked. */
export function FlowView({
  doc,
  against,
  file,
  view,
  onView,
  tools,
  askLabel,
  onAsk,
}: {
  doc: Doc;
  against?: Doc;
  file?: string;
  view: View;
  onView: (view: View) => void;
  tools?: ReactNode;
  askLabel?: string;
  onAsk?: (mention: Mention) => void;
}) {
  const workflow = useMemo(() => read(doc), [doc]);
  const other = useMemo(() => (against ? read(against) : undefined), [against]);
  const compare = useMemo(() => (other && changeRows(other, workflow).length ? other : undefined), [other, workflow]);
  const onPick = (picked?: Picked) => onView({ ...view, picked });
  return (
    <WorkflowCanvas
      workflow={workflow}
      compare={compare}
      level={view.level}
      onLevel={(level) => onView({ level })}
      picked={view.picked?.id}
      onPick={onPick}
      tools={
        <>
          {tools}
          {file && <Tool label="Download the whole workflow (JSON)" icon={Download} onClick={() => downloadJson(doc, file)} />}
        </>
      }
    >
      {view.picked && <NodePanel picked={view.picked} workflow={workflow} compare={compare} onClose={() => onPick()} onPick={onPick} askLabel={askLabel} onAsk={onAsk && ((p) => onAsk(mention(p)))} />}
    </WorkflowCanvas>
  );
}

/** What differs between two workflows, each row opening its step on the canvas: "3 changes since v2". */
export function Changes({ before, after, since, view, onView }: { before: Doc; after: Doc; since: string; view: View; onView: (view: View) => void }) {
  const workflow = useMemo(() => read(after), [after]);
  const rows = useMemo(() => changeRows(read(before), workflow), [before, workflow]);
  const also = useMemo(() => elsewhere(before, after), [before, after]);
  if (!rows.length && !also.length) return null;
  return (
    <Paper withBorder radius="lg" p="xs" component="section" aria-label={`Changes ${since}`}>
      <Text size="sm" fw={600} px={8} pb={4}>
        {rows.length ? `${rows.length} ${rows.length === 1 ? "change" : "changes"} ${since}` : `Changes ${since}`}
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
