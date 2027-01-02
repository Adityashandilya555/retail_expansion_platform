"""`workflow.json` schema v5 (older documents upgrade on read, `versioning.py`): the Pydantic
models are the source of truth (#16, S1-07).

One document per client holds the org (departments and their levels), any number of flows, the
shared fields and forms, the UI arrangement (`apps`) and KPIs. The exported JSON Schema
(`workflow.schema.json`) and the TS types (`ts/workflow.d.ts`) are generated from these models.
Cross-reference rules live in `semantics.py`; a constructed `WorkflowV1` has passed both.
"""

from collections.abc import Iterable, Iterator, Mapping
from datetime import date
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AllowInfNan,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    PrivateAttr,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    Tag,
    ValidationInfo,
    model_validator,
)

# Ids that end up in BPMN element ids and form keys (`zm:<task id>`): an XML-name-safe subset.
Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=200)]
HelpText = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
LevelNo = Annotated[int, Field(ge=1)]


def _dedupe(v: list[str]) -> list[str]:
    # drafts and releases built from matrix-retail hold a group twice: keep the first
    return list(dict.fromkeys(v))


Audience = Annotated[list[str], AfterValidator(_dedupe)]

# Blueprint §09 field catalogue. v1 renders a subset (S1-15); the rest are valid in documents.
FieldType = Literal[
    "text",
    "textarea",
    "number",
    "currency",
    "percent",
    "date",
    "date_range",
    "select",
    "multi_select",
    "yes_no",
    "rating",
    "user",
    "address",
    "checklist",
    "line_items",
    "computed",
    "document",
    "info",
    "lookup",
]

# Issue 339: what a number or computed field measures, display only (no conversion, nothing in
# BPMN). A closed list that grows only additively (D14).
Unit = Literal[
    "sq_ft",
    "sq_m",
    "acre",
    "ft",
    "m",
    "km",
    "kg",
    "litre",
    "days",
    "months",
    "years",
    "people",
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


# ── org ─────────────────────────────────────────────────────────────────────


class Level(_Model):
    n: LevelNo
    name: Text
    scope: Literal["own", "department", "all"] = "all"
    """Which cases this level sees (#56, S3-D4): `own` (started, submitted in, or with an open
    task of theirs), `department` (own, plus every case that has reached a stage of the
    department) or `all`. Someone in several departments gets the widest of their levels."""


class Department(_Model):
    key: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    """Department key; Operaton candidate groups are derived as `<key>__L<n>`."""
    name: Text
    levels: list[Level] = Field(min_length=1)
    """Contiguous from 1 (L1 = most junior)."""


class SeesRegion(_Model):
    """The cases of the holder's region (issue 510): those whose `region_from` field holds the
    region the client admin gave the person with the role. A holder without one sees only
    their own."""

    region_from: str
    """A `select` field whose option ids are the `org.regions` keys."""


class SeesWhen(_Model):
    """The cases whose fields meet a typed condition (issue 510), e.g. every flagship store."""

    when: "Condition"
    """Over the case's latest field values: fields only, no outcome, stage or initiator."""


RoleSees = Literal["own", "all"] | SeesRegion | SeesWhen
"""Which cases a role's holders see besides their department levels' (issue 510)."""

RoleCapability = Literal["withdraw", "hold"]
"""What a role's holders may do to any case they see whose flow has that control (issue 510): end it
(`withdraw`), or hold and resume it (`hold`). Grows additively (D14)."""


class Role(_Model):
    key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
    """Operaton group `role__<key>`."""
    name: Text
    department: str | None = None
    """Display only: the department it sits in, if any."""
    sees: RoleSees | None = None
    """Which cases its holders see (issue 510): `own`, `all`, `{region_from}` (their region's) or
    `{when}` (those meeting a condition). The widest of a person's levels and roles wins. Unset:
    the role adds no reach. A role that sets anything but `all` limits who sees what, as a level's
    `scope` does: people with no membership and no such role then see their own cases only."""
    may: list[RoleCapability] = []
    """What its holders may do to a case they see, on every flow with the control (issue 510)."""
    read_only: bool = False
    """Its holders only look (issue 510): no step, flow start, control or capability names it."""


class Region(_Model):
    key: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9]{0,29}$")]
    """Operaton groups `<dept>__L<n>__r_<key>` (issue 256)."""
    name: Text


Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


DEFAULT_TIMEZONE = "Asia/Kolkata"
"""The timezone of a client whose workflow sets no `org.calendar`: the one place it is written."""


def _timezone(v: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(v)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"'{v}' is not an IANA timezone, e.g. Asia/Kolkata") from e
    return v


class Calendar(_Model):
    """Issue 257: the client's working week, for `count: working` SLAs and the dates people see.
    Holidays are data (`app.holidays`), not part of the workflow."""

    timezone: Annotated[str, AfterValidator(_timezone)] = DEFAULT_TIMEZONE
    """IANA name: deadlines and the times people see are in it."""
    weekly_off: Annotated[list[Weekday], Field(max_length=6)] = ["sun"]
    """The days nobody works, e.g. ["sat", "sun"]."""
    region_field: str | None = None
    """With regions set: a `select` field whose option ids are the region keys; a regional
    holiday then moves only the deadlines of cases in that region. None: company-wide only."""
    day_end: Annotated[str, StringConstraints(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")] = "23:59"
    """Issue 515: when a deadline read from a date field ends on its day, in `timezone`, e.g.
    "18:00"."""
    date_on_day_off: Literal["next", "previous", "keep"] = "next"
    """Issue 515: with `count: working`, where a deadline's date that is a day off goes: the working
    day after it, the one before, or nowhere."""


LANGUAGE_TAG = r"^[a-z]{2,3}(-[A-Z][a-z]{3})?(-([A-Z]{2}|[0-9]{3}))?$"
"""A BCP 47 tag as language, optional script and optional region ("en-IN", "zh-Hant-TW",
"es-419"). Stricter than BCP 47's own grammar on purpose: `Intl` throws on a malformed tag, and
every amount and date the app draws goes through it, so a tag like "en-12" is refused here."""


class Locale(_Model):
    """How the client writes money, numbers, dates and addresses: set by the agent (`set_locale`)
    from where the client works. Unset: India (INR, en-IN grouping with lakh and crore, Indian
    addresses), the platform's first market, so a workflow written before it reads as it did."""

    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")] = "INR"
    """ISO 4217 code of every currency field, e.g. "INR", "AED", "GBP"."""
    number_format: Annotated[str, StringConstraints(pattern=LANGUAGE_TAG, max_length=16)] = "en-IN"
    """BCP 47 tag numbers and dates are written in, e.g. "en-IN" (12,50,000; lakh and crore),
    "en-AE", "en-GB" (1,250,000): a language, then an optional script and region, as browsers
    take them (`LANGUAGE_TAG`)."""
    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] = "IN"
    """ISO 3166-1 alpha-2 code: the address field's regions and postal code, sample data."""


DEFAULT_LOCALE = Locale()


class OrgPlace(_Model):
    """A department, or one of its levels, in an org move (#332)."""

    department: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    level: LevelNo | None = None
    """Unset: every level, each to the same number."""


class OrgMove(_Model):
    """Issue 332: where the people of a department (or one level of it) go when a release changes
    the org. `from` names the live release's org, `to` the draft's. Publish moves their
    memberships and rewrites their open tasks' candidate groups; the release carries the moves
    it was published with, and the next draft starts with none. The agent writes them
    (`renumber_levels`, `move_department`), never the owner by hand."""

    from_: OrgPlace = Field(alias="from")
    to: OrgPlace


class Org(_Model):
    departments: list[Department] = Field(min_length=1)
    roles: list[Role] = []
    regions: list[Region] = []
    """Issue 256, opt-in: set only for region-wise groups (`region_from` approvers); none, and
    no region group, column or approver exists."""
    calendar: Calendar | None = None
    """Issue 257; unset: DEFAULT_TIMEZONE, Sunday off."""
    locale: Locale | None = None
    """Currency, number and date format, country; unset: DEFAULT_LOCALE (India)."""
    moves: list[OrgMove] = []
    """Issue 332: people (and their open tasks) to move when this draft is published; a
    department or level that goes needs one while people are in it."""


class DeptLevel(_Model):
    department: str
    level: LevelNo


# ── performers and rules ────────────────────────────────────────────────────


class LevelPerformer(_Model):
    department: str
    level: LevelNo
    or_above: bool = False
    """Higher levels of the same department may also do the task."""


class InitiatorPerformer(_Model):
    initiator: Literal[True]
    """The person who started the case."""


class FieldPerformer(_Model):
    from_field: str
    """A `user`-type field filled earlier in the case."""


class RolePerformer(_Model):
    role: str
    """A role of org.roles: whoever holds it when the task is created."""


class PeopleFromFieldPerformer(_Model):
    people_from_field: str
    """A `user` field with `multiple: true`: each person named in it may take the task (#250)."""
    fallback: DeptLevel | RolePerformer | None = None
    """Who gets the step when the field is empty (issue 488), as `FieldAssignee.fallback`."""


class FieldAssignee(FieldPerformer):
    """A step's `{from_field}`, with who does it when the field is empty (issue 488)."""

    fallback: DeptLevel | RolePerformer | None = None
    """Needed where some way to the step leaves the field empty; null: the field is always
    filled by then."""


def _performer_tag(v: Any) -> str | None:
    keys = (
        set(v)
        if isinstance(v, dict)
        else set(type(v).model_fields)
        if isinstance(v, BaseModel)
        else set()
    )
    if "initiator" in keys:
        return "InitiatorPerformer"
    if "from_field" in keys:
        return "FieldPerformer"
    if "people_from_field" in keys:
        return "PeopleFromFieldPerformer"
    if "role" in keys:
        return "RolePerformer"
    if "department" in keys:
        return "LevelPerformer"
    return None


Performer = Annotated[
    Annotated[LevelPerformer, Tag("LevelPerformer")]
    | Annotated[InitiatorPerformer, Tag("InitiatorPerformer")]
    | Annotated[FieldAssignee, Tag("FieldPerformer")]
    | Annotated[PeopleFromFieldPerformer, Tag("PeopleFromFieldPerformer")]
    | Annotated[RolePerformer, Tag("RolePerformer")],
    Discriminator(
        _performer_tag,
        custom_error_type="performer",
        custom_error_message=(
            "performer must be {department, level[, or_above]}, {initiator: true} "
            "{from_field: <user field>[, fallback]}, {people_from_field: <user field>[, fallback]} "
            "or {role: <key>}"
        ),
    ),
]


PolicyPerformer = Annotated[
    Annotated[LevelPerformer, Tag("LevelPerformer")]
    | Annotated[RolePerformer, Tag("RolePerformer")],
    Discriminator(_performer_tag),
]
"""Who a flow policy names: a department level (with `or_above`) or a role's holders."""


class CorrectOnly(_Model):
    """The fields an entry of `correct_by` reaches (issue 476): all that any of these names."""

    fields: list[str] = []
    forms: list[str] = []
    """The fields on these forms: a step's, or the start form."""
    departments: list[str] = []
    """The fields on the forms these departments fill in: their steps', and the start form of a
    flow they start."""


class CorrectLevel(LevelPerformer):
    """A department level (that level and above) that may correct values."""

    only: CorrectOnly | None = None
    """Unset: every field."""


class CorrectRole(RolePerformer):
    """A role whose holders may correct values."""

    only: CorrectOnly | None = None
    """Unset: every field."""


CorrectEntry = Annotated[
    Annotated[CorrectLevel, Tag("LevelPerformer")] | Annotated[CorrectRole, Tag("RolePerformer")],
    Discriminator(_performer_tag),
]


ControlPerformer = Annotated[
    Annotated[LevelPerformer, Tag("LevelPerformer")]
    | Annotated[RolePerformer, Tag("RolePerformer")]
    | Annotated[InitiatorPerformer, Tag("InitiatorPerformer")],
    Discriminator(_performer_tag),
]
"""Who a case control names (issue 220): a department level (that level or above), a role's
holders, or whoever started the case."""


class WithdrawControl(_Model):
    who: list[ControlPerformer] = Field(min_length=1)
    reason_required: bool = False


class HoldControl(_Model):
    who: list[ControlPerformer] = Field(min_length=1)
    clock: Literal["pause", "keep_running"] = "pause"
    """The case's deadlines while it is held (issue 521). `pause`: on resume its open due dates
    and timers move by the time held, and days in stage leave it out; a due date read from a date
    field is a real date, so it stays. `keep_running`: nothing moves, and whatever fell due
    meanwhile happens on resume."""
    extend_by: list[PolicyPerformer] | None = Field(default=None, min_length=1)
    """Who may give a step more time while the case is held (issue 720): only they, however many
    days. Unset, or nobody of them can (the only one holds the step): client admins."""


class CloseControl(_Model):
    who: list[ControlPerformer] = Field(min_length=1)


class ArchiveControl(_Model):
    """Who may archive a case, and which cases (issue 555). An archived case leaves every list,
    queue, search and open count; nothing of it is deleted."""

    who: list[ControlPerformer] = []
    """A department level (that level or above), a role's holders, or the case's initiator."""
    admins: bool = True
    """Client admins may too."""
    when: "Condition | None" = None
    """A rule on the case's fields that must hold; null: always."""
    open: bool = False
    """Cases that still run may be archived too: they are paused, and their deadlines with them.
    Off: only cases that have ended."""
    after_days: Annotated[int, Field(ge=1, le=3650)] | None = None
    """Archive a case by itself this many days after it ended; null: never."""
    in_kpis: bool = True
    """Past KPI figures keep archived cases (open counts never do). Off: no figure counts them."""


class RestoreControl(_Model):
    """Who may bring an archived case back (issue 555)."""

    who: list[ControlPerformer] = []
    admins: bool = True
    """Client admins may too."""
    when: "Condition | None" = None


class JunkControl(_Model):
    """Who may move an archived case to Junk (issue 556). Nothing is deleted by it."""

    who: list[ControlPerformer] = []
    admins: bool = True
    """Client admins may too."""


class DeleteControl(_Model):
    """Who may delete a case in Junk for good, with all its data (issue 556). It can't be undone, so
    one of them asks and another agrees, each time. Unset: nobody, client admins included."""

    who: list[PolicyPerformer] = Field(min_length=1)
    """A role's holders (never whoever covers for them), or a department level: that level alone,
    unless `or_above`. Client admins only if named here."""


class FlowControls(_Model):
    """What may be done to a running case besides its steps (issue 220); unset: nothing."""

    withdraw: WithdrawControl | None = None
    """Ends the case as `withdrawn`: every open task goes."""
    hold: HoldControl | None = None
    """Pauses the case (its tasks can't be done and its timers wait) until resumed."""
    close: CloseControl | None = None
    """Who of the client may close a case, always with a reason (issue 526): it ends as `closed`.
    Read from the live release for every running case. Unset: only platform owners, who always
    may."""
    archive: ArchiveControl | None = None
    """Read from the live release for every case. Unset: client admins, ended cases only."""
    restore: RestoreControl | None = None
    """Read from the live release for every case. Unset: client admins."""
    junk: JunkControl | None = None
    """Read from the live release for every case. Unset: client admins."""
    delete: DeleteControl | None = None
    """Read from the live release for every case. Unset: nobody may delete a case for good."""


def _escalate_target_tag(v: Any) -> str | None:
    tag = _escalate_tag(v)
    return tag if tag in ("next_level", "DeptLevel", "RolePerformer") else None


ManualEscalateTo = Annotated[
    Annotated[Literal["next_level"], Tag("next_level")]
    | Annotated[DeptLevel, Tag("DeptLevel")]
    | Annotated[RolePerformer, Tag("RolePerformer")],
    Discriminator(
        _escalate_target_tag,
        custom_error_type="escalate_to",
        custom_error_message=('escalate to "next_level", {department, level} or {role: <key>}'),
    ),
]
"""Who a step may be escalated to by hand (issue 248): the level above the step's, a level of a
department (that level and above), or a role's holders."""


class InitiatorAtLeastRule(_Model):
    initiator_at_least: DeptLevel


# A rule is a typed `Condition` (#214, schema v2); the compiler is the only producer of the JUEL
# the engine runs. Ops per field type and what each means: `zm_schema.conditions`.
Op = Literal[
    "eq",
    "ne",
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "is_set",
    "is_empty",
    "contains",
    "in",
    "not_in",
    "contains_any",
    "contains_all",
    "is_true",
    "is_false",
    "before",
    "after",
    "on_or_before",
    "on_or_after",
    "is_uploaded",
]
Number = StrictInt | Annotated[StrictFloat, AllowInfNan(False)]


EventPath = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$", max_length=200)
]
"""A dot path into a JSON payload, e.g. `data.signed_on`; a number picks a list item."""
EventKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
"""One name in a JSON object."""
InputText = Annotated[StrictStr, StringConstraints(min_length=1, max_length=10000)]


