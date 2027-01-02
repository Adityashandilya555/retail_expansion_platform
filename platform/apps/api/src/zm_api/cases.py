"""Cases, read side (#91, S1-26): the Sites list and a Site's page (D19).

Where a case is comes from Operaton's history of its main process, where the compiler sets
`case_status` (`open`, `closing:<stage>` while a close's cleanup runs (issue 247), `closed:<stage>`,
`completed`) and one `m_<stage>` per stage (`in progress`
when the stage's call activity starts, `done` when it ends; compile.py). The list reads those
variables for every case in one request, and a stage's start from when its variable was first set
(S2-29: days in stage, overdue). Operaton's terminate end also cancels any stage still
running in parallel, and that fires its end listener too (`done`), so a closed case reads its call
activities' history as well (`canceled`), one request per closed case; the detail always does,
for the times.

Visibility v1: every user of the client sees every case's header, status, stages, decisions and
activity (S2-29, which carries no values); field values hide what the user's level can't see
(scope rules: #56).
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection, Container, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approvals,
    business_codes,
    delegation,
    escalate,
    holders,
    hooks,
    overwrite_reviews,
    pauses,
    reassign,
    releases,
    scope,
    takeover,
    tasks,
    team,
    triggers,
    workdays,
)
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_api.holders import Holder
from zm_api.operaton import Json, time_of, time_or_none
from zm_api.step_gates import waiting
from zm_api.triggers import TriggerOut
from zm_api.words import deadline_words
from zm_compiler import ESCALATION_TASK
from zm_compiler.compile import cleanup_marks, route_end, step_unmet, unruled_node
from zm_schema import approvals as policy
from zm_schema import audience, flat_stages, group_id
from zm_schema.blocks import asked_in, blocks_in, stage_steps, steps_in, tasks_in
from zm_schema.models import Calendar, PriorityLevel, after_keys
from zm_schema.uniques import code_field, rules_for

_log = logging.getLogger("zm_api.cases")
CLOSED_READS = 8  # closed cases' activity histories read at once (no batch query exists)
StageState = Literal["queued", "open", "done", "closed", "skipped", "rejected"]
CaseStatus = Literal["open", "closing", "completed", "rejected", "closed", "withdrawn"]
"""`rejected`: a step or an approval rejected the case (issue 552); `closed` is a neutral stop.
`closing`: the case closed (or was rejected or withdrawn) and its finished stages' cleanup steps
run; it ends `closed` (`rejected`, `withdrawn`) once they are done (issue 247)."""
ON_HOLD = "case_on_hold"
"""The main instance's variable while the case is held (issue 220, `case_controls.ON_HOLD`)."""
STAGE_MARKS = (("m_", ""), ("", "_result"))
"""A stage's variables on the main process: `m_<stage>`, `<stage>_result` (issue 216)."""
MAX_CASES = 500  # shortcut: the newest 500 (after ?status=); paging comes with #92


@dataclass(frozen=True)
class Stage:
    key: str
    name: str
    department: str
    state: StageState
    started_at: datetime | None = None
    ended_at: datetime | None = None
    via: str | None = None
    """The sub-flow use that holds the stage (its key in the flow), or None (S3-54)."""
    via_name: str | None = None
    """That sub-flow's name, the group label over its stages."""
    paused_seconds: int = 0
    """How long the case stood still since the stage started (`pauses`): not days in stage."""
    due_at: datetime | None = None
    """When an open stage is overdue (`Targets`); None without a target."""
    triggers: list[TriggerOut] | None = None
    """What it waits for and what of that is met (issue 549); only an open case's own page."""
    ended_case: bool | None = None
    """Its own step or rejection ended the case (issue 731); the stages beside it were cut short."""


# --- derivation (pure) -----------------------------------------------------------------------


def case_status(variables: Mapping[str, Any]) -> CaseStatus:
    status = str(variables.get("case_status") or "open")
    if status in ("completed", "withdrawn"):  # withdrawn: issue 220
        return status  # type: ignore[return-value]
    # `closing:<stage>`, `rejecting:<stage>` (issue 552), or `closing` for a withdraw
    if status.startswith(("closing", "rejecting")):
        return "closing"
    if status.startswith("rejected"):
        return "rejected"
    return "closed" if status.startswith("closed") else "open"


async def status_of(ctx: ClientContext, case: tasks.Case) -> CaseStatus:
    """The case's status now, read from the engine's history of its main instance."""
    found = await ctx.operaton.history_variables([case.process_instance_id], ["case_status"])
    return case_status(_by_instance(found).get(case.process_instance_id, {}))


def _cleaning(status: CaseStatus, activities: list[Json]) -> CaseStatus:
    """A case closed by a person (#526) reads `closing` while its clean-up steps are open, as one
    a step closed does: the engine has no end event there to tell the two apart."""
    running = any(
        str(a.get("activityId", "")).startswith("cleanup-") and not a.get("endTime")
        for a in activities
    )
    return "closing" if status == "closed" and running else status


def _held(variables: Mapping[str, Any]) -> bool:
    return case_status(variables) == "open" and bool(variables.get(ON_HOLD))


def _after(stages: list[Mapping[str, Any]], key: str) -> set[str]:
    """Every stage that runs after `key` (transitively through `after`)."""
    found: set[str] = set()
    todo = [key]
    while todo:
        k = todo.pop()
        for s in stages:
            if k in after_keys(s.get("after", [])) and s["key"] not in found:
                found.add(s["key"])
                todo.append(s["key"])
    return found


def stage_states(
    stages: list[Mapping[str, Any]],
    variables: Mapping[str, Any],
    activities: list[Json] | None = None,
    started: Mapping[str, Any] | None = None,
    repaired: Mapping[str, StageState] | None = None,
    imported: Mapping[str, tuple[datetime | None, datetime | None]] | None = None,
    ends: Mapping[str, datetime] | None = None,
) -> list[Stage]:
    """Each stage's state from the main process's history.

    From `m_<stage>`: none → queued, `in progress` → open, `done` → done, `skipped` (its
    `run_if` didn't hold, issue 216) → skipped; done with `<stage>_result = rejected` (an approval
    that ends the stage) → rejected. `case_status =
    closed:<k>` makes `k` closed (`rejected:<k>` rejected, issue 552) and the stages after it
    queued; `withdrawn` closes every stage not yet reached. With the call activities'
    history (`activities`), cancelled ones are closed (a parallel stage the close ended) and the
    times are filled in. Without it, a stage started when its `m_<stage>` was first set: `started`
    holds each variable's history `createTime`, which updates don't change (S2-29).

    `activities` are every main instance's call activities, the case's earlier instances first
    (a reopen restarts the process, #243), so the last run of a stage wins and a stage done before
    a restart stays done. A cancelled run whose activity instance id is in `repaired` reads that
    state instead of `closed`: `skipped` for a skip, `queued` for a move or reopen.

    `imported` (S3-59): the stages a site imported from a sheet had finished before it came in,
    with the sheet's start and end dates: done, though the engine never ran them.

    `ends` (issue 710): when each stage last ended, for a list, which reads no activities of an open
    or completed case, nor those inside a finished sub-flow (`list_activities`). Only a finished
    stage has it: one that runs again, or was moved out of, has an earlier run's."""
    status = str(variables.get("case_status") or "")
    # issue 247: while its cleanup runs, a closing case's stages read as once it closed. One its
    # trigger rejected (issue 546) reads `rejected` though it never ran
    ending, _, at = status.partition(":")
    closing = at if ending in ("closed", "closing", "rejected", "rejecting") else None
    later = _after(stages, closing) if closing else set()
    holder = next((s.get("via") for s in stages if s["key"] == closing), None)
    if holder:  # a close inside a sub-flow: what follows the use follows the stage
        later |= _after(stages, holder)
    calls: dict[str, Json] = {}
    for a in activities or []:  # sorted by start: the last run of a stage wins
        calls[str(a.get("activityId", "")).removeprefix("call_")] = a
    out = []
    for s in stages:
        k = s["key"]
        a = calls.get(k)
        if activities is not None:
            if a is None:
                state: StageState = "queued"
            elif a.get("canceled"):
                state = (repaired or {}).get(str(a.get("id")), "closed")
            else:
                state = "done" if a.get("endTime") else "open"
        else:
            m = variables.get(f"m_{k}")
            state = "queued" if m is None else "open" if m == "in progress" else "done"
        if state in ("queued", "done") and variables.get(f"m_{k}") == "skipped":
            state = "skipped"  # never called: no activity, the gateway's marker
        elif state == "done" and variables.get(f"{k}_result") == "rejected":
            state = "rejected"
        mine = (imported or {}).get(k) if a is None else None
        if mine is not None and state == "queued":
            state = "done"
        if k == closing:
            state = "rejected" if ending.startswith("reject") else "closed"
        elif k in later:
            state = "queued"
        # never reached, or a repair took it back (issue 731): no start of its own, also once closed
        waits = state == "queued"
        # issue 220, or closed by a person (#526, no stage named): it won't run now
        if status in ("withdrawn", "closing", "closed") and state == "queued":
            state = "closed"
        since = None if waits else (started or {}).get(f"m_{k}")
        run = None if waits else a
        began = mine[0] if mine else time_or_none(run.get("startTime") if run else since)
        ended = mine[1] if mine else time_or_none(run.get("endTime") if run else None)
        if mine is None and state in ("done", "rejected") and (a is None or a.get("whole")):
            # a run's own end stays: a stage that rejects the case was cut short, and `ends` has
            # only its earlier runs
            ended = (ends or {}).get(k) or ended
        out.append(
            Stage(
                key=k,
                name=s["name"],
                department=s["department"],
                state=state,
                started_at=began,
                ended_at=ended,
                via=s.get("via"),
                via_name=s.get("via_name"),
                ended_case=True if k == closing else None,
            )
        )
    return out


async def with_sub_flow_marks(
    ctx: ClientContext,
    variables: Mapping[str, Any],
    activities: list[Json],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
) -> dict[str, Any]:
    """The main instance's `variables` with what its sub-flows hold (issue 549; `flow` as the
    release stores it). A running one's marks are its own instance's: the engine copies them to the
    case when it ends. The use itself has a mark only where a gate waits for it (`watched` in
    compile.py) or it was skipped, so without one its finished call says it is done."""
    out = dict(variables)
    uses = {e["key"]: workflow["subflows"][e["use"]] for e in flow["stages"] if "use" in e}
    calls = {str(a.get("activityId", "")).removeprefix("call_"): a for a in activities}
    for use, sub in uses.items():  # the last run of each
        a = calls.get(use, {})
        if a.get("endTime"):
            if not a.get("canceled"):
                out.setdefault(f"m_{use}", "done")
        elif called := a.get("calledProcessInstanceId"):
            names = {f"{p}{s['key']}{x}" for s in sub["stages"] for p, x in STAGE_MARKS}
            found = await ctx.operaton.history_variables([str(called)], sorted(names))
            out |= {v["name"]: v.get("value") for v in found}
    return out


async def with_conditions(
    ctx: ClientContext,
    stages: list[Stage],
    instances: list[str],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
) -> list[Stage]:
    """Each stage `with_triggers`, and its condition where the case waits for that (issue 483)."""
    may = {
        s["key"]
        for s in flat_stages(workflow, flow)
        if s.get("after") and s.get("run_if") and s.get("if_not_met") == "wait"
    }
    out = []
    for s in stages:
        met = all(t.state == "met" for t in s.triggers or [])
        if s.key in may and s.state == "queued" and met:
            at = {"activityIdIn": [unruled_node(s.key)], "processInstanceIds": instances}
            if await ctx.operaton.find_instances(at):
                s = replace(s, triggers=[*(s.triggers or []), triggers.CONDITION])
        out.append(s)
    return out


def with_triggers(
    stages: list[Stage],
    variables: Mapping[str, Any],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
) -> list[Stage]:
    """Each stage with its triggers as the case stands (issue 549). `flow`: as the release stores
    it, sub-flow uses not expanded. `variables`: `with_sub_flow_marks`. An imported site has no
    marks of the sub-flow stages done before it came in: read from their states."""
    inner: dict[str, str] = {}
    for s in stages:
        if s.via and s.state in ("done", "rejected", "skipped"):
            inner[f"m_{s.key}"] = "skipped" if s.state == "skipped" else "done"
            inner[f"{s.key}_result"] = s.state
    found = triggers.of_flow(workflow, flow, {**inner, **variables})
    return [replace(s, triggers=found[s.key]) for s in stages]


def with_pauses(stages: list[Stage], still: Collection[pauses.Pause]) -> list[Stage]:
    """Each started stage with how long the case stood still while it ran."""
    if not still:
        return stages
    now = datetime.now(UTC)
    return [
        s
        if s.started_at is None
        else replace(
            s,
            paused_seconds=int(
                pauses.paused(still, s.started_at, s.ended_at or now).total_seconds()
            ),
        )
        for s in stages
    ]


@dataclass(frozen=True)
class Targets:
    """How long a case may spend in each stage (issue 520), by the active release, as the KPIs
    count it: a target the owner changes holds for the running cases at once."""

    flows: Mapping[str, Mapping[str, Mapping[str, Any]]]
    """Flow key -> stage key -> the stage."""
    calendar: Calendar
    days_off: workdays.Holidays
    region: str | None
    """The field whose regional holidays count; None when no target needs it."""

    @classmethod
    async def read(cls, conn: AsyncConnection, workflow: Mapping[str, Any]) -> "Targets":
        flows = {f["key"]: {s["key"]: s for s in f["stages"]} for f in tasks.flat_flows(workflow)}
        cal = workdays.calendar_of(workflow)
        if not workdays.counts_working(s for f in flows.values() for s in f.values()):
            return cls(flows, cal, [], None)
        return cls(flows, cal, await workdays.holidays(conn), cal.region_field)

    def on(
        self,
        stages: list[Stage],
        flow: str,
        still: Collection[pauses.Pause],
        values: Mapping[str, Any],
    ) -> list[Stage]:
        """Each open stage with when it is overdue."""
        found, now = self.flows.get(flow, {}), datetime.now(UTC)
        region = values.get(self.region) if self.region else None
        cal = workdays.WorkCalendar.of(self.calendar, self.days_off, region)
        return [
            replace(s, due_at=workdays.stage_due(s.started_at, found[s.key], cal, still, now))
            if s.state == "open" and s.started_at is not None and s.key in found
            else s
            for s in stages
        ]


