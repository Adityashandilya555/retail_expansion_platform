// What the shell can draw: layouts by name, blocks by name and version (#27). The agent picks and
// configures them per client by their manifests; it never writes code (AGENTS.md, step 3).
import type { components } from "@zm/api-client";
import type { ComponentType, ReactNode } from "react";
import { ActivityFeed } from "../blocks/activity_feed/Block";
import activityFeedManifest from "../blocks/activity_feed/manifest.json";
import { CaseActivity } from "../blocks/case_activity/Block";
import caseActivityManifest from "../blocks/case_activity/manifest.json";
import { CaseChart } from "../blocks/case_chart/lazy";
import caseChartManifest from "../blocks/case_chart/manifest.json";
import { CaseComments } from "../blocks/case_comments/Block";
import caseCommentsManifest from "../blocks/case_comments/manifest.json";
import { CaseFields } from "../blocks/case_fields/Block";
import caseFieldsManifest from "../blocks/case_fields/manifest.json";
import { CaseHeader } from "../blocks/case_header/Block";
import caseHeaderManifest from "../blocks/case_header/manifest.json";
import { CaseSearch } from "../blocks/case_search/lazy";
import caseSearchManifest from "../blocks/case_search/manifest.json";
import { CaseTable } from "../blocks/case_table/Block";
import caseTableManifest from "../blocks/case_table/manifest.json";
import caseTableManifestV2 from "../blocks/case_table/manifest.v2.json";
import caseTableManifestV3 from "../blocks/case_table/manifest.v3.json";
import caseTableManifestV4 from "../blocks/case_table/manifest.v4.json";
import caseTableManifestV5 from "../blocks/case_table/manifest.v5.json";
import caseTableManifestV6 from "../blocks/case_table/manifest.v6.json";
import caseTableManifestV7 from "../blocks/case_table/manifest.v7.json";
import { CaseTasks } from "../blocks/case_tasks/Block";
import caseTasksManifest from "../blocks/case_tasks/manifest.json";
import caseTasksManifestV2 from "../blocks/case_tasks/manifest.v2.json";
import { DocumentChecklist } from "../blocks/document_checklist/Block";
import documentChecklistManifest from "../blocks/document_checklist/manifest.json";
import flowMapManifest from "../blocks/flow_map/manifest.json";
import { FlowMap } from "../blocks/flow_map/lazy";
import { KpiStrip } from "../blocks/kpi_strip/Block";
import kpiStripManifest from "../blocks/kpi_strip/manifest.json";
import kpiStripManifestV2 from "../blocks/kpi_strip/manifest.v2.json";
import kpiStripManifestV3 from "../blocks/kpi_strip/manifest.v3.json";
import kpiStripManifestV4 from "../blocks/kpi_strip/manifest.v4.json";
import { OwnedCases } from "../blocks/owned_cases/Block";
import ownedCasesManifest from "../blocks/owned_cases/manifest.json";
import { StagePipeline } from "../blocks/stage_pipeline/Block";
import stagePipelineManifest from "../blocks/stage_pipeline/manifest.json";
import { TaskInbox } from "../blocks/task_inbox/Block";
import { TrendChart } from "../blocks/trend_chart/lazy";
import trendChartManifest from "../blocks/trend_chart/manifest.json";
import { WelcomeHero } from "../blocks/welcome_hero/Block";
import welcomeHeroManifest from "../blocks/welcome_hero/manifest.json";
import welcomeHeroManifestV2 from "../blocks/welcome_hero/manifest.v2.json";
import welcomeHeroManifestV3 from "../blocks/welcome_hero/manifest.v3.json";
import taskInboxManifest from "../blocks/task_inbox/manifest.json";
import taskInboxManifestV2 from "../blocks/task_inbox/manifest.v2.json";
import taskInboxManifestV3 from "../blocks/task_inbox/manifest.v3.json";
import { CaseLayout } from "../layouts/case/Layout";
import caseManifest from "../layouts/case/manifest.json";
import { StandardLayout } from "../layouts/standard/Layout";
import standardManifest from "../layouts/standard/manifest.json";

export type AppUi = components["schemas"]["AppUi"];
export type UiPage = components["schemas"]["Page"];
export type BlockRef = components["schemas"]["BlockRef"];

/** A block's `manifest.json`: where it may go and which props it takes (JSON Schema, no styling props). */
export type BlockManifest = {
  name: string;
  version: number;
  description: string;
  regions: string[];
  props: Record<string, unknown>;
};
/** `props` have passed the manifest's schema. */
export type BlockProps = { props: Record<string, unknown>; ui: AppUi; page: UiPage };
export type BlockEntry = { manifest: BlockManifest; Block: ComponentType<BlockProps> };
/**
 * Block name → manifest version → block. The shell keeps every version a live release uses (D14), and
 * draws the newest one that takes a page's props (pages name no version).
 */
export type BlockRegistry = Record<string, Record<number, BlockEntry>>;

