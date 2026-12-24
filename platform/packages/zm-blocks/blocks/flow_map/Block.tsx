import { Box, Text, VisuallyHidden, useComputedColorScheme } from "@mantine/core";
import { Background, BaseEdge, EdgeLabelRenderer, MarkerType, Position, ReactFlow, type Edge, type EdgeProps, type Node } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import "./Block.css";
import { useMemo } from "react";
import { Failed, flowOf, Loading, useCase, useCases, type CaseDetail } from "../../src/cases";
import type { BlockProps } from "../../src/registry";
import { StageIcon, TONE_COLORS, type StageState } from "@zm/ui";

type Props = { flow?: string };
type Flow = NonNullable<ReturnType<typeof flowOf>>;
type State = StageState;

const WIDTH = 190;
const GAP_X = 90; // room for an arrow's "completed"
const GAP_WORDS = 150; // and for "Sign LOI approved", on two lines
const GAP_Y = 30;
const HEIGHT = 64;
// the smallest zoom fitView may use: labels (14 and 12 px) stay readable at about 11 and 10 px
const READABLE = 0.8;

/** Columns by the longest chain of `after` before each stage (a stage waits for every one it names), rows in flow
 * order within a column: parallel stages share a column. */
export function layout(flow: Flow, gap = GAP_X): Map<string, { x: number; y: number }> {
  const depth = new Map<string, number>();
  const known = new Set(flow.stages.map((s) => s.key));
  const of = (key: string, seen: Set<string> = new Set()): number => {
    const found = depth.get(key);
    if (found !== undefined) return found;
    if (seen.has(key)) return 0; // validation refuses loops; never hang on one
    seen.add(key);
    const stage = flow.stages.find((s) => s.key === key);
    const before = (stage?.after ?? []).filter((a) => known.has(a));
    const d = before.length ? Math.max(...before.map((a) => of(a, seen))) + 1 : 0;
    depth.set(key, d);
    return d;
  };
  const rows = new Map<number, number>();
  const out = new Map<string, { x: number; y: number }>();
  for (const s of flow.stages) {
    const d = of(s.key);
    const row = rows.get(d) ?? 0;
    rows.set(d, row + 1);
    out.set(s.key, { x: d * (WIDTH + gap), y: row * (HEIGHT + GAP_Y) });
  }
  return out;
}

type Arrow = { from: string; to: string; label: string; state?: "met" | "open" | "failed" | null; shift: number };
/** On a running case, before an arrow's words: "DD checklist done" alone could read as if it were. */
const SO_FAR = { met: "✓ ", open: "Waiting: ", failed: "Can't happen: " };

/** An arrow per trigger (issue 549), saying what it needs; `shift`: its place among those into the same stage, the
 * ones from higher up first. */
export function arrows(flow: Flow): Arrow[] {
  const at = layout(flow);
  return flow.stages.flatMap((s) =>
    (s.triggers ?? [])
      .flatMap((t) => (t.any?.length ? t.any.map((x) => ({ ...x, needs: `${t.needs}: ${x.needs}` })) : [t]))
      .flatMap((t) => (t.stages ?? []).filter((a) => at.has(a)).map((from) => ({ from, to: s.key, label: t.needs, state: t.state })))
      .sort((a, b) => (at.get(a.from)?.y ?? 0) - (at.get(b.from)?.y ?? 0))
      .map((a, i, all) => ({ ...a, shift: (i - (all.length - 1) / 2) * 36 })),
  );
}

type Trigger = NonNullable<Flow["stages"][number]["triggers"]>[number];
const SO_FAR_SAID = { met: " (done)", open: " (waiting)", failed: " (can't happen any more)" };
/** A trigger as the arrows say it, for a screen reader: where, what it needs and how far the case is. */
const inFull = (t: Trigger): string =>
  `${t.full}${t.any?.length ? ` (${t.any.map(inFull).join(", ")})` : ""}${t.state ? SO_FAR_SAID[t.state] : ""}`;

