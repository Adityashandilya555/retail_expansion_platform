"""The agent's tools v1 (#36, S2-04a; blueprint §10): read, org, flow, forms and checks; and
the UI tools (#39, S2-04b): pages, their blocks and the menu, which the draft's validation checks
against the layout and block manifests (catalogue.json, #37). The look (theme preset, accent) is
picked in the owner console, so no tool sets it (D19).

Each tool is a Pydantic model of its arguments, sent to Claude as a JSON schema with no extra
properties, and a handler. A strict tool's schema lists every property as required; the others say
which may be left out, and a refused call answers the arguments' `shape` (issue 536). The
edits' schemas are strict, but for the two taking a block's free-form props, which a strict schema
can't hold; the reads' aren't, to stay inside the API's limits. An edit's handler
is a pure function from the draft to an RFC 6902 patch: `drafts.apply_change` builds it from the
locked draft, validates the result and logs it under the tool's name, with undo. An edit names the
`draft_sha256` its last read or edit returned and is refused when the draft has changed since, so
it never overwrites a person's edit it hasn't seen. No tool publishes, migrates, manages people or
takes a client: the caller passes the ClientContext of the console's client. `call` answers
`{ok, summary, errors?}`, plus `data` for a read and `draft_sha256`, cut to a size (`truncated`);
an edit's `summary` is its change chip, and a done edit adds its `change_id` (the log row).
"""

import copy
import itertools
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, get_args
from uuid import UUID

import jsonpatch
from jsonpointer import JsonPointer
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticUndefined
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    checks,
    connections,
    draft_diff,
    drafts,
    overwritten,
    procedure,
    releases,
    sandbox,
    templates,
)
from zm_api.agent import fragments
from zm_api.context import ClientContext
from zm_api.errors import (
    ApiError,
    BadRequest,
    Conflict,
    FieldError,
    Forbidden,
    NotFound,
    UnprocessableContent,
)
from zm_api.kpis import reads as kpi_reads
from zm_api.words import approver_words, span_words
from zm_compiler import process_key
from zm_compiler.forms import field_schema
from zm_schema import (
    PHASES,
    SchemaVersionError,
    audience,
    catalogue,
    current_phase,
    flat_stages,
    migrate,
    models,
    page_names,
    paths,
    phases,
    picks,
    process,
)
from zm_schema import approvals as policy
from zm_schema import rules as rule_tables
from zm_schema.blocks import (
    blocks_in,
    count_var,
    is_step,
    stage_steps,
    steps_in,
    sum_var,
    tasks_in,
    waiting_steps,
)
from zm_schema.card import card, to_ask
from zm_schema.conditions import (
    FieldLeaf,
    evaluate,
    fields_of,
    leaves,
    limit_var,
    limits_of,
    op_problem,
    pair_problem,
    person_name,
    reads_today,
    tested,
    today_in,
    value_problem,
)
from zm_schema.connectors import CONNECTORS
from zm_schema.errors import loc_to_path
from zm_schema.forms import submission_errors
from zm_schema.locale import DEFAULT_FLOW_ICON, flow_icon, locale_of, plural_label, timezone_of
from zm_schema.models import (
    DEFAULT_LOCALE,
    Approver,
    Backdrop,
    BriefPart,
    ByField,
    Calendar,
    Condition,
    FieldDef,
    FieldType,
    Icon,
    Id,
    IfNotMet,
    IfReopened,
    KpiWhere,
    NotifyRule,
    Org,
    PersonField,
    PersonRule,
    PriorityLevel,
    RuleTable,
    StatusDef,
    TriggerNeeds,
    Unit,
    after_keys,
    after_words,
)
from zm_schema.semantics import reserved_names
from zm_schema.session import ROUNDS, TOLD, object_unsettled, session
from zm_schema.versioning import dated_slas, upgrade

log = logging.getLogger("zm_api.agent.tools")

Doc = dict[str, Any]
Patch = drafts.Patch
Result = dict[str, Any]


# --- arguments -----------------------------------------------------------------------------------
# One may be left out when that can only mean "none" or "keep what is there" (issue 536). One whose
# null or empty value takes something away (a task's form, a page's audience) is always given, so a
# forgotten argument never removes or widens anything.


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


class _Edit(_Args):
    draft_sha256: str = Field(exclude=True)
    """The `draft_sha256` your last read or edit returned; if the draft has changed since, the
    edit is refused and you read it again."""


def _all_given[M: BaseModel](model: type[M]) -> type[M]:
    """Every argument given: for the edit that replaces what an `add_` tool made, where one left
    out would clear a value nobody asked to clear."""
    for field in model.model_fields.values():
        field.default, field.default_factory = PydanticUndefined, None
    model.model_rebuild(force=True)
    return model


class NoArgs(_Args):
    pass


class TaskRef(_Args):
    task_id: str


class TaskToRemove(_Edit):
    task_id: str


class FormRef(_Args):
    form: str
    """Form key, as a task's `form` names it."""


class TemplateRef(_Edit):
    template: str
    """Template key from list_templates."""


class ResetSource(_Args):
    template: str | None = None
    """A template key from list_templates."""
    client: str | None = None
    """Another client's slug; with `version`."""
    version: int | None = None
    """That client's published release number."""

    @model_validator(mode="after")
    def _one(self) -> "ResetSource":
        if (self.template is None) == (self.client is None) or (self.client is None) != (
            self.version is None
        ):
            raise ValueError("give a template, or a client with its version, not both")
        return self


class ResetDraft(_Args):
    source: ResetSource
    confirmed: bool = False
    """True only after the owner agreed to replace the whole draft."""
    draft_sha256: str | None = Field(exclude=True)
    """The `draft_sha256` your last read or edit returned; if the draft has changed since, the
    reset is refused and you read it again. Null skips the check."""


class FragmentSource(_Args):
    draft: bool = False
    """True: this client's draft."""
    template: str | None = None
    client: str | None = None
    version: int | None = None

    @model_validator(mode="after")
    def _one(self) -> "FragmentSource":
        kinds = [self.draft, self.template is not None, self.client is not None]
        if sum(kinds) != 1 or (self.client is None) != (self.version is None):
            raise ValueError("give exactly one of draft, template, or client with its version")
        return self


class StagePick(_Args):
    flow: str
    key: str
    """A stage key, or a sub-flow use's key."""


class Pick(_Args):
    flow: str | None = None
    """Copy a whole flow."""
    stage: StagePick | None = None
    """Copy one stage."""

    @model_validator(mode="after")
    def _one(self) -> "Pick":
        if (self.flow is None) == (self.stage is None):
            raise ValueError("pick a flow or a stage, not both")
        return self


class Into(_Args):
    flow: str
    """A flow: the new flow's key when copying a flow, else an existing flow."""
    after: list[str] = []
    """A copied stage's `after` (stage keys of that flow)."""


class ImportFragment(_Args):
    source: FragmentSource
    pick: Pick
    into: Into
    prefix: Id | None = None
    """Colliding ids become `<prefix>_<id>`; needed only when some collide."""
    draft_sha256: str | None = Field(exclude=True)
    """The `draft_sha256` your last read or edit returned; if the draft has changed since, the
    import is refused and you read it again. Null skips the check."""


class NewDepartment(_Edit):
    key: str
    """Short key, e.g. `legal`; it names the Operaton groups (`legal__L1`), so it never changes."""
    name: str
    levels: list[str]
    """Level names, L1 (most junior) first."""


class RenameDepartment(_Edit):
    department: str
    name: str


class NewRole(_Edit):
    key: str
    """Lowercase letters, digits and `_`, starting with a letter; it names the Operaton group
    (`role__<key>`), so it never changes."""
    name: str
    department: str | None = None
    """The department it sits in, shown only; null = none."""
    sees: str | dict[str, Any] | None
    """Which cases its holders see beyond their levels': `all`, `own`, `{"region_from": <select
    field of region keys>}` (the region the client admin gives each holder) or `{"when": <rule
    over fields>}`; null = nothing more."""
    may: list[Literal["withdraw", "hold"]]
    """What its holders may do to any case they see, on every flow with that control; [] none."""
    read_only: bool
    """Its holders only look: no step, start, control or capability may name it."""


class RoleChanges(_Edit):
    role: str
    name: str
    department: str | None
    """Null = none."""
    sees: str | dict[str, Any] | None
    """As add_role's; null removes it."""
    may: list[Literal["withdraw", "hold"]]
    """As add_role's."""
    read_only: bool
    """As add_role's."""


class RoleRef(_Edit):
    role: str


class RegionIn(_Args):
    key: str
    """Lowercase letters and digits, starting with a letter (e.g. `west`); it names the Operaton
    groups `<dept>__L<n>__r_<key>`, so keep it once people are placed in it."""
    name: str


class Regions(_Edit):
    regions: list[RegionIn]
    """Every region, replacing the list; [] turns regions off."""


class CalendarIn(_Edit):
    timezone: str
    """IANA name of where the client works, e.g. `Asia/Kolkata` (the default), `Asia/Dubai`."""
    weekly_off: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]]
    """The days nobody works, e.g. ["sat", "sun"]; the default is ["sun"]."""
    region_field: str | None
    """With regions set: the `select` field (options = the region keys) saying a case's region,
    so a regional holiday moves only its cases' deadlines. Null: holidays are company-wide."""
    day_end: str | None
    """When a deadline read from a date field ends on its day, `HH:MM` in the timezone, e.g.
    `18:00`. Null: `23:59`, the whole day."""
    date_on_day_off: Literal["next", "previous", "keep"] | None
    """With `count: working`, where such a deadline goes when its date is a day off: the `next`
    working day (null), the `previous` one, or it stays (`keep`)."""


class LocaleIn(_Edit):
    currency: str
    """ISO 4217 code of the client's money, e.g. "INR", "AED", "GBP", "USD"."""
    number_format: str
    """BCP 47 tag numbers and dates are written in, e.g. "en-IN" (lakh, crore), "en-AE", "en-GB",
    "en-US"."""
    country: str
    """ISO 3166-1 alpha-2 code of where the client works, e.g. "IN", "AE", "GB": the address
    field's regions and postal code."""


class LimitSetting(_Edit):
    key: str
    """Short id, e.g. `cfo_above`; it never changes."""
    label: str
    """What the client's admins read, e.g. "CFO approves above"."""
    help: str | None = None
    type: Literal["number", "currency", "percent"] = "number"
    value: float | None
    """What it starts at; null removes the limit (no rule may read it any more)."""
    min: float | None = None
    max: float | None = None
    """The bounds an admin's change stays between; ask the owner for them."""


class NewDateRule(_Edit):
    key: str
    """Short id, e.g. `renewal`; it never changes."""
    flow: str
    """The flow whose cases the rule watches."""
    field: str
    """A `date` field filled in that flow."""
    offset: str
    """`P0D` (the day itself), or `[-]P<n>D|W|M|Y` with one unit: `-P30D` is 30 days before."""
    start_flow: str
    """The flow to start a case of when the date comes."""
    copy_fields: list[str]
    """Fields copied from the case, under the same ids; every required field of the new flow's
    start form must be here (nobody fills it in)."""
    link: bool
    """True: the new case shows the case it came from."""


class DateRuleChanges(NewDateRule):
    """Every value is set, the key names the rule."""


class DateRuleRef(_Edit):
    key: str


class NewKpi(_Edit):
    key: str
    """Short id, e.g. `loi_to_launch`; it never changes."""
    label: str
    """What the tile says, e.g. "LOI to launch (days)"."""
    type: Literal[
        "count",
        "duration",
        "open",
        "overdue",
        "rejected",
        "closed",
        "stage_duration",
        "sum",
        "average",
    ]
    """count: cases reaching `to` (its first completed run) per period. duration: days from
    `from` starting to `to` completing, per case reaching `to`. open: cases running at the
    period's end. overdue: of those, cases longer in an open stage than its sla_days. rejected:
    cases rejected in the period. closed: cases closed early or withdrawn in it.
    stage_duration: days a stage run takes, overall and per stage. sum, average: `field` added up
    or averaged, e.g. "Token outstanding", over the open cases, or with `to` over those reaching
    it per period."""
    from_: str | None = Field(default=None, alias="from")
    """duration only: the stage key it starts at; null for every other type."""
    to: str | None = None
    """count and duration: the stage key it ends at; sum and average: only the cases reaching that
    stage, null for the open ones; null for the other types."""
    field: str | None = None
    """sum and average: the number, currency, percent (average only) or computed field they read;
    null for the other types. Whoever can't see the field on any form doesn't get the KPI."""
    by: Literal["department", "status", "reason"] | ByField | None = None
    """Not for durations: also a figure per department the case is in now (rejected and closed:
    whose decision it was), per business status, per option of a select field
    (`{"field": "city"}`), or, rejected and closed only, per reason picked; null: the total only."""
    where: KpiWhere | None = None
    """Not for durations: only the cases holding this option of a select field, e.g.
    `{"field": "city", "value": "pune"}`; null: all of them."""
    plan: str | None = None
    """count only: the date field that says when a case is planned to reach `to`, e.g. the planned
    launch date: the tile then says "3 of 5 planned". Null: no plan."""
    reason: str | None = None
    """rejected and closed: only those with this reason, an id of an approval's or a button's
    `reject_reasons`, e.g. "Rejected for Legal"; null: any reason."""
    range: str | None = None
    """The period of the number: `1m` this month, `3m` this month and the 2 before, `4w` this week
    and the 3 before; null: the last 12 months. Say it in the label ("… this month")."""
    flow: str | None = None
    """Only this flow's cases; null: every flow's."""
    status: str | None = None
    """open and overdue only: just the cases whose business status is this one."""
    status_of: str | None = None
    """Whose `status`: a department's key; null: the case's main status."""
    per: Literal["month", "week"] | None = None
    """A series, one point per month or week (a trend chart); null: the number only."""
    compare: Literal["previous_period"] | None = None
    """previous_period: also the number over the period before (the tile's change)."""
    stat: Literal["median", "mean"] = "median"
    """How durations are summed up; median unless the owner asks for the average."""
    visible_to: list[str] | None
    """As a menu item's `visible_to`; null: every user."""
    scope: Literal["viewer", "client"] | None = None
    """Pins whose cases it counts, whatever the client's `kpi_scope`: viewer, the cases the
    person may see; client, every case (e.g. a management figure). Null: the client's setting."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)

    def value(self) -> Doc:
        """The KPI as workflow.json holds it, unset members left out; 422 when its milestones
        don't fit its type."""
        takes, may = {
            "duration": (("from", "to"), ()),
            "count": (("to",), ()),
            "sum": (("field",), ("to",)),
            "average": (("field",), ("to",)),
        }.get(self.type, ((), ()))
        # `by`, `where` and `reason` are the draft's own check to refuse, with the value's
        given_ = {"from": self.from_, "to": self.to, "field": self.field}
        for name, given in given_.items():
            if name not in may and (given is None) == (name in takes):
                need = "needs" if name in takes else "takes no"
                raise UnprocessableContent(
                    f"A {self.type} KPI {need} '{name}'",
                    errors=[FieldError(path=f"/{name}", message=f"{need} '{name}'")],
                )
        out = self.model_dump(by_alias=True, exclude={"draft_sha256"})
        if out["stat"] == "median":
            del out["stat"]
        return {k: v for k, v in out.items() if v is not None}


@_all_given
class KpiChanges(NewKpi):
    """Every value is set, the key names the KPI."""


class KpiRef(_Edit):
    key: str


class KpiScopeIn(_Edit):
    scope: Literal["viewer", "client", "switchable"] | None
    """viewer: each person's KPIs count the cases they may see; client: every case, for
    everyone; switchable: each person picks Mine, Department or All. Null: back to viewer."""


class BackdropIn(_Edit):
    backdrop: Backdrop | None
    """Null: none, the look's own canvas."""


class MatrixCheckIn(_Edit):
    min_conditions: int | None
    """A decision's branches, a task's routes or a chain's conditional steps: at least this many
    (2-50) make a matrix. Null: the default, 4."""
    min_fields: int | None
    """…read over at least this many fields (1-10). Null: the default, 2."""
    enabled: bool
    """False: no `condition_matrix` advice for this client at all."""


class MissingValuesIn(_Edit):
    level: Literal["warning", "error"]
    """error: Publish refuses the draft while a rule or `show` reads a value that may be empty."""


class FlowSchedule(_Edit):
    flow: str
    schedule: dict[str, Any] | None
    """`{"every": "P1M", "starts": "2026-01-01" (optional), "for_each": {"flow": <flow>,
    "status": "completed"|"open"|"any"} (optional), "copy_fields": [<field>, ...] (optional)}`;
    null removes the schedule."""


class RuleTableIn(_Edit):
    key: str
    """The table's key (a letter, then letters, digits or _), as rule steps, conditions and
    approvers name it."""
    table: dict[str, Any] | None
    """{name, inputs: [field key…], outputs: [{key, type, options}], hit, into, rows: [{when,
    then}]}.
    `type`: text, number, yes_no, select (with options) or group (a candidate group such as
    `finance__L3`, for an approver). `hit`: `first` (the first matching row wins), `unique`
    (rows may not overlap), or one that takes every matching row and puts one value in the field
    `into`: `collect` (the list of what they give, in row order, into a multi_select with those
    options), `sum`, `highest` or `lowest` (of a number output, into a number, currency or percent
    field), `count` (how many matched, into a number field). Those have one output, and later steps
    read the field, never the output. `when`: one cell per input, `{op: "any"}` or a condition op
    with its value (`eq`, `ne`, `in`, `not_in`, `gt`, `gte`, `lt`, `lte`, `between` [low, high],
    `is_true`, `is_false`; on a date `before`, `after`, `on_or_before`, `on_or_after` or
    `between`, with `2027-03-31`); `then`: every output's value. An input may also be a person,
    `initiator` (whoever started the case) or a user field: its cells take `{op: "is", value:
    {department, level, or_above, region}}` with what matters of it, and only `hit: first` works.
    `ask` ({department, level, or_above}): who gives the outputs when no row matches; without it
    or a default row (every cell `any`) such a case goes on with none (an empty list or 0 where
    rows are collected; there a row whose every cell is `any` always counts). null removes the
    table."""


class RuleTableRef(_Args):
    key: str


class RuleTableTry(_Args):
    key: str
    values: dict[str, Any]
    """The table's inputs by field key, as a form fills them; a person (`initiator` or a user
    field) as their place in the org, `{"department": "finance", "level": 3, "region": null}`."""


class LevelIn(_Args):
    name: str
    scope: Literal["own", "department", "all"] | None = None
    """Which cases people at this level see (#56): `own` (they started, submitted in or have an
    open task in), `department` (own, plus every case that reached their department's stage) or
    `all`. Null keeps the level's scope as it is (a new level: `all`); set it only when asked."""


class Levels(_Edit):
    department: str
    levels: list[LevelIn]
    """Every level, L1 (most junior) first; replaces the ladder."""


class LevelPerformer(_Args):
    department: str
    level: int
    or_above: bool
    """Higher levels of the department may do it too."""


class InitiatorPerformer(_Args):
    initiator: Literal[True]
    """The person who started the case."""


class RolePerformer(_Args):
    role: str
    """A role of the draft's `org.roles`: whoever holds it when the task is created."""


class FallbackLevel(_Args):
    department: str
    level: int


class FieldPerformer(_Args):
    from_field: str
    """A user-type field filled earlier in the case."""


class FieldOrFallback(FieldPerformer):
    fallback: FallbackLevel | RolePerformer
    """Who gets the step when the field is empty (issue 488)."""


Performer = LevelPerformer | InitiatorPerformer | FieldPerformer | RolePerformer


class PolicyLevel(LevelPerformer):
    when: dict[str, Any] | None = None
    """Only on cases whose fields meet it: a rule over fields (region, amount, category), e.g.
    `{"field": "amount", "op": "gt", "value": 1000000}`; left out: every case. A case where a
    field it reads isn't filled yet doesn't count."""


class PolicyRole(RolePerformer):
    when: dict[str, Any] | None = None
    """As a level's `when`."""


PolicyBy = Literal["level_above", "same_or_above"] | list[PolicyLevel | PolicyRole]


class PolicyException(_Args):
    stage: str | None = None
    """A stage's key. Not with `step`."""
    step: str | None = None
    """A task id: the task and its approval steps."""
    only: Literal["approvals", "work"] | None = None
    """Only the approval steps, or only the tasks themselves; left out: both. Alone (no stage or
    step): those of the whole flow."""
    by: PolicyBy
    """Who acts there, instead of the flow's `by`."""


class ReassignPolicy(_Args):
    by: PolicyBy
    """`level_above`: a member of the stage's department above the step's level (level 2 and above
    see its steps); `same_or_above`: at its level or above; a list: exactly those it names (a
    department level and above, or a role's holders) see, take, reassign and release the steps,
    and no other head does: name the department heads too if they should."""
    reason_required: bool
    holder: bool = False
    """Whoever holds a step may also give it to others who could do it, only that step; left out:
    only those `by` names may."""
    exceptions: list[PolicyException] = []
    """Other people for one stage, one step, or every approval; a step's beats its stage's."""


class CorrectOnly(_Args):
    """All that any of these names; give at least one."""

    fields: list[str] = []
    forms: list[str] = []
    """The fields on these forms, a step's or the start form."""
    departments: list[str] = []
    """The fields on the forms these departments' steps fill, and the start form of a flow they
    start: "Finance corrects only what Finance filled in"."""


class CorrectLevel(LevelPerformer):
    only: CorrectOnly | None = None
    """Which values they may correct; left out: every one they can see."""


class CorrectRole(RolePerformer):
    only: CorrectOnly | None = None
    """As a level's `only`."""


class EscalateLevel(_Args):
    department: str
    level: int
    """That level and the ones above it get the escalation."""


class ExtendRung(_Args):
    who: Literal["level_above", "top_level", "client_admins"] | LevelPerformer | RolePerformer
    """`level_above`: the step's department above its level; `top_level`: that department's
    highest level; `client_admins`; or a level (and above, with `or_above`) or a role by name."""
    max_days: int | None = None
    """The most days a step gets in all with their word; the last one alone may have no limit."""


class ExtendException(_Args):
    stage: str | None = None
    step: str | None = None
    """A stage or a step, one of them."""
    rungs: list[ExtendRung]


class ExtendPolicy(_Args):
    rungs: list[ExtendRung]
    """In order, each able to give more days than the one before."""
    exceptions: list[ExtendException] = []
    """Other people for one stage or one step; a step's beats its stage's."""


class FlowPolicy(_Edit):
    """Only the keys you give change; a key given as null is removed (back to its default)."""

    flow: str
    repair_by: list[LevelPerformer | RolePerformer] | None = None
    """Who may repair a case (move it to a stage, skip one, reopen it): a user at or above a level
    entry's level, or a role's holders; unset: only platform owners."""
    reassign: ReassignPolicy | None = None
    """Who may see, take, reassign and release a step that isn't theirs; unset: `level_above`,
    with a reason. Replaced whole."""
    extend_by: ExtendPolicy | None = None
    """Who may give an open step more time than its deadline, and up to how many days; unset:
    whoever may reassign the step, no limit. Replaced whole."""
    correct_by: list[CorrectLevel | CorrectRole] | None = None
    """Who may correct a submitted value of any step, each maybe `only` some fields; unset: client
    admins, any value."""
    escalate_to: list[Literal["next_level"] | EscalateLevel | RolePerformer] | None = None
    """Who a person may escalate an open step to by hand, with a reason: `next_level` (the level
    above the step's), a department level, or a role; unset: nobody."""
    escalate_action: Literal["note", "add", "reassign"] | None = None
    """What that does. `note` (unset): the step stays with who holds it and the target answers with
    a note; `add`: the target may do the step too; `reassign`: only the target may."""
    taken_visible_to: list[Literal["previous_holder", "group"]] | None = None
    """Who sees "Taken by <name>", read-only, on a step someone else has until it ends: whoever held
    it before, the people it is offered to; unset: both; empty: nobody."""


class WithdrawControl(_Args):
    who: list[LevelPerformer | RolePerformer | InitiatorPerformer]
    """Who may withdraw: a department level (that level or above), a role's holders, or whoever
    started the case."""
    reason_required: bool


class HoldControl(_Args):
    who: list[LevelPerformer | RolePerformer | InitiatorPerformer]
    clock: Literal["pause", "keep_running"]
    """The case's deadlines meanwhile. `pause`, unless the owner says otherwise: on resume, open due
    dates and timers move by the time held, and days in stage leave it out; a due date read from a
    date field stays.
    `keep_running`: nothing moves, and what fell due while held happens on resume."""
    extend_by: list[LevelPerformer | RolePerformer] | None = None
    """Who alone may give a step more time while the case is held; left out: client admins."""


class CloseControl(_Args):
    who: list[LevelPerformer | RolePerformer | InitiatorPerformer]


class FlowControlsIn(_Edit):
    flow: str
    withdraw: WithdrawControl | None
    """Who may end a running case as withdrawn (every open task goes); null = nobody."""
    hold: HoldControl | None
    """Who may put a case on hold (its tasks and timers wait) and resume it; null = nobody."""
    close: CloseControl | None
    """Who of the client may close a case at any point, always with a reason (it ends as closed);
    null = only platform owners, who always may."""


class ArchiveRuleIn(_Args):
    who: list[LevelPerformer | RolePerformer | InitiatorPerformer]
    """Who may, besides client admins; [] = nobody else."""
    admins: bool
    """Client admins may too (the default)."""
    when: dict[str, Any] | None
    """A rule on the case's fields that must hold; null: always."""


class ArchivingIn(ArchiveRuleIn):
    open: bool
    """Cases that still run may be archived too: they are paused, and so are their deadlines."""
    after_days: int | None
    """Archive a case by itself this many days after it ended; null: never."""
    in_kpis: bool
    """Past KPI figures keep archived cases; false: no figure counts them."""


class FlowArchivingIn(_Edit):
    flow: str
    archive: ArchivingIn | None
    """null: client admins, for ended cases only."""
    restore: ArchiveRuleIn | None
    """null: client admins."""


class JunkRuleIn(_Args):
    who: list[LevelPerformer | RolePerformer | InitiatorPerformer]
    """Who may, besides client admins; [] = nobody else."""
    admins: bool
    """Client admins may too (the default)."""


class DeleteRuleIn(_Args):
    who: list[LevelPerformer | RolePerformer]
    """Who may delete a case for good: a role's holders, or a department level (that level alone,
    unless `or_above`). Client admins may not unless they are among them. One of them asks and
    another agrees, each time, so at least two people have to hold what you name."""


class FlowJunkIn(_Edit):
    flow: str
    junk: JunkRuleIn | None
    """Who may move an archived case to Junk and take it out; null: client admins."""
    delete: DeleteRuleIn | None
    """Who may delete a case in Junk for good; null: nobody, client admins included."""
    owner_confirmed: bool
    """True only once the owner, told that a deletion can't be undone, has said in this
    conversation exactly who may delete. `delete` is refused without it."""


class StartRuleIn(_Args):
    key: str
    """Unique in the flow: a letter, then letters, digits or `_`."""
    label: str
    """What the case page's Start menu shows, e.g. "Start Legal now"."""
    step: str | None = None
    """A broadcast's key: the rule opens its step on one case. Exactly one of step and stage."""
    stage: str | None = None
    """A stage of the flow's own with an `after` (and no run_if): the rule starts it before the
    stages it waits for have ended, and it doesn't start again when they do."""
    who: list[LevelPerformer | RolePerformer | InitiatorPerformer]
    """Who may use it: a department level (or above), a role's holders, or the case's starter."""
    admins: bool
    """Client admins may use it too (true unless the owner says no)."""
    when: dict[str, Any] | None = None
    """A condition on the case's fields (as a route's `when`); null = always."""
    while_pending: list[str] = []
    """Task ids: offered only while one of them is still open (the work holding things up);
    empty = always."""
    where: Literal["first", "each"] | None = None
    """A step rule only: the first of the step's running stages (null = first), or each."""
    max_open: int | None = None
    """A step rule only: how many of the step may be open on the case at once (null = 1)."""


class StartRulesIn(_Edit):
    flow: str
    rules: list[StartRuleIn]
    """Every start rule of the flow; empty removes them."""


class UniqueRuleIn(_Args):
    key: str
    """Short id, e.g. `ca_code`."""
    label: str | None = None
    """What people read when it clashes, e.g. "Site address"; null: the field's label."""
    fields: list[str]
    """The field, or up to 5 that make one value together (address and city). Plain fields only:
    no files, people, yes/no or lists."""
    counts: (
        list[Literal["open", "completed", "rejected", "closed", "withdrawn", "archived"]] | None
    ) = None
    """Which other cases still hold their value (`closed`: rejected or closed in a stage); null =
    all: only a case deleted for good gives it back."""
    match: Literal["exact", "normalised"] | None = None
    """null = `normalised`: capitals, spaces and punctuation don't count ("CA-101" = "ca 101"), but
    two numbers next to each other stay apart ("CA 10-1" is not "CA 101")."""
    on_clash: Literal["refuse", "warn"] | None = None
    """null = `refuse`. `warn`: the case goes on, and its next approver must accept the clash with
    a reason (needs an approval after the field is filled)."""
    across: list[str] = []
    """Other flows whose cases share the values, by the same fields; [] = this flow only."""


class UniqueIn(_Edit):
    flow: str
    rules: list[UniqueRuleIn]
    """Every unique rule of the flow; empty removes them."""


class PriorityTableIn(_Args):
    rule: str
    """A rule table's key."""
    output: str
    """Its output that is `low`, `normal`, `high` or `urgent` in every row."""


class CasePriorityIn(_Args):
    level: PriorityLevel
    """What a case has while no row of the table matches it, or with no table."""
    table: PriorityTableIn | None
    set_by: list[LevelPerformer | RolePerformer | InitiatorPerformer]
    """Who may change a case's level by hand, always with a reason; empty: nobody."""


class FlowPriorityIn(_Edit):
    flow: str
    priority: CasePriorityIn | None
    """Replaced whole; null: the flow's cases have no priority."""


class EventSetIn(_Args):
    from_: str = Field(alias="from")
    """A dot path into the payload, e.g. `data.signed_on`; a number picks a list item."""
    field: str
    """The field it fills: text, textarea, number, currency, percent, date, select, yes_no or
    rating."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True, populate_by_name=True)


class NewEvent(_Edit):
    key: str
    """Short id, e.g. `vendor_signed`; it never changes and names the webhook."""
    label: str
    """What people see, e.g. "Vendor signed"."""
    case_code_from: str
    """A dot path to the case code in the payload, e.g. `data.case_code`; the flow's business code
    (`update_flow`) names the case too."""
    sets: list[EventSetIn] = []
    """The values it fills, each into a field of the draft; [] = none."""


@_all_given
class EventChanges(NewEvent):
    """Every value is set, the key names the event."""


class EventRef(_Edit):
    key: str


class WaitTimeoutTo(_Args):
    to: str
    """A task of the same stage."""


class WaitIn(_Edit):
    flow: str
    stage: str
    before: str | None = None
    """Insert before this task or block; null = the end of the sequence."""
    into: Into | None = None
    """Inside a block; null = the stage's own sequence."""
    id: str
    """Unique among the draft's task and step ids."""
    name: str
    """What the case shows while it waits, e.g. "Until the contract starts"."""
    until: str | None = None
    """A date field filled before the wait: the stage goes on on that date. Null with `after`."""
    after: str | None = None
    """How long to wait from reaching it, as an ISO duration (P7D, PT4H). Null with `until`."""
    event: str | None = None
    """An event's key (`add_event`): the stage waits until it arrives. Null with `until` or
    `after`."""
    timeout: str | None = None
    """With `event`: how long to wait for it (ISO duration, e.g. P14D); null = forever."""
    on_timeout: Literal["remind", "close_case"] | WaitTimeoutTo | None = None
    """With `timeout`: `remind` (a follow-up task for the stage's department, then wait again),
    `close_case`, or `{to: <task>}`; null without a timeout."""


class Delegable(_Edit):
    flow: str
    task: str
    delegable: bool
    """False: nobody may ask a colleague to help with this step."""


class NotDoneBy(_Edit):
    flow: str
    task: str
    steps: list[str]
    """The earlier tasks whose doers may not do this one, replacing any it names; empty = none."""


class DraftVisibility(_Edit):
    flow: str
    task: str
    visible_to: Literal["holder", "holder_and_supervisors", "step_group"]
    """`holder`: only whoever holds the step (the default); `holder_and_supervisors`: also those who
    may reassign it; `step_group`: also the people the step is offered to."""


class OnReturn(_Edit):
    flow: str
    task: str
    opens_with: Literal["previous_answers", "latest_values", "empty"]
    """`previous_answers`: what was last submitted on the step (the default); `latest_values`: what
    the case holds now for its fields; `empty`: nothing."""


class HoldsStage(_Edit):
    flow: str
    task: str
    """A task of one of the flow's own stages (a watch's step too), not of a for-each."""
    holds_stage: bool
    """True (the default): the stage ends once the task is done. False: the case goes on past it as
    it opens, and the stage ends without it."""
    at_stage_end: Literal["stay_open", "close", "move_to_case"] = "stay_open"
    """With `holds_stage` false, a task still open when its stage ends: `stay_open`, it may be done
    until the case ends, and closes with it; `close`, it closes with its stage; `move_to_case`, it
    stays open and the case completes only once it is done."""


class Statuses(_Edit):
    flow: str
    statuses: list[StatusDef]
    """The flow's business statuses, replacing any it has, the lowest rank first; empty = none."""
    status_from: Literal["last_change", "highest_rank", "per_department"] | None = None
    """What a case shows when several departments set one; null: as it is now (a new flow:
    highest_rank). highest_rank: the furthest down the
    list; a lower one set later doesn't replace it. last_change: the last one set (when a case may
    go back, e.g. to "Changes requested"). per_department: each department's last one, side by
    side."""


class StatusTarget(_Args):
    """What sets the status: a task (`task`), a task's outcome (`task` and `outcome`), an
    approval's result (`task` and `result`) or a stage's edge (`stage` and `at`)."""

    flow: str
    task: str | None = None
    outcome: str | None = None
    stage: str | None = None
    at: Literal["start", "end"] | None = None
    result: Literal["approved", "rejected", "sent_back"] | None = None


class SetsStatus(_Edit):
    target: StatusTarget
    key: str | None
    """A key of the flow's statuses; null clears what the target sets."""


class Notifications(_Edit):
    flow: str
    rules: list[NotifyRule] | None
    """Who hears about what; null = the defaults, empty = nobody."""


class NewTask(_Args):
    id: str
    """Unique in the draft: a letter, then letters, digits or `_`."""
    name: str
    performer: Performer
    form: str | None = None
    """Key of the form it fills; null = none."""
    show: list[str] = []
    """Fields filled by earlier steps, shown read-only; empty = none."""


class BroadcastIn(_Args):
    key: str
    """Unique in the flow: a letter, then letters, digits or `_`."""
    label: str
    """What the console and the client admin see, e.g. "Re-check FSSAI"."""
    stages: list[str]
    """Keys of the flow's own stages the step opens in."""
    step: NewTask
    """Done by a department level or a role; it shows only start-form fields."""


class BroadcastsIn(_Edit):
    flow: str
    broadcasts: list[BroadcastIn]
    """Every broadcast of the flow; empty removes them."""


class AfterStep(_Args):
    """A milestone (#409): one step of another stage of the flow; or that whole stage."""

    stage: str
    step: str | None = None
    """A task of that stage: this stage starts once it has gone its normal way on (approved).
    Null: the whole stage."""
    outcome: str | None = None
    """Only when this outcome of the step was chosen; null: any way on."""
    needs: TriggerNeeds = "success"
    """`success`: the step was done and approved, the whole stage completed. `ended`: also once the
    stage is over without it (skipped, rejected)."""
    if_reopened: IfReopened | None = None
    """When a repair reopens that step (or whole stage) after this stage started: `keep_going`
    (what a step's does when null) and tell whoever holds its steps; `pause`: they can't be
    submitted until it is done again; `restart`: cancel them and start again then, with the earlier
    answers."""


class AfterAny(_Args):
    """Several triggers of which some are enough: any one, or `at_least` so many."""

    any: list[str | AfterStep]
    """2 to 10 of them, each a stage key or a step as in `after`."""
    at_least: int = 1
    """How many must happen; 1: any one."""


class NewStage(_Edit):
    flow: str
    """Flow key, from get_overview."""
    key: str
    name: str
    department: str
    after: list[str | AfterStep | AfterAny] = []
    """What must happen first, all of it, as in `set_after`: a stage key, `{stage, step}` for one
    step of a stage, or `{any: [...], at_least}`; empty = it starts with the case."""
    if_not_met: IfNotMet | None = None
    """What happens when one of `after` is skipped or rejected (asked for when it can be): see
    `set_after`."""
    tasks: list[NewTask] = []
    """In order. Empty = none yet: a draft may hold it, Publish needs at least one step."""
    icon: Icon
    """Pick the icon that fits what this stage does, from the list (e.g. "scale" for a legal review,
    "hard-hat" for construction, "banknote" for a payment); "folder" or "flag" when nothing fits
    better. Never copy one from a template or another client."""


StartPerformer = LevelPerformer | RolePerformer
"""Who starts a case: a level only (an initiator or a field means nothing before it exists)."""


class FirstStage(_Args):
    key: str
    name: str
    department: str
    tasks: list[NewTask] = []
    """In order. Empty = none yet: a draft may hold it, Publish needs at least one step."""
    icon: Icon
    """Pick the icon that fits what this stage does, from the list (e.g. "search" for a first
    review, "handshake" for a deal); "folder" or "flag" when nothing fits better. Never copy one
    from a template or another client."""


class NewFlow(_Edit):
    key: str
    name: str
    case_label: str
    """What one case is called, in the client's words, e.g. "Site", "Work order", "Franchisee"."""
    case_label_plural: str
    """Its plural as the client says it, e.g. "Sites", "Branches", "Work orders"."""
    icon: Icon
    """Pick the icon that fits what this flow's cases are, from the list (e.g. "store" for a site,
    "wrench" for a work order, "user-check" for an onboarding); "folder" or "flag" when nothing fits
    better. Never copy one from a template or another client."""
    case_code: str
    """e.g. `VN-{seq:4}`; must contain `{seq:N}`."""
    start_performers: list[StartPerformer]
    start_form: str
    """Key of the form that starts a case; a new key makes one titled with `case_label` that asks
    for a Title, an existing one is used as it is."""
    first_stage: FirstStage | None = None
    """Null = no stage yet; add them with add_stage (Publish needs one, with a step)."""


class FlowChanges(_Edit):
    flow: str
    name: str
    case_label: str
    case_label_plural: str
    """As add_flow's."""
    icon: Icon
    """As add_flow's."""
    case_code: str
    business_code: str | None = None
    """A text, number or computed field whose value is the case's own code in the client's business
    ("CA code"): it shows beside the case code once filled, and events and links find the case by
    it. It needs a `set_unique` rule on that field alone that refuses clashes. Null keeps it, "" is
    none."""


class FlowStart(_Edit):
    flow: str
    performers: list[StartPerformer]
    form: str
    """As `start_form` of add_flow."""


class BriefSeatIn(_Args):
    department: str
    level: int
    region: str | None
    """Null unless the membership is regional."""


class BriefPersonIn(_Args):
    name: str
    """What the owner calls them, e.g. "Business admin"."""
    memberships: list[BriefSeatIn]
    """Their department levels, one per department."""
    roles: list[str]
    """Role keys they hold; [] for none."""


class BriefItemIn(_Args):
    id: str
    """Stable id: an item with the same id is replaced. A question of the session keeps the `id`
    next_steps gave it; your own takes any other, e.g. `approvals_capex`."""
    part: BriefPart
    ask: str
    """The question, as you asked it."""
    state: Literal["open", "answered", "default", "not_needed", "later"]
    """`open` until the owner agreed: to what you read back (`answered`), to your default
    (`default`) or that it doesn't apply (`not_needed`). An open item stops Publish. `later`:
    wanted, but in a later release, or not something a draft can hold yet; it stops nothing."""
    answer: str | None = None
    """The owner's words, or the default they accepted. With `open`: what they said so far and
    nobody agreed to yet, half an answer too; null when nothing was said."""
    refs: list[str] = []
    """Paths in the draft the answer became, e.g. `flows[0].stages[2]`; [] for none yet."""
    people: list[BriefPersonIn] | None
    """Null unless the owner's answer says one person holds several department levels or roles at
    once ("one person heads Legal and Design"): that person, named, with each membership and role.
    The rehearsal cast and preview add them. Never guess one the owner didn't state."""


class BriefItems(_Edit):
    items: list[BriefItemIn]
    """Items to add or replace, by id; items not named stay as they are."""


class ReadBack(_Args):
    items: Annotated[list[str], Field(min_length=1, max_length=100)]
    """The ids of the brief's items you read back."""


class FlowRef(_Edit):
    flow: str


class AfterStage(_Args):
    """A whole stage a stage waits for, with what it needs of it."""

    stage: str
    needs: TriggerNeeds = "success"
    """`success`: the stage completed. `ended`: also once it was skipped or ended by a reject."""


class AfterAnyStage(_Args):
    """Several stages of which some are enough: any one, or `at_least` so many."""

    any: list[str | AfterStage]
    at_least: int = 1


class SubflowStage(_Args):
    key: str
    name: str
    department: str
    after: list[str | AfterStage | AfterAnyStage] = []
    """Stages of this sub-flow that must finish first, a key or `{stage, needs}` (keep the `needs`
    of one you send back), or `{any, at_least}` as in `set_after`; empty = it starts with the
    flow."""
    if_not_met: IfNotMet | None = None
    """What happens when a stage in `after` ends rejected or is skipped (asked for when it can be):
    see `set_after`."""
    tasks: list[NewTask] = []
    """In order. Empty = none yet: a draft may hold it, Publish needs at least one step."""


class NewSubflow(_Edit):
    key: str
    name: str
    stages: list[SubflowStage]
    """At least one. `after` names stages of this sub-flow only."""


class SubflowChanges(_Edit):
    key: str
    name: str | None = None
    """Null keeps the name."""
    stages: list[SubflowStage] | None = None
    """Null keeps the stages; a list replaces them all (how a step is added to a sub-flow)."""


class SubflowRef(_Edit):
    key: str


class SubflowUseRef(_Edit):
    flow: str
    """Flow key, from get_overview."""
    key: str
    """The use's key in the flow, from get_overview."""


class SubflowUseIn(_Edit):
    flow: str
    """Flow key, from get_overview."""
    subflow: str
    """Sub-flow key, from get_overview."""
    key: str
    """What the flow's other stages put in `after` to run after the sub-flow."""
    after: list[str | AfterStage | AfterAnyStage] = []
    """Stages of the flow that must finish before the sub-flow starts, a key, `{stage, needs}`, or
    `{any, at_least}` as in `set_after`; empty = none."""
    if_not_met: IfNotMet | None = None
    """What happens when a stage in `after` ends rejected or is skipped (asked for when it can be):
    see `set_after`."""


class StageAfter(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    step: str | None = None
    """A task of that stage: `after` is then what this step alone waits for, besides the steps in
    front of it, so steps that start apart go in lanes of their own (`add_parallel`). It may wait
    for steps of its own stage too. Null: the whole stage."""
    after: list[str | AfterStep | AfterAny]
    """What must happen first, all of it (several = they run in parallel); empty = none.
    `{any: [...], at_least: 2}` takes some of several, e.g. two of four quotes; mixed with others,
    `["legal", {any: ["design", "finance"]}]` is Legal and one of those two. It starts once, and
    what it didn't need goes on. A stage
    key: that stage completed. A step: only that step of the stage, e.g. Fit-out once Legal's
    LOI is signed, while the rest of Legal goes on. The stage can read what the steps up to and
    including that one filled; a field a later step fills only with `set_show`'s
    `show_unfilled`."""
    if_not_met: IfNotMet | None = None
    """What happens when one of them can't be any more (the step skipped or rejected, the stage
    skipped or ended by a reject): `skip` this stage (or `step`), `start` it anyway, `wait` until
    someone starts it (Needs attention), or `{reason, sets_status}`: reject the case, with why and
    a business status. Asked for when that can happen: the client decides it, so ask. The stage's
    `run_if` not holding counts too ("only if Legal's score is above 50, else reject"). Null keeps
    what it has."""


class TaskIn(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    task: NewTask
    before: str | None = None
    """Insert before this task of the stage; null = at its end."""
    after: list[str | AfterStep | AfterAny] | None = None
    """Steps or whole stages it waits for once the case gets to it, as `set_after` with `step`.
    Null: only the step in front of it."""
    if_not_met: IfNotMet | None = None
    """What happens when one of `after` can't be any more, as in `set_after`."""


class StepIn(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    step: dict[str, Any]
    """The step: a start-case step is {id, name, start_case: {flow, map, wait, limit}}, `map` being
    the child's start-form field <- a field of this case filled before the step, `limit` the most
    cases of that flow in one chain (needed where flows open each other); a connector's is
    {id, name, integration: {connector, connection, inputs, outputs, on_error}}, as
    list_connectors describes; the draft's validation checks it."""
    before: str | None = None
    """Insert before this task of the stage; null = at its end."""


class TaskChanges(_Edit):
    task_id: str
    name: str
    performer: Performer
    form: str | None
    """Null = no form."""
    show: list[str]
    """Empty = none."""


class Into(_Args):
    """A sequence inside a block (#215): one lane of a parallel block, one branch of a decision,
    or its otherwise; a for-each's steps (issue 218: lane and branch null)."""

    block: str
    """The block's key, from get_overview."""
    lane: int | None = None
    """A parallel block's lane, from 0; else null."""
    branch: int | None = None
    """A decision's branch, from 0; null with `otherwise` false for a parallel block."""
    otherwise: bool = False
    """True: the decision's otherwise."""


class TaskMove(_Edit):
    task_id: str
    flow: str
    """Flow key, from get_overview."""
    stage: str
    before: str | None = None
    """Put it before this task or block (in the same sequence); null = at the end."""
    into: Into | None = None
    """Inside a block (#215); null = the stage's own sequence (or `before`'s)."""


class BranchIn(_Args):
    label: str
    when: dict[str, Any]
    """The rule, as a task's skip_if: e.g. `{"field": "spend", "op": "gt", "value": 1000000}`,
    `{"outcome": {"task": "review", "is": "approve"}}`, `{"all": [...]}`; a line_items field by its
    total or rows, `{"sum": "capex", "op": "gt", "value": 5000000}`, `{"count": "quotes", ...}`;
    who did a step, `{"person": {"did": "review"}, "is": {"department": "legal", "level": 3}}`. It
    reads only fields filled earlier."""
    steps: list[NewTask]
    """The branch's new tasks, in order: at least one."""


class DecisionIn(_Edit):
    flow: str
    stage: str
    before: str | None = None
    """Insert before this task or block; null = the stage's end."""
    key: str
    """Unique among the stage's tasks and blocks: a letter, then letters, digits or `_`."""
    name: str
    mode: Literal["first", "all"]
    """first: the first branch that holds, else otherwise. all: every branch that holds, at
    once, else otherwise."""
    branches: list[BranchIn]
    otherwise: list[NewTask] = []
    """New tasks when no branch holds; empty = go on with the next step."""


class BranchChanges(_Args):
    label: str
    when: dict[str, Any]
    steps: list[NewTask] | None = None
    """Null keeps the branch at this position as it is (its steps stay); a list makes a new
    branch with these new tasks (only past the existing ones)."""


class DecisionChanges(_Edit):
    flow: str
    stage: str
    key: str
    name: str
    mode: Literal["first", "all"]
    branches: list[BranchChanges]
    """Every branch, in order. A branch left out is removed with its tasks: only if confirmed."""
    confirmed: bool = False
    """True once the owner agreed to remove the tasks of the branches left out."""


class ParallelIn(_Edit):
    flow: str
    stage: str
    before: str | None = None
    """Insert before this task or block; null = the stage's end."""
    key: str
    lanes: list[list[NewTask]]
    """At least two lanes, each its new tasks in order."""


class ForEachIn(_Edit):
    flow: str
    stage: str
    before: str | None = None
    """Insert before this task or block; null = the stage's end."""
    key: str
    """Unique among the stage's tasks and blocks: a letter, then letters, digits or `_`."""
    field: str
    """A multi_select, checklist or line_items field filled before the block: its steps run once
    per picked option, ticked item or row."""
    steps: list[NewTask]
    """New tasks each item goes through, in order: at least one."""
    order: Literal["parallel", "sequential"]
    """`parallel`: every item at once. `sequential`: one item at a time, in the list's order,
    the next once the one before is done."""
    until: dict[str, Any] | None = None
    """Stop early (sequential only): a rule as a task's skip_if, checked once each item is done,
    reading at least one field or outcome the block's tasks fill or decide, e.g. `{"field":
    "site_ok", "op": "is_true"}`; once it holds no further item starts and the stage goes on.
    Null: every item runs."""


class LaneIn(_Edit):
    flow: str
    stage: str
    block: str
    steps: list[NewTask]


class LaneRef(_Edit):
    flow: str
    stage: str
    block: str
    lane: int
    confirmed: bool = False
    """True once the owner agreed to remove the lane's tasks; an empty lane needs none."""


class StepBlockRef(_Edit):
    flow: str
    stage: str
    block: str
    keep_steps: bool
    """True: the block goes and its tasks stay in its place, in order (lanes one after the
    other, branches then otherwise); false: its tasks go too."""
    confirmed: bool = False
    """True once the owner agreed."""


class ReasonIn(_Args):
    id: str
    """Short id, e.g. `title`; stored with each rejection."""
    label: str


class OutcomeIn(_Args):
    model_config = ConfigDict(json_schema_extra=sandbox._all_required)

    id: str
    label: str
    to: str | None = None
    """A task of the same stage, `@reject` (rejects the case: "Failed", "Reject"), `@close` (ends
    it as closed, a neutral stop: "Drop", "Archive") or `@end`; null = the next step."""
    comment_required: bool
    """`@reject` asks for a comment always."""
    reject_reasons: list[ReasonIn] = []
    """With `@reject`: reasons to pick one of; [] = just the comment."""


class Outcomes(_Edit):
    task_id: str
    outcomes: list[OutcomeIn]
    """The task's decision buttons, replacing any it has; empty = a plain submit."""


class SkipIf(_Edit):
    task_id: str
    condition: dict[str, Any] | None
    """The rule, as in a decision's branch `when`; null removes it."""


class RouteIn(_Args):
    model_config = ConfigDict(json_schema_extra=sandbox._all_required)

    when: dict[str, Any]
    """The rule, as a task's skip_if; it may also read the fields of the task's own form."""
    to: str
    """A task of the same stage, or an ending as a button's: `@reject` (rejects the case), `@close`
    (ends it as closed) or `@end` (ends the stage)."""
    label: str
    """With `@reject` it is the reason the case's people read: "Score below 30"."""
    outcome: str | None = None
    """On a task with decision buttons, the id of the button this route follows: it is tried only
    once that button is chosen. Null on a task without buttons."""
    sets_status: str | None = None
    """With `@reject` or `@close`: a key of the flow's statuses the case then shows, or null."""


class Routes(_Edit):
    task_id: str
    routes: list[RouteIn]
    """Every route, in order, replacing any it has: the first whose rule holds wins, else the
    next step (or where the chosen button leads). Empty removes them."""


class ConditionTry(_Args):
    condition: dict[str, Any]
    """The rule, as a task's skip_if."""
    values: dict[str, Any]
    """Sample values by field key, as forms hold them (a line_items field: `[{"label", "amount"}]`);
    for the other leaves `initiator_groups` (`["bd__L2"]`), `<task>_outcome`, `<stage>_result` and
    `<rule>__<output>`. The person in a user field: their place, `{"department", "level"}`, maybe
    with a `region` and a `role`; whoever did a step, the same under `<task>`. One left out is not
    filled yet, or not done."""


class DeptLevel(_Args):
    department: str
    level: int


class ChainStep(_Args):
    model_config = ConfigDict(json_schema_extra=sandbox._all_required)

    department: str | None = None
    level: int | None = None
    """Usually a department's level; both null when `approver` says who."""
    or_above: bool = True
    """With a level: usually true, so a senior level can approve when that level can't (never for
    work they submitted; a level with a later step of its own in this chain waits for that one).
    False: exactly that level. Ignored with `approver`."""
    approver: dict[str, Any] | None = None
    """Someone the case itself names: `{"relative": "initiator", "up": 1}` (that many levels above
    whoever started it), `{"manager_of": "initiator", "up": 1, "fallback": {"department", "level"}}`
    (their reporting manager, or a `user` field's person's), `{"from_field": <user field>}`,
    `{"rule": <rule table>, "output": <its group output>}` (its rule step runs before),
    `{"department", "level", "region_from": <region field>}` or `{"role": <org role key>}`
    (whoever holds the role, e.g. Business admin above an amount). Null = department and
    level."""
    when: dict[str, Any] | None = None
    """The step is asked only when this rule holds, over fields the task or an earlier step fills,
    e.g. `{"field": "amount", "op": "gt", "value": 1000000}`; null = always."""
    mode: Literal["one", "all", "at_least"]
    """one: one person of the level decides (usually). all: `of` people of the level each
    decide, all must approve. at_least: `k` approvals of `of` people are enough. A reject or a
    send-back by any one of them ends the step."""
    of: int
    """all and at_least: how many people decide, 2-20; 1 for one."""
    k: int
    """at_least: how many approvals are enough, at most `of`; else the same as `of`."""
    name: str | None = None
    """What the step is called in the approver's inbox, e.g. "Publish the licence"; null keeps what
    this step has ("<task>: Legal L2 approval" when it has none), "" takes its own name away."""
    form: str | None = None
    """The key of a form the approver fills in with Approve, not with a reject or a send-back
    (issue 505), e.g. the date the board approved it: make it first with `arrange_form`, with
    fields the approved task doesn't ask for. Mode one only. Null keeps what this step has, ""
    takes the form away."""
    needed_by: list[str] | None = None
    """Later stages of the same flow that can't start without this approval (issue 844), by key,
    e.g. ["fitout"]. It matters for sites that are already past the step when a release adds the
    approval: they move, the approver is asked for what they missed, and they wait only before
    these stages and at their very end. [] = only at the end. Null keeps what this step has."""

    @model_validator(mode="after")
    def _one_approver(self) -> "ChainStep":
        if (self.approver is None) != (self.department is not None and self.level is not None):
            raise ValueError("give department and level, or approver with both null")
        if self.approver is not None:
            TypeAdapter(Approver).validate_python(self.approver)
        return self


class ApprovalChain(_Edit):
    task_id: str
    chain: list[ChainStep]
    """Approvers in order, each one step after the task; empty removes the task's approval."""
    send_back_to: list[str]
    """Tasks of the same stage an approver can send it back to: [] = the task itself, one = that
    task, several = the approver picks one (#52)."""
    allow_reject: bool
    """Usually true."""
    reject_reasons: list[ReasonIn]
    """Reasons an approver picks one of when rejecting (with a comment); [] = just the comment.
    Needs allow_reject."""
    on_reject: str
    """What a reject does: `reject_case` (usually; ends the whole case as Rejected, with the
    reason), `close_case` (ends it as Closed, a neutral stop), `end_stage` (ends only
    this stage, as rejected: later stages decide with their run_if, so a vendor rejected at KYC
    doesn't stop the site work) or a task id of the same stage (sends it back there to rework).
    Needs allow_reject unless `reject_case` or `close_case`."""
    if_all_barred: dict[str, Any] | Literal["allow_with_reason", "wait"] | None = None
    """Nobody approves work they submitted, nor two steps of one chain. When that leaves nobody
    (the level's only person did the work): `{"department", "level"}` or `{"role": <org role key>}`
    gets the step too, `allow_with_reason` lets whoever did the work approve with a written reason.
    `wait`, as a task without one: it waits until a client admin gives it to someone. Null keeps
    what the task has."""
    if_reopened: Literal["re_approve", "keep"] | None = None
    """When a repair reopens the task after it was approved: `re_approve` (the default) asks the
    approvers again, `keep` lets the approval stand. Null keeps what the task has."""


class SlaIn(_Edit):
    task_id: str
    on: Literal["task", "approval"]
    """`task`: the performer's step. `approval`: the approval steps of the task's chain."""
    approval_step: int | None = None
    """With `approval`: only this step of the chain, 1 being the first, gets a deadline of its own;
    null: every step without its own. Its own starts as a copy of the chain's, with your parts
    changed, and no longer follows it; `sla` null gives it the chain's again. For no deadline at
    all give each part as null."""
    sla: dict[str, Any] | None
    """Any of `{due, remind, escalate, on_breach, count}` (zm_schema's Sla; the draft's validation
    checks it): a key left out stays as it is, a key given as null goes, a list replaces the old
    one; null for the whole removes the SLA. `due`: a duration like "P2D" (from when the task
    opens) or `{field}` of a date field; the rest moves with the date. Each other thing happens
    `after` or `before` its `from`: `due` (default) or `created` (when the task opened; `after`
    only). So one day late is `{after: "P1D"}` and as it falls due `{after: "PT0S"}`: never add
    the due's own days. `remind`: durations before due, or `{after | before, from}`. `escalate`:
    `[{after | before, from, to, action}]`, `to` being "next_level", "initiator",
    "holders_manager", `{department, level}`, `{role}` or `{from_field}`, `action` `add`
    (default), `reassign` or `notify`, which only tells them (`to` may be "performer" too;
    `channel`: `in_app` (default) or `email`). A step at its department's highest level has no
    next level: "next_level" then needs `top_level_to`, who it goes to from there: `{role}`,
    `{department, level}` or "holders_manager" (`add` or `notify` only). Ask the owner who.
    Several run in order, each at its own time, all
    before `on_breach`: the one thing that ends the step, `{after | before, from, do, reason,
    sets_status}`. Its `do`: `reject_case`, `close_case` or `end_stage`; on a task also
    `send_back` (with `to`, an earlier step of the stage) or `outcome` (with `outcome`, the id
    of a button to press); on an approval also `approve`, `reject` or `send_back`. `reason`
    shows in the case's history, `sets_status` is a key of the flow's statuses. `count`:
    `calendar` (default, every hour) or `working` (days on the client's working days,
    set_calendar; no weeks). It is for the due date and everything else; a reminder (written as an
    object), an escalation or `on_breach` that counts the other days gets a `count` of its own:
    30 calendar days with a reminder 5 working days before is `{due: "P30D", remind: [{before:
    "P5D", count: "working"}]}`."""


class DocumentSlot(_Edit):
    task_id: str
    """The task whose form gets the slot; one with no form gets a form of its own."""
    key: str
    """New field key: lowercase letters, digits and `_`, 2 to 41 characters."""
    label: str
    accept: list[str]
    """File extensions, e.g. `["pdf", "jpg"]`."""
    max_mb: int
    """1 to 100; usually 25."""
    required: bool
    keep_versions: bool
    section: str | None = None
    """Key of the form's section that gets the slot's row; null = its `Documents` section (one
    with no audience; made when the form has none)."""
    required_if: dict[str, Any] | None = None
    """Required when this rule holds over fields of the form, e.g. `{"field":
    "msme_registered", "op": "is_true"}`; null = as `required` says."""
    min_files: int | None = None
    """At least this many files, e.g. 2 site photos; null = none. Either count makes the slot
    take several files (unless max_files is 1)."""
    max_files: int | None = None
    """At most this many files; null = no limit."""


class OptionIn(_Args):
    id: str
    label: str


class NewField(_Edit):
    key: str
    """Lowercase letters, digits and `_`, 2 to 41 characters; it never changes. Not a name the
    engine uses (`stage`, `empty`, `<stage>_result`, `<step>_outcome`, …): a refusal gives one."""
    type: FieldType
    """From list_field_types; a document field comes from add_document_slot."""
    label: str
    required: bool
    options: list[OptionIn] = []
    """For select, multi_select and checklist; empty for the other types."""
    template_rows: list[str] = []
    """line_items: the labels a new list starts with; empty for any other type."""
    seed_from: str = ""
    """line_items: an earlier line_items field whose rows a new list starts with; "" = none."""
    default_from: dict[str, Any] | None = None
    """Starts from another field's latest value (issue 475): `{"field": <a field of the same type
    an earlier step fills>, "edit": "editable" | "locked"}`; editable, a change is told as a
    change. locked is refused for a user field, one with `options_from` and one with `validate`.
    null = opens empty. line_items take `seed_from`."""
    formula: str = ""
    """computed: arithmetic over number, currency, percent and computed fields, and
    `sum(<line_items field>)`, of this form or filled by an earlier step, e.g. `sum(capex) * (1 +
    gst / 100)`; "" for any other type."""
    help: str = ""
    """Guidance shown under the field's input, and an `info` field's text (its only content):
    paragraphs, `**bold**`, `[links](https://...)`, `- ` bullets; "" = none."""
    unit: str = ""
    """number, computed: what a measured value is in, from list_field_types' `units` (`sq_ft`,
    `months`…), shown after the value ("1,200 sq ft"); never put a unit in the label. "" = none
    (and for any other type)."""
    on_conflict: Literal["refuse", "last_wins"] = "refuse"
    """When someone else saved another value while the step was open: `refuse` shows both and asks
    before replacing theirs; `last_wins` replaces it unasked (a remark, a running count)."""
    validate_: dict[str, Any] | None = Field(default=None, alias="validate")
    """Checks on the value, null = none: `min`, `max` (number, currency, percent), `min_length`,
    `max_length`, `pattern` with its `message` (text, e.g. `{"pattern":
    "[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]", "message": "Enter a 15-character GSTIN"}`),
    `min_date`, `max_date` (date: `"today"` or an offset like `"-P7D"`). `min`, `max` and the dates
    also take `{"field": <field>}`, the value of another number (a computed one too) or date field
    of the form, or of a step before it when every way there fills it. `must_be`: the only answers
    accepted, on a field that is required (yes_no `["yes"]`, select: option ids, checklist
    `["yes"]`: every item ticked, multi_select: the options that must be ticked), with its own
    `message`; it holds for every decision button, Reject too. line_items: `min_rows` (an optional
    table may still be left empty: make it `required` too when there must be some), and `columns`
    with checks on each row, e.g. `{"columns": {"amount": {"min": 0}, "label": {"min_length":
    1}}}`."""
    visible_if: dict[str, Any] | None = None
    """Shown only when this rule holds over fields of the same form, as a task's skip_if, e.g.
    `{"field": "msme_registered", "op": "is_true"}`; hidden, it is never required and its value
    is cleared. Null = always shown."""
    required_if: dict[str, Any] | None = None
    """Required when this rule holds over fields of the same form; null = as `required` says."""
    lookup: dict[str, Any] | None = None
    """lookup (S3-56): `{"source": {"list": <list>} | {"flow": <flow>, "status": ["open",
    "completed", "rejected", "closed", "withdrawn"], "where": <rule over its fields> | null},
    "show": [<columns or fields, "code" for the case code; the first is the label>], "fills":
    [{"from": <column or field>, "to": <field on the same form>}], "allow_self": false}`; null for
    any other type. The client admin keeps the list's rows; you never read or edit them."""
    options_from: dict[str, Any] | None = None
    """select, multi_select (S3-56): `{"list": <list>, "label": <its column>}` instead of
    `options`, so the options change with the list, with no publish; null = none."""
    pick_from: list[dict[str, Any]] | None
    """user (issue 508): who may be picked, anyone who fits one of the entries:
    `{"department", "level", "or_above"}` (that level and the ones above it; `"or_above": false`:
    exactly that level), `{"role"}` (whoever holds the role), or `{"region_from": <region field>}`
    (people in the same region as the case, in any department; needs set_regions). A department
    entry takes `region_from` too: only its people in the case's region. The region field is
    filled on the same form or before it; while it is empty nobody in that entry can be picked.
    Null = no limit of its own: the department of the step the field
    assigns, else anyone active."""


class ListColumnIn(_Args):
    key: str
    label: str
    type: Literal["text", "number", "currency", "date", "select", "yes_no", "user"]


class NewList(_Edit):
    key: str
    """Short id, e.g. `cost_centres`; it never changes."""
    label: str
    """What the client admin's Lists page calls it, e.g. "Cost centres"."""
    columns: list[ListColumnIn]
    """Its columns, the first usually the name a picker shows, e.g. `[{"key": "name", "label":
    "Name", "type": "text"}, {"key": "owner", "label": "Budget owner", "type": "user"}]`."""


class FieldChanges(_Edit):
    key: str
    """The field to change; its key itself never changes."""
    label: str
    options: list[OptionIn]
    """Empty = none."""
    required: bool
    template_rows: list[str]
    """line_items: the labels a new list starts with; empty for any other type."""
    seed_from: str
    """line_items: an earlier line_items field whose rows a new list starts with; "" = none
    (sending "" removes it)."""
    default_from: dict[str, Any] | None
    """Starts from another field's latest value (issue 475): `{"field": <a field of the same type
    an earlier step fills>, "edit": "editable" | "locked"}`; null = opens empty."""
    formula: str
    """computed: arithmetic over number, currency, percent and computed fields, and
    `sum(<line_items field>)`, of this form or filled by an earlier step; "" = none (sending ""
    removes it)."""
    help: str
    """Guidance shown under the field's input, and an `info` field's text (its only content):
    paragraphs, `**bold**`, `[links](https://...)`, `- ` bullets; "" = none (sending ""
    removes it)."""
    unit: str
    """number, computed: what a measured value is in, from list_field_types' `units` (`sq_ft`,
    `months`…), shown after the value ("1,200 sq ft"); never put a unit in the label. "" = none
    (sending "" removes it)."""
    on_conflict: Literal["refuse", "last_wins"]
    """When someone else saved another value while the step was open: `refuse` (as unset) shows
    both and asks before replacing theirs; `last_wins` replaces it unasked."""
    validate_: dict[str, Any] | None = Field(alias="validate")
    """Checks on the value, null = none: `min`, `max` (number, currency, percent), `min_length`,
    `max_length`, `pattern` with its `message` (text, e.g. `{"pattern":
    "[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]", "message": "Enter a 15-character GSTIN"}`),
    `min_date`, `max_date` (date: `"today"` or an offset like `"-P7D"`). `min`, `max` and the dates
    also take `{"field": <field>}`, the value of another number (a computed one too) or date field
    of the form, or of a step before it when every way there fills it. `must_be`: the only answers
    accepted, on a field that is required (yes_no `["yes"]`, select: option ids, checklist
    `["yes"]`: every item ticked, multi_select: the options that must be ticked), with its own
    `message`; it holds for every decision button, Reject too. line_items: `min_rows` (an optional
    table may still be left empty: make it `required` too when there must be some), and `columns`
    with checks on each row, e.g. `{"columns": {"amount": {"min": 0}, "label": {"min_length":
    1}}}`."""
    visible_if: dict[str, Any] | None
    """Shown only when this rule holds over fields of the same form, as a task's skip_if, e.g.
    `{"field": "msme_registered", "op": "is_true"}`; hidden, it is never required and its value
    is cleared. Null = always shown."""
    required_if: dict[str, Any] | None
    """Required when this rule holds over fields of the same form; null = as `required` says."""
    lookup: dict[str, Any] | None
    """lookup (S3-56): `{"source": {"list": <list>} | {"flow": <flow>, "status": ["open",
    "completed", "rejected", "closed", "withdrawn"], "where": <rule over its fields> | null},
    "show": [<columns or fields, "code" for the case code; the first is the label>], "fills":
    [{"from": <column or field>, "to": <field on the same form>}], "allow_self": false}`; null for
    any other type. The client admin keeps the list's rows; you never read or edit them."""
    options_from: dict[str, Any] | None
    """select, multi_select (S3-56): `{"list": <list>, "label": <its column>}` instead of
    `options`, so the options change with the list, with no publish; null = none."""
    pick_from: Annotated[
        list[dict[str, Any]] | None,
        # an older draft holds one entry on its own, and get_form gives it as it is
        BeforeValidator(lambda v: [v] if isinstance(v, dict) else v),
    ]
    """user (issue 508): who may be picked, anyone who fits one of the entries:
    `{"department", "level", "or_above"}` (that level and the ones above it; `"or_above": false`:
    exactly that level), `{"role"}` (whoever holds the role), or `{"region_from": <region field>}`
    (people in the same region as the case, in any department; needs set_regions). A department
    entry takes `region_from` too: only its people in the case's region. The region field is
    filled on the same form or before it; while it is empty nobody in that entry can be picked.
    Null = no limit of its own (it clears one the field has)."""


class FieldRef(_Edit):
    key: str


class CellIn(_Args):
    field: str
    span: int
    """Columns out of 12; 12 = the whole row."""


class SectionIn(_Args):
    key: str
    title: str
    rows: list[list[CellIn]]
    """Rows of cells; a row's spans add up to 12 at most."""
    hidden_below_level: DeptLevel | None
    """Hide the section from levels below this one; null = shown to all."""
    visible_to: list[str] | None
    """Who sees the section: `"<dept>"`, `"<dept>:<n>"` (level n or above) or `"*"`; null = all
    (sending null removes a rule the section had). Its fields drop out of the form and the case's
    values for anyone else. Never empty."""


class FormLayout(_Edit):
    form: str
    """Form key; a new key makes a new form (point a task at it with update_task)."""
    sections: list[SectionIn]


class BlockName(_Args):
    block: str
    """From list_blocks."""


class PageRef(_Args):
    page: str
    """Page key, from get_overview."""


class TabIn(_Args):
    region: str
    """A region of the `case` layout (list_layouts), not `header`."""
    label: str | None
    """Its name, at most 30 characters; null = the region's own ("Tasks")."""


class PageIn(_Edit):
    key: str
    """A letter, then letters, digits or `_`; an existing page's key changes that page."""
    layout: str
    """From list_layouts."""
    department: str | None
    """The department the page is for; null = none."""
    flow: str | None
    """Flow key, from get_overview; a `case` page needs one. Null = none."""
    visible_to: list[str] | None
    """Who may open the page, as a nav item's `visible_to`; null = whoever its menu items show
    to, and sending null removes a rule the page had: send its current one (get_page) to keep
    it. Never empty. Not on a `case` page (cases follow scope)."""
    tabs: list[TabIn] | None
    """A `case` page's tabs in order; the first opens. One left out comes after these, under its
    own name. Null = the layout's order and names, and sending null removes what the page had:
    send its current ones (get_page) to keep them. Null on any other layout."""


class NewBlock(_Edit):
    page: str
    region: str
    """A region of the page's layout that takes the block (list_layouts)."""
    block: str
    """From list_blocks."""
    props: dict[str, Any] = {}
    """As get_block_manifest describes them; {} = the block's defaults."""
    index: int | None = None
    """Its place in the region, 0 first; null = at the end."""


class BlockAt(_Edit):
    page: str
    region: str
    index: int
    """The block's place in the region, 0 first, as get_page lists them."""


class BlockProps(BlockAt):
    props: dict[str, Any]
    """Every prop, as get_block_manifest describes them; replaces the old ones."""


class NavItem(_Args):
    page: str
    """Page key, from get_overview."""
    label: str
    icon: Icon
    """Pick the icon that fits what this page shows, from the list (e.g. "layout-dashboard" for a
    home page, the flow's icon for its list, "inbox" for tasks); "folder" or "flag" when nothing
    fits better. Never copy one from a template or another client."""
    visible_to: list[str]
    """Who sees the item: `"<dept>"` (any level), `"<dept>:<n>"` (level n or above), or `["*"]`
    for everyone."""


class Nav(_Edit):
    items: list[NavItem]
    """The whole menu, in order."""


class StageChanges(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    name: str | None = None
    """Null keeps the name."""
    department: str | None = None
    """The department that owns the stage; null keeps it. Every task keeps its performer."""
    sla_days: int | None = None
    """Days a case may spend in the stage before it shows as overdue; 0 removes the target, null
    keeps it. Leave room for the deadlines of its steps: `validate_draft` warns when the longest way
    through them takes longer. It counts a step repeated one item at a time once per option of its
    list, but only once when the list has no fixed options: allow for the items yourself."""
    sla_count: Literal["calendar", "working"] | None = None
    """What `sla_days` counts, as `count` of a step's SLA: `calendar` (default, every day) or
    `working` (the client's working days, `set_calendar`); null keeps it."""
    short: str | None = None
    """A short name (at most 12 characters, e.g. "LOI") the case cards' stage strip shows;
    null keeps it, "" removes it."""
    icon: Icon | Literal[""] | None = None
    """The stage's icon from the list, picked for what it does (e.g. "scale", "rocket"); null
    keeps it, "" removes it."""
    run_if: dict[str, Any] | None = None
    """The stage runs only when this rule holds, else it is skipped and the stages after it go
    on (or it waits or the case is rejected, as its `if_not_met` in `set_after` says): a rule as a
    task's skip_if, also on what the step it waits for filled or decided, or a result of a stage
    it runs after, e.g. `{"stage": "compliance_kyc", "is": "completed"}` (`is`: completed,
    rejected or skipped). `{}` removes it; null keeps it."""
    after: list[str | AfterStep | AfterAny] | None = None
    """What must happen first, as in `set_after`; [] = it starts with the case; null keeps it."""
    if_not_met: IfNotMet | None = None
    """What happens when one of `after` can't be any more, as in `set_after`; null keeps it."""


class NewWatch(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str | None
    """The stage whose watch it is (needed to add a step or to end things); null: the whole
    flow's (it runs in each stage whose forms fill a field it reads, and only notifies)."""
    key: str
    """Unique in the draft: a letter, then letters, digits or `_`."""
    when: dict[str, Any]
    """The rule, over fields only, as a task's skip_if, e.g. `{"field": "bud_total", "op":
    "gt", "value": 5000000}`. It fires when a submit or a correction leaves it holding."""
    add_step: NewTask | None = None
    """The step it opens at once, beside the stage's own steps (the stage waits for it too); null
    when it does something else."""
    notify: list[dict[str, Any]] | None = None
    """Whom it tells, `[{"to": ..., "channel": "email" | "in_app"}]`, `to` as in a flow's notify
    rules (not `performer`); null when it does something else."""
    ends: Literal["case", "stage"] | None = None
    """Exit criterion (#392): `case` closes the case as a reject with close_case does (cleanup
    of finished stages included); `stage` ends the stage with the result `rejected` (later
    stages decide with run_if). The stage's other open steps are cancelled. A stage's watch
    only, once per case; null when it does something else."""
    repeat: bool = False
    """False: once per case. True: each time a write leaves the rule holding (one field only)."""


class WatchChanges(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str | None
    """The stage whose watch it is; null: the flow's own."""
    key: str
    when: dict[str, Any] | None = None
    """Null keeps the rule."""
    add_step: NewTask | None = None
    """Replaces what it does with this step; null keeps it."""
    notify: list[dict[str, Any]] | None = None
    """Replaces what it does with these notices; null keeps it."""
    ends: Literal["case", "stage"] | None = None
    """Replaces what it does: close the case or end the stage (#392); null keeps it."""
    repeat: bool | None = None
    """Null keeps it."""


class WatchRef(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str | None
    """The stage whose watch it is; null: the flow's own."""
    key: str


class CleanupStep(NewTask):
    undoes: str | None = None
    """The id of the stage's step it undoes ("pay_deposit" for its refund): it then opens if that
    step was done, even when the stage was still running at the close, and not when it was skipped.
    Name it whenever one step did the work (usually). Null: it opens if the stage had finished."""


class CleanupIn(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    """A stage of the flow itself (a sub-flow's stages can't have cleanup)."""
    steps: list[CleanupStep]
    """The steps that undo the stage's work (refund a deposit, cancel a PO) if the case closes
    or is withdrawn, in order: all of them, since one left out goes. One it already has (the same
    id) keeps what the task tools set on it. Empty removes them."""


class StageRef(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str


class DepartmentRef(_Edit):
    key: str
    """Department key, from get_overview."""


class ShowIn(_Edit):
    task_id: str
    show: list[str]
    """Fields shown read-only on the task, each filled before it opens; empty = none."""
    show_unfilled: list[str] = []
    """Those of `show` that a step still open elsewhere may fill later: each reads "Not filled yet"
    until then. Only when the owner wants to see it before it is there."""
    documents_from: str | None = None
    """A multi_select filled before the task whose options are the keys of document fields on its
    form: the task then asks for the documents it names, each required, and hides the others. A
    rule table with `hit: collect` fills one ("which licences does this site need"). Null keeps
    what it has; "" asks for every document again."""


class PerformerIn(_Edit):
    task_id: str
    performer: Performer | FieldOrFallback


class NavItemAt(_Edit):
    page: str
    """Page key, from get_overview."""
    label: str
    icon: Icon
    """Pick the icon that fits what this page shows, from the list (e.g. "layout-dashboard" for a
    home page, the flow's icon for its list, "inbox" for tasks); "folder" or "flag" when nothing
    fits better. Never copy one from a template or another client."""
    visible_to: list[str] | None
    """As a menu item's `visible_to`; null = everyone."""
    index: int | None = None
    """Its place in the menu, 0 first; null = at the end."""


class NavRef(_Edit):
    page: str
    """Page key: its menu items are removed."""


class DocumentSlotChanges(_Edit):
    key: str
    """Key of a document field."""
    label: str | None = None
    """Null keeps the current value, as each member does."""
    accept: list[str] | None = None
    max_mb: int | None = None
    keep_versions: bool | None = None
    required: bool | None = None


class FormToRemove(_Edit):
    form: str


class PageToRemove(_Edit):
    page: str


class LevelMove(_Args):
    from_n: int
    """The level's number now."""
    to_n: int
    """Its number after."""


class Op(_Args):
    tool: str
    args: dict[str, Any]
    """The tool's own arguments, without draft_sha256."""


class Batch(_Edit):
    label: str
    """The change chip for the whole batch."""
    ops: list[Op] = Field(min_length=1, max_length=200)


class FlowName(_Args):
    flow: str


class Undo(_Args):
    change_id: int | None = None
    """Which of your changes, by the `change_id` its edit answered; null: the last one made in
    this conversation. Outside the console there is no conversation: it is required."""


class ChangeCount(_Args):
    limit: int = Field(ge=1, le=100)


class Renumber(_Edit):
    department: str
    mapping: list[LevelMove]
    """The levels that move; the numbers after must run 1..N without a gap."""


class DepartmentMove(_Edit):
    from_: str = Field(alias="from")
    """Key of the department whose people move (as the live release has it), e.g. `audit`."""
    to: str
    """Key of the draft's department they move to; it must exist (add_department first)."""
    levels: list[LevelMove] | None
    """Which level goes to which (`from_n` in `from`, `to_n` in `to`), for a split or a ladder
    that differs; null: every level to the same number. Levels left out don't move."""


# --- where things are in the draft --------------------------------------------------------------


def _ptr(*parts: str | int) -> str:
    return JsonPointer.from_parts(parts).path


def _index(items: list[Doc], key: str, what: str) -> int:
    keys = [x["key"] for x in items]
    if key not in keys:
        raise NotFound(f"No {what} '{key}'")
    return keys.index(key)


def _flow(doc: Doc, flow: str) -> int:
    return _index(doc["flows"], flow, "flow")


def _stage(doc: Doc, flow: str, stage: str) -> str:
    fi = _flow(doc, flow)
    si = _index(doc["flows"][fi]["stages"], stage, "stage")
    if "use" in doc["flows"][fi]["stages"][si]:
        raise UnprocessableContent(f"'{stage}' uses a sub-flow: change it with update_subflow")
    return _ptr("flows", fi, "stages", si)


def _stage_keys(doc: Doc, flow: Doc) -> set[str]:
    """Every stage key of a flow: its own, its sub-flow uses and their stages."""
    return {s["key"] for s in flat_stages(doc, flow)} | {e["key"] for e in flow["stages"]}


def _tasks(doc: Doc, *, steps: bool = False) -> Iterator[tuple[str, Doc]]:
    """(pointer, task) for every task of every flow, and of every sub-flow; `steps`: the steps
    that are no task (`STEP_KINDS`) too."""
    holders = [(_ptr("subflows", k), sub) for k, sub in doc.get("subflows", {}).items()]
    holders += [(_ptr("flows", fi), flow) for fi, flow in enumerate(doc["flows"])]
    for base, holder in holders:
        for si, stage in enumerate(holder["stages"]):
            if "use" in stage:  # a use holds the sub-flow's tasks, listed once under it
                continue
            yield from _seq_tasks(f"{base}/stages/{si}/tasks", stage["tasks"], steps)
            for wi, w in enumerate(stage.get("watch", [])):  # the step a watch adds (issue 249)
                if (w.get("then") or {}).get("add_step"):  # `add_step: null` is none
                    yield f"{base}/stages/{si}/watch/{wi}/then/add_step", w["then"]["add_step"]
            # the steps that clean up after it (issue 247)
            yield from _seq_tasks(f"{base}/stages/{si}/cleanup", stage.get("cleanup", []), steps)


def _seq_tasks(at: str, items: list[Doc], steps: bool = False) -> Iterator[tuple[str, Doc]]:
    """(pointer, task) for every task of a sequence, those in its blocks included (#215)."""
    for i, item in enumerate(items):
        here = f"{at}/{i}"
        if "lanes" in item:
            for li, lane in enumerate(item["lanes"]):
                yield from _seq_tasks(f"{here}/lanes/{li}", lane, steps)
        elif "branches" in item:
            for bi, branch in enumerate(item["branches"]):
                yield from _seq_tasks(f"{here}/branches/{bi}/steps", branch["steps"], steps)
            yield from _seq_tasks(f"{here}/otherwise", item.get("otherwise", []), steps)
        elif "for_each" in item:  # issue 218
            yield from _seq_tasks(f"{here}/steps", item["steps"], steps)
        elif is_step(item):  # no performer or form (#223, #228, #245, issue 220)
            if steps:
                yield here, item
        elif "parallel" in item:  # a draft from before #215
            yield from ((f"{here}/parallel/{j}", t) for j, t in enumerate(item["parallel"]))
        else:
            yield here, item


def _task(doc: Doc, task_id: str, *, steps: bool = False) -> tuple[str, Doc]:
    found = next(((at, t) for at, t in _tasks(doc, steps=steps) if t["id"] == task_id), None)
    if found is None:
        raise NotFound(f"No task '{task_id}'")
    return found


def _department(doc: Doc, key: str) -> str:
    return _ptr("org", "departments", _index(doc["org"]["departments"], key, "department"))


def _role_uses(doc: Doc) -> dict[str, list[str]]:
    """Role key -> `start of <flow>` / `task <id>` / `approval of <task id>`, as
    `semantics.roles_used`, on the doc dict."""
    out: dict[str, list[str]] = {}
    for flow in doc["flows"]:
        for p in flow["start"]["performers"]:
            if "role" in p:
                out.setdefault(p["role"], []).append(f"start of {flow['key']}")
    for _, t in _tasks(doc):
        who = t["performer"].get("fallback") or t["performer"]
        if "role" in who:
            out.setdefault(who["role"], []).append(f"task {t['id']}")
        for link in (t.get("approval") or {}).get("chain", []):  # issue 509
            if "role" in (a := policy.approver(link)):
                uses = out.setdefault(a["role"], [])
                if f"approval of {t['id']}" not in uses:
                    uses.append(f"approval of {t['id']}")
    apps = doc.get("apps", {})
    for what, items, name in (
        ("page", apps.get("pages", []), "key"),
        ("menu item", apps.get("nav", []), "page"),
        ("KPI", doc.get("kpis", []), "key"),
    ):
        for item in items:
            for entry in item.get("visible_to") or []:
                if (role := audience.role_of(entry)) is not None:
                    out.setdefault(role, []).append(f"{what} '{item[name]}' (audience)")
    for key, f in doc.get("fields", {}).items():  # issue 508
        for e in picks.entries(f.get("pick_from")):
            if "role" in e:
                out.setdefault(e["role"], []).append(f"field {key} (who it may pick)")
    return out


def _flow_uses(doc: Doc, flow: str) -> list[str]:
    """What names flow `flow`: `date rule <key>`, `schedule of <flow>` (another flow's)."""
    out = [
        f"date rule {r['key']}"
        for r in doc.get("date_rules", [])
        if flow in (r["flow"], r["start_flow"])
    ]
    out += [
        f"schedule of {f['key']}"
        for f in doc["flows"]
        if f["key"] != flow
        and ((f.get("schedule") or {}).get("for_each") or {}).get("flow") == flow
    ]
    out += [
        f"unique rule {r['key']} of {f['key']}"
        for f in doc["flows"]
        if f["key"] != flow
        for r in f.get("unique") or []
        if flow in (r.get("across") or [])
    ]
    return out


def _field_uses(doc: Doc, field: str) -> list[str]:
    """What copies, watches, adds up, shows or is limited by a field: `date rule <key>`, `schedule
    of <flow>`, `field <key> (who it may pick)`, `KPI <key>`, `<block> block on page '<page>'`."""
    out = [
        f"date rule {r['key']}"
        for r in doc.get("date_rules", [])
        if field == r["field"] or field in (r.get("copy_fields") or [])
    ]
    out += [
        f"schedule of {f['key']}"
        for f in doc["flows"]
        if field in ((f.get("schedule") or {}).get("copy_fields") or [])
    ]
    out += [
        f"unique rule {r['key']} of {f['key']}"
        for f in doc["flows"]
        for r in f.get("unique") or []
        if field in r["fields"]
    ]
    out += [
        f"field {k} (who it may pick)"
        for k, f in doc.get("fields", {}).items()
        if field in picks.region_fields(f.get("pick_from"))
    ]
    out += [
        f"field {k} (starts from it)"
        for k, f in doc.get("fields", {}).items()
        if (f.get("default_from") or {}).get("field") == field
    ]
    out += [f"KPI {k['key']}" for k in doc.get("kpis", []) if field in kpi_reads([k])]
    return out + _blocks_naming(doc, page_names.FIELDS, field)


def _blocks_naming(
    doc: Doc, holds: Collection[str], name: str, flow: str | None = None
) -> list[str]:
    """The blocks whose props name `name`, by page, as their manifests say what a prop names
    (`x-zm-holds`, issue 469): only those showing `flow`, when given."""
    first = doc["flows"][0]["key"] if doc.get("flows") else None
    return [
        f"{b['block']} block on page '{page['key']}'"
        for page in doc.get("apps", {}).get("pages", [])
        for blocks in page.get("regions", {}).values()
        for b in blocks
        for props in [b.get("props", {})]
        if any(n.holds in holds and n.name == name for n in page_names.names_in(b["block"], props))
        and flow in (None, page_names.flow_of(b["block"], props, page.get("flow"), first))
    ]


def _blocks_drawing(doc: Doc, field: str) -> list[str]:
    """The blocks that draw the field with its whole start-form section, or with what the step that
    fills it filled in (`case_fields`, whose `_steps` is every step's, issue 476), by page.
    No use of the field (`_field_uses`): once removed, it leaves new cases' sections by itself and
    still shows the values older cases have (`cases.sections`)."""
    first = doc["flows"][0]["key"] if doc.get("flows") else None
    holding = {
        f["key"]: [
            s["key"]
            for s in doc["forms"].get(f["start"].get("form"), {}).get("sections", [])
            if any(c["field"] == field for row in s["rows"] for c in row)
        ]
        + [
            "_steps"
            for st in flat_stages(doc, f)
            for t in tasks_in(stage_steps(st))
            if any(field in _form_fields(doc, k) for k in policy.forms_of(t))
        ][:1]
        for f in doc.get("flows", [])
    }
    return [
        f"{b['block']} block on page '{page['key']}'"
        for page in doc.get("apps", {}).get("pages", [])
        for blocks in page.get("regions", {}).values()
        for b in blocks
        for props in [b.get("props", {})]
        for flow in [page_names.flow_of(b["block"], props, page.get("flow"), first)]
        if any(page_names.draws_section(b["block"], props, s) for s in holding.get(flow, []))
    ]


def _role(doc: Doc, key: str) -> str:
    return _ptr("org", "roles", _index(doc["org"].get("roles", []), key, "role"))


def _field(doc: Doc, key: str) -> str:
    if key not in doc.get("fields", {}):
        raise NotFound(f"No field '{key}'")
    return _ptr("fields", key)


def _form(doc: Doc, key: str) -> Doc:
    if key not in doc.get("forms", {}):
        raise NotFound(f"No form '{key}'")
    return doc["forms"][key]


def _page(doc: Doc, key: str) -> tuple[int, Doc]:
    pages = doc.get("apps", {}).get("pages", [])
    i = _index(pages, key, "page")
    return i, pages[i]


def _block(doc: Doc, a: BlockAt) -> str:
    i, page = _page(doc, a.page)
    if not 0 <= a.index < len(page.get("regions", {}).get(a.region, [])):
        raise NotFound(f"No block {a.index} in region '{a.region}' of page '{a.page}'")
    return _ptr("apps", "pages", i, "regions", a.region, a.index)


def _insert_at(doc: Doc, flow: str, stage: str, before: str | None) -> str:
    """Where a task goes: before `before`, a task of the stage, else at the stage's end."""
    at = _stage(doc, flow, stage)
    if before is None:
        return f"{at}/tasks/-"
    path, _ = _task(doc, before, steps=True)
    if not path.startswith(f"{at}/tasks/"):
        raise NotFound(f"No task '{before}' in stage '{stage}'")
    return path


def _splice(at: str, items: list[Doc]) -> Patch:
    """Puts `items` where the item at `at` is, in its place."""
    seq, _, i = at.rpartition("/")
    return [{"op": "replace", "path": at, "value": items[0]}] + [
        {"op": "add", "path": f"{seq}/{int(i) + k}", "value": item}
        for k, item in enumerate(items[1:], 1)
    ]


def _take(doc: Doc, task_id: str) -> Patch:
    """Takes a task (or a start-case or rule step) out of its stage. A lane it leaves empty goes;
    a block left with one lane becomes that lane's steps (#215)."""
    path, _ = _task(doc, task_id, steps=True)
    group, _, j = path.rpartition("/parallel/")
    if group:  # a draft from before #215
        siblings = JsonPointer(group).resolve(doc)["parallel"]
        if len(siblings) == 2:
            return [{"op": "replace", "path": group, "value": siblings[1 - int(j)]}]
        return [{"op": "remove", "path": path}]
    seq = path.rpartition("/")[0]
    if len(JsonPointer(seq).resolve(doc)) > 1:
        return [{"op": "remove", "path": path}]
    if seq.endswith("/steps") and "for_each" in JsonPointer(seq[: -len("/steps")]).resolve(doc):
        block = JsonPointer(seq[: -len("/steps")]).resolve(doc)["key"]
        raise UnprocessableContent(
            f"'{task_id}' is the only step of for-each '{block}': add another step to it first,"
            " or remove the block with remove_step_block"
        )
    if in_lane := re.fullmatch(r"(.*)/lanes/(\d+)", seq):  # the lane's own sequence
        block_at, lane = in_lane.groups()
        lanes = JsonPointer(block_at).resolve(doc)["lanes"]
        if len(lanes) > 2:
            return [{"op": "remove", "path": seq}]
        return _splice(block_at, lanes[1 - int(lane)])
    if seq.endswith("/cleanup"):  # none left: the stage has no clean-up
        return [{"op": "remove", "path": seq}]
    if seq.endswith("/steps"):
        block_at = seq.rpartition("/branches/")[0]
        raise UnprocessableContent(
            f"'{task_id}' is the only step of its branch of decision "
            f"'{JsonPointer(block_at).resolve(doc)['key']}': change the branch with"
            " update_decision, or remove the block with remove_step_block"
        )
    return [{"op": "remove", "path": path}]  # the last step of an otherwise, or of the stage


def _new_field(doc: Doc, key: str, field: Doc) -> Patch:
    if key in doc.get("fields", {}):
        raise Conflict(f"Field '{key}' already exists (a key is never reused, even when hidden)")
    return [{"op": "add", "path": _ptr("fields", key), "value": field}]


def _levels(names: list[str]) -> list[Doc]:
    return [{"n": n, "name": name} for n, name in enumerate(names, 1)]


def _set(at: str, current: Doc, values: Doc) -> Patch:
    """`add` (sets a member, whether there or not) for each value; a null or empty one removes
    the member, if it is there."""
    return [
        {"op": "add", "path": f"{at}/{k}", "value": v}
        if v not in (None, [])
        else {"op": "remove", "path": f"{at}/{k}"}
        for k, v in values.items()
        if v not in (None, []) or k in current
    ]


def _hit(department: Any, level: Any, key: str, n: int | None) -> bool:
    return department == key and (n is None or level == n)


def _rule_groups(doc: Doc) -> Iterator[tuple[Doc, str, str]]:
    """(holder, key, phrase) for each department level group a rule table (#228) gives or a
    rule-output condition compares to: `holder[key]` is a `<dept>__L<n>` string, maybe."""
    tables = doc.get("rules", {})
    groups = {
        k: {o["key"] for o in t["outputs"] if o["type"] == "group"} for k, t in tables.items()
    }
    for k, t in tables.items():
        for ri, row in enumerate(t["rows"]):
            for o in groups[k] & row["then"].keys():
                yield row["then"], o, f"rule table {k} (row {ri + 1})"
    stack: list[Any] = [{x: v for x, v in doc.items() if x != "rules"}]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack += node
        elif isinstance(node, dict):
            stack += node.values()
            if "is" in node and node.get("output") in groups.get(node.get("rule"), ()):
                yield node, "is", f"a condition on rule table {node['rule']}"


def _initiator_levels(node: Any) -> Iterator[Doc]:
    """Every `initiator_at_least` level of the rules in `node`, however nested (#214)."""
    stack = [node]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            if isinstance(x.get("initiator_at_least"), dict):
                yield x["initiator_at_least"]
            stack += x.values()
        elif isinstance(x, list):
            stack += x


def _level_of(group: Any, key: str) -> int | None:
    """n of a `<key>__L<n>` group, else None."""
    n = group.removeprefix(f"{key}__L") if isinstance(group, str) else ""
    return int(n) if n != group and n.isdigit() else None


def _audience_hit(entries: list[str] | None, key: str, n: int | None) -> bool:
    for entry in entries or []:
        try:
            rule = audience.parse(entry)
        except ValueError:
            continue  # refused by validation
        if rule is not None and _hit(rule[0], rule[1], key, n):
            return True
    return False


def _level_refs(node: Any) -> Iterator[Doc]:
    """Every `{department, level}` in `node`, however nested: a performer, an approver or its
    fallback, who is escalated to, told or may control a case, a rule's `initiator_at_least`."""
    stack = [node]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            if "department" in x and "level" in x:
                yield x
            stack += x.values()
        elif isinstance(x, list):
            stack += x


def _picked_levels(field: Doc) -> list[Doc]:
    """The department entries of a field's `pick_from`, with what an unset level or `or_above`
    means."""
    return [
        {"level": 1, "or_above": True, **e}
        for e in picks.entries(field.get("pick_from"))
        if "department" in e
    ]


def _department_uses(doc: Doc, key: str, n: int | None = None) -> list[str]:
    """Everything in the draft that names department `key` (its level `n`, when given), each as
    a phrase the agent can read out: performers, approval chains, rules, who a flow lets repair,
    correct or hold a case, who it tells, section and page and menu audiences; with no level also
    each stage and page of the department."""
    uses: list[str] = []

    def named(node: Any) -> bool:
        return any(_hit(at["department"], at["level"], key, n) for at in _level_refs(node))

    for flow in doc["flows"]:
        if named(flow["start"]):
            uses.append(f"start of flow {flow['key']} (performer)")
        uses += [
            f"{k} of flow {flow['key']}"
            for k, v in flow.items()
            if k not in ("start", "stages") and named(v)
        ]
        for st in flow["stages"] if n is None else []:
            if st.get("department") == key:
                uses.append(f"stage '{st['key']}'")
    for sk, sub in doc.get("subflows", {}).items():
        for st in sub["stages"] if n is None else []:
            if st["department"] == key:
                uses.append(f"stage '{st['key']}' of sub-flow '{sk}'")
    for _, t in _tasks(doc):
        approval = t.get("approval", {})
        for part, phrase in (
            (t["performer"], f"task {t['id']} (performer)"),
            (
                [approval.get("chain"), approval.get("if_all_barred")],
                f"approval chain of {t['id']}",
            ),
            ([t.get("sla"), approval.get("sla")], f"escalation of {t['id']}"),
            (t.get("skip_if"), f"skip rule of {t['id']}"),
            (t.get("route"), f"route of {t['id']}"),
        ):
            if named(part):
                uses.append(phrase)
    for holder in [*doc["flows"], *doc.get("subflows", {}).values()]:
        for st in holder["stages"]:
            rules = [{k: v for k, v in st.items() if k not in ("tasks", "cleanup")}]
            for b in blocks_in(st.get("tasks", [])):
                rules += [b.get("until"), *(br.get("when") for br in b.get("branches", []))]
            if named(rules):
                uses.append(f"a rule or notice of stage '{st['key']}'")
    for rk, table in doc.get("rules", {}).items():  # issue 498
        cells = [c["value"] for r in table["rows"] for c in r["when"] if c.get("op") == "is"]
        if named([table.get("ask"), [{"department": None, "level": None, **c} for c in cells]]):
            uses.append(f"rule table '{rk}' (a person it tests or asks)")
    for fk, f in doc["fields"].items():
        if named(_picked_levels(f)):
            uses.append(f"field {fk} (who it may pick)")
    for fk, form in doc.get("forms", {}).items():
        for sec in form["sections"]:
            if named(sec.get("hidden_below_level")) or _audience_hit(sec.get("visible_to"), key, n):
                uses.append(f"section '{sec['key']}' of form {fk} (audience)")
    for pg in doc.get("apps", {}).get("pages", []):
        if n is None and pg.get("department") == key:
            uses.append(f"page '{pg['key']}' (department)")
        if _audience_hit(pg.get("visible_to"), key, n):
            uses.append(f"page '{pg['key']}' (audience)")
    for item in doc.get("apps", {}).get("nav", []):
        if _audience_hit(item["visible_to"], key, n):
            uses.append(f"menu item '{item['page']}'")
    for holder, at, phrase in _rule_groups(doc):
        if (got := _level_of(holder[at], key)) is not None and n in (None, got):
            if phrase not in uses:
                uses.append(phrase)
    for kpi in doc.get("kpis", []):
        if _audience_hit(kpi.get("visible_to"), key, n):
            uses.append(f"KPI '{kpi['key']}' (audience)")
    return uses


# What a removal leaves behind is checked on the draft as it is after the edit, or after the whole
# batch (issue 536): a batch may take the use away before or after the thing itself, and put the
# thing back. `before` is the draft just before this edit, `after` the end result.


def _must_be_unused(uses: list[str], what: str) -> None:
    if uses:
        raise UnprocessableContent(f"{what} is still used by: " + "; ".join(uses))


def _task_forms(doc: Doc) -> dict[str, str]:
    """Form key -> a phrase naming each of its users (tasks, a flow's start)."""
    users: dict[str, list[str]] = {}
    for flow in doc["flows"]:
        users.setdefault(flow["start"]["form"], []).append(f"start of flow {flow['key']}")
    for _, t in _tasks(doc):
        if t.get("form"):
            users.setdefault(t["form"], []).append(f"task {t['id']}")
        for i, step in enumerate((t.get("approval") or {}).get("chain", [])):  # issue 505
            if step.get("form"):
                users.setdefault(step["form"], []).append(f"approval {i + 1} of {t['id']}")
    return {k: "; ".join(v) for k, v in users.items()}


def _form_fields(doc: Doc, form: str | None) -> set[str]:
    sections = doc.get("forms", {}).get(form or "", {}).get("sections", [])
    return {c["field"] for sec in sections for row in sec["rows"] for c in row}


# --- edits: draft -> patch (pure) ----------------------------------------------------------------


def load_template(doc: Doc, a: TemplateRef) -> Patch:
    found = {t.key: t.workflow for t in templates.load_templates()}
    if a.template not in found:
        raise NotFound(f"No template '{a.template}'")
    if doc not in found.values():
        raise Conflict("The draft has work in it: a template only replaces an unchanged template")
    return [{"op": "replace", "path": "", "value": found[a.template]}]


def add_department(doc: Doc, a: NewDepartment) -> Patch:
    value = {"key": a.key, "name": a.name, "levels": _levels(a.levels)}
    return [{"op": "add", "path": "/org/departments/-", "value": value}]


def update_department(doc: Doc, a: RenameDepartment) -> Patch:
    return [{"op": "replace", "path": f"{_department(doc, a.department)}/name", "value": a.name}]


def _dept(doc: Doc, key: str) -> Doc:
    return doc["org"]["departments"][_index(doc["org"]["departments"], key, "department")]


def add_role(doc: Doc, a: NewRole) -> Patch:
    roles = doc["org"].get("roles", [])
    if any(r["key"] == a.key for r in roles):
        raise Conflict(f"Role '{a.key}' already exists")
    value = {
        "key": a.key,
        "name": a.name,
        **({} if a.department is None else {"department": a.department}),
        **({} if a.sees is None else {"sees": a.sees}),
        **({"may": a.may} if a.may else {}),
        **({"read_only": True} if a.read_only else {}),
    }
    if "roles" in doc["org"]:
        return [{"op": "add", "path": "/org/roles/-", "value": value}]
    return [{"op": "add", "path": "/org/roles", "value": [value]}]


def update_role(doc: Doc, a: RoleChanges) -> Patch:
    at = _role(doc, a.role)
    current = JsonPointer(at).resolve(doc)
    reach = {"sees": a.sees, "may": a.may, "read_only": a.read_only or None}  # False: left out
    return [
        {"op": "replace", "path": f"{at}/name", "value": a.name},
        *_set(at, current, {"department": a.department, **reach}),
    ]


def remove_role(doc: Doc, a: RoleRef) -> Patch:
    return [{"op": "remove", "path": _role(doc, a.role)}]


def _role_unused(_: Doc, after: Doc, a: RoleRef) -> None:
    if a.role in [r["key"] for r in after["org"].get("roles", [])]:
        return
    if used := _role_uses(after).get(a.role):
        raise Conflict(f"Role '{a.role}' is used by: {', '.join(used)}")


def set_regions(doc: Doc, a: Regions) -> Patch:
    """Issue 256: `org.regions`, opt-in; none removes the key, so the draft is as before."""
    value = [r.model_dump() for r in a.regions]
    if len({r["key"] for r in value}) != len(value):
        raise UnprocessableContent("Each region needs its own key")
    if not value:
        return [{"op": "remove", "path": "/org/regions"}] if "regions" in doc["org"] else []
    return [{"op": "add", "path": "/org/regions", "value": value}]


def set_calendar(doc: Doc, a: CalendarIn) -> Patch:
    """Issue 257: `org.calendar`; holidays are the client admin's data, not the draft's."""
    value: dict[str, Any] = {"timezone": a.timezone, "weekly_off": a.weekly_off}
    if a.region_field is not None:
        value["region_field"] = a.region_field
    if a.day_end is not None:
        value["day_end"] = a.day_end
    if a.date_on_day_off is not None:
        value["date_on_day_off"] = a.date_on_day_off
    return [{"op": "add", "path": "/org/calendar", "value": value}]


def set_locale(doc: Doc, a: LocaleIn) -> Patch:
    """`org.locale`: money, numbers, dates and addresses as the client writes them."""
    value = {"currency": a.currency, "number_format": a.number_format, "country": a.country}
    return [{"op": "add", "path": "/org/locale", "value": value}]


def set_limit(doc: Doc, a: LimitSetting) -> Patch:
    """Issue 494: a limit the client's admins may change; rules read it as `{limit: <key>}`."""
    if a.value is None:
        if a.key not in (doc.get("limits") or {}):
            raise NotFound(f"No limit '{a.key}' in the draft")
        return [{"op": "remove", "path": _ptr("limits", a.key)}]
    value = {k: _whole(v) for k, v in a.model_dump(exclude={"key"}, exclude_none=True).items()}
    if "limits" not in doc:
        return [{"op": "add", "path": "/limits", "value": {a.key: value}}]
    return [{"op": "add", "path": _ptr("limits", a.key), "value": value}]


def _whole(x: Any) -> Any:
    return int(x) if isinstance(x, float) and x.is_integer() else x


def explain_regions(doc: Doc, a: Regions) -> str:
    """The `region_from` fields whose options would no longer be the region keys."""
    keys = [r.key for r in a.regions]
    used = sorted(
        {
            str(policy.approver(c)["region_from"])
            for _, t in _tasks(doc)
            for c in (t.get("approval") or {}).get("chain", [])
            if "region_from" in policy.approver(c)
        }
        | {  # issue 508: a person field limited to the case's region
            k
            for f in doc.get("fields", {}).values()
            for k in picks.region_fields(f.get("pick_from"))
        }
    )
    broken = []
    for key in used:
        ids = [o.get("id") for o in (doc.get("fields", {}).get(key) or {}).get("options") or []]
        if not keys or sorted(ids) != sorted(keys):
            broken.append(key)
    if not broken:
        return ""
    return "breaks region_from field(s) " + ", ".join(broken) + ": set their options to the keys"


def add_date_rule(doc: Doc, a: NewDateRule) -> Patch:
    if any(r["key"] == a.key for r in doc.get("date_rules", [])):
        raise Conflict(f"Date rule '{a.key}' already exists")
    value = a.model_dump()
    if "date_rules" in doc:
        return [{"op": "add", "path": "/date_rules/-", "value": value}]
    return [{"op": "add", "path": "/date_rules", "value": [value]}]


def _date_rule(doc: Doc, key: str) -> str:
    return _ptr("date_rules", _index(doc.get("date_rules", []), key, "date rule"))


def update_date_rule(doc: Doc, a: DateRuleChanges) -> Patch:
    return [{"op": "replace", "path": _date_rule(doc, a.key), "value": a.model_dump()}]


def remove_date_rule(doc: Doc, a: DateRuleRef) -> Patch:
    return [{"op": "remove", "path": _date_rule(doc, a.key)}]


def set_rule_table(doc: Doc, a: RuleTableIn) -> Patch:
    held = doc.get("rules", {})
    if a.table is not None:
        if not held:
            return [{"op": "add", "path": "/rules", "value": {a.key: a.table}}]
        return [{"op": "add", "path": _ptr("rules", a.key), "value": a.table}]
    if a.key not in held:
        raise NotFound(f"No rule table '{a.key}'")
    if found := rule_tables.uses(doc, a.key):
        raise Conflict(f"Rule table '{a.key}' is used at: {', '.join(found)}")
    if len(held) == 1:  # no `rules` left: the draft compiles as one that never had any
        return [{"op": "remove", "path": "/rules"}]
    return [{"op": "remove", "path": _ptr("rules", a.key)}]


def explain_rule_table(doc: Doc, a: RuleTableIn) -> str:
    """Rows a `first` table never reaches (issue 228) and combinations no row covers (issue
    498): a warning, not an error."""
    try:
        table = RuleTable.model_validate(a.table)
        org = Org.model_validate(doc["org"])
        fields = {k: FieldDef.model_validate(f) for k, f in doc.get("fields", {}).items()}
    except (ValidationError, TypeError):
        return ""  # the draft's validation says what is wrong
    return "; ".join(p.message for p in rule_tables.table_problems(table, fields, org) if p.warning)


def add_kpi(doc: Doc, a: NewKpi) -> Patch:
    if any(k["key"] == a.key for k in doc.get("kpis", [])):
        raise Conflict(f"KPI '{a.key}' already exists")
    if "kpis" in doc:
        return [{"op": "add", "path": "/kpis/-", "value": a.value()}]
    return [{"op": "add", "path": "/kpis", "value": [a.value()]}]


def _kpi(doc: Doc, key: str) -> str:
    return _ptr("kpis", _index(doc.get("kpis", []), key, "KPI"))


def update_kpi(doc: Doc, a: KpiChanges) -> Patch:
    return [{"op": "replace", "path": _kpi(doc, a.key), "value": a.value()}]


def set_kpi_scope(doc: Doc, a: KpiScopeIn) -> Patch:
    if a.scope is None:
        return [{"op": "remove", "path": "/kpi_scope"}] if "kpi_scope" in doc else []
    return [{"op": "add", "path": "/kpi_scope", "value": a.scope}]


def set_backdrop(doc: Doc, a: BackdropIn) -> Patch:
    chosen = a.backdrop and a.backdrop.model_dump(exclude_none=True)
    return _set("/apps", doc["apps"], {"backdrop": chosen})


def set_matrix_check(doc: Doc, a: MatrixCheckIn) -> Patch:
    """#388: the client's own `condition_matrix` thresholds; all defaults removes the setting."""
    setting = {
        k: v
        for k, v in (("min_conditions", a.min_conditions), ("min_fields", a.min_fields))
        if v is not None
    } | ({} if a.enabled else {"enabled": False})
    return _set_check(doc, "condition_matrix", setting)


def set_missing_values_check(doc: Doc, a: MissingValuesIn) -> Patch:
    """Issue 488: whether a value that may be missing stops Publish; the default is left out."""
    return _set_check(doc, "missing_values", a.level if a.level == "error" else None)


def _set_check(doc: Doc, key: str, setting: Any) -> Patch:
    checks = {k: v for k, v in doc.get("checks", {}).items() if k != key}
    if setting:
        checks[key] = setting
    if checks:
        return [{"op": "add", "path": "/checks", "value": checks}]
    return [{"op": "remove", "path": "/checks"}] if "checks" in doc else []


def remove_kpi(doc: Doc, a: KpiRef) -> Patch:
    return [{"op": "remove", "path": _kpi(doc, a.key)}]


def _kpi_unused(_: Doc, after: Doc, a: KpiRef) -> None:
    if a.key in [k["key"] for k in after.get("kpis", [])]:
        return
    if used := _blocks_naming(after, ("kpi",), a.key):
        raise Conflict(f"KPI '{a.key}' is shown by: {', '.join(used)}")


def set_schedule(doc: Doc, a: FlowSchedule) -> Patch:
    at = _ptr("flows", _flow(doc, a.flow), "schedule")
    if a.schedule is None:
        return (
            [{"op": "remove", "path": at}] if "schedule" in doc["flows"][_flow(doc, a.flow)] else []
        )
    return [{"op": "add", "path": at, "value": a.schedule}]


def set_levels(doc: Doc, a: Levels) -> Patch:
    at = _department(doc, a.department)
    dept = _dept(doc, a.department)
    old = [lv["name"] for lv in dept["levels"]]
    new = [lv.name for lv in a.levels]
    if any(name in new and new.index(name) != n for n, name in enumerate(old)):
        raise UnprocessableContent(
            "Inserting below an existing level, or moving a level's name to another number,"
            " renumbers it: use renumber_levels"
        )
    # a null scope keeps the level's own, found by its name (a level inserted or removed shifts
    # the numbers), by its number only when it is renamed in place. Memberships hold a number, so
    # an implicit scope is never wider than the one that number had: inserting a level below
    # `own` must not hand its members `all`. Only a scope the owner gave widens anything.
    by_name = {lv["name"]: lv.get("scope", "all") for lv in dept["levels"]}
    by_n = {lv["n"]: lv.get("scope", "all") for lv in dept["levels"]}
    renamed_in_place = len(a.levels) == len(dept["levels"])
    width = {"own": 0, "department": 1, "all": 2}
    levels = []
    for n, lv in enumerate(a.levels, 1):
        if lv.scope is not None:
            scope = lv.scope
        else:
            if lv.name in by_name:
                scope = by_name[lv.name]
            elif renamed_in_place:
                scope = by_n.get(n, "all")
            else:
                scope = "all"  # a new level
            if n in by_n and width[by_n[n]] < width[scope]:
                scope = by_n[n]
        levels.append({"n": n, "name": lv.name, **({} if scope == "all" else {"scope": scope})})
    return [{"op": "replace", "path": f"{at}/levels", "value": levels}]


def _ladder(doc: Doc, key: str) -> set[int]:
    """The level numbers of department `key`; none when the draft doesn't have it."""
    found = [d for d in doc["org"]["departments"] if d["key"] == key]
    return {lv["n"] for d in found for lv in d["levels"]}


def _levels_unused(before: Doc, after: Doc, a: Levels) -> None:
    for n in sorted(_ladder(before, a.department) - _ladder(after, a.department)):
        _must_be_unused(_department_uses(after, a.department, n), f"Level {a.department}:{n}")


def add_stage(doc: Doc, a: NewStage) -> Patch:
    value = a.model_dump(exclude={"flow"}, exclude_none=True)
    value["after"] = [_after(x) for x in a.after]
    return [{"op": "add", "path": _ptr("flows", _flow(doc, a.flow), "stages", "-"), "value": value}]


def _start_form(doc: Doc, form: str, label: str) -> Patch:
    """What makes the start form `form` exist: nothing if it does; else a one-row form asking for
    a Title (the field added too, unless the draft has one)."""
    if form in doc.get("forms", {}):
        return []
    title = {"type": "text", "label": "Title", "required": True}
    new = [] if "title" in doc.get("fields", {}) else _new_field(doc, "title", title)
    value = {"sections": [{"key": "main", "title": label, "rows": [[{"field": "title"}]]}]}
    return [*new, {"op": "add", "path": _ptr("forms", form), "value": value}]


def add_flow(doc: Doc, a: NewFlow) -> Patch:
    if a.key in [f["key"] for f in doc["flows"]]:
        raise Conflict(f"Flow '{a.key}' already exists")
    flow = {
        "key": a.key,
        "name": a.name,
        "case_label": a.case_label,
        **_plural(a.case_label, a.case_label_plural),
        **({"icon": a.icon} if a.icon else {}),
        "case_code": {"pattern": a.case_code},
        "start": {
            "performers": [p.model_dump() for p in a.start_performers],
            "form": a.start_form,
        },
        "stages": [a.first_stage.model_dump(exclude_none=True)] if a.first_stage else [],
    }
    form = _start_form(doc, a.start_form, a.case_label)
    # #351: with its list page, nav item and case page, in the same change
    return with_object_views(doc, [*form, {"op": "add", "path": "/flows/-", "value": flow}])


def set_brief(doc: Doc, a: BriefItems) -> Patch:
    """#352: the brief's items upserted by id, in their order; new ones at the end."""
    items = [dict(i) for i in doc.get("brief", {}).get("items", [])]
    at = {item["id"]: n for n, item in enumerate(items)}
    for item in a.items:
        value = item.model_dump(exclude_none=True)
        if item.id == TOLD and item.state == "answered":
            value["process"] = process.digest(doc)  # issue 742: what they said yes to
        if item.id in at:
            items[at[item.id]] = value
        else:
            at[item.id] = len(items)
            items.append(value)
    return [{"op": "add", "path": "/brief", "value": {**doc.get("brief", {}), "items": items}}]


async def read_back(ctx: ClientContext, a: ReadBack) -> Result:
    """Issue 689: the words the owner is about to be asked a yes to. The console then offers the yes
    as a button, and only then."""
    doc = (await _draft(ctx))[0]
    items = {i["id"]: i for i in doc.get("brief", {}).get("items", [])}
    missing = [i for i in a.items if not str(items.get(i, {}).get("answer") or "").strip()]
    if missing:
        raise UnprocessableContent(f"Nobody said anything to these yet: {', '.join(missing)}")
    said = [{k: items[i].get(k) for k in ("id", "ask", "answer", "state")} for i in a.items]
    return _ok("Now read these back in plain words, and ask for a yes to all of it", said)


async def get_brief(ctx: ClientContext, _: NoArgs) -> Result:
    doc, sha = await _draft(ctx)
    items = doc.get("brief", {}).get("items", [])
    still = [i["id"] for i in items if i.get("state", "open") == "open"]
    summary = f"The brief: {len(items)} items, {len(still)} open" + (
        f" ({', '.join(still)})" if still else ""
    )
    return _ok(summary, {"items": items}, draft_sha256=sha)


def _plural(label: str, plural: str) -> Doc:
    """`case_label_plural` only when it isn't the label + "s", which is what unset means."""
    plural = plural.strip()
    return {} if not plural or plural == f"{label}s" else {"case_label_plural": plural}


def update_flow(doc: Doc, a: FlowChanges) -> Patch:
    i = _flow(doc, a.flow)
    at, flow = _ptr("flows", i), doc["flows"][i]
    patch: Patch = [
        {"op": "replace", "path": f"{at}/name", "value": a.name},
        {"op": "replace", "path": f"{at}/case_label", "value": a.case_label},
    ]
    field = flow["case_code"].get("field") if a.business_code is None else a.business_code
    code = {"pattern": a.case_code, **({"field": field} if field else {})}
    patch.append({"op": "replace", "path": f"{at}/case_code", "value": code})
    if plural := _plural(a.case_label, a.case_label_plural):
        patch.append({"op": "add", "path": f"{at}/case_label_plural", **_value(plural)})
    elif "case_label_plural" in flow:
        patch.append({"op": "remove", "path": f"{at}/case_label_plural"})
    patch.append({"op": "add", "path": f"{at}/icon", "value": a.icon})
    return patch


def _value(one: Doc) -> Doc:
    """`{"case_label_plural": x}` → `{"value": x}`, for a patch op."""
    return {"value": next(iter(one.values()))}


def set_flow_start(doc: Doc, a: FlowStart) -> Patch:
    i = _flow(doc, a.flow)
    start = {"performers": [p.model_dump() for p in a.performers], "form": a.form}
    form = _start_form(doc, a.form, doc["flows"][i]["case_label"])
    return [*form, {"op": "replace", "path": _ptr("flows", i, "start"), "value": start}]


def set_statuses(doc: Doc, a: Statuses) -> Patch:
    """#231: the flow's statuses; a `sets_status` or rule naming one that goes is left for
    validation to name."""
    i = _flow(doc, a.flow)
    at, flow = _ptr("flows", i), doc["flows"][i]
    patch = _set(at, flow, {"statuses": [s.model_dump() for s in a.statuses]})
    if a.status_from is not None:
        shown = None if a.status_from == "highest_rank" else a.status_from
        patch += _member(at, flow, "status_from", shown)
    return patch


def _flow_task(doc: Doc, flow: str, task_id: str) -> tuple[str, Doc]:
    """A task of `flow` or of a sub-flow it uses."""
    fi = _flow(doc, flow)
    prefixes = (_ptr("flows", fi) + "/",) + tuple(
        _ptr("subflows", e["use"]) + "/" for e in doc["flows"][fi]["stages"] if "use" in e
    )
    found = next(((at, t) for at, t in _tasks(doc) if t["id"] == task_id), None)
    if found is None or not found[0].startswith(prefixes):
        raise NotFound(f"No task '{task_id}' in flow '{flow}'")
    return found


def _member(at: str, holder: Doc, key: str, value: Any) -> Patch:
    """`holder[key] = value`, or the member gone for None, if it was there."""
    if value is None:
        return [{"op": "remove", "path": f"{at}/{key}"}] if key in holder else []
    return (
        [] if holder.get(key) == value else [{"op": "add", "path": f"{at}/{key}", "value": value}]
    )


def _edge(at: str, holder: Doc, key: str, edge: str, status: str | None) -> Patch:
    """One entry of a `sets_status` object (`holder[key]`), which goes when it empties."""
    current = dict(holder.get(key) or {})
    if status is None:
        current.pop(edge, None)
    else:
        current[edge] = status
    return _member(at, holder, key, current or None)


def set_sets_status(doc: Doc, a: SetsStatus) -> Patch:
    t = a.target
    flow = doc["flows"][_flow(doc, t.flow)]
    if a.key is not None and a.key not in {s["key"] for s in flow.get("statuses", [])}:
        raise NotFound(f"No status '{a.key}' in flow '{t.flow}'")
    if t.task is not None:
        if t.stage is not None or t.at is not None or (t.outcome and t.result):
            raise UnprocessableContent("Name a task alone, with an outcome, or with a result")
        at, task = _flow_task(doc, t.flow, t.task)
        if t.outcome is not None:
            i = next(
                (n for n, o in enumerate(task.get("outcomes", [])) if o["id"] == t.outcome), None
            )
            if i is None:
                raise NotFound(f"No outcome '{t.outcome}' on task '{t.task}'")
            return _member(f"{at}/outcomes/{i}", task["outcomes"][i], "sets_status", a.key)
        if t.result is not None:
            if "approval" not in task:
                raise NotFound(f"Task {t.task} has no approval")
            return _edge(f"{at}/approval", task["approval"], "sets_status", t.result, a.key)
        return _member(at, task, "sets_status", a.key)
    if t.stage is not None and t.at is not None and t.outcome is None and t.result is None:
        at = _stage(doc, t.flow, t.stage)
        return _edge(at, JsonPointer(at).resolve(doc), "sets_status", t.at, a.key)
    raise UnprocessableContent("Name a task, or a stage with `at`")


def set_notifications(doc: Doc, a: Notifications) -> Patch:
    at = _ptr("flows", _flow(doc, a.flow))
    flow = doc["flows"][_flow(doc, a.flow)]
    if a.rules is None:  # the defaults
        return [{"op": "remove", "path": f"{at}/notify"}] if "notify" in flow else []
    rules = [r.model_dump() for r in a.rules]
    return (
        []
        if flow.get("notify") == rules
        else [{"op": "add", "path": f"{at}/notify", "value": rules}]
    )


def _kpis_going(doc: Doc, flow: str) -> list[tuple[int, Doc]]:
    """(index, kpi) of the KPIs of `flow` or measuring a stage only `flow` has: validation
    checks a KPI's stages against every flow's, so removing the flow would leave them unknown."""
    keep = {k for f in doc["flows"] if f["key"] != flow for k in _stage_keys(doc, f)}
    gone = {k for f in doc["flows"] if f["key"] == flow for k in _stage_keys(doc, f)} - keep
    return [
        (n, k)
        for n, k in enumerate(doc.get("kpis", []))
        if {k.get("from"), k.get("to")} & gone or k.get("flow") == flow
    ]


def remove_flow(doc: Doc, a: FlowRef) -> Patch:
    """The flow, every page bound to it (case or standard; no `remove_page` could clear one left
    behind) and their menu items; each list's removes run last index first so the pointers hold."""
    i = _flow(doc, a.flow)
    apps = doc.get("apps", {})
    pages = [(n, p["key"]) for n, p in enumerate(apps.get("pages", [])) if p.get("flow") == a.flow]
    gone = {key for _, key in pages}
    nav = [n for n, item in enumerate(apps.get("nav", [])) if item["page"] in gone]
    kpis = _kpis_going(doc, a.flow)
    return [
        *({"op": "remove", "path": _ptr("kpis", n)} for n, _ in reversed(kpis)),
        *({"op": "remove", "path": _ptr("apps", "nav", n)} for n in reversed(nav)),
        *({"op": "remove", "path": _ptr("apps", "pages", n)} for n, _ in reversed(pages)),
        {"op": "remove", "path": _ptr("flows", i)},
    ]


def _step_policy(policy: ReassignPolicy) -> Doc:
    """A `reassign` policy as the draft holds it: no empty members, its rules checked (422)."""
    value = policy.model_dump(exclude_none=True)
    for key in ("exceptions", "holder"):
        if not value[key]:
            del value[key]
    for by in [value["by"], *(x["by"] for x in value.get("exceptions", []))]:
        for entry in by if isinstance(by, list) else []:
            if "when" in entry:
                entry["when"] = _rule(entry["when"])
    return value


def _flow_unused(_: Doc, after: Doc, a: FlowRef) -> None:
    if a.flow in [f["key"] for f in after["flows"]]:
        return
    if used := _flow_uses(after, a.flow):
        raise Conflict(f"Flow '{a.flow}' is used by: {', '.join(used)}")


def set_flow_policy(doc: Doc, a: FlowPolicy) -> Patch:
    """Each key given sets the flow's member (null removes it, if there); the others stay."""
    at = _ptr("flows", _flow(doc, a.flow))
    current = doc["flows"][_flow(doc, a.flow)]
    patch: Patch = []
    for key in sorted(a.model_fields_set - {"flow", "draft_sha256"}):
        value = getattr(a, key)
        if isinstance(value, str):
            patch.append({"op": "add", "path": f"{at}/{key}", "value": value})
        elif value is not None:
            dumped = (
                _step_policy(value)
                if isinstance(value, ReassignPolicy)
                else value.model_dump(exclude_defaults=True)
                if isinstance(value, ExtendPolicy)
                else [
                    v if isinstance(v, str) else v.model_dump(exclude_defaults=True) for v in value
                ]
            )
            patch.append({"op": "add", "path": f"{at}/{key}", "value": dumped})
        elif key in current:
            patch.append({"op": "remove", "path": f"{at}/{key}"})
    return patch


def set_flow_controls(doc: Doc, a: FlowControlsIn) -> Patch:
    """The flow's withdraw, hold and close controls, replaced; who may archive a case stays
    (`set_archiving`)."""
    fi = _flow(doc, a.flow)
    value = {
        k: v.model_dump(exclude_none=True)
        for k, v in (("withdraw", a.withdraw), ("hold", a.hold), ("close", a.close))
        if v is not None
    }
    if any(not c["who"] for c in value.values()):
        raise UnprocessableContent("Name who may: `who` needs an entry")
    return _controls(doc, fi, value, ("archive", "restore", "junk", "delete"))


def _controls(doc: Doc, fi: int, value: Doc, keep: Sequence[str]) -> Patch:
    """The flow's `controls` set to `value` and what it has of `keep`; gone when that is nothing."""
    at = f"{_ptr('flows', fi)}/controls"
    was = doc["flows"][fi].get("controls") or {}
    value = {k: was[k] for k in keep if was.get(k) is not None} | value
    if value:
        return [{"op": "add", "path": at, "value": value}]
    return [{"op": "remove", "path": at}] if "controls" in doc["flows"][fi] else []


def set_archiving(doc: Doc, a: FlowArchivingIn) -> Patch:
    """The flow's `controls.archive` and `controls.restore` (issue 555), replaced; null = the
    default."""
    value: Doc = {}
    for kind, rule in (("archive", a.archive), ("restore", a.restore)):
        if rule is not None:
            dumped = rule.model_dump(by_alias=True)
            value[kind] = {k: v for k, v in dumped.items() if v is not None}
    keep = ("withdraw", "hold", "close", "junk", "delete")
    return _controls(doc, _flow(doc, a.flow), value, keep)


def set_junk(doc: Doc, a: FlowJunkIn) -> Patch:
    """The flow's `controls.junk` and `controls.delete` (issue 556), replaced; null = the
    default, which for `delete` is nobody."""
    if a.delete is not None and not a.delete.who:
        raise UnprocessableContent("Name who may delete: `who` needs an entry")
    if a.delete is not None and not a.owner_confirmed:
        raise UnprocessableContent(
            "Deleting a case for good can't be undone: ask the owner to confirm exactly who may,"
            " then send `owner_confirmed: true`"
        )
    value: Doc = {}
    for kind, rule in (("junk", a.junk), ("delete", a.delete)):
        if rule is not None:
            value[kind] = {k: v for k, v in rule.model_dump().items() if v is not None}
    keep = ("withdraw", "hold", "close", "archive", "restore")
    return _controls(doc, _flow(doc, a.flow), value, keep)


def set_unique(doc: Doc, a: UniqueIn) -> Patch:
    """The flow's `unique` rules (#481), replaced; an empty list removes them."""
    fi = _flow(doc, a.flow)
    at = f"{_ptr('flows', fi)}/unique"
    value: list[Doc] = []
    for r in a.rules:
        rule: Doc = {"key": r.key, "fields": r.fields}
        for name in ("label", "counts", "match", "on_clash"):
            if getattr(r, name) is not None:
                rule[name] = getattr(r, name)
        if r.across:
            rule["across"] = r.across
        value.append(rule)
    if value:
        return [{"op": "add", "path": at, "value": value}]
    return [{"op": "remove", "path": at}] if "unique" in doc["flows"][fi] else []


def set_case_priority(doc: Doc, a: FlowPriorityIn) -> Patch:
    """The flow's `priority` (issue 558), replaced; null removes it."""
    fi = _flow(doc, a.flow)
    at = f"{_ptr('flows', fi)}/priority"
    if a.priority is None:
        return [{"op": "remove", "path": at}] if "priority" in doc["flows"][fi] else []
    value = {k: v for k, v in a.priority.model_dump().items() if v}  # unset: no table, nobody
    return [{"op": "add", "path": at, "value": value}]


def set_start_rules(doc: Doc, a: StartRulesIn) -> Patch:
    """The flow's `start_rules` (#394), replaced; an empty list removes them."""
    fi = _flow(doc, a.flow)
    at = f"{_ptr('flows', fi)}/start_rules"
    value: list[Doc] = []
    for r in a.rules:
        if (r.step is None) == (r.stage is None):
            raise UnprocessableContent(f"Start rule '{r.key}': give exactly one of step and stage")
        if not r.who:
            raise UnprocessableContent(f"Start rule '{r.key}': name who may use it")
        rule: Doc = {
            "key": r.key,
            "label": r.label,
            "opens": {"step": r.step} if r.step is not None else {"stage": r.stage},
            "who": [w.model_dump() for w in r.who],
        }
        if not r.admins:
            rule["admins"] = False
        for name in ("when", "where", "max_open"):
            if getattr(r, name) is not None:
                rule[name] = getattr(r, name)
        if r.while_pending:
            rule["while_pending"] = r.while_pending
        value.append(rule)
    if value:
        return [{"op": "add", "path": at, "value": value}]
    return [{"op": "remove", "path": at}] if "start_rules" in doc["flows"][fi] else []


def set_broadcasts(doc: Doc, a: BroadcastsIn) -> Patch:
    """The flow's `broadcasts`, replaced; an empty list removes them."""
    fi = _flow(doc, a.flow)
    at = f"{_ptr('flows', fi)}/broadcasts"
    value = [
        {"key": b.key, "label": b.label, "stages": b.stages, "step": _new([b.step])[0]}
        for b in a.broadcasts
    ]
    if value:
        return [{"op": "add", "path": at, "value": value}]
    return [{"op": "remove", "path": at}] if "broadcasts" in doc["flows"][fi] else []


def add_wait(doc: Doc, a: WaitIn) -> Patch:
    if sum(x is not None for x in (a.until, a.after, a.event)) != 1:
        raise UnprocessableContent("A wait needs exactly one of `until`, `after` and `event`")
    wait: Doc = (
        {"until": a.until}
        if a.until is not None
        else {"after": a.after}
        if a.after is not None
        else {"event": a.event}
    )
    if a.timeout is not None or a.on_timeout is not None:
        on = a.on_timeout.model_dump() if isinstance(a.on_timeout, WaitTimeoutTo) else a.on_timeout
        wait |= {"timeout": a.timeout, "on_timeout": on}
    value = {"id": a.id, "name": a.name, "wait": wait}
    return _insert(_place(doc, a.flow, a.stage, a.before, a.into), value)


def _event(doc: Doc, key: str) -> str:
    return _ptr("events", _index(doc.get("events", []), key, "event"))


def add_event(doc: Doc, a: NewEvent) -> Patch:
    if any(e["key"] == a.key for e in doc.get("events", [])):
        raise Conflict(f"An event {a.key} already exists")
    value = a.model_dump(by_alias=True)
    if "events" in doc:
        return [{"op": "add", "path": "/events/-", "value": value}]
    return [{"op": "add", "path": "/events", "value": [value]}]


def update_event(doc: Doc, a: EventChanges) -> Patch:
    return [{"op": "replace", "path": _event(doc, a.key), "value": a.model_dump(by_alias=True)}]


def _event_waits(doc: Doc, key: str) -> list[str]:
    return [
        f"wait {t['id']}"
        for _, t in _tasks(doc, steps=True)
        if (t.get("wait") or {}).get("event") == key
    ]


def remove_event(doc: Doc, a: EventRef) -> Patch:
    return [{"op": "remove", "path": _event(doc, a.key)}]


def _event_unused(_: Doc, after: Doc, a: EventRef) -> None:
    if a.key not in [e["key"] for e in after.get("events", [])]:
        _must_be_unused(_event_waits(after, a.key), f"event {a.key}")


def _task_of(doc: Doc, flow: str, task_id: str) -> tuple[str, dict[str, Any]]:
    fi = _flow(doc, flow)
    prefixes = (_ptr("flows", fi) + "/",) + tuple(  # its own tasks and those of its sub-flows
        _ptr("subflows", e["use"]) + "/" for e in doc["flows"][fi]["stages"] if "use" in e
    )
    found = next(((at, t) for at, t in _tasks(doc) if t["id"] == task_id), None)
    if found is None or not found[0].startswith(prefixes):
        raise NotFound(f"No task '{task_id}' in flow '{flow}'")
    return found


def set_delegable(doc: Doc, a: Delegable) -> Patch:
    at, task = _task_of(doc, a.flow, a.task)
    if a.delegable:  # the default: the member goes
        return [{"op": "remove", "path": f"{at}/delegable"}] if "delegable" in task else []
    return [{"op": "add", "path": f"{at}/delegable", "value": False}]


def set_not_done_by(doc: Doc, a: NotDoneBy) -> Patch:
    at, task = _task_of(doc, a.flow, a.task)
    return _set(at, task, {"not_done_by": list(dict.fromkeys(a.steps))})


def set_draft_visibility(doc: Doc, a: DraftVisibility) -> Patch:
    at, task = _task_of(doc, a.flow, a.task)
    path = f"{at}/draft_visible_to"
    if a.visible_to == "holder":  # the default: the member goes
        return [{"op": "remove", "path": path}] if "draft_visible_to" in task else []
    return [{"op": "add", "path": path, "value": a.visible_to}]


def set_on_return(doc: Doc, a: OnReturn) -> Patch:
    at, task = _task_of(doc, a.flow, a.task)
    path = f"{at}/on_return"
    if a.opens_with == "previous_answers":  # the default: the member goes
        return [{"op": "remove", "path": path}] if "on_return" in task else []
    return [{"op": "add", "path": path, "value": a.opens_with}]


def set_holds_stage(doc: Doc, a: HoldsStage) -> Patch:
    at, task = _task_of(doc, a.flow, a.task)
    want = {} if a.holds_stage else {"holds_stage": False, "at_stage_end": a.at_stage_end}
    out: Patch = []
    for k, default in (("holds_stage", True), ("at_stage_end", "stay_open")):
        if (value := want.get(k, default)) != default:  # a default isn't written
            out.append({"op": "add", "path": f"{at}/{k}", "value": value})
        elif k in task:
            out.append({"op": "remove", "path": f"{at}/{k}"})
    return out


def _subflow(doc: Doc, key: str) -> str:
    if key not in doc.get("subflows", {}):
        raise NotFound(f"No sub-flow '{key}'")
    return _ptr("subflows", key)


def _subflow_users(doc: Doc, key: str) -> list[str]:
    """The flows that use sub-flow `key`, in order."""
    return [f["key"] for f in doc["flows"] if any(e.get("use") == key for e in f["stages"])]


def add_subflow(doc: Doc, a: NewSubflow) -> Patch:
    if a.key in doc.get("subflows", {}):
        raise Conflict(f"Sub-flow '{a.key}' already exists")
    value = {
        "name": a.name,
        "stages": [_subflow_stage(s) for s in a.stages],
    }
    if "subflows" in doc:
        return [{"op": "add", "path": _ptr("subflows", a.key), "value": value}]
    return [{"op": "add", "path": "/subflows", "value": {a.key: value}}]


def _subflow_stage(s: SubflowStage) -> Doc:
    return s.model_dump(exclude_none=True) | {"after": [_after(x) for x in s.after]}


def update_subflow(doc: Doc, a: SubflowChanges) -> Patch:
    at = _subflow(doc, a.key)
    patch: Patch = []
    if a.name is not None:
        patch.append({"op": "add", "path": f"{at}/name", "value": a.name})
    if a.stages is not None:
        value = [_subflow_stage(s) for s in a.stages]
        patch.append({"op": "add", "path": f"{at}/stages", "value": value})
    return patch


def remove_subflow(doc: Doc, a: SubflowRef) -> Patch:
    return [{"op": "remove", "path": _subflow(doc, a.key)}]


def _subflow_unused(_: Doc, after: Doc, a: SubflowRef) -> None:
    if a.key in after.get("subflows", {}):
        return
    if users := _subflow_users(after, a.key):
        raise Conflict(f"Sub-flow '{a.key}' is used by flows: {', '.join(users)}")


def use_subflow(doc: Doc, a: SubflowUseIn) -> Patch:
    fi = _flow(doc, a.flow)
    _subflow(doc, a.subflow)
    value = {"use": a.subflow, "key": a.key, "after": [_after(x) for x in a.after]}
    if a.if_not_met is not None:
        value["if_not_met"] = a.model_dump(exclude_none=True)["if_not_met"]
    return [{"op": "add", "path": _ptr("flows", fi, "stages", "-"), "value": value}]


def remove_subflow_use(doc: Doc, a: SubflowUseRef) -> Patch:
    fi = _flow(doc, a.flow)
    stages = doc["flows"][fi]["stages"]
    si = _index(stages, a.key, "stage")
    if "use" not in stages[si]:
        raise UnprocessableContent(f"'{a.key}' is a stage, not a sub-flow use: use remove_stage")
    return [{"op": "remove", "path": _ptr("flows", fi, "stages", si)}]


def _runs_after(doc: Doc, flow: str, key: str) -> list[str] | None:
    """The stages of `flow` that wait for its stage or use `key`, which it no longer has; None when
    nothing can: the flow is gone too, or `key` is there again."""
    stages = next((f["stages"] for f in doc["flows"] if f["key"] == flow), None)
    if stages is None or key in [s["key"] for s in stages]:
        return None
    return [
        f"stage '{s['key']}' runs after it" for s in stages if key in after_keys(s.get("after", []))
    ] + [
        f"step '{t['id']}' waits for it"  # issue 548
        for s in stages
        for t in waiting_steps(s)
        if key in after_keys(t["after"])
    ]


def _use_unused(_: Doc, after: Doc, a: SubflowUseRef) -> None:
    _must_be_unused(_runs_after(after, a.flow, a.key) or [], f"Sub-flow use '{a.key}'")


def set_after(doc: Doc, a: StageAfter | StageChanges) -> Patch:
    at = _stage(doc, a.flow, a.stage)
    if isinstance(a, StageAfter) and a.step is not None:  # issue 548
        stage = JsonPointer(at).resolve(doc)
        if a.step not in {t["id"] for t in tasks_in(stage.get("tasks"))}:
            raise NotFound(f"No task '{a.step}' among the steps of stage '{a.stage}'")
        at, _ = _task(doc, a.step)
    patch: Patch = []
    if a.after is not None:
        value = [_after(x) for x in a.after]
        patch.append({"op": "add", "path": f"{at}/after", "value": value})
    how = a.model_dump(exclude_none=True).get("if_not_met")
    if how is not None:
        patch.append({"op": "add", "path": f"{at}/if_not_met", "value": how})
    elif a.after == [] and "if_not_met" in JsonPointer(at).resolve(doc):  # nothing to fail
        patch.append({"op": "remove", "path": f"{at}/if_not_met"})
    return patch


def _after(entry: str | AfterStage | AfterStep | AfterAny | AfterAnyStage) -> Any:
    """An `after` entry as the draft holds it: what it needs only when it isn't the default."""
    if isinstance(entry, AfterAny | AfterAnyStage):
        some = {"any": [_after(x) for x in entry.any]}
        return some if entry.at_least == 1 else some | {"at_least": entry.at_least}
    if isinstance(entry, str):
        return entry
    if isinstance(entry, AfterStep) and entry.step is None and entry.outcome is not None:
        raise UnprocessableContent("An outcome is a step's: name the step too")
    value = entry.model_dump(exclude_defaults=True)
    return entry.stage if value.keys() == {"stage"} else value


def add_task(doc: Doc, a: TaskIn) -> Patch:
    value = a.task.model_dump(exclude_none=True)
    if a.after:  # issue 548
        value["after"] = [_after(x) for x in a.after]
    value |= a.model_dump(include={"if_not_met"}, exclude_none=True)
    return [{"op": "add", "path": _insert_at(doc, a.flow, a.stage, a.before), "value": value}]


def add_step(doc: Doc, a: StepIn) -> Patch:
    return [{"op": "add", "path": _insert_at(doc, a.flow, a.stage, a.before), "value": a.step}]


def update_task(doc: Doc, a: TaskChanges) -> Patch:
    at, task = _task(doc, a.task_id, steps=True)
    return _set(at, task, _unsaid(task, a.model_dump(exclude={"task_id"})))


def _unsaid(was: Doc, values: Doc) -> Doc:
    """New `values` for the task `was`, with what a task's own arguments can't say kept: the
    fallback of the same performer field (issue 488) and the shown fields marked unfilled."""
    old, new = was["performer"], values["performer"]
    if any(old.get(k) and old[k] == new.get(k) for k in ("from_field", "people_from_field")):
        new = old
    values = {**values, "performer": new}
    if "show_unfilled" in was:
        values["show_unfilled"] = [k for k in was["show_unfilled"] if k in values["show"]]
    return values


def move_task(doc: Doc, a: TaskMove) -> Patch:
    path, task = _task(doc, a.task_id, steps=True)
    if "/cleanup/" in path:  # issue 524: moved, it would run in every case, not when one closes
        raise UnprocessableContent(
            f"'{a.task_id}' is a clean-up step, which runs only when a case closes: change its"
            " order or its stage with set_cleanup"
        )
    if a.into is not None:
        return move_task_into(doc, a)
    out = _take(doc, a.task_id)
    at = _insert_at(jsonpatch.apply_patch(doc, out), a.flow, a.stage, a.before)
    return [*out, {"op": "add", "path": at, "value": task}]


def remove_task(doc: Doc, a: TaskRef) -> Patch:
    return _take(doc, a.task_id)


def _step_blocks(at: str, items: list[Doc]) -> Iterator[tuple[str, Doc]]:
    """(pointer, block) for every block of a sequence, nested ones included (#215)."""
    for i, item in enumerate(items):
        here = f"{at}/{i}"
        if "lanes" in item:
            yield here, item
            for li, lane in enumerate(item["lanes"]):
                yield from _step_blocks(f"{here}/lanes/{li}", lane)
        elif "branches" in item:
            yield here, item
            for bi, branch in enumerate(item["branches"]):
                yield from _step_blocks(f"{here}/branches/{bi}/steps", branch["steps"])
            yield from _step_blocks(f"{here}/otherwise", item.get("otherwise", []))
        elif "for_each" in item:  # issue 218
            yield here, item
            yield from _step_blocks(f"{here}/steps", item["steps"])


def _step_block(doc: Doc, flow: str, stage: str, key: str) -> tuple[str, Doc]:
    at = _stage(doc, flow, stage)
    tasks = JsonPointer(at).resolve(doc)["tasks"]
    found = next(((p, b) for p, b in _step_blocks(f"{at}/tasks", tasks) if b["key"] == key), None)
    if found is None:
        raise NotFound(f"No block '{key}' in stage '{stage}'")
    return found


def _place(doc: Doc, flow: str, stage: str, before: str | None, into: Into | None = None) -> str:
    """Where a new item goes: before `before` (a task or block, in `into`'s sequence when
    given), else at the end of that sequence or of the stage."""
    seq = f"{_stage(doc, flow, stage)}/tasks"
    if into is not None:
        at, block = _step_block(doc, flow, stage, into.block)
        if "lanes" in block:
            if into.lane is None or not 0 <= into.lane < len(block["lanes"]):
                raise NotFound(f"No lane {into.lane} in block '{into.block}'")
            seq = f"{at}/lanes/{into.lane}"
        elif "for_each" in block:  # issue 218: its one sequence
            seq = f"{at}/steps"
        elif into.otherwise:
            seq = f"{at}/otherwise"
            if "otherwise" not in block:  # an empty one: made by the first step put there
                return seq
        else:
            if into.branch is None or not 0 <= into.branch < len(block["branches"]):
                raise NotFound(f"No branch {into.branch} in decision '{into.block}'")
            seq = f"{at}/branches/{into.branch}/steps"
    if before is None:
        return f"{seq}/-"
    items = JsonPointer(seq).resolve(doc)
    for i, item in enumerate(items):
        if item.get("id") == before or item.get("key") == before:
            return f"{seq}/{i}"
    raise NotFound(f"No task or block '{before}' in that sequence of stage '{stage}'")


def _rule(when: dict[str, Any]) -> dict[str, Any]:
    try:
        return (
            TypeAdapter(Condition)
            .validate_python(when)
            .model_dump(mode="json", by_alias=True, exclude_none=True)
        )
    except ValidationError as e:
        raise UnprocessableContent(f"Not a rule: {e.errors()[0]['msg']}") from None


def _new(steps: Sequence[NewTask]) -> list[Doc]:
    return [t.model_dump(exclude_none=True) for t in steps]


def _insert(at: str, value: Any) -> Patch:
    """An add at `at`; an `/otherwise` that isn't there yet is made holding the value."""
    if at.endswith("/otherwise"):
        return [{"op": "add", "path": at, "value": [value]}]
    return [{"op": "add", "path": at, "value": value}]


def move_task_into(doc: Doc, a: TaskMove) -> Patch:
    _, task = _task(doc, a.task_id)
    out = _take(doc, a.task_id)
    at = _place(jsonpatch.apply_patch(doc, out), a.flow, a.stage, a.before, a.into)
    return [*out, *_insert(at, task)]


def add_decision(doc: Doc, a: DecisionIn) -> Patch:
    if not a.branches or any(not b.steps for b in a.branches):
        raise UnprocessableContent("A decision needs a branch, and each branch a step")
    value: Doc = {
        "key": a.key,
        "name": a.name,
        "mode": a.mode,
        "branches": [
            {"label": b.label, "when": _rule(b.when), "steps": _new(b.steps)} for b in a.branches
        ],
    }
    if a.otherwise:
        value["otherwise"] = _new(a.otherwise)
    return _insert(_place(doc, a.flow, a.stage, a.before), value)


def update_decision(doc: Doc, a: DecisionChanges) -> Patch:
    at, block = _step_block(doc, a.flow, a.stage, a.key)
    if "branches" not in block:
        kind = "for-each" if "for_each" in block else "parallel block"
        raise UnprocessableContent(f"'{a.key}' is a {kind}, not a decision")
    old = block["branches"]
    if not a.branches:
        raise UnprocessableContent("A decision needs a branch: remove it with remove_step_block")
    dropped = old[len(a.branches) :]
    if dropped and not a.confirmed:
        gone = [t["id"] for b in dropped for t in tasks_in(b["steps"])]
        raise UnprocessableContent(
            f"Leaving out branches removes their tasks ({', '.join(gone)}): ask the owner, then"
            " send confirmed: true"
        )
    branches = []
    for i, b in enumerate(a.branches):
        if b.steps is None:
            if i >= len(old):
                raise UnprocessableContent(f"Branch {i} is new: give its steps")
            steps = old[i]["steps"]
        elif i < len(old):
            raise UnprocessableContent(
                f"Branch {i} exists: send steps null to keep them, and move tasks with move_task"
            )
        elif not b.steps:
            raise UnprocessableContent(f"Branch {i} needs a step")
        else:
            steps = _new(b.steps)
        branches.append({"label": b.label, "when": _rule(b.when), "steps": steps})
    return [
        {"op": "add", "path": f"{at}/name", "value": a.name},
        {"op": "add", "path": f"{at}/mode", "value": a.mode},
        {"op": "add", "path": f"{at}/branches", "value": branches},
    ]


def add_parallel(doc: Doc, a: ParallelIn) -> Patch:
    if len(a.lanes) < 2 or any(not lane for lane in a.lanes):
        raise UnprocessableContent("A parallel block needs two lanes, each with a step")
    value = {"key": a.key, "lanes": [_new(lane) for lane in a.lanes]}
    return _insert(_place(doc, a.flow, a.stage, a.before), value)


def add_for_each(doc: Doc, a: ForEachIn) -> Patch:
    """Issue 218: a for-each block of new tasks over a list field."""
    if not a.steps:
        raise UnprocessableContent("A for-each needs a step")
    value = {"key": a.key, "for_each": a.field, "steps": _new(a.steps)}
    if a.order == "sequential":  # issue 262; parallel is the default, left out
        value["order"] = a.order
    if a.until:
        value["until"] = _rule(a.until)
    return _insert(_place(doc, a.flow, a.stage, a.before), value)


def add_lane(doc: Doc, a: LaneIn) -> Patch:
    at, block = _step_block(doc, a.flow, a.stage, a.block)
    if "for_each" in block:
        raise UnprocessableContent(f"'{a.block}' is a for-each: it has no lanes")
    if "lanes" not in block:
        raise UnprocessableContent(f"'{a.block}' is a decision: add a branch with update_decision")
    if not a.steps:
        raise UnprocessableContent("A lane needs a step")
    return [{"op": "add", "path": f"{at}/lanes/-", "value": _new(a.steps)}]


def remove_lane(doc: Doc, a: LaneRef) -> Patch:
    at, block = _step_block(doc, a.flow, a.stage, a.block)
    lanes = block.get("lanes")
    if lanes is None or not 0 <= a.lane < len(lanes):
        raise NotFound(f"No lane {a.lane} in block '{a.block}'")
    if lanes[a.lane] and not a.confirmed:
        gone = ", ".join(t["id"] for t in tasks_in(lanes[a.lane]))
        raise UnprocessableContent(
            f"The lane holds {gone}: ask the owner, then send confirmed: true"
        )
    if len(lanes) == 2:  # one lane left: the block becomes its steps
        return _splice(at, lanes[1 - a.lane])
    return [{"op": "remove", "path": f"{at}/lanes/{a.lane}"}]


def remove_step_block(doc: Doc, a: StepBlockRef) -> Patch:
    at, block = _step_block(doc, a.flow, a.stage, a.block)
    if not a.confirmed:
        raise UnprocessableContent("Ask the owner first, then send confirmed: true")
    if not a.keep_steps:
        return [{"op": "remove", "path": at}]
    if "lanes" in block:
        steps = [x for lane in block["lanes"] for x in lane]
    elif "for_each" in block:
        steps = list(block["steps"])
    else:
        steps = [x for b in block["branches"] for x in b["steps"]]
        steps += block.get("otherwise", [])
    return _splice(at, steps) if steps else [{"op": "remove", "path": at}]


class DoesntFit(UnprocessableContent):
    """Arguments a tool doesn't take, with the `shape` it does (issue 536)."""

    def __init__(self, detail: str, errors: list[FieldError], shape: str) -> None:
        super().__init__(detail, errors=errors)
        self.shape = shape


class BatchOp(NamedTuple):
    who: str
    """`op <index> (<tool>)`, as every refusal names it."""
    tool: "Tool"
    args: Any


def _batch_ops(a: Batch) -> list[BatchOp]:
    """The batch's edits with their arguments read; one that isn't an edit, or whose arguments
    don't fit, refuses the batch."""
    out = []
    for i, op in enumerate(a.ops):
        who = f"op {i} ({op.tool})"
        t = TOOLS.get(op.tool)
        if t is None:
            raise UnprocessableContent(f"{who}: no such tool")
        if t.edit is None or op.tool == "apply_batch":
            raise UnprocessableContent(f"{who}: can't be part of a batch: only edits can")
        try:
            args = t.args.model_validate({**op.args, "draft_sha256": a.draft_sha256})
        except ValidationError as e:
            errors = [
                FieldError(path=f"ops[{i}].args.{loc_to_path(x['loc'])}", message=x["msg"])
                for x in e.errors()
            ]
            raise DoesntFit(f"{who}: the arguments don't fit", errors, shape(t.args)) from None
        out.append(BatchOp(who, t, args))
    return out


@contextmanager
def _named_by(who: str) -> Iterator[None]:
    """A refusal inside, said of the batch's op `who`. Nothing is validated between the ops, so one
    may leave what another can't read (a step with no performer): a refusal too, never a crash."""
    try:
        yield
    except ApiError as e:
        raise UnprocessableContent(f"{who}: {e.detail}", errors=e.errors) from None
    except (KeyError, IndexError, TypeError, AttributeError):
        log.warning("batch %s couldn't read the draft the batch leaves", who, exc_info=True)
        raise UnprocessableContent(
            f"{who}: can't be done on what the batch's other ops leave; check those first"
        ) from None


def _batch_steps(doc: Doc, a: Batch) -> Iterator[tuple[BatchOp, Doc, Patch, Doc]]:
    """Each op with the working copy before it, its patch and the copy after it, which the next
    op edits. An op that is refused raises, named by its index."""
    work = doc
    for op in _batch_ops(a):
        with _named_by(op.who):
            assert op.tool.edit is not None
            patch = op.tool.edit(work, op.args)
            after = drafts._apply(work, patch)
        yield op, work, patch, after
        work = after


def apply_batch(doc: Doc, a: Batch) -> Patch:
    """Each op's own edit on a working copy; the patches concatenated. What a removal leaves in
    use is checked on the end result (issue 536). An op that doesn't fit or is refused aborts the
    batch, named by its 0-based index."""
    steps = list(_batch_steps(doc, a))
    after = steps[-1][3]
    for op, before, _, _ in steps:
        if op.tool.unused is not None:
            with _named_by(op.who):
                op.tool.unused(before, after, op.args)
    return [x for _, _, patch, _ in steps for x in patch]


TAKES_AWAY = ("remove_", "set_levels", "renumber_levels", "move_department")
"""Tools whose change chip a batch keeps: its label is the agent's own words."""


def explain_batch(doc: Doc, a: Batch) -> str:
    """What the batch takes away, in the words each op has on its own, and each op's own
    explanation, both read on the working copy just before its edit. A failing op stops the walk;
    apply_batch reports the error."""
    notes = []
    try:
        for given, (op, work, _, _) in zip(a.ops, _batch_steps(doc, a), strict=False):
            with _named_by(op.who):
                if given.tool.startswith(TAKES_AWAY):
                    notes.append(op.tool.summary(_named(work, op.args)))
                if op.tool.explain is not None and (said := op.tool.explain(work, op.args)):
                    notes.append(f"{op.who}: {said}")
    except ApiError:
        pass
    return "; ".join(notes)


def update_stage(doc: Doc, a: StageChanges) -> Patch:
    at = _stage(doc, a.flow, a.stage)
    if a.department is not None:
        _department(doc, a.department)
    values = {"name": a.name, "department": a.department, "sla_days": a.sla_days or None}
    values |= {"sla_count": a.sla_count}
    values |= {"short": a.short or None, "icon": a.icon or None}
    if a.run_if:
        values["run_if"] = _rule(a.run_if)
    patch: Patch = [
        {"op": "add", "path": f"{at}/{k}", "value": v} for k, v in values.items() if v is not None
    ]
    stage = JsonPointer(at).resolve(doc)
    cleared = {"run_if": a.run_if == {}, "short": a.short == "", "icon": a.icon == ""}
    cleared |= {"sla_days": a.sla_days == 0}
    patch += [
        {"op": "remove", "path": f"{at}/{k}"} for k, on in cleared.items() if on and k in stage
    ]
    return patch + set_after(doc, a)


def _watches(doc: Doc, flow: str, stage: str | None) -> str:
    """The stage (or flow) holding the watches."""
    return _stage(doc, flow, stage) if stage else _ptr("flows", _flow(doc, flow))


def _watch(doc: Doc, a: WatchChanges | WatchRef) -> tuple[str, Doc]:
    at = _watches(doc, a.flow, a.stage)
    found = JsonPointer(at).resolve(doc).get("watch", [])
    i = _index(found, a.key, "watch")
    return f"{at}/watch/{i}", found[i]


def _then(
    add_step: NewTask | None, notify: list[dict[str, Any]] | None, ends: str | None = None
) -> Doc:
    if sum(x is not None for x in (add_step, notify, ends)) != 1:
        raise UnprocessableContent("A watch does one thing: give add_step, notify or ends")
    if ends is not None:
        return {"close_case": True} if ends == "case" else {"end_stage": True}
    return {"add_step": _new([add_step])[0]} if add_step else {"notify": notify}


def add_watch(doc: Doc, a: NewWatch) -> Patch:
    at = _watches(doc, a.flow, a.stage)
    watch = {"key": a.key, "when": _rule(a.when), "then": _then(a.add_step, a.notify, a.ends)}
    watch |= {"repeat": True} if a.repeat else {}
    if "watch" in JsonPointer(at).resolve(doc):
        return [{"op": "add", "path": f"{at}/watch/-", "value": watch}]
    return [{"op": "add", "path": f"{at}/watch", "value": [watch]}]


def update_watch(doc: Doc, a: WatchChanges) -> Patch:
    at, watch = _watch(doc, a)
    new = dict(watch)
    if a.when is not None:
        new["when"] = _rule(a.when)
    if a.add_step is not None or a.notify is not None or a.ends is not None:
        new["then"] = _then(a.add_step, a.notify, a.ends)
    if a.repeat is not None:
        new.pop("repeat", None)
        new |= {"repeat": True} if a.repeat else {}
    return [{"op": "replace", "path": at, "value": new}]


def set_cleanup(doc: Doc, a: CleanupIn) -> Patch:
    """Issue 247: the stage's `cleanup`, replaced; no steps removes it. A step that stays keeps the
    deadline, documents, buttons, approval and condition it was given (issue 524)."""
    at = _stage(doc, a.flow, a.stage)
    stage = JsonPointer(at).resolve(doc)
    if a.steps:
        had = {t["id"]: t for t in stage.get("cleanup", [])}
        steps = []
        for t, new in zip(a.steps, _new(a.steps), strict=True):
            if (was := had.get(t.id)) is not None:  # a null takes off what it had
                gone = {k for k in type(t).model_fields if getattr(t, k) is None}
                new = {k: v for k, v in was.items() if k not in gone} | _unsaid(was, new)
            steps.append(new)
        return [{"op": "add", "path": f"{at}/cleanup", "value": steps}]
    return [{"op": "remove", "path": f"{at}/cleanup"}] if "cleanup" in stage else []


def remove_watch(doc: Doc, a: WatchRef) -> Patch:
    return [{"op": "remove", "path": _watch(doc, a)[0]}]


def explain_stage(doc: Doc, a: StageChanges) -> str:
    stage = JsonPointer(_stage(doc, a.flow, a.stage)).resolve(doc)
    if a.department is None or a.department == stage["department"]:
        return ""
    others = [
        f"{t['id']} ({t['performer']['department']} L{t['performer']['level']})"
        for t in tasks_in(stage_steps(stage))
        if t["performer"].get("department", a.department) != a.department
    ]
    if not others:
        return ""
    return "Tasks keep their performers; these name another department: " + ", ".join(others)


def remove_stage(doc: Doc, a: StageRef) -> Patch:
    return [{"op": "remove", "path": _stage(doc, a.flow, a.stage)}]


def _stage_unused(before: Doc, after: Doc, a: StageRef) -> None:
    blockers = _runs_after(after, a.flow, a.stage)
    if blockers is None:
        return
    mine = tasks_in(stage_steps(JsonPointer(_stage(before, a.flow, a.stage)).resolve(before)))
    held = set().union(*(_form_fields(before, k) for t in mine for k in policy.forms_of(t)))
    held -= _form_fields(after, after["flows"][_flow(after, a.flow)]["start"]["form"])
    for _, t in _tasks(after):
        held = held.difference(*(_form_fields(after, k) for k in policy.forms_of(t)))
    blockers += [
        f"task '{t['id']}' shows field '{f}', which only stage '{a.stage}' collects"
        for _, t in _tasks(after)
        for f in t.get("show", [])
        if f in held
    ]
    # a KPI's stages are checked against every flow's
    if a.stage not in {k for f in after["flows"] for k in _stage_keys(after, f)}:
        blockers += [
            f"KPI '{k['key']}' measures it"
            for k in after.get("kpis", [])
            if a.stage in (k.get("from"), k.get("to"))
        ]
    blockers += [f"{b} names it" for b in _blocks_naming(after, ("stage",), a.stage, a.flow)]
    _must_be_unused(blockers, f"Stage '{a.stage}'")


def remove_department(doc: Doc, a: DepartmentRef) -> Patch:
    return [{"op": "remove", "path": _department(doc, a.key)}]


def _department_unused(_: Doc, after: Doc, a: DepartmentRef) -> None:
    if not _ladder(after, a.key):
        _must_be_unused(_department_uses(after, a.key), f"Department '{a.key}'")


def set_show(doc: Doc, a: ShowIn) -> Patch:
    at, task = _task(doc, a.task_id)
    values: Doc = {"show": a.show, "show_unfilled": a.show_unfilled}
    if a.documents_from is not None:
        values["documents_from"] = a.documents_from or None
    return _set(at, task, values)


def set_performer(doc: Doc, a: PerformerIn) -> Patch:
    at, _ = _task(doc, a.task_id)
    return [{"op": "add", "path": f"{at}/performer", "value": a.performer.model_dump()}]


def renumber_levels(doc: Doc, a: Renumber) -> Patch:
    dept = _dept(doc, a.department)
    move: dict[int, int] = {}
    for m in a.mapping:
        if m.from_n in move:
            raise UnprocessableContent(f"Level {m.from_n} is moved twice")
        move[m.from_n] = m.to_n
    have = sorted(lv["n"] for lv in dept["levels"])
    if missing := sorted(set(move) - set(have)):
        raise UnprocessableContent(f"{a.department} has no level {missing[0]}")
    if bad := sorted(to for to in move.values() if not 1 <= to <= len(have)):
        raise UnprocessableContent(f"Level {bad[0]} is outside 1..{len(have)}")
    after = [move.get(n, n) for n in have]
    if len(set(after)) != len(after):
        raise UnprocessableContent("Two levels would get the same number")
    if after != sorted(after) and (found := _threshold_uses(doc, a.department)):
        raise UnprocessableContent(
            "These levels would change order, and a threshold (level n or above) wouldn't keep"
            " its meaning: " + "; ".join(found)
        )
    done = copy.deepcopy(doc)
    _renumber(done, a.department, move)
    moves = _renumbered_moves(doc, a.department, move)
    if moves != doc["org"].get("moves", []):
        done["org"]["moves"] = moves
    return jsonpatch.make_patch(doc, done).patch


def _org_place(department: str, level: int | None = None) -> Doc:
    return {"department": department, **({} if level is None else {"level": level})}


def _renumbered_moves(doc: Doc, key: str, move: dict[int, int]) -> list[Doc]:
    """The draft's org moves after renumbering `key` by `move` (issue 332): the people at each live
    level of `key` go to its new number. A move into `key` follows the renumbering; one that
    comes back to where it started is dropped (nothing moves)."""
    moves = copy.deepcopy(doc["org"].get("moves", []))
    for m in moves:
        whole = m["from"].get("level") is None
        if whole and key in (m["from"]["department"], m["to"]["department"]):
            raise UnprocessableContent(
                f"Every level of {m['from']['department']} moves to {m['to']['department']} at the"
                " same number: give the levels with move_department first, then renumber"
            )
    origin = {m["from"]["level"] for m in moves if m["from"]["department"] == key}
    for m in moves:
        if m["to"]["department"] == key:
            m["to"]["level"] = move.get(m["to"]["level"], m["to"]["level"])
    for lv in _dept(doc, key)["levels"]:
        n = lv["n"]
        if n not in origin and move.get(n, n) != n:  # its people are still at n
            moves.append({"from": _org_place(key, n), "to": _org_place(key, move[n])})
    return [m for m in moves if m["from"] != m["to"]]


def move_department(doc: Doc, a: DepartmentMove) -> Patch:
    """Org moves for a merge, split or replacement (issue 332): the people of department `from` (the
    live release's) go to `to` (the draft's) when the draft is published. Replaces any move the
    draft already has from `from`."""
    target = {lv["n"] for lv in _dept(doc, a.to)["levels"]}
    kept = [m for m in doc["org"].get("moves", []) if m["from"]["department"] != a.from_]
    if a.levels is None:
        if a.from_ == a.to:
            raise UnprocessableContent(f"Nothing moves: '{a.from_}' to itself")
        new = [{"from": _org_place(a.from_), "to": _org_place(a.to)}]
    else:
        new, seen = [], set()
        for lm in a.levels:
            if lm.from_n in seen:
                raise UnprocessableContent(f"Level {lm.from_n} is moved twice")
            seen.add(lm.from_n)
            if lm.to_n not in target:
                raise UnprocessableContent(f"{a.to} has no level {lm.to_n}")
            if a.from_ != a.to or lm.from_n != lm.to_n:
                new.append(
                    {"from": _org_place(a.from_, lm.from_n), "to": _org_place(a.to, lm.to_n)}
                )
        if not new:
            raise UnprocessableContent(f"Nothing moves: every level of '{a.from_}' stays")
    return [{"op": "add", "path": "/org/moves", "value": kept + new}]


def _threshold_uses(doc: Doc, key: str) -> list[str]:
    """Where department `key` is a threshold ("<key>:n", hidden_below_level or `or_above`), not a
    level that is simply named."""

    def has(entries: list[str] | None) -> bool:
        return any(e.partition(":")[0] == key and ":" in e for e in entries or [])

    def above(node: Any) -> bool:
        return any(at["department"] == key and at.get("or_above") for at in _level_refs(node))

    found = [f"task {t['id']}" for _, t in _tasks(doc) if above(t)]
    found += [
        f"flow {flow['key']} (who starts it or a policy)"
        for flow in doc["flows"]
        if above({k: v for k, v in flow.items() if k != "stages"})
    ]
    found += [
        f"field {fk} (who it may pick)"
        for fk, f in doc["fields"].items()
        if above(_picked_levels(f))
    ]
    for fk, form in doc.get("forms", {}).items():
        for sec in form["sections"]:
            below = sec.get("hidden_below_level")
            if (below and below["department"] == key) or has(sec.get("visible_to")):
                found.append(f"section '{sec['key']}' of form {fk}")
    found += [
        f"page '{p['key']}'"
        for p in doc.get("apps", {}).get("pages", [])
        if has(p.get("visible_to"))
    ]
    found += [
        f"menu item '{n['page']}'"
        for n in doc.get("apps", {}).get("nav", [])
        if has(n["visible_to"])
    ]
    found += [f"KPI '{k['key']}'" for k in doc.get("kpis", []) if has(k.get("visible_to"))]
    if any(at["department"] == key for at in _initiator_levels(doc)):
        found.append("a rule on the level of whoever started the case")
    return found


def _renumber(doc: Doc, key: str, move: dict[int, int]) -> None:
    def entries(found: list[str] | None) -> list[str] | None:
        out = []
        for entry in found or []:
            try:
                rule = audience.parse(entry)
            except ValueError:
                rule = None
            if rule is None or rule[0] != key or ":" not in entry or rule[1] not in move:
                out.append(entry)  # a plain "<dept>" is every level: it stays
            else:
                out.append(f"{key}:{move[rule[1]]}")
        return found and out

    for d in doc["org"]["departments"]:
        if d["key"] == key:
            for lv in d["levels"]:
                lv["n"] = move.get(lv["n"], lv["n"])
            d["levels"].sort(key=lambda lv: lv["n"])
    for f in doc["fields"].values():
        for e in picks.entries(f.get("pick_from")):
            if "department" in e:
                e.setdefault("level", 1)  # what an unset one means
    for at in _level_refs(doc):
        if at["department"] == key:
            at["level"] = move.get(at["level"], at["level"])
    sections = [sec for form in doc.get("forms", {}).values() for sec in form["sections"]]
    apps = doc.get("apps", {})
    for seen in [*sections, *apps.get("pages", []), *apps.get("nav", []), *doc.get("kpis", [])]:
        if "visible_to" in seen:
            seen["visible_to"] = entries(seen["visible_to"])
    for holder, at, _ in list(_rule_groups(doc)):
        if (n := _level_of(holder[at], key)) in move:
            holder[at] = f"{key}__L{move[n]}"


def explain_renumber(doc: Doc, a: Renumber) -> str:
    dept = _dept(doc, a.department)
    names = {lv["n"]: lv["name"] for lv in dept["levels"]}
    parts = []
    for m in a.mapping:
        if m.from_n == m.to_n:
            continue
        uses = _department_uses(doc, a.department, m.from_n)
        parts.append(
            f"{a.department}:{m.from_n} ({names.get(m.from_n, '?')}) becomes "
            f"{a.department}:{m.to_n}" + (f", used by {'; '.join(uses)}" if uses else ", not used")
        )
    return "; ".join(parts)


def explain_levels(doc: Doc, a: Levels) -> str:
    dept = _dept(doc, a.department)
    new = [lv.name for lv in a.levels]
    parts = []
    for n, name in enumerate(lv["name"] for lv in dept["levels"]):
        n += 1
        if n > len(new):  # set_levels refuses a removal while it is in use
            parts.append(f"{a.department}:{n} ({name}) removed")
            continue
        if new[n - 1] == name:
            continue
        change = f"renamed {new[n - 1]}"
        uses = _department_uses(doc, a.department, n)
        parts.append(
            f"{a.department}:{n} ({name}) {change}"
            + (f", used by {'; '.join(uses)}" if uses else ", not used")
        )
    return "; ".join(parts)


def set_skip_if(doc: Doc, a: SkipIf) -> Patch:
    at, task = _task(doc, a.task_id)
    return _set(at, task, {"skip_if": None if a.condition is None else _rule(a.condition)})


def set_routes(doc: Doc, a: Routes) -> Patch:
    at, task = _task(doc, a.task_id)
    buttons = [o["id"] for o in task.get("outcomes", [])]
    if buttons and any(r.outcome not in buttons for r in a.routes):  # issue 496
        raise UnprocessableContent(
            f"{a.task_id} has decision buttons, so each route follows one: set its `outcome` to"
            f" one of {', '.join(buttons)}. Where a button always leads is its `to` (set_outcomes)"
        )
    if not buttons and any(r.outcome is not None for r in a.routes):
        raise UnprocessableContent(
            f"{a.task_id} has no decision buttons: leave `outcome` null, or add them first with"
            " set_outcomes"
        )
    routes = [
        {"when": _rule(r.when), "to": r.to, "label": r.label}
        | ({"outcome": r.outcome} if r.outcome is not None else {})
        | ({"sets_status": r.sets_status} if r.sets_status is not None else {})
        for r in a.routes
    ]
    return _set(at, task, {"route": routes})


def set_outcomes(doc: Doc, a: Outcomes) -> Patch:
    at, task = _task(doc, a.task_id)
    kept_ids = {o.id for o in a.outcomes} or {None}  # no buttons: a route that follows none
    if any(r.get("outcome") not in kept_ids for r in task.get("route", [])):  # issue 496
        raise UnprocessableContent(
            f"{a.task_id} has routes that would follow none of these buttons: clear them first"
            " with set_routes, then set them again, each with the `outcome` it follows"
        )
    value = a.model_dump(exclude_none=True)["outcomes"]
    for given, o in zip(a.outcomes, value, strict=True):
        if not _reasons(given.reject_reasons):
            del o["reject_reasons"]
    kept = {o["id"]: o["sets_status"] for o in task.get("outcomes", []) if o.get("sets_status")}
    for o in value:  # an outcome that stays keeps the status it sets (#231)
        if o["id"] in kept:
            o["sets_status"] = kept[o["id"]]
    return _set(at, task, {"outcomes": value})  # none: the key goes


def _reasons(found: list[ReasonIn]) -> list[Doc]:
    for x in found:  # as zm_schema's Option (the strict schema can't say it)
        if not 1 <= len(x.id) <= 80 or not 1 <= len(x.label) <= 200:
            raise UnprocessableContent(
                "A reason needs an id of 1-80 and a label of 1-200 characters"
            )
    return [x.model_dump() for x in found]


def _same_steps(old: list[Doc], new: list[Doc]) -> dict[int, int]:
    """Each step of the `new` chain that is one of `old`, whose own deadline it keeps (issue 519).
    An approver there as often as before is matched in order, never by the place in the chain.
    One there more or less often is matched only when the steps before it, or after it, are
    unchanged, and only one old step fits."""
    was, now = ([policy.step_ids("", [link])[0] for link in chain] for chain in (old, new))
    found: dict[int, int] = {}
    for key in set(was) & set(now):
        at, to = ([i for i, k in enumerate(keys) if k == key] for keys in (was, now))
        if len(at) == len(to):
            found |= dict(zip(to, at, strict=True))
            continue
        for j in to:
            i = j + len(was) - len(now)
            fits = ({j} if was[: j + 1] == now[: j + 1] else set()) | (
                {i} if i >= 0 and was[i:] == now[j:] else set()
            )
            if len(fits) == 1:
                found[j] = fits.pop()
    return found


def chain_deadlines(doc: Doc, a: ApprovalChain) -> str:
    """The own deadlines, names and forms a new chain drops though their approver is still in it
    (issues 519 and 505)."""
    try:
        old = (_task(doc, a.task_id)[1].get("approval") or {}).get("chain") or []
    except ApiError:  # the edit says what is wrong
        return ""
    new = [_chain_step(c) for c in a.chain]
    kept = set(_same_steps(old, new).values())
    stay = {policy.step_ids("", [link])[0] for link in new}
    lost = [
        f"approval {i + 1} ({approver_words(link, {}, {})})"
        for i, link in enumerate(old)
        if link.get("sla") is not None and i not in kept and policy.step_ids("", [link])[0] in stay
    ]
    named = [  # issue 505
        f"approval {i + 1} ({link.get('name') or approver_words(link, {}, {})})"
        for i, link in enumerate(old)
        if (link.get("name") or link.get("form"))
        and i not in kept
        and policy.step_ids("", [link])[0] in stay
    ]
    said = [_dropped_deadlines(lost)] if lost else []
    if named:
        said.append(
            f"dropped the own name and form of {' and '.join(named)} in the old chain: give"
            " `name` and `form` again if a step should have them"
        )
    return "; ".join(said)


def _dropped_deadlines(lost: list[str]) -> str:
    return (
        f"dropped the own deadline of {' and '.join(lost)} in the old chain: set it again with"
        " set_sla if a step should have it"
    )


def set_approval_chain(doc: Doc, a: ApprovalChain) -> Patch:
    at, task = _task(doc, a.task_id)
    if a.chain:
        old = task.get("approval") or {}
        rest = {"task_id", "send_back_to", "reject_reasons", "on_reject", "if_all_barred"}
        value = a.model_dump(exclude=rest)
        value["chain"] = [_chain_step(c) for c in a.chain]
        chain = old.get("chain") or []
        named: set[int] = set()  # issue 505: one step keeps a name and a form, not two
        for new, was in sorted(_same_steps(chain, value["chain"]).items()):
            if chain[was].get("sla") is not None:
                value["chain"][new]["sla"] = chain[was]["sla"]
            kept = ("name", "form", "needed_by")
            for key in kept if was not in named else ():  # as told, else what it had
                if getattr(a.chain[new], key) is None and chain[was].get(key):
                    value["chain"][new][key] = chain[was][key]
            named.add(was)
        # written always: a draft still at schema v2 migrates at publish, and a missing key would
        # become `allow_self: true` there (#217); only the owner turns separation of duties off
        value["allow_self"] = bool(old.get("allow_self", False))
        if len(a.send_back_to) == 1:
            value["send_back_to"] = a.send_back_to[0]
        elif a.send_back_to:
            value["send_back_to"] = a.send_back_to
        if again := value.pop("if_reopened") or old.get("if_reopened"):
            value["if_reopened"] = again
        if sla := task.get("approval", {}).get("sla"):
            value["sla"] = sla  # replacing the chain keeps its SLA (#219)
        if sets := task.get("approval", {}).get("sets_status"):
            value["sets_status"] = sets  # and the statuses it sets (#231)
        barred = a.if_all_barred or old.get("if_all_barred")
        if barred and barred != "wait":  # issue 503: replacing the chain keeps it
            value["if_all_barred"] = barred
        if a.reject_reasons:
            value["reject_reasons"] = _reasons(a.reject_reasons)
        # written always, as `allow_self`: left out, it means `close_case` before schema v8
        ends = a.on_reject in ("reject_case", "close_case", "end_stage")
        value["on_reject"] = a.on_reject if ends else {"to": a.on_reject}
        return [{"op": "add", "path": f"{at}/approval", "value": value}]
    return [{"op": "remove", "path": f"{at}/approval"}] if "approval" in task else []


def _chain_step(c: ChainStep) -> Doc:
    """A chain link as the schema has it; issue 218's `mode` only when it isn't `one`."""
    level = {"department": c.department, "level": c.level, "or_above": c.or_above}
    step: Doc = {"approver": c.approver or level}
    if c.when is not None:
        step["when"] = _rule(c.when)
    if c.mode == "all":
        step |= {"mode": "all", "of": c.of}
    elif c.mode == "at_least":
        step |= {"mode": "at_least", "of": c.of, "k": c.k}
    return step | {k: v for k in ("name", "form", "needed_by") if (v := getattr(c, k))}


def _chain_words(c: ChainStep) -> str:
    who = f"{c.department} L{c.level}" + (" or above" if c.or_above else "")
    if c.approver:
        who = approver_words({"approver": c.approver}, {}, {})
    if c.mode == "all":
        who += f" (all {c.of})"
    elif c.mode == "at_least":
        who += f" ({c.k} of {c.of})"
    who += f" as '{c.name}'" if c.name else ""
    who += f" with form {c.form}" if c.form else ""
    who += f" before {' and '.join(c.needed_by)}" if c.needed_by else ""
    return who + (f" when {sandbox.rule_words(_rule(c.when), {}, {}, {})}" if c.when else "")


def _dated(doc: Doc) -> Doc:
    """`doc` with each SLA time's `from` written out (issue 514): one from before schema v7 counts
    from the step's opening where v7 counts from due."""
    try:
        return dated_slas(doc)
    except SchemaVersionError:  # as it is
        return doc


def _from_due(x: Any) -> Any:
    return {"from": "due", **x} if isinstance(x, dict) else x


def _sla_holder(doc: Doc, a: SlaIn) -> tuple[str, Doc, Doc]:
    """Where the SLA goes, what holds it, and the SLA it has now (a step of a chain without its own:
    the chain's, issue 519)."""
    at, task = _task(doc, a.task_id)
    if a.on == "task":
        if a.approval_step is not None:
            raise UnprocessableContent("approval_step goes with on: approval")
        return at, task, task.get("sla") or {}
    approval = task.get("approval")
    if approval is None:
        raise NotFound(f"Task {a.task_id} has no approval")
    at, shared = f"{at}/approval", approval.get("sla") or {}
    if a.approval_step is None:
        return at, approval, shared
    i, chain = a.approval_step - 1, approval["chain"]
    if not 0 <= i < len(chain):
        raise UnprocessableContent(
            f"The approval of {a.task_id} has {len(chain)} step(s): approval_step is 1 to"
            f" {len(chain)}"
        )
    if "approver" not in chain[i]:  # from before schema v3: a step held nothing else
        raise UnprocessableContent("Save this approval again with set_approval_chain first")
    own = chain[i].get("sla")
    return f"{at}/chain/{i}", chain[i], shared if own is None else own


def set_sla(doc: Doc, a: SlaIn) -> Patch:
    at, holder, now = _sla_holder(_dated(doc), a)
    if a.sla is not None:
        value = {k: v for k, v in {**now, **a.sla}.items() if v is not None}
        # `from` written always: a draft from before v7 would read a missing one as `created`
        if isinstance(value.get("escalate"), list):
            value["escalate"] = [_from_due(x) for x in value["escalate"]]
        if "on_breach" in value:
            value["on_breach"] = _from_due(value["on_breach"])
        return [{"op": "add", "path": f"{at}/sla", "value": value}]
    return [{"op": "remove", "path": f"{at}/sla"}] if "sla" in holder else []


_BREACH = {
    "close_case": "closes the case",
    "approve": "approves",
    "reject": "rejects",
    "send_back": "sends it back",
    "outcome": "answers",
    "end_stage": "ends the stage",
    "reject_case": "rejects the case",
}
_PARTS = {
    "due": "due date",
    "remind": "reminders",
    "escalate": "escalation",
    "on_breach": "action when late",
}


def _escalate_words(to: Any) -> str:
    if isinstance(to, str):
        return {
            "next_level": "the next level",
            "initiator": "the initiator",
            "performer": "whoever has it",
        }.get(to, "the holder's manager")
    if isinstance(to, models.DeptLevel):
        return f"{to.department} L{to.level}"
    if isinstance(to, models.RolePerformer):
        return f"role {to.role}"
    return f"the person in {to.from_field}"


def sla_words(doc: Doc, a: SlaIn) -> str:
    """The parts `set_sla` sets, in words (issue 514): "escalates 1 working day after due to …"."""
    if a.sla is None:
        return ""
    try:
        sla = models.Sla.model_validate({k: v for k, v in a.sla.items() if v is not None})
        now = _sla_holder(doc, a)[2]
    except (ValidationError, ApiError):  # the edit says what is wrong
        return ""
    working = a.sla.get("count", now.get("count")) == "working"

    def when(x: models.Reminder | models.Escalation | models.Breach) -> str:
        start = "due" if x.from_ == "due" else "it opens"
        own = x.count == "working" if x.count else working
        span = span_words(x.after or x.before or "", own)
        if not span:
            return f"when {start}"
        return f"{span} {'before' if x.after is None else 'after'} {start}"

    said = []
    if isinstance(sla.due, str):
        said.append(f"due {span_words(sla.due, working)} after it opens")
    elif sla.due is not None:
        said.append(f"due on {sla.due.field}")
    if "count" in a.sla:
        said.append("counts working days" if working else "counts calendar time")
    if sla.remind:
        said.append("reminds " + " and ".join(when(r) for r in sla.reminders))
    for e in sla.escalate:
        who = _escalate_words(e.to)
        if e.top_level_to is not None:
            who += f" (at the top level: {_escalate_words(e.top_level_to)})"
        if e.action == "notify":
            by = " by email" if e.channel == "email" else ""
            said.append(f"tells {who}{by} {when(e)}")
            continue
        how = "hands over" if e.action == "reassign" else "escalates"
        said.append(f"{how} {when(e)} to {who}")
    if (late := sla.on_breach) is not None:
        what = f" '{late.outcome}'" if late.outcome else f" to {late.to}" if late.to else ""
        why = f" ({late.reason})" if late.reason else ""
        said.append(f"{_BREACH[late.do]}{what} {when(late)}{why}")
    said += [f"no {name}" for k, name in _PARTS.items() if k in a.sla and not a.sla[k]]
    return "; ".join(said)


def _slot_section(doc: Doc, task: Doc, a: DocumentSlot) -> tuple[int | None, Doc]:
    """The form's section that gets the slot: (its index, it), or (None, the one to make)."""
    sections = _form(doc, task["form"])["sections"]
    if a.section is not None:
        found = [i for i, sec in enumerate(sections) if sec["key"] == a.section]
        if not found:
            raise UnprocessableContent(f"Form '{task['form']}' has no section '{a.section}'")
        return found[0], sections[found[0]]
    for i, sec in enumerate(sections):
        if (
            sec["title"] == "Documents"
            and not sec.get("visible_to")
            and not sec.get("hidden_below_level")
        ):
            return i, sec
    taken = {sec["key"] for sec in sections}
    key = next(
        k for k in ("documents", *(f"documents_{i}" for i in range(2, 99))) if k not in taken
    )
    return None, {"key": key, "title": "Documents", "rows": []}


def _own_form(doc: Doc, a: DocumentSlot) -> str:
    """The key of the form made for a task that has none (issue 536): the task's id if free."""
    if a.section is not None:
        raise UnprocessableContent(
            f"Task '{a.task_id}' has no form yet, so no section '{a.section}': leave section out"
        )
    forms = doc.get("forms", {})
    keys = (a.task_id, *(f"{a.task_id}_{n}" for n in range(2, 99)))
    return next(k for k in keys if k not in forms)


def add_document_slot(doc: Doc, a: DocumentSlot) -> Patch:
    path, task = _task(doc, a.task_id)
    rule = a.model_dump(include={"accept", "max_mb", "keep_versions", "min_files", "max_files"})
    rule = {k: v for k, v in rule.items() if v is not None}
    field = {"type": "document", "label": a.label, "required": a.required, "document": rule}
    if a.required_if:
        field["required_if"] = _rule(a.required_if)
    if task.get("form") is None:
        form = _own_form(doc, a)
        section = {"key": "documents", "title": "Documents", "rows": [[{"field": a.key}]]}
        return [
            *_new_field(doc, a.key, field),
            {"op": "add", "path": _ptr("forms", form), "value": {"sections": [section]}},
            {"op": "add", "path": f"{path}/form", "value": form},
        ]
    i, section = _slot_section(doc, task, a)
    if i is None:
        at = _ptr("forms", task["form"], "sections", "-")
        row = {"op": "add", "path": at, "value": {**section, "rows": [[{"field": a.key}]]}}
    else:
        at = _ptr("forms", task["form"], "sections", i, "rows", "-")
        row = {"op": "add", "path": at, "value": [{"field": a.key}]}
    return [*_new_field(doc, a.key, field), row]


def explain_document_slot(doc: Doc, a: DocumentSlot) -> str:
    _, task = _task(doc, a.task_id)
    if task.get("form") is None:
        return f"in section Documents of a new form {_own_form(doc, a)}, visible to everyone"
    _, section = _slot_section(doc, task, a)
    who = ", ".join(section.get("visible_to") or []) or "everyone"
    return f"in section {section['title']}, visible to {who}"


def update_document_slot(doc: Doc, a: DocumentSlotChanges) -> Patch:
    at = _field(doc, a.key)
    if doc["fields"][a.key]["type"] != "document":
        raise UnprocessableContent(f"Field '{a.key}' is not a document slot")
    values = a.model_dump(exclude={"key"})
    return [
        {
            "op": "add",
            "path": f"{at}/{k if k in ('label', 'required') else 'document/' + k}",
            "value": v,
        }
        for k, v in values.items()
        if v is not None
    ]


def _field_rules(a: NewField | FieldChanges) -> Doc:
    """A field's checks and rules (issue 221) as the draft holds them; null ones as None."""
    return {
        "validate": a.validate_ or None,
        "visible_if": _rule(a.visible_if) if a.visible_if else None,
        "required_if": _rule(a.required_if) if a.required_if else None,
    }


PICKS = {"lookup", "options_from", "pick_from"}  # `_picks_from` writes these
LOOKUP_KEYS = ("source", "show", "fills", "allow_self")


def _picks_from(a: NewField | FieldChanges) -> Doc:
    """A field's lookup and list options (S3-56), and who it may pick (issue 508), as the draft
    holds them; unset ones as None."""
    lookup = a.lookup or {}
    if unknown := sorted(set(lookup) - set(LOOKUP_KEYS)):
        raise UnprocessableContent(
            f"Field {a.key}: lookup has unknown keys {unknown}; allowed: {list(LOOKUP_KEYS)}"
        )
    out: Doc = {k: lookup.get(k) or None for k in LOOKUP_KEYS}
    out["options_from"] = a.options_from or None
    out["pick_from"] = a.pick_from or None
    for k, v in out.items():  # each part's shape, as the schema reads it, before it is written
        if v is None:
            continue
        try:  # strict: `"allow_self": "no"` would be written as that text
            TypeAdapter(FieldDef.model_fields[k].annotation).validate_python(v, strict=True)
        except ValidationError as e:
            # a source is a list's or a flow's: what is wrong with the one it is closer to
            tries: dict[str, list[str]] = {}
            for x in e.errors():
                tag = x["loc"][0] if x["loc"] and str(x["loc"][0])[:1].isupper() else ""
                at = loc_to_path(x["loc"])
                tries.setdefault(str(tag), []).append(
                    x["msg"] if at == "$" else f"{at}: {x['msg']}"
                )
            said = "; ".join(min(tries.values(), key=len))
            raise UnprocessableContent(f"Field {a.key}: {k} is malformed: {said}") from e
    return out


def _unit_said(a: NewField | FieldChanges) -> str:
    """A field's unit in its change's words, " (unit: sq ft)"; "" without one (issue 339)."""
    return f" (unit: {unit_words(a.unit)})" if a.unit else ""


def add_field(doc: Doc, a: NewField) -> Patch:
    field = a.model_dump(exclude={"key", "validate_", "visible_if", "required_if", *PICKS})
    field |= _field_rules(a)
    # S3-56: checked by the draft's validation; unset ones not written
    field |= {k: v for k, v in _picks_from(a).items() if v is not None}
    for empty in (
        *("options", "template_rows", "seed_from", "default_from", "formula", "help", "unit"),
        *_field_rules(a),
    ):
        if not field[empty]:
            del field[empty]
    if a.on_conflict == "refuse":  # as unset
        del field["on_conflict"]
    return _new_field(doc, a.key, field)


def _list(doc: Doc, key: str) -> str:
    return _ptr("lists", _index(doc.get("lists", []), key, "List"))


def add_list(doc: Doc, a: NewList) -> Patch:
    """A data list (S3-56): its columns; its rows are the client admin's to keep."""
    if any(x["key"] == a.key for x in doc.get("lists", [])):
        raise Conflict(f"List '{a.key}' already exists")
    value = a.model_dump(mode="json")
    if "lists" in doc:
        return [{"op": "add", "path": "/lists/-", "value": value}]
    return [{"op": "add", "path": "/lists", "value": [value]}]


def update_list(doc: Doc, a: NewList) -> Patch:
    """A list's label and columns, all of them; its rows keep their values."""
    return [{"op": "replace", "path": _list(doc, a.key), "value": a.model_dump(mode="json")}]


def update_field(doc: Doc, a: FieldChanges) -> Patch:
    values = a.model_dump(exclude={"key", "validate_", "visible_if", "required_if", *PICKS})
    for unset in ("seed_from", "formula", "help", "unit"):  # "" = none: removed, never empty
        values[unset] = values[unset] or None
    if a.on_conflict == "refuse":  # as unset
        values["on_conflict"] = None
    return _set(_field(doc, a.key), doc["fields"][a.key], values | _field_rules(a) | _picks_from(a))


def explain_field(doc: Doc, a: FieldChanges) -> str:
    """The pages a field's new label shows on (issue 469), and a limit on who may be picked that
    goes (issue 508): null clears it without a word."""
    field = doc.get("fields", {}).get(a.key)
    if field is None:
        return ""
    notes = ["anyone may be picked now"] if field.get("pick_from") and not a.pick_from else []
    if field["label"] != a.label:
        shown = _blocks_naming(doc, page_names.FIELDS, a.key) + _blocks_drawing(doc, a.key)
        if shown:
            notes.append(f"its new label shows in: {', '.join(shown)}")
    return "; ".join(notes)


def remove_field(doc: Doc, a: FieldRef) -> Patch:
    """Hides it from new forms (S2-25): the key and every stored value stay, so it is safe for
    fields running cases have filled."""
    return [{"op": "add", "path": f"{_field(doc, a.key)}/hidden", "value": True}]


def _field_unused(_: Doc, after: Doc, a: FieldRef) -> None:
    if used := _field_uses(after, a.key):
        raise Conflict(f"Field '{a.key}' is used by: {', '.join(used)}")


def arrange_form(doc: Doc, a: FormLayout) -> Patch:
    for section in a.sections:
        _no_empty_audience(section.visible_to, f"Section {section.key}")
    value = a.model_dump(include={"sections"}, exclude_none=True)
    return [{"op": "add", "path": _ptr("forms", a.form), "value": value}]


def remove_form(doc: Doc, a: FormToRemove) -> Patch:
    _form(doc, a.form)
    return [{"op": "remove", "path": _ptr("forms", a.form)}]


def _form_unused(_: Doc, after: Doc, a: FormToRemove) -> None:
    if a.form in after.get("forms", {}):
        return
    if users := _task_forms(after).get(a.form):
        raise UnprocessableContent(f"Form '{a.form}' is still used by: {users}")


# ponytail: these take a draft's `apps.pages`/`nav` and a page's `regions` as there (every
# template has them); without them a change is refused as "the patch doesn't apply".
def _no_empty_audience(visible_to: list[str] | None, what: str) -> None:
    # an empty list would be dropped as "no rule" (everyone): refuse it rather than widen access
    if visible_to == []:
        raise UnprocessableContent(f"{what}: visible_to can't be empty; null shows it to everyone")


def set_page(doc: Doc, a: PageIn) -> Patch:
    _no_empty_audience(a.visible_to, f"Page {a.key}")
    values = a.model_dump(exclude={"key", "tabs"})
    values["tabs"] = [t.model_dump(exclude_none=True) for t in a.tabs or []]
    if a.key not in [p["key"] for p in doc.get("apps", {}).get("pages", [])]:
        page = {"key": a.key, **{k: v for k, v in values.items() if v}, "regions": {}}
        return [{"op": "add", "path": "/apps/pages/-", "value": page}]
    i, page = _page(doc, a.key)
    return _set(_ptr("apps", "pages", i), page, values)


LISTS_FIRST_FLOW = frozenset(
    {"case_table", "case_search", "kpi_strip", "case_chart", "trend_chart", "welcome_hero"}
)
"""Blocks that show the release's first flow when they name none, whatever their page is about."""


def _of_its_page(doc: Doc, page: Mapping[str, Any], block: str, props: dict[str, Any]) -> Any:
    """The props of a block of the page: on the vendors' page a list that names no flow is of
    vendors, and says so (issue 750)."""
    named = block not in LISTS_FIRST_FLOW or props.get("flow") is not None
    if named or not page.get("flow") or len(doc["flows"]) < 2:
        return props
    return {**props, "flow": page["flow"]}


def place_block(doc: Doc, a: NewBlock) -> Patch:
    i, page = _page(doc, a.page)
    placed = [*page.get("regions", {}).get(a.region, [])]
    at = len(placed) if a.index is None else a.index
    if not 0 <= at <= len(placed):
        raise NotFound(f"No position {a.index} in region '{a.region}' of page '{a.page}'")
    placed.insert(at, {"block": a.block, "props": _of_its_page(doc, page, a.block, a.props)})
    return [{"op": "add", "path": _ptr("apps", "pages", i, "regions", a.region), "value": placed}]


def update_block(doc: Doc, a: BlockProps) -> Patch:
    path, (_, page) = _block(doc, a), _page(doc, a.page)
    props = _of_its_page(doc, page, page["regions"][a.region][a.index]["block"], a.props)
    return [{"op": "add", "path": f"{path}/props", "value": props}]


def remove_block(doc: Doc, a: BlockAt) -> Patch:
    return [{"op": "remove", "path": _block(doc, a)}]


def remove_page(doc: Doc, a: PageToRemove) -> Patch:
    i, _ = _page(doc, a.page)
    return [{"op": "remove", "path": _ptr("apps", "pages", i)}]


def _page_unused(_: Doc, after: Doc, a: PageToRemove) -> None:
    apps = after["apps"]
    if a.page in [p["key"] for p in apps["pages"]]:
        return
    items = [f"menu item '{n['label']}'" for n in apps.get("nav", []) if n["page"] == a.page]
    _must_be_unused(items, f"Page '{a.page}'")


def add_nav_item(doc: Doc, a: NavItemAt) -> Patch:
    menu = doc.get("apps", {}).get("nav", [])
    at = len(menu) if a.index is None else a.index
    if not 0 <= at <= len(menu):
        raise NotFound(f"No position {a.index} in the menu of {len(menu)} items")
    _no_empty_audience(a.visible_to, f"Menu item {a.page}")
    item = {
        "page": a.page,
        "label": a.label,
        **({"icon": a.icon} if a.icon else {}),
        "visible_to": ["*"] if a.visible_to is None else a.visible_to,
    }
    return [{"op": "add", "path": _ptr("apps", "nav", at), "value": item}]


def remove_nav_item(doc: Doc, a: NavRef) -> Patch:
    found = [i for i, n in enumerate(doc.get("apps", {}).get("nav", [])) if n["page"] == a.page]
    if not found:
        raise NotFound(f"No menu item for page '{a.page}'")
    return [{"op": "remove", "path": _ptr("apps", "nav", i)} for i in reversed(found)]


def set_nav(doc: Doc, a: Nav) -> Patch:
    items = [i.model_dump(exclude_none=True) for i in a.items]
    return [{"op": "add", "path": "/apps/nav", "value": items}]


# --- #351: a flow's pages and a department's page, from the templates' recipes -------------------

CARDS_UP_TO = 8  # stages: a flow with more is a table (configure.md's list page recipe)
SHORT_TYPES = frozenset(
    {"text", "number", "currency", "percent", "date", "select", "yes_no", "user"}
)
"""Start fields short enough for a list column or the case header."""
LIST_TABS = [
    {"kind": "open_cases", "label": "Active"},
    {"kind": "awaiting_me"},
    {"kind": "done", "label": "Completed"},
    {"kind": "rejected", "label": "Rejected"},
    {"kind": "closed", "label": "Closed"},
]


def _start_fields(doc: Doc, flow: Doc) -> list[str]:
    """The flow's start form fields of a short type, in form order."""
    form = doc.get("forms", {}).get(flow.get("start", {}).get("form"), {})
    ids = [c["field"] for s in form.get("sections", []) for r in s["rows"] for c in r]
    fields = doc.get("fields", {})
    return [i for i in dict.fromkeys(ids) if fields.get(i, {}).get("type") in SHORT_TYPES]


def _free_key(doc: Doc, *wanted: str, adding: Collection[str] = ()) -> str:
    """The first of `wanted` that is a page key the draft doesn't have, nor `adding` (keys the
    same patch adds before it); the last one numbered."""
    taken = {p["key"] for p in doc.get("apps", {}).get("pages", [])} | set(adding)
    ok = [w for w in wanted if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", w)]
    for w in ok:
        if w not in taken:
            return w
    base = ok[-1] if ok else "page"
    return next(f"{base}_{n}" for n in range(2, 1000) if f"{base}_{n}" not in taken)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _list_pages(doc: Doc, flow: str) -> list[str]:
    """Keys of the pages listing all of `flow`'s cases (#350's `flow_list_page`)."""
    first = doc["flows"][0]["key"] if doc.get("flows") else None
    return [
        p["key"]
        for p in doc.get("apps", {}).get("pages", [])
        if p.get("department") is None
        and any(
            b.get("block") == "case_table"
            and b.get("props", {}).get("flow", first) == flow
            and b.get("props", {}).get("stages") is None  # `[]` shows no case (#370)
            for r in p.get("regions", {}).values()
            for b in r
        )
    ]


def object_views(doc: Doc, flow_key: str) -> Patch:
    """What `flow_key` lacks of its list page (a case_table of all its cases), the nav item to it
    and its case page. Its first case page (the one the app opens) is repaired: filled when it
    has no block, else given a case_header above its blocks and the steps, comments and
    corrections it has no place for (issue 539). Other pages it has are kept as they are. Props as
    matrix-retail's Sites and Site pages."""
    fi = _flow(doc, flow_key)
    flow = doc["flows"][fi]
    apps = doc.get("apps", {})
    pages, nav = apps.get("pages", []), apps.get("nav", [])
    shown = _start_fields(doc, flow)
    title = next((f for f in shown if doc["fields"][f]["type"] == "text"), None)
    others = [f for f in shown if f != title]
    noun = _slug(flow.get("case_label", "")) or _slug(flow_key)
    plural = plural_label(flow) if flow.get("case_label") else f"{flow_key}s"
    patch: Patch = []
    added: list[str] = []  # page keys this patch adds, so a later one can't take them (#371 review)
    lists = _list_pages(doc, flow_key)
    if not lists:
        key = _free_key(doc, f"{noun}s", f"{flow_key}_list")
        added.append(key)
        table: Doc = {
            "flow": flow_key,
            "columns": ["code", title or "title", *others[:1], "stage", "status", "open_tasks"],
            "tabs": copy.deepcopy(LIST_TABS),
        }
        if len(flat_stages(doc, flow)) <= CARDS_UP_TO:
            table |= {"view": "cards", "subtitle_fields": others[:1]}
        # `flow` set: remove_flow takes the page along
        main = [{"block": "case_table", "props": table}]
        page = {"key": key, "layout": "standard", "flow": flow_key, "regions": {"main": main}}
        patch.append({"op": "add", "path": "/apps/pages/-", "value": page})
        lists = [key]
    if not {n["page"] for n in nav} & set(lists):
        # after the last item opening a page that isn't a department's: lists come before those
        plain = {p["key"] for p in pages if p.get("department") is None} | {lists[0]}
        at = max((i + 1 for i, n in enumerate(nav) if n["page"] in plain), default=len(nav))
        icon = flow.get("icon") or DEFAULT_FLOW_ICON
        item = {"page": lists[0], "label": plural, "icon": icon, "visible_to": ["*"]}
        patch.append({"op": "add", "path": _ptr("apps", "nav", at), "value": item})
    header: Doc = {"fields": others[:2]}
    if title is not None:
        header = {"title_field": title, **header}
    regions: Doc = {
        "header": [{"block": "case_header", "props": header}],
        "overview": [{"block": "case_fields"}],
        "tasks": [{"block": "case_tasks"}],
        # every comment, step comments included, after the step is submitted too; a mention's
        # notice opens it (issue 470)
        "activity": [{"block": "case_comments"}],
    }
    # the page the app opens for the flow: its first case page (Shell's casePageFor)
    at = next(
        (i for i, p in enumerate(pages) if p.get("layout") == "case" and p.get("flow") == flow_key),
        None,
    )
    if at is None:
        key = _free_key(doc, noun, f"{flow_key}_case", adding=added)
        page = {"key": key, "layout": "case", "flow": flow_key, "regions": regions}
        patch.append({"op": "add", "path": "/apps/pages/-", "value": page})
    else:
        # an empty case page drew a blank screen (issue 350 comment): fill it, or put what it lacks
        # around the blocks it has
        placed = pages[at].get("regions") or {}
        on = _ptr("apps", "pages", at, "regions")
        if not any(placed.values()):
            return [*patch, {"op": "add", "path": on, "value": regions}]
        if not _has_case_header(pages[at]):
            top = [*regions["header"], *(placed.get("header") or [])]
            patch.append({"op": "add", "path": f"{on}/header", "value": top})
        has = {b["block"] for blocks in placed.values() for b in blocks}
        wanted = {"tasks": "case_tasks", "activity": "case_comments"}
        if flow.get("correct_by"):
            wanted["overview"] = "case_fields"
        for region, block in wanted.items():
            if block not in has:
                value = [*(placed.get(region) or []), {"block": block}]
                patch.append({"op": "add", "path": f"{on}/{region}", "value": value})
    return patch


def _has_case_header(page: Doc) -> bool:
    header = (page.get("regions") or {}).get("header") or []
    return any(isinstance(b, dict) and b.get("block") == "case_header" for b in header)


def with_object_views(doc: Doc, patch: Patch) -> Patch:
    """`patch`, then the pages of each flow it adds: one change, so one undo takes them all."""
    after = jsonpatch.apply_patch(doc, patch)
    had = {f["key"] for f in doc.get("flows", [])}
    for flow in [f["key"] for f in after["flows"] if f["key"] not in had]:
        views = object_views(after, flow)
        after = jsonpatch.apply_patch(after, views)
        patch = [*patch, *views]
    return patch


def add_object_views(doc: Doc, a: FlowRef) -> Patch:
    return object_views(doc, a.flow)


def add_department_page(doc: Doc, a: DepartmentRef) -> Patch:
    """The department page recipe (configure.md): a kpi_strip of its stages, the team's tasks and
    a case_table of its stages, the stage pipeline; and the nav item, visible to it. Over the
    first flow it owns stages in. Kept as it is when it has both."""
    depts = doc["org"]["departments"]
    di = _index(depts, a.key, "department")
    dept = depts[di]
    owned = [
        (f["key"], [s["key"] for s in flat_stages(doc, f) if s.get("department") == a.key])
        for f in doc["flows"]
    ]
    flow, stages = next(((f, st) for f, st in owned if st), (None, []))
    if flow is None:
        raise UnprocessableContent(f"Department '{a.key}' owns no stage: its page has no cases")
    apps = doc.get("apps", {})
    own = [p["key"] for p in apps.get("pages", []) if p.get("department") == a.key]
    patch: Patch = []
    if not own:
        tiles = [{"kind": "in_stage", "stage": st} for st in stages[:3]]
        tiles.append({"kind": "awaiting_me"})
        if len(tiles) < 3:
            tiles.append({"kind": "overdue"})
        page = {
            "key": _free_key(doc, a.key, f"{_slug(a.key)}_page", "department"),
            "layout": "standard",
            "department": a.key,
            "regions": {
                "hero": [{"block": "kpi_strip", "props": {"flow": flow, "tiles": tiles}}],
                "main": [
                    {"block": "task_inbox", "props": {"scope": "team"}},
                ],
                "aside": [{"block": "stage_pipeline", "props": {"flow": flow}}],
                # across the page: beside the aside its columns are squeezed (issue 731)
                "below": [{"block": "case_table", "props": {"flow": flow, "stages": stages}}],
            },
        }
        patch.append({"op": "add", "path": "/apps/pages/-", "value": page})
        own = [page["key"]]
    if not {n["page"] for n in apps.get("nav", [])} & set(own):
        # the icon of the first of its stages that has one: what the department does
        icons = [
            s["icon"]
            for s in flat_stages(doc, doc["flows"][_flow(doc, flow)])
            if s.get("icon") and s.get("department") == a.key
        ]
        item = {
            "page": own[0],
            "label": dept["name"],
            "icon": icons[0] if icons else "users",
            "visible_to": [a.key],
        }
        patch.append({"op": "add", "path": "/apps/nav/-", "value": item})
    return patch


# --- reads ---------------------------------------------------------------------------------------


async def _draft(ctx: ClientContext) -> tuple[Doc, str]:
    """The draft (or the caller's working copy) and the sha256 an edit names to say it read it."""
    if ctx.working is not None:
        return await ctx.working.read()
    async with ctx.db.connect() as conn:
        return await drafts.read(conn)


def overview(doc: Doc) -> Doc:
    """The pages without their blocks and the menu, first so that a cut overview still names
    them; departments, every flow's stages and tasks, and the fields. get_page, get_task and
    get_form then open them."""

    uses = _role_uses(doc)
    return {
        "pages": [
            {k: v for k, v in p.items() if k != "regions"}
            for p in doc.get("apps", {}).get("pages", [])
        ],
        "nav": doc.get("apps", {}).get("nav", []),
        "kpis": doc.get("kpis", []),
        "kpi_scope": doc.get("kpi_scope", "viewer"),
        "lists": doc.get("lists", []),
        "departments": [
            {"key": d["key"], "name": d["name"], "levels": [lv["name"] for lv in d["levels"]]}
            for d in doc["org"]["departments"]
        ],
        "regions": doc["org"].get("regions", []),
        # as they apply: an unset one shows what it stands for (issue 538)
        "calendar": Calendar().model_dump() | (doc["org"].get("calendar") or {}),
        "locale": DEFAULT_LOCALE.model_dump() | (doc["org"].get("locale") or {}),
        "roles": [{**r, "used_by": uses.get(r["key"], [])} for r in doc["org"].get("roles", [])],
        "org_moves": doc["org"].get("moves", []),
        "flows": [
            {
                "key": f["key"],
                "name": f["name"],
                "case_label": f["case_label"],
                # update_flow sets all of these: shown as they are, or a rename re-picks them
                "case_label_plural": plural_label(f),
                "icon": flow_icon(f),
                "case_code": f["case_code"]["pattern"],
                **({"business_code": of} if (of := f["case_code"].get("field")) else {}),
                "starters": [
                    f"{p['department']} L{p['level']}{'+' if p.get('or_above') else ''}"
                    if "department" in p
                    else json.dumps(p, separators=(",", ":"))
                    for p in f["start"]["performers"]
                ],
                "stages": [
                    {"use": s["use"], "key": s["key"], "after": s.get("after", [])}
                    | ({"if_not_met": s["if_not_met"]} if "if_not_met" in s else {})
                    if "use" in s
                    else _stage_brief(s)
                    for s in f["stages"]
                ],
            }
            for f in doc["flows"]
        ],
        "subflows": [
            {
                "key": k,
                "name": sub["name"],
                "used_by": _subflow_users(doc, k),
                "stages": [_stage_brief(s) for s in sub["stages"]],
            }
            for k, sub in doc.get("subflows", {}).items()
        ],
        "fields": {
            k: {x: f[x] for x in ("type", "label", "hidden") if x in f}
            for k, f in doc.get("fields", {}).items()
        },
        "forms": {
            k: [
                {
                    "key": s["key"],
                    **{x: s[x] for x in ("visible_to", "hidden_below_level") if x in s},
                }
                for s in form["sections"]
            ]
            for k, form in sorted(doc.get("forms", {}).items())
        },
        "rules": {
            k: {
                "name": t["name"],
                "inputs": t["inputs"],
                "outputs": [o["key"] for o in t["outputs"]],
                **({"hit": t["hit"], "into": t["into"]} if t.get("into") else {}),
                "rows": len(t["rows"]),
                "used_at": rule_tables.uses(doc, k),
            }
            for k, t in sorted(doc.get("rules", {}).items())
        },
    }


def _approval_holders(t: Doc) -> list[Doc]:
    """What may hold a deadline of the task's approval: the approval, and each step (issue 519)."""
    approval = t.get("approval") or {}
    return [approval, *approval.get("chain", [])]


def brief(t: Doc) -> Doc:
    parts = [
        f"appr:{len(t['approval']['chain'])}" if "approval" in t else "",
        f"out:{len(t['outcomes'])}" if t.get("outcomes") else "",
        "skip" if "skip_if" in t else "",
        "route" if t.get("route") else "",
        "sla" if t.get("sla") or any(x.get("sla") for x in _approval_holders(t)) else "",
        "" if t.get("holds_stage", True) else f"side:{t.get('at_stage_end', 'stay_open')}",
    ]
    waits = {k: t[k] for k in ("after", "if_not_met") if t.get(k)}  # issue 548
    flags = ",".join(p for p in parts if p)
    more = {"rule": t["rule"]} if "rule" in t else {}  # a rule step (#228)
    more |= waits | ({"flags": flags} if flags else {})
    return {"id": t["id"], "name": t["name"], **more}


def _stage_brief(s: Doc) -> Doc:
    return {
        "key": s["key"],
        "name": s["name"],
        "department": s["department"],
        "after": s.get("after", []),
        **({"if_not_met": s["if_not_met"]} if "if_not_met" in s else {}),
        "tasks": _items_brief(s["tasks"]),
        **({"cleanup": [brief(t) for t in s["cleanup"]]} if s.get("cleanup") else {}),
    }


def _items_brief(items: list[Doc]) -> list[Doc]:
    """A sequence as the overview shows it: tasks by id and name, blocks with their steps."""
    out: list[Doc] = []
    for i in items:
        if "lanes" in i:
            out.append({"parallel": i["key"], "lanes": [_items_brief(x) for x in i["lanes"]]})
        elif "for_each" in i:  # issue 218
            each = {"for_each": i["for_each"], "key": i["key"], "steps": _items_brief(i["steps"])}
            out.append(each | {k: i[k] for k in ("order", "until") if k in i})  # issue 262
        elif "branches" in i:
            out.append(
                {
                    "decision": i["key"],
                    "name": i["name"],
                    "mode": i.get("mode", "first"),
                    "branches": [
                        {"label": b["label"], "when": b["when"], "steps": _items_brief(b["steps"])}
                        for b in i["branches"]
                    ],
                    "otherwise": _items_brief(i.get("otherwise", [])),
                }
            )
        elif "parallel" in i:
            out.append({"parallel": [brief(t) for t in i["parallel"]]})
        else:
            out.append(brief(i))
    return out


def _ok(summary: str, data: Any, **more: Any) -> Result:
    return {"ok": True, "summary": summary, "data": data, **more}


async def get_overview(ctx: ClientContext, _: NoArgs) -> Result:
    doc, sha = await _draft(ctx)
    more = {} if ctx.working else {"procedure": procedure.named()}
    return _ok("The draft", overview(doc), draft_sha256=sha, **more)


async def get_procedure(_ctx: ClientContext, _: NoArgs) -> Result:
    said = f"The setup procedure, version {procedure.version()}"
    return {"ok": True, "summary": said, "version": procedure.version(), "text": procedure.text()}


async def get_task(ctx: ClientContext, a: TaskRef) -> Result:
    doc, sha = await _draft(ctx)
    return _ok(f"Task {a.task_id}", _task(_dated(doc), a.task_id, steps=True)[1], draft_sha256=sha)


async def get_rule_table(ctx: ClientContext, a: RuleTableRef) -> Result:
    doc, sha = await _draft(ctx)
    table = doc.get("rules", {}).get(a.key)
    if table is None:
        raise NotFound(f"No rule table '{a.key}' in the draft")
    return _ok(f"Rule table {a.key}", table, draft_sha256=sha)


async def get_flow(ctx: ClientContext, a: FlowName) -> Result:
    doc, sha = await _draft(ctx)
    return _ok(f"Flow {a.flow}", _dated(doc)["flows"][_flow(doc, a.flow)], draft_sha256=sha)


async def list_overwritten(ctx: ClientContext, _: NoArgs) -> Result:
    async with ctx.db.connect() as conn:
        found = await overwritten.listed(conn)
    said = (
        f"{len(found)} places where one step replaced another's answer"
        if found
        else ("No step has replaced another's answer in the client's cases")
    )
    return _ok(said, [x.model_dump(mode="json") for x in found])


async def list_changes(ctx: ClientContext, a: ChangeCount) -> Result:
    async with ctx.db.connect() as conn:
        found = await drafts.changes(conn, a.limit)
    keep = {"id", "at", "tool", "summary", "author_owner_id", "conversation_id", "undoes"}
    return _ok("Changes, newest first", [c.model_dump(mode="json", include=keep) for c in found])


class By(NamedTuple):
    """Where a call comes from: a console conversation, or an outside assistant (`mcp`)."""

    conversation: UUID | None = None
    via: str | None = None

    def tool(self, name: str) -> str:
        """How the change log names the tool."""
        return f"{self.via}:{name}" if self.via else name


SCRIPT = By()  # neither: the demo's reset


async def undo_change(ctx: ClientContext, author: UUID, a: Undo, by: By) -> Result:
    change = await drafts.undo(
        ctx,
        author,
        own_only=True,
        change_id=a.change_id,
        conversation_id=by.conversation,
        via=by.via,
    )
    return {
        "ok": True,
        "summary": change.summary,
        "draft_sha256": change.after_sha256,
        "change_id": change.id,
    }


NEEDS_OWNER = "Another client's release can only be read by an owner"


async def _release_of(ctx: ClientContext, client: str, version: int) -> Doc:
    if ctx.sources is None:
        raise Forbidden(NEEDS_OWNER)
    return await ctx.sources.release(client, version)


async def _template_of(ctx: ClientContext, key: str) -> tuple[Doc, bool]:
    """A template's workflow, and whether it is another client's (a saved one)."""
    found = {t.key: t.workflow for t in templates.load_templates()}
    if key in found:
        return found[key], False
    if ctx.sources is not None:
        for row in await ctx.sources.templates():
            if row.key == key:
                return row.workflow, True
    raise NotFound(f"No template '{key}'")


async def reset_draft(ctx: ClientContext, author: UUID, a: ResetDraft, by: By = SCRIPT) -> Result:
    if not a.confirmed:
        raise Conflict(
            "This replaces the whole draft. Ask the owner, then call again with confirmed: true"
            " (undo_change restores it)"
        )
    s = a.source
    other = True
    if s.template is not None:
        src, other = await _template_of(ctx, s.template)
        summary = f"Reset the draft to template {s.template}"
    else:
        assert s.client is not None and s.version is not None
        src = await _release_of(ctx, s.client, s.version)
        summary = f"Reset the draft: copied from {s.client} v{s.version}"
    async with ctx.db.connect() as conn:
        published = await releases.published_fields(conn)
    current = (await _draft(ctx))[0]
    doc, notes = fragments.reset_doc(src, current, published, keep_look=other)
    if notes:
        summary += "; " + "; ".join(notes)
    change = await drafts.apply_change(
        ctx,
        author,
        by.tool("reset_draft"),
        [{"op": "replace", "path": "", "value": doc}],
        summary,
        by.conversation,
        draft_sha256=a.draft_sha256,
    )
    if change is None:
        return {"ok": True, "summary": "Nothing changed"}
    diff = _diff_data(await drafts.diff_vs_live(ctx))
    return {
        "ok": True,
        "summary": summary,
        "draft_sha256": change.after_sha256,
        "change_id": change.id,
        "diff": diff,
    }


async def import_fragment(ctx: ClientContext, author: UUID, a: ImportFragment, by: By) -> Result:
    s = a.source
    draft = (await _draft(ctx))[0]
    if s.draft:
        src, name = draft, "this draft"
    elif s.template is not None:
        src, name = (await _template_of(ctx, s.template))[0], f"template {s.template}"
    else:
        assert s.client is not None and s.version is not None
        src, name = await _release_of(ctx, s.client, s.version), f"{s.client} v{s.version}"
    src = _dated(src)  # its SLAs keep their timing in a draft of another schema version
    what = f"flow {a.pick.flow}" if a.pick.flow else f"stage {a.pick.stage.key}"  # type: ignore[union-attr]
    first = fragments.plan(draft, src, a.pick, a.into, a.prefix, _taken_names(draft))
    detail = "added " + (", ".join(first.added) if first.added else "nothing else")
    if first.remaps:
        detail += "; renamed " + ", ".join(f"{k}→{v}" for k, v in first.remaps.items())
    if first.dropped:
        detail += "; dropped: " + ", ".join(first.dropped)
    detail += _import_names(draft, drafts._apply(draft, first.patch))
    summary = f"Imported {what} from {name} into {a.into.flow}: {detail}"

    def edit(doc: Doc) -> Patch:
        source = src if s.draft is False else doc
        found = fragments.plan(doc, source, a.pick, a.into, a.prefix, _taken_names(doc)).patch
        _import_names(doc, drafts._apply(doc, found))  # again: the draft may have changed since
        return with_object_views(doc, found)  # #351: a flow comes with its pages

    change = await drafts.apply_change(
        ctx,
        author,
        by.tool("import_fragment"),
        edit,
        summary,
        by.conversation,
        draft_sha256=a.draft_sha256,
    )
    if change is None:
        return {"ok": True, "summary": "Nothing changed"}
    return {
        "ok": True,
        "summary": summary,
        "draft_sha256": change.after_sha256,
        "change_id": change.id,
    }


async def get_form(ctx: ClientContext, a: FormRef) -> Result:
    doc, sha = await _draft(ctx)
    form = _form(doc, a.form)
    used = {c["field"] for s in form["sections"] for row in s["rows"] for c in row}
    fields = {k: f for k, f in doc.get("fields", {}).items() if k in used}
    return _ok(f"Form {a.form}", {"form": form, "fields": fields}, draft_sha256=sha)


async def get_page(ctx: ClientContext, a: PageRef) -> Result:
    doc, sha = await _draft(ctx)
    return _ok(f"Page {a.page}", _page(doc, a.page)[1], draft_sha256=sha)


UNITS_FOR = ["number", "computed"]  # issue 339: the types a `unit` goes on


def unit_words(unit: str) -> str:
    """A unit as a change's words say it: `sq_ft` → "sq ft" (issue 339)."""
    return unit.replace("_", " ")


async def list_field_types(_ctx: ClientContext, _: NoArgs) -> Result:
    types = [{"type": t, "v1_renders": t in drafts.FILLABLE} for t in get_args(FieldType)]
    units = [{"unit": u, "reads": unit_words(u)} for u in get_args(Unit)]
    return _ok("Field types", {"types": types, "units": units, "units_for": UNITS_FOR})


async def list_connectors(ctx: ClientContext, _: NoArgs) -> Result:
    async with ctx.db.connect() as conn:
        found = await connections.listed(conn)
    return _ok(
        "Connectors",
        {
            "connectors": {k: asdict(c) for k, c in CONNECTORS.items()},
            "input": "a field filled before the step as {field: <key>}, or a literal, in whose text"
            " {{<key>}} puts that field's value. A field written as text (every one of `email` and"
            " `pdf_letter`, and any {{<key>}}) must be `required`, and no checklist or line_items",
            "on_error": "{to: <task of the stage>}: where the case goes when the data is refused;"
            " null: it waits for the client admin under Needs attention",
            "connections": [
                {
                    "key": c.key,
                    "used_by": c.used_by,
                    "set_up": c.host is not None,
                    "test": None if c.test is None else "ok" if c.test.ok else c.test.said,
                }
                for c in found
            ],
        },
    )


async def list_templates(ctx: ClientContext, _: NoArgs) -> Result:
    """The templates the owner is offered (#439): Blank first and marked default; test-only ones
    are left out (`reset_draft` still takes them by key)."""
    rows = [
        templates.TemplateRow(t.key, t.name, "disk", t.workflow) for t in templates.load_templates()
    ]
    if ctx.sources is not None:
        rows += await ctx.sources.templates()
    found = []
    for row in templates.offered(rows):
        source = f"{row.source_client} v{row.source_version}" if row.source_client else None
        default = row.origin == "disk" and row.key == templates.DEFAULT_TEMPLATE
        found.append(
            {"key": row.key, "name": row.name, "origin": row.origin, "source": source}
            | ({"default": True} if default else {})
        )
    return _ok("Templates", found)


def _newest(versions: Doc) -> Doc:
    """A block's newest manifest: a page names no version, and the shell draws the newest."""
    return max(versions.values(), key=lambda m: m["version"])


def _goes_in(block: str) -> Doc:
    """`{layout: [region]}`: where a page takes the block, by each layout's `allowed_blocks`, as
    validation reads them (a manifest's own `regions` name no layout, and only its version's)."""
    return {
        name: found
        for name, layout in catalogue.load()["layouts"].items()
        if (found := [r["key"] for r in layout["regions"] if block in r["allowed_blocks"]])
    }


async def list_brand_assets(ctx: ClientContext, _: NoArgs) -> Result:
    doc, sha = await _draft(ctx)
    brand = (doc.get("apps") or {}).get("brand") or {}
    found = {
        "logo": brand.get("logo") is not None,
        "mark": brand.get("mark") is not None,
        "images": [{"key": i["key"], "alt": i["alt"]} for i in brand.get("images", [])],
    }
    return _ok("Brand assets", found, draft_sha256=sha)


async def list_layouts(_ctx: ClientContext, _: NoArgs) -> Result:
    return _ok("Layouts", list(catalogue.load()["layouts"].values()))


@cache
def recipes() -> str:
    """The prompt's Pages section: how blocks go together into a page. It comes with the blocks,
    since an outside assistant's client cuts the server's instructions long before it."""
    prompt = (Path(__file__).parents[1] / "prompts" / "configure.md").read_text()
    return prompt.partition("\n## Pages\n")[2].partition("\n## ")[0].strip()


async def list_blocks(_ctx: ClientContext, _: NoArgs) -> Result:
    found = [
        {
            "name": name,
            "versions": sorted(m["version"] for m in versions.values()),
            "description": _newest(versions)["description"],
            "goes_in": _goes_in(name),
        }
        for name, versions in catalogue.load()["blocks"].items()
    ]
    return _ok("Blocks", found, recipes=recipes())


async def get_block_manifest(_ctx: ClientContext, a: BlockName) -> Result:
    versions = catalogue.load()["blocks"].get(a.block)
    if not versions:
        raise NotFound(f"No block '{a.block}'")
    manifest = {k: v for k, v in _newest(versions).items() if k != "regions"}
    return _ok(f"Block {a.block}", {**manifest, "goes_in": _goes_in(a.block)})


def _upgraded(doc: Doc) -> Doc:
    """A draft of an older schema as it would upgrade; one that can't, as it is."""
    try:
        return upgrade(doc)
    except (SchemaVersionError, ValueError, TypeError):
        return doc


def _open_items(doc: Doc) -> list[Doc]:
    """The brief's open items (#352), to ask the owner in one message."""
    brief = doc.get("brief")
    items = brief.get("items") if isinstance(brief, dict) else None
    return [
        {k: i.get(k) for k in ("id", "part", "ask")}
        | ({"said": i["answer"]} if i.get("answer") else {})
        for i in (items if isinstance(items, list) else [])
        if isinstance(i, dict) and i.get("state", "open") == "open"
    ]


def _session(doc: Doc) -> Doc:
    """Issue 229: where the guided setup is, from the saved brief; and the procedure it follows."""
    found = session(doc)
    items = doc.get("brief", {}).get("items", []) if isinstance(doc.get("brief"), dict) else []
    later = [
        {k: i.get(k) for k in ("id", "part", "ask", "answer")}
        for i in (items if isinstance(items, list) else [])
        if isinstance(i, dict) and i.get("state") == "later"
    ]
    off = "Nobody was asked what a case is about: this draft isn't from the blank template"
    note = {} if found.guided else {"note": f"The guided questions are off. {off}"}
    return {
        "session": {**found.as_dict(), "guided": found.guided, "later": later, **note},
        "procedure": procedure.named(),
    }


def _next(doc: Doc) -> Doc | None:
    """What a save leaves to ask next (issue 689); None for a client nobody guides, or when every
    part is settled."""
    found, asks = to_ask(doc)
    if not found.guided or found.part is None or not asks:
        return None
    return {"part": ROUNDS[found.part], "left": len(asks), "ask": asks[0].as_dict()}


def _in_short(found: Sequence[checks.Check]) -> list[Doc]:
    """The gaps by rule, while the brief is still being settled: building comes after."""
    out: dict[str, Doc] = {}
    for c in found:
        one = out.setdefault(
            c.gap.rule,
            {"rule": c.gap.rule, "phase": c.phase, "stops": c.stops, "count": 0, "first": ""},
        )
        one["count"] += 1
        one["first"] = one["first"] or c.gap.message
    return list(out.values())


def _brief_changes(doc: Doc, a: BriefItems) -> str:
    """The words a new answer takes the place of: the change log keeps them, and who did it."""
    had = {i["id"]: i for i in doc.get("brief", {}).get("items", [])}
    was = [
        f"{i.id} was {words[:80]!r}"
        for i in a.items
        if (words := str(had.get(i.id, {}).get("answer") or "")) and words != (i.answer or "")
    ]
    return "; ".join(was)


def _open_part(found: Doc) -> str:
    n, part = next((n, p) for n, p in enumerate(found["parts"], 1) if p["state"] == "open")
    said = f"Setup is at round {n} of {len(found['parts'])}, {part['title']}"
    asks = len(found["ask"])
    if not asks:
        return said
    return f"{said}: ask its {asks} questions (`session.ask`), at most five in a message"


SCRIPTS = 40
"""At most this many of `next_steps`' scripts at once: a site lifecycle has over a hundred paths,
and all their skeletons ran to 70,000 characters on every call."""


async def next_steps(ctx: ClientContext, _: NoArgs) -> Result:
    """#353: the phase to work on, every phase's gaps, and the brief's open items to ask. What
    each gap stops is decided as Publish and Release decide it (issue 539, `zm_api.checks`)."""
    doc, sha = await _draft(ctx)
    found = await checks.of_draft(ctx, doc, sha)
    doc = _upgraded(doc)
    errors = sum(c.stop("publish") for c in found)
    later = sum(c.stop("release") for c in found) - errors
    phase, ask = current_phase(found), _open_items(doc)
    before_release = min((c.phase for c in found if c.stop("release")), default=None)
    if not found:
        summary = "Nothing is missing"
    else:
        summary = f"{len(found)} things missing, {errors} of them stopping Publish"
        summary += f" and {later} more stopping Release to client" if later else ""
    if phase is not None:
        summary += f"; work on phase {phase}, {PHASES[phase - 1]}"
    elif before_release is not None:
        summary += (
            f"; Release to client waits for phase {before_release}, {PHASES[before_release - 1]}"
        )
    if ask:
        summary += f"; ask the owner {len(ask)} open questions in one message"
    told = card(doc, ctx.client.name) if ctx.working is None else None
    out: Result = {
        "ok": True,
        "summary": summary,
        **({"card": told} if told else {}),
        "phase": phase,
        "release_phase": before_release,
        "phases": phases(found),
        "ask": ask,
        "gaps": [c.as_dict() for c in found],
        "draft_sha256": sha,
    }
    if ctx.working is None:  # a client admin changes a flow, and sets no client up
        out |= _session(doc)
        if out["session"]["part"] and out["session"]["guided"]:
            out["summary"] = f"{_open_part(out['session'])}. Then: {summary}"
            out["gaps"] = _in_short(found)  # building, and proving, come after the questions
            return out
        # no run is recorded on a client admin's copy
        # #354: a skeleton script per path not proved yet, to fill in and run
        left = {c.gap.name for c in found if c.gap.rule == "paths_proved"}
        try:
            out["scripts"] = [p.as_dict() for p in paths.paths(doc) if p.id in left][:SCRIPTS]
        except (AttributeError, KeyError, TypeError, ValueError):
            out["scripts"] = []
    return out


async def validate_draft(ctx: ClientContext, _: NoArgs) -> Result:
    errors = await drafts.validate_draft(ctx)
    doc, sha = await _draft(ctx)
    gaps = [c.as_dict() for c in await checks.of_draft(ctx, doc, sha)]
    if not errors:
        out: Result = {"ok": True, "summary": "The draft is valid", "gaps": gaps}
        # advice: a watch no stage can set off (issue 249), what the draft is missing (#350)
        if warnings := await drafts.draft_warnings(ctx):
            out["warnings"] = [w.model_dump() for w in warnings]
        return out
    found = [e.model_dump() for e in errors]
    summary = f"{len(errors)} problems in the draft"
    return {"ok": False, "summary": summary, "errors": found, "gaps": gaps}


def _diff_data(found: drafts.DraftDiff) -> Doc:
    """The diff as a tool returns it: a draft too big for one result loses the lists of keys, then
    the last lines of each group, which says how many. Measured as it is sent: JSON writes a letter
    that isn't ASCII as six characters."""
    data, keep = found.model_dump(), draft_diff.MAX_LINES
    while keep and len(json.dumps(data)) > MAX_DATA:
        data = {"groups": [g.shorter(keep).model_dump() for g in found.groups]}
        keep //= 2
    return data


async def diff_vs_live(ctx: ClientContext, _: NoArgs) -> Result:
    found = await drafts.diff_vs_live(ctx)
    summary = "The draft against the live release" if found.groups else "Nothing would change"
    return _ok(summary, _diff_data(found))


class FlowToRead(_Args):
    flow: str


class CaseScript(_Args):
    flow: str
    script: sandbox.Script


NO_SANDBOX = sandbox.UNSET


async def _compiled_draft(ctx: ClientContext) -> tuple[Doc, Any, Doc, str]:
    """The draft compiled as Publish compiles it (published fields, migration decisions), with
    the draft and its sha256 read in the same statement: a proof (#354) names the draft that ran,
    even when an edit lands while the sandbox runs it (#372 review)."""
    from zm_api import decisions, publish  # publish imports drafts, which these tools use

    async with ctx.db.connect() as conn:
        draft, sha = await drafts.read(conn)
        published = await releases.published_fields(conn)
        decided = await decisions.load(conn)
    wf, release = publish._compile(ctx.client.slug, draft, published, decided)
    return wf.model_dump(mode="json", by_alias=True, exclude_unset=True), release, draft, sha


async def _compiled(ctx: ClientContext) -> tuple[Doc, Any]:
    """The draft compiled as Publish compiles it."""
    workflow, release, _, _ = await _compiled_draft(ctx)
    return workflow, release


async def check_publish(ctx: ClientContext, _: NoArgs) -> Result:
    _, release = await _compiled(ctx)
    try:
        messages = await sandbox.check_release(ctx.client.slug, release)
    except sandbox.Unavailable as e:
        return {"ok": False, "summary": str(e)}
    if not messages:
        return {"ok": True, "summary": "The process engine takes the draft"}
    found = [m.model_dump() for m in messages]
    return {"ok": False, "summary": "The process engine refused the draft", "engine": found}


async def _record(
    ctx: ClientContext,
    doc: Doc,
    sha: str,
    kind: str,
    flow: str | None,
    script: Any,
    took: list[str],
    ok: bool,
    release: Any,
) -> None:
    """A proof record (#354): the run and the path ids it took, on the draft `doc` it ran."""
    now = process.digest(doc)
    async with ctx.db.begin() as conn:
        await drafts.record_check(
            conn, sha, kind, flow, script, took, ok, None, release.digest(), now
        )


async def simulate_case(ctx: ClientContext, a: CaseScript) -> Result:
    workflow, release, doc, sha = await _compiled_draft(ctx)
    engine = sandbox.client()
    if engine is None:
        return {"ok": False, "summary": NO_SANDBOX}
    script = a.script.model_dump()
    try:
        trace = await sandbox.simulate(engine, ctx.client.slug, workflow, release, a.flow, a.script)
    except BadRequest:
        # it proved nothing
        await _record(ctx, doc, sha, "simulate", a.flow, script, [], False, release)
        raise
    finally:
        await engine.aclose()
    took = paths.taken(doc, sandbox.run_of(a.flow, trace))
    await _record(ctx, doc, sha, "simulate", a.flow, script, took, True, release)
    return _ok(
        f"A case of '{a.flow}' walked on the sandbox", {**trace.model_dump(), "proved": took}
    )


async def test_rule_table(ctx: ClientContext, a: RuleTableTry) -> Result:
    _, release, doc, sha = await _compiled_draft(ctx)
    if a.key not in doc.get("rules", {}):
        raise NotFound(f"No rule table '{a.key}' in the draft")
    inputs = doc["rules"][a.key].get("inputs", [])
    # #389: a misspelled input would be null, so the default row would match and look tested
    if unknown := [k for k in a.values if k not in inputs]:
        said = ", ".join(f"'{k}'" for k in unknown)
        raise UnprocessableContent(
            f"values: {said} isn't an input of rule table '{a.key}' ({', '.join(inputs)})"
        )
    engine = sandbox.client()
    if engine is None:
        return {"ok": False, "summary": NO_SANDBOX}
    try:
        people = {rule_tables.INITIATOR, *rule_tables.person_inputs(doc)}
        found = await sandbox.test_rule(
            engine, ctx.client.slug, release, a.key, a.values, people, doc["rules"][a.key]
        )
    finally:
        await engine.aclose()
    wf = migrate(doc, draft=True)
    left = rule_tables.gaps(wf.rules[a.key], wf.fields, wf.org)
    rows = [m["row"] for m in found["rows"]] if "rows" in found else [found["row"]]
    rows = [n for n in rows if n]
    took = [f"rule:{a.key}:{n}" for n in rows]
    script = {"key": a.key, "values": a.values}
    await _record(ctx, doc, sha, "rule_test", None, script, took, True, release)
    said = f"Row {rows[0]} matched" if len(rows) == 1 else "No row matched"
    if len(rows) > 1:
        said = f"Rows {', '.join(map(str, rows))} matched"
    if not rows and (ask := wf.rules[a.key].ask):
        above = " or above" if ask.or_above else ""
        said += f": the case waits for {ask.department} L{ask.level}{above}"
    said += f" in rule table '{a.key}'"
    if "result" in found:  # issue 557
        said += f": {wf.rules[a.key].into} gets {found['result']}"
    if left is None:  # `uncovered` is null: not known, rather than none
        said += f"; {rule_tables.UNCHECKED}"
    return _ok(said, {**found, "uncovered": left, "proved": took})


async def test_condition(ctx: ClientContext, a: ConditionTry) -> Result:
    """#214: what a rule says on sample values, and each of its leaves' answer as the reason."""
    doc = (await _draft(ctx))[0]
    fields = doc.get("fields", {})
    rule = TypeAdapter(Condition).validate_python(_rule(a.condition))
    for leaf in leaves(rule):
        for name in fields_of(leaf):
            _field(doc, name)
        if isinstance(leaf, FieldLeaf):
            key, name = tested(leaf)
            f = fields[name]
            ids = None if f.get("options_from") else [o["id"] for o in f.get("options") or []]
            bad = op_problem(leaf, f["type"]) or (
                "value",
                value_problem(leaf, f["type"] if key == "field" else "number", ids),
            )
            if bad[1]:
                raise UnprocessableContent(f"Not a rule on '{name}': {bad[1]}")
            if with_field := getattr(leaf.value, "field", None):
                mine, other = (FieldDef.model_validate(x) for x in (f, fields[with_field]))
                ftype = mine.type if key == "field" else "number"
                if said := pair_problem(ftype, mine, with_field, other):
                    raise UnprocessableContent(f"Not a rule on '{name}': {said}")
    types = {k: f["type"] for k, f in fields.items()}
    given = {k: v for k, v in a.values.items() if v is not None}
    for leaf in leaves(rule):  # issue 493: a person's place, as the groups the rule reads
        if isinstance(leaf, PersonRule) and not isinstance(leaf.person, str):
            by_field = isinstance(leaf.person, PersonField)
            key = leaf.person.field if isinstance(leaf.person, PersonField) else leaf.person.did
            if isinstance(who := given.get(key) if by_field else given.pop(key, None), dict):
                given[person_name(leaf)] = sandbox.place_groups(who)
    for k in given.keys() - fields.keys():  # a misspelled field would answer as one not filled
        if "__" not in k and not k.endswith(("_groups", "_outcome", "_result")):
            raise UnprocessableContent(f"values: no field '{k}' in the draft")
    # a value no form could hold (text in a number) would answer "no", as if the rule said so;
    # a document or a user is only ever tested for being there
    held = {k: v for k, v in given.items() if types.get(k, "user") not in ("document", "user")}
    country = locale_of(doc).country
    zone = timezone_of(doc)
    props = {k: field_schema(k, FieldDef.model_validate(fields[k]), country, zone) for k in held}
    schema = {"type": "object", "properties": {k: v for k, v in props.items() if v is not None}}
    if errors := [FieldError(**e) for e in submission_errors(schema, held)]:
        at = errors[0].path.lstrip("/")
        said = f"{at}: {errors[0].message}"
        if types[at.split("/")[0]] == "line_items":  # the total itself is an easy mistake
            said += ' (a list of rows: [{"label": "a", "amount": 1}])'
        raise UnprocessableContent(f"The values don't fit the rule: {said}", errors=errors)
    limits = doc.get("limits") or {}  # issue 494: as published, unless `values` has a case's own
    for key in limits_of(rule):
        if key not in limits:
            raise UnprocessableContent(f"No limit '{key}' in the draft")
    published = {limit_var(k): x["value"] for k, x in limits.items()}
    values = {"initiator_groups": [], **published, **given}
    levels = {d["key"]: [lv["n"] for lv in d["levels"]] for d in doc["org"]["departments"]}
    names = {d["key"]: d["name"] for d in doc["org"]["departments"]}
    today = today_in(zone)
    why = []
    try:
        result = evaluate(rule, values, types, levels, today)
        for leaf in leaves(rule):
            words = sandbox.rule_words(leaf.model_dump(mode="json", by_alias=True), fields, names)
            empty = [n for n in fields_of(leaf) if values.get(n) in (None, "", [])]
            note = f" ({', '.join(empty)} not filled)" if empty else ""
            yes = evaluate(leaf, values, types, levels, today)
            why.append(f"{words}: {'yes' if yes else 'no'}{note}")
    except (TypeError, ValueError, AttributeError) as e:
        raise UnprocessableContent(f"The values don't fit the rule: {e}") from None
    said = "The rule holds" if result else "The rule doesn't hold"
    told = {"today": today.isoformat()} if reads_today(rule) else {}  # issue 497
    return _ok(said, {"result": result, "reason": "; ".join(why)} | told)


async def explain_flow(ctx: ClientContext, a: FlowToRead) -> Result:
    doc = (await _draft(ctx))[0]
    try:
        workflow = migrate(doc, draft=True).model_dump(
            mode="json", by_alias=True, exclude_unset=True
        )
    except (SchemaVersionError, ValueError) as e:
        raise UnprocessableContent(f"The draft can't be read: {e}") from None
    return _ok(f"Flow '{a.flow}' in words", sandbox.explain(workflow, a.flow))


# Checks against the client's people and cases (issue 332), on the end result of the edit or batch
# and in the transaction that saves it, so on its connection: `before` and `after` are the draft.


async def _left_by_flow(
    ctx: ClientContext, _: AsyncConnection, before: Doc, after: Doc, a: FlowRef
) -> str:
    """What removing the flow leaves behind: its open cases (#526), unused forms and fields."""
    if a.flow in [f["key"] for f in after["flows"]]:  # the batch adds it again
        return ""
    n = await ctx.operaton.count_instances(process_key(ctx.client.slug, a.flow))
    gone = next((f for f in before["flows"] if f["key"] == a.flow), None)
    if gone is None:  # added and removed by the same batch
        return ""
    used = set(_task_forms(after))
    forms = {gone["start"]["form"]} | {
        k for _, t in _tasks({"flows": [gone]}) for k in policy.forms_of(t)
    }
    unused = sorted((forms - used) & set(after.get("forms", {})))
    placed = {  # fields a remaining form places or a remaining task shows
        c["field"]
        for k, form in after.get("forms", {}).items()
        if k not in unused
        for s in form["sections"]
        for row in s["rows"]
        for c in row
    } | {x for _, t in _tasks(after) for x in t.get("show", [])}
    fields = sorted(
        {
            c["field"]
            for k in unused
            for s in after["forms"][k]["sections"]
            for row in s["rows"]
            for c in row
        }
        - placed
    )
    notes = [f"forms {', '.join(unused)}"] if unused else []
    if fields:
        notes.append(
            f"fields {', '.join(fields)} (not placed on any remaining form or shown by a task)"
        )
    parts = [f"Left unused (not removed): {'; '.join(notes)}"] if unused else []
    if n:
        parts.append(
            f"{n} open case{'s' if n != 1 else ''} of it still run{'' if n != 1 else 's'}: before"
            " this can be published, the owner closes or moves them in the Publish dialog"
        )
    if kpis := ", ".join(k["key"] for _, k in _kpis_going(before, a.flow)):
        parts.append(f"Removed KPIs on its stages: {kpis}")
    return ". " + ". ".join(parts) if parts else ""


async def _people_at(conn: AsyncConnection, department: str) -> Counter[int]:
    """Level → how many people hold it in `department` now (live numbers)."""
    found = await conn.execute(
        text("select level from app.memberships where department = :d"), {"d": department}
    )
    return Counter(r[0] for r in found)


def _per_level(counts: Mapping[int, int]) -> str:
    return ", ".join(f"{c} at L{n}" for n, c in sorted(counts.items()) if c)


def _moves_away(doc: Doc, key: str) -> Callable[[int], bool]:
    """Whether the draft's org moves take the people at live level n of `key` somewhere."""
    froms = [m["from"] for m in doc["org"].get("moves", []) if m["from"]["department"] == key]
    whole = any(f.get("level") is None for f in froms)
    levels = {f["level"] for f in froms if f.get("level") is not None}
    return lambda n: whole or n in levels


async def _renumber_note(
    ctx: ClientContext, conn: AsyncConnection, before: Doc, after: Doc, a: Renumber
) -> str:
    """People and open tasks at the renumbered levels move with them at publish (issue 332, the org
    moves the edit writes): name them, by the live numbers they are at."""
    old = before["org"].get("moves", [])
    moved = sorted(
        m["from"]["level"]
        for m in after["org"].get("moves", [])
        if m["from"]["department"] == a.department and m["from"].get("level") and m not in old
    )
    if not moved:
        return ""
    levels = await _people_at(conn, a.department)
    people = [(n, levels[n]) for n in moved if levels.get(n)]
    tasks = []
    for n in moved:
        query = {"candidateGroups": [f"{a.department}__L{n}"], "includeAssignedTasks": True}
        found = await ctx.operaton.all_tasks(query)
        if found:
            tasks.append((n, len(found)))
    notes = []
    if people:
        at = ", ".join(f"L{n}" for n, _ in people)
        notes.append(f"{sum(c for _, c in people)} people at {at}")
    if tasks:
        notes.append(
            f"{sum(c for _, c in tasks)} open tasks at " + ", ".join(f"L{n}" for n, _ in tasks)
        )
    return f" Moved with their levels when the owner publishes: {'; '.join(notes)}" if notes else ""


async def _people_leave_department(
    _: ClientContext, conn: AsyncConnection, before: Doc, after: Doc, a: DepartmentRef
) -> str:
    """Issue 332: a department can't go while people are in it, unless an org move takes them. One
    the same batch adds again keeps those whose level it still has."""
    counts = await _people_at(conn, a.key)
    if not counts:
        return ""
    away, kept = _moves_away(after, a.key), _ladder(after, a.key)
    left = {n: c for n, c in counts.items() if n not in kept and not away(n)}
    if left:
        raise UnprocessableContent(
            f"Department '{a.key}' still has {sum(left.values())} people ({_per_level(left)}):"
            " move them first with move_department (into a department of the draft, level for"
            " level) or renumber_levels, then remove it"
        )
    if kept:
        return ""
    return f" Its {sum(counts.values())} people move as the org moves say when the owner publishes"


async def _people_on_removed_levels(
    _: ClientContext, conn: AsyncConnection, before: Doc, after: Doc, a: Levels
) -> str:
    """Issue 332: fewer levels can't drop one people hold, unless an org move takes them."""
    gone = sorted(_ladder(before, a.department) - _ladder(after, a.department))
    if not gone:
        return ""
    counts = await _people_at(conn, a.department)
    away = _moves_away(after, a.department)
    left = {n: counts[n] for n in gone if counts.get(n) and not away(n)}
    if left:
        raise UnprocessableContent(
            f"{a.department} {', '.join(f'L{n}' for n in left)} still"
            f" {'has' if sum(left.values()) == 1 else 'have'} people ({_per_level(left)}):"
            " move them first with renumber_levels or move_department, then set fewer levels"
        )
    return ""


async def nobody_left_behind(conn: AsyncConnection, before: Doc, after: Doc) -> None:
    """Both checks above, for every department an undo takes away or shortens."""
    if not before.get("org", {}).get("departments") or "departments" not in after.get("org", {}):
        return  # a draft kept broken has none to compare
    for key in [d["key"] for d in before["org"]["departments"]]:
        kept = _ladder(after, key)
        if not _ladder(before, key) - kept:
            continue
        counts, away = await _people_at(conn, key), _moves_away(after, key)
        left = {n: c for n, c in counts.items() if c and n not in kept and not away(n)}
        if left:
            raise UnprocessableContent(
                f"'{key}' still has {sum(left.values())} people at levels this would remove"
                f" ({_per_level(left)}): move them first with move_department or renumber_levels"
            )


async def _department_move_note(
    _: ClientContext, conn: AsyncConnection, before: Doc, after: Doc, a: DepartmentMove
) -> str:
    """Issue 332: `from` names a department the live release has or someone still holds; without
    levels, each of its levels must exist in `to`. Says who moves, by the moves the draft ends
    with (a later op of a batch may replace this one's)."""
    counts = await _people_at(conn, a.from_)
    live = await releases.active_release(conn)
    live_levels = {
        lv["n"]
        for d in (live.workflow["org"]["departments"] if live else [])
        if d["key"] == a.from_
        for lv in d["levels"]
    }
    known = live_levels | set(counts)
    if not known:
        raise UnprocessableContent(
            f"Nobody is in '{a.from_}' and the live release has no such department: nothing moves"
        )
    if unknown := [lm.from_n for lm in a.levels or [] if lm.from_n not in known]:
        raise UnprocessableContent(
            f"'{a.from_}' has no level {unknown[0]} in the live release and nobody holds it"
        )
    mine = [m for m in after["org"].get("moves", []) if m["from"]["department"] == a.from_]
    if whole := next((m for m in mine if m["from"].get("level") is None), None):
        to = whole["to"]["department"]
        if missing := sorted(known - _ladder(after, to)):
            raise UnprocessableContent(
                f"{to} has no level {', '.join(map(str, missing))}: say where each level of"
                f" {a.from_} goes with `levels`"
            )
        moving = counts
    else:
        moving = Counter({m["from"]["level"]: counts.get(m["from"]["level"], 0) for m in mine})
    total = sum(moving.values())
    if not total:
        return " Nobody holds these levels now"
    return f" {total} people move when the owner publishes ({_per_level(moving)})"


# --- the registry --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    description: str
    args: type[BaseModel]
    edit: Callable[[Doc, Any], Patch] | None = None
    """Builds the patch from the locked draft."""
    summary: Callable[[Any], str] = lambda _: ""
    """The change chip."""
    read: Callable[[ClientContext, Any], Awaitable[Result]] | None = None
    strict: bool = True
    """False for an edit taking a block's props, or for one past the API's cap of 20 strict tools:
    both are validated in `_call` (and the draft's validation checks a block's props against its
    manifest)."""
    explain: Callable[[Doc, Any], str] | None = None
    """Reads the draft the summary is about: what the change touches there. Appended to the
    summary (`<summary> (<explain>)`) when it says anything."""
    act: Callable[[ClientContext, UUID, Any, By], Awaitable[Result]] | None = None
    """An action that isn't a patch (undo)."""
    unused: Callable[[Doc, Doc, Any], None] | None = None
    """Whether what the edit removes is still in use: given the draft before the edit and the end
    result (its own, or its batch's), raises an ApiError naming the uses."""
    check: Callable[[ClientContext, AsyncConnection, Doc, Doc, Any], Awaitable[str]] | None = None
    """Against the client's people and cases, given the draft before and the valid end result (of
    the edit or its whole batch), on the connection of the transaction that saves it: raises an
    ApiError to refuse; else returns a note appended to the result's summary ("" = none)."""


TOOLS: dict[str, Tool] = {
    # read
    "get_overview": Tool(
        "The draft at a glance: the pages (layout, department, flow; get_page has their blocks),"
        " the menu, the KPIs, departments and levels, regions, the working calendar (time zone,"
        " weekly days off), the locale (currency, formats), each flow's stages (department,"
        " `after`) with their tasks, every field's type and label, and the form keys.",
        NoArgs,
        read=get_overview,
    ),
    "get_procedure": Tool(
        "How to set a client up, from its central object to Release: the parts in order, what to"
        " ask in each, what each answer becomes, and what a draft can't hold yet. Read it before"
        " you set a client up; `version` changes with its text.",
        NoArgs,
        read=get_procedure,
    ),
    "get_task": Tool(
        "One task (or a rule or start-case step) as the draft holds it.", TaskRef, read=get_task
    ),
    "read_back": Tool(
        "Call it right before the message that reads answers back whole and asks for a yes to"
        " them. The console shows the owner a button for that yes, so never call it when you still"
        " ask for something that is missing.",
        ReadBack,
        read=read_back,
    ),
    "get_brief": Tool(
        "The brief (#352): what you asked the owner about their process and the answers, by"
        " part, each `open`, `answered`, `default`, `not_needed`, `later` or `example` (a"
        " template's own words: nobody has answered it yet).",
        NoArgs,
        read=get_brief,
    ),
    "get_rule_table": Tool(
        "One rule table as the draft holds it, every row: read it before set_rule_table, which"
        " replaces the whole table.",
        RuleTableRef,
        read=get_rule_table,
    ),
    "get_flow": Tool(
        "One flow as the draft holds it: every stage and every task in full (performer, form,"
        " show, outcomes, approval, rules and route).",
        FlowName,
        read=get_flow,
    ),
    "list_changes": Tool(
        "The draft's last changes, newest first: id, at, tool, summary, author_owner_id,"
        " conversation_id (null outside the console) and undoes.",
        ChangeCount,
        read=list_changes,
    ),
    "list_overwritten": Tool(
        "Where one step really replaced another's answer in the client's cases, rehearsal and live,"
        " most often first: `field`, the steps (`first`, `then`), how many `times` and `cases`,"
        " `last_at`, and the `rules` that read it. Never the answers themselves. `value_overwrite`"
        " gaps say where it may happen; this says which of them do.",
        NoArgs,
        read=list_overwritten,
    ),
    "get_form": Tool(
        "One form: its sections, rows and cells, and the definitions of the fields on it.",
        FormRef,
        read=get_form,
    ),
    "list_field_types": Tool(
        "The field types a field can have (the §09 catalogue; no other type exists), each with"
        " whether the app can fill it yet, and the units a number or computed field can be in"
        " (no other unit exists).",
        NoArgs,
        read=list_field_types,
    ),
    "list_connectors": Tool(
        "What a step without a person can do (add_step `integration`): send data to a system of"
        " the client and save its answer, send an e-mail, write a PDF letter. Each with its inputs"
        " and outputs, and the connections (the client's endpoints) the draft names and whether"
        " the owner has set each up in the console, with its last test (`ok`, why it failed, or"
        " null: not tested). Only the owner sets a URL or a secret, or tests one: never ask for"
        " either or write one.",
        NoArgs,
        read=list_connectors,
    ),
    "list_templates": Tool(
        "The starter templates load_template takes, Blank (the default) first; an example is a"
        " finished flow to change, not a client's own.",
        NoArgs,
        read=list_templates,
    ),
    "load_template": Tool(
        "Replace the draft with a starter template. Only while the draft is still an unchanged"
        " template.",
        TemplateRef,
        edit=load_template,
        summary=lambda a: f"Loaded template: {a.template}",
    ),
    # org
    "add_department": Tool(
        "Add a department with its level ladder.",
        NewDepartment,
        edit=add_department,
        summary=lambda a: f"Added department: {a.name}",
    ),
    "update_department": Tool(
        "Rename a department (its key stays).",
        RenameDepartment,
        edit=update_department,
        summary=lambda a: f"Renamed department {a.department}: {a.name}",
    ),
    "remove_department": Tool(
        "Remove a department. Refused while anything uses it (performers, approval chains, stages,"
        " audiences, pages, menu items); the refusal lists every use. Refused too while people"
        " are in it and no org move takes them (move_department first): the refusal counts them"
        " per level.",
        DepartmentRef,
        edit=remove_department,
        unused=_department_unused,
        check=_people_leave_department,
        summary=lambda a: f"Removed department: {a.key}",
        strict=False,
    ),
    "add_role": Tool(
        "Add a role: a named position (e.g. CFO) a task can be given to, or a role outside the"
        " departments with its own reach (Observer, Business admin, Management): `sees` (which"
        " cases), `may` (withdraw, hold) and `read_only`. Pages, menu items and KPIs show to it"
        " with `role:<key>` in `visible_to`. People are assigned to roles (and a region role's"
        " region) on People by the client admin, never here.",
        NewRole,
        edit=add_role,
        summary=lambda a: f"Added role: {a.name}",
        strict=False,
    ),
    "update_role": Tool(
        "Set a role's name and department, both of them (its key stays); a null department"
        " clears it; likewise its `sees`, `may` and `read_only`, all of them.",
        RoleChanges,
        edit=update_role,
        summary=lambda a: f"Updated role: {a.role}",
        strict=False,
    ),
    "remove_role": Tool(
        "Remove a role no task, flow start, page, menu item or KPI uses.",
        RoleRef,
        edit=remove_role,
        unused=_role_unused,
        summary=lambda a: f"Removed role: {a.role}",
        strict=False,
    ),
    "set_regions": Tool(
        "Set the client's regions (opt-in, issue 256), e.g. West and East: only for region-wise"
        " groups, when several people per region per level approve. Approval steps then take"
        " `{department, level, region_from: <select field>}`, the field's option ids being the"
        " region keys. Most clients need none: a region select field with a rule table or a"
        " conditional step picking a role does region routing without them. [] turns them off."
        " People are placed in regions on People, never here.",
        Regions,
        edit=set_regions,
        summary=lambda a: "Set regions: " + (", ".join(r.name for r in a.regions) or "none"),
        explain=explain_regions,
        strict=False,
    ),
    "set_calendar": Tool(
        "Set the client's working week (issue 257): its timezone, the weekly days off, when the"
        " working day ends and, with regions, the field giving a case's region. It replaces the"
        " calendar: send every part. An SLA with `count: working` counts its days on working"
        " days only, skipping these days and the holidays the client admin keeps on the Holidays"
        " page; dates people see are in this timezone.",
        CalendarIn,
        edit=set_calendar,
        summary=lambda a: (
            f"Set the calendar: {a.timezone}, off {', '.join(a.weekly_off) or 'none'}"
            + (f", the day ends at {a.day_end}" if a.day_end else "")
        ),
        strict=False,
    ),
    "set_locale": Tool(
        "Set how the client writes money, numbers, dates and addresses: its currency, number"
        " format and country, from where it works (a Dubai chain: AED, en-AE, AE). Set it while"
        " creating a client outside India; unset means INR, en-IN (lakh, crore) and Indian"
        " addresses. A currency change re-labels amounts already entered, it never converts them.",
        LocaleIn,
        edit=set_locale,
        summary=lambda a: f"Set the locale: {a.currency}, {a.number_format}, {a.country}",
        strict=False,
    ),
    "set_limit": Tool(
        "Make a number the client's admins change by themselves, with no publish: the amount above"
        " which the CFO approves, the highest rent an L1 may agree. Then compare with"
        ' `{"limit": <key>}` in place of the number, in a skip rule, a route, a decision, an'
        " approval step's `when` or a stage's run_if. Only when the owner says the client should"
        " change it, with the bounds they give. A case keeps the limit it started with.",
        LimitSetting,
        edit=set_limit,
        summary=lambda a: (
            f"Removed limit: {a.key}"
            if a.value is None
            else f"Limit {a.label}: {_whole(a.value)}, which client admins may change"
        ),
        strict=False,
    ),
    "add_date_rule": Tool(
        "Add a date rule: when a case's date field plus an offset comes due, the platform starts"
        " a case of another flow by itself, once per date, copying the fields you name. A due"
        " date more than 30 days past is skipped. The new flow can't give a step to its"
        " initiator: nobody signs in as the system.",
        NewDateRule,
        edit=add_date_rule,
        summary=lambda a: f"Added date rule: {a.key}",
        strict=False,
    ),
    "update_date_rule": Tool(
        "Set every value of a date rule (its key stays).",
        DateRuleChanges,
        edit=update_date_rule,
        summary=lambda a: f"Updated date rule: {a.key}",
        strict=False,
    ),
    "remove_date_rule": Tool(
        "Remove a date rule; cases it already started stay.",
        DateRuleRef,
        edit=remove_date_rule,
        summary=lambda a: f"Removed date rule: {a.key}",
        strict=False,
    ),
    "set_rule_table": Tool(
        "Set or remove (table null) a rule table: a matrix such as region × category × amount →"
        " approver level, that would otherwise take many branches. A rule step"
        " ({id, name, rule: <key>}, add_step) looks a case up in it; then a condition"
        " {rule, output, is} reads an output, and an approval step can go to"
        " {rule, output} (a group output). When several rows can hold at once (which documents a"
        " site needs, a risk score), `hit` `collect`, `sum`, `highest`, `lowest` or `count` puts"
        " one value from all of them in the field `into`. Its inputs must be filled before the rule"
        " step. Removing"
        " a table a step, condition or approver uses is refused.",
        RuleTableIn,
        edit=set_rule_table,
        summary=lambda a: (
            f"Set rule table: {a.key}" if a.table is not None else f"Removed rule table: {a.key}"
        ),
        explain=explain_rule_table,
        strict=False,  # the table is free-form; the draft's validation checks it
    ),
    "add_kpi": Tool(
        "Add a KPI: a number the client app shows (a `kpi` tile of a kpi_strip, by its key)."
        " Pick its type and stage milestones; it is computed from the client's stage history,"
        " never by a query you write. E.g. sites launched per month: count, to the launch stage,"
        " per month; LOI to launch: duration, from the LOI stage to the launch stage.",
        NewKpi,
        edit=add_kpi,
        summary=lambda a: f"Added KPI: {a.label}",
        strict=False,
    ),
    "update_kpi": Tool(
        "Set every value of a KPI (its key stays), starting from get_overview's `kpis`.",
        KpiChanges,
        edit=update_kpi,
        summary=lambda a: f"Updated KPI: {a.key}",
        strict=False,
    ),
    "remove_kpi": Tool(
        "Remove a KPI. Refused while a block shows it (a kpi_strip or welcome_hero tile, a"
        " trend_chart or case_chart); the refusal names the blocks and pages.",
        KpiRef,
        edit=remove_kpi,
        unused=_kpi_unused,
        summary=lambda a: f"Removed KPI: {a.key}",
        strict=False,
    ),
    "set_kpi_scope": Tool(
        "Set whose cases the client's KPIs count: viewer (the default: the cases each person may"
        " see), client (every case, for everyone) or switchable (each person picks Mine,"
        " Department or All on the tiles). A KPI's own `scope` pins it.",
        KpiScopeIn,
        edit=set_kpi_scope,
        summary=lambda a: f"KPI scope: {a.scope or 'viewer'}",
        strict=False,
    ),
    "set_backdrop": Tool(
        "Set the one moving background behind every page of the client's app, and its speed,"
        " strength and size, by the design library's names. Each person may pick another, or none,"
        " in the appearance menu. While there is one, blocks don't draw their own (`behind`).",
        BackdropIn,
        edit=set_backdrop,
        summary=lambda a: f"Background: {a.backdrop or 'none'}",
        strict=False,
    ),
    "set_missing_values_check": Tool(
        "Whether a rule or a shown field that may be empty when it is read (issue 488) is a"
        " warning of validate_draft (the default) or an error that stops Publish. Only when the"
        " owner asks.",
        MissingValuesIn,
        edit=set_missing_values_check,
        summary=lambda a: f"Values that may be missing: {a.level}",
        strict=False,
    ),
    "set_matrix_check": Tool(
        "Tune the condition_matrix advice (#388) to the client's policy: how many conditions"
        " (default 4) over how many fields (default 2) make branches, routes or chain steps a"
        " matrix a rule table should hold, or turn it off. Only when the owner asks.",
        MatrixCheckIn,
        edit=set_matrix_check,
        summary=lambda a: (
            "Matrix advice off"
            if not a.enabled
            else f"Matrix advice: {a.min_conditions or 4} conditions over"
            f" {a.min_fields or 2} fields"
        ),
        strict=False,
    ),
    "set_schedule": Tool(
        "Make a flow start a case by itself every period (a recurring case), or with `for_each`"
        " one per case of another flow (e.g. a quarterly audit of each completed store); null"
        " removes the schedule. Only the current period runs, nothing is made up for missed"
        " ones.",
        FlowSchedule,
        edit=set_schedule,
        summary=lambda a: (
            f"Removed the schedule of {a.flow}" if a.schedule is None else f"Scheduled {a.flow}"
        ),
        strict=False,
    ),
    "set_levels": Tool(
        "Replace a department's level ladder: each level's name and which cases it sees. Fewer"
        " levels is refused while people hold a level that goes and no org move takes them"
        " (renumber_levels or move_department first).",
        Levels,
        edit=set_levels,
        unused=_levels_unused,
        check=_people_on_removed_levels,
        summary=lambda a: f"Levels of {a.department}: {', '.join(lv.name for lv in a.levels)}",
        explain=explain_levels,
    ),
    "renumber_levels": Tool(
        "Renumber a department's levels (a permutation of 1..N): rewrites the ladder and every"
        " performer, approval step and audience that names them, and writes the org moves that"
        " take the people at each level, and their open tasks, to its new number when the owner"
        " publishes (the result counts them). Refused when the levels change order while a"
        " threshold (level n or above) names the department. Confirm with the owner first.",
        Renumber,
        edit=renumber_levels,
        summary=lambda a: f"Renumbered levels of {a.department}",
        explain=explain_renumber,
        check=_renumber_note,
        strict=False,
    ),
    "move_department": Tool(
        "Move the people of a department, and their open tasks, to another department when the"
        " owner publishes (a merge, split or replacement): writes org moves. `from` is the live"
        " release's department, `to` one in the draft (add_department first); `levels` says"
        " which level goes to which, null every level to the same number. Then remove_department"
        " `from` if it goes. Replaces any move from `from`. Confirm with the owner first.",
        DepartmentMove,
        edit=move_department,
        summary=lambda a: f"People of {a.from_} move to {a.to}",
        check=_department_move_note,
        strict=False,
    ),
    # flow
    "add_stage": Tool(
        "Add a stage to a flow, with its first tasks and the icon that fits what it does. It may"
        " have no task yet (never add a placeholder): next_steps asks for its steps, and Publish"
        " needs one. `after` takes any trigger `set_after` does.",
        NewStage,
        edit=add_stage,
        summary=lambda a: f"Added stage: {a.name}",
        strict=False,
    ),
    "update_stage": Tool(
        "Change a stage's name, department, SLA days, run_if (the rule it runs only when) or what"
        " starts it (`after`, `if_not_met`); null"
        " keeps a value. Its tasks keep their performers (the summary lists any that name another"
        " department).",
        StageChanges,
        edit=update_stage,
        summary=lambda a: f"Updated stage: {a.stage}",
        explain=explain_stage,
        strict=False,
    ),
    "add_watch": Tool(
        "Add a watch rule (issue 249): when a value changes mid-stage and the rule starts to hold,"
        " open a step at once (a stage's watch), notify people, or end things (a stage's watch,"
        " #392): close the case or end the stage, the stage's other open steps cancelled. It also"
        " fires as its stage starts if the rule already holds. Once per case unless repeat (never"
        " for one that ends things; a stage run again after a move doesn't fire it again).",
        NewWatch,
        edit=add_watch,
        summary=lambda a: f"Added watch: {a.key}",
        strict=False,
    ),
    "update_watch": Tool(
        "Change a watch rule's rule, what it does (add_step, notify or ends), or repeat; null"
        " keeps a value.",
        WatchChanges,
        edit=update_watch,
        summary=lambda a: f"Updated watch: {a.key}",
        strict=False,
    ),
    "remove_watch": Tool(
        "Remove a watch rule (and the step it adds).",
        WatchRef,
        edit=remove_watch,
        summary=lambda a: f"Removed watch: {a.key}",
        strict=False,
    ),
    "set_cleanup": Tool(
        "Set the steps that clean up after a stage (issue 247) if the case closes or is"
        " withdrawn, e.g. refund the deposit; empty steps removes them. One that names the step it"
        " undoes (`undoes`) opens if that step was done, though its stage was still running;"
        " another opens only if the stage had finished. Then give each what it needs with the task"
        " tools, by its id: `add_document_slot` (proof of the refund), `set_sla`, `set_outcomes`,"
        " `set_approval_chain`, and `set_skip_if` when there may be nothing to undo (a token of 0)."
        " No button and no approval of it can close the case or end a stage: give its approval"
        " `allow_reject: false`.",
        CleanupIn,
        edit=set_cleanup,
        summary=lambda a: f"Set cleanup: {a.stage}" if a.steps else f"Removed cleanup: {a.stage}",
        strict=False,
    ),
    "remove_stage": Tool(
        "Remove a stage and its tasks. Refused while another stage runs after it, a task elsewhere"
        " shows a field only its tasks collect, or a KPI or a page's block names it; the refusal"
        " names each.",
        StageRef,
        edit=remove_stage,
        unused=_stage_unused,
        summary=lambda a: f"Removed stage: {a.stage}",
        strict=False,
    ),
    "add_flow": Tool(
        "Add a flow (its own kind of case, case code and starters), with its first stage if you"
        " have it; add more with add_stage. Name its cases in the client's words (case_label and"
        " its plural) and pick the icon that fits what one case is: the app's tiles, lists and"
        " menu use them.",
        NewFlow,
        edit=add_flow,
        summary=lambda a: f"Added flow: {a.name}, with its list page, menu item and case page",
        strict=False,
    ),
    "add_object_views": Tool(
        "Give a flow what it lacks of its pages (add_flow and import_fragment already do): the"
        " list page (a case_table of all its cases with the Active, Awaiting me, Completed and"
        " Closed tabs; cards up to 8 stages), the menu item to it and the case page. It also"
        " repairs the case page the app opens: one with no block is filled (header, fields,"
        " tasks, comments), one without a case_header gets it above its blocks, and missing tasks,"
        " comments or (when values may be corrected) fields are added. Other pages it has stay as"
        " they are; adjust them with set_page and place_block.",
        FlowRef,
        edit=add_object_views,
        summary=lambda a: f"Pages for flow {a.flow}",
        strict=False,
    ),
    "add_department_page": Tool(
        "Give a department that owns stages its page and menu item, if it lacks them: a"
        " kpi_strip of its stages, the team's task_inbox and a case_table of its stages, and the"
        " stage_pipeline; the menu item is visible to the department.",
        DepartmentRef,
        edit=add_department_page,
        summary=lambda a: f"Department page for {a.key}",
        strict=False,
    ),
    "set_brief": Tool(
        "Add or replace brief items by id: each question you ask the owner (`part` names what it"
        " is about), its state and the answer, and the draft paths it became (`refs`). Note what"
        " the owner says at once, before you reply: under the question's `id` as `open` with their"
        " words, half an answer and one to a later part too; once they agreed to what you read"
        " back, save it again as `answered` with what it became. An open item stops"
        " Publish. A new client's flows can't be added before its `central_object` items are"
        " answered; both may be in one batch.",
        BriefItems,
        edit=set_brief,
        summary=lambda a: "Brief: " + ", ".join(f"{i.id} {i.state}" for i in a.items),
        explain=_brief_changes,
        strict=False,
    ),
    "update_flow": Tool(
        "Set a flow's name, case label and its plural, icon and case code, all of them (start"
        " from get_overview), and the field that is its cases' business code.",
        FlowChanges,
        edit=update_flow,
        summary=lambda a: (
            f"Updated flow: {a.flow} (a new case code applies to cases started after the next"
            " publish)"
        ),
        strict=False,
    ),
    "set_flow_start": Tool(
        "Set who starts a flow's cases (levels of a department) and the form they fill.",
        FlowStart,
        edit=set_flow_start,
        summary=lambda a: (
            f"{a.flow} is started by: "
            + ", ".join(
                f"{p.department} L{p.level}{'+' if p.or_above else ''}" for p in a.performers
            )
            + f" with form {a.form}"
        ),
        strict=False,
    ),
    "remove_flow": Tool(
        "Remove a flow, its stages, tasks, every page bound to the flow (case or standard) and"
        " their menu items, and the KPIs measuring its stages. Open cases don't stop it: Publish"
        " then asks the owner what happens to them. Confirm with the owner first.",
        FlowRef,
        edit=remove_flow,
        unused=_flow_unused,
        summary=lambda a: f"Removed flow: {a.flow}",
        check=_left_by_flow,
        strict=False,
    ),
    "add_subflow": Tool(
        "Add a shared sub-flow: stages (with tasks) that several flows use, kept in one place."
        " Then use it in a flow with use_subflow. Its stages' `after` name stages of the"
        " sub-flow only.",
        NewSubflow,
        edit=add_subflow,
        summary=lambda a: f"Added sub-flow: {a.name}",
        strict=False,
    ),
    "update_subflow": Tool(
        "Change a sub-flow's name and/or replace all its stages (null keeps a value). Every flow"
        " using it gets the change at the next publish; this is how a step is added to it.",
        SubflowChanges,
        edit=update_subflow,
        summary=lambda a: f"Updated sub-flow: {a.key}",
        strict=False,
    ),
    "remove_subflow": Tool(
        "Remove a sub-flow no flow uses; the refusal names the flows that do.",
        SubflowRef,
        edit=remove_subflow,
        unused=_subflow_unused,
        summary=lambda a: f"Removed sub-flow: {a.key}",
        strict=False,
    ),
    "use_subflow": Tool(
        "Make a flow run a shared sub-flow as one of its stages. `key` is what other stages put"
        " in `after` to follow it; `after` names the flow's stages it follows.",
        SubflowUseIn,
        edit=use_subflow,
        summary=lambda a: f"{a.flow} uses sub-flow {a.subflow} as {a.key}",
        strict=False,
    ),
    "remove_subflow_use": Tool(
        "Stop a flow running a sub-flow: remove the use (the sub-flow itself stays). Refused"
        " while another stage of the flow runs after it.",
        SubflowUseRef,
        edit=remove_subflow_use,
        unused=_use_unused,
        summary=lambda a: f"{a.flow} no longer uses sub-flow stage {a.key}",
        strict=False,
    ),
    "set_after": Tool(
        "Set what must happen before a stage, or one `step` of it, starts: whole stages, one step"
        " of another stage, or"
        " any (or at least so many) of several;"
        " and what happens to it when that can't happen any more (`if_not_met`).",
        StageAfter,
        edit=set_after,
        summary=lambda a: (
            f"{a.step or a.stage} starts after: "
            + (", ".join(map(after_words, map(_after, a.after))) or "the start")
        ),
        strict=False,
    ),
    "add_task": Tool(
        "Add a task to a stage.",
        TaskIn,
        edit=add_task,
        summary=lambda a: f"Added task: {a.task.name}",
        strict=False,  # its triggers are past the API's cap of union parameters
    ),
    "add_step": Tool(
        "Add a step that is not a task to a stage: one that opens a case of another flow"
        " (`start_case`: flow, map, wait, limit), or one that looks the case up in a rule table"
        " ({id, name, rule: <key>}, set_rule_table), or one a connector runs (`integration`: see"
        " list_connectors). With wait the stage waits until that case ends.",
        StepIn,
        edit=add_step,
        summary=lambda a: f"Added step: {a.step.get('name', a.step.get('id', ''))}",
        strict=False,
    ),
    "update_task": Tool(
        "Set a task's name, performer, form and shown fields, all of them (start from get_task):"
        " a null form or empty show clears it. The id never changes.",
        TaskChanges,
        edit=update_task,
        summary=lambda a: f"Updated task: {a.task_id}",
    ),
    "set_show": Tool(
        "Set the fields a task shows read-only, replacing them; empty clears. A field a step still"
        " open elsewhere fills later goes in `show_unfilled` too. `documents_from` names the list"
        " that says which documents the task asks for. Nothing else changes.",
        ShowIn,
        edit=set_show,
        summary=lambda a: f"Shown on {a.task_id}: {', '.join(a.show) or 'none'}",
        strict=False,
    ),
    "set_flow_policy": Tool(
        "Set who may repair a flow's cases (repair_by), see, take, reassign and release steps"
        " that aren't theirs (reassign: levels or roles, each maybe on a condition, with"
        " exceptions per stage or step; `holder`: whoever holds one may give it away),"
        " give a step more time (extend_by: who, in order, each up to so many days),"
        " correct submitted values (correct_by), receive a"
        " step escalated by hand (escalate_to; escalate_action: whether they do it instead) and"
        ' see "Taken by <name>" (taken_visible_to).'
        " Give only the keys to change; a key given as null"
        " is removed (its default applies).",
        FlowPolicy,
        edit=set_flow_policy,
        summary=lambda a: (
            "Set flow "
            f"{a.flow}'s policy: {', '.join(sorted(a.model_fields_set - {'flow', 'draft_sha256'}))}"
        ),
        strict=False,
    ),
    # #226: explain_flow isn't on this base; when it lands it should list a flow's statuses,
    # `sets_status` and notify rules next to its stages.
    "set_flow_controls": Tool(
        "Set who may withdraw a flow's running cases (they end as withdrawn, every open task"
        " goes; optionally with a required reason), who may put one on hold and resume it (its"
        " tasks can't be done and its timers wait; its deadlines wait too unless `clock` is"
        " keep_running; `extend_by`: who may give a step more"
        " time meanwhile), and who may close one at any point with a reason (it ends as closed;"
        " platform owners always may). All three replace what the flow"
        " has: send the ones to keep too; null = nobody.",
        FlowControlsIn,
        edit=set_flow_controls,
        summary=lambda a: (
            f"Case controls of {a.flow}: "
            + (
                ", ".join(k for k in ("withdraw", "hold", "close") if getattr(a, k) is not None)
                or "none"
            )
        ),
        strict=False,
    ),
    "set_archiving": Tool(
        "Set who may archive a flow's cases and who may restore them, each with an optional"
        " condition. An archived case leaves every list, queue, search and open count, but nothing"
        " of it is deleted; it is on the Archive page and can be brought back as it was. The"
        " default, null for both, suits most: client admins, ended cases only, nothing by itself."
        " Both replace what the flow has.",
        FlowArchivingIn,
        edit=set_archiving,
        summary=lambda a: f"Archiving of {a.flow}'s cases",
        strict=False,
    ),
    "set_junk": Tool(
        "Set who may move a flow's archived cases to Junk, and who may delete a case in Junk for"
        " good. A deletion can't be undone: the case goes with its steps, files, comments and"
        " history, and one line stays (its code, who, when, why). By default client admins move"
        " cases to Junk and NOBODY deletes. Never set `delete` on your own account or as a guess:"
        " tell the owner it can't be undone and that each deletion is asked for by one of those"
        " named and agreed to by another, ask exactly who may, and set `owner_confirmed` only on"
        " their clear answer. Nothing is ever deleted by itself. Both replace what the flow has.",
        FlowJunkIn,
        edit=set_junk,
        summary=lambda a: (
            f"Junk of {a.flow}'s cases: "
            + ("nobody may delete for good" if a.delete is None else "who may DELETE FOR GOOD")
        ),
        strict=False,
    ),
    "set_broadcasts": Tool(
        "Set the steps the console or a client admin may send to many running cases at once"
        ' (a broadcast, e.g. "Re-check FSSAI" on every open Legal stage, optionally only the'
        " cases of a city): each opens its step in the listed stages of the cases it is sent"
        " to. Replaces the flow's broadcasts; empty removes them.",
        BroadcastsIn,
        edit=set_broadcasts,
        summary=lambda a: (
            f"Broadcasts of {a.flow}: " + (", ".join(b.key for b in a.broadcasts) or "none")
        ),
        strict=False,
    ),
    "set_start_rules": Tool(
        "Set who may start work out of the normal order on one case (an access rule the case"
        " page offers as Start…): either an on-demand step (a broadcast's step, on this case"
        " only), or a stage before the stages it waits for have ended, e.g. let Projects start"
        " while Legal's NOC is still pending. Each rule says who (levels, roles, the starter;"
        " client admins unless admins is false), an optional condition on the case's fields,"
        " and optionally the tasks whose pending state it is for. Replaces the flow's start"
        " rules; empty removes them.",
        StartRulesIn,
        edit=set_start_rules,
        summary=lambda a: (
            f"Start rules of {a.flow}: " + (", ".join(r.key for r in a.rules) or "none")
        ),
        strict=False,
    ),
    "set_unique": Tool(
        "Set the fields that identify a case, so no two cases can hold the same value: a site's"
        " CA code, or an address and city together. Checked on every way a value gets in (start,"
        " step, correction, import, event, connector). The case code is always unique: don't add"
        " it. Cases that already clash are shown to the owner at Publish. Replaces the flow's"
        " unique rules; empty removes them.",
        UniqueIn,
        edit=set_unique,
        summary=lambda a: (
            f"Unique fields of {a.flow}: "
            + ("; ".join(" + ".join(r.fields) for r in a.rules) or "none")
        ),
        strict=False,
    ),
    "set_case_priority": Tool(
        "Set how urgent a flow's cases are: a fixed level, a rule table's output (looked up with"
        " the case's latest values, so it needs no rule step) and who may change a case's level by"
        " hand, with a reason. A level by hand counts first, then the table, then `level`. The"
        " case's steps take it unless update_task gives them a `priority` of their own. Lists,"
        " cards and the case page mark urgent, high and low cases by themselves; `case_priority` in"
        " a list's `columns` sorts by it (a field of the flow with that key takes its place)."
        " Replaced whole; null removes it.",
        FlowPriorityIn,
        edit=set_case_priority,
        summary=lambda a: (
            f"Priority of {a.flow}: "
            + (
                "none"
                if a.priority is None
                else f"from {a.priority.table.rule}"
                if a.priority.table
                else a.priority.level
            )
        ),
        strict=False,
    ),
    "add_wait": Tool(
        "Add a wait to a stage: the stage pauses until a date field's date (`until`, a date"
        " filled earlier, e.g. the contract start), for a while (`after`, e.g. P7D), or for an"
        " event from outside (`event`; with `timeout` and `on_timeout`, whichever comes first),"
        " then goes on with the next step.",
        WaitIn,
        edit=add_wait,
        summary=lambda a: f"Added wait: {a.name}",
        strict=False,
    ),
    "add_event": Tool(
        "Add an event from outside: another system (e-sign, bank, vendor portal) posts it to the"
        " event's webhook with the case code, filling the fields you map; a wait step can wait"
        " for it (`add_wait` with `event`). The owner sets the webhook's secret in the console:"
        " you never see or ask for it.",
        NewEvent,
        edit=add_event,
        summary=lambda a: f"Added event: {a.key}",
        strict=False,
    ),
    "update_event": Tool(
        "Set every value of an event from outside (its key stays).",
        EventChanges,
        edit=update_event,
        summary=lambda a: f"Updated event: {a.key}",
        strict=False,
    ),
    "remove_event": Tool(
        "Remove an event from outside; refused while a wait step waits for it.",
        EventRef,
        edit=remove_event,
        unused=_event_unused,
        summary=lambda a: f"Removed event: {a.key}",
        strict=False,
    ),
    "set_statuses": Tool(
        "Set a flow's business statuses (key and label, e.g. Vendor requested changes), replacing"
        " any it has, and which one the case header and table show when several departments work"
        " at once (`status_from`).",
        Statuses,
        edit=set_statuses,
        summary=lambda a: f"Statuses of {a.flow}: {', '.join(s.key for s in a.statuses) or 'none'}",
        strict=False,
    ),
    "set_sets_status": Tool(
        "Make a task, an outcome, an approval result or a stage's start or end set a status of"
        " the flow (null clears it). target: {flow, task} | {flow, task, outcome} |"
        " {flow, task, result: approved|rejected|sent_back} | {flow, stage, at: start|end}; the"
        " other target keys null. An approval sets `approved` on its last step only.",
        SetsStatus,
        edit=set_sets_status,
        summary=lambda a: f"Status set by {a.target.task or a.target.stage}: {a.key or 'none'}",
        strict=False,
    ),
    "set_notifications": Tool(
        "Set who a flow notifies: rules {on, to, channel}. on: task_assigned, approved, rejected,"
        " sent_back, stage_completed, case_completed, case_rejected (the whole case, whoever or"
        " whatever rejected it), case_closed, case_withdrawn, due_soon, overdue (the due date"
        " passed), deadline_action (what a missed deadline did by itself; performer: who held the"
        " step), escalated,"
        " step_taken, step_released, step_reassigned (performer: who held it before), help_asked"
        " (performer: the colleague), help_answered (performer: who asked) or"
        " status_changed:<key>. to: performer, initiator, {department, level}, {role},"
        " {from_field} or, for due_soon, overdue and deadline_action, holders_manager."
        " channel: email or in_app. null = the defaults; empty = nobody.",
        Notifications,
        edit=set_notifications,
        summary=lambda a: (
            f"Notifications of {a.flow}: "
            + ("defaults" if a.rules is None else f"{len(a.rules)} rules")
        ),
        strict=False,
    ),
    "set_delegable": Tool(
        "Allow or forbid asking a colleague to help with one task (allowed by default).",
        Delegable,
        edit=set_delegable,
        summary=lambda a: f"Task {a.task} {'can' if a.delegable else 'cannot'} be delegated",
        strict=False,
    ),
    "set_not_done_by": Tool(
        "Keep whoever did certain earlier tasks of a case from doing one task (a verdict is not"
        " given by whoever filled in the checklist). An approval keeps its task's doer out by"
        " itself.",
        NotDoneBy,
        edit=set_not_done_by,
        summary=lambda a: (
            f"{a.task} is not done by whoever did {', '.join(a.steps)}"
            if a.steps
            else f"Anyone it is for may do {a.task}"
        ),
        strict=False,
    ),
    "set_draft_visibility": Tool(
        "Set who sees the answers saved on one task before it is submitted (only its holder by"
        " default).",
        DraftVisibility,
        edit=set_draft_visibility,
        summary=lambda a: f"Saved answers of {a.task} visible to: {a.visible_to}",
        strict=False,
    ),
    "set_on_return": Tool(
        "Set what one task's form opens with when the task comes back to be done again (its"
        " previous answers by default).",
        OnReturn,
        edit=set_on_return,
        summary=lambda a: f"{a.task} opens with, when it comes back: {a.opens_with}",
        strict=False,
    ),
    "set_holds_stage": Tool(
        "Set whether a stage waits for one task (it does by default), and if not, what happens to"
        " the task when its stage ends while it is still open.",
        HoldsStage,
        edit=set_holds_stage,
        summary=lambda a: (
            f"Its stage waits for {a.task}"
            if a.holds_stage
            else f"{a.task} doesn't hold its stage; when it ends: {a.at_stage_end}"
        ),
        strict=False,
    ),
    "set_performer": Tool(
        "Set who does a task, replacing its performer. Nothing else changes. A person field that"
        " may be empty by then needs a `fallback`: the level or role that gets the task instead.",
        PerformerIn,
        edit=set_performer,
        summary=lambda a: f"Performer of {a.task_id} set",
        strict=False,
    ),
    "move_task": Tool(
        "Move a task within its stage or to another one, or into a lane or branch of a block"
        " (into).",
        TaskMove,
        edit=move_task,
        summary=lambda a: f"Moved {a.task_id} to {a.stage}",
        strict=False,  # `into` (#215) is past the strict tools' cap on nullable parameters
    ),
    "remove_task": Tool(
        "Remove a task, or a start-case or rule step, from its stage. The last one may go too:"
        " the stage then needs a new step before Publish.",
        TaskToRemove,
        edit=remove_task,
        summary=lambda a: f"Removed task: {a.task_id}",
    ),
    "add_decision": Tool(
        "Add a decision block to a stage: branches, each a rule and its new tasks, and what"
        " runs when none holds. mode first: the first branch that holds (an approval only above"
        " a threshold, say); mode all: every branch that holds, at once (IT if a laptop is"
        " needed, Facilities if a desk is). Rules read only fields filled earlier. A task in a"
        " branch may send back only to an earlier task of its branch or of a sequence around it.",
        DecisionIn,
        edit=add_decision,
        summary=lambda a: f"Added decision: {a.name}",
        strict=False,
    ),
    "update_decision": Tool(
        "Set a decision's name, mode and branches (labels and rules), all of them, from"
        " get_overview. Existing branches keep their tasks (steps null); new ones come last with"
        " their tasks. Move tasks in or out with move_task.",
        DecisionChanges,
        edit=update_decision,
        summary=lambda a: f"Updated decision: {a.key}",
        strict=False,
    ),
    "add_parallel": Tool(
        "Add a parallel block to a stage: two or more lanes of new tasks that run at once; the"
        " stage goes on once every lane is done. A lane's tasks may branch, approve and send back"
        " within the lane, never into another lane.",
        ParallelIn,
        edit=add_parallel,
        summary=lambda a: f"Added {len(a.lanes)} parallel lanes: {a.key}",
        strict=False,
    ),
    "add_for_each": Tool(
        "Add a for-each block to a stage: new tasks that run once per item of a list field"
        " (a multi_select's picked options, a checklist's ticked items, a line_items field's"
        " rows) filled before it, every item at once or (order sequential) one at a time; each"
        " task shows its item, and the stage goes on once every item is done, or (sequential)"
        " once `until` holds. Its tasks can't jump out of the block or end the stage, and an"
        " approval inside has one approver per step.",
        ForEachIn,
        edit=add_for_each,
        summary=lambda a: f"Added a for-each over {a.field}: {a.key}",
        strict=False,
    ),
    "add_lane": Tool(
        "Add a lane of new tasks to a parallel block.",
        LaneIn,
        edit=add_lane,
        summary=lambda a: f"Added a lane to {a.block}",
        strict=False,
    ),
    "remove_lane": Tool(
        "Remove a lane from a parallel block, its tasks too (a lane always holds at least one"
        " step, so ask the owner first and send confirmed: true). A block left with one lane"
        " becomes that lane's tasks.",
        LaneRef,
        edit=remove_lane,
        summary=lambda a: f"Removed lane {a.lane} of {a.block}",
        strict=False,
    ),
    "remove_step_block": Tool(
        "Remove a decision, parallel or for-each block from a stage (ask the owner first):"
        " keep_steps leaves its tasks in its place, one after the other; else they go too.",
        StepBlockRef,
        edit=remove_step_block,
        summary=lambda a: f"Removed block {a.block}" + (", kept its tasks" if a.keep_steps else ""),
        strict=False,
    ),
    "set_outcomes": Tool(
        "Set a task's decision buttons and where each one leads.",
        Outcomes,
        edit=set_outcomes,
        summary=lambda a: (
            f"Outcomes of {a.task_id}: " + (", ".join(o.label for o in a.outcomes) or "submit")
        ),
    ),
    "set_skip_if": Tool(
        "Skip a task when a rule holds (the case goes on with the next step), or clear its rule"
        " (condition null). The rule reads what is filled or decided before the task.",
        SkipIf,
        edit=set_skip_if,
        summary=lambda a: f"Skip rule of {a.task_id}: " + ("set" if a.condition else "none"),
        strict=False,
    ),
    "set_routes": Tool(
        "Set where a task leads by rules, after it is submitted: each route jumps to a step that"
        " already exists in the stage, closes the case or ends the stage, past the task's own"
        " approval steps if it has any; when no rule holds the next step follows. On a task with"
        " decision buttons each route names the button it follows (`outcome`): once that is chosen"
        " its rules decide, and when none holds the button's own `to`. Steps that run only in"
        " some cases are a decision (add_decision). A route back reads what a step on the way"
        " round fills again, or the case would be sent back every time.",
        Routes,
        edit=set_routes,
        summary=lambda a: (
            f"Routes of {a.task_id}: " + (", ".join(r.label for r in a.routes) or "none")
        ),
        strict=False,
    ),
    "set_approval_chain": Tool(
        "Set the levels that approve a task, in order; each can approve, reject or send back."
        " The approval steps run right after the task, so don't add a separate review task for"
        " the same levels: it would be approved twice. Whoever submitted the task can't"
        " approve it. on_reject says whether a reject rejects the case, closes it, ends only this"
        " stage, or sends it back to a task. A step's `when` asks it only for some cases (the CFO"
        " above an amount), and `approver` names someone by the case (a level above the initiator,"
        " their manager). A step's mode asks several people of the level: all of `of` must"
        " approve, or at_least `k` of `of`; each is a different person. A step may have its own"
        " `name` and a small `form` the approver fills in as they approve, and `needed_by` names"
        " the later stages that can't start without it. The chain replaces the"
        " old one whole: read it with get_task first.",
        ApprovalChain,
        edit=set_approval_chain,
        explain=chain_deadlines,
        strict=False,  # `when` and `approver` are open objects, checked by zm_schema
        summary=lambda a: (
            f"Approval of {a.task_id}: " + (" → ".join(_chain_words(c) for c in a.chain) or "none")
        ),
    ),
    "set_sla": Tool(
        "Set, change or clear (sla null) a task's SLA: a due date, reminders, escalation to"
        " another level, role or person, and what happens past the deadline, each counted from"
        " the due date. Give only the parts to change. `on` picks the performer's step or the"
        " task's approval steps, `approval_step` one of them.",
        SlaIn,
        edit=set_sla,
        explain=sla_words,
        summary=lambda a: (
            f"SLA {'cleared' if a.sla is None else 'set'} on {a.task_id}"
            + (f", approval {a.approval_step}" if a.approval_step is not None else "")
        ),
        strict=False,
    ),
    "add_document_slot": Tool(
        "Ask for a file at a task: a new document field with its rule, added as a row at the end"
        " of one section of the task's form (null section = its `Documents` section, made if"
        " missing, with no audience); a task with no form gets one of its own. required_if"
        " makes it required only when a rule holds;"
        " min_files and max_files let it take several files.",
        DocumentSlot,
        edit=add_document_slot,
        summary=lambda a: f"Added: {a.label}",
        explain=explain_document_slot,
        strict=False,  # a free-form rule: checked by the draft's validation
    ),
    "update_document_slot": Tool(
        "Change a document slot's label, accepted types, size, versions or required; null keeps a"
        " value. Only for a document field.",
        DocumentSlotChanges,
        edit=update_document_slot,
        summary=lambda a: f"Updated slot: {a.key}",
        strict=False,
    ),
    # forms
    "add_field": Tool(
        "Define a new field, with its checks (validate), when it shows (visible_if) or is"
        " required (required_if), and who a user field may pick (pick_from: department levels,"
        " roles, the case's region); place it on a form with arrange_form.",
        NewField,
        edit=add_field,
        summary=lambda a: f"Added: {a.label}{_unit_said(a)}",
        strict=False,  # free-form rules: checked by the draft's validation
    ),
    "add_list": Tool(
        "Add a data list (master data such as cost centres, cities or projects): its columns."
        " The client admin keeps its rows on the Lists page, so a new row needs no publish. A"
        " lookup field picks one of its rows (and fills fields from it); a select or"
        " multi_select takes its options from it with options_from.",
        NewList,
        edit=add_list,
        summary=lambda a: f"Added list: {a.label}",
    ),
    "update_list": Tool(
        "Set a data list's label and columns, all of them (start from get_overview). Its rows"
        " are the client admin's: you never read or change them.",
        NewList,
        edit=update_list,
        summary=lambda a: f"Changed list: {a.label}",
    ),
    "update_field": Tool(
        "Set a field's label, options, whether it is required, its checks (validate), when it"
        " shows (visible_if) or is required (required_if) and who a user field may pick"
        " (pick_from), all of them (start from get_form): empty options or a null rule clears it."
        " Its key and type never change.",
        FieldChanges,
        edit=update_field,
        summary=lambda a: f"Updated field: {a.key}{_unit_said(a)}",
        explain=explain_field,
        strict=False,  # free-form rules: checked by the draft's validation
    ),
    "remove_field": Tool(
        "Hides the field from new forms; the key and every stored value stay, so it's safe for"
        " fields running cases have filled. Refused while a page's block, a date rule, a schedule,"
        " a unique rule or a field's pick_from uses it; the refusal lists them.",
        FieldRef,
        edit=remove_field,
        unused=_field_unused,
        summary=lambda a: f"Hid field: {a.key}",
    ),
    "remove_form": Tool(
        "Remove a form. Refused while a task or a flow's start uses it; the refusal lists them.",
        FormToRemove,
        edit=remove_form,
        unused=_form_unused,
        summary=lambda a: f"Removed form: {a.form}",
        strict=False,
    ),
    "arrange_form": Tool(
        "Lay out a form on the 12-column grid: its sections, rows and cells, replacing the old"
        " layout.",
        FormLayout,
        edit=arrange_form,
        summary=lambda a: f"Arranged form: {a.form}",
    ),
    # pages, blocks and the menu, from the layout and block manifests
    "list_brand_assets": Tool(
        "The client's brand images (key and alt text) a block's `image` prop can name, and"
        " whether a logo and mark were uploaded. Only the owner uploads them, in the console.",
        NoArgs,
        read=list_brand_assets,
    ),
    "list_layouts": Tool(
        "The page layouts: their regions, the blocks each region takes (and at most how many),"
        " and what a page of the layout needs (`requires`).",
        NoArgs,
        read=list_layouts,
    ),
    "list_blocks": Tool(
        "The blocks a page can show: what each is and where it goes (`goes_in`: each layout's"
        " regions that take it), and `recipes`: how to put them together into Home, a list and a"
        " case page. Call it before you add or change a page; get_block_manifest gives a block's"
        " props.",
        NoArgs,
        read=list_blocks,
    ),
    "get_block_manifest": Tool(
        "One block's manifest: what it shows, where it goes (`goes_in`, as list_blocks) and the"
        " JSON Schema of its props, where `x-zm-holds` says what a string names (a `field` is one"
        " the flow fills, a `start_field` one on its start form) and `x-zm-or` the other"
        " values it takes.",
        BlockName,
        read=get_block_manifest,
    ),
    "get_page": Tool(
        "One page as the draft holds it: its layout, department and flow, and each region's"
        " blocks in order (0 first) with their props.",
        PageRef,
        read=get_page,
    ),
    "set_page": Tool(
        "Add a page, or set a page's layout, department, flow, audience and a case page's tabs"
        " (their order and names), all of them (start from get_overview): a null one clears it."
        " Its blocks stay.",
        PageIn,
        edit=set_page,
        summary=lambda a: f"Page {a.key}: {a.layout}",
    ),
    "place_block": Tool(
        "Put a block, with its props, in a region of a page. Refused when a prop names a field,"
        " flow, stage or other thing that doesn't exist; the refusal says the nearest name.",
        NewBlock,
        edit=place_block,
        summary=lambda a: f"Placed {a.block} on {a.page}",
        strict=False,
    ),
    "update_block": Tool(
        "Set a placed block's props, all of them (start from get_page). Names in them are checked"
        " as place_block does.",
        BlockProps,
        edit=update_block,
        summary=lambda a: f"Updated a block on {a.page}",
        strict=False,
    ),
    "remove_block": Tool(
        "Take a block off a page.",
        BlockAt,
        edit=remove_block,
        summary=lambda a: f"Removed a block from {a.page}",
    ),
    "remove_page": Tool(
        "Remove a page. Refused while a menu item opens it.",
        PageToRemove,
        edit=remove_page,
        unused=_page_unused,
        summary=lambda a: f"Removed page: {a.page}",
        strict=False,
    ),
    "set_nav": Tool(
        "Set the app's menu, replacing it: the pages it opens, in order, and who sees each.",
        Nav,
        edit=set_nav,
        summary=lambda a: "Menu: " + (", ".join(i.label for i in a.items) or "empty"),
    ),
    "add_nav_item": Tool(
        "Add one item to the menu, keeping the rest; null index = at the end, null visible_to ="
        " everyone.",
        NavItemAt,
        edit=add_nav_item,
        summary=lambda a: f"Menu item added: {a.label}",
        strict=False,
    ),
    "remove_nav_item": Tool(
        "Remove a page's item from the menu, keeping the rest.",
        NavRef,
        edit=remove_nav_item,
        summary=lambda a: f"Menu item removed: {a.page}",
        strict=False,
    ),
    "apply_batch": Tool(
        "Run up to 200 edits as one change: all or nothing, one undo. ops: [{tool, args}] with"
        " each tool's own arguments, no draft_sha256. Takes every tool that edits the draft,"
        " removals, levels and moves included (not a read, undo_change, reset_draft or"
        " import_fragment). The draft, what a removal leaves in use, and the people and cases it"
        " concerns are checked once, on the end result: so one batch can add a department, move"
        " people to it and remove the old one. Confirm with the owner first when an op needs it."
        " An error names the op's 0-based index.",
        Batch,
        edit=apply_batch,
        explain=explain_batch,
        summary=lambda a: a.label,
        strict=False,
    ),
    "undo_change": Tool(
        "Undo one of your changes to the draft: the last one made in this conversation, or the one"
        " `change_id` names (each edit answers its own). Changes made after it, in another session"
        " or by someone else, stay; when one of them touched the same part or builds on it, the"
        " undo is refused and names it.",
        Undo,
        act=undo_change,
    ),
    "reset_draft": Tool(
        "Replace the whole draft with a template or another client's published release"
        " (owner-confirmed; logged; undo_change restores it).",
        ResetDraft,
        act=reset_draft,
        strict=False,
    ),
    "import_fragment": Tool(
        "Copy a flow or one stage, with the fields, forms, departments and sub-flows it needs,"
        " from this draft, a template or another client's published release. Colliding ids get"
        " your prefix.",
        ImportFragment,
        act=import_fragment,
        strict=False,
    ),
    # checks
    "validate_draft": Tool(
        "Every problem in the draft, each with its path; ok when there is none. `gaps` lists"
        " what the draft is missing, as next_steps does.",
        NoArgs,
        read=validate_draft,
    ),
    "next_steps": Tool(
        "The build procedure's state. `phase`: the first phase with a gap that stops Publish"
        " (1 Brief, 2 Lifecycle, 3 Steps and forms, 4 Rules, 5 Time and automation, 6 Views,"
        " 7 Proof, 8 Rehearse, 9 Release), null when nothing does (Publish also runs the"
        " engine's own check: check_publish). `release_phase`: the first phase that holds up"
        " Release to client, null when none does. `ask`: the brief's open items, to ask the owner"
        " in one message. `session`: while a client is set up, the brief's part that is open"
        " (`part`, null once all are settled) and what is left to ask in it (`ask`, each with"
        " the `id` to record it under and a `default` to offer); follow it before `phase`, as"
        " get_procedure says; a named change to a client that is set up needs none of it."
        " `phases`: how many gaps each phase has and the brief parts it builds. `gaps`: every"
        " gap, errors first, with its `rule`, `severity` (an error stops Publish), `path`,"
        " `message`, `phase`, the `tool` that closes it (empty: a person does, in the console or"
        " on People) and `stops`: `publish`, `release` (only Release to client, while the client"
        " is in rehearsal; most of phases 8 and 9 are a person's to close) or null. Publish and"
        " Release decide these the same way. A gap with `passed` was let through by a person, for"
        " the reason it gives; only a person can, in the console."
        " `paths_proved` gaps (phase 7) name the paths (branches, routes, buttons that jump, skip"
        " rules, conditional stages, rejects, send-backs, waits, events, watches, broadcasts,"
        " connectors, a stage started by another's step and what happens when that step can't,"
        " rule table rows) not proved on this draft; `scripts` holds a skeleton for each of the"
        f" first {SCRIPTS} with the `tool` that proves it: fill in its values and run it with that"
        " tool (simulate_case, or test_rule_table for a row), then call this again for the next"
        " ones. Call it first, and again after each set of edits until no error is left.",
        NoArgs,
        read=next_steps,
    ),
    "check_publish": Tool(
        "Deploys the draft to the sandbox engine and deletes it again: what the process engine"
        " would say at Publish, each message naming the elements it means. Nothing reaches the"
        " client's own engine.",
        NoArgs,
        read=check_publish,
    ),
    "simulate_case": Tool(
        "Walks one made-up case of a flow on the sandbox engine by a script: the start form's"
        " values, then each step completes an open task with its values and button, runs every"
        " open task on its first button (`auto`), lets time pass (`advance`, e.g. P2D) so"
        " timers fire, sends an event with the values its `sets` fill (`event`, as the webhook"
        " would), sends a broadcast to the case in a stage (`broadcast` with `stage`), or holds,"
        " resumes or withdraws the case (`control`, on a flow that offers it; a held case's tasks"
        " and timers wait). A"
        " connector's step is completed like a task, as the other system: values for its"
        " outputs, or the outcome `refused`; so is a step that opens another flow's case: the"
        " outcome says how that case ended when it waits (`rejected`, `withdrawn`). Answers who"
        " each task went to, the path taken (branches, lanes), timers, what is still open, the"
        " stages' state and the paths it proved (`proved`). A move the engine didn't take"
        " (an event no wait is open for, a broadcast while the case isn't in that stage, a task"
        " while the case is on hold) is listed under `refused` and the run goes on. Holds no real"
        " data; deleted afterwards.",
        CaseScript,
        read=simulate_case,
        strict=False,  # the form values are free-form
    ),
    "test_rule_table": Tool(
        "Deploys the draft to the sandbox engine, evaluates one rule table there on the values"
        " you give (its inputs by field key, only those) and answers the row that matched (from 1,"
        " null for none) and its outputs; for a table that collects, every row that matched"
        " (`rows`) and the value its field gets (`result`). The rows it matched are proved on this"
        " draft (`proved`)."
        " Nothing reaches the client's own engine.",
        RuleTableTry,
        read=test_rule_table,
        strict=False,  # the values are free-form
    ),
    "test_condition": Tool(
        "Evaluates a rule (a skip_if, a route's or a branch's when) on sample values: whether it"
        " holds, and why. Changes nothing, and needs no sandbox.",
        ConditionTry,
        read=test_condition,
        strict=False,  # the rule and the values are free-form
    ),
    "explain_flow": Tool(
        "The flow in plain words: who starts it, each stage and what it waits for, each step and"
        " who does it, every condition, approval chain, SLA and exit.",
        FlowToRead,
        read=explain_flow,
    ),
    "diff_vs_live": Tool(
        "What publishing the draft would change against the live release: `groups` says every"
        " change in plain words (people and access, flow, forms, deadlines, pages), access,"
        " controls, deadlines and the calendar included; the other lists name the keys of"
        " changed stages, tasks, fields, rules, brief items and pages.",
        NoArgs,
        read=diff_vs_live,
    ),
}


def definitions() -> list[Doc]:
    """The tools as the Messages API takes them. Only the edits are strict (but those taking a
    block's props): Anthropic caps strict tools and their union and optional parameters per
    request (test_tools checks the totals), and every call is validated here anyway."""
    return [
        {
            "name": name,
            "description": t.description,
            "input_schema": _schema(t.args, strict := t.edit is not None and t.strict),
            "strict": strict,
        }
        for name, t in TOOLS.items()
    ]


def _schema(args: type[BaseModel], strict: bool) -> Doc:
    """The arguments' JSON schema. A strict tool's names every property as required: the API caps
    the optional ones, and a model that must fill each writes null or [] where there is none."""
    found = args.model_json_schema()
    for node in _objects(found) if strict else ():
        node["required"] = list(node["properties"])
        for p in node["properties"].values():
            p.pop("default", None)
    return found


def _objects(node: Any) -> Iterator[Doc]:
    """Every object schema with properties inside a JSON schema, `$defs` included."""
    if isinstance(node, dict):
        if isinstance(node.get("properties"), dict) and node.get("type") == "object":
            yield node
        for v in node.values():
            yield from _objects(v)
    elif isinstance(node, list):
        for v in node:
            yield from _objects(v)


SHAPE_NAMES = 8
"""How many of a closed list's values a shape spells out (the icons are over a hundred)."""


def shape(args: type[BaseModel]) -> str:
    """The arguments in one line, for the answer to a call that didn't fit (issue 536), e.g.
    `{department: string, levels: [{name: string, scope?: "own" | "all" | null}]}`; `?` may be left
    out. Without `draft_sha256`, which every edit takes and no op of a batch does."""
    schema = args.model_json_schema()
    defs = schema.get("$defs", {})

    def words(node: Doc, inside: tuple[str, ...]) -> str:
        if ref := node.get("$ref"):
            name = ref.rpartition("/")[2]
            return name if name in inside else words(defs[name], (*inside, name))
        if "const" in node:
            return json.dumps(node["const"])
        if "enum" in node:
            some = [json.dumps(v) for v in node["enum"][:SHAPE_NAMES]]
            return " | ".join(some + ["…"] * (len(node["enum"]) > SHAPE_NAMES))
        if many := node.get("anyOf") or node.get("oneOf"):
            return " | ".join(dict.fromkeys(words(n, inside) for n in many))
        if node.get("type") == "array":
            return f"[{words(node.get('items', {}), inside)}]"
        if "properties" in node:
            must = node.get("required", [])
            return (
                "{"
                + ", ".join(
                    f"{k}{'' if k in must else '?'}: {words(p, inside)}"
                    for k, p in node["properties"].items()
                    if k != "draft_sha256"
                )
                + "}"
            )
        return str(node.get("type", "any"))

    return words(schema, ())


MAX_DATA = 40_000
"""Characters of JSON a result's `data` keeps (about 10k tokens; Matrix Retail's overview is a
quarter of it); past it, `data` is that much of its JSON text."""
MAX_ERRORS = 50


def _fit(result: Result) -> Result:
    """`result` cut to MAX_DATA and MAX_ERRORS, with `truncated` when it was."""
    if len(result.get("errors", [])) > MAX_ERRORS:
        result = {**result, "errors": result["errors"][:MAX_ERRORS], "truncated": True}
    if "data" in result and len(found := json.dumps(result["data"])) > MAX_DATA:
        # no sha for a read the agent couldn't see whole: an edit needs one of a full read
        result = {k: v for k, v in result.items() if k != "draft_sha256"}
        result = {**result, "data": found[:MAX_DATA], "truncated": True}
        cut = "(cut: read the parts with get_task, get_form or get_page)"
        result["summary"] = f"{result.get('summary', '')} {cut}".strip()
    return result


def _named(doc: Doc, a: BaseModel) -> BaseModel:
    """`a` with the task it names given by its name, for the change chip a person reads ("Outcomes
    of Activate store", not of `ma_activate`)."""
    ids = {k: v for k in ("task_id", "task") if isinstance(v := getattr(a, k, None), str)}
    if not ids:
        return a
    names = {t["id"]: t["name"] for _, t in _tasks(doc, steps=True) if t.get("name")}
    return a.model_copy(update={k: names[v] for k, v in ids.items() if v in names})


def _ops_of(name: str, tool: Tool, a: Any) -> list[BatchOp]:
    """The edits a call makes: a batch's, else its own."""
    return _batch_ops(a) if name == "apply_batch" else [BatchOp("", tool, a)]


async def _object_first(conn: AsyncConnection, before: Doc, after: Doc) -> None:
    """Issue 229: a new client's process comes after what a case is about, whether in a flow of its
    own or in the blank template's. Judged on the end result, so one batch may hold both. A draft
    whose brief doesn't hold the session's questions (one from before it, a template's) and a
    client with a release aren't new."""
    if all(before.get(k) == after.get(k) for k in ("flows", "subflows")):
        return
    left = object_unsettled(after)
    if left and await releases.active_release(conn) is None:
        raise Conflict(
            "No flow can be added or changed before the owner has said what a case is about. Ask"
            " them, and record the answers with set_brief first or in the same batch:"
            f" {', '.join(left)}"
        )


def _patch_of(tool: Tool, doc: Doc, a: Any) -> Patch:
    assert tool.edit is not None
    patch = tool.edit(doc, a)
    if tool.unused is not None:
        tool.unused(doc, drafts._apply(doc, patch), a)
    return patch


KEEPS_NAMES = {"load_template"}
"""Edits that bring a whole document, whose fields keep the names they have."""


def _engine_names(doc: Doc) -> dict[str, tuple[str, str] | None]:
    """The `reserved_names` of a draft as it is stored: other parts of it may be broken still."""
    units = [*doc.get("flows", []), *(doc.get("subflows") or {}).values()]
    stages = [s for unit in units for s in unit.get("stages", []) if "key" in s]
    steps = [t for s in stages for t in steps_in(stage_steps(s)) if "id" in t]
    rules = (doc.get("rules") or {}).items()
    return reserved_names(
        [s["key"] for s in stages],
        [t["id"] for t in steps if not is_step(t)],
        [t["id"] for t in steps if "start_case" in t],
        {k: [o["key"] for o in r.get("outputs", []) if "key" in o] for k, r in rules},
        doc.get("limits") or {},
    )


def _taken_names(doc: Doc) -> dict[str, tuple[str, str] | None]:
    """The names no new field may have: `_engine_names`, `sum`, which is a formula's own word, and
    those a rule reads a line-items field's total and row count as. Validation doesn't refuse the
    last until a rule reads one: a live release may have such a field."""
    lists = [k for k, f in doc.get("fields", {}).items() if f.get("type") == "line_items"]
    totals = {v: ("line-items field", k) for k in lists for v in (sum_var(k), count_var(k))}
    return {"sum": None, **totals, **_engine_names(doc)}


def _reserved(doc: Doc) -> set[str]:
    """The fields whose name is taken. Not a hidden one: nothing new can read it, and it can be
    neither renamed nor removed."""
    names = _taken_names(doc)
    return {k for k, f in doc.get("fields", {}).items() if k in names and not f.get("hidden")}


def _newly_reserved(before: Doc, after: Doc) -> list[str]:
    """The fields that have a taken name only after an edit (issue 485)."""
    parts = ("fields", "flows", "subflows", "rules", "limits")
    if all(before.get(k) == after.get(k) for k in parts):
        return []
    try:
        return sorted(_reserved(after) - _reserved(before))
    except (TypeError, AttributeError, KeyError):  # not a draft's shape: its validation says so
        return []


def _no_reserved(before: Doc, after: Doc) -> None:
    """Issue 485: refuses an edit after which a field has a name the engine uses: a new field, or
    one a new stage, step or rule table takes the name of. No rule could read it, which would show
    only once one does, and a field's key never changes. One the draft had already may stay."""
    new = _newly_reserved(before, after)
    if not new:
        return
    name, names, fields = new[0], _taken_names(after), after["fields"]
    whose = names[name]

    def free(key: str, word: str, sets: Callable[[str], Iterable[str]], used: Any = ()) -> str:
        """`<key>_<word>`, numbered while it is `used` or a name it `sets` is taken too; the key cut
        so that a field may have the whole (41 characters)."""
        ends = (f"_{word}{'' if n == 1 else n}" for n in itertools.count(1))
        tries = (key[: 41 - len(end)] + end for end in ends)
        return next(
            k
            for k in tries
            if k not in used and not any(x in names or x in fields for x in sets(k))
        )

    if whose is None or name not in before.get("fields", {}):
        sets = f"the engine sets for {whose[0]} '{whose[1]}'" if whose else "the engine uses itself"
        raise Conflict(
            f"'{name}' can't be a field's key: it is a name {sets}, so no rule could read the"
            f" field. Use another, e.g. '{free(name, 'value', lambda k: [k])}'"
        )
    what, key = whose
    made = [n for n, w in names.items() if w == whose]  # every name the thing gives
    if what == "rule table" and key in (before.get("rules") or {}):  # it only gained an output
        output, own = name[len(rule_tables.var(key, "")) :], after["rules"][key]["outputs"]
        other = free(output, "value", lambda o: [rule_tables.var(key, o)], {o["key"] for o in own})
        raise Conflict(
            f"'{output}' can't be an output of the rule table '{key}': the engine sets '{name}'"
            f" for it, which is a field, and no rule could read that field then. Use another key"
            f" for the output, e.g. '{other}'"
        )

    def given(other: str) -> list[str]:
        if what == "limit":
            return [limit_var(other)]
        return [f"m_{other}" if n == f"m_{key}" else other + n[len(key) :] for n in made]

    used = {w[1] for w in names.values() if w and w[0] == what} | set(after.get("rules") or {})
    word = "items" if what == "line-items field" else what.split()[-1]
    raise Conflict(
        f"'{key}' can't be the key of a {what}: the engine sets '{name}' for it, which is a field,"
        f" and no rule could read that field then. Use another, e.g."
        f" '{free(key, word, given, used | set(fields))}'"
    )


def _import_names(before: Doc, after: Doc) -> str:
    """Issue 485, of an import: 409 when a stage, step or rule table it brings takes the name of a
    field the draft has, which another prefix settles; what to add to its summary for a field it
    brings under a taken name, which keeps its name."""
    names, had = _taken_names(after), before.get("fields", {})
    new = _newly_reserved(before, after)
    for name in new:
        if name in had and (whose := names[name]):
            raise Conflict(
                f"The imported {whose[0]} would be '{whose[1]}', for which the engine sets"
                f" '{name}': that is a field of this draft, and no rule could read it then. Pass"
                " another prefix"
            )
    if not new:
        return ""
    return "; no rule can read these fields, whose names the engine uses: " + ", ".join(new)


async def call(
    ctx: ClientContext,
    author: UUID,
    name: str,
    args: Any,
    conversation_id: UUID | None = None,
    change_request_id: UUID | None = None,
    via: str | None = None,
) -> Result:
    """Run one tool call for `ctx`'s client; every refusal comes back as `ok: false`. A read of
    the draft and a done edit answer the draft's `draft_sha256`, which the next edit names. An
    edit is logged with the conversation and, when it applies one, the change request (#46);
    `via` (e.g. `mcp`, #179) logs it as `<via>:<tool>`."""
    return _fit(await _call(ctx, author, name, args, conversation_id, change_request_id, via))


async def _call(
    ctx: ClientContext,
    author: UUID,
    name: str,
    args: Any,
    conversation_id: UUID | None,
    change_request_id: UUID | None = None,
    via: str | None = None,
) -> Result:
    tool = TOOLS.get(name)
    if tool is None:
        return {"ok": False, "summary": f"No tool '{name}'"}
    try:
        a = tool.args.model_validate(args)
        if tool.act is not None:
            return await tool.act(ctx, author, a, By(conversation_id, via))
        if tool.read is not None:
            return await tool.read(ctx, a)
        # the draft as it is now; apply_change refuses it if another is there by then
        doc, _ = await _draft(ctx)
        summary = tool.summary(_named(doc, a))
        if tool.explain is not None and (found := tool.explain(doc, a)):
            summary = f"{summary} ({found})"

        def edit(doc: Doc) -> Patch:
            patch = _patch_of(tool, doc, a)
            if name not in KEEPS_NAMES:
                _no_reserved(doc, drafts._apply(doc, patch))
            return patch

        began: str | None = None
        checked = [op for op in _ops_of(name, tool, a) if op.tool.check is not None]
        notes: list[str] = []

        async def check(conn: AsyncConnection, before: Doc, after: Doc) -> None:
            nonlocal began
            if name in ("set_brief", "apply_batch") and (at := session(before)).guided:
                began = at.part
            # a change request's flow was asked for by a client that has its cases
            if change_request_id is None and name != "load_template":
                await _object_first(conn, before, after)
            for op in checked:
                assert op.tool.check is not None
                with _named_by(op.who) if op.who else nullcontext():
                    notes.append(await op.tool.check(ctx, conn, before, after, op.args))

        if ctx.working is not None:
            if checked:  # nobody's people or cases are a working copy's to change
                raise UnprocessableContent("This can't be changed here")
            change = await ctx.working.apply(name, edit, summary, a.draft_sha256)
        else:
            change = await drafts.apply_change(
                ctx,
                author,
                f"{via}:{name}" if via else name,
                edit,
                summary,
                conversation_id,
                change_request_id,
                draft_sha256=a.draft_sha256,
                check=check,
            )
    except ValidationError as e:
        errors = [{"path": loc_to_path(x["loc"]), "message": x["msg"]} for x in e.errors()]
        said = "The arguments don't fit the tool"
        return {"ok": False, "summary": said, "errors": errors, "shape": shape(tool.args)}
    except ApiError as e:
        found: Result = {"errors": [x.model_dump() for x in e.errors]} if e.errors else {}
        if isinstance(e, DoesntFit):
            found["shape"] = e.shape
        return {"ok": False, "summary": e.detail or "Refused", **found}
    if change is None:  # the draft is still the one the agent read
        return {"ok": True, "summary": "Nothing changed", "draft_sha256": a.draft_sha256}
    done: Result = {
        "ok": True,
        "summary": summary + "".join(dict.fromkeys(notes)),
        "draft_sha256": change.after_sha256,
        "change_id": change.id,
    }
    if ctx.working is None and name in ("set_brief", "apply_batch"):
        now = (await _draft(ctx))[0]
        if then := _next(now):
            done["next"] = then
        if began is not None and session(now).settled.get(began):  # not one gone back to
            done["round_over"] = ROUNDS[began]  # the chat so far may be left out (`agent.loop`)
    return done