class FieldRef(_Model):
    field: str
    """Compare with another field's value instead of a literal."""


class LimitRef(_Model):
    limit: str
    """Compare with a limit the client's admin may change (issue 494): a key of `limits`."""

    _published: float | int | None = PrivateAttr(default=None)
    """The limit's own value in the document, which `WorkflowV1` puts here: what the rule reads when
    a case holds no value of the limit."""


class AskEmpty(_Model):
    ask: "LevelPerformer"
    """The case stops at the rule until one of them fills the empty field."""


Emptiness = Literal["no_match", "match"]


class FieldCondition(_Model):
    field: str
    op: Op
    value: Number | StrictStr | list[Number] | list[StrictStr] | FieldRef | LimitRef | None = None
    """A literal, a list (`between`: [low, high]; `in`, `not_in`, `contains_any`,
    `contains_all`: option ids) or `{field}`, a field of its kind: a number, a date, a text (`eq`,
    `ne`) or a select with the same options (`eq`, `ne`), or, on a number, `{limit}`, one the
    client's admin may change (issue 494); absent for the `is_*` ops. A date's
    literal is YYYY-MM-DD, or `today` or an offset from it (`P30D`, `-P1M`) in the client's
    timezone (issue 497)."""
    if_empty: Emptiness | AskEmpty | None = None
    """What a comparison answers when a field it reads is empty (issue 492): `no_match` (null
    too, but then the draft warns when the field may be empty), `match`, or `{ask}`: a person
    fills it first, when the rule turns on it. `ask` only where a case can wait: a step's skip
    rule and routes, a decision's branches and an approval step's `when`."""


NumberOp = Literal["eq", "ne", "gt", "gte", "lt", "lte", "between"]


class SumCondition(_Model):
    """The total of a line_items field's amounts, compared as a number: `{sum, op, value}`."""

    sum: str
    op: NumberOp
    value: Number | list[Number] | FieldRef | LimitRef
    if_empty: Emptiness | None = None
    """As a field's; the total is empty until every row has an amount."""


class CountCondition(_Model):
    """How many rows a line_items field has (0 until it is filled): `{count, op, value}`."""

    count: str
    op: NumberOp
    value: Number | list[Number] | FieldRef | LimitRef


class AllOf(_Model):
    all: list["Condition"] = Field(min_length=1)


class AnyOf(_Model):
    any: list["Condition"] = Field(min_length=1)


class NotOf(_Model):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)

    not_: "Condition" = Field(alias="not")


class InitiatorInRule(_Model):
    initiator_in: str
    """A department key: the person who started the case is in it, at any level."""


class PersonField(_Model):
    field: str
    """A `user` field that holds one person."""


class PersonDid(_Model):
    did: str
    """A step done before: whoever submitted it, the last time it was done."""


class PersonPlace(_Model):
    """What a person is asked to be (issue 493): in the org, or a role's holder; not both."""

    department: str | None = None
    level: LevelNo | None = None
    or_above: bool = False
    """Higher levels fit too."""
    region: str | None = None
    role: Id | None = None
    """A key of `org.roles`, held now or covered for."""


