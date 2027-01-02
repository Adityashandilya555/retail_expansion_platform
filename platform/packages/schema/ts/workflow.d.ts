/* Generated from workflow.schema.json by json-schema-to-typescript. Do not edit: run `uv run zm-schema export && pnpm --filter @zm/schema gen`. */

/**
 * One client's `workflow.json` (the class keeps its v1 name; documents are schema v9).
 */
export interface WorkflowV1 {
  schema_version: 9;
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
  /**
   * Over whose cases the client's KPIs are counted (S3-41); absent: `viewer`. A KPI's own
   * `scope` wins.
   */
  kpi_scope?: ("viewer" | "client" | "switchable") | null;
  date_rules?: DateRule[];
  /**
   * Master data lists (S3-56): their columns; their rows are the client's data.
   */
  lists?: DataList[];
  /**
   * Rule tables (#228): matrices such as region × category × amount → approver level.
   */
  rules?: {
    [k: string]: RuleTable;
  };
  /**
   * The numbers a client admin may change with no publish (issue 494); a rule reads one with
   * `{limit: <key>}` in place of a number.
   */
  limits?: {
    [k: string]: Limit;
  };
  /**
   * Events from outside (issue 244): webhooks a wait step can wait for.
   */
  events?: EventDef[];
  brief?: Brief;
  checks?: Checks;
}
export interface Org {
  /**
   * @minItems 1
   */
  departments: [Department, ...Department[]];
  roles?: Role[];
  /**
   * Issue 256, opt-in: set only for region-wise groups (`region_from` approvers); none, and
   * no region group, column or approver exists.
   */
  regions?: Region[];
  /**
   * Issue 257; unset: DEFAULT_TIMEZONE, Sunday off.
   */
  calendar?: Calendar | null;
  /**
   * Currency, number and date format, country; unset: DEFAULT_LOCALE (India).
   */
  locale?: Locale | null;
  /**
   * Issue 332: people (and their open tasks) to move when this draft is published; a
   * department or level that goes needs one while people are in it.
   */
  moves?: OrgMove[];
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
  /**
   * Which cases its holders see (issue 510): `own`, `all`, `{region_from}` (their region's) or
   * `{when}` (those meeting a condition). The widest of a person's levels and roles wins. Unset:
   * the role adds no reach. A role that sets anything but `all` limits who sees what, as a level's
   * `scope` does: people with no membership and no such role then see their own cases only.
   */
  sees?: ("own" | "all") | SeesRegion | SeesWhen | null;
  /**
   * What its holders may do to a case they see, on every flow with the control (issue 510).
   */
  may?: ("withdraw" | "hold")[];
  /**
   * Its holders only look (issue 510): no step, flow start, control or capability names it.
   */
  read_only?: boolean;
}
/**
 * The cases of the holder's region (issue 510): those whose `region_from` field holds the
 * region the client admin gave the person with the role. A holder without one sees only
 * their own.
 */
export interface SeesRegion {
  /**
   * A `select` field whose option ids are the `org.regions` keys.
   */
  region_from: string;
}
/**
 * The cases whose fields meet a typed condition (issue 510), e.g. every flagship store.
 */
export interface SeesWhen {
  /**
   * Over the case's latest field values: fields only, no outcome, stage or initiator.
   */
  when:
    | FieldCondition
    | SumCondition
    | CountCondition
    | AllOf
    | AnyOf
    | NotOf
    | InitiatorAtLeastRule
    | InitiatorInRule
    | PersonRule
    | OutcomeRule
    | StageRule
    | RuleOutputRule
    | LegacyRule;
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
   * `contains_all`: option ids) or `{field}`, a field of its kind: a number, a date, a text (`eq`,
   * `ne`) or a select with the same options (`eq`, `ne`), or, on a number, `{limit}`, one the
   * client's admin may change (issue 494); absent for the `is_*` ops. A date's
   * literal is YYYY-MM-DD, or `today` or an offset from it (`P30D`, `-P1M`) in the client's
   * timezone (issue 497).
   */
  value?: number | string | number[] | string[] | FieldRef | LimitRef | null;
  /**
   * What a comparison answers when a field it reads is empty (issue 492): `no_match` (null
   * too, but then the draft warns when the field may be empty), `match`, or `{ask}`: a person
   * fills it first, when the rule turns on it. `ask` only where a case can wait: a step's skip
   * rule and routes, a decision's branches and an approval step's `when`.
   */
  if_empty?: ("no_match" | "match") | AskEmpty | null;
}
export interface FieldRef {
  /**
   * Compare with another field's value instead of a literal.
   */
  field: string;
}
export interface LimitRef {
  /**
   * Compare with a limit the client's admin may change (issue 494): a key of `limits`.
   */
  limit: string;
}
export interface AskEmpty {
  ask: LevelPerformer;
}
/**
 * The case stops at the rule until one of them fills the empty field.
 */
export interface LevelPerformer {
  department: string;
  level: number;
  /**
   * Higher levels of the same department may also do the task.
   */
  or_above?: boolean;
}
/**
 * The total of a line_items field's amounts, compared as a number: `{sum, op, value}`.
 */
export interface SumCondition {
  sum: string;
  op: "eq" | "ne" | "gt" | "gte" | "lt" | "lte" | "between";
  value: number | number[] | FieldRef | LimitRef;
  /**
   * As a field's; the total is empty until every row has an amount.
   */
  if_empty?: ("no_match" | "match") | null;
}
/**
 * How many rows a line_items field has (0 until it is filled): `{count, op, value}`.
 */
export interface CountCondition {
  count: string;
  op: "eq" | "ne" | "gt" | "gte" | "lt" | "lte" | "between";
  value: number | number[] | FieldRef | LimitRef;
}
export interface AllOf {
  /**
   * @minItems 1
   */
  all: [
    (
      | FieldCondition
      | SumCondition
      | CountCondition
      | AllOf
      | AnyOf
      | NotOf
      | InitiatorAtLeastRule
      | InitiatorInRule
      | PersonRule
      | OutcomeRule
      | StageRule
      | RuleOutputRule
      | LegacyRule
    ),
    ...(
      | FieldCondition
      | SumCondition
      | CountCondition
      | AllOf
      | AnyOf
      | NotOf
      | InitiatorAtLeastRule
      | InitiatorInRule
      | PersonRule
      | OutcomeRule
      | StageRule
      | RuleOutputRule
      | LegacyRule
    )[]
  ];
}
export interface AnyOf {
  /**
   * @minItems 1
   */
  any: [
    (
      | FieldCondition
      | SumCondition
      | CountCondition
      | AllOf
      | AnyOf
      | NotOf
      | InitiatorAtLeastRule
      | InitiatorInRule
      | PersonRule
      | OutcomeRule
      | StageRule
      | RuleOutputRule
      | LegacyRule
    ),
    ...(
      | FieldCondition
      | SumCondition
      | CountCondition
      | AllOf
      | AnyOf
      | NotOf
      | InitiatorAtLeastRule
      | InitiatorInRule
      | PersonRule
      | OutcomeRule
      | StageRule
      | RuleOutputRule
      | LegacyRule
    )[]
  ];
}
export interface NotOf {
  not:
    | FieldCondition
    | SumCondition
    | CountCondition
    | AllOf
    | AnyOf
    | NotOf
    | InitiatorAtLeastRule
    | InitiatorInRule
    | PersonRule
    | OutcomeRule
    | StageRule
    | RuleOutputRule
    | LegacyRule;
}
export interface InitiatorAtLeastRule {
  initiator_at_least: DeptLevel;
}
export interface DeptLevel {
  department: string;
  level: number;
}
export interface InitiatorInRule {
  /**
   * A department key: the person who started the case is in it, at any level.
   */
  initiator_in: string;
}
/**
 * Where a person is in the org (issue 493): `{person, is}`. One of their departments fits all
 * of `is`, so someone in Finance L1 and Legal L3 isn't "Finance L3". It reads what they were when
 * they started the case, did the step or were picked, not what they became since.
 */
export interface PersonRule {
  person: "initiator" | PersonField | PersonDid;
  is: PersonPlace;
  /**
   * What it answers when there is nobody: the field is empty, or the step was skipped or ended by
   * its deadline. Null: `no_match`, and the draft warns when the field may be empty.
   */
  if_empty?: ("no_match" | "match") | null;
}
export interface PersonField {
  /**
   * A `user` field that holds one person.
   */
  field: string;
}
export interface PersonDid {
  /**
   * A step done before: whoever submitted it, the last time it was done.
   */
  did: string;
}
/**
 * What a person is asked to be (issue 493): in the org, or a role's holder; not both.
 */
export interface PersonPlace {
  department?: string | null;
  level?: number | null;
  /**
   * Higher levels fit too.
   */
  or_above?: boolean;
  region?: string | null;
  /**
   * A key of `org.roles`, held now or covered for.
   */
  role?: string | null;
}
export interface OutcomeRule {
  outcome: OutcomeRef;
}
export interface OutcomeRef {
  task: string;
  /**
   * One of the task's outcome ids, or a waiting start-case step's result: completed, rejected or
   * withdrawn.
   */
  is: string;
}
/**
 * A stage's result (issue 216): `completed`, `rejected` (an approval with `on_reject:
 * end_stage`, or a watch with `end_stage`, issue 392) or `skipped` (its `run_if` didn't hold).
 * Only a later stage's `run_if` reads it.
 */
export interface StageRule {
  stage: string;
  is: "completed" | "rejected" | "skipped";
}
/**
 * An output of a rule table (issue 228), as its `rule` step set it: `{rule, output, is}`.
 */
export interface RuleOutputRule {
  /**
   * The key of a `rules` table; a `rule` step for it runs before this point.
   */
  rule: string;
  output: string;
  is: boolean | number | string;
}
export interface LegacyRule {
  /**
   * A schema v1 rule the migration couldn't type: JUEL the compiler passes through, so live
   * releases keep working. A draft or Publish refuses it: the next release rewrites it.
   */
  legacy: string;
}
export interface Region {
  /**
   * Operaton groups `<dept>__L<n>__r_<key>` (issue 256).
   */
  key: string;
  name: string;
}
/**
 * Issue 257: the client's working week, for `count: working` SLAs and the dates people see.
 * Holidays are data (`app.holidays`), not part of the workflow.
 */
export interface Calendar {
  /**
   * IANA name: deadlines and the times people see are in it.
   */
  timezone?: string;
  /**
   * The days nobody works, e.g. ["sat", "sun"].
   *
   * @maxItems 6
   */
  weekly_off?:
    | []
    | ["mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"]
    | ["mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun", "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"]
    | [
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"
      ]
    | [
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"
      ]
    | [
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"
      ]
    | [
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun",
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"
      ];
  /**
   * With regions set: a `select` field whose option ids are the region keys; a regional
   * holiday then moves only the deadlines of cases in that region. None: company-wide only.
   */
  region_field?: string | null;
  /**
   * Issue 515: when a deadline read from a date field ends on its day, in `timezone`, e.g.
   * "18:00".
   */
  day_end?: string;
  /**
   * Issue 515: with `count: working`, where a deadline's date that is a day off goes: the working
   * day after it, the one before, or nowhere.
   */
  date_on_day_off?: "next" | "previous" | "keep";
}
/**
 * How the client writes money, numbers, dates and addresses: set by the agent (`set_locale`)
 * from where the client works. Unset: India (INR, en-IN grouping with lakh and crore, Indian
 * addresses), the platform's first market, so a workflow written before it reads as it did.
 */