def start_fields(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> list[str]:
    """The start form's fields, in layout order."""
    return form_fields(workflow, flow["start"]["form"])


def form_fields(workflow: Mapping[str, Any], key: str | None) -> list[str]:
    """A form's fields, in layout order; none for an unknown form."""
    form = workflow.get("forms", {}).get(key, {})
    out: list[str] = []
    for section in form.get("sections", []):
        for row in section["rows"]:
            out += [c["field"] for c in row if c["field"] not in out]
    return out


def title(workflow: Mapping[str, Any], flow: Mapping[str, Any], values: Mapping[str, Any]) -> str:
    """The case's title: its first text start field (e.g. `site_name`), else its code."""
    defs = workflow.get("fields", {})
    for name in start_fields(workflow, flow):
        if defs.get(name, {}).get("type") == "text" and values.get(name):
            return str(values[name])
    return ""


def title_field(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> str | None:
    """The field `title` reads first."""
    defs = workflow.get("fields", {})
    texts = (k for k in start_fields(workflow, flow) if defs.get(k, {}).get("type") == "text")
    return next(texts, None)


def hidden_start_fields(
    start_form: Mapping[str, Any] | None, levels: Mapping[str, int]
) -> set[str]:
    """Start-form fields the user may not see: those `tasks.visible_form` leaves out of the form as
    it shows it to them, even where a task form places them in a visible section."""
    if start_form is None:
        return set()
    props = set(start_form["schema"].get("properties", {}))
    return props - set(tasks.visible_form(start_form, levels)["schema"].get("properties", {}))


PAGE_FIELDS = {
    "case_table": ("columns", "subtitle_fields", "filters"),
    "case_header": ("title_field", "fields"),
    "case_search": ("filters", "range", "subtitle_fields", "detail_fields"),
    "case_chart": ("by",),
}
"""The blocks that draw a case's row, and their props that name fields (issue 462):
the ones whose manifest says `x-zm-holds: field`."""


def page_fields(ui: Mapping[str, Any], workflow: Mapping[str, Any], flow_key: str) -> list[str]:
    """The fields a release's lists, cards and case headers name for a flow (issue 462), in page
    order: any field of the flow, not only a start field. Only these travel with a case's row next
    to its start fields, so a list never carries every answer of 500 cases. The flow of a block is
    the shell's (cases.tsx `flowOf`): the one it names, else the release's first."""
    flows = [f["key"] for f in workflow.get("flows", [])]
    out: dict[str, None] = {}
    for page in ui.get("pages") or []:
        for ref in (r for refs in (page.get("regions") or {}).values() for r in refs):
            props = ref.get("props") or {}
            named = page.get("flow") if ref["block"] == "case_header" else props.get("flow")
            if (named if named in flows else next(iter(flows), None)) != flow_key:
                continue
            for prop in PAGE_FIELDS.get(ref["block"], ()):
                found = props.get(prop) or []
                out |= dict.fromkeys([found] if isinstance(found, str) else found)
    return [f for f in out if f in workflow.get("fields", {})]  # not a built-in column


def formless(
    workflow: Mapping[str, Any], forms: Mapping[str, Any], start_form: Mapping[str, Any] | None
) -> set[str]:
    """The fields of a case's release that none of its forms holds, nor `start_form` (the one its
    page draws): what only a connector, an event or an import writes. No form's rules hide them."""
    held: set[str] = set()
    for form in [*forms.values(), *([start_form] if start_form else [])]:
        held |= set(form["schema"].get("properties", {}))
        held |= {c["field"] for s in form["layout"] for row in s["rows"] for c in row}
    return set(workflow.get("fields", {})) - held


def names_other(
    ui: Mapping[str, Any], flow_key: str, levels: Mapping[str, int], roles: Collection[str]
) -> bool:
    """The case page this user gets for the flow (`ui.visible_ui`, then the shell's `casePageFor`)
    has a `case_fields` block that names Other details."""
    nav = ui.get("nav") or []
    menu = {n["page"] for n in nav if audience.admits(n.get("visible_to"), levels, roles)}
    kept = {n["page"] for n in nav} - menu  # in the menu, but not in theirs: they don't get it
    page = next(
        (
            p
            for p in ui.get("pages") or []
            if p.get("layout") == "case"
            and p.get("flow") == flow_key
            and p["key"] not in kept
            and audience.admits(p.get("visible_to"), levels, roles)
        ),
        {},
    )
    return any(
        ref["block"] == "case_fields"
        and "_other" in ((ref.get("props") or {}).get("sections") or [])
        for refs in (page.get("regions") or {}).values()
        for ref in refs
    )


def unique_fields(workflow: Mapping[str, Any], flow_key: str) -> list[str]:
    """The fields of the unique rules that bind a flow's cases (issue 481), each once. They travel
    with a case's row too, so a list's search finds a case by its CA code on a page that doesn't
    show it (issue 462)."""
    named = dict.fromkeys(f for r in rules_for(workflow, flow_key) for f in r.fields)
    return [f for f in named if f in workflow.get("fields", {})]


def unseen_fields(
    start_form: Mapping[str, Any] | None,
    workflow: Mapping[str, Any],
    levels: Mapping[str, int],
    newly: Collection[str] = (),
) -> set[str]:
    """Every field of a case's release the user may not see: the start form hides it from them,
    every form does (`tasks.hidden_fields`) or the active release does (`newly`)."""
    hidden = hidden_start_fields(start_form, levels) | tasks.hidden_fields(workflow, levels)
    return hidden | set(newly)


def row_fields(
    start_form: Mapping[str, Any] | None,
    workflow: Mapping[str, Any],
    levels: Mapping[str, int],
    paged: Collection[str],
    newly: Collection[str] = (),
    searched: Collection[str] = (),
) -> tuple[set[str], list[str]]:
    """(the fields a case's row may carry to this user, those of `paged` hidden from them). The
    first: the start form's, `paged` and `searched` (`unique_fields`), without the
    `unseen_fields`, which `field_history.hidden_for` refuses. The second is told from the
    rules alone, never from whether the case has a value."""
    hidden = unseen_fields(start_form, workflow, levels, newly)
    return (start_props(start_form) | set(paged) | set(searched)) - hidden, sorted(
        hidden & set(paged)
    )


def start_props(start_form: Mapping[str, Any] | None) -> set[str]:
    return set() if start_form is None else set(start_form["schema"].get("properties", {}))


def task_name(workflow: Mapping[str, Any], task_def_key: str) -> str:
    """A task's display name; approval steps are named as the compiler names them."""
    step = approvals.step_of(workflow, task_def_key)
    if step is not None:
        link = step.approval["chain"][step.ids.index(task_def_key)]
        if link.get("name"):  # issue 505
            return policy.step_name(workflow, step.task["name"], link)
        names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
        fields = tasks.field_labels(workflow, workflow.get("fields", {}))
        who = approvals.approver_name(link, names, fields, step.rules, step.roles)
        return f"{step.task['name']}: {who} approval"
    named = tasks.stage_of(workflow, task_def_key) if asked_in(task_def_key) else None
    for flow in tasks.flat_flows(workflow):
        for t in tasks._flow_tasks(flow):
            if t["id"] == task_def_key:
                return t["name"]
        for b in flow.get("broadcasts") or []:  # issue 248
            if b["step"]["id"] == task_def_key:
                return str(b["step"]["name"])
        for stage in [named] if named else flow["stages"]:
            # #245: a connector's step, or one the compiler adds to a step or a decision
            for i in (*steps_in(stage_steps(stage)), *blocks_in(stage["tasks"])):
                if tasks.step_id(task_def_key) in (i.get("id"), i.get("key")) and "name" in i:
                    return str(i["name"])
    for e in workflow.get("events") or []:  # issue 244
        if task_def_key == f"event:{e['key']}":
            return str(e["label"])
    return "Escalation" if task_def_key == ESCALATION_TASK else task_def_key


# --- reads -----------------------------------------------------------------------------------

_COLUMNS = tasks._CASE_COLUMNS
_OF = (
    "exists (select 1 from (select distinct on (department) department, key"
    " from app.case_statuses where case_id = cases.id and department is not null"
    " order by department, at desc, id desc) own where key = :sk and :so in ('*', department))"
)
"""SQL: the last status of department `:so` (`*`: of some department) is `:sk` (issue 465)."""


@dataclass
class DepartmentStatus:
    department: str
    name: str
    """The department's, as the case's release calls it."""
    key: str
    label: str


async def department_statuses(
    conn: AsyncConnection, workflows: Mapping[UUID, Mapping[str, Any]]
) -> dict[UUID, list[DepartmentStatus]]:
    """Case → the last status each department's work gave it (issue 465); `workflows`: each case's
    release's. A department the release doesn't have is left out."""
    rows = await conn.execute(
        text(
            "select distinct on (case_id, department) case_id, department, key, label"
            " from app.case_statuses where case_id = any(:ids) and department is not null"
            " order by case_id, department, at desc, id desc"
        ),
        {"ids": list(workflows)},
    )
    found = {(r.case_id, r.department): r for r in rows}
    return {
        case: [
            DepartmentStatus(d["key"], d["name"], r.key, r.label)
            for d in workflow["org"]["departments"]
            if (r := found.get((case, d["key"]))) is not None
        ]
        for case, workflow in workflows.items()
    }


@dataclass
class CaseRow:
    code: str
    flow: str
    title: str
    status: CaseStatus
    stages: list[Stage]
    fields: dict[str, Any]
    open_tasks: int
    my_tasks: int
    created_at: datetime
    release_version: int
    status_key: str | None = None
    status_label: str | None = None
    """The main business status (#231, issue 465)."""
    statuses: list["DepartmentStatus"] = field(default_factory=list)
    """Each department's own (issue 465), in the order the client lists them."""
    on_hold: bool = False
    """Held (issue 220): set while an open case's main instance has `case_on_hold`."""
    hidden: list[str] = field(default_factory=list)
    """The fields the pages name that the user may not see on this case (`row_fields`)."""
    holders: list[Holder] = field(default_factory=list)
    """Who holds its open steps, as the user may know it (issue 460); only a list fills it."""
    priority: PriorityLevel | None = None
    """How urgent it is now (issue 558); None: its flow has no `priority`."""
    business_code: str | None = None
    """Its business code (issue 482), if the viewer may see that field; None until it is filled."""


async def _latest_values(
    conn: AsyncConnection, case_ids: Iterable[UUID], fields: Iterable[str]
) -> dict[UUID, dict[str, Any]]:
    """Each case's latest saved value of each of `fields`, whichever form, correction or import
    saved it (issue 462): one query for every case, over the `case_values_latest` index."""
    rows = await conn.execute(
        text(
            "select distinct on (case_id, field) case_id, field, value from app.case_values"
            " where case_id = any(:ids) and field = any(:fields)"
            " order by case_id, field, at desc, id desc"
        ),
        {"ids": list(case_ids), "fields": sorted(set(fields))},
    )
    out: dict[UUID, dict[str, Any]] = {}
    for r in rows:
        out.setdefault(r.case_id, {})[r.field] = r.value
    return out


async def stage_imports(
    conn: AsyncConnection, case_ids: Iterable[UUID]
) -> dict[UUID, dict[str, tuple[datetime | None, datetime | None]]]:
    """S3-59: each imported case's stages done before it came in, with the sheet's dates."""
    rows = await conn.execute(
        text(
            "select case_id, stage, started_at, ended_at from app.case_stage_imports"
            " where case_id = any(:ids)"
        ),
        {"ids": list(case_ids)},
    )
    out: dict[UUID, dict[str, tuple[datetime | None, datetime | None]]] = {}
    for r in rows:
        out.setdefault(r.case_id, {})[r.stage] = (r.started_at, r.ended_at)
    return out


_STAGE_ENDS = """
select r.case_id, substr(a.act_id_, 6) as stage, max(a.end_time_ at time zone 'UTC') as ended_at
from (
  select id as case_id, process_instance_id as instance_id from app.cases where id = any(:ids)
  union
  select case_id, instance_id from app.case_instances where case_id = any(:ids)
) r
join operaton.act_hi_actinst a on a.root_proc_inst_id_ = r.instance_id
where a.act_type_ = 'callActivity' and a.act_id_ like 'call\\_%' and a.end_time_ is not null
  and a.act_inst_state_ is distinct from 2
group by r.case_id, stage
"""


async def stage_ends(
    conn: AsyncConnection, case_ids: Iterable[UUID]
) -> dict[UUID, dict[str, datetime]]:
    """When each stage of these cases last ended by itself (not cut short), a sub-flow's and a
    reopened case's earlier instances' too (issue 710): one query for a whole list. Read straight
    from the engine's history by the cases' instances, as `activity` does: `app.wh_v2_stages`, the
    KPIs' facts, builds every run of every case first."""
    out: dict[UUID, dict[str, datetime]] = {}
    for r in await conn.execute(text(_STAGE_ENDS), {"ids": list(case_ids)}):
        out.setdefault(r.case_id, {})[r.stage] = r.ended_at
    return out


HISTORY_CHUNK = MAX_CASES + 1  # instances per history request: a listing's 500 + 1 in one call


async def history_variables(ctx: ClientContext, ids: list[str], names: list[str]) -> list[Json]:
    """The variables of many process instances: one request per HISTORY_CHUNK instances (a
    single one for any listing without `?status=`, which reads at most 500 + 1 cases; more only
    for `?status=` over every case). More
    rows than the chunk can hold would mean a cut-off answer, so that is an error."""
    out: list[Json] = []
    for i in range(0, len(ids), HISTORY_CHUNK):
        chunk = ids[i : i + HISTORY_CHUNK]
        limit = len(chunk) * len(names)  # each variable has one history row per instance
        # one row more than the chunk can hold: getting it means the answer isn't what we asked
        found = await ctx.operaton.history_variables(chunk, names, max_results=limit + 1)
        if len(found) > limit:
            raise RuntimeError(f"history request for {len(chunk)} cases passed {limit} rows")
        out += found
    return out


def _by_instance(found: list[Json], key: str = "value") -> dict[str, dict[str, Any]]:
    """Instance → variable name → the history row's `key`."""
    out: dict[str, dict[str, Any]] = {}
    for v in found:
        out.setdefault(v["processInstanceId"], {})[v["name"]] = v.get(key)
    return out


async def _cleaning_up(ctx: ClientContext, history: Mapping[str, dict[str, Any]]) -> set[str]:
    """Of the cases a person closed (#526: `closed`, with no stage), those whose process still
    runs, which only their clean-up steps keep going: `_cleaning` for a whole list, in one call."""
    ids = [i for i, variables in history.items() if variables.get("case_status") == "closed"]
    return {i["id"] for i in await ctx.operaton.process_instances(ids)}


async def list_cases(
    ctx: ClientContext,
    user_id: UUID,
    flow: str | None = None,
    status: CaseStatus | None = None,
    status_key: str | None = None,
    status_of: str | None = None,
    *,
    archived: bool = False,
    junked: bool = False,
    among: Collection[str] | None = None,
) -> tuple[list[CaseRow], bool]:
    """Cases, newest first: stages, task counts and the latest values, masked by level, of their
    start fields and of the fields the active release's pages name (issue 462); and whether more
    matched than the 500-row cap. `status_key`: those whose main business status it is, or with
    `status_of` that department's own (`*`: any department's), issue 465. `?status=` and the
    user's scope (#56) are applied before the cap, from the same history requests. `archived`: the
    archived ones instead (issue 555), last archived first; else none of them. `junked`, with
    `archived`: those in Junk (issue 556), last moved there first, else the archived ones that
    aren't. `among`: only the cases with these codes. Who holds the open steps
    (`holders`) takes one engine query and one of ours for every listed case, and their names come
    with the fields' people."""
    from zm_api import case_priority  # it reads this module

    latest = "junked_at desc, " if junked else "archived_at desc, " if archived else ""
    # with the requests of ended sites: they make a site theirs, though they ask nothing (issue 718)
    inbox = await tasks.list_tasks(ctx, user_id, "mine", archived=True)
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
    # without `?status=` the list shows the newest MAX_CASES + 1: no more are looked up
    who = await viewer(
        ctx,
        user_id,
        me.levels,
        inbox,
        limit=None if status or archived else MAX_CASES + 1,
        flow=flow,
        archived=archived,
    )
    async with ctx.db.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(
                        f"select {_COLUMNS} from app.cases where (cast(:f as text) is null"
                        " or flow_key = :f) and (cast(:sk as text) is null or case"
                        f" when cast(:so as text) is null then status_key = :sk else {_OF} end)"
                        " and (archived_at is not null) = :archived"
                        " and (junked_at is not null) = :junked and deleting_at is null"
                        + ("" if among is None else " and code = any(:among)")
                        # a restricted scope is a list of codes: filtered here, under the cap
                        + ("" if who.scope == "all" else " and code = any(:seen)")
                        + f" order by {latest}created_at desc, code desc"
                        + ("" if status else " limit :n")
                    ),
                    # one more tells a cut-off list
                    {
                        "f": flow,
                        "sk": status_key,
                        "so": status_of,
                        "archived": archived,
                        "junked": junked,
                        "among": sorted(among or ()),
                        "n": MAX_CASES + 1,
                        "seen": sorted(who.seen),
                    },
                )
            )
            .mappings()
            .all()
        )
        cases = [tasks.Case(**r) for r in rows]
        versions = {c.release_version for c in cases}
        workflows = await tasks._workflows(conn, versions)
        start_forms = await _start_forms(conn, versions)
        active = await releases.active_release(conn)
    if not cases:
        return [], False
    # the active release's rules too, and its pages, whose lists draw these rows
    newly = tasks.hidden_fields(active.workflow, me.levels) if active is not None else set()
    carried: dict[tuple[int, str], tuple[set[str], list[str]]] = {}
    unseen: dict[tuple[int, str], set[str]] = {}
    for version, key in {(c.release_version, c.flow) for c in cases}:
        paged = [] if active is None else page_fields(active.ui, active.workflow, key)
        searched = [] if active is None else unique_fields(active.workflow, key)
        start = start_forms.get((version, key))
        carried[version, key] = row_fields(
            start, workflows[version], me.levels, paged, newly, searched
        )
        unseen[version, key] = unseen_fields(start, workflows[version], me.levels, newly)
    names = {"case_status", ON_HOLD} | {
        f"{prefix}{s['key']}{suffix}"
        for wf in workflows.values()
        for fl in tasks.flat_flows(wf)
        for s in fl["stages"]
        for prefix, suffix in STAGE_MARKS
    }
    found = await history_variables(ctx, [c.process_instance_id for c in cases], sorted(names))
    history, created = _by_instance(found), _by_instance(found, "createTime")
    cleaning = await _cleaning_up(ctx, history)

    def status_now(c: tasks.Case) -> CaseStatus:
        now = case_status(history.get(c.process_instance_id, {}))
        return "closing" if c.process_instance_id in cleaning else now

    picked = []
    for c in cases:
        variables = history.get(c.process_instance_id, {})
        if "case_status" not in variables:  # the engine lost it, or never started it
            _log.warning(
                "case %s has no history in Operaton", c.code, extra={"client": ctx.client.slug}
            )
        if status is not None and status_now(c) != status:
            continue
        picked.append(c)
    truncated = len(picked) > MAX_CASES
    picked = picked[:MAX_CASES]
    steps: dict[str, list[holders.OpenStep]] = {}
    # an archived case's steps wait, listed nowhere (issue 555)
    for s in await holders.open_steps(ctx, [] if archived else [c.code for c in picked]):
        steps.setdefault(s.case_code, []).append(s)
    known = await holders.supervised(
        ctx,
        me,
        {
            c.code: holders.Viewed(c.id, wf, flow_def, unseen[c.release_version, c.flow])
            for c in picked
            if (flow_def := tasks._flow(wf := workflows[c.release_version], c.flow)) is not None
        },
        (s for found_steps in steps.values() for s in found_steps),
    )
    async with ctx.db.connect() as conn:
        targets = await Targets.read(conn, active.workflow if active is not None else {})
        asked = set().union(*(carried[c.release_version, c.flow][0] for c in picked))
        asked |= {targets.region} if targets.region else set()  # only shown if `may_see` has it
        values = await _latest_values(conn, [c.id for c in picked], asked)
        imported = await stage_imports(conn, [c.id for c in picked])
        ends = await stage_ends(conn, [c.id for c in picked])
        still = await pauses.of_cases(conn, [c.id for c in picked])
        levels = await case_priority.levels(conn, picked, workflows)
        given = await department_statuses(
            conn, {c.id: workflows[c.release_version] for c in picked}
        )
        ids = [
            tasks.person_ids(workflows[c.release_version].get("fields", {}), values.get(c.id, {}))
            for c in picked
        ]
        held_by = holders.people(s for found_steps in steps.values() for s in found_steps)
        names = await tasks.names_of(conn, held_by.union(*ids))
    closed = [
        c
        for c in picked
        if case_status(history.get(c.process_instance_id, {})) in ("closed", "rejected")
    ]
    # shortcut (#243): the list reads the current instance only; a reopened case is open, so its
    # stages come from `m_<stage>`, which the restart carries over. Only the detail merges every
    # instance's activities.
    activities = await _closed_activities(ctx, closed)
    repaired = await _repaired(ctx, closed)
    limit = asyncio.Semaphore(CLOSED_READS)

    async def expand(c: tasks.Case, flow_def: Mapping[str, Any]) -> None:
        """A case in a sub-flow shows its inner stages: a use that is running (or was cut short)
        from its called instance, a finished one as done from the root's row alone."""
        own = activities.get(c.process_instance_id)
        if own is None:
            async with limit:
                own = await ctx.operaton.history_activities(c.process_instance_id)
        activities[c.process_instance_id] = await list_activities(ctx, own, flow_def, limit)

    await asyncio.gather(
        *(
            expand(c, flow_def)
            for c in picked
            if (flow_def := tasks._flow(workflows[c.release_version], c.flow)) is not None
            and uses_of(flow_def)
        )
    )
    mine = Counter(t.case_code for t in inbox)
    steps_only = Counter(t.case_code for t in inbox if t.kind == "step")

    out = []
    for c in picked:
        workflow = workflows[c.release_version]
        flow_def = tasks._flow(workflow, c.flow)
        if flow_def is None:
            continue
        variables = history.get(c.process_instance_id, {})
        may_see, hidden = carried[c.release_version, c.flow]
        shown = tasks.named(
            workflow.get("fields", {}),
            {k: v for k, v in values.get(c.id, {}).items() if k in may_see},
            names,
        )
        now = status_now(c)
        out.append(
            CaseRow(
                code=c.code,
                flow=c.flow,
                title=title(workflow, flow_def, shown) or c.code,
                status=now,
                stages=targets.on(
                    with_pauses(
                        stage_states(
                            flow_def["stages"],
                            variables,
                            activities.get(c.process_instance_id),
                            created.get(c.process_instance_id),
                            repaired=repaired.get(c.id),
                            imported=imported.get(c.id),
                            ends=ends.get(c.id),
                        ),
                        still.get(c.id, ()),
                    ),
                    c.flow,
                    still.get(c.id, ()),
                    values.get(c.id, {}),
                ),
                fields=shown,
                open_tasks=len(steps.get(c.code, [])),
                my_tasks=(mine if now in ("open", "closing") else steps_only)[c.code],
                created_at=c.created_at,
                release_version=c.release_version,
                status_key=c.status_key,
                status_label=c.status_label,
                statuses=given[c.id],
                on_hold=_held(variables),
                hidden=hidden,
                holders=holders.of_case(
                    workflow,
                    flow_def,
                    steps.get(c.code, []),
                    unseen[c.release_version, c.flow],
                    names,
                    known,
                ),
                priority=levels.get(c.id),
                business_code=None
                if active is None
                else business_codes.shown(active.workflow, c.flow, shown),
            )
        )
    return out, truncated