class PersonRule(_Model):
    """Where a person is in the org (issue 493): `{person, is}`. One of their departments fits all
    of `is`, so someone in Finance L1 and Legal L3 isn't "Finance L3". It reads what they were when
    they started the case, did the step or were picked, not what they became since."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)

    person: Literal["initiator"] | PersonField | PersonDid
    is_: PersonPlace = Field(alias="is")
    if_empty: Emptiness | None = None
    """What it answers when there is nobody: the field is empty, or the step was skipped or ended by
    its deadline. Null: `no_match`, and the draft warns when the field may be empty."""


class OutcomeRef(_Model):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)

    task: str
    is_: str = Field(alias="is")
    """One of the task's outcome ids, or a waiting start-case step's result: completed, rejected or
    withdrawn."""


class OutcomeRule(_Model):
    outcome: OutcomeRef


StageResult = Literal["completed", "rejected", "skipped"]


class StageRule(_Model):
    """A stage's result (issue 216): `completed`, `rejected` (an approval with `on_reject:
    end_stage`, or a watch with `end_stage`, issue 392) or `skipped` (its `run_if` didn't hold).
    Only a later stage's `run_if` reads it."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)

    stage: str
    is_: StageResult = Field(alias="is")


class RuleOutputRule(_Model):
    """An output of a rule table (issue 228), as its `rule` step set it: `{rule, output, is}`."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)

    rule: str
    """The key of a `rules` table; a `rule` step for it runs before this point."""
    output: str
    is_: StrictBool | Number | StrictStr = Field(alias="is")


class LegacyRule(_Model):
    legacy: Annotated[str, StringConstraints(min_length=1)]
    """A schema v1 rule the migration couldn't type: JUEL the compiler passes through, so live
    releases keep working. A draft or Publish refuses it: the next release rewrites it."""


_CONDITION_TAGS = {
    "all": "AllOf",
    "any": "AnyOf",
    "not": "NotOf",
    "initiator_at_least": "InitiatorAtLeastRule",
    "initiator_in": "InitiatorInRule",
    "person": "PersonRule",
    "outcome": "OutcomeRule",
    "stage": "StageRule",
    "rule": "RuleOutputRule",
    "legacy": "LegacyRule",
    "sum": "SumCondition",
    "count": "CountCondition",
    "field": "FieldCondition",
}


def _condition_tag(v: Any) -> str | None:
    if isinstance(v, BaseModel):
        return type(v).__name__
    if isinstance(v, dict):
        return next((tag for key, tag in _CONDITION_TAGS.items() if key in v), None)
    return None


Condition = Annotated[
    Annotated[FieldCondition, Tag("FieldCondition")]
    | Annotated[SumCondition, Tag("SumCondition")]
    | Annotated[CountCondition, Tag("CountCondition")]
    | Annotated[AllOf, Tag("AllOf")]
    | Annotated[AnyOf, Tag("AnyOf")]
    | Annotated[NotOf, Tag("NotOf")]
    | Annotated[InitiatorAtLeastRule, Tag("InitiatorAtLeastRule")]
    | Annotated[InitiatorInRule, Tag("InitiatorInRule")]
    | Annotated[PersonRule, Tag("PersonRule")]
    | Annotated[OutcomeRule, Tag("OutcomeRule")]
    | Annotated[StageRule, Tag("StageRule")]
    | Annotated[RuleOutputRule, Tag("RuleOutputRule")]
    | Annotated[LegacyRule, Tag("LegacyRule")],
    Discriminator(
        _condition_tag,
        custom_error_type="condition",
        custom_error_message=(
            "a rule is {field, op, value?}, {sum, op, value}, {count, op, value}, "
            "{all: [...]}, {any: [...]}, {not: ...}, "
            "{initiator_at_least: ...}, {initiator_in: ...}, {person, is}, {outcome: {task, is}}, "
            "{stage, is} or {rule, output, is}"
        ),
    ),
]
for _m in (AllOf, AnyOf, NotOf):
    _m.model_rebuild()


class PolicyLevel(LevelPerformer):
    """A department level (that level and above) in a `reassign` policy, maybe on a condition."""

    when: Condition | None = None
    """Only for cases whose latest field values meet it (issue 501), e.g. a region or an amount.
    It reads fields only, and one it can't read (not filled yet) admits nobody."""


class PolicyRole(RolePerformer):
    """A role's holders in a `reassign` policy, maybe on a condition. A role that `sees` a region
    or a condition acts only on the cases it reaches."""

    when: Condition | None = None
    """As a level entry's `when`."""


PolicyEntry = Annotated[
    Annotated[PolicyLevel, Tag("LevelPerformer")] | Annotated[PolicyRole, Tag("RolePerformer")],
    Discriminator(
        _performer_tag,
        custom_error_type="policy_entry",
        custom_error_message="name {department, level} or {role: <key>}, with an optional `when`",
    ),
]

PolicyBy = Literal["level_above", "same_or_above"] | list[PolicyEntry]
"""`level_above`: a member of the stage's department above the step's level (level 2 and above
see its steps); `same_or_above`: at its level or above; a list: exactly those it names, who see,
take, reassign and release the steps (issue 501)."""


class PolicyException(_Model):
    """Who acts on one stage's or one step's work instead of the flow's `by` (issue 501). The
    most specific one that fits a step decides: a step's, then a stage's, then the rest."""

    stage: str | None = None
    """A stage of the flow, or of a sub-flow it uses. Not with `step`."""
    step: str | None = None
    """A task of the flow, with its approval steps."""
    only: Literal["approvals", "work"] | None = None
    """`approvals`: only the approval steps; `work`: only the tasks themselves; unset: both. On
    its own, those of the whole flow."""
    by: PolicyBy


class ReassignPolicy(_Model):
    """Who may see, take, reassign and release a step that isn't theirs (issues 232 and 501)."""

    by: PolicyBy = "level_above"
    reason_required: bool = True
    holder: bool = False
    """Whoever holds a step may give it to others who could do it (issue 712), and nothing else."""
    exceptions: list[PolicyException] = []


class ExtendRung(_Model):
    """Who may give a step more time, and how much (issue 720)."""

    who: Literal["level_above", "top_level", "client_admins"] | PolicyPerformer
    """`level_above`: a member of the stage's department above the step's level; `top_level`: at
    the department's highest level; or a department level or a role that is named."""
    max_days: Annotated[int, Field(ge=1, le=365)] | None = None
    """The most days a step gets in all with their word. Unset, on the last one only: no limit."""


ExtendRungs = Annotated[list[ExtendRung], Field(min_length=1, max_length=5)]


class ExtendException(_Model):
    """Who decides for one stage's or one step's work instead; a step's own counts first."""

    stage: str | None = None
    step: str | None = None
    rungs: ExtendRungs


class ExtendPolicy(_Model):
    """Who may give a step more time (issue 720), always with a reason. A request goes to the first
    whose `max_days` covers it, all the extensions of that step together, and up from there when
    they don't answer. Nobody gives time to a step they hold."""

    rungs: ExtendRungs
    exceptions: list[ExtendException] = []


for _m in (SeesWhen, Role, Org):
    _m.model_rebuild()

Rule = Condition


# ── priority (#250) ─────────────────────────────────────────────────────────

PriorityLevel = Literal["low", "normal", "high", "urgent"]
"""Operaton task priority 25, 50, 75 or 100."""
PRIORITY_VALUES: dict[str, int] = {"low": 25, "normal": 50, "high": 75, "urgent": 100}


class PriorityRule(_Model):
    when: Rule
    then: PriorityLevel
    otherwise: PriorityLevel = "normal"


class PriorityTable(_Model):
    rule: str
    """A `rules` table, looked up with the case's latest values: it needs no `rule` step."""
    output: str
    """Its output that gives the level: `low`, `normal`, `high` or `urgent` in every row."""


class CasePriority(_Model):
    """How urgent a case is (issue 558). The level set by hand counts first, then the table's,
    then `level`. Whoever sees the case sees its level, whatever fields the table reads."""

    level: PriorityLevel = "normal"
    """What a case has while no row of `table` matches, or with no table."""
    table: PriorityTable | None = None
    set_by: list[ControlPerformer] | None = Field(default=None, min_length=1)
    """Who may set a case's level by hand, with a reason, and give it back to the table. Unset:
    nobody."""


# ── flows ───────────────────────────────────────────────────────────────────


class Option(_Model):
    id: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    label: Text


class Outcome(_Model):
    id: Id
    label: Text
    to: str | None = None
    """A task id in the same stage, `@reject` (reject the case, issue 552), `@close` (close it) or
    `@end`; default: next step."""
    comment_required: bool = False
    """`@reject` always needs a comment: it is why the case was rejected."""
    reject_reasons: list[Option] = []
    """With `@reject`: reasons to pick one of, as an approval's; none: just the comment."""
    sets_status: Id | None = None
    """A key of the flow's `statuses`: choosing this outcome sets it (wins over the task's)."""

    @property
    def needs_comment(self) -> bool:
        return self.comment_required or self.to == "@reject"


# ── SLAs (#219) ─────────────────────────────────────────────────────────────

# Weeks, days, hours, minutes, seconds; no months or years, so a duration has a fixed length.
# `semantics.duration_seconds` is the one parser. The lookahead needs the `re` engine.
Duration = Annotated[
    str,
    StringConstraints(pattern=r"^P(?!$)(\d+W)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+S)?)?$"),
]


class _SlaModel(_Model):
    model_config = ConfigDict(regex_engine="python-re")


class DueField(_SlaModel):
    field: str
    """A `date` field: the task is due on that date, when the day ends (`Calendar.day_end`)."""


def _escalate_tag(v: Any) -> str | None:
    if v in ("next_level", "initiator", "holders_manager", "performer"):
        return v
    keys = (
        set(v)
        if isinstance(v, dict)
        else set(type(v).model_fields)
        if isinstance(v, BaseModel)
        else set()
    )
    if "role" in keys:
        return "RolePerformer"
    if "from_field" in keys:
        return "FieldPerformer"
    if "department" in keys:
        return "DeptLevel"
    return None


EscalateTo = Annotated[
    Annotated[Literal["next_level"], Tag("next_level")]
    | Annotated[Literal["initiator"], Tag("initiator")]
    | Annotated[Literal["holders_manager"], Tag("holders_manager")]
    | Annotated[Literal["performer"], Tag("performer")]
    | Annotated[DeptLevel, Tag("DeptLevel")]
    | Annotated[RolePerformer, Tag("RolePerformer")]
    | Annotated[FieldPerformer, Tag("FieldPerformer")],
    Discriminator(
        _escalate_tag,
        custom_error_type="escalate_to",
        custom_error_message=(
            'escalate to "next_level", "initiator", "holders_manager", {department, level}, '
            '{role: <key>} or {from_field: <user field>}; "performer" with action notify'
        ),
    ),
]


def _top_level_tag(v: Any) -> str | None:
    tag = _escalate_tag(v)
    return tag if tag in ("holders_manager", "DeptLevel", "RolePerformer") else None


TopLevelTo = Annotated[
    Annotated[Literal["holders_manager"], Tag("holders_manager")]
    | Annotated[DeptLevel, Tag("DeptLevel")]
    | Annotated[RolePerformer, Tag("RolePerformer")],
    Discriminator(
        _top_level_tag,
        custom_error_type="top_level_to",
        custom_error_message=(
            'top_level_to is {role: <key>}, {department, level} or "holders_manager"'
        ),
    ),
]


class _SlaTime(_SlaModel):
    """When something of an SLA happens (issue 514): exactly one of `after` and `before`."""

    after: Duration | None = None
    """How long after `from`; `PT0S`: right then."""
    before: Duration | None = None
    """How long before the due date."""
    from_: Literal["due", "created"] = Field(default="due", alias="from")
    """`due`: the task's due date, and it moves with it. `created`: when the task opened."""
    count: Literal["calendar", "working"] | None = None
    """Issue 518: what the days of `after` or `before` count, as the SLA's `count`; unset: as that
    says. The due date it may count from keeps the SLA's own."""

    @model_validator(mode="after")
    def _one_time(self) -> Self:
        if (self.after is None) == (self.before is None):
            raise ValueError("give exactly one of `after` and `before`")
        if self.before is not None and self.from_ == "created":
            raise ValueError("nothing happens before the step opens: use `after`")
        return self


class Reminder(_SlaTime):
    pass


class Escalation(_SlaTime):
    to: EscalateTo
    """`next_level`: the level above the performer's (each chain link's, for an approval).
    `holders_manager` (issue 256): the reporting manager of whoever holds the task then, added by
    the worker. `performer` (issue 516), with `notify` only: whoever holds the task, else those it
    is offered to."""
    top_level_to: TopLevelTo | None = None
    """With `next_level` (issue 519): who it goes to from a step at its department's top level,
    which has no level above: a role, a level, or the holder's manager. Needed there."""
    action: Literal["add", "reassign", "notify"] = "add"
    """`add`: the target may also do the task. `reassign`: only the target may. `notify` (issue
    516): the target is told, once, and the step stays as it is."""
    channel: Literal["email", "in_app"] | None = None
    """With `notify`: how the target is told; unset: `in_app`."""

    @property
    def by_worker(self) -> bool:
        """The worker does it once it is due, not a timer of the engine (issues 256 and 516)."""
        return self.action == "notify" or self.to == "holders_manager"


class Breach(_SlaTime):
    """What ends the step when it is late (`escalate` holds what happens to it before that)."""

    do: Literal[
        "approve", "reject", "send_back", "outcome", "end_stage", "reject_case", "close_case"
    ]
    """`approve`, `reject`: an approval's own outcomes. `send_back`: an approval's, or a task's to
    an earlier step (`to`). `outcome`: a task's button (`outcome`) is taken, with its routes.
    `end_stage`: ends the stage with the result `rejected`. `reject_case`, `close_case`: ends the
    case as rejected or closed."""
    to: str | None = None
    """A task's `send_back`: the earlier task of the stage it goes back to, past its skip rule."""
    outcome: Id | None = None
    """`outcome`: the id of one of the task's `outcomes`."""
    reason: Text | None = None
    """Why, as the case's header and history show it, e.g. "No reply in 30 days"."""
    sets_status: Id | None = None
    """A key of the flow's `statuses`, set once this has happened; wins over the button's."""


class Sla(_SlaModel):
    due: Duration | DueField | None = None
    """A duration from the task's creation, or a date field."""
    remind: list[Duration | Reminder] = []
    """Reminders the worker sends: a plain duration is how long before `due`."""
    escalate: list[Escalation] = []
    on_breach: Breach | None = None
    count: Literal["calendar", "working"] = "calendar"
    """Issue 257: `working` counts days on the client's working days (`org.calendar`, holidays
    skipped) and is set by the worker; `calendar` counts every hour, as the engine does. A reminder,
    an escalation or `on_breach` may have its own."""

    def counts(self, x: _SlaTime) -> Literal["calendar", "working"]:
        return x.count or self.count

    def set_by_worker(self, x: _SlaTime) -> bool:
        """Whether working days decide when `x` happens, its own or its due date's: the engine
        can't time it."""
        return "working" in (self.counts(x), self.count if x.from_ == "due" else None)

    @property
    def reminders(self) -> list[Reminder]:
        return [Reminder(before=r) if isinstance(r, str) else r for r in self.remind]


class ApprovalStatuses(_Model):
    """Each a key of the flow's `statuses` (#231)."""

    approved: Id | None = None
    """Set by the last approval of the chain."""
    rejected: Id | None = None
    sent_back: Id | None = None


# ── approval policies (#217) ────────────────────────────────────────────────


class RelativeApprover(_Model):
    relative: Literal["initiator"]
    up: Annotated[int, Field(ge=1, le=9)]
    """Levels above the initiator's, in the flow's starting department (#217)."""


class FieldApprover(_Model):
    from_field: str
    """A `user`-type field filled by the approved task or earlier."""


class ManagerApprover(_Model):
    manager_of: str
    """Issue 256: whose reporting manager approves, the initiator's or a `user` field's person."""
    up: Literal[1, 2] = 1
    """1: their manager; 2: their manager's manager."""
    fallback: DeptLevel | None = None
    """Who gets the step when there's no such manager; null: the start or submit is refused."""


class RegionApprover(_Model):
    department: str
    level: LevelNo
    region_from: str
    """Issue 256: a `select` field whose option ids are the `org.regions` keys; the step goes to
    `<dept>__L<n>__r_<region>`, that level's members in the case's region."""


class RoleApprover(_Model):
    role: str
    """Issue 509: a role of `org.roles`; the step goes to `role__<key>`, whoever holds it then."""


class RuleApprover(_Model):
    rule: str
    """A `rules` table whose `rule` step runs before the approval (#228)."""
    output: str
    """Its `group` output: the candidate group, e.g. `finance__L3`, the step goes to."""


class LevelApprover(DeptLevel):
    or_above: bool = False
    """Issue 502: a level above may take the step too, one with a later step of its own in the
    same chain left out."""


def _approver_tag(v: Any) -> str | None:
    keys = (
        set(v)
        if isinstance(v, dict)
        else set(type(v).model_fields)
        if isinstance(v, BaseModel)
        else set()
    )
    if "relative" in keys:
        return "RelativeApprover"
    if "manager_of" in keys:
        return "ManagerApprover"
    if "region_from" in keys:
        return "RegionApprover"
    if "from_field" in keys:
        return "FieldApprover"
    if "rule" in keys:
        return "RuleApprover"
    if "role" in keys:
        return "RoleApprover"
    if "department" in keys:
        return "DeptLevel"
    return None


Approver = Annotated[
    Annotated[LevelApprover, Tag("DeptLevel")]
    | Annotated[RelativeApprover, Tag("RelativeApprover")]
    | Annotated[FieldApprover, Tag("FieldApprover")]
    | Annotated[RuleApprover, Tag("RuleApprover")]
    | Annotated[ManagerApprover, Tag("ManagerApprover")]
    | Annotated[RegionApprover, Tag("RegionApprover")]
    | Annotated[RoleApprover, Tag("RoleApprover")],
    Discriminator(
        _approver_tag,
        custom_error_type="approver",
        custom_error_message=(
            "approver must be {department, level[, or_above]}, {relative: initiator, up}, "
            "{from_field}, {rule, output}, {manager_of, up, fallback}, "
            "{department, level, region_from} or {role}"
        ),
    ),
]


class ApprovalStep(_Model):
    approver: Approver
    when: Condition | None = None
    """The step runs only when this holds (#217); null: always."""
    mode: Literal["one", "all", "at_least"] = "one"
    """Issue 218. `one`: one person of the approver's group decides. `all`: `of` people of the
    group each decide, and all must approve; `at_least`: `k` approvals of `of` are enough. Each
    is a different person; a reject or a send-back by any one of them ends the step."""
    of: Annotated[int, Field(ge=2, le=20)] | None = None
    """`all` and `at_least`: how many people decide."""
    k: Annotated[int, Field(ge=1, le=20)] | None = None
    """`at_least`: how many approvals are enough, at most `of`."""
    sla: Sla | None = None
    """This step's own deadline settings (issue 519), instead of all of the approval's `sla`; unset:
    the approval's. An empty one: no deadline."""
    name: Text | None = None
    """What the step is called in an inbox and the case's history (issue 505), e.g. "Publish the
    licence"; unset: the task's name and who approves."""
    form: str | None = None
    """What the approver fills in (issue 505), e.g. the date of the approval: asked for and saved
    only with Approve. Mode `one` only: several people would write over each other's answers."""
    needed_by: list[str] = []
    """The later stages of the same flow that need this approval (issue 844), by key. When a new
    release adds the approval, a running site already past its step is asked for it and goes on; it
    waits only before these stages, and at its end. None: it waits only at its end."""


class RejectTo(_Model):
    to: str
    """A task of the same stage: a reject sends the case back there to rework (#216)."""


class Approval(_Model):
    chain: list[ApprovalStep] = Field(min_length=1)
    """Approvers in order; each can approve, reject (if allowed) or send back."""
    allow_self: bool = False
    """Whoever did the task may approve it too (#217): submitted it, helped fill it in, or corrected
    its values since; off: separation of duties."""
    if_all_barred: Literal["allow_with_reason"] | RoleApprover | DeptLevel | None = None
    """Issue 503: when everyone who could take an approval step did the work themselves or decided
    another step of it: a role or a level gets the step too, or `allow_with_reason` lets whoever did
    the work decide with a written reason. Null: it waits for a client admin."""
    send_back_to: str | list[str] | None = None
    """Where Send back goes: a task of the stage (default: the approved task itself), or several
    (#52, S3-D6), each a choice the approver makes (outcome `send_back__<task>`)."""
    allow_reject: bool = True
    reject_reasons: list[Option] = []
    """Reasons an approver picks one of when rejecting (with a comment); none: just the comment."""
    on_reject: Literal["reject_case", "close_case", "end_stage"] | RejectTo = "reject_case"
    """What a reject does (#216): `reject_case` (issue 552; the default since v8, `close_case`
    before) ends the whole case as rejected; `close_case` ends it as closed, a neutral stop;
    `end_stage` ends this stage with the result `rejected` (later stages decide with `run_if`);
    `{to: <task>}` sends it back to a task of the stage."""
    if_reopened: Literal["re_approve", "keep"] = "re_approve"
    """What happens to an approval already given when a repair reopens the step, or an earlier one
    it follows (issue 550): `re_approve` asks for it again; `keep` lets it stand. A repair of the
    whole stage always asks again."""
    sla: Sla | None = None
    """Applies to every approval step of the chain (#219) without an `sla` of its own."""
    sets_status: ApprovalStatuses | None = None

    def sla_of(self, step: ApprovalStep) -> Sla | None:
        """The deadline settings `step` of the chain runs with (issue 519)."""
        return self.sla if step.sla is None else step.sla


class Route(_Model):
    when: Rule
    to: str
    """A task id in the same stage, or an ending as a button's (issue 495): `@reject`, `@close` or
    `@end`."""
    label: Text
    """With `@reject` it is why the case was rejected, as its people read it: nobody is asked."""
    outcome: Id | None = None
    """The decision button this route follows (issue 496): once it is chosen, its routes are tried
    in order, and when none holds the case goes where the button leads. Required on a task with
    `outcomes`, not allowed on one without."""
    sets_status: Id | None = None
    """With `@reject` or `@close`: a key of the flow's `statuses` the case then shows (wins over the
    button's and the task's)."""


class Task(_Model):
    id: Id
    name: Text
    performer: Performer
    form: str | None = None
    show: list[str] = []
    """Read-only fields from earlier steps shown on this task."""
    show_unfilled: list[str] = []
    """Those of `show` that may not be filled yet when this step opens, e.g. by a step of a stage
    still running beside (issue 483): each reads "Not filled yet" until it is. Without this,
    `show` takes only fields filled before."""
    documents_from: str | None = None
    """A multi_select filled before this step that says which documents it asks for (issue 557):
    each of its options is the key of a document field on this step's form. A picked one is
    required here, the others aren't on the form."""
    outcomes: list[Outcome] = []
    approval: Approval | None = None
    skip_if: Rule | None = None
    route: list[Route] = []
    sla: Sla | None = None
    """Due date, reminders, escalation and breach of the performer's step (#219)."""
    priority: PriorityLevel | PriorityRule | None = None
    """None: Operaton's default, 50 (#250)."""
    delegable: bool = True
    """False: nobody may ask a colleague to help with this step (#232)."""
    not_done_by: list[Id] = []
    """Earlier steps of the flow whose doers may not do this one (issue 504), e.g. the checklist a
    verdict is on: whoever submitted one of them in this case can't take the step or be given it.
    An approval keeps its task's doer out by itself (`Approval.allow_self`)."""
    draft_visible_to: Literal["holder", "holder_and_supervisors", "step_group"] = "holder"
    """Who sees the answers saved but not submitted yet (issue 478): `holder` only whoever holds the
    step, `holder_and_supervisors` also those who may reassign it, `step_group` also the people the
    step is offered to."""
    on_return: Literal["previous_answers", "latest_values", "empty"] = "previous_answers"
    """What the form opens with when the step comes back to be done again (issue 474):
    `previous_answers` what was last submitted on it, `latest_values` what the case holds now for
    its fields, `empty` nothing."""
    sets_status: Id | None = None
    """A key of the flow's `statuses`: the case shows it once the task completes (#231)."""

    @property
    def forms(self) -> list[str]:
        """The forms filled in on the step: its own, then its approvers' (issue 505)."""
        chain = self.approval.chain if self.approval else []
        return [f for f in (self.form, *(s.form for s in chain)) if f is not None]

    after: list["Trigger | AnyTrigger"] = []
    """What this step waits for once the case gets to it (issue 548), as a stage's `after`: steps
    or whole stages of the flow, its own stage's other steps too. The step before it in its lane
    still comes first: steps that wait only for their own triggers go in lanes of their own. Not in
    a for-each or a sub-flow, nor on a watch's, a cleanup or a broadcast step."""
    if_not_met: "IfNotMet | None" = None
    """What happens when a trigger in `after` can no longer be met, as a stage's: `skip` this step,
    `start` it anyway, `wait` for someone to start it, or reject the case."""
    holds_stage: bool = True
    """False: a side step (issue 507). The case goes on past it as it opens, and its stage ends
    without it."""
    at_stage_end: Literal["stay_open", "close", "move_to_case"] = "stay_open"
    """What happens to a side step still open when its stage ends: it may still be done until the
    case ends (`stay_open`), it is closed (`close`), or the case waits for it before it completes
    (`move_to_case`)."""
    go_on_without: list[PolicyPerformer] = []
    """Who may let a case go on without this step when its team is late (issue 775): a user in the
    department of a level entry at its level or above, or a role entry's holders. Empty: nobody.
    The step stays open beside the case, and may still be done until the case ends. Only on the
    one step of a parallel block's lane; it can't end or move its stage, or the case."""

    @property
    def beside(self) -> bool:
        """It runs in the case's main process, and may be open once its stage is over: a side
        step (issue 507), or one the case may go on without (issue 775)."""
        return not self.holds_stage or bool(self.go_on_without)


class Parallel(_Model):
    """Lanes that run at once; the stage goes on once every lane is done (#215)."""

    key: Id
    lanes: list[Annotated[list["StageItem"], Field(min_length=1)]] = Field(min_length=2)
    """Each lane is a sequence of steps, blocks included."""


class Branch(_Model):
    label: Text
    when: Condition
    steps: list["StageItem"] = Field(min_length=1)


class Decision(_Model):
    """A choice among branches (#215). `first`: the first branch whose rule holds, else
    `otherwise`; `all`: every branch whose rule holds, at once, else `otherwise`. An empty
    `otherwise` goes on with the next step."""

    key: Id
    name: Text
    mode: Literal["first", "all"] = "first"
    branches: list[Branch] = Field(min_length=1)
    otherwise: list["StageItem"] = []


class StartCase(_Model):
    flow: str
    """The key of the flow whose case this step opens."""
    map: dict[str, str] = {}
    """Child start-form field <- field of this case filled before the step."""
    wait: bool = False
    """True: the stage waits until the opened case ends, then routes on `<step>_result`."""
    limit: Annotated[int, Field(ge=1, le=100)] | None = None
    """At most this many cases of `flow` in one chain of cases that open each other (issue 487);
    needed where flows do. Past it the step opens none and the case goes on; with `wait` its result
    is `withdrawn`."""


class TimeoutTo(_Model):
    to: str
    """A step of the same stage the case goes to instead."""


class WaitFor(_SlaModel):
    until: str | None = None
    """A `date` field filled before the step: the stage goes on on that date."""
    after: Duration | None = None
    """How long the stage waits, from when it reaches the step."""
    event: Id | None = None
    """A key of `events` (issue 244): the stage waits until that event arrives for the case."""
    timeout: Duration | None = None
    """With `event`: how long to wait for it, from reaching the step; then `on_timeout`."""
    on_timeout: Literal["remind", "close_case"] | TimeoutTo | None = None
    """With `timeout`: `remind` opens a follow-up task for the stage's department, then waits
    again; `close_case` closes the case; `{to}` goes to that step."""

    @model_validator(mode="after")
    def _exactly_one(self) -> "WaitFor":
        if sum(x is not None for x in (self.until, self.after, self.event)) != 1:
            raise ValueError("a wait needs exactly one of `until`, `after` and `event`")
        if self.event is None and (self.timeout is not None or self.on_timeout is not None):
            raise ValueError("`timeout` and `on_timeout` go with `event` only")
        if (self.timeout is None) != (self.on_timeout is None):
            raise ValueError("`timeout` and `on_timeout` go together")
        return self


class WaitStep(_Model):
    """A step with no performer: the stage waits until a date, for a while (issue 220), or for an
    event from outside (issue 244)."""

    id: Id
    name: Text
    wait: WaitFor


class StartCaseStep(_Model):
    """A step with no performer: the worker opens a case of another flow (#223)."""

    id: Id
    name: Text
    start_case: StartCase


class Integration(_Model):
    connector: Literal[
        "http_post", "email", "pdf_letter", "gstin_verify", "pan_verify", "penny_drop"
    ]
    """Which built-in connector runs the step (`zm_schema.connectors` describes each)."""
    connection: Id | None = None
    """`http_post` and the verifications only: the name of the client's endpoint, e.g. `erp`. The
    owner sets its URL and secret in the console under this name; the workflow never holds them."""
    inputs: dict[EventKey, FieldRef | StrictBool | Number | InputText] = Field(min_length=1)
    """What the connector gets: param <- a field filled before the step, or a literal, in whose
    text `{{field}}` puts that field's value."""
    outputs: dict[EventPath, str] = {}
    """What it gives back: result -> the field it fills."""
    on_error: TimeoutTo | None = None
    """Where the case goes when the other side refuses the data (e.g. an invalid GSTIN), so a
    person can correct it. Null: the step waits under "Needs attention"."""


class IntegrationStep(_Model):
    """A step with no performer: the worker runs a connector (#245)."""

    id: Id
    name: Text
    integration: Integration


# ── rule tables (#228) ──────────────────────────────────────────────────────

RuleCellOp = Literal[
    "any",
    "eq",
    "ne",
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "in",
    "not_in",
    "is_true",
    "is_false",
    "before",
    "after",
    "on_or_before",
    "on_or_after",
    "is",
]
RuleValue = StrictBool | Number | StrictStr


class PersonIs(_Model):
    """What a rule table asks of a person (issue 498). It holds when one of their departments
    fits all of it, so someone in Finance L1 and Legal L3 isn't "Finance L3"."""

    department: str | None = None
    level: LevelNo | None = None
    or_above: bool = False
    """Higher levels fit too."""
    region: str | None = None


class RuleCell(_Model):
    """A test of one input: a #214 op (which ones suit which field type:
    `zm_schema.rules.CELL_OPS`), `is` for a person, or `any`; never free FEEL."""

    op: RuleCellOp = "any"
    value: PersonIs | Number | StrictStr | list[Number] | list[StrictStr] | None = None
    """As a condition's: absent for `any` and the `is_*` ops. Two dates may bound `between`."""


class RuleOutput(_Model):
    key: Id
    type: Literal["text", "number", "yes_no", "select", "group"]
    """`group`: an Operaton candidate group (`<dept>__L<n>` or `role__<key>`), for an approver."""
    options: list[Option] | None = None
    """select: the values a row may give."""


class RuleRow(_Model):
    when: list[RuleCell]
    """One cell per input, in the table's input order."""
    then: dict[str, RuleValue]
    """Every output's value."""


class RuleTable(_Model):
    """A decision table (#228): compiled to DMN and deployed with the release; a `rule` step
    looks a case up in it and sets `<key>__<output>` for each output."""

    name: Text
    inputs: list[str] = Field(min_length=1)
    """Field keys, filled before every `rule` step of the table, or `initiator`: whoever started
    the case."""
    outputs: list[RuleOutput] = Field(min_length=1)
    hit: Literal["first", "unique", "collect", "sum", "highest", "lowest", "count"] = "first"
    """`first`: the first row that matches wins. `unique`: rows may not overlap. The others take
    every row that matches (issue 557) and put one value in the field `into`: `collect` the list of
    what they give, in row order, each once; `sum`, `highest` or `lowest` of their numbers; `count`
    how many matched. With no match that is an empty list, 0, or nothing for `highest` and
    `lowest`. A row whose every cell is `any` always counts."""
    into: str | None = None
    """The field the result fills, for every `hit` but `first` and `unique`: a multi_select whose
    options are what the rows give (`collect`), a number (`count`), or a number, currency or
    percent. Rules, approvals, forms and for-each blocks read that field, not an output."""
    rows: list[RuleRow] = Field(min_length=1)
    ask: LevelPerformer | None = None
    """Who is asked when no row matches (issue 498): the case stops at the rule step until one of
    them gives the outputs, or the value of `into`. Null: it goes on with none, and every condition
    on them is false."""


class RuleStep(_Model):
    """A step with no performer: the engine looks the case up in a rule table (#228)."""

    id: Id
    name: Text
    rule: str
    """The key of a `rules` table."""


class ForEachBlock(_Model):
    """The steps once per item of a list (issue 218); the stage goes on once each item's steps
    are done, or once `until` holds. Its steps can't jump out of the block."""

    key: Id
    for_each: str
    """A multi_select (its picked options), checklist (its ticked items) or line_items (its rows)
    field filled before the block."""
    steps: list["StageItem"] = Field(min_length=1)
    order: Literal["parallel", "sequential"] = "parallel"
    """`parallel`: every item at once. `sequential` (issue 262): one item at a time, in the
    order `blocks.for_each_items` lists them, the next once the one before is done."""
    until: Condition | None = None
    """Issue 262, sequential only: checked after each item is done, over what the block's steps
    fill or decide; once it holds, no further item starts and the stage goes on. Each item
    starts the fields it reads that the block fills as empty."""


def _stage_item_tag(v: Any) -> str:
    if isinstance(v, dict):
        if "lanes" in v:
            return "Parallel"
        if "branches" in v:
            return "Decision"
        if "for_each" in v:
            return "ForEachBlock"
        if "wait" in v:
            return "WaitStep"
        if "integration" in v:
            return "IntegrationStep"
        if "rule" in v:
            return "RuleStep"
        return "StartCaseStep" if "start_case" in v else "Task"
    return type(v).__name__


StageItem = Annotated[
    Annotated[Task, Tag("Task")]
    | Annotated[Parallel, Tag("Parallel")]
    | Annotated[Decision, Tag("Decision")]
    | Annotated[StartCaseStep, Tag("StartCaseStep")]
    | Annotated[ForEachBlock, Tag("ForEachBlock")]
    | Annotated[WaitStep, Tag("WaitStep")]
    | Annotated[IntegrationStep, Tag("IntegrationStep")]
    | Annotated[RuleStep, Tag("RuleStep")],
    Discriminator(_stage_item_tag),
]


def _recipient_tag(v: Any) -> str | None:
    if v in ("performer", "initiator", "holders_manager"):
        return v
    keys = (
        set(v)
        if isinstance(v, dict)
        else set(type(v).model_fields)
        if isinstance(v, BaseModel)
        else set()
    )
    if "role" in keys:
        return "RolePerformer"
    if "from_field" in keys:
        return "FieldPerformer"
    if "department" in keys:
        return "DeptLevel"
    return None


Recipient = Annotated[
    Annotated[Literal["performer"], Tag("performer")]
    | Annotated[Literal["initiator"], Tag("initiator")]
    | Annotated[Literal["holders_manager"], Tag("holders_manager")]
    | Annotated[DeptLevel, Tag("DeptLevel")]
    | Annotated[RolePerformer, Tag("RolePerformer")]
    | Annotated[FieldPerformer, Tag("FieldPerformer")],
    Discriminator(
        _recipient_tag,
        custom_error_type="recipient",
        custom_error_message=(
            'notify "performer", "initiator", "holders_manager", {department, level}, '
            "{role: <key>} or {from_field: <user field>}"
        ),
    ),
]


class WatchNotice(_Model):
    to: Recipient
    channel: Literal["email", "in_app"]


class WatchThen(_Model):
    """What a watch does when its rule starts to hold: exactly one of these."""

    add_step: Task | None = None
    """A step that opens at once beside the stage's own (its stage waits for it too, unless
    its `holds_stage` is false). A stage's
    watch only; its outcomes and routes stay within it (no `to` a task, no `@end`)."""
    notify: list[WatchNotice] | None = Field(default=None, min_length=1)
    close_case: Literal[True] | None = None
    """Exit criterion (#392): close the case as `closed:<stage>`, as a reject with `close_case`
    does (cleanup included). A stage's watch only; it fires once."""
    end_stage: Literal[True] | None = None
    """Exit criterion (#392): end the stage with the result `rejected`, as a reject with
    `end_stage` does (later stages decide with `run_if`). A stage's watch only; it fires once."""

    @model_validator(mode="after")
    def _one(self) -> "WatchThen":
        chosen = [self.add_step, self.notify, self.close_case, self.end_stage]
        if sum(x is not None for x in chosen) != 1:
            raise ValueError(
                "a watch does exactly one thing: add_step, notify, close_case or end_stage"
            )
        return self

    @property
    def exits(self) -> Literal["case", "stage"] | None:
        """What the watch ends (#392): the case, its stage, or nothing."""
        return "case" if self.close_case else "stage" if self.end_stage else None


class Watch(_Model):
    """React when a value changes mid-stage (issue 249): when `when` starts to hold while a stage
    runs, do `then`. Compiled as a non-interrupting conditional event subprocess of the stage's
    process (a flow's watch: of each stage whose forms fill a field it reads)."""

    key: Id
    when: Condition
    """Fields only: no outcome, stage or initiator rule."""
    then: WatchThen
    repeat: bool = False
    """Fire each time a write leaves the rule holding, not once per case; needs a `when` that
    reads one field."""


class StageStatuses(_Model):
    """Each a key of the flow's `statuses` (#231)."""

    start: Id | None = None
    end: Id | None = None


Icon = Literal[
    "badge-check",
    "banknote",
    "boxes",
    "briefcase",
    "building-2",
    "calendar",
    "camera",
    "car",
    "chart-column",
    "clipboard-check",
    "factory",
    "file-check",
    "file-signature",
    "file-text",
    "flag",
    "folder",
    "gavel",
    "globe",
    "graduation-cap",
    "hammer",
    "handshake",
    "hard-hat",
    "heart-pulse",
    "house",
    "inbox",
    "key",
    "landmark",
    "layout-dashboard",
    "leaf",
    "list-checks",
    "mail",
    "map-pin",
    "package",
    "paint-roller",
    "palette",
    "pen-tool",
    "phone",
    "plane",
    "receipt",
    "rocket",
    "ruler",
    "scale",
    "search",
    "settings",
    "shield-check",
    "shopping-cart",
    "stethoscope",
    "store",
    "truck",
    "user-check",
    "users",
    "utensils",
    "wallet",
    "warehouse",
    "wrench",
    "zap",
]
"""The Lucide icons the agent picks from for what it creates: a stage (S3-40, the case cards'
stage strip), a flow (its cases' tiles and pages) and a nav item. One vocabulary, chosen from
what the client does: `@zm/ui`'s ICONS draws each."""

StageIcon = Icon
"""A stage's icon: the shared list (kept as a name for S3-40's callers)."""


TriggerNeeds = Literal["success", "ended"]

IfReopened = Literal["keep_going", "pause", "restart"]
"""What happens to a stage that has started when a repair reopens the step (or stage) it waited for
(issue 550). `keep_going`: its steps go on and their holders are told. `pause`: they stay open, but
can't be submitted until the trigger is met again. `restart`: its open steps are cancelled, and it
starts again, with its earlier answers, once the trigger is met again."""


class StageRef(_Model):
    """A whole stage in another's `after`, saying what it needs (issue 546); its bare key is the
    same as `needs: success`."""

    stage: Id
    needs: TriggerNeeds = "success"
    """`success`: the stage completed. `ended`: it is over, however it went (completed, rejected
    or skipped)."""
    if_reopened: IfReopened | None = None
    """What a repair back to that stage does to this one, once started (issue 550). Null: this
    stage is cancelled and runs again after it; one with a gate of its own (it waits for a step or
    an `any`, or has `if_not_met`) keeps going, as `keep_going`."""


class StepRef(_Model):
    """A milestone (#409): a step of another stage of the flow, in a stage's `after`. The stage
    starts once the step has gone its normal way on (its approval chain passed); with `outcome`,
    only when that outcome was chosen. A step in a for-each: once every item's has. When that can
    no longer happen, the waiting stage's `if_not_met` says what does (issue 546)."""

    stage: Id
    step: Id
    outcome: Id | None = None
    needs: TriggerNeeds = "success"
    """`ended`: the stage also starts once the step's stage is over without it: a skipped or
    rejected step holds nothing up."""
    if_reopened: IfReopened | None = None
    """What reopening that step does to this stage, once started (issue 550); null: `keep_going`."""


Trigger = str | StageRef | StepRef
"""One stage or step an `after` waits for; a string is a stage's key."""


class AnyTrigger(_Model):
    """Several triggers in an `after`, of which some are enough (issue 547): `{any: [a, b]}`, any
    one of them; `{any: [a, b, c], at_least: 2}`, two of them, whichever."""

    any: list[Trigger] = Field(min_length=1, max_length=10)
    at_least: Annotated[int, Field(ge=1)] = 1

    @model_validator(mode="after")
    def _enough(self) -> Self:
        if self.at_least > len(self.any):
            raise ValueError(f"`at_least` is {self.at_least}, of only {len(self.any)} triggers")
        return self


class NotMetReject(_Model):
    """Reject the case when a trigger can no longer be met (issue 546)."""

    reason: Text
    """Why, as the case's people read it, e.g. "Legal didn't clear the title"."""
    sets_status: Id | None = None
    """A key of the flow's `statuses` the case then shows."""


IfNotMet = Literal["skip", "start", "wait"] | NotMetReject

for _m in (Task, Parallel, Branch, Decision, ForEachBlock, WatchThen, Watch):
    _m.model_rebuild()


def after_any(
    entry: "Trigger | AnyTrigger | Mapping[str, Any]",
) -> "tuple[list[Any], int] | None":
    """An `after` entry's triggers and how many are enough (issue 547), as a model or as JSON; None
    for one that is a single trigger."""
    if isinstance(entry, AnyTrigger):
        return list(entry.any), entry.at_least
    if isinstance(entry, Mapping) and "any" in entry:
        return list(entry["any"]), entry.get("at_least", 1)
    return None


def after_places(entries: "Iterable[Any]") -> "Iterator[tuple[tuple[str | int, ...], Any]]":
    """Each trigger of an `after`, those inside an `any` too (issue 547), with where it is."""
    for i, e in enumerate(entries):
        if (found := after_any(e)) is None:
            yield (i,), e
        else:
            yield from (((i, "any", n), x) for n, x in enumerate(found[0]))


def after_triggers(entries: "Iterable[Any]") -> list[Any]:
    """Every trigger of an `after`, those inside an `any` too (issue 547)."""
    return [x for _, x in after_places(entries)]


def after_key(entry: "Trigger | Mapping[str, Any]") -> str:
    """The stage a trigger waits on (a milestone's stage, for ordering), as a model or as JSON."""
    if isinstance(entry, str):
        return entry
    return entry.stage if isinstance(entry, StageRef | StepRef) else str(entry["stage"])


def after_keys(entries: "Iterable[Trigger | AnyTrigger | Mapping[str, Any]]") -> list[str]:
    """The stages an `after` waits on, a milestone as its stage (#409), and each of an `any`'s
    (issue 547): for ordering only."""
    return [after_key(e) for e in after_triggers(entries)]


def after_step(entry: "Trigger | Mapping[str, Any]") -> bool:
    """Whether a trigger waits for a step (#409), not a whole stage."""
    return isinstance(entry, StepRef) or (isinstance(entry, Mapping) and "step" in entry)


def after_needs(entry: "str | Mapping[str, Any]", version: Any) -> TriggerNeeds:
    """What a trigger of a stored release needs, by the release's `schema_version`: until
    v9 (issue 546) every trigger was met by its stage's end too."""
    if not isinstance(version, int) or version < 9:
        return "ended"
    if isinstance(entry, str):
        return "success"
    return "ended" if entry.get("needs") == "ended" else "success"


def after_reopened(entry: "Trigger | Mapping[str, Any]") -> IfReopened | None:
    """A trigger's own `if_reopened` (issue 550), as a model or as JSON; None when it says none."""
    if isinstance(entry, StageRef | StepRef):
        return entry.if_reopened
    return entry.get("if_reopened") if isinstance(entry, Mapping) else None


def enough_words(n: int) -> str:
    """How many of an `any`'s triggers are enough (issue 547): "any of", "at least 2 of"."""
    return "any of" if n == 1 else f"at least {n} of"


def after_words(entry: "Trigger | AnyTrigger | Mapping[str, Any]") -> str:
    """An `after` entry in words: the stage key, or a milestone's "legal's sign_loi (signed)";
    `needs: ended` as "legal (however it ends)"; an `any` as "at least 2 of (a, b, c)"."""
    if (found := after_any(entry)) is not None:
        return f"{enough_words(found[1])} ({', '.join(map(after_words, found[0]))})"
    if isinstance(entry, str):
        return entry
    ref = entry
    if isinstance(ref, Mapping):
        ref = (StepRef if after_step(ref) else StageRef).model_validate(ref)
    late = "" if ref.needs == "success" else " (however it ends)"
    again = f" ({ref.if_reopened} if reopened)" if ref.if_reopened else ""
    if isinstance(ref, StageRef):
        return ref.stage + late + again
    words = f"{ref.stage}'s {ref.step}" + (f" ({ref.outcome})" if ref.outcome else "")
    return words + (late and f" (or once {ref.stage} ends)") + again


def gated(entry: "Stage | SubflowUse | Mapping[str, Any]") -> bool:
    """Whether a flow's entry waits at a gate of its own (`after_<key>`) from the case's start,
    as compiled: it waits for a step (#409) or for some of several triggers (issue 547), or says
    what happens when a trigger fails (issue 546) or is reopened (issue 550). Read
    from the entry alone, so it is right for a release of any schema version."""
    if isinstance(entry, Mapping):
        after, unmet = entry.get("after") or [], entry.get("if_not_met")
    else:
        after, unmet = entry.after, entry.if_not_met
    return bool(after) and (
        unmet is not None
        or any(after_any(a) is not None or after_step(a) or after_reopened(a) for a in after)
    )


class CleanupTask(Task):
    """A step that undoes a stage's work once the case closes (issue 247)."""

    undoes: Id | None = None
    """The step of the stage it undoes, e.g. the payment its refund gives back (issue 525): it
    opens if that step was done, whether or not the stage had finished. Done: it went its normal
    way on (its approval passed); in a for-each, for any item. Null: it opens if the stage had
    finished."""


class Stage(_Model):
    key: Id
    name: Text
    short: Annotated[str, StringConstraints(min_length=1, max_length=12)] | None = None
    """A short name for tight places (S3-40), e.g. "LOI", "CA CODE"; null: the name."""
    icon: StageIcon | None = None
    """The stage's icon (S3-40), a Lucide name; null: a generic one."""
    department: str
    after: list[Trigger | AnyTrigger] = []
    """What must happen first, all of it. A stage key: that stage of the same flow completed
    (`{stage, needs: ended}`: it is over, however it went). A `StepRef` (#409) waits only for one
    step of that stage. An `AnyTrigger` (issue 547) takes some of several: the stage starts once
    enough of them are met, and only once; the others go on."""
    if_not_met: IfNotMet | None = None
    """What happens when a trigger in `after` can no longer be met (issue 546), e.g. its step was
    skipped or its stage rejected. `skip`: this stage is skipped, once each stage it waits on is
    over or its trigger met (an `any`: as soon as it is met, or too few of it are left); the stages
    after it follow their own triggers. `start`: it starts anyway. `wait`: it waits, on Needs
    attention, until someone starts it or the trigger is met after all. `{reason, sets_status}`: the
    case is rejected. Required when a trigger can fail.
    A `run_if` that doesn't hold once the triggers are met counts as not met too (issue 483); only
    with `start` it skips the stage, as without an `if_not_met`."""
    tasks: list[StageItem]
    """Its steps, in order. Empty only in a draft (issue 536): Publish refuses a stage with none."""
    sla_days: Annotated[int, Field(ge=1)] | None = None
    """Days a case may spend in this stage; longer shows it as overdue (S2-29)."""
    sla_count: Literal["calendar", "working"] = "calendar"
    """Issue 520: what `sla_days` counts, as a step's `sla.count`: every day, or the client's
    working days (`org.calendar`, holidays skipped)."""
    run_if: Condition | None = None
    """The stage runs only when this holds (#216); else it is skipped (result `skipped`) and its
    successors go on, unless `if_not_met` says to wait or to reject the case. It reads what the
    steps in `after` filled and decided. Null: always."""
    sets_status: StageStatuses | None = None
    watch: list[Watch] = []
    """Watch rules while this stage runs (issue 249)."""
    cleanup: list[CleanupTask] = []
    """Steps that undo this stage's work if the case closes (or is rejected or withdrawn) after the
    stage finished, e.g. refund a deposit (issue 247). Each stage's steps run in order; the cleanup
    of every finished stage opens at the same time, and the case ends once all are done. A stage
    still running at the close gets only the steps that name a step it did (`undoes`, issue 525);
    a stage an `end_stage` reject ended did finish, so it gets its cleanup; a stage that ran twice
    (moved back) gets it twice, or once where a step has `undoes`. A flow's own stages
    only, and a cleanup step can't close the case or end a stage. It is a step like any other: a
    `skip_if` leaves it out when there is nothing to undo, e.g. no token was paid (issue 524)."""


class Subflow(_Model):
    """A set of stages several flows use (S3-54); one process, called by each user."""

    name: Text
    stages: list[Stage] = Field(min_length=1)
    """Their `after` names stages of this sub-flow only."""


class SubflowUse(_Model):
    use: str
    """The key of a `subflows` entry."""
    key: Id
    """What the flow's other stages put in `after`; also its call activity's name."""
    after: list[str | StageRef | AnyTrigger] = []
    """The stages of the flow that must complete before the sub-flow starts; as a stage's, but
    whole stages only."""
    if_not_met: IfNotMet | None = None
    """As a stage's."""


def _stage_entry_tag(v: Any) -> str:
    if isinstance(v, dict):
        return "SubflowUse" if "use" in v else "Stage"
    return type(v).__name__


StageEntry = Annotated[
    Annotated[Stage, Tag("Stage")] | Annotated[SubflowUse, Tag("SubflowUse")],
    Discriminator(_stage_entry_tag),
]


class CaseCode(_Model):
    pattern: Annotated[str, StringConstraints(pattern=r"\{seq:[1-9]\}")]
    """e.g. `MX-{seq:4}`; must contain `{seq:N}`."""
    field: str | None = None
    """A field whose value is the case's business code, e.g. its CA code (issue 482): it shows
    beside the case code once it is filled, and an event or a link finds the case by either. A
    `unique` rule on that field alone, which refuses clashes, keeps two cases from sharing one."""


class Start(_Model):
    performers: list[Performer] = Field(min_length=1)
    form: str


class ForEach(_Model):
    flow: str
    """The flow whose cases each get one scheduled case."""
    status: Literal["completed", "open", "any"] = "completed"
    """Which of them: ended well, still running, or every one."""


class Schedule(_Model):
    """Start a case of the flow every period (issue 246), by the system user."""

    every: str
    """`P<n>Y|M|W|D`, one unit, positive, e.g. `P3M`."""
    starts: date | None = None
    """The cycles' anchor; unset, 2000-01-01 (calendar-aligned). A future date runs nothing."""
    for_each: ForEach | None = None
    """One case per matching case of that flow, instead of one case per cycle."""
    copy_fields: list[str] = []
    """With `for_each`: fields copied from that case, under the same ids."""


class StatusDef(_Model):
    key: Id
    label: Text
    """What the case header and the case table show."""


NotifyOn = str
"""One of `task_assigned`, `approved`, `rejected`, `sent_back`, `stage_completed`, `case_completed`,
`case_rejected`, `case_closed`, `case_withdrawn`, `due_soon`, `overdue`, `deadline_action`,
`escalated`, `step_taken`, `step_released`, `step_reassigned`, `help_asked`, `help_answered` or
`status_changed:<key>` (checked in semantics). Issue 516: `overdue`, a step's due date passed;
`deadline_action`, what a missed deadline did to a step, by itself (its `performer` is whoever held
the step); `case_closed`, a step, a deadline or a person closed the case. For the last five fixed
ones `performer` is the person it happened to (issue 500): who held the step before, the colleague
asked, or whoever asked them."""

TakenVisibleTo = Literal["previous_holder", "group"]
"""Who sees "Taken by <name>" on an open step (issue 500): whoever held it before, or the people it
is offered to."""


class NotifyRule(_Model):
    on: NotifyOn
    to: Recipient
    channel: Literal["email", "in_app"]


class Broadcast(_Model):
    """A step sent to many running cases at once (issue 248), e.g. "Re-check FSSAI" on every open
    due diligence. Compiled as a non-interrupting message event subprocess of each listed stage's
    process; the step opens in each case that is in one of those stages when it is sent."""

    key: Id
    label: Text
    """What the console and the client admin see, e.g. "Re-check FSSAI"."""
    stages: list[str] = Field(min_length=1)
    """Keys of the flow's own stages (not a sub-flow's) the step opens in."""
    step: Task
    """Done by a department level or a role; no approval, routes, skip rule or jump."""


class OpensStep(_Model):
    step: str
    """A broadcast of the flow: its step opens on this one case."""


class OpensStage(_Model):
    stage: str
    """A stage of the flow with an `after`: it starts now, before those stages have ended."""


class StartRule(_Model):
    """Who may start work out of the normal order on one case, and when (#394): an on-demand
    step, or a stage held up by the stages before it. A configurable access policy."""

    key: Id
    label: Text
    opens: OpensStep | OpensStage
    who: list[ControlPerformer] = Field(min_length=1)
    """Who may use it: a department level (that level or above), a role's holders, or the case's
    initiator."""
    admins: bool = True
    """Client admins may use it too."""
    when: Condition | None = None
    """A rule on the case's fields that must hold; null: always."""
    while_pending: list[str] = []
    """Task ids of the flow: offered only while one of them is open (the work it holds up)."""
    where: Literal["first", "each"] | None = None
    """A step's only: when several of its stages run, start it in the first running one
    (unset) or in each."""
    max_open: Annotated[int, Field(ge=1, le=20)] | None = None
    """A step's only: how many of it may be open on the case at once; unset: one."""


CaseState = Literal["open", "completed", "rejected", "closed", "withdrawn", "archived"]
"""A case's state, as a unique rule counts it. `rejected`: a step or an approval rejected it (issue
552); `closed`: it was closed."""


class UniqueRule(_Model):
    """Values no two cases may both hold (#481): one field, or several taken together. Checked on
    every write by the live release's rules, whichever release a case runs on."""

    key: Id
    label: Text | None = None
    """What people see in the message, e.g. "Site address"; null: the fields' labels."""
    fields: list[str] = Field(min_length=1, max_length=5)
    """Together they are one value (address + city); it counts once every one is filled."""
    counts: list[CaseState] = Field(
        default=["open", "completed", "rejected", "closed", "withdrawn", "archived"], min_length=1
    )
    """The states in which another case still holds its value. Unset: all of them; only a case
    deleted for good gives its value back."""
    match: Literal["exact", "normalised"] = "normalised"
    """`normalised`: upper and lower case, spaces and punctuation don't count, except that two
    numbers next to each other stay apart (`CA 10-1` isn't `CA 101`)."""
    on_clash: Literal["refuse", "warn"] = "refuse"
    """`warn`: the value is taken, and the case's next approver must accept it with a reason."""
    across: list[str] = []
    """Other flows whose cases share the rule: they are checked too, by the same fields."""


class BelongsTo(_Model):
    """Each case of the flow belongs to one case of another flow (issue 728): a contract to its
    vendor. The owner's page lists them (the `owned_cases` block); it holds nothing up."""

    field: str
    """A required lookup on the flow's start form whose source is the owner's flow. Without this a
    lookup only says that the case uses what it picks."""


class Flow(_Model):
    key: Id
    name: Text
    case_label: Text
    """What one case is called, e.g. "Site", "Work order", "Franchisee"."""
    case_label_plural: Text | None = None
    """Its plural, e.g. "Sites", "Branches"; unset: `case_label` + "s" (`plural_label`)."""
    icon: Icon | None = None
    """What its cases look like in tiles and lists, picked for what a case is (e.g. "store" for a
    site, "wrench" for a work order); unset: "folder"."""
    case_code: CaseCode
    start: Start
    stages: list[StageEntry]
    """Empty only in a draft (issue 536): Publish refuses a flow with no stage."""
    repair_by: list[PolicyPerformer] | None = None
    """Who may repair a case of this flow (move it to a stage, skip a stage, reopen it, #243): a
    user in the department of a level entry at its level or above, or a role entry's holders
    (#511). Unset: only platform owners, through the console; no department name is special."""
    reassign: ReassignPolicy | None = None
    """Who may see, take, reassign and release this flow's steps besides the people they are for
    (#232, issue 501). Unset: `level_above`, and level 2 and above of the department see them."""
    extend_by: ExtendPolicy | None = None
    """Who may give an open step more time than its deadline, and up to how many days (issue 720).
    Unset: whoever `reassign` lets move the step, without a limit."""
    correct_by: list[CorrectEntry] | None = None
    """Who may correct a submitted value (#260), each entry any field or only some (issue 476).
    Unset: client admins, any field."""
    taken_visible_to: list[TakenVisibleTo] | None = None
    """Who sees "Taken by <name>" on a step someone else has, until it ends (issue 500). A status
    only: it opens nothing, whatever `reassign` says. Unset: both; `[]`: nobody."""
    schedule: Schedule | None = None
    """Cases of this flow start by themselves, every period (issue 246)."""
    statuses: list[StatusDef] = []
    """The business statuses a case of this flow passes through, set by `sets_status` (#231), the
    lowest rank first."""
    status_from: Literal["last_change", "highest_rank", "per_department"] = "highest_rank"
    """Which status a case shows when several departments set one (issue 465). `highest_rank`: the
    one furthest down `statuses`; a lower one set later doesn't replace it, until a repair moves or
    reopens the case. `last_change`: the last one set. `per_department`: the last one of each
    department, side by side; its main status is the highest rank."""
    controls: FlowControls | None = None
    """Withdraw, hold and close a running case (issue 220, issue 526). Unset: none of them."""
    notify: list[NotifyRule] | None = None
    """Who hears about what (#231). Unset: the defaults (task assigned to its performer in the
    app, approved and rejected to the initiator by email, and so is a deadline that rejected the
    case or pressed a button that ends it (issue 516), escalated to its targets in the app; a
    step taken, released or reassigned to whoever held it, help asked and answered to the other
    person, in the app: issue 500); `[]`: nobody. The case's history records them either way."""
    watch: list[Watch] = []
    """Watch rules over the whole flow (issue 249): each runs in the stages that can change a
    field it reads. Notify only: a step needs a stage's watch."""
    escalate_to: list[ManualEscalateTo] | None = Field(default=None, min_length=1)
    """Who a person may escalate an open step of this flow to, by hand (issue 248): the step
    stays open and the target gets an "Escalation" task with the reason. Unset: steps can't be
    escalated by hand (and the flow's stage processes compile without the escalation event)."""
    escalate_action: Literal["note", "add", "reassign"] = "note"
    """What that does to the step (issue 506). `note`: nothing, the target answers its task with a
    note. `add`: the target may do the step too, and `reassign`: only the target may (both as an
    SLA's escalation); whoever held it lets go of it, and no task is opened."""
    broadcasts: list[Broadcast] = []
    """Steps the console or a client admin may send to many running cases at once (issue 248)."""
    start_rules: list[StartRule] = []
    """Who may start an on-demand step, or a held-up stage early, on one case (#394)."""
    unique: list[UniqueRule] = []
    """Fields that identify a case: no two cases may hold the same value (#481)."""
    priority: CasePriority | None = None
    """How urgent its cases are (issue 558): lists show it, and a step that sets no `priority` of
    its own takes it. Unset: cases have no priority."""
    belongs_to: BelongsTo | None = None
    """The case of another flow each of its cases belongs to (issue 728). Unset: none."""


# ── fields and forms ────────────────────────────────────────────────────────


class DocumentRule(_Model):
    accept: list[Annotated[str, StringConstraints(min_length=1)]] = Field(min_length=1)
    """Allowed file extensions, e.g. `["pdf", "jpg"]`."""
    max_mb: Annotated[int, Field(ge=1, le=100)] = 25
    keep_versions: bool = False
    min_files: Annotated[int, Field(ge=1, le=50)] | None = None
    """At least this many files (#221). Either count makes the value a list of files, unless
    `max_files` is 1."""
    max_files: Annotated[int, Field(ge=1, le=50)] | None = None
    """At most this many files (#221)."""


DateBound = Annotated[str, StringConstraints(pattern=r"^(today|[+-]?P\d{1,4}[DWMY])$")] | FieldRef
"""`today`, an offset from today (`P30D`, `-P1Y`: days, weeks, months or years) or `{field}`,
another date field: of the same form, or one an earlier step surely fills."""
NumberBound = Number | FieldRef
"""A number or `{field}`, another number field (a computed one too), as for a date."""


class ValueChecks(_Model):
    """Checks on one value: a field's, or a table column's in each row."""

    min: NumberBound | None = None
    """number, currency, percent: the least value."""
    max: NumberBound | None = None
    min_length: Annotated[int, Field(ge=0, le=10000)] | None = None
    """text, textarea: the fewest characters."""
    max_length: Annotated[int, Field(ge=1, le=10000)] | None = None
    pattern: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    """text: a regular expression the whole value matches, e.g. `[0-9]{2}[A-Z]{5}[0-9]{4}`; no
    look-arounds, back-references or nested repeats (RE2-safe)."""
    min_date: DateBound | None = None
    """date: the earliest day."""
    max_date: DateBound | None = None
    message: Text | None = None
    """What a value that fails `pattern` (or `must_be`) is told, e.g. "Enter a 15-character
    GSTIN"."""


class ColumnChecks(_Model):
    """A table's checks on each of its rows (issue 479), by column."""

    label: ValueChecks | None = None
    """A text: `min_length`, `max_length`, `pattern` with its `message`."""
    amount: ValueChecks | None = None
    """A number: `min`, `max`."""


class FieldValidate(ValueChecks):
    """Checks on a value (#221), in the form and, authoritatively, in the API."""

    must_be: Annotated[list[str], Field(min_length=1)] | None = None
    """The answers it accepts (issue 479); the field is required, now or by a rule. yes_no: `yes`
    or `no`. select: option ids. checklist: what every item is answered, of `yes`, `no`, `na`
    (`["yes"]`: all ticked). multi_select: the options that must be ticked. On a step with decision
    buttons it holds for every button, one that rejects included."""
    min_rows: Annotated[int, Field(ge=1, le=1000)] | None = None
    """line_items: the fewest rows, once it has any: an optional table may still be left empty, so
    make the field `required` too when there must be some."""
    columns: ColumnChecks | None = None
    """line_items: checks on each row's label and amount."""


class PickFrom(_Model):
    """Members of `department` at `level` (or above), #221."""

    department: str
    level: LevelNo = 1
    or_above: bool = True
    """Also the levels above `level`; false: that level only."""
    region_from: str | None = None
    """Issue 508: only those of them in the case's region, as `PickRegion` reads it."""


class PickRole(_Model):
    """Whoever holds the role (issue 508)."""

    role: str
    """An `org.roles` key."""


class PickRegion(_Model):
    """Members of any department in the same region as the case (issue 508)."""

    region_from: str
    """The `select` field that says the case's region: its option ids are the `org.regions` keys.
    While it is empty, nobody fits."""


def _pick_tag(v: Any) -> str:
    if isinstance(v, list):
        return "Several"
    keys = (
        set(v)
        if isinstance(v, dict)
        else set(type(v).model_fields)
        if isinstance(v, BaseModel)
        else set()  # no entry at all: PickFrom says what it must be
    )
    if "role" in keys:
        return "PickRole"
    return "PickRegion" if "region_from" in keys and "department" not in keys else "PickFrom"


PickEntry = Annotated[
    Annotated[PickFrom, Tag("PickFrom")]
    | Annotated[PickRole, Tag("PickRole")]
    | Annotated[PickRegion, Tag("PickRegion")],
    Discriminator(_pick_tag),
]


# ── data lists and lookups (S3-56) ──────────────────────────────────────────

ListColumnType = Literal["text", "number", "currency", "date", "select", "yes_no", "user"]


class ListColumn(_Model):
    key: Id
    label: Text
    type: ListColumnType = "text"


class DataList(_Model):
    """Master data the client keeps (S3-56): its columns are config here, its rows are data in
    `app.list_rows`, edited by the client admin on the Lists page, so a new row needs no publish."""

    key: Id
    label: Text
    columns: list[ListColumn] = Field(min_length=1)


class ListSource(_Model):
    list: str
    """A `lists` key: the pick is one of its active rows."""


CaseState = Literal["open", "completed", "rejected", "closed", "withdrawn"]
"""A case's state as its `case_status` says, as the cases list reads it (S3-56 review): `open`
while it runs (on hold too), `completed` once its last stage is done, `rejected` when a step or an
approval rejected it (issue 552), `closed` when one closed it (`@close`, `close_case`),
`withdrawn` when its initiator withdrew it (its own state, as on the cases list: a
lookup to onboarded vendors asks for `completed` only)."""


class FlowSource(_Model):
    flow: str
    """A flow key: the pick is one of its cases."""
    status: list[CaseState] = Field(default=["open", "completed"], min_length=1)
    """The states a picked case may be in (`CaseState`); open and completed by default."""
    where: Condition | None = None
    """Only cases whose values pass this (the source flow's fields)."""


class Fill(_Model):
    from_: str = Field(alias="from")
    """A column of the list, or a field of the flow (`code` for the case code)."""
    to: str
    """A field of this form: the picked record's value is copied into it at submit."""


class OptionsFrom(_Model):
    """A `select` or `multi_select` whose options are a list's active rows (S3-56): they change
    with the list, with no publish."""

    list: str
    label: str
    """The column each option shows; it is also what the field stores (a snapshot, as a fixed
    option's id), and the API checks it against the list's active rows at submit."""


class DefaultFrom(_Model):
    """Where a field's value starts from (issue 475)."""

    field: str
    """A field of its kind that an earlier step fills."""
    edit: Literal["editable", "locked"] = "editable"
    """`editable`: the form opens with that field's latest value, and it may be changed. `locked`:
    it is that value, as it stands when the step is submitted; while the case has none, it is
    filled in by hand. Not for a user field, nor one with `options_from` or `validate`."""


class FieldDef(_Model):
    type: FieldType
    label: Text
    required: bool = False
    options: list[Option] | None = None
    document: DocumentRule | None = None
    template_rows: list[Text] = []
    """line_items: the rows' labels a new list starts with (amounts left blank), #53."""
    seed_from: str | None = None
    """line_items: an earlier line_items field whose rows (labels and amounts) a new list starts
    with, when the case has it; else `template_rows`."""
    default_from: DefaultFrom | None = None
    """Starts from the latest value of another field, one an earlier step fills (issue 475). Not
    for line_items (`seed_from`), lookups, documents, computed and info fields."""
    formula: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    """computed: arithmetic over number, currency, percent and computed fields and
    `sum(<line_items field>)` (zm_schema.formula), of its form or filled by an earlier step (issue
    475). The API computes it on start and submit, and again when a step it reads is submitted
    again."""
    since: Annotated[int, Field(ge=1)] | None = None
    """Release version that added the field (additive versioning, S2-25); publish sets it."""
    required_from_version: Annotated[int, Field(ge=1)] | None = None
    """Release version from which the field is required; publish sets it. Sites started on an
    older release keep its forms (S2-25)."""
    hidden: bool = False
    """Hidden from new forms; stored values are kept."""
    validate_: FieldValidate | None = Field(default=None, alias="validate")
    visible_if: Condition | None = None
    """Shown only when this holds over the form's values (#221); hidden, it is never required
    and its value is cleared on submit."""
    required_if: Condition | None = None
    """Required when this holds over the form's values (#221)."""
    pick_from: (
        Annotated[
            Annotated[PickFrom, Tag("PickFrom")]
            | Annotated[PickRole, Tag("PickRole")]
            | Annotated[PickRegion, Tag("PickRegion")]
            | Annotated[list[PickEntry], Field(min_length=1), Tag("Several")],
            Discriminator(_pick_tag),
        ]
        | None
    ) = None
    """user: who may be picked, one entry or a list (anyone who fits any of them): a department's
    level, a role's holders, or the people in the case's region; unset, the department of the step
    it assigns, else anyone."""
    multiple: bool = False
    """user: several people (a list of user ids), for a `people_from_field` performer (#250)."""
    help: HelpText | None = None
    """Guidance shown under the field's input; an `info` field's body (S3-55). Light formatting:
    paragraphs (a blank line), `**bold**`, `[links](https://...)` and `- ` bullets."""
    source: ListSource | FlowSource | None = None
    """lookup: where the pick comes from, a list's rows or a flow's cases (S3-56)."""
    show: list[str] = []
    """lookup: the picker's columns (list columns or flow fields, `code` for the case code); the
    first is the pick's label."""
    fills: list[Fill] = []
    """lookup: values copied from the picked record into this form's fields at submit: a
    snapshot, so the case keeps what it was decided with."""
    allow_self: bool = False
    """lookup: may pick a case of the flow the field is used in."""
    options_from: OptionsFrom | None = None
    """select, multi_select: options from a list's active rows instead of `options` (S3-56)."""
    on_conflict: Literal["refuse", "last_wins"] = "refuse"
    """When someone else saved another value after a step's form was opened (issue 477): `refuse`
    shows both and asks before replacing theirs; with `last_wins` the last submit's stands."""
    unit: Unit | None = None
    """number, computed: what the value measures, shown after it ("1,200 sq ft", "3 years"),
    issue 339. Display only: the value stays a plain number and is never converted."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)


class Cell(_Model):
    field: str
    span: Annotated[int, Field(ge=1, le=12)] = 12


class Section(_Model):
    key: Id
    title: Text
    hidden_below_level: DeptLevel | None = None
    visible_to: Audience | None = Field(default=None, min_length=1)
    """Who sees the section (#56): `"<dept>"`, `"<dept>:<n>"` (level n or above) or `"*"`;
    absent = everyone. Its fields drop out of the form and the case's values for anyone else."""
    rows: list[list[Cell]] = Field(min_length=1)
    visible_if: Condition | None = None
    """The section shows only when this holds over the form's values (#221)."""
    required_if: Condition | None = None
    """Every field of the section is required when this holds (#221)."""


class Form(_Model):
    sections: list[Section] = Field(min_length=1)


# ── apps (UI arrangement) and KPIs ──────────────────────────────────────────


class BlockRef(_Model):
    block: Annotated[str, StringConstraints(min_length=1)]
    props: dict[str, Any] = {}


class NavItem(_Model):
    page: str
    label: Text
    icon: Icon | None = None
    """Its menu icon, picked for what the page shows; unset: the label's initial when the menu is
    collapsed."""
    visible_to: Audience = Field(min_length=1)
    """`"<dept>"` (any level), `"<dept>:<n>"` (level n or above), or `"*"` for everyone (#56)."""


class PageTab(_Model):
    region: str
    """A region of the page's layout, `header` aside. Links name the tab by it (`?tab=`)."""
    label: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)] | None
    ) = None
    """The tab's name; absent: the region's own ("Tasks")."""


