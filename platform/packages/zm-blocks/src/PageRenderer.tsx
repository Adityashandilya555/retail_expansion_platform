import { Alert, Badge, Button, Code, Group, Text, UnstyledButton } from "@mantine/core";
import { ajv } from "@zm/forms";
import { Component, createContext, useContext, useEffect, type CSSProperties, type ReactNode } from "react";
import { blocks, fits, layouts, type AppUi, type BlockRef, type BlockRegistry, type LayoutManifest, type UiPage } from "./registry";

type Region = LayoutManifest["regions"][number];

/** What `/app/cases/:code` draws when the release has no `case` page for the case's flow. */
export function defaultCasePage(flow: string): UiPage {
  return {
    key: "case",
    layout: "case",
    flow,
    regions: {
      header: [{ block: "case_header", props: {} }],
      overview: [{ block: "case_fields", props: {} }],
      tasks: [{ block: "case_tasks", props: {} }],
      activity: [
        { block: "case_activity", props: {} },
        { block: "case_comments", props: {} },
      ],
    },
  };
}

/** The page `/app/cases/:code` draws for `flow`: the release's first `case` page for it, or the
 * built-in one when there is none or it places no block at all (an empty page drew a blank screen;
 * coverage refuses one at Publish, this keeps an already published release usable). */
export function casePageFor(pages: readonly UiPage[], flow: string): UiPage {
  const found = pages.find((p) => p.layout === "case" && p.flow === flow);
  const placed = found && Object.values(found.regions ?? {}).some((refs) => (refs ?? []).length > 0);
  return found && placed ? found : defaultCasePage(flow);
}

/** Visible stand-in for anything the shell can't draw; the rest of the page keeps working. `outdated`: Publish checks every
 * page, so what this build doesn't know comes from a newer one (a tab left open over an update). */
function Placeholder({ name, problem, outdated = false }: { name: string; problem: string; outdated?: boolean }) {
  return (
    <Alert variant="outline" color="gray" title="This part of the page can't be shown">
      {outdated && (
        <Group gap="sm" mb="xs">
          <Text size="sm">The app was probably updated after you opened it here.</Text>
          <Button variant="light" size="compact-sm" onClick={() => window.location.reload()}>
            Reload
          </Button>
        </Group>
      )}
      <Text size={outdated ? "xs" : "sm"} c={outdated ? "dimmed" : undefined}>
        <Code>{name}</Code>: {problem}
      </Text>
    </Alert>
  );
}

/** Turns a block that throws while rendering into a placeholder (React logs the error). */
class Boundary extends Component<{ name: string; children: ReactNode }, { problem: string | null }> {
  override state = { problem: null as string | null };

  static getDerivedStateFromError(error: unknown) {
    return { problem: error instanceof Error ? error.message : String(error) };
  }

  override render() {
    return this.state.problem === null ? this.props.children : <Placeholder name={this.props.name} problem={this.state.problem} />;
  }
}

function Slot({ at, region, index, page, ui, registry }: { at: BlockRef; region: Region; index: number; page: UiPage; ui: AppUi; registry: BlockRegistry }) {
  // A page names no block version: it draws the newest one that takes its props, so a page placed on
  // an older version keeps drawing it (zm_schema.validate() accepts the same props).
  // ponytail: a block fits a region if any version does; check per version if versions ever differ in regions
  const versions = Object.values(registry[at.block] ?? {}).reverse(); // newest first
  const [latest] = versions;
  const entry = versions.find((v) => ajv.validate(v.manifest.props, at.props)); // Ajv caches by schema object
  let problem: string | null = null;
  if (!latest) problem = "unknown block";
  else if (!versions.some((v) => fits(v.manifest, region))) problem = `not allowed in region "${region.key}"`;
  else if (region.max !== undefined && index >= region.max) problem = `region "${region.key}" takes at most ${region.max}`;
  else if (!entry) {
    ajv.validate(latest.manifest.props, at.props);
    problem = ajv.errorsText(ajv.errors, { dataVar: "props" });
  }

  useEffect(() => {
    if (problem) console.error(`[zm-blocks] page "${page.key}", region "${region.key}", ${at.block}: ${problem}`);
  }, [problem, page.key, region.key, at.block]);

  if (!entry || problem) return <Placeholder name={at.block} problem={problem ?? ""} outdated={!entry} />;
  return <entry.Block props={at.props} ui={ui} page={page} />;
}

/** One block as a person points at it: its page, its place there and what it is. */
export type PointedBlock = { page: string; region: string; index: number; block: string; title?: string };
/** While set, each block shows its name, and pressing it gives it here in place of opening anything (issue 740: a preview's
 * "Show block names"). */
export const PointAtBlocks = createContext<((block: PointedBlock) => void) | null>(null);

const titleOf = (at: BlockRef) => {
  const { title } = (at.props ?? {}) as { title?: unknown };
  return typeof title === "string" ? title : undefined;
};

/** Covers a block, so that a press names it and reaches nothing in it. */
function Point({ at, onPick }: { at: PointedBlock; onPick: (block: PointedBlock) => void }) {
  return (
    <UnstyledButton
      aria-label={`Copy the name of ${at.title ?? at.block}, ${at.region} ${at.index + 1}`}
      onClick={() => onPick(at)}
      style={{ position: "absolute", inset: 0, zIndex: 5, borderRadius: "var(--mantine-radius-md)", outline: "2px dashed var(--mantine-primary-color-filled)", outlineOffset: 2 }}
    >
      <Badge variant="filled" tt="none" style={{ position: "absolute", top: -10, insetInlineEnd: 12 }}>
        {at.title ? `${at.title} (${at.block})` : at.block}
      </Badge>
    </UnstyledButton>
  );
}

/** Draws a release's page: its layout, and each region's blocks from the registry. */
export function PageRenderer({ page, ui, registry = blocks }: { page: UiPage; ui: AppUi; registry?: BlockRegistry }) {
  const layout = layouts[page.layout];
  const point = useContext(PointAtBlocks);
  useEffect(() => {
    if (!layout) console.error(`[zm-blocks] page "${page.key}": unknown layout "${page.layout}"`);
  }, [layout, page.key, page.layout]);
  if (!layout) return <Placeholder name={page.key} problem={`unknown layout "${page.layout}"`} />;

  // the block's place in the page (regions in layout order): blocks fade and rise in, each
  // --zm-stagger after the one before (motion.css, S3-37)
  let order = 0;
  const regions = Object.fromEntries(
    layout.manifest.regions.flatMap((region) => {
      const refs = page.regions[region.key] ?? [];
      if (refs.length === 0) return [];
      const slots = refs.map((at, i) => (
        <div key={`${i}:${at.block}`} className="zm-enter" style={{ "--i": order++, ...(point && { position: "relative" }) } as CSSProperties}>
          {point && <Point at={{ page: page.key, region: region.key, index: i, block: at.block, title: titleOf(at) }} onPick={point} />}
          {/* covered: nothing in it takes a key either, and the page stays the same page when it is uncovered */}
          <div inert={point !== null} style={{ display: "contents" }}>
            <Boundary name={at.block}>
              <Slot at={at} region={region} index={i} page={page} ui={ui} registry={registry} />
            </Boundary>
          </div>
        </div>
      ));
      return [[region.key, slots]];
    }),
  );
  const placed = Object.fromEntries(Object.entries(page.regions).map(([key, refs]) => [key, (refs ?? []).map((at) => at.block)]));
  return <layout.Layout regions={regions} placed={placed} tabs={page.tabs} />;
}