async def viewer(
    ctx: ClientContext,
    user_id: UUID,
    levels: Mapping[str, int],
    inbox: Iterable[tasks.TaskItem],
    only: Collection[tasks.Case] | None = None,
    limit: int | None = None,
    flow: str | None = None,
    archived: bool | None = False,
) -> scope.Viewer:
    """The user's scope (#56) with the codes it admits: their own (`inbox`: their open tasks)
    and, for `department`, the cases that reached one of their departments (`_reached`), every
    case's or `only`'s. One rule for the case list, the case page, files and tasks. `limit`: for
    a list that shows the newest `limit` cases, only that many of the reached ones are looked up
    (the newest of them, which is all the list can show); `flow` narrows them first, and so does
    `archived`: without the archived cases (issue 555), only those, or None for both (a KPI's); the
    cases asked about are found either way."""
    if only is not None:
        archived = None
    async with ctx.db.connect() as conn:
        who = await scope.viewer(conn, user_id, levels, {t.case_code for t in inbox})
    if who.scope != "department":
        return who
    found = await _reached(ctx, who.departments, only, limit, flow, archived)
    return replace(who, reached=frozenset(found))


async def _reached(
    ctx: ClientContext,
    departments: frozenset[str],
    only: Collection[tasks.Case] | None,
    limit: int | None = None,
    flow: str | None = None,
    archived: bool | None = False,
) -> set[str]:
    """Codes of the cases (all, or `only`) that reached a stage of `departments`: the stage has
    started (its `m_<stage>`, read from history for just those stages) or a step there was
    committed, which a stage a close forced back to `queued` still counts.
    For every case, only those that could have are looked at: a case with a committed submission
    of a step in a stage of `departments`, in a stage downstream of it or in a stage parallel to
    it (a close from a sibling stage ends the department's open one), or an open task of such a
    stage (or one offered to a level group of `departments`): the open tasks are paged through
    `all_tasks`, so no case is skipped for being late in the queue. Those candidates, newest
    first, go to history one HISTORY_CHUNK at a time until `limit` of them are found to have
    reached (the later ones can't be among a list's newest `limit`) or they run out.
    Holds a connection only for each read, never for an engine call or `_items`, which takes one
    of its own: a few at once would hold the client's whole pool and wait for each other (#749).
    shortcut: keep the reached stages in the vault (set on commit) if lists get slow."""
    if not departments:
        return set()
    if only is not None:
        async with ctx.db.connect() as conn:
            found = await conn.execute(
                text(f"select {_COLUMNS} from app.cases where id = any(:only)"),
                {"only": [c.id for c in only]},
            )
            rows = list(found.mappings())
    else:
        async with ctx.db.connect() as conn:
            every = await tasks._workflows(
                conn, (await conn.execute(text("select version from app.releases"))).scalars()
            )
        # the steps of the departments' stages, of every stage downstream of them or parallel to
        # them (any stage that isn't strictly before one), in any release
        keys: set[str] = set()
        past: set[str] = set()  # the stages at and after theirs, for the stage imports
        groups: set[str] = set()
        for wf in every.values():
            for fl in tasks.flat_flows(wf):
                mine = {st["key"] for st in fl["stages"] if st["department"] in departments}
                for k in list(mine):
                    mine |= _after(fl["stages"], k)
                past |= mine
                dept = {st["key"] for st in fl["stages"] if st["department"] in departments}
                for st in fl["stages"]:
                    before = st["key"] not in dept and _after(fl["stages"], st["key"]) & dept
                    if not before:
                        for t in tasks_in(stage_steps(st)):
                            # with its approval steps: one by a field has no group (#217)
                            keys |= {t["id"], *approvals.step_ids(t)}
            for d in wf["org"]["departments"]:
                if d["key"] in departments:
                    groups |= {group_id(d["key"], lv["n"]) for lv in d["levels"]}
        open_codes: set[str] = set()
        queries = [
            q
            for q in (
                {"taskDefinitionKeyIn": sorted(keys)} if keys else None,
                # an approval step: its key is `<task>__appr_<dept>_L<n>`, matched by group
                {"candidateGroups": sorted(groups), "includeAssignedTasks": True}
                if groups
                else None,
            )
            if q
        ]
        for q in queries:
            open_now = await ctx.operaton.all_tasks(q)
            items = await tasks._items(ctx, open_now, None, archived=archived is not False)
            open_codes |= {item.case_code for item, _, _ in items}
        # a site imported at a stage (#258, `app.case_stage_imports`) is past it too; the table
        # may not exist yet
        imports = ""
        async with ctx.db.connect() as conn:
            if (
                await conn.execute(text("select to_regclass('app.case_stage_imports') is not null"))
            ).scalar():
                imports = (
                    " or exists (select 1 from app.case_stage_imports i"
                    " where i.case_id = app.cases.id and i.stage = any(:past))"
                )
            # a submission counts by its step's stage in the release, not by who sent it
            found = await conn.execute(
                text(
                    f"select {_COLUMNS} from app.cases where (cast(:f as text) is null"
                    " or flow_key = :f) and (cast(:archived as boolean) is null"
                    " or (archived_at is not null) = :archived) and (code = any(:open)"
                    " or exists (select 1 from app.submissions s where s.case_id = app.cases.id"
                    " and s.status = 'committed'"
                    " and split_part(s.task_def_key, '__appr_', 1) = any(:keys))"
                    + imports
                    + ") order by created_at desc, code desc"
                ),
                {
                    "open": sorted(open_codes),
                    "keys": sorted(keys),
                    "f": flow,
                    "archived": archived,
                    **({"past": sorted(past)} if imports else {}),
                },
            )
            rows = list(found.mappings())
    candidates = [tasks.Case(**r) for r in rows]
    out: set[str] = set()
    for i in range(0, len(candidates), HISTORY_CHUNK):
        out |= await _reach_of(ctx, departments, candidates[i : i + HISTORY_CHUNK])
        if limit is not None and len(out) >= limit:
            break
    return out