class Backdrop(_Model):
    """A moving background and how it is drawn, by the design library's names (D19b, D19c)."""

    kind: Literal[
        "flickering_grid", "dither", "light_rays", "ripple", "animated_grid", "interactive_grid"
    ]
    scene: (
        Literal[
            "dunes",
            "waves",
            "clouds",
            "ridgeline",
            "contour",
            "glow",
            "aurora",
            "horizon",
            "veil",
            "sunset",
            "planet",
            "moonrise",
            "orbit",
            "meridian",
            "eclipse",
            "corona",
            "orb",
        ]
        | None
    ) = None
    """`dither` only: what its dots show; null: dunes. Those from sunset on are pictures."""
    speed: Literal["still", "slow", "lively"] | None = None
    """Null: slow."""
    strength: Literal["soft", "medium", "strong"] | None = None
    """Null: medium."""
    size: Literal["small", "medium", "large"] | None = None
    """Null: large."""

    def __str__(self) -> str:
        said = self.model_dump(exclude_none=True, exclude={"kind"})
        return ", ".join([self.kind.replace("_", " "), *(f"{k} {v}" for k, v in said.items())])


class Page(_Model):
    key: Id
    layout: Annotated[str, StringConstraints(min_length=1)]
    department: str | None = None
    flow: str | None = None
    """Required for the `case` layout."""
    visible_to: Audience | None = Field(default=None, min_length=1)
    """Who may open the page (#56), as a nav item's; absent = whoever its nav items show to."""
    regions: dict[str, list[BlockRef]] = {}
    tabs: list[PageTab] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    """A `case` page's tabs in order (issue 464); one left out comes after these, under its own
    name, and one whose region has no block isn't shown. Absent: the layout's own. Left out of a
    dump when unset, so a page without it keeps its release's digest."""


AssetKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}\.(svg|png|webp)$")]
"""A brand asset's name in the client's bucket, under `brand/` (S3-39): never a URL."""
ImageKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}$")]

BRAND_IMAGES = 12
FILLER_SEEDS = 6


class Focal(_Model):
    """The point a crop keeps in view, as fractions of the width and height from the top left."""

    x: Annotated[float, Field(ge=0, le=1)]
    y: Annotated[float, Field(ge=0, le=1)]


class BrandImage(_Model):
    key: ImageKey
    """What a block's `image` prop names; stored as `<key>-1600.webp` and `<key>-800.webp`."""
    alt: Text
    """Required: what a screen reader says for the image."""
    focal: Focal | None = None
    """Absent: the centre."""


class Brand(_Model):
    """The client's logo, square mark and photos (S3-39), each a key in its bucket."""

    logo: AssetKey | None = None
    """Absent: the generated mark (the client's initials on a pattern seeded by its slug)."""
    mark: AssetKey | None = None
    """The square mark for the collapsed sidebar and the favicon; absent: the generated one."""
    images: list[BrandImage] = Field(default=[], max_length=BRAND_IMAGES)
    filler_seed: Annotated[int, Field(ge=0, lt=FILLER_SEEDS)] = 0
    """Which of the generated mark's patterns the owner kept."""


