"""What publishing a draft would change, in plain words (issue 538).

The comparison walks the workflow's own models (`zm_schema.models`), not a list of parts, so
every setting is compared: a new one shows up here by itself. What this file adds are the words
and the group each change is told under. Two tables hold them, `KINDS` (the things a workflow is
made of, matched between the two versions by key) and `LABELS` (what each setting is called); a
test walks the schema and fails for a setting with no label, so a new one gets its words with it.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from itertools import zip_longest
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, PrivateAttr

from zm_api.words import approver_words, rule_words, who_words
from zm_schema import models as m
from zm_schema.groups import group_id, role_group

GroupKey = Literal["people", "flow", "forms", "deadlines", "pages"]
GROUPS: dict[GroupKey, str] = {
    "people": "People and access",
    "flow": "Flow",
    "forms": "Forms",
    "deadlines": "Deadlines",
    "pages": "Pages",
}

MAX_LINES = 25
"""Lines a group keeps; fewer in a tool's answer that would be too long (`DiffGroup.shorter`)."""
MAX_LINE = 240
MAX_NAMES = 8
MAX_VALUE = 80
"""A value longer than this isn't quoted: the line only says that the setting changed."""


class DiffGroup(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    key: GroupKey
    title: str
    lines: list[str]
    """What changed, one line a thing, in the workflow's own names. A long list ends with how many
    more there are."""
    _more: int = PrivateAttr(0)
    """The changes `lines` leaves out; its last line says so when there are any."""

    @classmethod
    def of(cls, key: GroupKey, lines: Sequence[str], more: int) -> "DiffGroup":
        last = [f"and {more} more change{'' if more == 1 else 's'}"] if more else []
        out = cls(key=key, title=GROUPS[key], lines=[*lines, *last])
        out._more = more
        return out

    def shorter(self, keep: int) -> "DiffGroup":
        """The group with its first `keep` changes at most."""
        told = self.lines[:-1] if self._more else self.lines
        return self.of(self.key, told[:keep], self._more + len(told[keep:]))


# --- the words -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Kind:
    """A thing with a key of its own: what it is called, and where its changes are told."""

    one: str
    many: str
    group: GroupKey
    name: str = "name"
    """The property people know it by."""
    part: bool = False
    """Part of another thing: not told on its own when that one is new or gone too."""


STEP = Kind("step", "steps", "flow")
BLOCK = Kind("block of steps", "blocks of steps", "flow", "key", part=True)

KINDS: dict[type[BaseModel], Kind] = {
    m.Department: Kind("department", "departments", "people"),
    m.Level: Kind("level", "levels", "people", part=True),
    m.Role: Kind("role", "roles", "people"),
    m.Region: Kind("region", "regions", "people"),
    m.Flow: Kind("flow", "flows", "flow"),
    m.Subflow: Kind("shared stages", "sets of shared stages", "flow"),
    m.SubflowUse: Kind("use of shared stages", "uses of shared stages", "flow", "use"),
    m.Stage: Kind("stage", "stages", "flow"),
    m.Task: STEP,
    m.WaitStep: STEP,
    m.StartCaseStep: STEP,
    m.IntegrationStep: STEP,
    m.RuleStep: STEP,
    m.Parallel: BLOCK,
    m.Decision: Kind("decision", "decisions", "flow", part=True),
    m.ForEachBlock: BLOCK,
    m.Outcome: Kind("button", "buttons", "flow", "label", part=True),
    m.StatusDef: Kind("case status", "case statuses", "flow", "label", part=True),
    m.Watch: Kind("watch rule", "watch rules", "flow", "key", part=True),
    m.Broadcast: Kind("on-demand step", "on-demand steps", "flow", "label", part=True),
    m.StartRule: Kind("start rule", "start rules", "flow", "label", part=True),
    m.UniqueRule: Kind("unique rule", "unique rules", "flow", "label", part=True),
    m.RuleTable: Kind("rule table", "rule tables", "flow"),
    m.Limit: Kind("limit", "limits", "flow", "label"),
    m.EventDef: Kind("outside event", "outside events", "flow", "label"),
    m.BriefItem: Kind("setup question", "setup questions", "flow", "ask"),
    m.FieldDef: Kind("field", "fields", "forms", "label"),
    m.Form: Kind("form", "forms", "forms"),
    m.Section: Kind("form section", "form sections", "forms", "title", part=True),
    m.DataList: Kind("data list", "data lists", "forms", "label"),
    m.ListColumn: Kind("list column", "list columns", "forms", "label", part=True),
    m.DateRule: Kind("date rule", "date rules", "deadlines", "key"),
    m.Page: Kind("page", "pages", "pages"),
    m.NavItem: Kind("menu item", "menu items", "pages", "label"),
    m.Kpi: Kind("KPI", "KPIs", "pages", "label"),
    m.BrandImage: Kind("brand image", "brand images", "pages", "alt"),
}
BLOCKS = (m.Parallel, m.Decision, m.ForEachBlock)
KEYS = ("key", "id", "n", "page")
"""The property that says which thing it is, the first the model has."""

IGNORED = {
    (m.WorkflowV1, "schema_version"),  # the platform's, not the draft's
    (m.FieldDef, "since"),  # publish stamps both (S2-25)
    (m.FieldDef, "required_from_version"),
    (m.FlowControls, "delete"),  # told in full, a new flow's too: `_deletes`
}

# What each setting is called, by its name; `OWN_LABELS` where one name means two things.
LABELS: dict[str, str] = {
    "accent": "accent colour",
    "accept": "file types",
    "across": "also checked in",
    "action": "action",
    "add_step": "added step",
    "admins": "client admins may use it",
    "after": "waits for",
    "after_days": "days after it ends",
    "allow_reject": "may reject",
    "allow_self": "may approve their own work",
    "alt": "description",
    "amount": "amount",
    "answer": "answer",
    "approval": "approval",
    "approved": "when approved",
    "approver": "approver",
    "apps": "pages",
    "archive": "archive",
    "ask": "question",
    "at_stage_end": "when its stage ends",
    "before": "before",
    "belongs_to": "belongs to the case picked in",
    "block": "block",
    "branches": "branches",
    "brand": "brand",
    "brief": "setup questions",
    "broadcasts": "on-demand steps",
    "backdrop": "background",
    "by": "who may reassign",
    "calendar": "working calendar",
    "case_code": "case code",
    "case_code_from": "where the case code is",
    "case_label": "what a case is called",
    "case_label_plural": "what cases are called",
    "chain": "approvers",
    "channel": "sent by",
    "checks": "build checks",
    "cleanup": "clean-up steps",
    "clock": "deadlines during a hold",
    "close": "close",
    "close_case": "closes the case",
    "columns": "columns",
    "compare": "compared with",
    "condition_matrix": "rule table advice",
    "comment_required": "asks for a comment",
    "connection": "connection",
    "connector": "connector",
    "controls": "case controls",
    "copy_fields": "copied fields",
    "correct_by": "who may correct values",
    "count": "days counted",
    "country": "country",
    "counts": "cases counted",
    "currency": "currency",
    "date_on_day_off": "a deadline's date on a day off",
    "date_rules": "date rules",
    "day_end": "end of the day",
    "default_from": "starts from",
    "delegable": "may be delegated",
    "department": "department",
    "departments": "departments",
    "do": "action",
    "document": "document rules",
    "did": "whoever did",
    "documents_from": "documents asked for, named by",
    "draft_visible_to": "who sees its saved answers",
    "due": "due",
    "enabled": "on",
    "end": "at the end",
    "end_stage": "ends the stage",
    "escalate": "escalation",
    "escalate_action": "what escalating a step by hand does",
    "escalate_to": "who a step may be escalated to",
    "event": "event",
    "events": "outside events",
    "every": "repeats every",
    "exceptions": "except",
    "extend_by": "who may give more time",
    "fallback": "otherwise",
    "field": "field",
    "fields": "fields",
    "filler_seed": "filler picture",
    "fills": "values it fills in",
    "flow": "flow",
    "flows": "flows",
    "focal": "focus point",
    "for_each": "once for each",
    "form": "form",
    "forms": "forms",
    "formula": "formula",
    "from_": "from",
    "go_on_without": "who may let the case go on without it",
    "help": "help text",
    "hidden": "hidden",
    "hidden_below_level": "hidden below",
    "hit": "which rows count",
    "hold": "hold",
    "holder": "whoever holds a step may give it away",
    "holds_stage": "its stage waits for it",
    "icon": "icon",
    "id": "key",
    "if_all_barred": "if everyone who may approve did the work",
    "if_not_met": "if what it waits for can't happen",
    "if_reopened": "when the step is reopened",
    "images": "pictures",
    "in_kpis": "counted in past figures",
    "inputs": "inputs",
    "integration": "connector",
    "into": "fills",
    "items": "questions",
    "junk": "moving to Junk",
    "k": "approvals needed",
    "keep_versions": "keeps old versions",
    "key": "key",
    "kpi_scope": "whose cases the KPIs count",
    "kpis": "KPIs",
    "label": "label",
    "lanes": "lanes",
    "layout": "layout",
    "level": "level",
    "levels": "levels",
    "limit": "at most",
    "link": "linked to its source",
    "list": "list",
    "limits": "limits",
    "lists": "data lists",
    "locale": "currency and formats",
    "logo": "logo",
    "map": "values it passes on",
    "mark": "small logo",
    "match": "how values are compared",
    "max": "highest value",
    "max_date": "latest date",
    "max_files": "most files",
    "max_length": "most characters",
    "max_days": "most days in all",
    "max_mb": "largest file (MB)",
    "max_open": "most open at once",
    "may": "may do to a case they see",
    "memberships": "levels they hold",
    "message": "message",
    "missing_values": "a value that may be missing",
    "min": "lowest value",
    "min_conditions": "fewest conditions",
    "min_date": "earliest date",
    "min_fields": "fewest fields",
    "min_files": "fewest files",
    "min_length": "fewest characters",
    "min_rows": "fewest rows",
    "mode": "how it is decided",
    "moves": "people who move",
    "multiple": "several people",
    "must_be": "answers accepted",
    "name": "name",
    "nav": "menu",
    "needed_by": "stages that can't start without it",
    "notify": "notifications",
    "number_format": "number format",
    "of": "people who decide",
    "offset": "days from the date",
    "on": "when",
    "on_breach": "when overdue",
    "on_clash": "on a clash",
    "on_conflict": "when someone else changed it meanwhile",
    "on_error": "when refused",
    "on_reject": "a reject",
    "not_done_by": "not by whoever did",
    "on_return": "opens with, when it comes back",
    "on_timeout": "when nothing comes",
    "only": "only",
    "opens": "opens",
    "options": "options",
    "options_from": "options from a list",
    "or_above": "or above",
    "order": "order",
    "org": "organisation",
    "otherwise": "otherwise",
    "output": "output",
    "outputs": "outputs",
    "outcomes": "buttons",
    "pages": "pages",
    "part": "part",
    "pattern": "pattern",
    "people": "people who hold several positions",
    "per": "shown per",
    "performer": "who does it",
    "performers": "who may start",
    "pick_from": "who may be picked",
    "priority": "priority",
    "props": "settings",
    "read_only": "only looks",
    "reason_required": "asks for a reason",
    "reassign": "reassigning",
    "refs": "where the answer went",
    "region": "region",
    "region_field": "region field",
    "region_from": "same region as",
    "regions": "regions",
    "reject_reasons": "reject reasons",
    "rejected": "when rejected",
    "remind": "reminders",
    "repair_by": "who may repair a case",
    "repeat": "fires each time",
    "required": "required",
    "required_if": "required if",
    "restore": "restore",
    "role": "role",
    "roles": "roles",
    "route": "routes",
    "rows": "rows",
    "rule": "rule table",
    "rules": "rule tables",
    "rungs": "who decides, in order",
    "run_if": "runs only if",
    "schedule": "schedule",
    "scope": "cases they see",
    "sections": "sections",
    "sees": "cases they see",
    "seed_from": "rows start from",
    "send_back_to": "sends back to",
    "sent_back": "when sent back",
    "set_by": "who may set it by hand",
    "sets": "values it fills in",
    "sets_status": "case status",
    "short": "short name",
    "show": "shown answers",
    "show_unfilled": "shown before they are filled",
    "skip_if": "skipped if",
    "sla": "deadline",
    "sla_days": "days allowed",
    "sla_count": "days allowed count",
    "source": "picked from",
    "span": "width",
    "stage": "stage",
    "stages": "stages",
    "start": "start",
    "start_case": "case it opens",
    "start_flow": "flow it starts",
    "start_rules": "start rules",
    "starts": "starts on",
    "stat": "summed up by",
    "state": "state",
    "status": "status",
    "status_from": "which status shows",
    "status_of": "whose status",
    "statuses": "case statuses",
    "step": "step",
    "steps": "steps",
    "subflows": "shared stages",
    "taken_visible_to": "who sees that a step was taken",
    "table": "rule table",
    "tabs": "tabs",
    "tasks": "steps",
    "template_rows": "starting rows",
    "theme": "theme",
    "then": "then",
    "timeout": "waits at most",
    "timezone": "time zone",
    "title": "title",
    "top_level_to": "at the top level to",
    "to": "to",
    "type": "type",
    "undoes": "undoes the step",
    "unique": "unique rules",
    "unit": "unit",
    "until": "until",
    "use": "shared stages",
    "validate_": "checks",
    "value": "value",
    "visible_if": "shown only if",
    "visible_to": "who sees it",
    "wait": "wait",
    "watch": "watch rules",
    "weekly_off": "weekly days off",
    "when": "when",
    "where": "where",
    "while_pending": "only while pending",
    "who": "by",
    "withdraw": "withdraw",
    "x": "across",
    "y": "down",
}
OWN_LABELS: dict[tuple[type[BaseModel], str], str] = {
    (m.RuleTable, "ask"): "who is asked when no row matches",
    (m.CaseCode, "pattern"): "case code",
    (m.Page, "regions"): "blocks",
    (m.WithdrawControl, "who"): "allowed to",
    (m.HoldControl, "who"): "allowed to",
    (m.CloseControl, "who"): "allowed to",
    (m.ArchiveControl, "who"): "allowed to",
    (m.ArchiveControl, "when"): "only cases where",
    (m.ArchiveControl, "open"): "cases still running too",
    (m.RestoreControl, "who"): "allowed to",
    (m.JunkControl, "who"): "allowed to",
    (m.DeleteControl, "who"): "allowed to",
    (m.RestoreControl, "when"): "only cases where",
    (m.StartCase, "limit"): "most cases in a chain",
    (m.StartCase, "wait"): "waits until it ends",
    (m.Route, "outcome"): "follows the button",
    (m.Breach, "outcome"): "presses the button",
    (m.Breach, "reason"): "reason shown",
    (m.Kpi, "scope"): "whose cases it counts",
    (m.CaseCode, "field"): "business code",
    (m.Kpi, "by"): "split by",
    (m.Kpi, "where"): "only cases where",
    (m.Kpi, "reason"): "only those rejected for",
    (m.Kpi, "range"): "period",
    (m.Kpi, "plan"): "against the plan in",
    (m.Backdrop, "kind"): "effect",
    (m.Backdrop, "scene"): "scene",
    (m.Backdrop, "speed"): "speed",
    (m.Backdrop, "strength"): "strength",
    (m.Backdrop, "size"): "size",
    (m.FieldDef, "allow_self"): "may pick a case of its own flow",
    (m.FieldDef, "show"): "columns shown",
    (m.DefaultFrom, "edit"): "may be changed",
    (m.StageStatuses, "start"): "at the start",
    (m.Escalation, "after"): "after",
    (m.Breach, "after"): "after",
    (m.Reminder, "after"): "after",
    **dict.fromkeys(
        ((cls, "from_") for cls in (m.Reminder, m.Escalation, m.Breach)), "counted from when it was"
    ),
    (m.WaitFor, "after"): "for",
    (m.StartRule, "who"): "who may use it",
    (m.ExtendRung, "who"): "who",
    (m.ForEachBlock, "for_each"): "repeated for",
}

OWN_GROUPS: dict[tuple[type[BaseModel], str], GroupKey] = {
    (m.Org, "moves"): "people",
    (m.Org, "calendar"): "deadlines",
    (m.Org, "locale"): "pages",
    (m.Start, "performers"): "people",
    (m.Flow, "repair_by"): "people",
    (m.Flow, "reassign"): "people",
    (m.Flow, "extend_by"): "people",
    (m.Flow, "correct_by"): "people",
    (m.Flow, "controls"): "people",
    (m.Flow, "escalate_action"): "people",
    (m.Flow, "escalate_to"): "people",
    (m.Flow, "taken_visible_to"): "people",
    (m.Flow, "schedule"): "deadlines",
    (m.CasePriority, "set_by"): "people",
    (m.StartRule, "who"): "people",
    (m.StartRule, "admins"): "people",
    (m.Task, "performer"): "people",
    (m.Task, "delegable"): "people",
    (m.Task, "not_done_by"): "people",
    (m.Task, "on_return"): "forms",
    (m.Task, "draft_visible_to"): "people",
    (m.Task, "approval"): "people",
    (m.Task, "sla"): "deadlines",
    (m.Approval, "sla"): "deadlines",
    (m.Stage, "sla_days"): "deadlines",
    (m.Stage, "sla_count"): "deadlines",
    (m.WaitStep, "wait"): "deadlines",
    (m.Section, "visible_to"): "people",
    (m.Section, "hidden_below_level"): "people",
    (m.Page, "visible_to"): "people",
    (m.NavItem, "visible_to"): "people",
    (m.Kpi, "visible_to"): "people",
    (m.WorkflowV1, "apps"): "pages",
    (m.WorkflowV1, "kpi_scope"): "pages",
}
"""The settings told under another group than the thing they are on; all below them follows."""

UNSET_IS: dict[tuple[type[BaseModel], str], Any] = {
    (m.Org, "calendar"): m.Calendar(),
    (m.Org, "locale"): m.DEFAULT_LOCALE,
    (m.WorkflowV1, "kpi_scope"): "viewer",
    (m.Flow, "reassign"): m.ReassignPolicy(),
    (m.Flow, "controls"): m.FlowControls(),  # so the first ones are told one by one
}
"""What an unset setting stands for: setting it to just that is no change."""
UNSET_WORDS: dict[tuple[type[BaseModel], str], str] = {
    (m.Flow, "notify"): "the default ones",
    (m.Flow, "repair_by"): "the default",
    (m.Flow, "extend_by"): "whoever may reassign the step",
    (m.HoldControl, "extend_by"): "client admins",
    (m.Flow, "correct_by"): "client admins only",
    (m.Flow, "taken_visible_to"): "whoever held it and its group",
    (m.Section, "visible_to"): "everyone",
    (m.Page, "visible_to"): "everyone",
    (m.Page, "tabs"): "the layout's own",
    (m.Apps, "backdrop"): "none",
    (m.Kpi, "visible_to"): "everyone",
    (m.Kpi, "flow"): "every flow",
    (m.Stage, "if_not_met"): "not said",
    (m.SubflowUse, "if_not_met"): "not said",
    (m.Task, "if_not_met"): "not said",
    (m.Kpi, "scope"): "as the KPIs",
    (m.Integration, "on_error"): "waits for a person",
    (m.FieldDef, "pick_from"): "the default",
}

QUOTED = {"name", "label", "title", "ask", "answer", "help", "message", "short", "alt"}

# Which things a setting names: its value is looked up there, so a person reads a name, not a key.
REFS: dict[str, tuple[str, ...]] = {
    "department": ("department",),
    "departments": ("department",),
    "role": ("role",),
    "form": ("form",),
    "forms": ("form",),
    "after": ("stage", "shared stages"),
    "stage": ("stage",),
    "stages": ("stage",),
    "step": ("step", "on-demand step"),
    "task": ("step",),
    "while_pending": ("step",),
    "send_back_to": ("step",),
    "undoes": ("step",),
    "not_done_by": ("step",),
    "did": ("step",),
    "to": ("step", "stage", "field"),
    "from": ("stage", "field"),
    "flow": ("flow",),
    "start_flow": ("flow",),
    "across": ("flow",),
    "use": ("shared stages",),
    "rule": ("rule table",),
    "limit": ("limit",),
    "list": ("data list",),
    "page": ("page",),
    "event": ("outside event",),
    "source": ("field",),
    **dict.fromkeys(("sets_status", "approved", "rejected", "sent_back"), ("case status",)),
    **dict.fromkeys(("start", "end"), ("case status",)),
    **dict.fromkeys(
        (
            "field",
            "from_field",
            "people_from_field",
            "manager_of",
            "region_field",
            "region_from",
            "seed_from",
            "sum",
            "count",
            "for_each",
            "into",
            "documents_from",
            "show",
            "show_unfilled",
            "copy_fields",
            "fields",
            "inputs",
            "outputs",
            "until",
        ),
        ("field",),
    ),
}
NAMED = {*REFS, "initiator_in", "output"}
"""The settings of a spoken value (`SPOKEN`) read as a name."""
AT_STAGE_END = {
    "stay_open": "it stays open until the case ends",
    "close": "it closes too",
    "move_to_case": "the case waits for it before it completes",
}
SAID = {
    "@reject": "rejecting the case",
    "@close": "closing the case",
    "reject_case": "rejects the case",
    "close_case": "closes the case",
    "end_stage": "ends the stage",
    "send_back": "sends it back",
    "allow_with_reason": "they may approve it with a reason",
    "outcome": "presses a button",
    "notify": "tells them",
    "reassign": "hands it over",
    "holders_manager": "the manager of whoever holds the step",
    "next_level": "the next level",
    "@end": "the end of the stage",
    "*": "everyone",
    "initiator": "whoever started the case",
    "performer": "whoever does the step",
    "in_app": "in the app",
    "viewer": "the cases each person may see",
    "client": "every case",
}
NOT_MET = {"skip": "skip it", "start": "start anyway", "wait": "wait for someone to start it"}
"""A stage's `if_not_met` (issue 546), or a step's (issue 548)."""
DAY_OFF = {
    "next": "the next working day",
    "previous": "the working day before",
    "keep": "stays",
}
DAYS = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

CONDITIONS = (
    m.FieldCondition,
    m.SumCondition,
    m.CountCondition,
    m.AllOf,
    m.AnyOf,
    m.NotOf,
    m.InitiatorAtLeastRule,
    m.InitiatorInRule,
    m.PersonRule,
    m.OutcomeRule,
    m.StageRule,
    m.RuleOutputRule,
    m.LegacyRule,
)
PEOPLE = (
    m.LevelPerformer,
    m.InitiatorPerformer,
    m.FieldPerformer,
    m.FieldAssignee,
    m.PeopleFromFieldPerformer,
    m.RolePerformer,
    m.RoleApprover,
    m.DeptLevel,
    m.FieldApprover,
)
APPROVERS = (m.RelativeApprover, m.RuleApprover, m.ManagerApprover, m.RegionApprover)
PICKS = (m.PickFrom, m.PickRole, m.PickRegion)
SPOKEN = (*CONDITIONS, *PEOPLE, *APPROVERS, *PICKS, m.OrgPlace)
SPOKEN += (m.StageRef, m.StepRef, m.AnyTrigger, m.NotMetReject)
"""Read as one phrase: a change in one is told as a whole, before and after."""


# --- the things of a document ------------------------------------------------------------------

Key = tuple[str, ...]


@dataclass
class Thing:
    kind: Kind
    value: BaseModel
    name: str
    home: Key | None
    """The thing it is part of."""
    spot: str = ""
    """Which list of its home holds it: a stage's steps or its clean-up steps."""


@dataclass
class Doc:
    wf: m.WorkflowV1
    things: dict[Key, Thing] = field(default_factory=dict)
    names: dict[str, dict[str, str]] = field(default_factory=dict)
    """By kind: key → name. A key two things of a kind share under different names has none."""


def _plain(key: str) -> str:
    """`kpi_row` → `kpi row`, for a key that has no name of its own."""
    return key.replace("_", " ")


def _reopened(ref: m.StepRef | m.StageRef) -> str:
    """What reopening a trigger does to the stage it started (issue 550)."""
    does = {
        "keep_going": "goes on",
        "pause": "is paused",
        "restart": "starts again",
    }
    how = ref.if_reopened
    return f", {does.get(how, how)} if that is reopened" if how else ""


def _clip(s: str, size: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= size else s[: size - 1].rstrip() + "…"


def _own_key(value: BaseModel) -> str:
    return str(next(getattr(value, k) for k in KEYS if k in type(value).model_fields))


def _inside(value: Any, by: str = "") -> Iterator[tuple[str, BaseModel]]:
    """The models right inside a value, with their key when a mapping holds them."""
    if isinstance(value, BaseModel):
        yield by, value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield from _inside(v, str(k))
    elif isinstance(value, list | tuple):
        for v in value:
            yield from _inside(v, by)


def _collect(doc: Doc, value: Any, home: Key | None, spot: str) -> None:
    for by, child in _inside(value):
        kind, inner = KINDS.get(type(child)), home
        if kind is not None:
            own = by or _own_key(child)
            # a step's id is unique in the document, so one that moves is still the same step;
            # anything else belongs where it is
            key = ("step", own) if kind is STEP else (kind.one, *(home or ()), own)
            while key in doc.things:  # a broken draft may use a key twice
                key = (*key, "again")
            name = str(getattr(child, kind.name, None) or "") or _plain(own)
            if kind.name == "key":
                name = _plain(own)
            doc.things[key] = Thing(kind, child, _clip(name, 60), home, spot)
            if not isinstance(child, BLOCKS):  # a block's steps stay the stage's
                inner = key
            names = doc.names.setdefault(kind.one, {})
            names[own] = name if names.get(own, name) == name else ""
        for prop in type(child).model_fields:
            where = spot if isinstance(child, (*BLOCKS, m.Branch)) else prop
            _collect(doc, getattr(child, prop), inner, where)


def _read(wf: m.WorkflowV1) -> Doc:
    doc = Doc(wf)
    _collect(doc, wf, None, "")
    # forms and pages have no name of their own: the step or flow that asks the form, the menu
    forms: dict[str, str] = {}
    for t in doc.things.values():
        if isinstance(t.value, m.Task) and t.value.form:
            forms.setdefault(t.value.form, t.name)
        if isinstance(t.value, m.Task) and t.value.approval:  # issue 505
            for step in t.value.approval.chain:
                if step.form:
                    forms.setdefault(step.form, step.name or f"approval of {t.name}")
        elif isinstance(t.value, m.Flow):
            forms.setdefault(t.value.start.form, f"start of {t.name}")
    menu = {n.page: n.label for n in wf.apps.nav}
    shared = {k: s.name for k, s in wf.subflows.items()}
    for one, found in (("form", forms), ("page", menu), ("use of shared stages", shared)):
        for key, t in doc.things.items():
            own = t.value.use if isinstance(t.value, m.SubflowUse) else key[-1]
            if key[0] == one and own in found:
                t.name = _clip(found[own], 60)
                doc.names[one][key[-1]] = t.name
    return doc


# --- values in words ---------------------------------------------------------------------------

_PERIOD = re.compile(r"(-?)\+?P(?:(\d+)([DWMY])|T(\d+)([HMS]))")
_UNITS = {"D": "day", "W": "week", "M": "month", "Y": "year"}
_TIMES = {"H": "hour", "M": "minute", "S": "second"}


def _period(s: str) -> str | None:
    found = _PERIOD.fullmatch(s)
    if found is None:
        return None
    sign, days, unit, time, clock = found.groups()
    n, word = (int(days), _UNITS[unit]) if days else (int(time), _TIMES[clock])
    return f"{n} {word}{'' if n == 1 else 's'}{' before' if sign else ''}"


@dataclass
class Words:
    """Says values of one document in its own names."""

    doc: Doc

    def _name(self, kind: str, key: str) -> str | None:
        return self.doc.names.get(kind, {}).get(key) or None

    def text(self, prop: str, s: str) -> str:
        """A string of the setting `prop`: the name of what it points at, else what it says."""
        if prop in QUOTED:
            return f"“{_clip(s, MAX_VALUE)}”"
        for kind in REFS.get(prop, ()):
            if name := self._name(kind, s):
                return name
        if prop == "visible_to":
            dept, _, level = s.partition(":")
            if name := self._name("department", dept):
                return f"{name} L{level} or above" if level else name
        if prop == "initiator_in":
            return self._group(s)
        if prop == "if_not_met":
            return NOT_MET.get(s, s)
        if prop == "at_stage_end":
            return AT_STAGE_END.get(s, s)
        if prop == "date_on_day_off":
            return DAY_OFF.get(s, s)
        if prop == "weekly_off":
            return DAYS.get(s, s)
        if s in SAID:
            return SAID[s]
        if period := _period(s):
            return period
        return _plain(s) if re.fullmatch(r"[a-z]+(_[a-z]+)+", s) else s

    def _group(self, group: str) -> str:
        for t in self.doc.things.values():
            if isinstance(t.value, m.Role) and role_group(t.value.key) == group:
                return t.name
            if isinstance(t.value, m.Department):
                for lv in t.value.levels:
                    if group_id(t.value.key, lv.n) == group:
                        return f"{t.name} L{lv.n}"
        return group

    def _named(self, prop: str, raw: Any) -> Any:
        """A dumped value with every key that points at something turned into its name, for the
        phrases below. What the readers in `words` tell apart themselves stays as it is: an `op`,
        an outcome, `manager_of: initiator`."""
        if isinstance(raw, dict):
            return {k: self._named(k, v) for k, v in raw.items()}
        if isinstance(raw, list):
            found = [self._named(prop, v) for v in raw]
            # a condition's list of values, as it reads in a sentence
            return ", ".join(map(str, found)) if prop == "value" else found
        points = prop in NAMED and (prop, raw) != ("manager_of", "initiator")
        return self.text(prop, raw) if points and isinstance(raw, str) else raw

    def spoken(self, value: BaseModel) -> str:
        if isinstance(value, m.AnyTrigger):  # issue 547
            each = ", ".join(self.say("after", x) for x in value.any)
            return f"{m.enough_words(value.at_least)} ({each})"
        raw = self._named("", value.model_dump(mode="json", by_alias=True, exclude_none=True))
        if isinstance(value, CONDITIONS):
            return rule_words(raw, {})
        if isinstance(value, m.OrgPlace):
            return raw["department"] + (f" L{value.level}" if value.level else "")
        if isinstance(value, m.PickRegion):
            return f"anyone in the region in {raw['region_from']}"
        if isinstance(value, m.PickFrom):
            level = who_words({**raw, "level": value.level, "or_above": value.or_above}, {}, {})
            region = raw.get("region_from")
            return level + (f" in the region in {region}" if region else "")
        policy = m.PolicyLevel | m.PolicyRole | m.CorrectLevel | m.CorrectRole
        if isinstance(value, policy):  # issue 501: that level or above
            who = who_words({**raw, "or_above": True} if "department" in raw else raw, {}, {})
            if isinstance(value, m.PolicyLevel | m.PolicyRole):
                return who + (f" (if {rule_words(raw['when'], {})})" if value.when else "")
            only = raw.get("only", {})  # issue 476
            what = [
                *only.get("fields", ()),
                *(f"the form “{f}”" for f in only.get("forms", ())),
                *(f"what {d} fills in" for d in only.get("departments", ())),
            ]
            return who + (f" (only {', '.join(what)})" if what else "")
        if isinstance(value, m.StepRef):
            chose = f" ({_plain(value.outcome)})" if value.outcome else ""
            late = " (or once that stage ends)" if value.needs == "ended" else ""
            return f"{raw['step']} in {raw['stage']}{chose}{late}{_reopened(value)}"
        if isinstance(value, m.StageRef):
            late = " (however it ends)" if value.needs == "ended" else ""
            return f"{raw['stage']}{late}{_reopened(value)}"
        if isinstance(value, m.NotMetReject):
            status = f", status {raw['sets_status']}" if value.sets_status else ""
            return f"reject the case (“{_clip(value.reason, 60)}”){status}"
        return (
            approver_words(raw, {}, {}) if isinstance(value, APPROVERS) else who_words(raw, {}, {})
        )

    def say(self, prop: str, value: Any) -> str:
        if value is None or value in ([], {}):
            return "none"
        if isinstance(value, bool):
            return "yes" if value else "no"
        if isinstance(value, str):
            return self.text(prop, value)
        if isinstance(value, SPOKEN):
            return self.spoken(value)
        if isinstance(value, m.OrgMove):
            return f"{self.spoken(value.from_)} → {self.spoken(value.to)}"
        if isinstance(value, m.ApprovalStep):
            many = {"all": f", all {value.of}", "at_least": f", {value.k} of {value.of}"}
            when = f", if {self.say('when', value.when)}" if value.when else ""
            sla = ""
            if value.sla is not None:  # issue 519
                own = self.say("sla", value.sla) if value.sla != m.Sla() else "none"
                sla = f", its own deadline: {own}"
            own = f", called '{value.name}'" if value.name else ""  # issue 505
            own += f", fills in {self.text('form', value.form)}" if value.form else ""
            who = self.say("approver", value.approver)
            return who + many.get(value.mode, "") + when + sla + own
        if isinstance(value, m.Branch):
            return f"{value.label}, if {self.say('when', value.when)}"
        if isinstance(value, m.Cell):
            return self.text("field", value.field)
        if isinstance(value, m.BlockRef):
            return _plain(value.block)
        if isinstance(value, m.PageTab):
            return _title(value.region) + (f" as “{value.label}”" if value.label else "")
        if isinstance(value, m.FieldRef | m.ByField):
            return self.text("field", value.field)
        if isinstance(value, m.KpiWhere):
            return f"{self.text('field', value.field)} is {value.value}"
        if isinstance(value, m.RuleOutput):
            return _plain(value.key)
        if isinstance(value, BaseModel):
            return self._parts(value)
        if isinstance(value, date):
            return value.isoformat()
        return ", ".join(self.items(prop, value)) if self._many(value) else str(value)

    @staticmethod
    def _many(value: Any) -> bool:
        return isinstance(value, list | tuple | Mapping)

    def items(self, prop: str, value: Any) -> list[str]:
        """Each entry of a list or mapping in words; a list of lists as one list."""
        if isinstance(value, Mapping):
            return [f"{_plain(str(k))} = {self.say(prop, v)}" for k, v in value.items()]
        if not self._many(value):
            return [] if value is None else [self.say(prop, value)]
        return [w for v in value for w in (self.items(prop, v) if self._many(v) else [])] or [
            self.say(prop, v) for v in value
        ]

    def _parts(self, value: BaseModel) -> str:
        """A model by its label, else by the settings it has beyond the defaults."""
        cls = type(value)
        for prop in ("label", "name", "title", "alt"):
            if prop in cls.model_fields:
                return _clip(str(getattr(value, prop)), 60)
        out = []
        for prop, info in cls.model_fields.items():
            v = getattr(value, prop)
            if v is None or (not info.is_required() and v == info.get_default()):
                continue
            words, name = self.say(info.alias or prop, v), label(cls, prop)
            out.append(name if v is True else f"{name} {words}")
        return ", ".join(out) or "on"


def label(cls: type[BaseModel], prop: str) -> str:
    return OWN_LABELS.get((cls, prop)) or LABELS.get(prop) or _plain(prop.strip("_"))


# --- the comparison ----------------------------------------------------------------------------


def _some(names: Sequence[str], size: int = 3) -> str:
    more = len(names) - size
    return ", ".join(names[:size]) + (f" and {more} more" if more > 0 else "")


def _holds_things(value: Any) -> bool:
    return any(type(child) in KINDS for _, child in _inside(value))


Tell = Callable[[GroupKey, str], None]


class _Compare:
    def __init__(self, old: Doc, new: Doc) -> None:
        self.old, self.new = old, new
        self.was, self.now = Words(old), Words(new)

    def model(self, a: BaseModel, b: BaseModel, group: GroupKey, path: str, tell: Tell) -> None:
        """Every setting of two versions of one model; the things inside are compared apart, so
        here only their order counts."""
        cls = type(b)
        for prop in cls.model_fields:
            x, y = getattr(a, prop), getattr(b, prop)
            at = (cls, prop)
            if x == y or at in IGNORED or (cls in KINDS and prop in KEYS and prop != "page"):
                continue
            x, y = (UNSET_IS.get(at) if v is None else v for v in (x, y))
            if x == y:
                continue
            where = OWN_GROUPS.get(at, group)
            name = f"{path}{label(cls, prop)}"
            if cls is m.Stage and prop == "tasks":
                if _shape(x, y) != _shape(y, x):
                    tell(where, "the order of the steps changed")
            elif cls in BLOCKS and prop in ("lanes", "steps", "otherwise"):
                continue  # the stage's shape above tells it
            elif _holds_things(x) or _holds_things(y):
                self._order(name, x, y, where, tell)
            elif prop == "branches" and isinstance(x, list) and isinstance(y, list):
                heads = [[b.model_copy(update={"steps": []}) for b in v] for v in (x, y)]
                if heads[0] != heads[1]:
                    tell(where, self._list(name, prop, *heads))
            elif isinstance(x, Mapping) and isinstance(y, Mapping):
                for k in dict.fromkeys((*x, *y)):
                    if x.get(k) != y.get(k):
                        tell(where, self._value(at, f"{name} ({_plain(k)})", x.get(k), y.get(k)))
            elif type(x) is type(y) and isinstance(y, BaseModel) and not isinstance(y, SPOKEN):
                deeper = "" if prop in PARTS else f"{name}: "
                self.model(x, y, where, deeper or path, tell)
            else:
                tell(where, self._value(at, name, x, y))

    def _order(self, name: str, x: Any, y: Any, group: GroupKey, tell: Tell) -> None:
        if not (isinstance(x, list) and isinstance(y, list)):
            return  # a mapping has no order, and a thing that came or went is told on its own
        a, b = ([_own_key(c) for _, c in _inside(v) if type(c) in KINDS] for v in (x, y))
        if [k for k in a if k in b] != [k for k in b if k in a]:
            tell(group, f"the order of the {name} changed")

    def _value(self, at: tuple[type[BaseModel], str], name: str, x: Any, y: Any) -> str:
        cls, prop = at
        prop = cls.model_fields[prop].alias or prop
        if (isinstance(x, list) and x and isinstance(y, list) and y) or (
            isinstance(x, list) and isinstance(y, list) and len(x) + len(y) > 3
        ):
            return self._list(name, prop, x, y)
        unset = UNSET_WORDS.get(at)
        a = unset if x is None and unset else self.was.say(prop, x)
        b = unset if y is None and unset else self.now.say(prop, y)
        if a == b:  # the difference is in something the words leave out
            return f"{name} changed"
        if a == "none":
            return f"{name}: {b} (was not set)" if len(b) <= MAX_VALUE else f"{name} added"
        if b == "none":
            return f"{name} removed (was {a})" if len(a) <= MAX_VALUE else f"{name} removed"
        return f"{name} {a} → {b}" if max(len(a), len(b)) <= MAX_VALUE else f"{name} changed"

    def _list(self, name: str, prop: str, x: Any, y: Any) -> str:
        """Before and after when both are short, else what came and what went."""
        a, b = self.was.items(prop, x), self.now.items(prop, y)
        if a == b:
            pairs = zip_longest(x, y) if len(x) == len(y) else ()
            same = [w for w, (p, q) in zip(b, pairs, strict=False) if p != q]
            return f"{name}: {_clip(_some(same), MAX_VALUE)} changed" if same else f"{name} changed"
        before, after = ", ".join(a), ", ".join(b)
        if 0 < len(before) <= MAX_VALUE and 0 < len(after) <= MAX_VALUE:
            return f"{name} {before} → {after}"
        came, went = list(Counter(b) - Counter(a)), list(Counter(a) - Counter(b))
        if not came and not went:
            return f"the order of {name} changed"
        parts = [
            f"{verb} {_some([_clip(w, 60) for w in found])}"
            for verb, found in (("added", came), ("removed", went))
            if found
        ]
        return f"{name}: {', '.join(parts)}"


PARTS = {"org", "apps", "brief", "checks", "start", "case_code", "controls"}
"""Holders whose settings read better without their name before them."""


def _shape(items: Any, other: Any) -> Any:
    """How a stage's steps are laid out, by what both versions hold: a step that is new or gone,
    or a block around steps that stay, is told on its own."""

    def flat(value: Any) -> Iterator[BaseModel]:
        for _, item in _inside(value):
            if not isinstance(item, m.Branch):
                yield item
            for prop in ("lanes", "branches", "steps", "otherwise"):
                if prop in type(item).model_fields:
                    yield from flat(getattr(item, prop))

    theirs = {(type(i) in BLOCKS, _own_key(i)): i for i in flat(other)}

    def lay(value: Any) -> list[Any]:
        out: list[Any] = []
        for _, item in _inside(value):
            twin = theirs.get((type(item) in BLOCKS, _own_key(item)))
            if not isinstance(item, BLOCKS):
                out += [_own_key(item)] if twin is not None else []
                continue
            if isinstance(item, m.Parallel):
                seqs = [lay(lane) for lane in item.lanes]
            elif isinstance(item, m.Decision):
                # by label, so a new branch isn't a move of the ones after it; a renamed one by
                # its place
                shared = {b.label for b in getattr(twin, "branches", [])}
                seqs = [
                    [b.label if b.label in shared else i, lay(b.steps)]
                    for i, b in enumerate(item.branches)
                ] + [["", lay(item.otherwise)]]
                seqs = [s for s in seqs if s[1]]
            else:
                seqs = [lay(item.steps)]
            if twin is not None:
                out.append([_own_key(item), *(s for s in seqs if s)])
            else:
                out += [x for s in seqs for x in (s[1] if isinstance(item, m.Decision) else s)]
        return out

    return lay(items)


def _title(s: str) -> str:
    return s[:1].upper() + s[1:]


def _call(doc: Doc, t: Thing, *, short: bool = False) -> str:
    """`Step “Approve LOI” in Legal`; short, `Approve LOI (Legal)`."""
    home = doc.things[t.home].name if t.home in doc.things else ""
    if short:
        return f"{t.name} ({home})" if home else t.name
    return f"{_title(t.kind.one)} “{t.name}”" + (f" in {home}" if home else "")


def _moved(old: Doc, new: Doc, a: Thing, b: Thing) -> str:
    if a.home != b.home:
        there, here = (d.things[t.home].name if t.home in d.things else "" for d, t in
                       ((old, a), (new, b)))  # fmt: skip
        return f"moved from {there} to {here}" if there != here else "moved"
    return f"moved from the {_plain(a.spot)} to the {_plain(b.spot)}"


def _came(doc: Doc, keys: Iterable[Key], gone: str) -> Iterator[tuple[GroupKey, str]]:
    """The things only one version has, a line a kind."""
    keys = list(keys)
    only = set(keys)
    by_kind: dict[Kind, list[Thing]] = {}
    for key in keys:
        t = doc.things[key]
        if not (t.kind.part and t.home in only):
            by_kind.setdefault(t.kind, []).append(t)
    for kind in dict.fromkeys(KINDS.values()):
        if found := by_kind.get(kind):
            n, few = len(found), len(found) <= MAX_NAMES
            what = _title(kind.one if n == 1 else kind.many)
            names = _some([_call(doc, t, short=True) if few else t.name for t in found], MAX_NAMES)
            yield kind.group, f"{what} {gone}{f' ({n})' if n > 1 else ''}: {names}"


def _packed(subject: str, parts: Sequence[str]) -> Iterator[str]:
    """One line about a thing, or several when one would be cut."""
    line = ""
    for part in parts:
        if line and len(subject) + len(line) + len(part) + 2 > MAX_LINE:
            yield subject + line
            line = ""
        line += f"; {part}" if line else part
    yield subject + line


def _deletes(a: Doc, b: Doc) -> Iterator[str]:
    """Who may delete a case for good (issue 556), which can't be undone: told in full, for a new
    flow too, where every other setting is only part of "added"."""
    for key, thing in b.things.items():
        if not isinstance(thing.value, m.Flow):
            continue
        twin = a.things.get(key)
        was, now = (
            t.value.controls.delete if t and t.value.controls else None for t in (twin, thing)
        )
        if was == now:
            continue
        subject = f"{_call(b, thing)}: "
        if now is None:
            yield f"{subject}nobody may delete its cases for good any more"
            continue
        parts = [
            f"cases can be deleted for good, by {who}" for who in Words(b).items("who", now.who)
        ]
        parts.append("another one of them must agree each time")
        yield from _packed(subject, parts)


def compare(old: m.WorkflowV1, new: m.WorkflowV1) -> dict[GroupKey, list[str]]:
    """Every change between two documents, by group, uncut."""
    a, b = _read(old), _read(new)
    out: dict[GroupKey, list[str]] = {g: [] for g in GROUPS}
    for group, line in (
        *_came(b, [k for k in b.things if k not in a.things], "added"),
        *_came(a, [k for k in a.things if k not in b.things], "removed"),
    ):
        out[group].append(line)
    out["people"][:0] = _deletes(a, b)  # first, so a long list never cuts them
    c = _Compare(a, b)
    c.model(old, new, "flow", "", lambda g, s: out[g].append(_title(s)))
    order = {k: i for i, k in enumerate(dict.fromkeys(KINDS.values()))}
    for key in sorted((k for k in b.things if k in a.things),
                      key=lambda k: order[b.things[k].kind]):  # fmt: skip
        was, now = a.things[key], b.things[key]
        said: dict[GroupKey, list[str]] = {}

        def tell(group: GroupKey, s: str, said: dict[GroupKey, list[str]] = said) -> None:
            said.setdefault(group, []).append(s)

        if (was.home, was.spot) != (now.home, now.spot):
            tell("flow", _moved(a, b, was, now))
        if type(was.value) is not type(now.value):
            tell("flow", "is another kind of step now")
        else:
            c.model(was.value, now.value, now.kind.group, "", tell)
        for group, parts in said.items():
            out[group] += _packed(f"{_call(b, now)}: ", parts)
    return out


NOTHING = m.WorkflowV1.model_construct(
    schema_version=6, org=m.Org.model_construct(departments=[]), flows=[]
)
"""What a client runs before its first release."""


def groups(old: m.WorkflowV1 | None, new: m.WorkflowV1) -> list[DiffGroup]:
    """The groups with a change, their lines cut to a readable number and length."""
    out = []
    for key, lines in compare(old or NOTHING, new).items():
        if lines:
            shown = [_clip(line, MAX_LINE) for line in lines[:MAX_LINES]]
            out.append(DiffGroup.of(key, shown, len(lines) - len(shown)))
    return out