async def _reach_of(
    ctx: ClientContext,
    departments: frozenset[str],
    found: list[tasks.Case],
) -> set[str]:
    """Which of `found` reached a stage of `departments` (the rule `_reached` describes)."""
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {c.release_version for c in found})
        submitted = list(
            await conn.execute(
                text(
                    "select distinct c.code, c.release_version, s.task_def_key"
                    " from app.submissions s join app.cases c on c.id = s.case_id"
                    " where s.status = 'committed' and c.id = any(:ids)"
                ),
                {"ids": [c.id for c in found]},
            )
        )

    def ours(c: tasks.Case) -> set[str]:  # the case's stages in `departments`
        flow = tasks._flow(workflows[c.release_version], c.flow)
        return {s["key"] for s in (flow or {}).get("stages", []) if s["department"] in departments}

    stages = {c.process_instance_id: (c, ours(c)) for c in found}
    out: set[str] = set()
    for r in submitted:
        stage = tasks.stage_of(workflows.get(r.release_version) or {"flows": []}, r.task_def_key)
        if stage is not None and stage["department"] in departments:
            out.add(r.code)
    names = sorted({f"m_{k}" for _, keys in stages.values() for k in keys})
    ids = [pid for pid, (c, keys) in stages.items() if keys and c.code not in out]
    for v in await history_variables(ctx, ids, names):
        c, keys = stages[v["processInstanceId"]]
        if v["name"].removeprefix("m_") in keys and v.get("value") != "skipped":
            out.add(c.code)  # a skipped stage never reached the department
    # a stage inside a running sub-flow has no marker on the root until the sub-flow returns: its
    # `call_<stage>` activity in the called instance says it was reached (S3-54)
    limit = asyncio.Semaphore(CLOSED_READS)

    async def inner(c: tasks.Case, keys: set[str]) -> None:
        flow = tasks._flow(workflows[c.release_version], c.flow) or {"stages": []}
        mine = {s["key"] for s in flow["stages"] if s.get("via") and s["key"] in keys}
        async with limit:
            own = await ctx.operaton.history_activities(c.process_instance_id)
        rows = await list_activities(ctx, own, flow, limit)
        if any(str(a.get("activityId", "")).removeprefix("call_") in mine for a in rows):
            out.add(c.code)

    await asyncio.gather(
        *(
            inner(c, keys)
            for c, keys in stages.values()
            if c.code not in out
            and keys
            and any(
                s.get("via") and s["key"] in keys
                for s in (tasks._flow(workflows[c.release_version], c.flow) or {"stages": []})[
                    "stages"
                ]
            )
        )
    )
    return out


async def _start_forms(
    conn: AsyncConnection, versions: Iterable[int]
) -> dict[tuple[int, str], dict[str, Any]]:
    """(release version, flow) → that release's start form `{schema, layout}`."""
    rows = await conn.execute(
        text("select version, forms from app.releases where version = any(:v)"),
        {"v": sorted(set(versions))},
    )
    return {
        (r.version, key.removeprefix("start:")): form
        for r in rows
        for key, form in r.forms.items()
        if key.startswith("start:")
    }


def uses_of(flow_def: Mapping[str, Any]) -> set[str]:
    """The sub-flow uses of a flattened flow: the keys its stages are `via`."""
    return {s["via"] for s in flow_def["stages"] if s.get("via")}


async def with_inner_activities(
    ctx: ClientContext, activities: list[Json], uses: set[str]
) -> list[Json]:
    """`activities` (a case's call activities) followed by those of each sub-flow use's called
    instance, whose `call_<stage>` rows are the sub-flow's stages (S3-54)."""
    inner: list[Json] = []
    for a in activities:
        called = a.get("calledProcessInstanceId")
        if called and str(a.get("activityId", "")).removeprefix("call_") in uses:
            inner += await ctx.operaton.history_activities(str(called))
    return [*activities, *inner]


async def without_idle_cleanups(
    ctx: ClientContext, activities: list[Json], stages: Iterable[Mapping[str, Any]]
) -> list[Json]:
    """`activities` without the ended clean-ups that opened no step: one that names the steps it
    undoes (issue 525) runs at every close, and has nothing to do when none of them was done. By
    what its process did, as the stage of an imported or moved case may never have run here."""
    named = {f"cleanup-{s['key']}" for s in stages if cleanup_marks(s)}
    out: list[Json] = []
    for a in activities:
        run = a.get("calledProcessInstanceId")
        if a.get("activityId") in named and a.get("endTime") and run:
            if not await ctx.operaton.history_activities(str(run), "userTask"):
                continue
        out.append(a)
    return out


SAME_MOMENT = timedelta(seconds=5)
"""How far apart the engine may date what one of its transactions did."""


async def breach_events(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    flow_def: Mapping[str, Any],
    activities: list[Json],
    moved: bool = False,
) -> "list[Event]":
    """The SLA breaches of a case (#219): each stage run's fired `<x>_breach` timer boundary,
    read only for flows with an `on_breach`. What it did comes from the release's workflow: for a
    case that `moved` to another release, the one it fired on, which the engine keeps for what had
    ended by then."""
    from zm_api.case_controls import task_slas  # it imports this module

    slas: dict[str, Mapping[str, Any]] = {}
    for t in tasks._flow_tasks(flow_def):
        for key, i in ((t["id"], None), *((s, n) for n, s in enumerate(approvals.step_ids(t)))):
            if (sla := policy.task_sla(workflow, t, i)).get("on_breach"):
                slas[key] = sla
    if not slas and not moved:
        return []
    uses = uses_of(flow_def)
    found: list[Event] = []
    for a in activities:
        run, stage = a.get("calledProcessInstanceId"), str(a.get("activityId", ""))
        if not run or not stage.startswith("call_") or stage.removeprefix("call_") in uses:
            continue
        for b in await ctx.operaton.history_activities(str(run), "boundaryTimer"):
            owner = str(b.get("activityId", "")).removesuffix("_breach")
            if not str(b.get("activityId", "")).endswith("_breach") or not b.get("endTime"):
                continue
            on, sla = workflow, slas.get(owner, {})
            if moved:
                on = (await releases.release_for_task(ctx, b["processDefinitionId"])).workflow
                sla = task_slas(on).get(owner, {})
            if late := sla.get("on_breach"):
                outcome, button = late["do"], late.get("outcome")
                found.append(
                    Event(
                        "sla_breach",
                        time_of(b["endTime"]),
                        stage=stage.removeprefix("call_"),
                        task=owner,
                        task_name=task_name(on, owner),
                        outcome=outcome,
                        label=approvals.outcome_label(on, owner, button),
                        reason=late.get("reason"),
                        deadline=deadline_words(sla, late, on.get("schema_version", 1)),
                    )
                )
                # issue 552: rejecting the case cuts the stage short in the breach's own transaction
                # (`test_breach_timer_auto_rejects`). One that only ended the stage or sent it back
                # does not, even if something else cut the stage short later
                at, over = found[-1].at, time_or_none(a.get("endTime"))
                if (
                    a.get("canceled")
                    and over is not None
                    and over - at < SAME_MOMENT
                    and (
                        outcome == "reject_case"
                        or approvals.rejects_case(on, owner, button or outcome)
                    )
                ):
                    found.append(
                        Event(
                            "rejected",
                            at,
                            stage=found[-1].stage,
                            task=owner,
                            task_name=found[-1].task_name,
                            reason=late.get("reason"),
                        )
                    )
    return found


async def list_activities(
    ctx: ClientContext,
    own: list[Json],
    flow_def: Mapping[str, Any],
    limit: asyncio.Semaphore,
) -> list[Json]:
    """`own` (a case's root call activities) for a list row: each sub-flow use that is running or
    was cut short adds its called instance's rows (one read, bounded by `limit`); a use that
    finished adds a done row per inner stage without any read (S3-54)."""
    inside: dict[str, list[str]] = {}
    for s in flow_def["stages"]:
        if s.get("via"):
            inside.setdefault(s["via"], []).append(s["key"])

    async def read(called: str) -> list[Json]:
        async with limit:
            return await ctx.operaton.history_activities(called)

    reads, done = [], []
    for a in own:
        use = str(a.get("activityId", "")).removeprefix("call_")
        if use not in inside:
            continue
        if a.get("endTime") and not a.get("canceled"):
            done += [
                {
                    "activityId": f"call_{k}",
                    "startTime": a.get("startTime"),
                    "endTime": a["endTime"],
                    "whole": True,  # the times of the sub-flow, not the stage's own
                }
                for k in inside[use]
            ]
        elif a.get("calledProcessInstanceId"):
            reads.append(read(str(a["calledProcessInstanceId"])))
    found = await asyncio.gather(*reads)
    return [*own, *done, *(row for rows in found for row in rows)]


async def _closed_activities(ctx: ClientContext, closed: list[tasks.Case]) -> dict[str, list[Json]]:
    """Call-activity history of each closed case, a few at a time. Operaton's activity query
    takes one process instance (HistoricActivityInstanceQueryDto has no `processInstanceIdIn`),
    so this is one request per closed case; open and completed cases need none."""
    limit = asyncio.Semaphore(CLOSED_READS)

    async def read(c: tasks.Case) -> tuple[str, list[Json]]:
        async with limit:
            return c.process_instance_id, await ctx.operaton.history_activities(
                c.process_instance_id
            )

    return dict(await asyncio.gather(*(read(c) for c in closed)))


async def _repaired(
    ctx: ClientContext, closed: list[tasks.Case]
) -> dict[UUID, dict[str, StageState]]:
    """Each closed case's stage runs a repair took back or skipped (`repair.repaired_states`), so
    that they don't read as cut short by the close (issue 731)."""
    from zm_api import repair  # it reads this module

    if not closed:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select case_id, action, cancelled from app.case_repairs"
                " where case_id = any(:ids) order by at, id"
            ),
            {"ids": [c.id for c in closed]},
        )
        found: dict[UUID, list[Any]] = {}
        for r in rows.all():
            found.setdefault(r.case_id, []).append(r)
    return {case: {**repair.repaired_states(each)} for case, each in found.items()}


@dataclass(frozen=True)
class CaseFile:
    """One confirmed version of a document field (#51); its key stays with the API."""

    id: UUID
    field: str
    version: int
    name: str
    size_bytes: int
    content_type: str | None
    uploaded_by: UUID
    uploaded_by_name: str | None
    uploaded_at: datetime


def kept_versions(defs: Mapping[str, Any], files: list[CaseFile]) -> list[CaseFile]:
    """`files` (newest version first per field) without the older versions of a field whose
    rule doesn't keep them (S3-D1: hidden, never deleted). A slot that takes a list of files
    (issue 221) lists them all: a rework can keep an earlier file next to new ones, so its newest
    version alone isn't the slot's files."""
    seen: set[str] = set()
    out = []
    for f in files:
        rule = defs.get(f.field, {}).get("document", {})
        many = (rule.get("min_files") or rule.get("max_files")) is not None
        if (
            f.field in seen
            and not rule.get("keep_versions")
            and not (many and rule.get("max_files") != 1)
        ):
            continue
        seen.add(f.field)
        out.append(f)
    return out


async def visible(
    ctx: ClientContext, user_id: UUID, case: tasks.Case, levels: Mapping[str, int]
) -> bool:
    """Whether one case is in the user's scope (#56), for routes that name it without reading it
    whole (its files, a task)."""
    return case.code in await openable(ctx, user_id, [case], levels)


async def openable(
    ctx: ClientContext, user_id: UUID, found: Collection[tasks.Case], levels: Mapping[str, int]
) -> set[str]:
    """The codes of those of `found` in the user's scope (#56), asked about together: what it costs
    follows these cases, not the client's. Only a restricted scope costs anything: `all` is told
    from the user and the release alone, with no submissions or task queries."""
    async with ctx.db.connect() as conn:
        if (await scope.user_scope(conn, user_id, levels))[0] == "all":
            return {c.code for c in found}
    one = next(iter(found)).code if len(found) == 1 else None
    mine = await tasks.list_tasks(ctx, user_id, "mine", case=one, archived=True)
    who = await viewer(ctx, user_id, levels, mine, found)
    return {c.code for c in found if who.admits(c.code)}


