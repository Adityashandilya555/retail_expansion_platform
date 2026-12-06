/* Generated from workflow.schema.json by json-schema-to-typescript. Do not edit: run `uv run zm-schema export && pnpm --filter @zm/schema gen`. */

/**
 * One client's `workflow.json` (the class keeps its v1 name; documents are schema v2).
 */
export interface WorkflowV1 {
  schema_version: 4;
  org: Org;
  /**
   * @minItems 1
   */
  flows: [Flow, ...Flow[]];
  subflows?: {
    [k: string]: Subflow;
  };
  fields?: {
    [k: string]: FieldDef;
  };
  forms?: {
    [k: string]: Form;
  };
  apps?: Apps;
  kpis?: Kpi[];
}
export interface Org {
  /**
   * @minItems 1
   */
  departments: [Department, ...Department[]];
  roles?: Role[];
}
export interface Department {
  /**
   * Department key; Operaton candidate groups are derived as `<key>__L<n>`.
   */
  key: string;
  name: string;
  /**
   * Contiguous from 1 (L1 = most junior).
   *
   * @minItems 1
   */
  levels: [Level, ...Level[]];
}
export interface Level {
  n: number;
  name: string;
  /**
   * Which cases this level sees (#56, S3-D4): `own` (started, submitted in, or with an open
   * task of theirs), `department` (own, plus every case that has reached a stage of the
   * department) or `all`. Someone in several departments gets the widest of their levels.
   */
  scope?: "own" | "department" | "all";
}
export interface Role {
  /**
   * Operaton group `role__<key>`.
   */
  key: string;
  name: string;
  /**
   * Display only: the department it sits in, if any.
   */
  department?: string | null;
}
export interface Flow {
  key: string;
  name: string;
  /**
   * What one case is called, e.g. "Site".
   */
  case_label: string;
  case_code: CaseCode;
  start: Start;
  /**
   * @minItems 1
   */
  stages: [Stage | SubflowUse, ...(Stage | SubflowUse)[]];
  /**
   * Who may repair a case of this flow (move it to a stage, skip a stage, reopen it, #243): a
   * user in the department of an entry at its level or above. Unset: the top level of the
   * `management` department; without that department, only platform owners.
   */
  repair_by?: LevelPerformer[] | null;
  /**
   * Who may reassign or delegate this flow's steps (#232). Unset: `level_above`.
   */
  reassign?: ReassignPolicy | null;
  /**
   * Who may correct a submitted value (#260). Unset: client admins only.
   */
  correct_by?: (LevelPerformer | RolePerformer)[] | null;
}
export interface CaseCode {
  /**
   * e.g. `MX-{seq:4}`; must contain `{seq:N}`.
   */
  pattern: string;
}
export interface Start {
  /**
   * @minItems 1
   */
  performers: [
    LevelPerformer | InitiatorPerformer | FieldPerformer | RolePerformer,
    ...(LevelPerformer | InitiatorPerformer | FieldPerformer | RolePerformer)[]
  ];
  form: string;
}
export interface LevelPerformer {
  department: string;
  level: number;
  /**
   * Higher levels of the same department may also do the task.
   */
  or_above?: boolean;
}
export interface InitiatorPerformer {
  /**
   * The person who started the case.
   */
  initiator: true;
}
export interface FieldPerformer {
  /**
   * A `user`-type field filled earlier in the case.
   */
  from_field: string;
}
export interface RolePerformer {
  /**
   * A role of org.roles: whoever holds it when the task is created.
   */
  role: string;
}
export interface Stage {
  key: string;
  name: string;
  department: string;
  /**
   * Stage keys of the same flow that must finish first; several = parallel join.
   */
  after?: string[];
  /**
   * @minItems 1
   */
  tasks: [Task | Parallel | Decision, ...(Task | Parallel | Decision)[]];
  /**
   * Days a case may spend in this stage; longer shows it as overdue (S2-29).
   */
  sla_days?: number | null;
}
export interface Task {
  id: string;
  name: string;
  performer: LevelPerformer | InitiatorPerformer | FieldPerformer | RolePerformer;
  form?: string | null;
  /**
   * Read-only fields from earlier steps shown on this task.
   */
  show?: string[];
  outcomes?: Outcome[];
  approval?: Approval | null;
  skip_if?:
    (FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule) | null;
  route?: Route[];
  /**
   * False: nobody may ask a colleague to help with this step (#232).
   */
  delegable?: boolean;
}
export interface Outcome {
  id: string;
  label: string;
  /**
   * A task id in the same stage, `@close` (close the case) or `@end`; default: next step.
   */
  to?: string | null;
  comment_required?: boolean;
}
export interface Approval {
  /**
   * Approvers in order; each can approve, reject (if allowed) or send back.
   *
   * @minItems 1
   */
  chain: [ApprovalStep, ...ApprovalStep[]];
  /**
   * Whoever submitted the task may approve it too (#217); off: separation of duties.
   */
  allow_self?: boolean;
  /**
   * Where Send back goes: a task of the stage (default: the approved task itself), or several
   * (#52, S3-D6), each a choice the approver makes (outcome `send_back__<task>`).
   */
  send_back_to?: string | string[] | null;
  allow_reject?: boolean;
  /**
   * Reasons an approver picks one of when rejecting (with a comment); none: just the comment.
   */
  reject_reasons?: Option[];
}
export interface ApprovalStep {
  approver: DeptLevel | RelativeApprover | FieldApprover;
  /**
   * The step runs only when this holds (#217); null: always.
   */
  when?:
    (FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule) | null;
}
export interface DeptLevel {
  department: string;
  level: number;
}
export interface RelativeApprover {
  relative: "initiator";
  /**
   * Levels above the initiator's, in the flow's starting department (#217).
   */
  up: number;
}
export interface FieldApprover {
  /**
   * A `user`-type field filled by the approved task or earlier.
   */
  from_field: string;
}
export interface FieldCondition {
  field: string;
  op:
    | "eq"
    | "ne"
    | "gt"
    | "gte"
    | "lt"
    | "lte"
    | "between"
    | "is_set"
    | "is_empty"
    | "contains"
    | "in"
    | "not_in"
    | "contains_any"
    | "contains_all"
    | "is_true"
    | "is_false"
    | "before"
    | "after"
    | "on_or_before"
    | "on_or_after"
    | "is_uploaded";
  /**
   * A literal, a list (`between`: [low, high]; `in`, `not_in`, `contains_any`,
   * `contains_all`: option ids) or `{field}`; absent for the `is_*` ops.
   */
  value?: number | string | number[] | string[] | FieldRef | null;
}
export interface FieldRef {
  /**
   * Compare with another field's value instead of a literal.
   */
  field: string;
}
export interface AllOf {
  /**
   * @minItems 1
   */
  all: [
    FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule,
    ...(FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule)[]
  ];
}
export interface AnyOf {
  /**
   * @minItems 1
   */
  any: [
    FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule,
    ...(FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule)[]
  ];
}
export interface NotOf {
  not: FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule;
}
export interface InitiatorAtLeastRule {
  initiator_at_least: DeptLevel;
}
export interface InitiatorInRule {
  /**
   * A department key: the person who started the case is in it, at any level.
   */
  initiator_in: string;
}
export interface OutcomeRule {
  outcome: OutcomeRef;
}
export interface OutcomeRef {
  task: string;
  /**
   * One of the task's outcome ids.
   */
  is: string;
}
export interface LegacyRule {
  /**
   * A schema v1 rule the migration couldn't type: JUEL the compiler passes through, so live
   * releases keep working. A draft or Publish refuses it: the next release rewrites it.
   */
  legacy: string;
}
export interface Option {
  id: string;
  label: string;
}
export interface Route {
  when: FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule;
  to: string;
  label: string;
}
/**
 * Lanes that run at once; the stage goes on once every lane is done (#215).
 */