class Apps(_Model):
    theme: Annotated[str, StringConstraints(min_length=1)] = "quartz"
    """Theme preset key (D19)."""
    accent: str | None = None
    backdrop: Backdrop | None = Field(default=None, exclude_if=lambda v: v is None)
    """The moving background behind every page, until a person picks another (D19c); absent: the
    look's own canvas. Left out of a dump when unset, so a release without it keeps its digest."""
    nav: list[NavItem] = []
    pages: list[Page] = []
    brand: Brand = Brand()


KpiScope = Literal["viewer", "client"]
"""Over whose cases a KPI is counted (S3-41): `viewer`, the cases the person may see (their
level's scope, as their case list); `client`, every case of the client."""

KpiScopeSetting = Literal["viewer", "client", "switchable"]
"""The client's KPI scope (S3-41): `viewer` or `client` for everyone, or `switchable`: each
person picks Mine (`viewer`), Department (the cases that reached their departments) or All."""


class ByField(_Model):
    field: str
    """A `select` field: a figure per option."""


class KpiWhere(_Model):
    field: str
    """A `select` field."""
    value: str
    """The option a case must hold."""


class Kpi(_Model):
    """A number the client app shows (blueprint §12), computed in the client's database from
    stage milestones and field values: never SQL. `count`: cases reaching `to` (its first
    completed run) in the period; `duration`: days from `from` starting to `to` completing, per
    case reaching `to`; `open`: cases still running at the period's end; `overdue`: of those,
    cases longer in an open stage than its `sla_days`; `rejected`, `closed` (issue 458): cases that
    ended that way in the period, a withdrawn one being closed; `stage_duration`: days a stage run
    takes, overall and per stage; `sum`, `average` (issue 457): `field` added up or averaged over
    the cases open at the period's end, or with `to` over those reaching it in the period."""

    key: Id
    label: Text
    type: Literal[
        "duration",
        "count",
        "open",
        "overdue",
        "rejected",
        "closed",
        "stage_duration",
        "sum",
        "average",
    ]
    from_: str | None = Field(default=None, alias="from")
    """Stage key the measurement starts at (`duration` only)."""
    to: str | None = None
    """Stage key the measurement ends at (`count`, `duration`; optional for `sum`, `average`)."""
    field: str | None = None
    """The number `sum` and `average` read, a case's latest value (one without counts for
    neither). Only people whose level sees the field get the KPI, as for `by`'s."""
    by: Literal["department", "status", "reason"] | ByField | None = None
    """Every type but the durations: also a figure per department the case is in now (a case in two
    counts in both; for `rejected` and `closed`, the one that decided it), per business status, per
    option of a select field, or per reason picked (`rejected` and `closed`)."""
    where: KpiWhere | None = None
    """Every type but the durations: only the cases holding this option (issue 458). As for
    `field`, only people whose level sees it get the KPI."""
    reason: str | None = None
    """`rejected`, `closed`: only the cases ended with this reason, the id of one of the
    `reject_reasons` of the flow."""
    plan: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """`count` only: the date field that says when a case is planned to reach `to`. The KPI then
    also gives how many were planned by now in its period (openings against plan). As for `field`,
    only people whose level sees it get the KPI."""
    range: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]?[mw]$")] | None = None
    """The period of its number: `1m` is this month, `3m` this month and the 2 before, `4w` this
    week and the 3 before; null: the one the page asks for (12 months). A series still covers the
    page's."""
    flow: str | None = None
    """Only this flow's cases; null: every flow's."""
    status: str | None = None
    """`open` and `overdue` only: just the cases whose business status is this one (issue 465)."""
    status_of: str | None = None
    """Whose `status`: a department's key; null: the case's main status."""
    per: Literal["month", "week"] | None = None
    """A series of one point per month or week over the range; null: the value only."""
    compare: Literal["previous_period"] | None = None
    """Also the value over the range just before (the tile's delta)."""
    stat: Literal["median", "mean"] = "median"
    """How durations are summed up."""
    visible_to: Audience | None = Field(default=None, min_length=1)
    """Who gets the KPI, as a nav item's (S3-41); absent: every user."""
    scope: KpiScope | None = None
    """Over whose cases, for this KPI only, whatever the person picks; absent: the document's
    `kpi_scope`."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)


class DateRule(_Model):
    """When a case's date field falls due, start a case of another flow (issue 246)."""

    key: Id
    flow: str
    """The flow whose cases the rule watches."""
    field: str
    """A `date` field filled in `flow`; its latest value plus `offset` is the due date."""
    offset: str = "P0D"
    """`[-]P<n>Y|M|W|D`, e.g. `-P30D` for 30 days before."""
    start_flow: str
    copy_fields: list[str] = []
    """Fields copied from the source case, under the same ids."""
    link: bool = True
    """Show the new case as started from the source case."""