async def case_files(
    ctx: ClientContext, user_id: UUID, code: str, field: str | None = None
) -> list[CaseFile]:
    """A case's committed files (a submission or the start holds them) by field, newest version
    first, by its own release's rules. Fields hidden from the user's level are left out; asking
    for one is 404, like an unknown case."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
    if not await visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        hidden = await tasks.hidden_now(conn, workflow, me.levels)
        if field in hidden:
            raise NotFound("No such field")
        rows = await conn.execute(
            text(
                "select f.id, f.field, f.version, f.name, f.size_bytes, f.content_type,"
                " f.uploaded_by, u.name as uploaded_by_name, f.confirmed_at as uploaded_at"
                " from app.files f left join app.users u on u.id = f.uploaded_by"
                " where f.case_id = :c and f.status = 'confirmed' and f.version is not null"
                " and (cast(:f as text) is null or f.field = :f) order by f.field, f.version desc"
            ),
            {"c": case.id, "f": field},
        )
        found = [CaseFile(**r) for r in rows.mappings() if r["field"] not in hidden]
    return kept_versions(workflow.get("fields", {}), found)


@dataclass
class Section:
    key: str
    title: str
    fields: list[dict[str, Any]]
    """`{key, label, type, value, since, property}` per field, in layout order."""


@dataclass
class OpenTask:
    id: str
    name: str
    stage: str | None
    assignee: str | None
    can_act: bool
    can_reassign: bool = False
    item: str | None = None
    """Inside a for-each block, the item it is for (issue 218)."""
    can_escalate: bool = False
    """The flow lets its steps be escalated by hand and the case is open (issue 248); where that
    hands the step on (issue 506), only for who may do it or may reassign it."""
    kind: Literal["step", "missing_details", "missing_approval"] = "step"


@dataclass
class Decision:
    task: str
    task_name: str
    by: UUID
    by_name: str | None
    outcome: str | None
    comment: str | None
    at: datetime
    outcome_label: str | None = None
    """The outcome as the step names it, e.g. "Send back to Due diligence" (#52)."""
    reason: str | None = None
    """A rejection's reason id, and its label (#52)."""
    reason_label: str | None = None


EventKind = Literal[
    "created",
    "stage_started",
    "stage_done",
    "stage_closed",
    "cleanup_started",
    "cleanup_done",
    "submitted",
    "reassigned",
    "repaired",
    "corrected",
    "sla_breach",
    "deadline_notice",
    "rejected",
    "withdrawn",
    "closed",
    "flow_changed",
    "archived",
    "restored",
    "junked",
    "unjunked",
    "held",
    "resumed",
    "escalated",
    "broadcast",
    "settled",
    "details",
    "help_asked",
    "help_answered",
    "priority",
    "more_time",
    "went_on",
]


CONTROL_EVENTS: dict[str, EventKind] = {
    "withdraw": "withdrawn",
    "hold": "held",
    "resume": "resumed",
    "close": "closed",
    "change_flow": "flow_changed",
    "archive": "archived",
    "restore": "restored",
    "junk": "junked",
    "unjunk": "unjunked",
}
"""What an `app.case_controls` row reads as."""


@dataclass
class Event:
    """One line of the case's activity (S2-29): what, when and who, never a form value."""

    kind: EventKind
    at: datetime
    stage: str | None = None
    task: str | None = None
    task_name: str | None = None
    by: UUID | None = None
    by_name: str | None = None
    from_name: str | None = None
    """`reassigned`: who held the step before (null if nobody did)."""
    to_name: str | None = None
    """`reassigned`: who holds it now. `help_asked`: the colleague asked; `help_answered`: who had
    asked (issue 500)."""
    action: str | None = None
    """`repaired` (#243): `move`, `skip`, `reopen` or `step`; `stage` is its target, and `label`
    the step reopened (issue 550). `reassigned`:
    `later_steps` when its person field changed too (issue 499). `escalated` (issue 463):
    `handover` when a missed deadline, or a person (issue 506), gave the step to `to_name` alone.
    `priority`: `by_rule` when someone gave the case back to its flow's rule."""
    reason: str | None = None
    """`repaired`, `corrected`: why, as the person wrote it."""
    field: str | None = None
    """`corrected` (#260): the field's key and label; `old` and `new` are null when the field is
    hidden from the viewer. `priority` (issue 558): the levels in `old` and `new`, and nobody in
    `by` when a new value changed it."""
    label: str | None = None
    old: Any = None
    new: Any = None
    outcome: str | None = None
    """`sla_breach` (#219): what the breach did, a `Breach.do`; the button it pressed is in `label`
    and its reason in `reason` (issue 516)."""
    deadline: str | None = None
    """`sla_breach`, `deadline_notice` and an `escalated` of the SLA: the deadline that caused it,
    in words (issue 516)."""
    connector: str | None = None
    """`submitted` by a connector's step (#245): `done`, `refused` (the history's comment says
    why) or `by_hand`."""
    # issue 248: `escalated` names its target in `to_name`, its step in `task`, and its reason; one
    # the SLA made (issue 463) has nobody in `by`, and no `to_name` when the viewer may not know;
    # issue 516: `deadline_notice`, a deadline that only told people: whom, in `to_name`
    # `broadcast` names the broadcast in `label` and the stage it opened in
    # issue 552: `rejected`, a decision (or an approval's breach, with nobody in `by`) that
    # rejected the case: its step, the picked reason in `label`, the comment in `reason`; with no
    # step, a stage's trigger that failed (issue 546), its `if_not_met`'s words in `reason`; those
    # of a step's own trigger (issue 548) name that step, with nobody in `by`
    # issue 720: `more_time`: `action` is `asked`, `given`, `refused` or `too_late`, the due dates
    # before and after in `old` and `new`, the reason in `reason`
    # issue 775: `went_on`, the case went on without the step while it stayed open: who let it in
    # `by`, why in `reason`
    # #367: `settled`, the owner's choice for a case moved with changed decisions: `action` keep or
    # reopen, `label` the release it moved to, `stage` the one reopened, `reason` how that went;
    # `ask` (issue 844): the approvals it passed without are asked for


def question_events(
    rows: Iterable[Any],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    hidden: set[str],
    known: Collection[str] = (),
) -> list[Event]:
    """Who asked a colleague about a step, and who answered, when (issue 500). Whoever asked holds
    the step: unnamed when a field the viewer can't see may say who that is, unless they look after
    the step (`known`)."""
    out = []
    for q in rows:
        secret = q.task_def_key not in known and holders.is_secret(
            workflow, flow, q.task_def_key, hidden
        )
        asker = None if secret else q.owner_name
        step: dict[str, Any] = {
            "stage": (tasks.stage_of(workflow, q.task_def_key) or {}).get("key"),
            "task": q.task_def_key,
            "task_name": task_name(workflow, q.task_def_key),
        }
        by = None if secret else q.owner
        out.append(Event("help_asked", q.at, by=by, by_name=asker, to_name=q.delegate_name, **step))
        if q.answered:
            out.append(
                Event(
                    "help_answered",
                    q.resolved_at,
                    by=q.delegate,
                    by_name=q.delegate_name,
                    to_name=asker,
                    **step,
                )
            )
    return out


def _settled_by(m: Any) -> str:
    """Who settled it: a redo is always the owner's; a keep in a release change (issue 434) is
    whoever opened it, or the client admin's choice in it."""
    if m.settled.get("choice") == "reopen" or not getattr(m, "by_change", False):
        return "Owner"
    return {"owner": "Owner", "admin": "Client admin"}.get(
        getattr(m, "change_as", None) or "", "Release change"
    )


def settled_events(moves: Iterable[Any]) -> list[Event]:
    """#367 review: each finished move that settled this case's changed decisions, as the owner
    or the client admin chose (`app.case_migrations.rechecks`), so a Keep is on record as a
    Reopen is."""
    return [
        Event(
            "settled",
            m.at,
            stage=m.settled.get("stage"),
            by=m.started_by,
            by_name=_settled_by(m),
            action=m.settled.get("choice"),
            label=f"v{m.to_version}",
            reason=m.settled.get("outcome"),
        )
        for m in moves
    ]


async def _more_time(conn: AsyncConnection, case_id: UUID) -> Sequence[Any]:
    found = await conn.execute(
        text(
            "select x.*, a.name as asker, d.name as decider from app.deadline_extensions x"
            " left join app.users a on a.id = x.asked_by"
            " left join app.users d on d.id = x.decided_by where x.case_id = :c"
        ),
        {"c": case_id},
    )
    return found.all()


def more_time_events(
    rows: Iterable[Any],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    hidden: Collection[str],
    known: Collection[str] = (),
) -> list[Event]:
    """Issue 720: who asked for more time for which step, and what came of it; no item of a field
    the viewer may not see (`hidden`). Whoever asked may hold the step: unnamed as in
    `question_events`."""
    out: list[Event] = []
    for x in rows:
        secret = (
            bool(hidden)
            and x.task_key not in known
            and holders.is_secret(workflow, flow, x.task_key, hidden)
        )
        shown = x.item and tasks.for_each_field(workflow, x.task_key) not in hidden
        every = Event(
            "more_time",
            x.asked_at,
            task=x.task_ids[0],
            task_name=f"{x.step_name} ({x.item})" if shown else x.step_name,
            by=None if secret else x.asked_by,
            by_name=None if secret else x.asker,
            action="asked",
            reason=x.reason,
            old=x.old_due.isoformat(),
            new=x.asked_due.isoformat(),
        )
        given = replace(every, new=x.new_due.isoformat())
        direct = x.decided_by == x.asked_by  # given without asking anyone
        if not direct:
            out.append(every)
        if x.decided_at is not None:
            action = "refused" if x.state == "refused" else "given"
            said = {"at": x.decided_at, "action": action, "reason": x.answer}
            by = {"reason": x.reason} if direct else {"by": x.decided_by, "by_name": x.decider}
            out.append(replace(given, **said | by))
        if x.state == "too_late" and x.closed_at is not None:
            ended = {"at": x.closed_at, "by": None, "by_name": None, "reason": None}
            out.append(replace(given, **ended, action="too_late"))
    return out


def trigger_rejection(
    workflow: Mapping[str, Any],
    flow_key: str,
    variables: Mapping[str, Any],
    activities: list[Json],
) -> list[Event]:
    """Issue 546: a stage's failed trigger rejected the case (its `if_not_met`): why, with no step
    and nobody in `by`. Told from a step's own reject by the stage never having run."""
    status = str(variables.get("case_status") or "")
    ending, _, stage = status.partition(":")
    if ending not in ("rejected", "rejecting") or not activities:
        return []
    flow = next((f for f in workflow["flows"] if f["key"] == flow_key), {"stages": []})
    subflows = workflow.get("subflows") or {}
    ran = {str(a.get("activityId")) for a in activities}
    for s in flow["stages"]:
        inner = subflows.get(s["use"], {}).get("stages", []) if "use" in s else []
        # a sub-flow's own use that never ran rejects as its first stage
        for x, named in [
            (s, inner[0]["key"] if inner else s["key"]),
            *((i, i["key"]) for i in inner),
        ]:
            how = x.get("if_not_met")
            if named == stage and isinstance(how, dict) and f"call_{x['key']}" not in ran:
                at = max(time_of(a.get("endTime") or a["startTime"]) for a in activities)
                return [Event("rejected", at, stage=stage, reason=how["reason"])]
    return []


async def step_rejection(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    variables: Mapping[str, Any],
    activities: list[Json],
) -> list[Event]:
    """`trigger_rejection` for what rejected the case at a step with nobody deciding it: the step's
    own trigger (issue 548) or one of its routes (issue 495), whose label is why. Its stage ran, and
    its process passed the step's `<step>__unmet` or `<step>__ends_<n>`."""
    ending, _, key = str(variables.get("case_status") or "").partition(":")
    _, steps = waiting(workflow, flow["key"]).get(key, ({}, []))
    how = {
        step_unmet(t["id"]): (t, t["if_not_met"]["reason"])
        for t in steps
        if isinstance(t.get("if_not_met"), dict)
    }
    stage = next((s for s in flow["stages"] if s["key"] == key), {})
    for t in tasks_in(stage_steps(stage)):
        for i, r in enumerate(t.get("route") or []):
            if r["to"] == "@reject":
                how[route_end(t["id"], i)] = t, r["label"]
    if ending not in ("rejected", "rejecting") or not how:
        return []
    runs = [a for a in activities if a.get("activityId") == f"call_{key}"]
    run = runs[-1].get("calledProcessInstanceId") if runs else None
    if not run:
        return []
    for a in await ctx.operaton.history_activities(str(run), "intermediateNoneThrowEvent"):
        if (by := how.get(str(a["activityId"]))) and a.get("endTime") and not a.get("canceled"):
            t, reason = by
            return [
                Event(
                    "rejected",
                    time_of(a["endTime"]),
                    stage=key,
                    task=t["id"],
                    task_name=t.get("name"),
                    reason=reason,
                )
            ]
    return []


def events(
    created: Event,
    activities: list[Json],
    submitted: Iterable[Event],
    repaired: Mapping[str, Any] | None = None,
) -> list[Event]:
    """`created`, then each stage run's start and end (its call activity's history; a cancelled
    run, closed or cut short by a close, ends `stage_closed`, unless a repair cancelled it, which
    has its own event: its id is in `repaired`), each stage's cleanup run (issue 247: its
    compensation handler, `cleanup-<stage>`) and each submission, oldest first.
    `created` leads: the case row is written once Operaton has started the case, so its time
    trails the first stage's start."""
    found = list(submitted)  # a submission completes its task before the stage it ends
    for a in activities:
        activity = str(a.get("activityId", ""))
        if activity.startswith("cleanup-"):
            stage = activity.removeprefix("cleanup-")
            found.append(Event("cleanup_started", time_of(a["startTime"]), stage=stage))
            if a.get("endTime") and not a.get("canceled"):
                found.append(Event("cleanup_done", time_of(a["endTime"]), stage=stage))
            continue
        stage = activity.removeprefix("call_")
        found.append(Event("stage_started", time_of(a["startTime"]), stage=stage))
        if a.get("endTime") and str(a.get("id")) not in (repaired or {}):
            kind: EventKind = "stage_closed" if a.get("canceled") else "stage_done"
            found.append(Event(kind, time_of(a["endTime"]), stage=stage))
    return [created, *sorted(found, key=lambda e: e.at)]


@dataclass(frozen=True)
class Starting:
    """A stage the case is moving to (#261): its start is a job the engine runs seconds after the
    step before it committed. `stuck`: the job failed every retry (an incident); the owner sees
    the engine's message, this says only that it is waiting on them."""

    stage: str
    name: str
    stuck: bool = False
    step: str | None = None
    """Set (261b) when the stage has started and a step inside it waits for its job (a rule
    step): the step's name. The stage is continuing, not moving."""


@dataclass(frozen=True)
class LinkedCase:
    """A case on the other end of a link (#223): the parent (`started_from`) or a child."""

    id: UUID
    code: str
    step: str
    """The parent's step that opened the child."""
    result: str | None
    """The child's end: completed, rejected or withdrawn; None while it runs."""
    archived: bool = False


async def case_links(
    conn: AsyncConnection, case_id: UUID
) -> tuple[LinkedCase | None, list[LinkedCase]]:
    """(the case that opened this one, the cases this one opened), oldest link first."""
    rows = (
        (
            await conn.execute(
                text(
                    "select l.parent_case_id, l.child_case_id, l.step, l.result,"
                    " p.code as parent_code, c.code as child_code,"
                    " p.archived_at is not null as parent_archived,"
                    " c.archived_at is not null as child_archived from app.case_links l"
                    " join app.cases p on p.id = l.parent_case_id"
                    " join app.cases c on c.id = l.child_case_id"
                    " where l.parent_case_id = :c or l.child_case_id = :c order by l.id"
                ),
                {"c": case_id},
            )
        )
        .mappings()
        .all()
    )
    from_ = next(
        (
            LinkedCase(
                r["parent_case_id"], r["parent_code"], r["step"], r["result"], r["parent_archived"]
            )
            for r in rows
            if r["child_case_id"] == case_id
        ),
        None,
    )
    mine = [
        LinkedCase(r["child_case_id"], r["child_code"], r["step"], r["result"], r["child_archived"])
        for r in rows
        if r["parent_case_id"] == case_id
    ]
    return from_, mine


@dataclass(frozen=True)
class AutoStart:
    """How a case started by itself (issue 246): a date rule or a schedule, not a person."""

    kind: str
    """`date_rule` or `schedule`."""
    key: str
    """The rule's key, or the scheduled flow's."""
    label: str
    """What the case header says: the rule key, or "Every <every>"."""


async def auto_links(
    conn: AsyncConnection, case_id: UUID, workflow: Mapping[str, Any]
) -> tuple[AutoStart | None, LinkedCase | None, list[LinkedCase]]:
    """(how this case started by itself, the case it started from, the cases it started by
    itself), oldest first. A date rule with `link` false doesn't show its source; `workflow` is
    the case's release, for that flag and the schedule's period."""
    rows = (
        (
            await conn.execute(
                text(
                    "select 'date_rule' as kind, r.rule as key, r.source_case_id,"
                    " r.started_case_id, s.code as source_code, c.code as started_code, r.at,"
                    " s.archived_at is not null as source_archived,"
                    " c.archived_at is not null as started_archived"
                    " from app.date_rule_runs r join app.cases s on s.id = r.source_case_id"
                    " join app.cases c on c.id = r.started_case_id"
                    " where r.source_case_id = :c or r.started_case_id = :c"
                    " union all"
                    " select 'schedule', r.flow, r.source_case_id, r.started_case_id,"
                    " s.code, c.code, r.at, s.archived_at is not null,"
                    " c.archived_at is not null from app.schedule_runs r"
                    " left join app.cases s on s.id = r.source_case_id"
                    " join app.cases c on c.id = r.started_case_id"
                    " where r.source_case_id = :c or r.started_case_id = :c"
                    " order by at"
                ),
                {"c": case_id},
            )
        )
        .mappings()
        .all()
    )
    rules = {r.get("key"): r for r in workflow.get("date_rules") or []}
    flows = {f.get("key"): f for f in workflow.get("flows") or []}
    auto: AutoStart | None = None
    from_: LinkedCase | None = None
    mine: list[LinkedCase] = []
    for r in rows:
        step = f"{r['kind']}:{r['key']}"
        if r["started_case_id"] == case_id:
            every = ((flows.get(r["key"]) or {}).get("schedule") or {}).get("every")
            label = r["key"] if r["kind"] == "date_rule" else f"Every {every or 'period'}"
            auto = AutoStart(r["kind"], r["key"], label)
            shown = r["kind"] == "schedule" or (rules.get(r["key"]) or {}).get("link", True)
            if shown and r["source_case_id"] is not None:
                from_ = LinkedCase(
                    r["source_case_id"], r["source_code"], step, None, r["source_archived"]
                )
        if r["source_case_id"] == case_id:
            mine.append(
                LinkedCase(
                    r["started_case_id"], r["started_code"], step, None, r["started_archived"]
                )
            )
    return auto, from_, mine


@dataclass
class CaseDetail:
    row: CaseRow
    sections: list[Section] = field(default_factory=list)
    open_tasks: list[OpenTask] = field(default_factory=list)
    open_steps: list[holders.Line] = field(default_factory=list)
    """Every open step, whoever may act on it (issue 463)."""
    overwrites: list[overwrite_reviews.OverwriteOut] = field(default_factory=list)
    """Answers one person replaced for another (issue 644), for who may accept or correct them."""
    history: list[Decision] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    starting: list[Starting] = field(default_factory=list)
    can_repair: bool = False
    """The user may move the case to a stage, skip one or reopen it (#243): `repair.may_repair`."""
    started_from: LinkedCase | None = None
    linked: list[LinkedCase] = field(default_factory=list)
    started_automatically: AutoStart | None = None
    go_on: list[Any] = field(default_factory=list)
    """The steps the user can let the case go on without now (issue 775): `go_on.Offer`."""
    can_withdraw: bool = False
    """The user may withdraw the open case (issue 220): `case_controls.may`."""
    withdraw_reason_required: bool = False
    can_close: bool = False
    """The user may close the case, or end its clean-up (#526): the live release's
    `controls.close`."""
    can_hold: bool = False
    """The user may hold the open case, or resume it while held."""
    archived: Any = None
    """Who archived the case, when and why (`archives.Record`, issue 555); None: it isn't."""
    junked: bool = False
    """It is in Junk (issue 556), so archived too."""
    can_archive: bool = False
    can_restore: bool = False
    """The live release's `controls.archive` and `controls.restore`: `archives.may`."""
    start_rules: bool = False
    """The flow has start rules (issue 394): `GET /app/cases/{code}/start-rules` says which the user
    may use now."""
    receivable: list[dict[str, Any]] = field(default_factory=list)
    """Events the user may mark received on the open case (issue 244): `hooks.receivable`."""
    can_set_priority: bool = False
    """The user may set the open case's priority (issue 558): `case_priority.may_set`."""
    priority_by_hand: bool = False
    """Someone set it: the flow's rule doesn't count until they give it back."""


async def starting(
    ctx: ClientContext, instance_id: str, stages: list[Mapping[str, Any]]
) -> list[Starting]:
    """What a running case waits on us for: the stages it is moving to (transition instances before
    `call_<stage>`) and, inside a running stage, a step whose job hasn't run yet (261b: a rule
    step) or the worker does (#223, #245); each stuck once an incident holds it."""
    names = {s["key"]: s["name"] for s in stages}
    try:
        tree = await ctx.operaton.activity_instances(instance_id)
        return await _waiting_jobs(ctx, instance_id, tree, names, None)
    except NotFound:  # ended (or was deleted) between reading its status and now
        return []


def _transitions(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Where the tree waits for no person: before a job, or at a step the worker does (the one
    kind of service task that waits)."""
    out = list(node.get("childTransitionInstances") or [])
    for child in node.get("childActivityInstances") or []:
        out += [child] if child.get("activityType") == "serviceTask" else _transitions(child)
    return out


async def _waiting_jobs(
    ctx: ClientContext,
    instance_id: str,
    tree: Mapping[str, Any],
    names: Mapping[str, str],
    stage: str | None,
) -> list[Starting]:
    """One process instance and its activity tree: the main one or a sub-flow's (`stage` None,
    whose `call_<stage>` continuations are stage starts), or a stage's (any continuation is a
    step waiting for its job)."""
    waiting = {
        a: str(t.get("activityName") or a)  # a for-each's items wait at one step: one line
        for t in _transitions(tree)
        if (a := str(t.get("activityId", ""))) and (stage or a[5:] in names and a[:5] == "call_")
    }
    failed = (
        {i.get("activityId") for i in await ctx.operaton.incidents(instance_id)}
        if waiting
        else set()
    )
    if stage:
        return [Starting(stage, names[stage], a in failed, step) for a, step in waiting.items()]
    out = [Starting(a[5:], names[a[5:]], a in failed) for a in waiting]
    if not any(
        str(c.get("activityId", "")).startswith("call_")
        for c in tree.get("childActivityInstances") or []
    ):
        return out  # the usual case for a waiting stage start: nothing running to look inside
    for child in await ctx.operaton.find_instances({"superProcessInstance": instance_id}):
        inner = await ctx.operaton.activity_instances(child["id"])
        # a stage's process key ends in `__<stage>`, a sub-flow's names no stage (its own stages are
        # one level down). Not from the definition id: past 64 characters it has no key in it
        key = str(child.get("definitionKey") or "").rsplit("__", 1)[-1]
        out += await _waiting_jobs(ctx, child["id"], inner, names, key if key in names else None)
    return out


async def instances(conn: AsyncConnection, case: tasks.Case) -> list[str]:
    """The case's main process instances: earlier ones (a reopen starts a new one, #243), oldest
    first, then the current."""
    rows = await conn.execute(
        text("select instance_id from app.case_instances where case_id = :c order by id"),
        {"c": case.id},
    )
    return [*[r.instance_id for r in rows], case.process_instance_id]


def release_properties(forms: Mapping[str, Any]) -> dict[str, Any]:
    """Every field's schema property across a release's forms, a start form's first."""
    out: dict[str, Any] = {}
    for key in sorted(forms, key=lambda k: not k.startswith("start:")):
        for name, prop in forms[key]["schema"].get("properties", {}).items():
            out.setdefault(name, prop)
    return out