export interface Parallel {
  key: string;
  /**
   * Each lane is a sequence of steps, blocks included.
   *
   * @minItems 2
   */
  lanes: [
    [Task | Parallel | Decision, ...(Task | Parallel | Decision)[]],
    [Task | Parallel | Decision, ...(Task | Parallel | Decision)[]],
    ...[Task | Parallel | Decision, ...(Task | Parallel | Decision)[]][]
  ];
}
/**
 * A choice among branches (#215). `first`: the first branch whose rule holds, else
 * `otherwise`; `all`: every branch whose rule holds, at once, else `otherwise`. An empty
 * `otherwise` goes on with the next step.
 */
export interface Decision {
  key: string;
  name: string;
  mode?: "first" | "all";
  /**
   * @minItems 1
   */
  branches: [Branch, ...Branch[]];
  otherwise?: (Task | Parallel | Decision)[];
}
export interface Branch {
  label: string;
  when: FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule;
  /**
   * @minItems 1
   */
  steps: [Task | Parallel | Decision, ...(Task | Parallel | Decision)[]];
}
export interface SubflowUse {
  /**
   * The key of a `subflows` entry.
   */
  use: string;
  /**
   * What the flow's other stages put in `after`; also its call activity's name.
   */
  key: string;
  /**
   * Stage keys of the flow that must finish before the sub-flow starts.
   */
  after?: string[];
}
export interface ReassignPolicy {
  by?: ("level_above" | "same_or_above") | (LevelPerformer | RolePerformer)[];
  reason_required?: boolean;
}
/**
 * A set of stages several flows use (S3-54); one process, called by each user.
 *
 * This interface was referenced by `undefined`'s JSON-Schema definition
 * via the `patternProperty` "^[A-Za-z][A-Za-z0-9_]{0,63}$".
 */