export interface Locale {
  /**
   * ISO 4217 code of every currency field, e.g. "INR", "AED", "GBP".
   */
  currency?: string;
  /**
   * BCP 47 tag numbers and dates are written in, e.g. "en-IN" (12,50,000; lakh and crore),
   * "en-AE", "en-GB" (1,250,000): a language, then an optional script and region, as browsers
   * take them (`LANGUAGE_TAG`).
   */
  number_format?: string;
  /**
   * ISO 3166-1 alpha-2 code: the address field's regions and postal code, sample data.
   */
  country?: string;
}
/**
 * Issue 332: where the people of a department (or one level of it) go when a release changes
 * the org. `from` names the live release's org, `to` the draft's. Publish moves their
 * memberships and rewrites their open tasks' candidate groups; the release carries the moves
 * it was published with, and the next draft starts with none. The agent writes them
 * (`renumber_levels`, `move_department`), never the owner by hand.
 */
export interface OrgMove {
  from: OrgPlace;
  to: OrgPlace;
}
/**
 * A department, or one of its levels, in an org move (#332).
 */
export interface OrgPlace {
  department: string;
  /**
   * Unset: every level, each to the same number.
   */
  level?: number | null;
}
export interface Flow {
  key: string;
  name: string;
  /**
   * What one case is called, e.g. "Site", "Work order", "Franchisee".
   */
  case_label: string;
  /**
   * Its plural, e.g. "Sites", "Branches"; unset: `case_label` + "s" (`plural_label`).
   */
  case_label_plural?: string | null;
  /**
   * What its cases look like in tiles and lists, picked for what a case is (e.g. "store" for a
   * site, "wrench" for a work order); unset: "folder".
   */
  icon?:
    | (
        | "badge-check"
        | "banknote"
        | "boxes"
        | "briefcase"
        | "building-2"
        | "calendar"
        | "camera"
        | "car"
        | "chart-column"
        | "clipboard-check"
        | "factory"
        | "file-check"
        | "file-signature"
        | "file-text"
        | "flag"
        | "folder"
        | "gavel"
        | "globe"
        | "graduation-cap"
        | "hammer"
        | "handshake"
        | "hard-hat"
        | "heart-pulse"
        | "house"
        | "inbox"
        | "key"
        | "landmark"
        | "layout-dashboard"
        | "leaf"
        | "list-checks"
        | "mail"
        | "map-pin"
        | "package"
        | "paint-roller"
        | "palette"
        | "pen-tool"
        | "phone"
        | "plane"
        | "receipt"
        | "rocket"
        | "ruler"
        | "scale"
        | "search"
        | "settings"
        | "shield-check"
        | "shopping-cart"
        | "stethoscope"
        | "store"
        | "truck"
        | "user-check"
        | "users"
        | "utensils"
        | "wallet"
        | "warehouse"
        | "wrench"
        | "zap"
      )
    | null;
  case_code: CaseCode;
  start: Start;
  /**
   * Empty only in a draft (issue 536): Publish refuses a flow with no stage.
   */
  stages: (Stage | SubflowUse)[];
  /**
   * Who may repair a case of this flow (move it to a stage, skip a stage, reopen it, #243): a
   * user in the department of a level entry at its level or above, or a role entry's holders
   * (#511). Unset: only platform owners, through the console; no department name is special.
   */
  repair_by?: (LevelPerformer1 | RolePerformer)[] | null;
  /**
   * Who may see, take, reassign and release this flow's steps besides the people they are for
   * (#232, issue 501). Unset: `level_above`, and level 2 and above of the department see them.
   */
  reassign?: ReassignPolicy | null;
  /**
   * Who may give an open step more time than its deadline, and up to how many days (issue 720).
   * Unset: whoever `reassign` lets move the step, without a limit.
   */
  extend_by?: ExtendPolicy | null;
  /**
   * Who may correct a submitted value (#260), each entry any field or only some (issue 476).
   * Unset: client admins, any field.
   */
  correct_by?: (CorrectLevel | CorrectRole)[] | null;
  /**
   * Who sees "Taken by <name>" on a step someone else has, until it ends (issue 500). A status
   * only: it opens nothing, whatever `reassign` says. Unset: both; `[]`: nobody.
   */
  taken_visible_to?: ("previous_holder" | "group")[] | null;
  /**
   * Cases of this flow start by themselves, every period (issue 246).
   */
  schedule?: Schedule | null;
  /**
   * The business statuses a case of this flow passes through, set by `sets_status` (#231), the
   * lowest rank first.
   */
  statuses?: StatusDef[];
  /**
   * Which status a case shows when several departments set one (issue 465). `highest_rank`: the
   * one furthest down `statuses`; a lower one set later doesn't replace it, until a repair moves or
   * reopens the case. `last_change`: the last one set. `per_department`: the last one of each
   * department, side by side; its main status is the highest rank.
   */
  status_from?: "last_change" | "highest_rank" | "per_department";
  /**
   * Withdraw, hold and close a running case (issue 220, issue 526). Unset: none of them.
   */
  controls?: FlowControls | null;
  /**
   * Who hears about what (#231). Unset: the defaults (task assigned to its performer in the
   * app, approved and rejected to the initiator by email, and so is a deadline that rejected the
   * case or pressed a button that ends it (issue 516), escalated to its targets in the app; a
   * step taken, released or reassigned to whoever held it, help asked and answered to the other
   * person, in the app: issue 500); `[]`: nobody. The case's history records them either way.
   */
  notify?: NotifyRule[] | null;
  /**
   * Watch rules over the whole flow (issue 249): each runs in the stages that can change a
   * field it reads. Notify only: a step needs a stage's watch.
   */
  watch?: Watch[];
  /**
   * Who a person may escalate an open step of this flow to, by hand (issue 248): the step
   * stays open and the target gets an "Escalation" task with the reason. Unset: steps can't be
   * escalated by hand (and the flow's stage processes compile without the escalation event).
   */
  escalate_to?: ["next_level" | DeptLevel | RolePerformer, ...("next_level" | DeptLevel | RolePerformer)[]] | null;
  /**
   * What that does to the step (issue 506). `note`: nothing, the target answers its task with a
   * note. `add`: the target may do the step too, and `reassign`: only the target may (both as an
   * SLA's escalation); whoever held it lets go of it, and no task is opened.
   */
  escalate_action?: "note" | "add" | "reassign";
  /**
   * Steps the console or a client admin may send to many running cases at once (issue 248).
   */
  broadcasts?: Broadcast[];
  /**
   * Who may start an on-demand step, or a held-up stage early, on one case (#394).
   */
  start_rules?: StartRule[];
  /**
   * Fields that identify a case: no two cases may hold the same value (#481).
   */
  unique?: UniqueRule[];
  /**
   * How urgent its cases are (issue 558): lists show it, and a step that sets no `priority` of
   * its own takes it. Unset: cases have no priority.
   */
  priority?: CasePriority | null;
  /**
   * The case of another flow each of its cases belongs to (issue 728). Unset: none.
   */
  belongs_to?: BelongsTo | null;
}
export interface CaseCode {
  /**
   * e.g. `MX-{seq:4}`; must contain `{seq:N}`.
   */
  pattern: string;
  /**
   * A field whose value is the case's business code, e.g. its CA code (issue 482): it shows
   * beside the case code once it is filled, and an event or a link finds the case by either. A
   * `unique` rule on that field alone, which refuses clashes, keeps two cases from sharing one.
   */
  field?: string | null;
}
export interface Start {
  /**
   * @minItems 1
   */
  performers: [
    LevelPerformer1 | InitiatorPerformer | FieldAssignee | PeopleFromFieldPerformer | RolePerformer,
    ...(LevelPerformer1 | InitiatorPerformer | FieldAssignee | PeopleFromFieldPerformer | RolePerformer)[]
  ];
  form: string;
}
export interface LevelPerformer1 {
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
/**
 * A step's `{from_field}`, with who does it when the field is empty (issue 488).
 */
export interface FieldAssignee {
  /**
   * A `user`-type field filled earlier in the case.
   */
  from_field: string;
  /**
   * Needed where some way to the step leaves the field empty; null: the field is always
   * filled by then.
   */
  fallback?: DeptLevel | RolePerformer | null;
}
export interface RolePerformer {
  /**
   * A role of org.roles: whoever holds it when the task is created.
   */
  role: string;
}
export interface PeopleFromFieldPerformer {
  /**
   * A `user` field with `multiple: true`: each person named in it may take the task (#250).
   */
  people_from_field: string;
  /**
   * Who gets the step when the field is empty (issue 488), as `FieldAssignee.fallback`.
   */
  fallback?: DeptLevel | RolePerformer | null;
}
export interface Stage {
  key: string;
  name: string;
  /**
   * A short name for tight places (S3-40), e.g. "LOI", "CA CODE"; null: the name.
   */
  short?: string | null;
  /**
   * The stage's icon (S3-40), a Lucide name; null: a generic one.
   */
  icon?:
    | (
        | "badge-check"
        | "banknote"
        | "boxes"
        | "briefcase"
        | "building-2"
        | "calendar"
        | "camera"
        | "car"
        | "chart-column"
        | "clipboard-check"
        | "factory"
        | "file-check"
        | "file-signature"
        | "file-text"
        | "flag"
        | "folder"
        | "gavel"
        | "globe"
        | "graduation-cap"
        | "hammer"
        | "handshake"
        | "hard-hat"
        | "heart-pulse"
        | "house"
        | "inbox"
        | "key"
        | "landmark"
        | "layout-dashboard"
        | "leaf"
        | "list-checks"
        | "mail"
        | "map-pin"
        | "package"
        | "paint-roller"
        | "palette"
        | "pen-tool"
        | "phone"
        | "plane"
        | "receipt"
        | "rocket"
        | "ruler"
        | "scale"
        | "search"
        | "settings"
        | "shield-check"
        | "shopping-cart"
        | "stethoscope"
        | "store"
        | "truck"
        | "user-check"
        | "users"
        | "utensils"
        | "wallet"
        | "warehouse"
        | "wrench"
        | "zap"
      )
    | null;
  department: string;
  /**
   * What must happen first, all of it. A stage key: that stage of the same flow completed
   * (`{stage, needs: ended}`: it is over, however it went). A `StepRef` (#409) waits only for one
   * step of that stage. An `AnyTrigger` (issue 547) takes some of several: the stage starts once
   * enough of them are met, and only once; the others go on.
   */
  after?: (string | StageRef | StepRef | AnyTrigger)[];
  /**
   * What happens when a trigger in `after` can no longer be met (issue 546), e.g. its step was
   * skipped or its stage rejected. `skip`: this stage is skipped, once each stage it waits on is
   * over or its trigger met (an `any`: as soon as it is met, or too few of it are left); the stages
   * after it follow their own triggers. `start`: it starts anyway. `wait`: it waits, on Needs
   * attention, until someone starts it or the trigger is met after all. `{reason, sets_status}`: the
   * case is rejected. Required when a trigger can fail.
   * A `run_if` that doesn't hold once the triggers are met counts as not met too (issue 483); only
   * with `start` it skips the stage, as without an `if_not_met`.
   */
  if_not_met?: ("skip" | "start" | "wait") | NotMetReject | null;
  /**
   * Its steps, in order. Empty only in a draft (issue 536): Publish refuses a stage with none.
   */
  tasks: (Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[];
  /**
   * Days a case may spend in this stage; longer shows it as overdue (S2-29).
   */
  sla_days?: number | null;
  /**
   * Issue 520: what `sla_days` counts, as a step's `sla.count`: every day, or the client's
   * working days (`org.calendar`, holidays skipped).
   */
  sla_count?: "calendar" | "working";
  /**
   * The stage runs only when this holds (#216); else it is skipped (result `skipped`) and its
   * successors go on, unless `if_not_met` says to wait or to reject the case. It reads what the
   * steps in `after` filled and decided. Null: always.
   */
  run_if?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  sets_status?: StageStatuses | null;
  /**
   * Watch rules while this stage runs (issue 249).
   */
  watch?: Watch[];
  /**
   * Steps that undo this stage's work if the case closes (or is rejected or withdrawn) after the
   * stage finished, e.g. refund a deposit (issue 247). Each stage's steps run in order; the cleanup
   * of every finished stage opens at the same time, and the case ends once all are done. A stage
   * still running at the close gets only the steps that name a step it did (`undoes`, issue 525);
   * a stage an `end_stage` reject ended did finish, so it gets its cleanup; a stage that ran twice
   * (moved back) gets it twice, or once where a step has `undoes`. A flow's own stages
   * only, and a cleanup step can't close the case or end a stage. It is a step like any other: a
   * `skip_if` leaves it out when there is nothing to undo, e.g. no token was paid (issue 524).
   */
  cleanup?: CleanupTask[];
}
/**
 * A whole stage in another's `after`, saying what it needs (issue 546); its bare key is the
 * same as `needs: success`.
 */
export interface StageRef {
  stage: string;
  /**
   * `success`: the stage completed. `ended`: it is over, however it went (completed, rejected
   * or skipped).
   */
  needs?: "success" | "ended";
  /**
   * What a repair back to that stage does to this one, once started (issue 550). Null: this
   * stage is cancelled and runs again after it; one with a gate of its own (it waits for a step or
   * an `any`, or has `if_not_met`) keeps going, as `keep_going`.
   */
  if_reopened?: ("keep_going" | "pause" | "restart") | null;
}
/**
 * A milestone (#409): a step of another stage of the flow, in a stage's `after`. The stage
 * starts once the step has gone its normal way on (its approval chain passed); with `outcome`,
 * only when that outcome was chosen. A step in a for-each: once every item's has. When that can
 * no longer happen, the waiting stage's `if_not_met` says what does (issue 546).
 */
export interface StepRef {
  stage: string;
  step: string;
  outcome?: string | null;
  /**
   * `ended`: the stage also starts once the step's stage is over without it: a skipped or
   * rejected step holds nothing up.
   */
  needs?: "success" | "ended";
  /**
   * What reopening that step does to this stage, once started (issue 550); null: `keep_going`.
   */
  if_reopened?: ("keep_going" | "pause" | "restart") | null;
}
/**
 * Several triggers in an `after`, of which some are enough (issue 547): `{any: [a, b]}`, any
 * one of them; `{any: [a, b, c], at_least: 2}`, two of them, whichever.
 */
export interface AnyTrigger {
  /**
   * @minItems 1
   * @maxItems 10
   */
  any:
    | [string | StageRef | StepRef]
    | [string | StageRef | StepRef, string | StageRef | StepRef]
    | [string | StageRef | StepRef, string | StageRef | StepRef, string | StageRef | StepRef]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ]
    | [
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef,
        string | StageRef | StepRef
      ];
  at_least?: number;
}
/**
 * Reject the case when a trigger can no longer be met (issue 546).
 */
export interface NotMetReject {
  /**
   * Why, as the case's people read it, e.g. "Legal didn't clear the title".
   */
  reason: string;
  /**
   * A key of the flow's `statuses` the case then shows.
   */
  sets_status?: string | null;
}
export interface Task {
  id: string;
  name: string;
  performer: LevelPerformer1 | InitiatorPerformer | FieldAssignee | PeopleFromFieldPerformer | RolePerformer;
  form?: string | null;
  /**
   * Read-only fields from earlier steps shown on this task.
   */
  show?: string[];
  /**
   * Those of `show` that may not be filled yet when this step opens, e.g. by a step of a stage
   * still running beside (issue 483): each reads "Not filled yet" until it is. Without this,
   * `show` takes only fields filled before.
   */
  show_unfilled?: string[];
  /**
   * A multi_select filled before this step that says which documents it asks for (issue 557):
   * each of its options is the key of a document field on this step's form. A picked one is
   * required here, the others aren't on the form.
   */
  documents_from?: string | null;
  outcomes?: Outcome[];
  approval?: Approval | null;
  skip_if?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  route?: Route[];
  /**
   * Due date, reminders, escalation and breach of the performer's step (#219).
   */
  sla?: Sla | null;
  /**
   * None: Operaton's default, 50 (#250).
   */
  priority?: ("low" | "normal" | "high" | "urgent") | PriorityRule | null;
  /**
   * False: nobody may ask a colleague to help with this step (#232).
   */
  delegable?: boolean;
  /**
   * Earlier steps of the flow whose doers may not do this one (issue 504), e.g. the checklist a
   * verdict is on: whoever submitted one of them in this case can't take the step or be given it.
   * An approval keeps its task's doer out by itself (`Approval.allow_self`).
   */
  not_done_by?: string[];
  /**
   * Who sees the answers saved but not submitted yet (issue 478): `holder` only whoever holds the
   * step, `holder_and_supervisors` also those who may reassign it, `step_group` also the people the
   * step is offered to.
   */
  draft_visible_to?: "holder" | "holder_and_supervisors" | "step_group";
  /**
   * What the form opens with when the step comes back to be done again (issue 474):
   * `previous_answers` what was last submitted on it, `latest_values` what the case holds now for
   * its fields, `empty` nothing.
   */
  on_return?: "previous_answers" | "latest_values" | "empty";
  /**
   * A key of the flow's `statuses`: the case shows it once the task completes (#231).
   */
  sets_status?: string | null;
  /**
   * What this step waits for once the case gets to it (issue 548), as a stage's `after`: steps
   * or whole stages of the flow, its own stage's other steps too. The step before it in its lane
   * still comes first: steps that wait only for their own triggers go in lanes of their own. Not in
   * a for-each or a sub-flow, nor on a watch's, a cleanup or a broadcast step.
   */
  after?: (string | StageRef | StepRef | AnyTrigger)[];
  /**
   * What happens when a trigger in `after` can no longer be met, as a stage's: `skip` this step,
   * `start` it anyway, `wait` for someone to start it, or reject the case.
   */
  if_not_met?: ("skip" | "start" | "wait") | NotMetReject | null;
  /**
   * False: a side step (issue 507). The case goes on past it as it opens, and its stage ends
   * without it.
   */
  holds_stage?: boolean;
  /**
   * What happens to a side step still open when its stage ends: it may still be done until the
   * case ends (`stay_open`), it is closed (`close`), or the case waits for it before it completes
   * (`move_to_case`).
   */
  at_stage_end?: "stay_open" | "close" | "move_to_case";
  /**
   * Who may let a case go on without this step when its team is late (issue 775): a user in the
   * department of a level entry at its level or above, or a role entry's holders. Empty: nobody.
   * The step stays open beside the case, and may still be done until the case ends. Only on the
   * one step of a parallel block's lane; it can't end or move its stage, or the case.
   */
  go_on_without?: (LevelPerformer1 | RolePerformer)[];
}
export interface Outcome {
  id: string;
  label: string;
  /**
   * A task id in the same stage, `@reject` (reject the case, issue 552), `@close` (close it) or
   * `@end`; default: next step.
   */
  to?: string | null;
  /**
   * `@reject` always needs a comment: it is why the case was rejected.
   */
  comment_required?: boolean;
  /**
   * With `@reject`: reasons to pick one of, as an approval's; none: just the comment.
   */
  reject_reasons?: Option[];
  /**
   * A key of the flow's `statuses`: choosing this outcome sets it (wins over the task's).
   */
  sets_status?: string | null;
}
export interface Option {
  id: string;
  label: string;
}
export interface Approval {
  /**
   * Approvers in order; each can approve, reject (if allowed) or send back.
   *
   * @minItems 1
   */
  chain: [ApprovalStep, ...ApprovalStep[]];
  /**
   * Whoever did the task may approve it too (#217): submitted it, helped fill it in, or corrected
   * its values since; off: separation of duties.
   */
  allow_self?: boolean;
  /**
   * Issue 503: when everyone who could take an approval step did the work themselves or decided
   * another step of it: a role or a level gets the step too, or `allow_with_reason` lets whoever did
   * the work decide with a written reason. Null: it waits for a client admin.
   */
  if_all_barred?: "allow_with_reason" | RoleApprover | DeptLevel | null;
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
  /**
   * What a reject does (#216): `reject_case` (issue 552; the default since v8, `close_case`
   * before) ends the whole case as rejected; `close_case` ends it as closed, a neutral stop;
   * `end_stage` ends this stage with the result `rejected` (later stages decide with `run_if`);
   * `{to: <task>}` sends it back to a task of the stage.
   */
  on_reject?: ("reject_case" | "close_case" | "end_stage") | RejectTo;
  /**
   * What happens to an approval already given when a repair reopens the step, or an earlier one
   * it follows (issue 550): `re_approve` asks for it again; `keep` lets it stand. A repair of the
   * whole stage always asks again.
   */
  if_reopened?: "re_approve" | "keep";
  /**
   * Applies to every approval step of the chain (#219) without an `sla` of its own.
   */
  sla?: Sla | null;
  sets_status?: ApprovalStatuses | null;
}
export interface ApprovalStep {
  approver:
    LevelApprover | RelativeApprover | FieldApprover | RuleApprover | ManagerApprover | RegionApprover | RoleApprover;
  /**
   * The step runs only when this holds (#217); null: always.
   */
  when?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  /**
   * Issue 218. `one`: one person of the approver's group decides. `all`: `of` people of the
   * group each decide, and all must approve; `at_least`: `k` approvals of `of` are enough. Each
   * is a different person; a reject or a send-back by any one of them ends the step.
   */
  mode?: "one" | "all" | "at_least";
  /**
   * `all` and `at_least`: how many people decide.
   */
  of?: number | null;
  /**
   * `at_least`: how many approvals are enough, at most `of`.
   */
  k?: number | null;
  /**
   * This step's own deadline settings (issue 519), instead of all of the approval's `sla`; unset:
   * the approval's. An empty one: no deadline.
   */
  sla?: Sla | null;
  /**
   * What the step is called in an inbox and the case's history (issue 505), e.g. "Publish the
   * licence"; unset: the task's name and who approves.
   */
  name?: string | null;
  /**
   * What the approver fills in (issue 505), e.g. the date of the approval: asked for and saved
   * only with Approve. Mode `one` only: several people would write over each other's answers.
   */
  form?: string | null;
  /**
   * The later stages of the same flow that need this approval (issue 844), by key. When a new
   * release adds the approval, a running site already past its step is asked for it and goes on; it
   * waits only before these stages, and at its end. None: it waits only at its end.
   */
  needed_by?: string[];
}
export interface LevelApprover {
  department: string;
  level: number;
  /**
   * Issue 502: a level above may take the step too, one with a later step of its own in the
   * same chain left out.
   */
  or_above?: boolean;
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
export interface RuleApprover {
  /**
   * A `rules` table whose `rule` step runs before the approval (#228).
   */
  rule: string;
  /**
   * Its `group` output: the candidate group, e.g. `finance__L3`, the step goes to.
   */
  output: string;
}
export interface ManagerApprover {
  /**
   * Issue 256: whose reporting manager approves, the initiator's or a `user` field's person.
   */
  manager_of: string;
  /**
   * 1: their manager; 2: their manager's manager.
   */
  up?: 1 | 2;
  /**
   * Who gets the step when there's no such manager; null: the start or submit is refused.
   */
  fallback?: DeptLevel | null;
}
export interface RegionApprover {
  department: string;
  level: number;
  /**
   * Issue 256: a `select` field whose option ids are the `org.regions` keys; the step goes to
   * `<dept>__L<n>__r_<region>`, that level's members in the case's region.
   */
  region_from: string;
}
export interface RoleApprover {
  /**
   * Issue 509: a role of `org.roles`; the step goes to `role__<key>`, whoever holds it then.
   */
  role: string;
}
export interface Sla {
  /**
   * A duration from the task's creation, or a date field.
   */
  due?: string | DueField | null;
  /**
   * Reminders the worker sends: a plain duration is how long before `due`.
   */
  remind?: (string | Reminder)[];
  escalate?: Escalation[];
  on_breach?: Breach | null;
  /**
   * Issue 257: `working` counts days on the client's working days (`org.calendar`, holidays
   * skipped) and is set by the worker; `calendar` counts every hour, as the engine does. A reminder,
   * an escalation or `on_breach` may have its own.
   */
  count?: "calendar" | "working";
}
export interface DueField {
  /**
   * A `date` field: the task is due on that date, when the day ends (`Calendar.day_end`).
   */
  field: string;
}
export interface Reminder {
  /**
   * How long after `from`; `PT0S`: right then.
   */
  after?: string | null;
  /**
   * How long before the due date.
   */
  before?: string | null;
  /**
   * `due`: the task's due date, and it moves with it. `created`: when the task opened.
   */
  from?: "due" | "created";
  /**
   * Issue 518: what the days of `after` or `before` count, as the SLA's `count`; unset: as that
   * says. The due date it may count from keeps the SLA's own.
   */
  count?: ("calendar" | "working") | null;
}
export interface Escalation {
  /**
   * How long after `from`; `PT0S`: right then.
   */
  after?: string | null;
  /**
   * How long before the due date.
   */
  before?: string | null;
  /**
   * `due`: the task's due date, and it moves with it. `created`: when the task opened.
   */
  from?: "due" | "created";
  /**
   * Issue 518: what the days of `after` or `before` count, as the SLA's `count`; unset: as that
   * says. The due date it may count from keeps the SLA's own.
   */
  count?: ("calendar" | "working") | null;
  /**
   * `next_level`: the level above the performer's (each chain link's, for an approval).
   * `holders_manager` (issue 256): the reporting manager of whoever holds the task then, added by
   * the worker. `performer` (issue 516), with `notify` only: whoever holds the task, else those it
   * is offered to.
   */
  to: "next_level" | "initiator" | "holders_manager" | "performer" | DeptLevel | RolePerformer | FieldPerformer;
  /**
   * With `next_level` (issue 519): who it goes to from a step at its department's top level,
   * which has no level above: a role, a level, or the holder's manager. Needed there.
   */
  top_level_to?: ("holders_manager" | DeptLevel | RolePerformer) | null;
  /**
   * `add`: the target may also do the task. `reassign`: only the target may. `notify` (issue
   * 516): the target is told, once, and the step stays as it is.
   */
  action?: "add" | "reassign" | "notify";
  /**
   * With `notify`: how the target is told; unset: `in_app`.
   */
  channel?: ("email" | "in_app") | null;
}
export interface FieldPerformer {
  /**
   * A `user`-type field filled earlier in the case.
   */
  from_field: string;
}
/**
 * What ends the step when it is late (`escalate` holds what happens to it before that).
 */
export interface Breach {
  /**
   * How long after `from`; `PT0S`: right then.
   */
  after?: string | null;
  /**
   * How long before the due date.
   */
  before?: string | null;
  /**
   * `due`: the task's due date, and it moves with it. `created`: when the task opened.
   */
  from?: "due" | "created";
  /**
   * Issue 518: what the days of `after` or `before` count, as the SLA's `count`; unset: as that
   * says. The due date it may count from keeps the SLA's own.
   */
  count?: ("calendar" | "working") | null;
  /**
   * `approve`, `reject`: an approval's own outcomes. `send_back`: an approval's, or a task's to
   * an earlier step (`to`). `outcome`: a task's button (`outcome`) is taken, with its routes.
   * `end_stage`: ends the stage with the result `rejected`. `reject_case`, `close_case`: ends the
   * case as rejected or closed.
   */
  do: "approve" | "reject" | "send_back" | "outcome" | "end_stage" | "reject_case" | "close_case";
  /**
   * A task's `send_back`: the earlier task of the stage it goes back to, past its skip rule.
   */
  to?: string | null;
  /**
   * `outcome`: the id of one of the task's `outcomes`.
   */
  outcome?: string | null;
  /**
   * Why, as the case's header and history show it, e.g. "No reply in 30 days".
   */
  reason?: string | null;
  /**
   * A key of the flow's `statuses`, set once this has happened; wins over the button's.
   */
  sets_status?: string | null;
}
export interface RejectTo {
  /**
   * A task of the same stage: a reject sends the case back there to rework (#216).
   */
  to: string;
}
/**
 * Each a key of the flow's `statuses` (#231).
 */
export interface ApprovalStatuses {
  /**
   * Set by the last approval of the chain.
   */
  approved?: string | null;
  rejected?: string | null;
  sent_back?: string | null;
}
export interface Route {
  when:
    | FieldCondition
    | SumCondition
    | CountCondition
    | AllOf
    | AnyOf
    | NotOf
    | InitiatorAtLeastRule
    | InitiatorInRule
    | PersonRule
    | OutcomeRule
    | StageRule
    | RuleOutputRule
    | LegacyRule;
  /**
   * A task id in the same stage, or an ending as a button's (issue 495): `@reject`, `@close` or
   * `@end`.
   */
  to: string;
  /**
   * With `@reject` it is why the case was rejected, as its people read it: nobody is asked.
   */
  label: string;
  /**
   * The decision button this route follows (issue 496): once it is chosen, its routes are tried
   * in order, and when none holds the case goes where the button leads. Required on a task with
   * `outcomes`, not allowed on one without.
   */
  outcome?: string | null;
  /**
   * With `@reject` or `@close`: a key of the flow's `statuses` the case then shows (wins over the
   * button's and the task's).
   */
  sets_status?: string | null;
}
export interface PriorityRule {
  when:
    | FieldCondition
    | SumCondition
    | CountCondition
    | AllOf
    | AnyOf
    | NotOf
    | InitiatorAtLeastRule
    | InitiatorInRule
    | PersonRule
    | OutcomeRule
    | StageRule
    | RuleOutputRule
    | LegacyRule;
  then: "low" | "normal" | "high" | "urgent";
  otherwise?: "low" | "normal" | "high" | "urgent";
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
    [
      Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep,
      ...(Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[]
    ],
    [
      Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep,
      ...(Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[]
    ],
    ...[
      Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep,
      ...(Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[]
    ][]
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
  otherwise?: (Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[];
}
export interface Branch {
  label: string;
  when:
    | FieldCondition
    | SumCondition
    | CountCondition
    | AllOf
    | AnyOf
    | NotOf
    | InitiatorAtLeastRule
    | InitiatorInRule
    | PersonRule
    | OutcomeRule
    | StageRule
    | RuleOutputRule
    | LegacyRule;
  /**
   * @minItems 1
   */
  steps: [
    Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep,
    ...(Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[]
  ];
}
/**
 * A step with no performer: the worker opens a case of another flow (#223).
 */
export interface StartCaseStep {
  id: string;
  name: string;
  start_case: StartCase;
}
export interface StartCase {
  /**
   * The key of the flow whose case this step opens.
   */
  flow: string;
  /**
   * Child start-form field <- field of this case filled before the step.
   */
  map?: {
    [k: string]: string;
  };
  /**
   * True: the stage waits until the opened case ends, then routes on `<step>_result`.
   */
  wait?: boolean;
  /**
   * At most this many cases of `flow` in one chain of cases that open each other (issue 487);
   * needed where flows do. Past it the step opens none and the case goes on; with `wait` its result
   * is `withdrawn`.
   */
  limit?: number | null;
}
/**
 * The steps once per item of a list (issue 218); the stage goes on once each item's steps
 * are done, or once `until` holds. Its steps can't jump out of the block.
 */
export interface ForEachBlock {
  key: string;
  /**
   * A multi_select (its picked options), checklist (its ticked items) or line_items (its rows)
   * field filled before the block.
   */
  for_each: string;
  /**
   * @minItems 1
   */
  steps: [
    Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep,
    ...(Task | Parallel | Decision | StartCaseStep | ForEachBlock | WaitStep | IntegrationStep | RuleStep)[]
  ];
  /**
   * `parallel`: every item at once. `sequential` (issue 262): one item at a time, in the
   * order `blocks.for_each_items` lists them, the next once the one before is done.
   */
  order?: "parallel" | "sequential";
  /**
   * Issue 262, sequential only: checked after each item is done, over what the block's steps
   * fill or decide; once it holds, no further item starts and the stage goes on. Each item
   * starts the fields it reads that the block fills as empty.
   */
  until?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
}
/**
 * A step with no performer: the stage waits until a date, for a while (issue 220), or for an
 * event from outside (issue 244).
 */
export interface WaitStep {
  id: string;
  name: string;
  wait: WaitFor;
}
export interface WaitFor {
  /**
   * A `date` field filled before the step: the stage goes on on that date.
   */
  until?: string | null;
  /**
   * How long the stage waits, from when it reaches the step.
   */
  after?: string | null;
  /**
   * A key of `events` (issue 244): the stage waits until that event arrives for the case.
   */
  event?: string | null;
  /**
   * With `event`: how long to wait for it, from reaching the step; then `on_timeout`.
   */
  timeout?: string | null;
  /**
   * With `timeout`: `remind` opens a follow-up task for the stage's department, then waits
   * again; `close_case` closes the case; `{to}` goes to that step.
   */
  on_timeout?: ("remind" | "close_case") | TimeoutTo | null;
}
export interface TimeoutTo {
  /**
   * A step of the same stage the case goes to instead.
   */
  to: string;
}
/**
 * A step with no performer: the worker runs a connector (#245).
 */
export interface IntegrationStep {
  id: string;
  name: string;
  integration: Integration;
}
export interface Integration {
  /**
   * Which built-in connector runs the step (`zm_schema.connectors` describes each).
   */
  connector: "http_post" | "email" | "pdf_letter" | "gstin_verify" | "pan_verify" | "penny_drop";
  /**
   * `http_post` and the verifications only: the name of the client's endpoint, e.g. `erp`. The
   * owner sets its URL and secret in the console under this name; the workflow never holds them.
   */
  connection?: string | null;
  /**
   * What the connector gets: param <- a field filled before the step, or a literal, in whose
   * text `{{field}}` puts that field's value.
   */
  inputs: {
    /**
     * This interface was referenced by `undefined`'s JSON-Schema definition
     * via the `patternProperty` "^[A-Za-z0-9_-]{1,64}$".
     */
    [k: string]: FieldRef | boolean | number | string;
  };
  /**
   * What it gives back: result -> the field it fills.
   */
  outputs?: {
    /**
     * This interface was referenced by `undefined`'s JSON-Schema definition
     * via the `patternProperty` "^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$".
     */
    [k: string]: string;
  };
  /**
   * Where the case goes when the other side refuses the data (e.g. an invalid GSTIN), so a
   * person can correct it. Null: the step waits under "Needs attention".
   */
  on_error?: TimeoutTo | null;
}
/**
 * A step with no performer: the engine looks the case up in a rule table (#228).
 */
export interface RuleStep {
  id: string;
  name: string;
  /**
   * The key of a `rules` table.
   */
  rule: string;
}
/**
 * Each a key of the flow's `statuses` (#231).
 */
export interface StageStatuses {
  start?: string | null;
  end?: string | null;
}
/**
 * React when a value changes mid-stage (issue 249): when `when` starts to hold while a stage
 * runs, do `then`. Compiled as a non-interrupting conditional event subprocess of the stage's
 * process (a flow's watch: of each stage whose forms fill a field it reads).
 */
export interface Watch {
  key: string;
  /**
   * Fields only: no outcome, stage or initiator rule.
   */
  when:
    | FieldCondition
    | SumCondition
    | CountCondition
    | AllOf
    | AnyOf
    | NotOf
    | InitiatorAtLeastRule
    | InitiatorInRule
    | PersonRule
    | OutcomeRule
    | StageRule
    | RuleOutputRule
    | LegacyRule;
  then: WatchThen;
  /**
   * Fire each time a write leaves the rule holding, not once per case; needs a `when` that
   * reads one field.
   */
  repeat?: boolean;
}
/**
 * What a watch does when its rule starts to hold: exactly one of these.
 */
export interface WatchThen {
  /**
   * A step that opens at once beside the stage's own (its stage waits for it too, unless
   * its `holds_stage` is false). A stage's
   * watch only; its outcomes and routes stay within it (no `to` a task, no `@end`).
   */
  add_step?: Task | null;
  notify?: [WatchNotice, ...WatchNotice[]] | null;
  /**
   * Exit criterion (#392): close the case as `closed:<stage>`, as a reject with `close_case`
   * does (cleanup included). A stage's watch only; it fires once.
   */
  close_case?: true | null;
  /**
   * Exit criterion (#392): end the stage with the result `rejected`, as a reject with
   * `end_stage` does (later stages decide with `run_if`). A stage's watch only; it fires once.
   */
  end_stage?: true | null;
}
export interface WatchNotice {
  to: "performer" | "initiator" | "holders_manager" | DeptLevel | RolePerformer | FieldPerformer;
  channel: "email" | "in_app";
}
/**
 * A step that undoes a stage's work once the case closes (issue 247).
 */
export interface CleanupTask {
  id: string;
  name: string;
  performer: LevelPerformer1 | InitiatorPerformer | FieldAssignee | PeopleFromFieldPerformer | RolePerformer;
  form?: string | null;
  /**
   * Read-only fields from earlier steps shown on this task.
   */
  show?: string[];
  /**
   * Those of `show` that may not be filled yet when this step opens, e.g. by a step of a stage
   * still running beside (issue 483): each reads "Not filled yet" until it is. Without this,
   * `show` takes only fields filled before.
   */
  show_unfilled?: string[];
  /**
   * A multi_select filled before this step that says which documents it asks for (issue 557):
   * each of its options is the key of a document field on this step's form. A picked one is
   * required here, the others aren't on the form.
   */
  documents_from?: string | null;
  outcomes?: Outcome[];
  approval?: Approval | null;
  skip_if?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  route?: Route[];
  /**
   * Due date, reminders, escalation and breach of the performer's step (#219).
   */
  sla?: Sla | null;
  /**
   * None: Operaton's default, 50 (#250).
   */
  priority?: ("low" | "normal" | "high" | "urgent") | PriorityRule | null;
  /**
   * False: nobody may ask a colleague to help with this step (#232).
   */
  delegable?: boolean;
  /**
   * Earlier steps of the flow whose doers may not do this one (issue 504), e.g. the checklist a
   * verdict is on: whoever submitted one of them in this case can't take the step or be given it.
   * An approval keeps its task's doer out by itself (`Approval.allow_self`).
   */
  not_done_by?: string[];
  /**
   * Who sees the answers saved but not submitted yet (issue 478): `holder` only whoever holds the
   * step, `holder_and_supervisors` also those who may reassign it, `step_group` also the people the
   * step is offered to.
   */
  draft_visible_to?: "holder" | "holder_and_supervisors" | "step_group";
  /**
   * What the form opens with when the step comes back to be done again (issue 474):
   * `previous_answers` what was last submitted on it, `latest_values` what the case holds now for
   * its fields, `empty` nothing.
   */
  on_return?: "previous_answers" | "latest_values" | "empty";
  /**
   * A key of the flow's `statuses`: the case shows it once the task completes (#231).
   */
  sets_status?: string | null;
  /**
   * What this step waits for once the case gets to it (issue 548), as a stage's `after`: steps
   * or whole stages of the flow, its own stage's other steps too. The step before it in its lane
   * still comes first: steps that wait only for their own triggers go in lanes of their own. Not in
   * a for-each or a sub-flow, nor on a watch's, a cleanup or a broadcast step.
   */
  after?: (string | StageRef | StepRef | AnyTrigger)[];
  /**
   * What happens when a trigger in `after` can no longer be met, as a stage's: `skip` this step,
   * `start` it anyway, `wait` for someone to start it, or reject the case.
   */
  if_not_met?: ("skip" | "start" | "wait") | NotMetReject | null;
  /**
   * False: a side step (issue 507). The case goes on past it as it opens, and its stage ends
   * without it.
   */
  holds_stage?: boolean;
  /**
   * What happens to a side step still open when its stage ends: it may still be done until the
   * case ends (`stay_open`), it is closed (`close`), or the case waits for it before it completes
   * (`move_to_case`).
   */
  at_stage_end?: "stay_open" | "close" | "move_to_case";
  /**
   * Who may let a case go on without this step when its team is late (issue 775): a user in the
   * department of a level entry at its level or above, or a role entry's holders. Empty: nobody.
   * The step stays open beside the case, and may still be done until the case ends. Only on the
   * one step of a parallel block's lane; it can't end or move its stage, or the case.
   */
  go_on_without?: (LevelPerformer1 | RolePerformer)[];
  /**
   * The step of the stage it undoes, e.g. the payment its refund gives back (issue 525): it
   * opens if that step was done, whether or not the stage had finished. Done: it went its normal
   * way on (its approval passed); in a for-each, for any item. Null: it opens if the stage had
   * finished.
   */
  undoes?: string | null;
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
   * The stages of the flow that must complete before the sub-flow starts; as a stage's, but
   * whole stages only.
   */
  after?: (string | StageRef | AnyTrigger)[];
  /**
   * As a stage's.
   */
  if_not_met?: ("skip" | "start" | "wait") | NotMetReject | null;
}
/**
 * Who may see, take, reassign and release a step that isn't theirs (issues 232 and 501).
 */
export interface ReassignPolicy {
  by?: ("level_above" | "same_or_above") | (PolicyLevel | PolicyRole)[];
  reason_required?: boolean;
  /**
   * Whoever holds a step may give it to others who could do it (issue 712), and nothing else.
   */
  holder?: boolean;
  exceptions?: PolicyException[];
}
/**
 * A department level (that level and above) in a `reassign` policy, maybe on a condition.
 */
export interface PolicyLevel {
  department: string;
  level: number;
  /**
   * Higher levels of the same department may also do the task.
   */
  or_above?: boolean;
  /**
   * Only for cases whose latest field values meet it (issue 501), e.g. a region or an amount.
   * It reads fields only, and one it can't read (not filled yet) admits nobody.
   */
  when?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
}
/**
 * A role's holders in a `reassign` policy, maybe on a condition. A role that `sees` a region
 * or a condition acts only on the cases it reaches.
 */
export interface PolicyRole {
  /**
   * A role of org.roles: whoever holds it when the task is created.
   */
  role: string;
  /**
   * As a level entry's `when`.
   */
  when?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
}
/**
 * Who acts on one stage's or one step's work instead of the flow's `by` (issue 501). The
 * most specific one that fits a step decides: a step's, then a stage's, then the rest.
 */
export interface PolicyException {
  /**
   * A stage of the flow, or of a sub-flow it uses. Not with `step`.
   */
  stage?: string | null;
  /**
   * A task of the flow, with its approval steps.
   */
  step?: string | null;
  /**
   * `approvals`: only the approval steps; `work`: only the tasks themselves; unset: both. On
   * its own, those of the whole flow.
   */
  only?: ("approvals" | "work") | null;
  by: ("level_above" | "same_or_above") | (PolicyLevel | PolicyRole)[];
}
/**
 * Who may give a step more time (issue 720), always with a reason. A request goes to the first
 * whose `max_days` covers it, all the extensions of that step together, and up from there when
 * they don't answer. Nobody gives time to a step they hold.
 */
export interface ExtendPolicy {
  /**
   * @minItems 1
   * @maxItems 5
   */
  rungs:
    | [ExtendRung]
    | [ExtendRung, ExtendRung]
    | [ExtendRung, ExtendRung, ExtendRung]
    | [ExtendRung, ExtendRung, ExtendRung, ExtendRung]
    | [ExtendRung, ExtendRung, ExtendRung, ExtendRung, ExtendRung];
  exceptions?: ExtendException[];
}
/**
 * Who may give a step more time, and how much (issue 720).
 */
export interface ExtendRung {
  /**
   * `level_above`: a member of the stage's department above the step's level; `top_level`: at
   * the department's highest level; or a department level or a role that is named.
   */
  who: ("level_above" | "top_level" | "client_admins") | (LevelPerformer1 | RolePerformer);
  /**
   * The most days a step gets in all with their word. Unset, on the last one only: no limit.
   */
  max_days?: number | null;
}
/**
 * Who decides for one stage's or one step's work instead; a step's own counts first.
 */
export interface ExtendException {
  stage?: string | null;
  step?: string | null;
  /**
   * @minItems 1
   * @maxItems 5
   */
  rungs:
    | [ExtendRung]
    | [ExtendRung, ExtendRung]
    | [ExtendRung, ExtendRung, ExtendRung]
    | [ExtendRung, ExtendRung, ExtendRung, ExtendRung]
    | [ExtendRung, ExtendRung, ExtendRung, ExtendRung, ExtendRung];
}
/**
 * A department level (that level and above) that may correct values.
 */
export interface CorrectLevel {
  department: string;
  level: number;
  /**
   * Higher levels of the same department may also do the task.
   */
  or_above?: boolean;
  /**
   * Unset: every field.
   */
  only?: CorrectOnly | null;
}
/**
 * The fields an entry of `correct_by` reaches (issue 476): all that any of these names.
 */
export interface CorrectOnly {
  fields?: string[];
  /**
   * The fields on these forms: a step's, or the start form.
   */
  forms?: string[];
  /**
   * The fields on the forms these departments fill in: their steps', and the start form of a
   * flow they start.
   */
  departments?: string[];
}
/**
 * A role whose holders may correct values.
 */
export interface CorrectRole {
  /**
   * A role of org.roles: whoever holds it when the task is created.
   */
  role: string;
  /**
   * Unset: every field.
   */
  only?: CorrectOnly | null;
}
/**
 * Start a case of the flow every period (issue 246), by the system user.
 */
export interface Schedule {
  /**
   * `P<n>Y|M|W|D`, one unit, positive, e.g. `P3M`.
   */
  every: string;
  /**
   * The cycles' anchor; unset, 2000-01-01 (calendar-aligned). A future date runs nothing.
   */
  starts?: string | null;
  /**
   * One case per matching case of that flow, instead of one case per cycle.
   */
  for_each?: ForEach | null;
  /**
   * With `for_each`: fields copied from that case, under the same ids.
   */
  copy_fields?: string[];
}
export interface ForEach {
  /**
   * The flow whose cases each get one scheduled case.
   */
  flow: string;
  /**
   * Which of them: ended well, still running, or every one.
   */
  status?: "completed" | "open" | "any";
}
export interface StatusDef {
  key: string;
  /**
   * What the case header and the case table show.
   */
  label: string;
}
/**
 * What may be done to a running case besides its steps (issue 220); unset: nothing.
 */
export interface FlowControls {
  /**
   * Ends the case as `withdrawn`: every open task goes.
   */
  withdraw?: WithdrawControl | null;
  /**
   * Pauses the case (its tasks can't be done and its timers wait) until resumed.
   */
  hold?: HoldControl | null;
  /**
   * Who of the client may close a case, always with a reason (issue 526): it ends as `closed`.
   * Read from the live release for every running case. Unset: only platform owners, who always
   * may.
   */
  close?: CloseControl | null;
  /**
   * Read from the live release for every case. Unset: client admins, ended cases only.
   */
  archive?: ArchiveControl | null;
  /**
   * Read from the live release for every case. Unset: client admins.
   */
  restore?: RestoreControl | null;
  /**
   * Read from the live release for every case. Unset: client admins.
   */
  junk?: JunkControl | null;
  /**
   * Read from the live release for every case. Unset: nobody may delete a case for good.
   */
  delete?: DeleteControl | null;
}
export interface WithdrawControl {
  /**
   * @minItems 1
   */
  who: [
    LevelPerformer1 | RolePerformer | InitiatorPerformer,
    ...(LevelPerformer1 | RolePerformer | InitiatorPerformer)[]
  ];
  reason_required?: boolean;
}
export interface HoldControl {
  /**
   * @minItems 1
   */
  who: [
    LevelPerformer1 | RolePerformer | InitiatorPerformer,
    ...(LevelPerformer1 | RolePerformer | InitiatorPerformer)[]
  ];
  /**
   * The case's deadlines while it is held (issue 521). `pause`: on resume its open due dates
   * and timers move by the time held, and days in stage leave it out; a due date read from a date
   * field is a real date, so it stays. `keep_running`: nothing moves, and whatever fell due
   * meanwhile happens on resume.
   */
  clock?: "pause" | "keep_running";
  /**
   * Who may give a step more time while the case is held (issue 720): only they, however many
   * days. Unset, or nobody of them can (the only one holds the step): client admins.
   */
  extend_by?: [LevelPerformer1 | RolePerformer, ...(LevelPerformer1 | RolePerformer)[]] | null;
}
export interface CloseControl {
  /**
   * @minItems 1
   */
  who: [
    LevelPerformer1 | RolePerformer | InitiatorPerformer,
    ...(LevelPerformer1 | RolePerformer | InitiatorPerformer)[]
  ];
}
/**
 * Who may archive a case, and which cases (issue 555). An archived case leaves every list,
 * queue, search and open count; nothing of it is deleted.
 */
export interface ArchiveControl {
  /**
   * A department level (that level or above), a role's holders, or the case's initiator.
   */
  who?: (LevelPerformer1 | RolePerformer | InitiatorPerformer)[];
  /**
   * Client admins may too.
   */
  admins?: boolean;
  /**
   * A rule on the case's fields that must hold; null: always.
   */
  when?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  /**
   * Cases that still run may be archived too: they are paused, and their deadlines with them.
   * Off: only cases that have ended.
   */
  open?: boolean;
  /**
   * Archive a case by itself this many days after it ended; null: never.
   */
  after_days?: number | null;
  /**
   * Past KPI figures keep archived cases (open counts never do). Off: no figure counts them.
   */
  in_kpis?: boolean;
}
/**
 * Who may bring an archived case back (issue 555).
 */
export interface RestoreControl {
  who?: (LevelPerformer1 | RolePerformer | InitiatorPerformer)[];
  /**
   * Client admins may too.
   */
  admins?: boolean;
  when?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
}
/**
 * Who may move an archived case to Junk (issue 556). Nothing is deleted by it.
 */
export interface JunkControl {
  who?: (LevelPerformer1 | RolePerformer | InitiatorPerformer)[];
  /**
   * Client admins may too.
   */
  admins?: boolean;
}
/**
 * Who may delete a case in Junk for good, with all its data (issue 556). It can't be undone, so
 * one of them asks and another agrees, each time. Unset: nobody, client admins included.
 */
export interface DeleteControl {
  /**
   * A role's holders (never whoever covers for them), or a department level: that level alone,
   * unless `or_above`. Client admins only if named here.
   *
   * @minItems 1
   */
  who: [LevelPerformer1 | RolePerformer, ...(LevelPerformer1 | RolePerformer)[]];
}
export interface NotifyRule {
  on: string;
  to: "performer" | "initiator" | "holders_manager" | DeptLevel | RolePerformer | FieldPerformer;
  channel: "email" | "in_app";
}
/**
 * A step sent to many running cases at once (issue 248), e.g. "Re-check FSSAI" on every open
 * due diligence. Compiled as a non-interrupting message event subprocess of each listed stage's
 * process; the step opens in each case that is in one of those stages when it is sent.
 */
export interface Broadcast {
  key: string;
  /**
   * What the console and the client admin see, e.g. "Re-check FSSAI".
   */
  label: string;
  /**
   * Keys of the flow's own stages (not a sub-flow's) the step opens in.
   *
   * @minItems 1
   */
  stages: [string, ...string[]];
  step: Task1;
}
/**
 * Done by a department level or a role; no approval, routes, skip rule or jump.
 */
export interface Task1 {
  id: string;
  name: string;
  performer: LevelPerformer1 | InitiatorPerformer | FieldAssignee | PeopleFromFieldPerformer | RolePerformer;
  form?: string | null;
  /**
   * Read-only fields from earlier steps shown on this task.
   */
  show?: string[];
  /**
   * Those of `show` that may not be filled yet when this step opens, e.g. by a step of a stage
   * still running beside (issue 483): each reads "Not filled yet" until it is. Without this,
   * `show` takes only fields filled before.
   */
  show_unfilled?: string[];
  /**
   * A multi_select filled before this step that says which documents it asks for (issue 557):
   * each of its options is the key of a document field on this step's form. A picked one is
   * required here, the others aren't on the form.
   */
  documents_from?: string | null;
  outcomes?: Outcome[];
  approval?: Approval | null;
  skip_if?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  route?: Route[];
  /**
   * Due date, reminders, escalation and breach of the performer's step (#219).
   */
  sla?: Sla | null;
  /**
   * None: Operaton's default, 50 (#250).
   */
  priority?: ("low" | "normal" | "high" | "urgent") | PriorityRule | null;
  /**
   * False: nobody may ask a colleague to help with this step (#232).
   */
  delegable?: boolean;
  /**
   * Earlier steps of the flow whose doers may not do this one (issue 504), e.g. the checklist a
   * verdict is on: whoever submitted one of them in this case can't take the step or be given it.
   * An approval keeps its task's doer out by itself (`Approval.allow_self`).
   */
  not_done_by?: string[];
  /**
   * Who sees the answers saved but not submitted yet (issue 478): `holder` only whoever holds the
   * step, `holder_and_supervisors` also those who may reassign it, `step_group` also the people the
   * step is offered to.
   */
  draft_visible_to?: "holder" | "holder_and_supervisors" | "step_group";
  /**
   * What the form opens with when the step comes back to be done again (issue 474):
   * `previous_answers` what was last submitted on it, `latest_values` what the case holds now for
   * its fields, `empty` nothing.
   */
  on_return?: "previous_answers" | "latest_values" | "empty";
  /**
   * A key of the flow's `statuses`: the case shows it once the task completes (#231).
   */
  sets_status?: string | null;
  /**
   * What this step waits for once the case gets to it (issue 548), as a stage's `after`: steps
   * or whole stages of the flow, its own stage's other steps too. The step before it in its lane
   * still comes first: steps that wait only for their own triggers go in lanes of their own. Not in
   * a for-each or a sub-flow, nor on a watch's, a cleanup or a broadcast step.
   */
  after?: (string | StageRef | StepRef | AnyTrigger)[];
  /**
   * What happens when a trigger in `after` can no longer be met, as a stage's: `skip` this step,
   * `start` it anyway, `wait` for someone to start it, or reject the case.
   */
  if_not_met?: ("skip" | "start" | "wait") | NotMetReject | null;
  /**
   * False: a side step (issue 507). The case goes on past it as it opens, and its stage ends
   * without it.
   */
  holds_stage?: boolean;
  /**
   * What happens to a side step still open when its stage ends: it may still be done until the
   * case ends (`stay_open`), it is closed (`close`), or the case waits for it before it completes
   * (`move_to_case`).
   */
  at_stage_end?: "stay_open" | "close" | "move_to_case";
  /**
   * Who may let a case go on without this step when its team is late (issue 775): a user in the
   * department of a level entry at its level or above, or a role entry's holders. Empty: nobody.
   * The step stays open beside the case, and may still be done until the case ends. Only on the
   * one step of a parallel block's lane; it can't end or move its stage, or the case.
   */
  go_on_without?: (LevelPerformer1 | RolePerformer)[];
}
/**
 * Who may start work out of the normal order on one case, and when (#394): an on-demand
 * step, or a stage held up by the stages before it. A configurable access policy.
 */
export interface StartRule {
  key: string;
  label: string;
  opens: OpensStep | OpensStage;
  /**
   * Who may use it: a department level (that level or above), a role's holders, or the case's
   * initiator.
   *
   * @minItems 1
   */
  who: [
    LevelPerformer1 | RolePerformer | InitiatorPerformer,
    ...(LevelPerformer1 | RolePerformer | InitiatorPerformer)[]
  ];
  /**
   * Client admins may use it too.
   */
  admins?: boolean;
  /**
   * A rule on the case's fields that must hold; null: always.
   */
  when?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  /**
   * Task ids of the flow: offered only while one of them is open (the work it holds up).
   */
  while_pending?: string[];
  /**
   * A step's only: when several of its stages run, start it in the first running one
   * (unset) or in each.
   */
  where?: ("first" | "each") | null;
  /**
   * A step's only: how many of it may be open on the case at once; unset: one.
   */
  max_open?: number | null;
}
export interface OpensStep {
  /**
   * A broadcast of the flow: its step opens on this one case.
   */
  step: string;
}
export interface OpensStage {
  /**
   * A stage of the flow with an `after`: it starts now, before those stages have ended.
   */
  stage: string;
}
/**
 * Values no two cases may both hold (#481): one field, or several taken together. Checked on
 * every write by the live release's rules, whichever release a case runs on.
 */
export interface UniqueRule {
  key: string;
  /**
   * What people see in the message, e.g. "Site address"; null: the fields' labels.
   */
  label?: string | null;
  /**
   * Together they are one value (address + city); it counts once every one is filled.
   *
   * @minItems 1
   * @maxItems 5
   */
  fields:
    | [string]
    | [string, string]
    | [string, string, string]
    | [string, string, string, string]
    | [string, string, string, string, string];
  /**
   * The states in which another case still holds its value. Unset: all of them; only a case
   * deleted for good gives its value back.
   *
   * @minItems 1
   */
  counts?: [
    "open" | "completed" | "rejected" | "closed" | "withdrawn" | "archived",
    ...("open" | "completed" | "rejected" | "closed" | "withdrawn" | "archived")[]
  ];
  /**
   * `normalised`: upper and lower case, spaces and punctuation don't count, except that two
   * numbers next to each other stay apart (`CA 10-1` isn't `CA 101`).
   */
  match?: "exact" | "normalised";
  /**
   * `warn`: the value is taken, and the case's next approver must accept it with a reason.
   */
  on_clash?: "refuse" | "warn";
  /**
   * Other flows whose cases share the rule: they are checked too, by the same fields.
   */
  across?: string[];
}
/**
 * How urgent a case is (issue 558). The level set by hand counts first, then the table's,
 * then `level`. Whoever sees the case sees its level, whatever fields the table reads.
 */
export interface CasePriority {
  /**
   * What a case has while no row of `table` matches, or with no table.
   */
  level?: "low" | "normal" | "high" | "urgent";
  table?: PriorityTable | null;
  /**
   * Who may set a case's level by hand, with a reason, and give it back to the table. Unset:
   * nobody.
   */
  set_by?:
    | [
        LevelPerformer1 | RolePerformer | InitiatorPerformer,
        ...(LevelPerformer1 | RolePerformer | InitiatorPerformer)[]
      ]
    | null;
}
export interface PriorityTable {
  /**
   * A `rules` table, looked up with the case's latest values: it needs no `rule` step.
   */
  rule: string;
  /**
   * Its output that gives the level: `low`, `normal`, `high` or `urgent` in every row.
   */
  output: string;
}
/**
 * Each case of the flow belongs to one case of another flow (issue 728): a contract to its
 * vendor. The owner's page lists them (the `owned_cases` block); it holds nothing up.
 */
export interface BelongsTo {
  /**
   * A required lookup on the flow's start form whose source is the owner's flow. Without this a
   * lookup only says that the case uses what it picks.
   */
  field: string;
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
    | "info"
    | "lookup";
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
   * Starts from the latest value of another field, one an earlier step fills (issue 475). Not
   * for line_items (`seed_from`), lookups, documents, computed and info fields.
   */
  default_from?: DefaultFrom | null;
  /**
   * computed: arithmetic over number, currency, percent and computed fields and
   * `sum(<line_items field>)` (zm_schema.formula), of its form or filled by an earlier step (issue
   * 475). The API computes it on start and submit, and again when a step it reads is submitted
   * again.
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
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  /**
   * Required when this holds over the form's values (#221).
   */
  required_if?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  /**
   * user: who may be picked, one entry or a list (anyone who fits any of them): a department's
   * level, a role's holders, or the people in the case's region; unset, the department of the step
   * it assigns, else anyone.
   */
  pick_from?:
    | (PickFrom | PickRole | PickRegion | [PickFrom | PickRole | PickRegion, ...(PickFrom | PickRole | PickRegion)[]])
    | null;
  /**
   * user: several people (a list of user ids), for a `people_from_field` performer (#250).
   */
  multiple?: boolean;
  /**
   * Guidance shown under the field's input; an `info` field's body (S3-55). Light formatting:
   * paragraphs (a blank line), `**bold**`, `[links](https://...)` and `- ` bullets.
   */
  help?: string | null;
  /**
   * lookup: where the pick comes from, a list's rows or a flow's cases (S3-56).
   */
  source?: ListSource | FlowSource | null;
  /**
   * lookup: the picker's columns (list columns or flow fields, `code` for the case code); the
   * first is the pick's label.
   */
  show?: string[];
  /**
   * lookup: values copied from the picked record into this form's fields at submit: a
   * snapshot, so the case keeps what it was decided with.
   */
  fills?: Fill[];
  /**
   * lookup: may pick a case of the flow the field is used in.
   */
  allow_self?: boolean;
  /**
   * select, multi_select: options from a list's active rows instead of `options` (S3-56).
   */
  options_from?: OptionsFrom | null;
  /**
   * When someone else saved another value after a step's form was opened (issue 477): `refuse`
   * shows both and asks before replacing theirs; with `last_wins` the last submit's stands.
   */
  on_conflict?: "refuse" | "last_wins";
  /**
   * number, computed: what the value measures, shown after it ("1,200 sq ft", "3 years"),
   * issue 339. Display only: the value stays a plain number and is never converted.
   */
  unit?:
    ("sq_ft" | "sq_m" | "acre" | "ft" | "m" | "km" | "kg" | "litre" | "days" | "months" | "years" | "people") | null;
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
 * Where a field's value starts from (issue 475).
 */
export interface DefaultFrom {
  /**
   * A field of its kind that an earlier step fills.
   */
  field: string;
  /**
   * `editable`: the form opens with that field's latest value, and it may be changed. `locked`:
   * it is that value, as it stands when the step is submitted; while the case has none, it is
   * filled in by hand. Not for a user field, nor one with `options_from` or `validate`.
   */
  edit?: "editable" | "locked";
}
/**
 * Checks on a value (#221), in the form and, authoritatively, in the API.
 */
export interface FieldValidate {
  /**
   * number, currency, percent: the least value.
   */
  min?: number | FieldRef | null;
  max?: number | FieldRef | null;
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
   * What a value that fails `pattern` (or `must_be`) is told, e.g. "Enter a 15-character
   * GSTIN".
   */
  message?: string | null;
  /**
   * The answers it accepts (issue 479); the field is required, now or by a rule. yes_no: `yes`
   * or `no`. select: option ids. checklist: what every item is answered, of `yes`, `no`, `na`
   * (`["yes"]`: all ticked). multi_select: the options that must be ticked. On a step with decision
   * buttons it holds for every button, one that rejects included.
   */
  must_be?: [string, ...string[]] | null;
  /**
   * line_items: the fewest rows, once it has any: an optional table may still be left empty, so
   * make the field `required` too when there must be some.
   */
  min_rows?: number | null;
  /**
   * line_items: checks on each row's label and amount.
   */
  columns?: ColumnChecks | null;
}
/**
 * A table's checks on each of its rows (issue 479), by column.
 */
export interface ColumnChecks {
  /**
   * A text: `min_length`, `max_length`, `pattern` with its `message`.
   */
  label?: ValueChecks | null;
  /**
   * A number: `min`, `max`.
   */
  amount?: ValueChecks | null;
}
/**
 * Checks on one value: a field's, or a table column's in each row.
 */
export interface ValueChecks {
  /**
   * number, currency, percent: the least value.
   */
  min?: number | FieldRef | null;
  max?: number | FieldRef | null;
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
   * What a value that fails `pattern` (or `must_be`) is told, e.g. "Enter a 15-character
   * GSTIN".
   */
  message?: string | null;
}
/**
 * Members of `department` at `level` (or above), #221.
 */
export interface PickFrom {
  department: string;
  level?: number;
  /**
   * Also the levels above `level`; false: that level only.
   */
  or_above?: boolean;
  /**
   * Issue 508: only those of them in the case's region, as `PickRegion` reads it.
   */
  region_from?: string | null;
}
/**
 * Whoever holds the role (issue 508).
 */
export interface PickRole {
  /**
   * An `org.roles` key.
   */
  role: string;
}
/**
 * Members of any department in the same region as the case (issue 508).
 */
export interface PickRegion {
  /**
   * The `select` field that says the case's region: its option ids are the `org.regions` keys.
   * While it is empty, nobody fits.
   */
  region_from: string;
}
export interface ListSource {
  /**
   * A `lists` key: the pick is one of its active rows.
   */
  list: string;
}
export interface FlowSource {
  /**
   * A flow key: the pick is one of its cases.
   */
  flow: string;
  /**
   * The states a picked case may be in (`CaseState`); open and completed by default.
   *
   * @minItems 1
   */
  status?: [
    "open" | "completed" | "rejected" | "closed" | "withdrawn",
    ...("open" | "completed" | "rejected" | "closed" | "withdrawn")[]
  ];
  /**
   * Only cases whose values pass this (the source flow's fields).
   */
  where?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
}
export interface Fill {
  /**
   * A column of the list, or a field of the flow (`code` for the case code).
   */
  from: string;
  /**
   * A field of this form: the picked record's value is copied into it at submit.
   */
  to: string;
}
/**
 * A `select` or `multi_select` whose options are a list's active rows (S3-56): they change
 * with the list, with no publish.
 */
export interface OptionsFrom {
  list: string;
  /**
   * The column each option shows; it is also what the field stores (a snapshot, as a fixed
   * option's id), and the API checks it against the list's active rows at submit.
   */
  label: string;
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
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
  /**
   * Every field of the section is required when this holds (#221).
   */
  required_if?:
    | (
        | FieldCondition
        | SumCondition
        | CountCondition
        | AllOf
        | AnyOf
        | NotOf
        | InitiatorAtLeastRule
        | InitiatorInRule
        | PersonRule
        | OutcomeRule
        | StageRule
        | RuleOutputRule
        | LegacyRule
      )
    | null;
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
  /**
   * The moving background behind every page, until a person picks another (D19c); absent: the
   * look's own canvas. Left out of a dump when unset, so a release without it keeps its digest.
   */
  backdrop?: Backdrop | null;
  nav?: NavItem[];
  pages?: Page[];
  brand?: Brand;
}
/**
 * A moving background and how it is drawn, by the design library's names (D19b, D19c).
 */
export interface Backdrop {
  kind: "flickering_grid" | "dither" | "light_rays" | "ripple" | "animated_grid" | "interactive_grid";
  /**
   * `dither` only: what its dots show; null: dunes. Those from sunset on are pictures.
   */
  scene?:
    | (
        | "dunes"
        | "waves"
        | "clouds"
        | "ridgeline"
        | "contour"
        | "glow"
        | "aurora"
        | "horizon"
        | "veil"
        | "sunset"
        | "planet"
        | "moonrise"
        | "orbit"
        | "meridian"
        | "eclipse"
        | "corona"
        | "orb"
      )
    | null;
  /**
   * Null: slow.
   */
  speed?: ("still" | "slow" | "lively") | null;
  /**
   * Null: medium.
   */
  strength?: ("soft" | "medium" | "strong") | null;
  /**
   * Null: large.
   */
  size?: ("small" | "medium" | "large") | null;
}
export interface NavItem {
  page: string;
  label: string;
  /**
   * Its menu icon, picked for what the page shows; unset: the label's initial when the menu is
   * collapsed.
   */
  icon?:
    | (
        | "badge-check"
        | "banknote"
        | "boxes"
        | "briefcase"
        | "building-2"
        | "calendar"
        | "camera"
        | "car"
        | "chart-column"
        | "clipboard-check"
        | "factory"
        | "file-check"
        | "file-signature"
        | "file-text"
        | "flag"
        | "folder"
        | "gavel"
        | "globe"
        | "graduation-cap"
        | "hammer"
        | "handshake"
        | "hard-hat"
        | "heart-pulse"
        | "house"
        | "inbox"
        | "key"
        | "landmark"
        | "layout-dashboard"
        | "leaf"
        | "list-checks"
        | "mail"
        | "map-pin"
        | "package"
        | "paint-roller"
        | "palette"
        | "pen-tool"
        | "phone"
        | "plane"
        | "receipt"
        | "rocket"
        | "ruler"
        | "scale"
        | "search"
        | "settings"
        | "shield-check"
        | "shopping-cart"
        | "stethoscope"
        | "store"
        | "truck"
        | "user-check"
        | "users"
        | "utensils"
        | "wallet"
        | "warehouse"
        | "wrench"
        | "zap"
      )
    | null;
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
  /**
   * A `case` page's tabs in order (issue 464); one left out comes after these, under its own
   * name, and one whose region has no block isn't shown. Absent: the layout's own. Left out of a
   * dump when unset, so a page without it keeps its release's digest.
   */
  tabs?: [PageTab, ...PageTab[]] | null;
}
export interface BlockRef {
  block: string;
  props?: {
    [k: string]: unknown;
  };
}
export interface PageTab {
  /**
   * A region of the page's layout, `header` aside. Links name the tab by it (`?tab=`).
   */
  region: string;
  /**
   * The tab's name; absent: the region's own ("Tasks").
   */
  label?: string | null;
}
/**
 * The client's logo, square mark and photos (S3-39), each a key in its bucket.
 */
export interface Brand {
  /**
   * Absent: the generated mark (the client's initials on a pattern seeded by its slug).
   */
  logo?: string | null;
  /**
   * The square mark for the collapsed sidebar and the favicon; absent: the generated one.
   */
  mark?: string | null;
  /**
   * @maxItems 12
   */
  images?:
    | []
    | [BrandImage]
    | [BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage, BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage]
    | [BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage, BrandImage]
    | [
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage
      ]
    | [
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage
      ]
    | [
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage,
        BrandImage
      ];
  /**
   * Which of the generated mark's patterns the owner kept.
   */
  filler_seed?: number;
}
export interface BrandImage {
  /**
   * What a block's `image` prop names; stored as `<key>-1600.webp` and `<key>-800.webp`.
   */
  key: string;
  /**
   * Required: what a screen reader says for the image.
   */
  alt: string;
  /**
   * Absent: the centre.
   */
  focal?: Focal | null;
}
/**
 * The point a crop keeps in view, as fractions of the width and height from the top left.
 */
export interface Focal {
  x: number;
  y: number;
}
/**
 * A number the client app shows (blueprint §12), computed in the client's database from
 * stage milestones and field values: never SQL. `count`: cases reaching `to` (its first
 * completed run) in the period; `duration`: days from `from` starting to `to` completing, per
 * case reaching `to`; `open`: cases still running at the period's end; `overdue`: of those,
 * cases longer in an open stage than its `sla_days`; `rejected`, `closed` (issue 458): cases that
 * ended that way in the period, a withdrawn one being closed; `stage_duration`: days a stage run
 * takes, overall and per stage; `sum`, `average` (issue 457): `field` added up or averaged over
 * the cases open at the period's end, or with `to` over those reaching it in the period.
 */
export interface Kpi {
  key: string;
  label: string;
  type: "duration" | "count" | "open" | "overdue" | "rejected" | "closed" | "stage_duration" | "sum" | "average";
  /**
   * Stage key the measurement starts at (`duration` only).
   */
  from?: string | null;
  /**
   * Stage key the measurement ends at (`count`, `duration`; optional for `sum`, `average`).
   */
  to?: string | null;
  /**
   * The number `sum` and `average` read, a case's latest value (one without counts for
   * neither). Only people whose level sees the field get the KPI, as for `by`'s.
   */
  field?: string | null;
  /**
   * Every type but the durations: also a figure per department the case is in now (a case in two
   * counts in both; for `rejected` and `closed`, the one that decided it), per business status, per
   * option of a select field, or per reason picked (`rejected` and `closed`).
   */
  by?: ("department" | "status" | "reason") | ByField | null;
  /**
   * Every type but the durations: only the cases holding this option (issue 458). As for
   * `field`, only people whose level sees it get the KPI.
   */
  where?: KpiWhere | null;
  /**
   * `rejected`, `closed`: only the cases ended with this reason, the id of one of the
   * `reject_reasons` of the flow.
   */
  reason?: string | null;
  /**
   * `count` only: the date field that says when a case is planned to reach `to`. The KPI then
   * also gives how many were planned by now in its period (openings against plan). As for `field`,
   * only people whose level sees it get the KPI.
   */
  plan?: string | null;
  /**
   * The period of its number: `1m` is this month, `3m` this month and the 2 before, `4w` this
   * week and the 3 before; null: the one the page asks for (12 months). A series still covers the
   * page's.
   */
  range?: string | null;
  /**
   * Only this flow's cases; null: every flow's.
   */
  flow?: string | null;
  /**
   * `open` and `overdue` only: just the cases whose business status is this one (issue 465).
   */
  status?: string | null;
  /**
   * Whose `status`: a department's key; null: the case's main status.
   */
  status_of?: string | null;
  /**
   * A series of one point per month or week over the range; null: the value only.
   */
  per?: ("month" | "week") | null;
  /**
   * Also the value over the range just before (the tile's delta).
   */
  compare?: "previous_period" | null;
  /**
   * How durations are summed up.
   */
  stat?: "median" | "mean";
  /**
   * Who gets the KPI, as a nav item's (S3-41); absent: every user.
   */
  visible_to?: [string, ...string[]] | null;
  /**
   * Over whose cases, for this KPI only, whatever the person picks; absent: the document's
   * `kpi_scope`.
   */
  scope?: ("viewer" | "client") | null;
}
export interface ByField {
  /**
   * A `select` field: a figure per option.
   */
  field: string;
}
export interface KpiWhere {
  /**
   * A `select` field.
   */
  field: string;
  /**
   * The option a case must hold.
   */
  value: string;
}
/**
 * When a case's date field falls due, start a case of another flow (issue 246).
 */
export interface DateRule {
  key: string;
  /**
   * The flow whose cases the rule watches.
   */
  flow: string;
  /**
   * A `date` field filled in `flow`; its latest value plus `offset` is the due date.
   */
  field: string;
  /**
   * `[-]P<n>Y|M|W|D`, e.g. `-P30D` for 30 days before.
   */
  offset?: string;
  start_flow: string;
  /**
   * Fields copied from the source case, under the same ids.
   */
  copy_fields?: string[];
  /**
   * Show the new case as started from the source case.
   */
  link?: boolean;
}
/**
 * Master data the client keeps (S3-56): its columns are config here, its rows are data in
 * `app.list_rows`, edited by the client admin on the Lists page, so a new row needs no publish.
 */
export interface DataList {
  key: string;
  label: string;
  /**
   * @minItems 1
   */
  columns: [ListColumn, ...ListColumn[]];
}
export interface ListColumn {
  key: string;
  label: string;
  type?: "text" | "number" | "currency" | "date" | "select" | "yes_no" | "user";
}
/**
 * A decision table (#228): compiled to DMN and deployed with the release; a `rule` step
 * looks a case up in it and sets `<key>__<output>` for each output.
 *
 * This interface was referenced by `undefined`'s JSON-Schema definition
 * via the `patternProperty` "^[A-Za-z][A-Za-z0-9_]{0,63}$".
 */
export interface RuleTable {
  name: string;
  /**
   * Field keys, filled before every `rule` step of the table, or `initiator`: whoever started
   * the case.
   *
   * @minItems 1
   */
  inputs: [string, ...string[]];
  /**
   * @minItems 1
   */
  outputs: [RuleOutput, ...RuleOutput[]];
  /**
   * `first`: the first row that matches wins. `unique`: rows may not overlap. The others take
   * every row that matches (issue 557) and put one value in the field `into`: `collect` the list of
   * what they give, in row order, each once; `sum`, `highest` or `lowest` of their numbers; `count`
   * how many matched. With no match that is an empty list, 0, or nothing for `highest` and
   * `lowest`. A row whose every cell is `any` always counts.
   */
  hit?: "first" | "unique" | "collect" | "sum" | "highest" | "lowest" | "count";
  /**
   * The field the result fills, for every `hit` but `first` and `unique`: a multi_select whose
   * options are what the rows give (`collect`), a number (`count`), or a number, currency or
   * percent. Rules, approvals, forms and for-each blocks read that field, not an output.
   */
  into?: string | null;
  /**
   * @minItems 1
   */
  rows: [RuleRow, ...RuleRow[]];
  /**
   * Who is asked when no row matches (issue 498): the case stops at the rule step until one of
   * them gives the outputs, or the value of `into`. Null: it goes on with none, and every condition
   * on them is false.
   */
  ask?: LevelPerformer1 | null;
}
export interface RuleOutput {
  key: string;
  /**
   * `group`: an Operaton candidate group (`<dept>__L<n>` or `role__<key>`), for an approver.
   */
  type: "text" | "number" | "yes_no" | "select" | "group";
  /**
   * select: the values a row may give.
   */
  options?: Option[] | null;
}
export interface RuleRow {
  /**
   * One cell per input, in the table's input order.
   */
  when: RuleCell[];
  /**
   * Every output's value.
   */
  then: {
    [k: string]: boolean | number | string;
  };
}
/**
 * A test of one input: a #214 op (which ones suit which field type:
 * `zm_schema.rules.CELL_OPS`), `is` for a person, or `any`; never free FEEL.
 */
export interface RuleCell {
  op?:
    | "any"
    | "eq"
    | "ne"
    | "gt"
    | "gte"
    | "lt"
    | "lte"
    | "between"
    | "in"
    | "not_in"
    | "is_true"
    | "is_false"
    | "before"
    | "after"
    | "on_or_before"
    | "on_or_after"
    | "is";
  /**
   * As a condition's: absent for `any` and the `is_*` ops. Two dates may bound `between`.
   */
  value?: PersonIs | number | number | string | (number | number)[] | string[] | null;
}
/**
 * What a rule table asks of a person (issue 498). It holds when one of their departments
 * fits all of it, so someone in Finance L1 and Legal L3 isn't "Finance L3".
 */
export interface PersonIs {
  department?: string | null;
  level?: number | null;
  /**
   * Higher levels fit too.
   */
  or_above?: boolean;
  region?: string | null;
}
/**
 * A number rules compare with that the client's admins change by themselves (issue 494), e.g.
 * from which amount the CFO approves too. A case keeps the value it started with.
 *
 * This interface was referenced by `undefined`'s JSON-Schema definition
 * via the `patternProperty` "^[A-Za-z][A-Za-z0-9_]{0,63}$".
 */
export interface Limit {
  label: string;
  /**
   * What it decides, for whoever changes it.
   */
  help?: string | null;
  type?: "number" | "currency" | "percent";
  /**
   * The published one: in force until an admin changes it, and what they can go back to. A
   * publish that changes it doesn't undo an admin's.
   */
  value: number;
  min?: number | null;
  /**
   * An admin's change stays between these.
   */
  max?: number | null;
}
/**
 * Something another system tells the platform about a case (issue 244), by webhook
 * (`POST /hooks/{client}/{key}`) or by hand ("Mark received"); a wait step can wait for it.
 */
export interface EventDef {
  key: string;
  /**
   * What people see, e.g. "Vendor signed".
   */
  label: string;
  /**
   * Where the case code is in the payload; its business code (`case_code.field`) finds it too.
   */
  case_code_from: string;
  /**
   * Values it fills, saved as a submission by the system user.
   */
  sets?: EventSet[];
}
export interface EventSet {
  /**
   * Where the value is in the payload.
   */
  from: string;
  /**
   * The field it fills, checked against the field's type.
   */
  field: string;
}
/**
 * What the agent asked the owner and the answers (#352): data, never compiled.
 */
export interface Brief {
  items?: BriefItem[];
}
/**
 * One thing the agent must know before it builds (#352): what it asked, and the answer.
 */
export interface BriefItem {
  id: string;
  /**
   * Which part of the process the question is about.
   */
  part:
    | "central_object"
    | "associated_objects"
    | "organisation"
    | "tasks"
    | "approvals"
    | "roles"
    | "deadlines"
    | "pages"
    | "objects"
    | "actors"
    | "lifecycle"
    | "steps"
    | "conditions"
    | "repeats"
    | "time"
    | "automation"
    | "exits"
    | "telling"
    | "views"
    | "data";
  /**
   * The question, as the agent asked it.
   */
  ask: string;
  /**
   * `open` until the owner answers (`answered`), accepts the agent's default (`default`) or
   * says it doesn't apply (`not_needed`). An open item stops Publish. `later`: wanted, but left
   * for a later release, or not something a draft can hold yet; it stops nothing. `example`: a
   * template's own words, which nobody has answered yet.
   */
  state?: "open" | "answered" | "default" | "not_needed" | "later" | "example";
  /**
   * The owner's words, or the default they accepted.
   */
  answer?: string | null;
  /**
   * Paths in this document the answer became, e.g. `flows[0].stages[2]`.
   */
  refs?: string[];
  /**
   * People the answer says hold several department levels or roles at once (#528): only those
   * the owner stated, never guessed.
   */
  people?: BriefPerson[];
}
/**
 * One person who holds several positions at once, as the owner said it, e.g. "one person
 * heads Legal and Design" (#528). The rehearsal cast and the preview studio include them.
 */
export interface BriefPerson {
  /**
   * What the owner calls them, e.g. "Business admin".
   */
  name: string;
  /**
   * Their department levels, one per department.
   */
  memberships?: BriefSeat[];
  /**
   * Keys of `org.roles` they hold.
   */
  roles?: string[];
}
/**
 * A department level a person the brief describes holds.
 */
export interface BriefSeat {
  /**
   * A key of `org.departments`.
   */
  department: string;
  /**
   * One of that department's levels.
   */
  level: number;
  /**
   * A key of `org.regions`, when the membership is regional.
   */
  region?: string | null;
}
/**
 * The build checks' settings (#388): data, never compiled.
 */
export interface Checks {
  condition_matrix?: MatrixCheck;
  /**
   * Issue 488: a rule or `show` that reads a field some way to it leaves empty. `error`: the
   * draft can't be published until it is settled. Who does or approves a step always is one.
   */
  missing_values?: "warning" | "error";
}
/**
 * When a group of conditions counts as a matrix a rule table should hold (#388).
 */
export interface MatrixCheck {
  /**
   * A decision's branches, a task's routes or a chain's conditional steps: at least this many.
   */
  min_conditions?: number;
  /**
   * Read over at least this many fields.
   */
  min_fields?: number;
  /**
   * False: the client wants no `condition_matrix` advice at all.
   */
  enabled?: boolean;
}