def _property(properties: Mapping[str, Any] | None, field: str) -> dict[str, Any] | None:
    prop = (properties or {}).get(field)
    if prop is None or prop.get("x-zm-type") in {"document", "computed"}:
        return None
    return dict(prop)


def sections(
    form: Mapping[str, Any],
    values: Mapping[str, Any],
    defs: Mapping[str, Any],
    known: Mapping[str, Any],
    properties: Mapping[str, Any] | None = None,
    *,
    steps: Iterable[tuple[str, str, Mapping[str, Any]]] = (),
    correctable: Collection[str] = (),
    named_only: Collection[str] = (),
) -> list[Section]:
    """A form as the user sees it (`tasks.visible_form`), filled with the case's values and
    labelled from `defs`, its release's fields (S2-25): a renamed field shows its new label, and
    a field hidden since (removed) still shows a value the case has. A field missing from
    `known`, the case's own release's fields, has `since`: the release that added it. A value
    whose field the form no longer places is listed last, in an `_other` section (section keys
    are ids, so it can't clash with one). `properties`: the case's own release's JSON-schema
    property of each field, from any of its forms (`release_properties`); each cell carries its
    own as `property` (none for a document or computed field, or one that release lacks).
    `steps` (`step_forms`): after the start form's sections, what each step filled in, in a section
    `step.<task id>` (issue 476). `correctable`: the fields the user may correct; a cell says so
    where `corrections.correct` takes one, so not for a field without a `property`.
    `named_only`: the fields to show only in a block that names Other details."""
    props = form["schema"].get("properties", {})

    def cell(f: str) -> dict[str, Any]:
        d = defs.get(f, {})  # every published field, unless deleted before S2-25's rules
        prop = _property(properties, f)
        out = {
            "key": f,
            "label": d.get("label", f),
            "type": d.get("type"),
            "value": values.get(f),
            "since": None if f in known else d.get("since"),
            "property": prop,
            "can_correct": prop is not None and f in correctable,
        } | ({"unit": d["unit"]} if d.get("unit") else {})  # issue 339
        return out | ({"named_only": True} if f in named_only else {})

    out = []
    for s in form["layout"]:
        cells = [
            c["field"]
            for row in s["rows"]
            for c in row
            if c["field"] in props or c["field"] in values
        ]
        out.append(Section(key=s["key"], title=s["title"], fields=[cell(f) for f in cells]))
    placed = {f["key"] for s in out for f in s.fields}
    for key, name, step in steps:
        on = dict.fromkeys(c["field"] for s in step["layout"] for row in s["rows"] for c in row)
        if mine := [f for f in on if f in values and f not in placed]:
            out.append(Section(key=f"step.{key}", title=name, fields=[cell(f) for f in mine]))
            placed.update(mine)
    if rest := [f for f in values if f not in placed]:
        out.append(Section(key="_other", title="Other details", fields=[cell(f) for f in rest]))
    return out


def step_forms(
    workflow: Mapping[str, Any],
    flow_def: Mapping[str, Any],
    forms: Mapping[str, Any],
    levels: Mapping[str, int],
    newly: Collection[str],
    done: Container[str],
) -> list[tuple[str, str, dict[str, Any]]]:
    """(task id, name, form as the user sees it) of each of the flow's steps, the submitted ones
    (`done`) first: a field on two forms belongs to the step that filled it, not a skipped one.
    An approval step with a form of its own (issue 505) comes after the step it approves."""
    steps = [*tasks._flow_tasks(flow_def), *(b["step"] for b in flow_def.get("broadcasts") or [])]
    named = [
        (key, name)
        for t in steps
        for key, name in ((t["id"], t["name"]), *approver_forms(workflow, t).items())
    ]
    return [
        (key, name, tasks.visible_form(forms[key], levels, newly))
        for key, name in sorted(named, key=lambda x: x[0] not in done)
        if key in forms
    ]


def approver_forms(workflow: Mapping[str, Any], task: Mapping[str, Any]) -> dict[str, str]:
    """Each approval step of the task that has a form (issue 505), with its name."""
    chain = (task.get("approval") or {}).get("chain") or []
    return {
        aid: policy.step_name(workflow, task["name"], link)
        for aid, link in zip(approvals.step_ids(task), chain, strict=True)
        if link.get("form")
    }


def _assigned_from(flow_def: Mapping[str, Any], t: tasks.TaskItem) -> str | None:
    """The `user` field the open task is assigned from; form keys are `zm:<task id>`."""
    return reassign.assigned_from(flow_def, (t.form_key or "").removeprefix("zm:"))


def _assignee_shown(
    workflow: Mapping[str, Any],
    flow_def: Mapping[str, Any],
    t: tasks.TaskItem,
    hidden: Collection[str],
    viewer: UUID,
) -> str | None:
    """Who holds the open task, unless a field the viewer can't see decides who gets it and it is
    someone else."""
    if t.assignee == str(viewer):
        return t.assignee
    return None if holders.decided_by(workflow, flow_def, _step_key(t), hidden) else t.assignee


def _step_key(t: tasks.TaskItem) -> str:
    """A listed task's definition key: its form key is `zm:<task id>` (the compiler's)."""
    return (t.form_key or "").removeprefix("zm:")


SHARED_CODE = 5
"""Of the cases that share a business code, how many a link looks at."""


