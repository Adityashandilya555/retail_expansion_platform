import { Box, Text, VisuallyHidden, useComputedColorScheme } from "@mantine/core";
import { Background, MarkerType, Position, ReactFlow, type Edge, type Node } from "@xyflow/react";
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
const GAP_X = 70;
const GAP_Y = 30;
const HEIGHT = 64;
// the smallest zoom fitView may use: labels (14 and 12 px) stay readable at about 11 and 10 px
const READABLE = 0.8;

/** Columns by the longest chain of `after` before each stage (a stage waits for every one it names), rows in flow
 * order within a column: parallel stages share a column. */
export function layout(flow: Flow): Map<string, { x: number; y: number }> {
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
    out.set(s.key, { x: d * (WIDTH + GAP_X), y: row * (HEIGHT + GAP_Y) });
  }
  return out;
}

/** Some of several are enough (issue 547): "any of", "at least 2 of". */
const enough = (n: number) => (n === 1 ? "any of" : `at least ${n} of`);
/** What the arrow from stage `a` says: the steps of it that are waited for, or that not all of these are needed. */
const arrow = (s: Flow["stages"][number], a: string) =>
  [
    s.milestones?.[a],
    ...(s.any_of ?? []).flatMap((g) => {
      const mine = g.any.filter((t) => t.stages.includes(a));
      const steps = mine.flatMap((t) => (t.step ? [t.step] : []));
      return mine.length ? [`${enough(g.at_least)} ${g.any.length}${steps.length ? `: ${steps.join(", ")}` : ""}`] : [];
    }),
  ]
    .filter(Boolean)
    .join("; ") || undefined;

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
  return <StageMap flow={flow} note={(key) => (state(key) ? WORDS[state(key) as State] : "")} tint={(key) => (state(key) ? TINT[state(key) as State] : undefined)} />;
}

function StageMap({ flow, note, tint }: { flow: Flow; note: (key: string) => string; tint?: (key: string) => string | undefined }) {
  const positions = useMemo(() => layout(flow), [flow]);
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
  const edges: Edge[] = flow.stages.flatMap((s) =>
    // a milestone (issue 409): the arrow names the one step this stage waits for
    s.after.map((a) => ({ id: `${a}->${s.key}`, source: a, target: s.key, markerEnd: { type: MarkerType.ArrowClosed }, label: arrow(s, a) })),
  );
  const columns = Math.max(...[...positions.values()].map((p) => p.x)) / (WIDTH + GAP_X) + 1;
  const height = Math.max(...[...positions.values()].map((p) => p.y)) + HEIGHT + 40;
  // fitView's zoom is width / (1.1 × the flow's width) (padding 0.1): at least this wide, it never goes below READABLE
  const minWidth = Math.ceil((columns * (WIDTH + GAP_X) - GAP_X) * 1.1 * READABLE) + 4;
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
            const named = (a: string, step?: string | null) => {
              const name = flow.stages.find((x) => x.key === a)?.name ?? a;
              return step ? `${name}'s ${step}` : name;
            };
            const some = s.any_of ?? [];
            const before = [
              ...s.after.filter((a) => s.milestones?.[a] || !some.some((g) => g.any.some((t) => t.stages.includes(a)))).map((a) => named(a, s.milestones?.[a])),
              ...some.map((g) => `${enough(g.at_least)} (${g.any.map((t) => t.stages.map((k) => named(k, t.step)).join(" and ")).join(", ")})`),
            ];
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