const MET = `var(--mantine-color-${TONE_COLORS.success}-text)`;
type ArrowEdge = Edge<Arrow & { gap: number }>;
/** A curve to its own place before the stage, where its words are, then into the stage. */
function ArrowLine({ id, sourceX: sx, sourceY: sy, targetX: tx, targetY: ty, markerEnd, data, style }: EdgeProps<ArrowEdge>) {
  if (!data) return null;
  const [x, y] = [tx - data.gap / 2, ty + data.shift];
  const [a, b] = [(sx + x) / 2, (x + tx) / 2];
  return (
    <>
      <BaseEdge id={id} path={`M${sx},${sy} C${a},${sy} ${a},${y} ${x},${y} C${b},${y} ${b},${ty} ${tx},${ty}`} markerEnd={markerEnd} style={style} />
      <EdgeLabelRenderer>
        <Text
          component="span"
          size="xs"
          lh={1.2}
          ta="center"
          pos="absolute"
          maw={data.gap - 16}
          px={2}
          bg="var(--mantine-color-body)"
          c={data.state === "met" ? MET : "dimmed"}
          style={{ transform: `translate(-50%, -50%) translate(${x}px, ${y}px)` }}
        >
          {data.state && SO_FAR[data.state]}
          {data.label}
        </Text>
      </EdgeLabelRenderer>
    </>
  );
}
const edgeTypes = { arrow: ArrowLine };

const WORDS: Record<State, string> = { done: "Done", open: "In progress", queued: "Not started", closed: "Closed", skipped: "Skipped", rejected: "Rejected" };
// Mantine's own tokens: no colour of ours outside theme.ts; the word carries the meaning, the colour only repeats it
const TINT: Record<State, string> = {
  done: "var(--mantine-color-green-light)",
  open: "var(--mantine-primary-color-light)",
  queued: "var(--mantine-color-default)",
  closed: "var(--mantine-color-red-light)",
  skipped: "var(--mantine-color-default)",
  rejected: `var(--mantine-color-${TONE_COLORS.warning}-light)`,
};

/** flow_map v1 (S2-12): the flow's stages and the arrows between them, with each stage's count of open cases on a
 * department page, or this case's state there on a case page. A text list says the same for screen readers. */
export function FlowMap(blockProps: BlockProps) {
  return blockProps.page.layout === "case" ? <CaseFlowMap {...blockProps} /> : <CountsFlowMap {...blockProps} />;
}

function CountsFlowMap({ props, ui, page }: BlockProps) {
  const flow = flowOf(ui, (props as Props).flow ?? page.flow);
  const cases = useCases(flow?.key);
  if (!flow) throw new Error("the release has no flow");
  if (cases.isPending) return <Loading />;
  if (cases.isError) return <Failed message="Couldn't load the counts." onRetry={() => void cases.refetch()} />;
  const rows = cases.data.rows;
  const plus = cases.data.truncated ? "+" : "";
  const note = (key: string) => {
    const n = rows.filter((c) => c.stages.some((s) => s.key === key && s.state === "open")).length;
    return `${n}${plus} open`;
  };
  return <StageMap flow={flow} note={note} />;
}

function CaseFlowMap({ props, ui, page }: BlockProps) {
  const flow = flowOf(ui, (props as Props).flow ?? page.flow);
  const found = useCase();
  if (!flow) throw new Error("the release has no flow");
  if (found.isPending) return <Loading />;
  if (found.isError) return <Failed message="Couldn't load this case." onRetry={() => void found.refetch()} />;
  const states = new Map((found.data as CaseDetail | undefined)?.stages.map((s) => [s.key, s.state as State]) ?? []);
  const state = (key: string) => states.get(key);
  // what the case's own release makes each stage wait for, and what of it is met (issue 549)
  const waits = new Map((found.data as CaseDetail | undefined)?.stages.map((s) => [s.key, s.triggers]) ?? []);
  const own = { ...flow, stages: flow.stages.map((s) => ({ ...s, triggers: waits.get(s.key) ?? s.triggers })) };
  return <StageMap flow={own} note={(key) => (state(key) ? WORDS[state(key) as State] : "")} tint={(key) => (state(key) ? TINT[state(key) as State] : undefined)} />;
}