async def _looked_after(
    ctx: ClientContext,
    code: str,
    case: holders.Viewed,
    me: tasks.Person,
    had: Mapping[str, set[str]],
) -> set[str]:
    """Those of the case's steps, open or done, whose holders the activity names to `me` though a
    field hidden from them decides: they may reassign it from whoever has it, and from each who
    `had` it (by step)."""
    # not one this release no longer has: nobody may reassign that
    keys = {k for k in had if holders.named_by(case.workflow, case.flow, k) is not None}
    if not any(holders.is_secret(case.workflow, case.flow, k, case.hidden) for k in keys):
        return set()
    steps = [s for s in await holders.open_steps(ctx, [code]) if s.key in keys]
    steps += [holders.OpenStep(code, k, who) for k in keys for who in had[k] or {None}]
    known = await holders.supervised(ctx, me, {code: case}, steps)
    return {s.key for s in known} - {s.key for s in steps if s not in known}


def hand_over_event(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    m: Any,
    hidden: Collection[str],
    known: Collection[str] = (),
) -> Event:
    """A step changing hands. Who held it, holds it or may take it is the value of the field that
    decides it: only for a user who may see that field, or looks after the step (`known`)."""
    # a step this release no longer has goes by the field the row names, if it names one
    gone = holders.named_by(workflow, flow, m.task_def_key) is None
    secret = (
        bool(hidden)
        and m.task_def_key not in known
        and (
            m.field in hidden
            or (
                not (gone and m.field) and holders.is_secret(workflow, flow, m.task_def_key, hidden)
            )
        )
    )
    own = secret and m.own  # taken or released by whoever the field names
    return Event(
        "reassigned",
        m.at,
        stage=(tasks.stage_of(workflow, m.task_def_key) or {}).get("key"),
        task=m.task_def_key,
        task_name=task_name(workflow, m.task_def_key),
        by=None if own else m.by_user,
        by_name="Owner" if m.by_kind == "owner" else None if own else m.by_name,
        reason=m.reason,
        action="later_steps" if m.later and m.field not in hidden else None,
        from_name=None if secret else m.from_name,
        # #423: offered to a team: the team, in words
        to_name=None
        if secret
        else m.to_name
        or m.to_people
        or (m.to_group and escalate.group_label(workflow, m.to_group)),
    )


