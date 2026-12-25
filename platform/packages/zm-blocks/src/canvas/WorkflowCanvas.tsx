// The workflow canvas: a client's flows as nodes, with what differs from another version marked. Our own drawing on
// React Flow (MIT); colours are Mantine tokens only (canvas.css). Import it lazily (`@zm/blocks/canvas`): React Flow
// stays out of an app's first load.
import { ActionIcon, Badge, Button, Group, Paper, ScrollArea, SegmentedControl, Stack, Text, ThemeIcon, Title, Tooltip, useComputedColorScheme } from "@mantine/core";
import {
  Background,
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  Handle,
  MarkerType,
  Panel,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  useStore,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import "@xyflow/react/dist/base.css";
import { motionOff, stageIcon, useMotionLevel } from "@zm/ui";
import {
  BookOpenCheck, CalendarClock, ClipboardList, FileUp, Hourglass, Maximize, Minus, Plug, Plus, ShieldCheck, Split, Stamp, Upload, Users, Wand2, Workflow as FlowIcon, X, Zap, ChevronsDownUp, Octagon, type LucideIcon,
} from "lucide-react";
import { createElement, useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { department, describeFlow, describeStage, describeStep, diff, layout, parts, steps, withRemoved, type Box, type BoxData, type Change, type Flow, type Level, type Link, type Stage, type Step, type Workflow } from "./graph";
import "./canvas.css";

// ── icons and department colours ────────────────────────────────────────────
const TONES = ["blue", "teal", "grape", "orange", "cyan", "pink", "lime", "indigo", "green", "violet"];
const toneOf = (wf: Workflow, key?: string) => (key ? (TONES[wf.org.departments.findIndex((d) => d.key === key) % TONES.length] ?? "gray") : "gray");
const PART_ICONS: Record<string, LucideIcon> = { form: ClipboardList, docs: FileUp, approvers: Users };
function stepIcon(wf: Workflow, s: Step): LucideIcon {
  if (s.start_case) return FlowIcon;
  if (s.wait) return Hourglass;
  if (s.integration) return Plug;
  if (s.rule) return BookOpenCheck;
  if (s.approval) return Stamp;
  if (s.outcomes?.some((o) => /approve|accept|send_back/.test(o.id))) return Stamp;
  if (s.outcomes?.length) return Split;
  const docs = s.form && parts(wf, s).docs.length > 0;
  return docs ? Upload : s.form ? ClipboardList : ShieldCheck;
}
const CHANGE: Record<Change, { word: string; color: string; mark: string }> = {
  added: { word: "New", color: "green", mark: "N" },
  changed: { word: "Changed", color: "orange", mark: "C" },
  removed: { word: "Removed", color: "red", mark: "R" },
};
const ChangeMark = ({ change }: { change: Change }) => (
  <span className="zc-mark" style={{ background: `var(--mantine-color-${CHANGE[change].color}-filled)` }} title={CHANGE[change].word}>
    {CHANGE[change].mark}
    <span className="zc-sr">{CHANGE[change].word}</span>
  </span>
);

// ── nodes ───────────────────────────────────────────────────────────────────
type CanvasNode = Node<BoxData & { wf: Workflow; kind: Box["kind"]; showing: boolean; toggle?: () => void }>;
/** A department's colour, a lighter shade in dark (canvas.css). */
const ink = (tone: string) => ({ className: "zc-ink", style: { "--zc-l": `var(--mantine-color-${tone}-7)`, "--zc-d": `var(--mantine-color-${tone}-4)` } as CSSProperties });
const Ends = () => (
  <>
    <Handle type="target" position={Position.Left} id="in" />
    <Handle type="source" position={Position.Right} id="out" />
    <Handle type="source" position={Position.Top} id="up" className="zc-hidden" />
    <Handle type="target" position={Position.Top} id="down" className="zc-hidden" />
    <Handle type="source" position={Position.Bottom} id="parts" className="zc-hidden" />
  </>
);

function Tile({ data, selected }: NodeProps<CanvasNode>) {
  const { wf, kind, change, showing, title, sub, tone, stage, step, flow, icon } = data;
  const draws = kind === "trigger" ? (icon === "schedule" ? CalendarClock : Zap) : kind === "flow" ? FlowIcon : kind === "step" && step ? stepIcon(wf, step) : stageIcon(icon);
  const wide = kind === "flow" || (kind === "step" && !!step && hasParts(wf, step));
  const ring = showing && change;
  return (
    <div
      className="zc-tile"
      data-kind={kind}
      data-wide={wide || undefined}
      data-selected={selected || undefined}
      data-change={ring || undefined}
      style={ring ? ({ "--zc-change": `var(--mantine-color-${CHANGE[ring].color}-filled)`, "--zc-change-bg": `color-mix(in srgb, var(--mantine-color-${CHANGE[ring].color}-filled) 16%, transparent)` } as CSSProperties) : undefined}
    >
      {kind === "trigger" && !data.linked && <Zap className="zc-bolt" size={18} fill="currentColor" aria-hidden />}
      <div className="zc-face">
        {createElement(draws, { size: wide ? 30 : 38, strokeWidth: 1.6, ...ink(kind === "trigger" || kind === "flow" ? "indigo" : toneOf(wf, tone ?? stage?.department)), "aria-hidden": true })}
        {wide && <Words title={title} sub={sub} />}
        {data.ends && (
          <span className="zc-ends" title="Can close the case">
            <Octagon size={13} strokeWidth={2.4} aria-hidden />
            <span className="zc-sr">Can close the case</span>
          </span>
        )}
      </div>
      {ring && <ChangeMark change={ring} />}
      {!wide && <Words title={title} sub={sub} under />}
      <Ends />
      <span className="zc-sr">{flow.name}</span>
    </div>
  );
}
const hasParts = (wf: Workflow, s: Step) => Object.values(parts(wf, s)).some((p) => p.length > 0);
const Words = ({ title, sub, under }: { title: string; sub?: string; under?: boolean }) => (
  <span className="zc-words" data-under={under || undefined}>
    <span className="zc-title">{title}</span>
    {sub && <span className="zc-sub">{sub}</span>}
  </span>
);

function Part({ data }: NodeProps<CanvasNode>) {
  return (
    <div className="zc-part">
      <Handle type="target" position={Position.Top} id="in" className="zc-diamond" />
      {createElement(PART_ICONS[data.icon ?? ""] ?? ClipboardList, { size: 22, strokeWidth: 1.7, "aria-hidden": true })}
      <Words title={data.title} sub={data.sub} under />
    </div>
  );
}

function Frame({ data, selected }: NodeProps<CanvasNode>) {
  return (
    <div className="zc-frame" data-selected={selected || undefined}>
      <div className="zc-bar">
        {createElement(stageIcon(data.icon), { size: 17, strokeWidth: 1.8, ...ink(toneOf(data.wf, data.tone)), "aria-hidden": true })}
        <b>{data.title}</b>
        <span className="zc-sub">{department(data.wf, data.tone ?? "")}</span>
        {data.showing && data.change && <ChangeMark change={data.change} />}
        <button type="button" className="zc-fold nodrag" onClick={(e) => (e.stopPropagation(), data.toggle?.())}>
          <ChevronsDownUp size={15} aria-hidden /> Fold
        </button>
      </div>
      <Ends />
    </div>
  );
}

const Lane = ({ data }: NodeProps<CanvasNode>) => (
  <div className="zc-lane">
    <div className="zc-lane-title">
      <b>{data.title}</b>
      <span className="zc-sub">{data.sub}</span>
    </div>
  </div>
);

// ── lines ───────────────────────────────────────────────────────────────────
/** A line through points with rounded corners. */
function rounded(points: [number, number][], r = 14) {
  return points
    .map(([x, y], i) => {
      const [p, n] = [points[i - 1], points[i + 1]];
      if (!p) return `M${x},${y}`;
      if (!n) return `L${x},${y}`;
      const cut = (q: [number, number]): [number, number] => {
        const d = Math.hypot(q[0] - x, q[1] - y) || 1;
        const k = Math.min(r, d / 2) / d;
        return [x + (q[0] - x) * k, y + (q[1] - y) * k];
      };
      const [a, b] = [cut(p), cut(n)];
      return `L${a[0]},${a[1]} Q${x},${y} ${b[0]},${b[1]}`;
    })
    .join(" ");
}

type CanvasEdge = Edge<Link & { level: Level }>;
function Line({ id, sourceX: sx, sourceY: sy, targetX: tx, targetY: ty, sourcePosition, targetPosition, markerEnd, data, style }: EdgeProps<CanvasEdge>) {
  let path: string;
  let at: [number, number];
  if (data?.kind === "over") {
    const y = Math.min(sy, ty) - (data.lift ?? 40);
    const [a, b] = sx === tx ? [sx - 26, tx + 26] : sx > tx ? [sx - 14, tx + 14] : [sx + 14, tx - 14];
    path = rounded([[a, sy], [a, y], [b, y], [b, ty]]);
    at = [(a + b) / 2, y];
  } else if (data?.kind === "flow" && data.gutter !== undefined) {
    const [out, into] = [sx + 46, tx - 80];
    path = rounded([[sx, sy], [out, sy], [out, data.gutter], [into, data.gutter], [into, ty], [tx, ty]], 20);
    at = [Math.abs(out - into) > 900 ? into + Math.sign(out - into) * 320 : (out + into) / 2, data.gutter];
  } else {
    const [p, x, y] = getBezierPath({ sourceX: sx, sourceY: sy, targetX: tx, targetY: ty, sourcePosition, targetPosition });
    // several triggers between the same two stages (issue 549): each its own line
    const [half, bend] = [(tx - sx) / 2, ((data?.shift ?? 0) * 4) / 3];
    path = bend ? `M${sx},${sy} C${sx + half},${sy + bend} ${tx - half},${ty + bend} ${tx},${ty}` : p;
    at = [x, y + (data?.shift ?? 0)];
  }
  return (
    <>
      <BaseEdge id={id} path={path} markerEnd={markerEnd} style={style} />
      {data?.label && (
        <EdgeLabelRenderer>
          <span className="zc-label" data-kind={data.kind} style={{ transform: `translate(-50%, -50%) translate(${at[0]}px, ${at[1]}px)` }}>
            {data.label}
          </span>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

const nodeTypes = { tile: Tile, part: Part, frame: Frame, lane: Lane };
const edgeTypes = { line: Line };
const TYPE: Record<Box["kind"], keyof typeof nodeTypes> = { trigger: "tile", stage: "tile", step: "tile", flow: "tile", part: "part", frame: "frame", lane: "lane" };

// ── the canvas ──────────────────────────────────────────────────────────────
export type Picked = { id: string; flow: Flow; stage?: Stage; step?: Step; title: string };
export type CanvasProps = {
  workflow: Workflow;
  /** The version to compare with: what differs is marked, the rest steps back. */
  compare?: Workflow;
  level: Level;
  onLevel: (level: Level) => void;
  picked?: string;
  onPick: (picked?: Picked) => void;
  /** Drawn at the canvas's top right. */
  tools?: ReactNode;
  /** Two flows joined by dragging: only where the workflow can be edited. */
  onJoin?: (from: Picked, to: Picked) => void;
  children?: ReactNode;
};

export const WorkflowCanvas = (props: CanvasProps) => (
  <ReactFlowProvider>
    <Inner {...props} />
  </ReactFlowProvider>
);

function Inner({ workflow, compare, level, onLevel, picked, onPick, tools, onJoin, children }: CanvasProps) {
  const scheme = useComputedColorScheme("light");
  const flow = useReactFlow<CanvasNode, CanvasEdge>();
  const [open, setOpen] = useState<Set<string>>(new Set());
  const root = useRef<HTMLDivElement>(null);
  const still = motionOff(useMotionLevel());
  const zoom = useStore((s) => s.transform[2]);
  const shown = useStore((s) => s.width > 0); // false in a tab that is closed
  const dots = 2 ** Math.round(-Math.log2(zoom)); // the grid doubles as you zoom out, so dots keep their size on screen
  const toggle = useCallback((id: string) => setOpen((o) => (o.has(id) ? new Set([...o].filter((x) => x !== id)) : new Set([...o, id]))), []);

  const { nodes, edges, boxes } = useMemo(() => {
    const changes = compare ? diff(compare, workflow) : new Map<string, Change>();
    const wf = compare ? withRemoved(compare, workflow) : workflow;
    const { boxes, links } = layout(wf, level, open, changes);
    const nodes: CanvasNode[] = boxes.map((b) => ({
      id: b.id,
      type: TYPE[b.kind],
      position: { x: b.x, y: b.y },
      width: b.w,
      height: b.h,
      zIndex: b.kind === "lane" ? 0 : b.kind === "frame" ? 1 : 3,
      selected: b.id === picked,
      selectable: !["lane", "part"].includes(b.kind),
      focusable: !["lane", "part"].includes(b.kind),
      draggable: false,
      connectable: !!onJoin,
      ariaLabel: [b.data.title, b.data.sub, compare && b.data.change ? CHANGE[b.data.change].word : ""].filter(Boolean).join(", "),
      data: { ...b.data, wf, kind: b.kind, showing: !!compare, toggle: b.kind === "frame" ? () => toggle(b.id) : undefined },
    }));
    const color = (l: Link) => (compare && l.change ? `var(--mantine-color-${CHANGE[l.change].color}-filled)` : l.kind === "flow" ? "var(--zc-flow)" : "var(--zc-line)");
    const edges: CanvasEdge[] = links.map((l) => ({
      id: l.id,
      type: "line",
      source: l.from,
      target: l.to,
      sourceHandle: l.kind === "over" ? "up" : l.kind === "part" ? "parts" : "out",
      targetHandle: l.kind === "over" ? "down" : "in",
      zIndex: 2,
      focusable: false,
      // a line is never picked: a drag that starts on one pans like the ground under it (React Flow marks
      // every line `nopan`, and in Steps they cross most of the canvas)
      selectable: false,
      data: { ...l, level },
      markerEnd: l.kind === "part" ? undefined : { type: MarkerType.ArrowClosed, color: color(l), width: 16, height: 16, strokeWidth: 1 },
      style: { stroke: color(l), strokeWidth: 2, strokeDasharray: l.kind === "part" || l.kind === "flow" ? "7 6" : undefined },
    }));
    return { nodes, edges, boxes };
  }, [workflow, compare, level, open, picked, toggle, onJoin]);

  /** The whole thing when it stays readable, else its start at a readable size. */
  const fit = useCallback(
    (duration = 300, all = false) => {
      const pane = root.current?.getBoundingClientRect();
      const b = flow.getNodesBounds(boxes.filter((x) => x.kind !== "part").map((x) => x.id));
      if (!pane || !b.width) return;
      const z = Math.min((pane.width - 64) / b.width, (pane.height - 136) / b.height, 1.1);
      const readable = all || level === "flows" ? z : Math.max(z, level === "stages" ? 0.35 : 0.62);
      const x = b.width * readable < pane.width - 64 ? (pane.width - b.width * readable) / 2 : 36;
      const y = b.height * readable < pane.height - 130 ? 68 + (pane.height - 136 - b.height * readable) / 2 : 68;
      void flow.setViewport({ x: x - b.x * readable, y: y - b.y * readable, zoom: readable }, { duration });
    },
    [flow, boxes, level],
  );
  // A new level re-frames the view; an edit or an opened stage keeps the reader's place. What was
  // picked (on the canvas or from a list) comes into view, left of its settings panel.
  const framed = useRef<Level>(undefined);
  useEffect(() => {
    if (!shown) return;
    const t = setTimeout(() => {
      const fresh = framed.current !== level;
      framed.current = level;
      const b = picked && boxes.find((x) => x.id === picked);
      const pane = root.current?.getBoundingClientRect();
      if (!b || !pane) return fresh ? fit(0) : undefined;
      const v = flow.getViewport();
      const z = fresh ? 0.85 : v.zoom;
      const [x, y] = [b.x * z + v.x, b.y * z + v.y];
      if (!fresh && x > 0 && y > 60 && x + b.w * z < pane.width - 350 && y + b.h * z < pane.height - 60) return;
      void flow.setViewport({ x: (pane.width - 340) / 2 - (b.x + b.w / 2) * z, y: pane.height / 2 - (b.y + b.h / 2) * z, zoom: z }, { duration: fresh ? 0 : 350 });
    }, 30);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [level, picked, shown]);

  const openStage = (id: string) => {
    toggle(id);
    onPick(undefined);
    setTimeout(() => void flow.fitView({ nodes: [{ id }], padding: 0.12, maxZoom: 0.9, minZoom: 0.4, duration: 350 }), 60);
  };
  const pick = (id: string): Picked | undefined => {
    const d = boxes.find((b) => b.id === id)?.data;
    return d && { id, flow: d.flow, stage: d.stage, step: d.step, title: d.title };
  };

  return (
    <div ref={root} className="zc" style={{ "--zc-k": Math.min(1.5, Math.max(1, 0.78 / zoom)) } as CSSProperties}>
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        colorMode={scheme}
        minZoom={0.08}
        maxZoom={1.6}
        nodesDraggable={false}
        elevateNodesOnSelect={false}
        panOnScroll
        zoomOnDoubleClick={false}
        deleteKeyCode={null}
        // a click, or Enter on a focused node; a part (its form, its files) stands for its step, a lane for the ground
        onNodesChange={(changes) => changes.forEach((c) => c.type === "select" && c.selected && onPick(pick(c.id)))}
        onNodeClick={(_, n) => !n.selectable && onPick(n.data.kind === "lane" ? undefined : pick(n.id.split("#")[0] ?? n.id))}
        onNodeDoubleClick={(_, n) => (n.data.kind === "flow" ? onLevel("stages") : n.data.kind === "stage" && openStage(n.id))}
        onPaneClick={() => onPick(undefined)}
        onConnect={(c) => {
          const [a, b] = [pick(c.source), pick(c.target)];
          if (a && b) onJoin?.(a, b);
        }}
      >
        <Background className={still ? undefined : "zc-dots"} gap={20 * dots} size={2 * dots} color="var(--zc-dot)" />
        <Panel position="top-left">
          <Paper withBorder radius="md" p={3} shadow="xs">
            <SegmentedControl
              size="xs"
              aria-label="Detail"
              value={level}
              onChange={(v) => (setOpen(new Set()), onLevel(v as Level))}
              data={[{ value: "flows", label: "Flows" }, { value: "stages", label: "Stages" }, { value: "steps", label: "Steps" }]}
            />
          </Paper>
        </Panel>
        {tools && <Panel position="top-right"><Group gap={8}>{tools}</Group></Panel>}
        <Panel position="bottom-left">
          <Group gap={6}>
            <Tool label="Fit everything" icon={Maximize} onClick={() => fit(300, true)} />
            <Tool label="Zoom in" icon={Plus} onClick={() => void flow.zoomIn({ duration: 150 })} />
            <Tool label="Zoom out" icon={Minus} onClick={() => void flow.zoomOut({ duration: 150 })} />
            <Tool label="Tidy up" icon={Wand2} onClick={() => (setOpen(new Set()), fit())} />
          </Group>
        </Panel>
      </ReactFlow>
      {children}
    </div>
  );
}

export const Tool = ({ label, icon: Icon, onClick }: { label: string; icon: LucideIcon; onClick: () => void }) => (
  <Tooltip label={label} withArrow>
    <ActionIcon variant="default" size="lg" radius="md" aria-label={label} onClick={onClick}>
      <Icon size={17} strokeWidth={1.8} aria-hidden />
    </ActionIcon>
  </Tooltip>
);

// ── the side panel of one node ──────────────────────────────────────────────
export function NodePanel({ picked, workflow, compare, onClose, onAsk, askLabel, onPick }: { picked: Picked; workflow: Workflow; compare?: Workflow; onClose: () => void; onAsk?: (p: Picked) => void; askLabel?: string; onPick: (p: Picked) => void }) {
  const find = (wf: Workflow) => {
    const f = wf.flows.find((x) => x.key === picked.flow.key);
    const s = f?.stages.find((x) => x.key === picked.stage?.key);
    const t = s && steps(s.tasks).find((x) => x.id === picked.step?.id);
    if (!f || (picked.stage && !s) || (picked.step && !t)) return [];
    return t ? describeStep(wf, f, t) : s ? describeStage(wf, f, s) : describeFlow(wf, f);
  };
  const now = find(workflow);
  const was = compare ? find(compare) : undefined;
  // the canvas's own mark: a condition or a form's layout can change with nothing in these rows to show for it
  const change = compare && diff(compare, workflow).get(picked.id);
  const { stage, step, flow } = picked;
  const icon = step ? stepIcon(workflow, step) : stage ? stageIcon(stage.icon) : FlowIcon;
  const tone = stage ? toneOf(workflow, step?.performer?.department ?? stage.department) : "indigo";
  const rows: { label: string; now?: string; was?: string }[] = (now.length ? now : (was ?? [])).map(([label, v]) => ({ label, now: now.length ? v : undefined, was: was?.find((r) => r[0] === label)?.[1] }));
  for (const [label, v] of was ?? []) if (now.length && !now.some((r) => r[0] === label)) rows.push({ label, was: v });
  return (
    <Paper className="zc-panel" withBorder shadow="md" radius="lg" component="section" aria-label={`Settings of ${picked.title}`}>
      <Group wrap="nowrap" align="flex-start" p="md" pb="sm">
        <ThemeIcon variant="light" color={tone} size={40} radius="md">{createElement(icon, { size: 21, strokeWidth: 1.7, "aria-hidden": true })}</ThemeIcon>
        <Stack gap={2} flex={1} miw={0}>
          <Title order={2} size="h5">{step?.name ?? stage?.name ?? flow.name}</Title>
          <Text size="xs" c="dimmed">{[flow.name, step && stage?.name].filter(Boolean).join(" / ")}</Text>
          {change && <Badge color={CHANGE[change].color} variant="light" size="sm" mt={4}>{CHANGE[change].word}</Badge>}
        </Stack>
        <ActionIcon variant="subtle" color="gray" aria-label="Close" onClick={onClose}><X size={16} aria-hidden /></ActionIcon>
      </Group>
      <ScrollArea.Autosize mah="calc(100dvh - 420px)" px="md" type="auto" scrollbars="y">
        {change === "changed" && rows.every((r) => r.now === r.was) && <Text size="sm" mb="sm">{step ? "A detail not listed here changed: a condition, a rule or the form." : "Something inside it changed, or a detail not listed here."}</Text>}
        <dl className="zc-rows">
          {rows.map((r) => {
            const differs = compare && change === "changed" && r.was !== r.now;
            const [a, b] = [r.was?.split("\n") ?? [], r.now?.split("\n") ?? []];
            if (differs && a.length + b.length > 2) {
              // a list: mark only its own lines
              const lines = [...b.map((x) => [x, a.includes(x) ? undefined : "zc-now"]), ...a.filter((x) => !b.includes(x)).map((x) => [x, "zc-was"])] as const;
              return (
                <div key={r.label}>
                  <dt>{r.label}</dt>
                  {lines.map(([x, c]) => <dd key={x} className={c}>{c === "zc-was" && <span className="zc-sr">Removed: </span>}{x}</dd>)}
                </div>
              );
            }
            return (
              <div key={r.label}>
                <dt>{r.label}</dt>
                {differs && r.was && <dd className="zc-was"><span className="zc-sr">Was: </span>{r.was}</dd>}
                {(r.now ?? (!differs && r.was)) && (
                  <dd className={differs ? "zc-now" : undefined} data-gone={change === "removed" || undefined}>
                    {stage && !step && r.label === "Steps"
                      ? steps(stage.tasks).map((t) => (
                          <button type="button" key={t.id} className="zc-link" onClick={() => onPick({ id: `${flow.key}/${stage.key}/${t.id}`, flow, stage, step: t, title: t.name })}>{t.name}</button>
                        ))
                      : (r.now ?? r.was)}
                  </dd>
                )}
              </div>
            );
          })}
        </dl>
      </ScrollArea.Autosize>
      {onAsk && (
        <Group p="md" pt="sm">
          <Button fullWidth variant="light" size="sm" onClick={() => onAsk(picked)}>{askLabel}</Button>
        </Group>
      )}
    </Paper>
  );
}
/** Every change, as a list whose rows open the node. */
export function ChangeList({ rows, workflow, picked, onPick }: { rows: ChangeRow[]; workflow: Workflow; picked?: string; onPick: (p: Picked) => void }) {
  return (
    <ul className="zc-changes">
      {rows.map(({ p, change, where }) => (
        <li key={p.id}>
          <button type="button" data-active={picked === p.id || undefined} onClick={() => onPick(p)}>
            <ChangeMark change={change} />
            {createElement(p.step ? stepIcon(workflow, p.step) : p.stage ? stageIcon(p.stage.icon) : Zap, { size: 16, strokeWidth: 1.7, "aria-hidden": true })}
            <span className="zc-change-name">{p.title}</span>
            <span className="zc-sub">{where}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}
export type ChangeRow = { p: Picked; change: Change; where: string };
/** One row per thing changed: a new or removed flow or stage is one row; inside a changed stage its steps are, and
 * the stage itself when only its own settings did. */
export function changeRows(from: Workflow, to: Workflow): ChangeRow[] {
  const d = diff(from, to);
  return withRemoved(from, to).flows.flatMap((flow): ChangeRow[] => {
    const whole = d.get(flow.key);
    if (!whole) return [];
    const start: Picked = { id: `start:${flow.key}`, flow, title: whole === "changed" ? `How ${flow.name} starts` : flow.name };
    if (whole !== "changed") return [{ p: start, change: whole, where: "Flow" }];
    const stages = flow.stages.flatMap((stage): ChangeRow[] => {
      const id = `${flow.key}/${stage.key}`;
      const change = d.get(id);
      if (!change) return [];
      const inner = steps(stage.tasks).flatMap((step) => {
        const c = d.get(`${id}/${step.id}`);
        return c ? [{ p: { id: `${id}/${step.id}`, flow, stage, step, title: step.name }, change: c, where: stage.short ?? stage.name }] : [];
      });
      return change !== "changed" || !inner.length ? [{ p: { id, flow, stage, title: stage.name }, change, where: "Stage" }] : inner;
    });
    return [...(d.has(start.id) ? [{ p: start, change: "changed" as const, where: "Flow" }] : []), ...stages];
  });
}

/** Saves `doc` (the whole stored document, not only what the canvas draws) as a file. */
export function downloadJson(doc: unknown, name: string) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" }));
  Object.assign(document.createElement("a"), { href: url, download: name }).click();
  URL.revokeObjectURL(url);
}