export interface Subflow {
  name: string;
  /**
   * Their `after` names stages of this sub-flow only.
   *
   * @minItems 1
   */
  stages: [Stage, ...Stage[]];
}
export interface FieldDef {
  type:
    | "text"
    | "textarea"
    | "number"
    | "currency"
    | "percent"
    | "date"
    | "date_range"
    | "select"
    | "multi_select"
    | "yes_no"
    | "rating"
    | "user"
    | "address"
    | "checklist"
    | "line_items"
    | "computed"
    | "document"
    | "info";
  label: string;
  required?: boolean;
  options?: Option[] | null;
  document?: DocumentRule | null;
  /**
   * line_items: the rows' labels a new list starts with (amounts left blank), #53.
   */
  template_rows?: string[];
  /**
   * line_items: an earlier line_items field whose rows (labels and amounts) a new list starts
   * with, when the case has it; else `template_rows`.
   */
  seed_from?: string | null;
  /**
   * computed: arithmetic over this form's number, currency, percent and computed fields and
   * `sum(<line_items field>)` (zm_schema.formula); the API computes it on start and submit.
   */
  formula?: string | null;
  /**
   * Release version that added the field (additive versioning, S2-25); publish sets it.
   */
  since?: number | null;
  /**
   * Release version from which the field is required; publish sets it. Sites started on an
   * older release keep its forms (S2-25).
   */
  required_from_version?: number | null;
  /**
   * Hidden from new forms; stored values are kept.
   */
  hidden?: boolean;
  validate?: FieldValidate | null;
  /**
   * Shown only when this holds over the form's values (#221); hidden, it is never required
   * and its value is cleared on submit.
   */
  visible_if?:
    (FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule) | null;
  /**
   * Required when this holds over the form's values (#221).
   */
  required_if?:
    (FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule) | null;
  /**
   * user: who may be picked; unset, the department of the step it assigns, else anyone.
   */
  pick_from?: PickFrom | null;
}
export interface DocumentRule {
  /**
   * Allowed file extensions, e.g. `["pdf", "jpg"]`.
   *
   * @minItems 1
   */
  accept: [string, ...string[]];
  max_mb?: number;
  keep_versions?: boolean;
  /**
   * At least this many files (#221). Either count makes the value a list of files, unless
   * `max_files` is 1.
   */
  min_files?: number | null;
  /**
   * At most this many files (#221).
   */
  max_files?: number | null;
}
/**
 * Checks on a value (#221), in the form and, authoritatively, in the API.
 */
export interface FieldValidate {
  /**
   * number, currency, percent: the least value.
   */
  min?: number | null;
  max?: number | null;
  /**
   * text, textarea: the fewest characters.
   */
  min_length?: number | null;
  max_length?: number | null;
  /**
   * text: a regular expression the whole value matches, e.g. `[0-9]{2}[A-Z]{5}[0-9]{4}`; no
   * look-arounds, back-references or nested repeats (RE2-safe).
   */
  pattern?: string | null;
  /**
   * date: the earliest day.
   */
  min_date?: string | FieldRef | null;
  max_date?: string | FieldRef | null;
  /**
   * What a value that fails `pattern` is told, e.g. "Enter a 15-character GSTIN".
   */
  message?: string | null;
}
/**
 * Who a `user` field may pick (#221): members of `department` at `level` (or above).
 */
export interface PickFrom {
  department: string;
  level?: number;
  or_above?: boolean;
}
export interface Form {
  /**
   * @minItems 1
   */
  sections: [Section, ...Section[]];
}
export interface Section {
  key: string;
  title: string;
  hidden_below_level?: DeptLevel | null;
  /**
   * Who sees the section (#56): `"<dept>"`, `"<dept>:<n>"` (level n or above) or `"*"`;
   * absent = everyone. Its fields drop out of the form and the case's values for anyone else.
   */
  visible_to?: [string, ...string[]] | null;
  /**
   * @minItems 1
   */
  rows: [Cell[], ...Cell[][]];
  /**
   * The section shows only when this holds over the form's values (#221).
   */
  visible_if?:
    (FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule) | null;
  /**
   * Every field of the section is required when this holds (#221).
   */
  required_if?:
    (FieldCondition | AllOf | AnyOf | NotOf | InitiatorAtLeastRule | InitiatorInRule | OutcomeRule | LegacyRule) | null;
}
export interface Cell {
  field: string;
  span?: number;
}
export interface Apps {
  /**
   * Theme preset key (D19).
   */
  theme?: string;
  accent?: string | null;
  nav?: NavItem[];
  pages?: Page[];
}
export interface NavItem {
  page: string;
  label: string;
  /**
   * `"<dept>"` (any level), `"<dept>:<n>"` (level n or above), or `"*"` for everyone (#56).
   *
   * @minItems 1
   */
  visible_to: [string, ...string[]];
}
export interface Page {
  key: string;
  layout: string;
  department?: string | null;
  /**
   * Required for the `case` layout.
   */
  flow?: string | null;
  /**
   * Who may open the page (#56), as a nav item's; absent = whoever its nav items show to.
   */
  visible_to?: [string, ...string[]] | null;
  regions?: {
    [k: string]: BlockRef[];
  };
}
export interface BlockRef {
  block: string;
  props?: {
    [k: string]: unknown;
  };
}
export interface Kpi {
  key: string;
  label: string;
  type: "duration" | "count";
  /**
   * Stage key the measurement starts at.
   */
  from?: string | null;
  to?: string | null;
}