/** A layout's `manifest.json`: its named regions, in drawing order. */
export type LayoutManifest = {
  name: string;
  version: number;
  description: string;
  /** Page properties the layout needs, e.g. `flow` for `case`. */
  requires?: string[];
  /** A region takes the blocks whose manifest lists it, or the region it `takes` the blocks of (catalogue.json shows
   * them as `allowed_blocks`). */
  regions: { key: string; description: string; max?: number; takes?: string }[];
};
/** Whether a block may go in a region. */
export const fits = (block: BlockManifest, region: LayoutManifest["regions"][number]) => block.regions.includes(region.takes ?? region.key);
/** Only non-empty regions are passed. */
/** `regions`: each non-empty region drawn; `placed`: the names of the blocks in each, in order (the case layout opens
 * the tab holding `case_comments` when a link names a comment); `tabs`: the page's own order and names of its tabs. */
export type LayoutProps = { regions: Partial<Record<string, ReactNode>>; placed?: Partial<Record<string, string[]>>; tabs?: UiPage["tabs"] };
export type LayoutEntry = { manifest: LayoutManifest; Layout: ComponentType<LayoutProps> };

/** Every block the shell can draw (task_inbox #30; the case blocks #92; kpi_strip, case_activity #94; batch 2, S2-12). */
export const blocks: BlockRegistry = {
  // v2 adds `view: panel` (S3-40)
  task_inbox: { 1: { manifest: taskInboxManifest, Block: TaskInbox }, 2: { manifest: taskInboxManifestV2, Block: TaskInbox }, 3: { manifest: taskInboxManifestV3, Block: TaskInbox } },
  // v2 adds `tabs` (S3-36), v3 `view: cards` and `subtitle_fields` (S3-40), v4 `filters` (issue 256), v5
  // `status_of` (issue 465), v6 the `case_priority` column (issue 558), v7 `views` (issue 731); older versions stay for releases placed on
  // them (D14), drawn by the same block
  case_table: {
    1: { manifest: caseTableManifest, Block: CaseTable },
    2: { manifest: caseTableManifestV2, Block: CaseTable },
    3: { manifest: caseTableManifestV3, Block: CaseTable },
    4: { manifest: caseTableManifestV4, Block: CaseTable },
    5: { manifest: caseTableManifestV5, Block: CaseTable },
    6: { manifest: caseTableManifestV6, Block: CaseTable },
    7: { manifest: caseTableManifestV7, Block: CaseTable },
  },
  case_header: { 1: { manifest: caseHeaderManifest, Block: CaseHeader } },
  case_fields: { 1: { manifest: caseFieldsManifest, Block: CaseFields } },
  // v2 adds `open_steps` (issue 463)
  case_tasks: { 1: { manifest: caseTasksManifest, Block: CaseTasks }, 2: { manifest: caseTasksManifestV2, Block: CaseTasks } },
  case_activity: { 1: { manifest: caseActivityManifest, Block: CaseActivity } },
  case_comments: { 1: { manifest: caseCommentsManifest, Block: CaseComments } },
  // v2 adds `view: cards` (S3-40), v3 `title` and up to 8 tiles (issue 459), v4 a tile's `card`, `tone` and `accent`
  kpi_strip: {
    1: { manifest: kpiStripManifest, Block: KpiStrip },
    2: { manifest: kpiStripManifestV2, Block: KpiStrip },
    3: { manifest: kpiStripManifestV3, Block: KpiStrip },
    4: { manifest: kpiStripManifestV4, Block: KpiStrip },
  },
  // batch 2 (S2-12)
  stage_pipeline: { 1: { manifest: stagePipelineManifest, Block: StagePipeline } },
  flow_map: { 1: { manifest: flowMapManifest, Block: FlowMap } },
  document_checklist: { 1: { manifest: documentChecklistManifest, Block: DocumentChecklist } },
  // the cases that belong to the open one (issue 728)
  owned_cases: { 1: { manifest: ownedCasesManifest, Block: OwnedCases } },
  // presentation blocks (S3-40); trend_chart's chart library loads only on a page that places it
  // welcome_hero v2 adds `behind`, `pattern`, `ground` and `start`
  welcome_hero: { 1: { manifest: welcomeHeroManifest, Block: WelcomeHero }, 2: { manifest: welcomeHeroManifestV2, Block: WelcomeHero }, 3: { manifest: welcomeHeroManifestV3, Block: WelcomeHero } },
  trend_chart: { 1: { manifest: trendChartManifest, Block: TrendChart } },
  activity_feed: { 1: { manifest: activityFeedManifest, Block: ActivityFeed } },
  // the design library on client pages (D19b), loaded only on a page that places one
  case_search: { 1: { manifest: caseSearchManifest, Block: CaseSearch } },
  case_chart: { 1: { manifest: caseChartManifest, Block: CaseChart } },
};

export const layouts: Record<string, LayoutEntry> = {
  standard: { manifest: standardManifest, Layout: StandardLayout },
  case: { manifest: caseManifest, Layout: CaseLayout },
};