function StageMap({ flow, note, tint }: { flow: Flow; note: (key: string) => string; tint?: (key: string) => string | undefined }) {
  const lines = arrows(flow);
  const gap = lines.some((a) => a.state || a.label !== "completed") ? GAP_WORDS : GAP_X;
  const positions = useMemo(() => layout(flow, gap), [flow, gap]);
  // React Flow's own parts (edges, background, attribution) in the page's scheme (design QA, S2-19)
  const scheme = useComputedColorScheme("light");
  const nodes: Node[] = flow.stages.map((s) => ({
    id: s.key,
    position: positions.get(s.key) ?? { x: 0, y: 0 },
    data: {
      label: (
        <div>
          <Text size="sm" fw={600} lh={1.2}>
            {s.icon && <StageIcon name={s.icon} />}
            {s.name}
          </Text>
          {s.via_name && (
            <Text size="xs" fw={600}>
              {s.via_name}
            </Text>
          )}
          <Text size="xs" c="dimmed">
            {note(s.key)}
          </Text>
        </div>
      ),
    },
    style: { width: WIDTH, background: tint?.(s.key) ?? "var(--mantine-color-body)", color: "var(--mantine-color-text)", borderColor: "var(--mantine-color-default-border)" },
    // columns run left to right: arrows leave a stage's right side and enter the next one's left
    sourcePosition: Position.Right,
    targetPosition: Position.Left,
    draggable: false,
    connectable: false,
    selectable: false,
    type: s.after.length ? (flow.stages.some((x) => x.after.includes(s.key)) ? "default" : "output") : "input",
  }));
  // an arrowhead on each: which stage waits for which
  const edges: ArrowEdge[] = lines.map((a, i) => ({
    id: `${a.from}->${a.to}#${i}`,
    type: "arrow",
    source: a.from,
    target: a.to,
    data: { ...a, gap },
    ...(a.state === "met" && { style: { stroke: MET } }),
    markerEnd: { type: MarkerType.ArrowClosed, ...(a.state === "met" && { color: MET }) },
  }));
  const columns = Math.max(...[...positions.values()].map((p) => p.x)) / (WIDTH + gap) + 1;
  const height = Math.max(...[...positions.values()].map((p) => p.y)) + HEIGHT + 40;
  // fitView's zoom is width / (1.1 × the flow's width) (padding 0.1): at least this wide, it never goes below READABLE
  const minWidth = Math.ceil((columns * (WIDTH + gap) - gap) * 1.1 * READABLE) + 4;
  return (
    <Box>
      {/* a flow too wide for the screen at a readable size (a phone) scrolls sideways instead of shrinking; focusable
          so keys scroll it too */}
      <Box style={{ overflowX: "auto" }} tabIndex={0} role="group" aria-label={`${flow.name} map`}>
        {/* inert: the drawing is for the eye; nothing in it takes focus (the list below says the same) */}
        <Box h={Math.min(Math.max(height, 160), 480)} style={{ minWidth }} aria-hidden inert data-zm-flow-map data-columns={columns}>
          <ReactFlow
            colorMode={scheme}
            nodes={nodes}
            edges={edges}
            edgeTypes={edgeTypes}
            fitView
            nodesDraggable={false}
            nodesConnectable={false}
            nodesFocusable={false}
            edgesFocusable={false}
            elementsSelectable={false}
            zoomOnScroll={false}
            panOnScroll={false}
            preventScrolling={false}
          >
            <Background gap={24} />
          </ReactFlow>
        </Box>
      </Box>
      <VisuallyHidden>
        <ol aria-label={`${flow.name} stages`}>
          {flow.stages.map((s) => {
            const before = (s.triggers ?? []).map(inFull);
            return (
              <li key={s.key}>
                {s.via_name && `${s.via_name}: `}
                {s.name}
                {before.length > 0 && `, after ${before.join(" and ")}`}
                {note(s.key) && `: ${note(s.key)}`}
              </li>
            );
          })}
        </ol>
      </VisuallyHidden>
    </Box>
  );
}