class EventSet(_Model):
    from_: EventPath = Field(alias="from")
    """Where the value is in the payload."""
    field: str
    """The field it fills, checked against the field's type."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)


class EventDef(_Model):
    """Something another system tells the platform about a case (issue 244), by webhook
    (`POST /hooks/{client}/{key}`) or by hand ("Mark received"); a wait step can wait for it."""

    key: Id
    label: Text
    """What people see, e.g. "Vendor signed"."""
    case_code_from: EventPath
    """Where the case code is in the payload; its business code (`case_code.field`) finds it too."""
    sets: list[EventSet] = []
    """Values it fills, saved as a submission by the system user."""


# ── brief (#352) ───────────────────────────────────────────────────────────


BriefPart = Literal[
    # the guided session's parts, in its order (issue 229, `zm_schema.session`)
    "central_object",
    "associated_objects",
    "organisation",
    "tasks",
    "approvals",
    "roles",
    "deadlines",
    "pages",
    # from before the session: they still load
    "objects",
    "actors",
    "lifecycle",
    "steps",
    "conditions",
    "repeats",
    "time",
    "automation",
    "exits",
    "telling",
    "views",
    "data",
]
BriefState = Literal["open", "answered", "default", "not_needed", "later", "example"]


class BriefSeat(_Model):
    """A department level a person the brief describes holds."""

    department: str
    """A key of `org.departments`."""
    level: LevelNo
    """One of that department's levels."""
    region: str | None = None
    """A key of `org.regions`, when the membership is regional."""