async def get_case(
    ctx: ClientContext, user_id: UUID, code: str, named_by: str | None = None
) -> CaseDetail:
    """One case: values by start-form section, then by step, stages with times, the open tasks the
    user can see, its decisions and its activity. Another client's code doesn't exist here: 404,
    like an unknown one.
    The sections follow the start form of the newer of the active release and the case's own
    (S2-25): today's labels and fields, with the values the case recorded on its own release.
    A case outside the user's scope (#56) is 404 too. `code` may be its business code (issue 482):
    the answer's `code` is always its case code; of several with it, the one the user may see.
    `named_by`: the field that code was the value of;
    someone it is hidden from gets a 404, so codes can't be guessed."""
    # repair imports this module; the other way round is a call-time import
    from zm_api import (
        archives,
        case_controls,
        case_priority,
        corrections,
        endings,
        go_on,
        missing_details,
        repair,
        uniques,
    )

    mine = await tasks.list_tasks(ctx, user_id, "mine", case=code, archived=True)
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        other = [] if case is not None or named_by else await business_codes.find(conn, code)
        newest = await releases.active_release(conn) if other else None
    if case is None and newest is not None:
        theirs = []
        for c in other[:SHARED_CODE]:
            with suppress(NotFound):  # not one of theirs, so it never hides one that is
                field = code_field(newest.workflow, c.flow)
                theirs.append(await get_case(ctx, user_id, c.code, field))
        if len(theirs) == 1 and len(other) <= SHARED_CODE:
            return theirs[0]
        if theirs:
            names = ", ".join(d.row.code for d in theirs)
            raise NotFound(f"More than one case has that code: {names}")
    if case is None:
        raise NotFound("No such case")
    if not (await viewer(ctx, user_id, me.levels, mine, [case])).admits(case.code):
        raise NotFound("No such case")
    if case.archived_at is not None:  # they make it theirs, and aren't to be done
        mine = []
    async with ctx.db.connect() as conn:
        release = (
            await conn.execute(
                text("select workflow, forms, ui, active from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).one()
        newer = (
            await conn.execute(
                text("select workflow, forms, ui from app.releases where active and version > :v"),
                {"v": case.release_version},
            )
        ).one_or_none()
        imported = (await stage_imports(conn, [case.id])).get(case.id)
        # the active release's rules too, from the rows already read: the case's own release when
        # it is the active one, `newer` when one is, else (a rollback) the one fetch
        active: Any
        if release.active:
            active = release
        elif newer is not None:
            active = newer
        else:
            active = await releases.active_release(conn)
        newly = tasks.hidden_fields(active.workflow, me.levels) if active is not None else set()
        start = release.forms.get(f"start:{case.flow}")
        paged = [] if active is None else page_fields(active.ui, active.workflow, case.flow)
        may_see, unseen = row_fields(start, release.workflow, me.levels, paged, newly)
        defs = release.workflow.get("fields", {})  # the case's release recorded the values
        blind = unseen_fields(start, release.workflow, me.levels, newly)
        if named_by in blind:
            raise NotFound("No such case")
        every = may_see | (defs.keys() - blind)
        values = (await _latest_values(conn, [case.id], every)).get(case.id, {})
        names = await tasks.names_of(conn, tasks.person_ids(defs, values))
        decisions = (
            await conn.execute(
                text(
                    "select s.task_def_key, s.submitted_by, u.name, s.outcome, s.comment, s.reason,"
                    " s.form_key, s.created_at, s.updated_at, s.release_version"
                    " from app.submissions s left join app.users u on u.id = s.submitted_by"
                    " where s.case_id = :c and s.status = 'committed' order by s.created_at, s.id"
                ),
                {"c": case.id},
            )
        ).all()
        # what a decision did is its own release's word: the case may have moved to another since
        decided_on = await tasks._workflows(conn, {d.release_version for d in decisions})
        moves = (
            await conn.execute(
                text(
                    "select r.task_def_key, r.field, r.at, r.by_user, r.reason, b.name as by_name,"
                    " f.name as from_name, t.name as to_name, r.to_group, r.by_kind,"
                    " r.from_user, r.to_user,"
                    # issue 712: several people, whoever takes it first
                    " (select string_agg(p.name, ' or ' order by p.name) from app.users p"
                    " where p.id::text = any(string_to_array(r.to_group, ','))) as to_people,"
                    " (r.by_user = r.from_user or r.by_user = r.to_user) as own,"
                    # issue 499: the person field changed with it, in the same transaction
                    " exists (select 1 from app.case_values v where v.case_id = r.case_id"
                    " and v.field = r.field and v.at = r.at) as later"
                    " from app.task_reassignments r"
                    " left join app.users b on b.id = r.by_user"
                    " left join app.users f on f.id = r.from_user"
                    " left join app.users t on t.id = r.to_user"
                    " where r.case_id = :c order by r.at, r.id"
                ),
                {"c": case.id},
            )
        ).all()
        asked = await delegation.questions(conn, case.id)
        creator = (
            await conn.execute(
                text(
                    "select c.created_by, u.name from app.cases c"
                    " left join app.users u on u.id = c.created_by where c.id = :c"
                ),
                {"c": case.id},
            )
        ).one()
        still = (await pauses.of_cases(conn, [case.id])).get(case.id, [])
        longer = await _more_time(conn, case.id)
        went = await go_on.events(conn, case.id)
        targets = await Targets.read(conn, active.workflow if active is not None else {})
        latest = await uniques._current(conn, case.id)
        rated = {case.release_version: release.workflow}
        level = (await case_priority.levels(conn, [case], rated)).get(case.id)
        raised = await case_priority.history(conn, case, release.workflow)
        put_away = None
        if case.archived_at is not None:
            put_away = (await archives.records(conn, [code])).get(code)
        was_held = put_away is None or await hooks._held(conn, case.id)
        ids = await instances(conn, case)
        started_from, linked = await case_links(conn, case.id)
        auto, auto_from, auto_linked = await auto_links(conn, case.id, release.workflow)
        started_from, linked = started_from or auto_from, [*linked, *auto_linked]
        admin = (
            await conn.execute(
                text("select is_client_admin from app.users where id = :u"), {"u": user_id}
            )
        ).scalar_one_or_none()
        fixes = (
            await conn.execute(
                text(
                    "select r.field, r.old, r.new, r.reason, r.by_user, r.by_kind, r.at,"
                    " b.name as by_name from app.value_corrections r"
                    " left join app.users b on b.id = r.by_user"
                    " where r.case_id = :c order by r.at, r.id"
                ),
                {"c": case.id},
            )
        ).all()
        not_given = (  # issue 844: a given one is a submission
            await conn.execute(
                text(
                    "select a.step, a.release_version, x ->> 'status' as status,"
                    " x ->> 'text' as said, u.id, u.name,"
                    " (x ->> 'at')::timestamptz as at from app.missing_approvals a"
                    " cross join jsonb_array_elements(a.log) x"
                    " join app.users u on u.id::text = x ->> 'by'"
                    " where a.case_id = :c and x ->> 'status' in ('refused', 'waived')"
                ),
                {"c": case.id},
            )
        ).all()
        # a step is named as the release that asked for it names it
        asked_on = await tasks._workflows(conn, {r.release_version for r in not_given})
        controls = (
            await conn.execute(
                text(
                    "select r.action, r.reason, r.by_user, r.by_kind, r.at, b.name as by_name"
                    " from app.case_controls r left join app.users b on b.id = r.by_user"
                    " where r.case_id = :c order by r.at, r.id"
                ),
                {"c": case.id},
            )
        ).all()
        escalations = (
            await conn.execute(
                text(
                    "select e.stage, e.task_def_key, e.target_label, e.reason, e.by_user, e.at,"
                    " b.name as by_name from app.case_escalations e"
                    " left join app.users b on b.id = e.by_user"
                    " where e.case_id = :c order by e.at, e.id"
                ),
                {"c": case.id},
            )
        ).all()
        automatic = (  # issue 463: what the SLA's timers and the worker escalated, from the outbox
            await conn.execute(
                text(
                    "select e.kind, e.task_key, e.at, e.payload ->> 'group' as to_group,"
                    " e.payload ->> 'deadline' as deadline, e.payload -> 'to' as told,"
                    " e.payload ->> 'action' as action, u.name as to_name, u.id as to_user,"
                    # issue 506: by hand, a step handed to its target
                    " e.actor, b.name as by_name, e.payload ->> 'reason' as reason,"
                    " e.payload ->> 'label' as label"
                    " from app.events e left join app.users u on u.id::text = e.payload ->> 'user'"
                    " left join app.users b on b.id = e.actor"
                    " where e.case_id = :c and e.task_key is not null and (e.kind = 'escalated'"
                    " or (e.kind = 'deadline_action' and e.payload ->> 'do' = 'notify'))"
                    " order by e.at, e.id"
                ),
                {"c": case.id},
            )
        ).all()
        details = (  # #424: missing details filled in or waived
            await conn.execute(
                text(
                    "select d.status, d.fields, d.step, d.reason, d.done_by, d.done_at,"
                    " b.name as by_name from app.missing_details d"
                    " left join app.users b on b.id = d.done_by"
                    " where d.case_id = :c and d.status <> 'open' order by d.done_at, d.id"
                ),
                {"c": case.id},
            )
        ).all()
        broadcasts = (
            await conn.execute(
                text(
                    "select r.label, r.stage, r.by_user, r.by_kind, r.at, b.name as by_name"
                    " from app.case_broadcasts r left join app.users b on b.id = r.by_user"
                    " where r.case_id = :c order by r.at, r.id"
                ),
                {"c": case.id},
            )
        ).all()
        given = await department_statuses(conn, {case.id: release.workflow})
        repairs = (
            await conn.execute(
                text(
                    "select r.action, r.stage, r.step, r.reason, r.by_user, r.cancelled, r.at,"
                    " r.by_kind, b.name as by_name from app.case_repairs r"
                    " left join app.users b on b.id = r.by_user"
                    " where r.case_id = :c order by r.at, r.id"
                ),
                {"c": case.id},
            )
        ).all()
        settled = (
            await conn.execute(
                text(
                    "select to_version, finished_at as at, started_by,"
                    " rechecks -> cast(:k as text) as settled, (select rc.started_as from"
                    " app.release_changes rc where rc.id = change_id) as change_as,"
                    " change_id is not null as by_change"
                    # a failed move moved some cases: those not moved are marked (`moved` false)
                    " from app.case_migrations where status in ('done', 'failed')"
                    " and rechecks -> cast(:k as text) is not null"
                    " and rechecks -> cast(:k as text) ->> 'moved' is distinct from 'false'"
                    " order by finished_at"
                ),
                {"k": case.code},
            )
        ).all()
        moved = (
            await conn.execute(
                text("select 1 from app.case_migrations where :c = any(case_ids) limit 1"),
                {"c": case.id},
            )
        ).all()
    workflow, forms = release.workflow, release.forms
    hidden = tasks.hidden_fields(workflow, me.levels) | newly  # the active release's rules too
    flow_def = tasks._flow(workflow, case.flow)
    if flow_def is None:
        raise NotFound("No such case")
    marks = [f"{p}{s['key']}{x}" for s in flow_def["stages"] for p, x in STAGE_MARKS]
    stored = next(f for f in workflow["flows"] if f["key"] == case.flow)
    marks = sorted({*marks, *triggers.marks(workflow, stored)})
    variables = _by_instance(
        await ctx.operaton.history_variables(
            [case.process_instance_id], ["case_status", ON_HOLD, *marks, *go_on.flags(stored)]
        )
    ).get(case.process_instance_id, {})
    activities = [a for i in ids for a in await ctx.operaton.history_activities(i)]
    activities = await without_idle_cleanups(ctx, activities, stored["stages"])
    if uses := uses_of(flow_def):
        variables = await with_sub_flow_marks(ctx, variables, activities, workflow, stored)
        activities = await with_inner_activities(ctx, activities, uses)
    breaches = await breach_events(ctx, workflow, flow_def, activities, bool(moved))
    key = f"start:{case.flow}"
    shown = tasks.named(defs, values, names)
    # the active release's start form when it is newer than the case's own (an older one, after
    # a rollback, lacks fields the case has) and still has the flow; else the case's own
    now = newer if newer is not None and key in newer.forms else release
    repaired = repair.repaired_states(repairs)
    # a value on no form shows to client admins, else only where the case page names Other details
    loose = set() if admin else formless(workflow, forms, now.forms.get(key))
    named = active is not None and names_other(active.ui, case.flow, me.levels, me.roles)
    kept_back = set() if named else loose
    untold = hidden | (kept_back - set(paged))  # as `field_history.unseen` has it
    row = CaseRow(
        code=case.code,
        flow=case.flow,
        title=title(workflow, flow_def, shown) or case.code,
        status=_cleaning(case_status(variables), activities),
        stages=targets.on(
            with_pauses(
                stage_states(
                    flow_def["stages"], variables, activities, repaired=repaired, imported=imported
                ),
                still,
            ),
            case.flow,
            still,
            latest,
        ),
        fields={k: v for k, v in shown.items() if k in may_see},
        open_tasks=0,
        my_tasks=0,
        created_at=case.created_at,
        release_version=case.release_version,
        status_key=case.status_key,
        status_label=case.status_label,
        statuses=given[case.id],
        on_hold=_held(variables) and was_held,  # not the pause of its archive
        hidden=unseen,
        priority=level,
        business_code=None
        if active is None
        else business_codes.shown(active.workflow, case.flow, shown),
    )
    if row.status == "open":
        row.stages = with_triggers(row.stages, variables, workflow, stored)
        running = {str(a["calledProcessInstanceId"]) for a in activities
                   if a.get("calledProcessInstanceId") and not a.get("endTime")}  # fmt: skip
        at = sorted({case.process_instance_id, *running})
        row.stages = await with_conditions(ctx, row.stages, at, workflow, stored)

    def controlled(kind: case_controls.Control, rules: Mapping[str, Any] = workflow) -> bool:
        return case_controls.may(
            rules,
            case.flow,
            kind,
            user_id=user_id,
            initiator=creator.created_by,
            memberships=me.levels,
            roles=me.roles,
        )

    close_rules = endings.rules_from(active and active.workflow, workflow, case.flow)
    who = archives.Actor(user_id, bool(admin), me.levels, me.roles)

    def filed(kind: archives.Kind) -> bool:
        return archives.may(close_rules, case.flow, kind, who, creator.created_by, latest)

    ended = row.status not in ("open", "closing")
    paused_too = bool(archives.control(close_rules, case.flow, "archive").get("open"))
    # nothing of an archived case can be done but restore it (issue 555)
    live = put_away is None
    if ended:  # nobody is asked for its missing details any more (issue 718)
        mine = [t for t in mine if t.kind == "step"]
    seen = {t.id: t for t in mine}
    # the others' steps the flow's policy lets them see (issue 501); None: nobody's team
    led = await team.find(ctx, user_id, case=code)
    takes = {s.item.id for s in led.steps if s.takes} if led else set()
    if led is not None:
        others = [s.item for s in led.steps]  # and #424: the missing details asked of their team
        others += await missing_details.items(ctx, led.groups, map(str, led.members), case=code)
        for t in others:
            seen.setdefault(t.id, t)
    if lead := {d for d, n in me.levels.items() if n >= 2}:
        # a step assigned to one person (from a field, #171) has no candidate group, so the team
        # list misses it: its stage's level 2 still sees it here, and may reassign it (#186)
        assigned = tasks.assignee_fields(flow_def)  # none: the team list has every step
        found = (
            await ctx.operaton.all_tasks({"processInstanceBusinessKey": code}) if assigned else []
        )
        for item, _, stage in await tasks._items(ctx, found, None):
            # a list policy decides alone, and `team.find` has read it
            by = takeover.by_of(flow_def, stage, _step_key(item)) if stage else None
            if stage and stage["department"] in lead and not isinstance(by, list):
                seen.setdefault(item.id, item)
    mine_ids = {t.id for t in mine}
    known = await reassign.facts(ctx, user_id, workflow, flow_def, case.id)
    note = escalate.action_of(workflow, case.flow) == "note"
    movable = {
        t.id
        for t in seen.values()
        if t.kind == "step"  # the others are no tasks of the engine
        and reassign.may_reassign(
            workflow, flow_def, _step_key(t), me.levels, me.roles, facts=known
        )
    }
    if (flow_def.get("reassign") or {}).get("holder"):  # issue 712: and the steps they hold
        held = [
            t
            for t in await ctx.operaton.all_tasks({"processInstanceBusinessKey": code})
            if reassign._holder(t) == str(user_id)  # also while a colleague helps with it
            and reassign.holder_gives(workflow, flow_def, t["taskDefinitionKey"])
        ]
        for item, _, _ in await tasks._items(ctx, held, None):
            seen.setdefault(item.id, item)
            movable.add(item.id)
    open_tasks = [
        OpenTask(
            t.id,
            t.name,
            t.stage,
            _assignee_shown(workflow, flow_def, t, hidden, user_id),
            t.id in mine_ids or t.id in takes,
            t.id in movable and _assigned_from(flow_def, t) not in hidden,
            t.item,
            row.status == "open"
            and not row.on_hold
            and bool(flow_def.get("escalate_to"))
            and (note or t.id in mine_ids | takes | movable)
            and (t.form_key or "") != f"zm:{ESCALATION_TASK}"
            and t.kind == "step",
            t.kind,
        )
        for t in seen.values()
    ]
    # issue 463: every open step, as the list tells who holds it; a helper isn't the holder
    viewed = holders.Viewed(case.id, workflow, flow_def, blind)
    steps = await holders.lines(ctx, code, viewed, me)
    had: dict[str, set[str]] = {}
    for key_, *people in [
        *((m.task_def_key, m.from_user, m.to_user) for m in moves),
        *((q.task_def_key, q.owner) for q in asked),
        *((x.task_key, x.asked_by) for x in longer),
        *((e.task_key, e.to_user) for e in automatic),
    ]:
        had.setdefault(key_, set()).update(str(p) for p in people if p)
    told = await _looked_after(ctx, code, viewed, me, had)
    held_by = {s.id: s.holder.user_id for s in steps}
    for t in open_tasks:
        t.assignee = held_by.get(t.id, t.assignee)
    from zm_api import more_time  # it reads this module

    asks = mine_ids | takes | movable
    if live and row.status == "open":
        who_ = more_time.Who(user_id, me.levels, me.roles, bool(admin))
        asks |= await more_time.offered(ctx, case, workflow, who_, steps, row.on_hold)
    steps = [replace(s, more_time=s.due is not None and s.id in asks) for s in steps]
    row.holders = list(dict.fromkeys(s.holder for s in steps))
    row.open_tasks = len(steps)  # as in the list: all of them
    may_correct = corrections.correctable(workflow, case.flow, me.levels, me.roles, bool(admin))
    overwritten: list[tuple[Any, overwrite_reviews.OverwriteOut]] = []
    if live and row.status == "open" and (admin or may_correct):
        overwritten = await overwrite_reviews.shown(
            ctx,
            await overwrite_reviews.still_open(ctx, case.id),
            me.levels,
            None if admin else may_correct,
        )
    row.my_tasks = len(mine_ids)

    return CaseDetail(
        row=row,
        can_repair=live and repair.may_repair(workflow, case.flow, me.levels, me.roles),
        go_on=go_on.offered(
            workflow,
            case,
            [s.key for s in steps],
            {s.key for s in row.stages if s.state == "open"},
            variables,
            {w.gate for w in went},
            me.levels,
            me.roles,
        )
        if live and row.status == "open" and not row.on_hold
        else [],
        started_from=started_from,
        linked=linked,
        started_automatically=auto,
        can_withdraw=live and row.status == "open" and controlled("withdraw"),
        withdraw_reason_required=bool(
            (case_controls.control_of(workflow, case.flow, "withdraw") or {}).get("reason_required")
        ),
        can_close=live and row.status in ("open", "closing") and controlled("close", close_rules),
        can_hold=live and row.status == "open" and controlled("hold"),
        archived=put_away,
        can_archive=live and (ended or (paused_too and row.status == "open")) and filed("archive"),
        can_restore=not live and case.junked_at is None and filed("restore"),
        junked=case.junked_at is not None,
        start_rules=live and row.status == "open" and bool(flow_def.get("start_rules")),
        can_set_priority=live
        and row.status == "open"
        and case_priority.may_set(
            workflow,
            case.flow,
            user_id=user_id,
            initiator=creator.created_by,
            memberships=me.levels,
            roles=me.roles,
        ),
        priority_by_hand=case.priority is not None,
        receivable=hooks.receivable(workflow, case.flow, me.levels, bool(admin))
        if live and row.status == "open"
        else [],
        sections=sections(
            # `newly` also when `now` is the case's own release: a field the active release hides is
            # dropped from the layout, not drawn blank
            tasks.visible_form(now.forms[key], me.levels, newly),
            {k: v for k, v in shown.items() if k not in kept_back},
            now.workflow.get("fields", {}),
            workflow.get("fields", {}),
            release_properties(forms),
            steps=step_forms(
                workflow, flow_def, forms, me.levels, newly, {d.task_def_key for d in decisions}
            ),
            correctable=may_correct if live else (),
            named_only=loose,
        )
        if start
        else [],
        open_tasks=open_tasks,
        open_steps=steps,
        overwrites=[o for _, o in overwritten],
        history=[
            Decision(
                task=d.task_def_key,
                task_name=task_name(workflow, d.task_def_key),
                by=d.submitted_by,
                by_name=d.name,
                outcome=d.outcome,
                comment=d.comment,
                at=d.updated_at,
                outcome_label=approvals.outcome_label(workflow, d.task_def_key, d.outcome),
                reason=d.reason,
                reason_label=approvals.reason_label(workflow, d.task_def_key, d.outcome, d.reason),
            )
            for d in decisions
        ],
        events=events(
            Event("created", case.created_at, by=creator.created_by, by_name=creator.name),
            activities,
            [
                Event(
                    "submitted",
                    d.created_at,  # when the user sent it; Operaton took it right after
                    stage=(tasks.stage_of(workflow, d.task_def_key) or {}).get("key"),
                    task=d.task_def_key,
                    task_name=task_name(workflow, d.task_def_key),
                    by=d.submitted_by,
                    by_name=d.name,
                    connector=d.outcome if d.form_key.startswith("integration:") else None,
                )
                for d in decisions
            ]
            + [
                Event(
                    "rejected",
                    d.created_at,
                    stage=(tasks.stage_of(workflow, d.task_def_key) or {}).get("key"),
                    task=d.task_def_key,
                    task_name=task_name(workflow, d.task_def_key),
                    by=d.submitted_by,
                    by_name=d.name,
                    label=approvals.reason_label(workflow, d.task_def_key, d.outcome, d.reason),
                    reason=d.comment,
                )
                for d in decisions
                if approvals.rejects_case(
                    decided_on.get(d.release_version, workflow), d.task_def_key, d.outcome
                )
            ]
            + breaches
            + raised
            + trigger_rejection(workflow, case.flow, variables, activities)
            + await step_rejection(ctx, workflow, flow_def, variables, activities)
            + more_time_events(longer, workflow, flow_def, blind, told)
            + [
                Event(
                    "went_on",
                    w.at,
                    stage=w.stage,
                    task=w.task_key,
                    task_name=task_name(workflow, w.task_key),
                    by=w.actor,
                    by_name=w.by_name,
                    label=go_on.team_of(workflow, case.flow, w.task_key),
                    reason=w.reason,
                )
                for w in went
            ]
            + [hand_over_event(workflow, flow_def, m, hidden, told) for m in moves]
            + [
                Event(
                    CONTROL_EVENTS[c.action],
                    c.at,
                    by=c.by_user,
                    by_name=c.by_name or ("Owner" if c.by_kind == "owner" else None),
                    reason=c.reason,
                )
                for c in controls
            ]
            + [
                Event(
                    "escalated",
                    e.at,
                    stage=e.stage,
                    task=e.task_def_key,
                    task_name=task_name(workflow, e.task_def_key),
                    by=e.by_user,
                    by_name=e.by_name,
                    reason=e.reason,
                    to_name=e.target_label,
                )
                for e in escalations
            ]
            + [
                Event(
                    "escalated" if e.kind == "escalated" else "deadline_notice",
                    e.at,
                    stage=(tasks.stage_of(workflow, e.task_key) or {}).get("key"),
                    task=e.task_key,
                    task_name=task_name(workflow, e.task_key),
                    by=e.actor,
                    by_name=e.by_name,
                    reason=e.reason,
                    action=e.action,
                    to_name=e.label
                    or holders.escalated_to(
                        workflow,
                        flow_def,
                        e.task_key,
                        e.to_group,
                        e.to_name,
                        () if e.task_key in told else blind,
                    )
                    if e.kind == "escalated"
                    else holders.told_words(workflow, e.told),
                    deadline=e.deadline,
                )
                for e in automatic
            ]
            + [
                Event(
                    "broadcast",
                    b.at,
                    stage=b.stage,
                    by=b.by_user,
                    by_name=b.by_name or ("Owner" if b.by_kind == "owner" else None),
                    label=b.label,
                )
                for b in broadcasts
            ]
            + [
                Event(
                    "repaired",
                    r.at,
                    stage=r.stage,
                    by=r.by_user,
                    by_name=r.by_name or ("Owner" if r.by_kind == "owner" else None),
                    action=r.action,
                    label=task_name(workflow, r.step) if r.step else None,
                    reason=r.reason,
                )
                for r in repairs
            ]
            + settled_events(settled)
            + question_events(asked, workflow, flow_def, blind, told)
            + [
                Event(
                    "details",
                    d.done_at,
                    by=d.done_by,
                    by_name=d.by_name,
                    action="filled" if d.status == "done" else "waived",
                    label=", ".join(defs.get(f, {}).get("label", f) for f in d.fields),
                    reason=d.reason,
                )
                for d in details
            ]
            + [
                Event(
                    "details",
                    r.at,
                    by=r.id,
                    by_name=r.name,
                    action=r.status,
                    label=task_name(asked_on[r.release_version], r.step),
                    reason=r.said or None,
                )
                for r in not_given
            ]
            + [
                # the old and new value only for a user who may see the field
                Event(
                    "corrected",
                    c.at,
                    by=c.by_user,
                    by_name=c.by_name or ("Owner" if c.by_kind == "owner" else None),
                    reason=c.reason,
                    field=c.field,
                    label=tasks.field_labels(workflow, [c.field])[c.field],
                    old=None if c.field in untold else c.old,
                    new=None if c.field in untold else c.new,
                )
                for c in fixes
            ],
            repaired,
        ),
        starting=(
            await starting(ctx, case.process_instance_id, flow_def["stages"])
            if row.status == "open"
            else []
        ),
    )