class BriefPerson(_Model):
    """One person who holds several positions at once, as the owner said it, e.g. "one person
    heads Legal and Design" (#528). The rehearsal cast and the preview studio include them."""

    name: Text
    """What the owner calls them, e.g. "Business admin"."""
    memberships: list[BriefSeat] = []
    """Their department levels, one per department."""
    roles: list[str] = []
    """Keys of `org.roles` they hold."""


class BriefItem(_Model):
    """One thing the agent must know before it builds (#352): what it asked, and the answer."""

    id: Id
    part: BriefPart
    """Which part of the process the question is about."""
    ask: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    """The question, as the agent asked it."""
    state: BriefState = "open"
    """`open` until the owner answers (`answered`), accepts the agent's default (`default`) or
    says it doesn't apply (`not_needed`). An open item stops Publish. `later`: wanted, but left
    for a later release, or not something a draft can hold yet; it stops nothing. `example`: a
    template's own words, which nobody has answered yet."""
    answer: Annotated[str, StringConstraints(max_length=4000)] | None = None
    """The owner's words, or the default they accepted."""
    refs: list[Annotated[str, StringConstraints(min_length=1, max_length=300)]] = []
    """Paths in this document the answer became, e.g. `flows[0].stages[2]`."""
    people: list[BriefPerson] = []
    """People the answer says hold several department levels or roles at once (#528): only those
    the owner stated, never guessed."""


class Brief(_Model):
    """What the client told us about its process, as data the agent keeps (#352). The compiler
    ignores it."""

    items: list[BriefItem] = []


# ── document ────────────────────────────────────────────────────────────────


class MatrixCheck(_Model):
    """When a group of conditions counts as a matrix a rule table should hold (#388)."""

    min_conditions: Annotated[int, Field(ge=2, le=50)] = 4
    """A decision's branches, a task's routes or a chain's conditional steps: at least this many."""
    min_fields: Annotated[int, Field(ge=1, le=10)] = 2
    """Read over at least this many fields."""
    enabled: bool = True
    """False: the client wants no `condition_matrix` advice at all."""


class Checks(_Model):
    """The client's settings for the build checks (#388): advice the agent and Publish give,
    tuned to the client's own policy. Data, never compiled."""

    condition_matrix: MatrixCheck = MatrixCheck()
    missing_values: Literal["warning", "error"] = "warning"
    """Issue 488: a rule or `show` that reads a field some way to it leaves empty. `error`: the
    draft can't be published until it is settled. Who does or approves a step always is one."""


class Limit(_Model):
    """A number rules compare with that the client's admins change by themselves (issue 494), e.g.
    from which amount the CFO approves too. A case keeps the value it started with."""

    label: Text
    help: HelpText | None = None
    """What it decides, for whoever changes it."""
    type: Literal["number", "currency", "percent"] = "number"
    value: Number
    """The published one: in force until an admin changes it, and what they can go back to. A
    publish that changes it doesn't undo an admin's."""
    min: Number | None = None
    max: Number | None = None
    """An admin's change stays between these."""


class WorkflowV1(_Model):
    """One client's `workflow.json` (the class keeps its v1 name; documents are schema v9)."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, title="WorkflowV1")

    schema_version: Literal[9]
    org: Org
    flows: list[Flow] = Field(min_length=1)
    subflows: dict[Id, Subflow] = {}
    fields: dict[str, FieldDef] = {}
    forms: dict[str, Form] = {}
    apps: Apps = Apps()
    kpis: list[Kpi] = []
    kpi_scope: KpiScopeSetting | None = None
    """Over whose cases the client's KPIs are counted (S3-41); absent: `viewer`. A KPI's own
    `scope` wins."""
    date_rules: list[DateRule] = []
    lists: list[DataList] = []
    """Master data lists (S3-56): their columns; their rows are the client's data."""
    rules: dict[Id, RuleTable] = {}
    """Rule tables (#228): matrices such as region × category × amount → approver level."""
    limits: dict[Id, Limit] = {}
    """The numbers a client admin may change with no publish (issue 494); a rule reads one with
    `{limit: <key>}` in place of a number."""
    events: list[EventDef] = []
    """Events from outside (issue 244): webhooks a wait step can wait for."""
    brief: Brief = Brief()
    """What the agent asked the owner and the answers (#352): data, never compiled."""
    checks: Checks = Checks()
    """The build checks' settings (#388): data, never compiled."""

    @model_validator(mode="after")
    def _semantics(self, info: ValidationInfo) -> "WorkflowV1":
        if self.limits:
            for ref in _limit_refs([self.flows, self.subflows]):
                if (limit := self.limits.get(ref.limit)) is not None:
                    ref._published = limit.value
        if isinstance(info.context, dict) and info.context.get("structural_only"):
            return self
        from zm_schema.semantics import semantic_errors

        context = info.context if isinstance(info.context, dict) else {}
        errors = semantic_errors(
            self, rules=context.get("rules", True), draft=context.get("draft", False)
        )
        if errors:
            raise ValueError("; ".join(f"{e.path}: {e.message}" for e in errors))
        return self


def _limit_refs(node: Any) -> Iterator[LimitRef]:
    """Every `{limit}` a rule in `node` compares with."""
    if isinstance(node, LimitRef):
        yield node
    elif isinstance(node, BaseModel):
        for name in type(node).model_fields:
            yield from _limit_refs(getattr(node, name))
    elif isinstance(node, dict | list):
        for x in node.values() if isinstance(node, dict) else node:
            yield from _limit_refs(x)
