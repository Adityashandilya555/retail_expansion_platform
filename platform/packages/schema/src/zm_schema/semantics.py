"""Cross-reference rules of `workflow.json` v1 that JSON Schema can't express (#16).

`semantic_errors` collects every problem (it doesn't stop at the first), each with a path such as
`flows[0].stages[2].tasks[0].outcomes[1].to`, so the agent and the owner console can point at it.
"""

import calendar
import itertools
import math
import re
from collections import Counter
from collections.abc import (
    Callable,
    Collection,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Literal, get_args

from jsonschema import Draft202012Validator

from zm_schema import audience, catalogue, formula, page_names, picks
from zm_schema import rules as rule_tables
from zm_schema.blocks import ASK, FOR_EACH_TYPES, count_var
from zm_schema.conditions import (
    LIST,
    MAX_DEPTH,
    MAX_LEAVES,
    UNREADABLE,
    FieldLeaf,
    asks_for,
    depth_and_leaves,
    fields_of,
    leaves,
    limit_var,
    limits_of,
    op_problem,
    pair_problem,
    reads_today,
    tested,
    value_problem,
)
from zm_schema.connectors import CONNECTORS, NO_TEXT, placeholders
from zm_schema.correct import reached
from zm_schema.errors import Error, join
from zm_schema.forms import limits_from, pattern_problem
from zm_schema.groups import did_var, group_id, place_groups
from zm_schema.models import (
    PRIORITY_VALUES,
    AllOf,
    AnyOf,
    AnyTrigger,
    Approval,
    ApprovalStep,
    AskEmpty,
    BlockRef,
    Breach,
    BriefPerson,
    ByField,
    Calendar,
    Condition,
    DateRule,
    Decision,
    DeptLevel,
    DueField,
    Escalation,
    ExtendPolicy,
    ExtendRung,
    FieldApprover,
    FieldCondition,
    FieldDef,
    FieldPerformer,
    FieldRef,
    Flow,
    ForEachBlock,
    Form,
    InitiatorAtLeastRule,
    InitiatorInRule,
    InitiatorPerformer,
    Integration,
    IntegrationStep,
    Kpi,
    KpiWhere,
    LegacyRule,
    LevelPerformer,
    LimitRef,
    ListSource,
    ManagerApprover,
    NotMetReject,
    NotOf,
    OpensStage,
    OpensStep,
    Option,
    OutcomeRule,
    Page,
    Parallel,
    PeopleFromFieldPerformer,
    PersonDid,
    PersonField,
    PersonRule,
    PickFrom,
    PickRole,
    PriorityRule,
    ReassignPolicy,
    RegionApprover,
    RejectTo,
    RelativeApprover,
    Reminder,
    RoleApprover,
    RolePerformer,
    RuleApprover,
    RuleOutputRule,
    RuleStep,
    Section,
    SeesRegion,
    SeesWhen,
    Sla,
    Stage,
    StageRule,
    StartCase,
    StartCaseStep,
    StepRef,
    Subflow,
    SubflowUse,
    Task,
    TimeoutTo,
    Trigger,
    UniqueRule,
    ValueChecks,
    WaitStep,
    Watch,
    Weekday,
    WorkflowV1,
    after_any,
    after_key,
    after_keys,
    after_places,
    after_reopened,
    after_step,
    after_triggers,
    after_words,
    enough_words,
)
from zm_schema.owned import BLOCK as OWNED_BLOCK
from zm_schema.owned import owned_flows
from zm_schema.subflows import flat_stage_models
from zm_schema.uniques import CODE_TYPES, UNIQUE_TYPES, keeps_codes

EVENT_TYPES = {
    "text",
    "textarea",
    "number",
    "currency",
    "percent",
    "date",
    "select",
    "yes_no",
    "rating",
}
"""Field types an event (issue 244) or a connector (#245) may fill: one plain value each."""

FIELD_KEY = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
NUMBER_TYPES = {"number", "currency", "percent", "computed"}
AMOUNTS = ("sum", "average")
"""The KPI types that read a number field (issue 457)."""
ENDINGS = ("rejected", "closed")
"""The KPI types that count cases ended early (issue 458)."""
"""What a computed field's formula may read as a number (#53)."""
CHOICE_TYPES = {"yes_no", "select", "multi_select", "checklist"}
"""Field types a `must_be` can hold to certain answers (issue 479)."""
# Operaton group ids, widened by our image (S1-02, platform/infra/operaton/default.yml).
GROUP_ID = re.compile(r"^[a-zA-Z0-9_-]+$")
TERMINALS = {"@reject", "@close", "@end"}
ENDS_CASE = ("@reject", "@close")
CASE_RESULTS = ("completed", "rejected", "withdrawn")
"""How a case a waiting start-case step opened can end: what a rule may read of the step."""
EXPRESSION = ("${", "#{")
"""Operaton evaluates a user task's name (and the approval task names built from department
names) as an expression, with no sandbox: authors' text must never contain one (#213)."""


# Exactly the ids `group_id` makes for a valid org: a department key Operaton accepts (1-40 chars)
# and a level from 1. `zm_api.users.mirror` manages only these, never other groups a user holds.
LEVEL_GROUP = re.compile(r"^[a-zA-Z0-9_-]{1,40}__L[1-9][0-9]*$")


# issue 256: `<dept>__L<n>__r_<region>`, a region key being lowercase letters and digits.
REGION_GROUP = re.compile(r"^[a-zA-Z0-9_-]{1,40}__L[1-9][0-9]*__r_[a-z][a-z0-9]{0,29}$")


# `role__<key>`: the key is lowercase, so a role group never matches LEVEL_GROUP (`__L<n>`).
ROLE_GROUP = re.compile(r"^role__[a-z][a-z0-9_]{0,39}$")


@dataclass(frozen=True)
class Place:
    """Where a task sits in its stage's blocks (#215): the sequences from the stage's own down
    to the task's (by path), and the index among them of the innermost one that runs beside
    others (a lane, or a branch of a `mode: all` decision); 0 when none."""

    seqs: tuple[str, ...]
    lane: int = 0

    def reaches(self, other: "Place") -> bool:
        """True when a jump from here may go to a task at `other`: in this task's sequence or
        one around it, without leaving its lane (a token would leave a join waiting)."""
        return other.seqs[-1] in self.seqs[self.lane :]


def comes_after(path: str, place: Place, other: str, there: Place) -> bool:
    """True when the item at `path` only runs once the one at `other` is past: later in the last
    sequence they share. Items of two lanes or branches of one block don't follow each other."""
    shared = [s for s in place.seqs if s in there.seqs]
    if not shared:
        return False

    def at(p: str) -> int:
        return int(p[len(shared[-1]) + 1 :].split("]")[0])

    return at(path) > at(other)


NO_WAY_TO = "doesn't hold its stage: the case can't be sent to it"
"""Issue 507: why no button, route or send-back leads to a side step."""

RESERVED_BLOCK_KEYS = {"start", "done"}
RESERVED_KEY_ENDS = ("_gw", "_skip", "_wait")
ESCALATE_MESSAGE = "zm_escalate"
"""Issue 248: the message the API correlates to a stage's instance to escalate one of its steps by
hand; caught by a non-interrupting event subprocess of each stage of a flow with `escalate_to`."""
ESCALATE_NODE = "zm_escalate"
ESCALATION_TASK = "zm_escalate__task"
"""The escalation's user task (and form) id in every stage process of such a flow."""
BROADCAST_PREFIX = "zm_bc__"
"""Issue 248: the start of a broadcast's event subprocess ids, reserved in step ids."""
HOLDER_EVENTS = ("due_soon", "overdue", "deadline_action")
"""Issue 516: the events a rule may tell the `holders_manager` of: they know the step's holder."""
RESERVED_EVENTS = ("escalate",)
"""Event keys (issue 244) whose message (`zm_<key>`) the escalation uses."""


def broadcast_message(flow_key: str, key: str, stage_key: str) -> str:
    """Issue 248: the message that opens broadcast `key`'s step in one stage of a flow; one name
    per stage, so a broadcast filtered to a stage reaches only that stage's instance."""
    return f"zm_broadcast__{flow_key}__{key}__{stage_key}"


WATCH_PREFIX = "watch__"
"""The start of a watch's BPMN node ids (issue 249), reserved in step ids and block keys."""
CORRECT_WHY = {
    "fields": "has the field '{}'",
    "forms": "is '{}'",
    "departments": "is filled in by department '{}'",
}
"""What a name in a `correct_by` entry's `only` reaches nothing by (issue 476)."""

RESERVED_KEY_PARTS = (
    "__appr_",
    "__split",
    "__join",
    "__lane",
    "__b",
    "__fe_",
    "__ends_",
    WATCH_PREFIX,
)
STEP_GATE_ENDS = ("__after", "__met", "__unmet", "__go_on")
"""Issue 548: the nodes of a step's own trigger: its gate, what the gate asks, its reject."""


def clashes_with_node_ids(key: str, task_ids: Iterable[str]) -> bool:
    """True when a block key could equal a BPMN node id the compiler makes (#215): the start and
    end events, a task's gateway (`<task>_gw`) or skip gateway (`<task>_skip`), a start-case
    step's wait (`<step>_wait`, #223), a connector's refusal (`<step>__refused`, #245), who a
    rule step asks (`<step>__ask`, issue 498) and what fills its field (`<step>__fill`, issue 557),
    the
    `__appr_`, `__split`, `__join`, `__lane`, `__b` and `__fe_` ids of approvals and blocks, a
    route's end of the case (`<task>__ends_<n>`, issue 495), a
    watch's `watch__<key>` (issue 249), a waiting step's gate (`STEP_GATE_ENDS`) and who a rule
    asks for an empty field (`ASK`, issue 492)."""
    return (
        key in RESERVED_BLOCK_KEYS
        or ASK.search(key) is not None
        or key.endswith(RESERVED_KEY_ENDS)
        or any(part in key for part in RESERVED_KEY_PARTS)
        or key.endswith(STEP_GATE_ENDS)
        or any(
            key in (f"{t}_gw", f"{t}_skip", f"{t}_wait", f"{t}__refused", f"{t}__ask", f"{t}__fill")
            for t in task_ids
        )
    )


def stage_items(
    items: Iterable[object], base: str, place: Place
) -> Iterator[tuple[object, str, Place]]:
    """(item, path, place) for every item of a sequence and of the blocks in it, in order."""
    for i, item in enumerate(items):
        ip = join(base, i)
        yield item, ip, place
        if isinstance(item, Parallel):
            for li, lane in enumerate(item.lanes):
                lp = join(ip, "lanes", li)
                inner = Place((*place.seqs, lp), len(place.seqs))
                yield from stage_items(lane, lp, inner)
        elif isinstance(item, Decision):
            seqs = [
                (b.steps, join(ip, "branches", bi, "steps")) for bi, b in enumerate(item.branches)
            ]
            for steps, sp in [*seqs, (item.otherwise, join(ip, "otherwise"))]:
                lane = len(place.seqs) if item.mode == "all" else place.lane
                yield from stage_items(steps, sp, Place((*place.seqs, sp), lane))
        elif isinstance(item, ForEachBlock):  # issue 218: its items run at once, as lanes
            sp = join(ip, "steps")
            yield from stage_items(item.steps, sp, Place((*place.seqs, sp), len(place.seqs)))


def _inner(item: object) -> list[Sequence[Any]]:
    """The sequences inside a block, as the compiler numbers its lanes."""
    if isinstance(item, Parallel):
        return list(item.lanes)
    if isinstance(item, Decision):
        return [*(b.steps for b in item.branches), item.otherwise]
    return [item.steps] if isinstance(item, ForEachBlock) else []


def step_order(
    items: Sequence[Any], step: str, waiter: str
) -> Literal["before", "later", "apart"] | tuple[str, int]:
    """Where `step` is for `waiter`, another step of the same stage (issue 548): over once the case
    gets to `waiter`, only after it, in another branch of a decision that takes one, or beside it:
    the block whose lanes they are in, and the step's lane."""

    def holds(seq: Sequence[Any], key: str) -> bool:
        return any(
            isinstance(x, Task) and x.id == key for x, _, _ in stage_items(seq, "", Place(()))
        )

    at, mine = (next(i for i, x in enumerate(items) if holds([x], k)) for k in (step, waiter))
    if at != mine:
        return "before" if at < mine else "later"
    block = items[at]
    seqs = _inner(block)
    lane, own = (next(i for i, q in enumerate(seqs) if holds(q, k)) for k in (step, waiter))
    if lane == own:
        return step_order(seqs[lane], step, waiter)
    if isinstance(block, Decision) and block.mode == "first":
        return "apart"
    return block.key, lane


def trigger_loop(
    stages: Sequence[Stage | SubflowUse],
    misses: Callable[[str, StepRef], bool] | None = None,
    fails: Callable[[Stage | SubflowUse | Task, Trigger], bool] | None = None,
) -> list[str]:
    """Issue 548: the steps and stages that wait for each other in a circle, a step's place in its
    stage counted; empty when there is none, or no step has a trigger. `misses`: whether a stage
    (by key) can be over without a step: its waiter learns that only when the stage ends, so it
    waits for that end too. An `any` is over once enough of its triggers are: of those that can't
    fail (`fails`), as it is, or else all of them."""
    steps = [(s, t) for s in stages if isinstance(s, Stage) for t, _, _ in stage_tasks(s, "")]
    if not any(t.after for _, t in steps):
        return []
    waits: dict[str, set[str]] = {}
    enough: dict[str, tuple[set[str], int]] = {}
    """By `any`: its triggers that can't fail, and how many of them it can do without."""

    def link(first: str, then: str) -> None:
        waits.setdefault(first, set())
        waits.setdefault(then, set()).add(first)

    def seq(items: Sequence[Any], start: str, end: str) -> None:
        for item in items:
            key = f"step {item.id}" if hasattr(item, "id") else f"block {item.key}"
            link(start, key)
            for inner in _inner(item):
                seq(inner, key, f"{key} end")
            start = f"{key} end"
            link(key, start)
        link(start, end)

    def triggers(entry: Stage | SubflowUse | Task, at: str, own: str | None = None) -> None:
        for n, a in enumerate(entry.after):
            if not isinstance(a, AnyTrigger):
                trigger(a, at, own)
                continue
            group = f"any {at} {n}"
            link(group, at)
            each = {f"{group} {i}": x for i, x in enumerate(a.any)}
            for key, x in each.items():
                link(key, group)
                trigger(x, key, own)
            sure = {key for key, x in each.items() if fails is None or not fails(entry, x)}
            enough[group] = sure, len(sure) - a.at_least

    def trigger(a: Trigger, at: str, own: str | None) -> None:
        k = after_key(a)
        if isinstance(a, StepRef):
            link(f"step {a.step} end", at)
            if k == own or misses is None or not misses(k, a):
                return
        link(f"stage {k} end", at)

    def over(k: str, on: set[str]) -> bool:
        sure, spare = enough.get(k, (set[str](), -1))
        return not on or len(on & sure) <= spare

    for s in stages:
        link(f"stage {s.key}", f"stage {s.key} end")
        triggers(s, f"stage {s.key}")
        if isinstance(s, Stage):
            seq(s.tasks, f"stage {s.key}", f"stage {s.key} end")
    for s, t in steps:
        triggers(t, f"step {t.id}", s.key)
    while ready := {k for k, on in waits.items() if over(k, on)}:
        waits = {k: on - ready for k, on in waits.items() if k not in ready}
    # what only comes after the circle isn't in it
    while late := set(waits) - set().union(*waits.values()):
        waits = {k: on for k, on in waits.items() if k not in late}
    return sorted(
        k for k in waits if not k.endswith(" end") and not k.startswith(("block ", "any "))
    )


PERIOD = re.compile(r"^(-?)P([0-9]{1,4})([YMWD])$")


def calendar_period(s: str) -> tuple[int, int, int, int]:
    """`[-]P<n>Y|P<n>M|P<n>W|P<n>D` (one unit) as (sign, years, months, days); ValueError else.
    Calendar units, unlike the engine's durations (`duration_seconds`): a month is a month."""
    m = PERIOD.fullmatch(s)
    if m is None:
        raise ValueError(f"'{s}' is not a period: use P<n>Y, P<n>M, P<n>W or P<n>D, e.g. P3M")
    n, unit = int(m.group(2)), m.group(3)
    years, months, days = {"Y": (n, 0, 0), "M": (0, n, 0), "W": (0, 0, 7 * n), "D": (0, 0, n)}[unit]
    return (-1 if m.group(1) else 1), years, months, days


def add_period(day: date, period: tuple[int, int, int, int]) -> date:
    """`day` plus a `calendar_period`; a month or year that lacks the day clamps to month end
    (Jan 31 + P1M = Feb 28 or 29)."""
    sign, years, months, days = period
    total = day.year * 12 + (day.month - 1) + sign * (years * 12 + months)
    year, month = divmod(total, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last)) + timedelta(days=sign * days)


LOOKBACK_DAYS = 30
"""The worker skips a date rule's due date this many days old, or older."""


@lru_cache(maxsize=256)
def due_together(offsets: frozenset[str]) -> list[frozenset[str]]:
    """The largest groups of date-rule offsets that, counted from one date, the worker can act on
    in the same days: none due so long after another that it skips that one by then. Months and
    years vary, so days where they are shortest and longest are tried: all month ends (the other
    days count as the 28th) of years beside 2000, a leap year, and 2100, which is none."""
    if len(offsets) == 1:
        return [offsets]
    periods = {o: calendar_period(o) for o in offsets}
    found = set[frozenset[str]]()
    for y, m in itertools.product([*range(2000, 2005), *range(2096, 2105)], range(1, 13)):
        for d in range(28, calendar.monthrange(y, m)[1] + 1):
            due: dict[str, date] = {}
            for o, period in periods.items():
                with suppress(ValueError, OverflowError):  # no such year: never due
                    due[o] = add_period(date(y, m, d), period)
            for first in due.values():
                after = {o: (x - first).days for o, x in due.items()}
                found.add(frozenset(o for o, n in after.items() if 0 <= n < LOOKBACK_DAYS))
    return [g for g in found if not any(g < other for other in found)]


_DURATION = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def many_files(f: FieldDef) -> bool:
    """A document field whose value is a list of files: one with a file count other than 1."""
    d = f.document
    return d is not None and (d.min_files or d.max_files) is not None and d.max_files != 1


def duration_seconds(s: str) -> int:
    """Seconds in an SLA duration (`models.Duration`: weeks to seconds, a fixed length)."""
    m = _DURATION.fullmatch(s)
    if m is None:
        raise ValueError(f"'{s}' is not a duration like P2D or PT4H")
    w, d, h, mi, sec = (int(x or 0) for x in m.groups())
    return ((w * 7 + d) * 24 + h) * 3600 + mi * 60 + sec


def sla_offset(sla: Sla, x: Reminder | Escalation | Breach) -> tuple[bool, int]:
    """When `x` happens (issue 514): (whether that counts from the due date's field, else from
    the step's opening, seconds from there, negative for before)."""
    by = duration_seconds(x.after) if x.after is not None else -duration_seconds(x.before or "")
    if x.from_ == "created" or sla.due is None:
        return False, by
    if isinstance(sla.due, DueField):
        return True, by
    return False, duration_seconds(sla.due) + by


def sla_later(
    sla: Sla, a: Reminder | Escalation | Breach, b: Reminder | Escalation | Breach
) -> bool:
    """Whether `a` surely happens after `b`: not when they count from different starts, nor when it
    depends on which days are off (issue 518)."""
    (dated, at), (other, last) = sla_offset(sla, a), sla_offset(sla, b)
    if dated != other:
        return False
    both = a.from_ == b.from_ == "due"  # whenever that is
    spans = []
    for x in (a, b):
        parts = [
            (duration_seconds(x.after or x.before or "") * (1 if x.after else -1), sla.counts(x))
        ]
        if x.from_ == "due" and not both and isinstance(sla.due, str):
            parts.append((duration_seconds(sla.due), sla.count))
        spans.append([(n, count) for n, count in parts if n])
    if len({count for _, count in spans[0] + spans[1]}) < 2:
        return at > last
    # days off, and holidays, only make working days take longer
    least = sum(-math.inf if n < 0 and count == "working" else n for n, count in spans[0])
    most = sum(math.inf if n > 0 and count == "working" else n for n, count in spans[1])
    return least > most


def _moved(at: int, by: int, count: str, off: Collection[str]) -> int:
    """`at`, in seconds from a Monday 00:00, moved `by` seconds: on `count` days, as `add` and
    `subtract` of `zm_api.workdays` do."""
    if count != "working":
        return at + by
    sign = 1 if by >= 0 else -1
    (day, clock), (days, rest) = divmod(at, 86_400), divmod(abs(by), 86_400)

    def is_off(day: int) -> bool:
        return get_args(Weekday)[day % 7] in off

    weeks = max(days - 1, 0) // (7 - len(off))  # each is alike
    day += sign * weeks * 7
    for _ in range(days - weeks * (7 - len(off))):
        day += sign
        while is_off(day):
            day += sign
    day, clock = divmod(day * 86_400 + clock + sign * rest, 86_400)
    while is_off(day):
        day += sign
    return day * 86_400 + clock


def before_opening(sla: Sla, x: Reminder | Escalation | Breach, off: Collection[str]) -> bool:
    """Whether `x` can fall before the step opens, holidays aside, whichever weekday and hour that
    is. `off`: the weekly days off."""
    if x.before is None or not isinstance(sla.due, str):
        return False
    due, by = duration_seconds(sla.due), duration_seconds(x.before)
    # the hours from which the due date, or `x`, is on another day: between them nothing changes
    hours = {0, -due % 86_400, (by - due) % 86_400}
    return by > 0 and any(
        _moved(_moved(at, due, sla.count, off), -by, sla.counts(x), off) < at
        for at in (day * 86_400 + hour for day in range(7) for hour in hours)
    )


def breaches(step: object) -> list[tuple[str, Breach]]:
    """What ends a task when it is late, and an approval step of it: (where, the breach)."""
    if not isinstance(step, Task):
        return []
    found = [("sla.on_breach", step.sla)]
    if step.approval is not None:
        chain = step.approval.chain
        if any(x.sla is None for x in chain):
            found.append(("approval.sla.on_breach", step.approval.sla))
        found += [(join("approval.chain", i, "sla.on_breach"), x.sla) for i, x in enumerate(chain)]
    return [(at, sla.on_breach) for at, sla in found if sla is not None and sla.on_breach]


def sla_at(wf: WorkflowV1, sla: Sla | None, at: object) -> Sla | None:
    """`sla` as the step of performer or approver `at` runs it (issue 519): at its department's
    top level `next_level` is `top_level_to`."""
    if sla is None or not isinstance(at, LevelPerformer | DeptLevel):
        return sla
    levels = {lv.n for d in wf.org.departments if d.key == at.department for lv in d.levels}
    if at.level + 1 in levels:
        return sla
    escalate = [
        e.model_copy(update={"to": e.top_level_to})
        if e.to == "next_level" and e.top_level_to is not None
        else e
        for e in sla.escalate
    ]
    return sla.model_copy(update={"escalate": escalate})


def _late_back(t: Task, where: str, b: Breach) -> list[str]:
    """The steps a deadline sends the case back to (issue 516)."""
    if b.to is not None:
        return [b.to]
    if t.approval is None or where == "sla.on_breach":
        return []
    if b.do == "send_back":
        back = t.approval.send_back_to or t.id
        return [back] if isinstance(back, str) else back
    on = t.approval.on_reject
    return [on.to] if b.do == "reject" and isinstance(on, RejectTo) else []


def stage_tasks(stage: Stage, base: str) -> Iterator[tuple[Task, str, Place]]:
    """(task, path, place) for every task of a stage, in order, those in blocks included, then
    the steps its watches add (issue 249), then its cleanup steps (issue 247)."""
    root = join(base, "tasks")
    for item, path, place in stage_items(stage.tasks, root, Place((root,))):
        if isinstance(item, Task):
            yield item, path, place
    yield from watch_steps(stage, base)
    yield from cleanup_steps(stage, base)


def cleanup_steps(stage: Stage, base: str) -> Iterator[tuple[Task, str, Place]]:
    """A stage's cleanup steps (issue 247): one sequence of their own, in their own process."""
    root = join(base, "cleanup")
    for i, t in enumerate(stage.cleanup):
        yield t, join(root, i), Place((root,))


def _walk_steps(items: Sequence[Any]) -> Iterator[Task]:
    return (x for x, _, _ in stage_items(items, "", Place(())) if isinstance(x, Task))


def is_cleanup(path: str) -> bool:
    """True for the path of a cleanup step (issue 247)."""
    return ".cleanup[" in path


def watch_steps(stage: Stage, base: str) -> Iterator[tuple[Task, str, Place]]:
    """The steps a stage's watches add (issue 249), each in a sequence of its own: a jump to or
    from one would cross its event subprocess."""
    for wi, w in enumerate(stage.watch):
        if w.then.add_step is not None:
            path = join(base, "watch", wi, "then.add_step")
            yield w.then.add_step, path, Place((path,))


def watch_node(key: str) -> str:
    """The BPMN id of a watch's event subprocess (issue 249)."""
    return f"{WATCH_PREFIX}{key}"


WATCH_SEP = "-"
"""Between a watch's key and the suffix of its start and end ids: a key can't hold it (`Id`), so
watch `a` never makes the id of watch `a_start` (a BPMN id may hold it: an NCName)."""


def watch_start(key: str) -> str:
    """The BPMN id of a watch's conditional start event (issue 249)."""
    return f"{watch_node(key)}{WATCH_SEP}start"


def watch_end(key: str) -> str:
    """The BPMN id of a watch's end event (issue 249)."""
    return f"{watch_node(key)}{WATCH_SEP}end"


def watch_of_start(activity_id: str) -> str | None:
    """The watch key of a start event's id (`watch_start`), or None for another node."""
    key = activity_id.removeprefix(WATCH_PREFIX)
    if key == activity_id or not key.endswith(f"{WATCH_SEP}start"):
        return None
    return key.removesuffix(f"{WATCH_SEP}start")


def watch_flag(key: str) -> str:
    """The variable a once-per-case watch sets when it fires (issue 249)."""
    return f"zm_watch_{key}_fired"


def fill_graph(
    stages: Sequence[Stage | SubflowUse], order: Mapping[str, set[str]]
) -> dict[str, set[str]]:
    """The stages each one's fill analysis may count as finished before it: `order` (each
    stage's `after`, a milestone as its stage) with a milestone's stage (#409) replaced by what
    that stage itself counts: the rest of it may still be open.
    What its step filled by then is counted apart (`stage_before`, issue 483).
    A stage of an `any` (issue 547) may have finished, or not: what it fills may be there.
    Without milestones: `order` itself."""
    steps = {}
    for s in stages:
        if isinstance(s, Stage):
            each = after_triggers(s.after)
            whole = {after_key(a) for a in each if not isinstance(a, StepRef)}
            steps[s.key] = {after_key(a) for a in each} & set(order) - whole
    graph = {k: set(v) - steps.get(k, set()) for k, v in order.items()}
    changed = any(steps.values())
    while changed:  # a fixed point: a milestone's stage may wait on a milestone too
        changed = False
        for k, via in steps.items():
            for m in via:
                if m != k and not graph[m] <= graph[k]:
                    graph[k] |= graph[m]
                    changed = True
    return graph


def waited_with(entry: Stage | Task, n: int) -> list[Trigger]:
    """What is always waited for with entry `n` of an `after`, and the rest of its `any`."""
    group = entry.after[n]
    beside = [x for x in entry.after if not isinstance(x, AnyTrigger)]
    return beside + (list(group.any) if isinstance(group, AnyTrigger) else [])


def sure_steps(stage: Stage | Task, *, run_if: bool = False) -> list[StepRef]:
    """The steps that have surely gone on when the stage starts (issue 483): not one it only waits
    to be over, nor any if it may start without them. `run_if`: as its rule decides, which a stage
    that someone starts by hand doesn't ask."""
    if stage.if_not_met == "start" or (stage.if_not_met == "wait" and not run_if):
        return []
    return [a for a in stage.after if isinstance(a, StepRef) and a.needs != "ended"]


def sure_stages(step: Task) -> list[str]:
    """The whole stages that are surely over when a waiting step opens (issue 548)."""
    if step.if_not_met in ("start", "wait"):
        return []
    return [after_key(a) for a in step.after if not isinstance(a, StepRef | AnyTrigger)]


def skips_unruled(stage: Stage) -> bool:
    """Whether a `run_if` that doesn't hold skips the stage: its `if_not_met` may say to wait or to
    reject the case instead (issue 483)."""
    how = stage.if_not_met
    return not stage.after or not (how == "wait" or isinstance(how, NotMetReject))


def ancestors(graph: dict[str, set[str]], key: str) -> set[str]:
    """Every stage that must finish before `key` (transitively through `after`)."""
    seen: set[str] = set()
    todo = list(graph.get(key, set()))
    while todo:
        a = todo.pop()
        if a not in seen:
            seen.add(a)
            todo.extend(graph.get(a, set()))
    return seen


def _known_in_flow(doc: WorkflowV1, flow: Flow, fills: Collection[str]) -> dict[str, list[str]]:
    """What a page's blocks may name of `flow`, by kind (`page_names.IN_FLOW`), as the shell gets
    it (zm_api.ui). `fills`: every field a case of it can get. An unknown start
    form is reported on the flow, so its kinds are left out."""
    stages = flat_stage_models(doc, flow)
    known = {"stage": [s.key for s in stages], "status": [s.key for s in flow.statuses]}
    start = doc.forms.get(flow.start.form)
    if start is None:
        return known
    steps = [doc.forms.get(k) for s in stages for t, _, _ in stage_tasks(s, "") for k in t.forms]

    def placed(form: Form | None, *types: str) -> list[str]:
        cells = [c.field for s in (form.sections if form else []) for r in s.rows for c in r]
        return [f for f in cells if not types or (f in doc.fields and doc.fields[f].type in types)]

    return {
        **known,
        "field": [f for f in doc.fields if f in fills],
        "start_field": placed(start),
        "start_date": placed(start, "date"),
        "start_section": [s.key for s in start.sections],
        "document": [f for form in (start, *steps) for f in placed(form, "document")],
    }


def _unknown_names(
    ref: BlockRef,
    page: Page,
    in_doc: Mapping[str, Iterable[str]],
    in_flow: Mapping[str, Mapping[str, Iterable[str]]],
) -> Iterator[tuple[str, str]]:
    """(path under `props`, message) for each name in a block's props that names nothing (issue
    469): the shell would draw an empty column, tile or tab without telling why. Of a `flow` that
    names none only that is said, not what it lacks: the shell would show the first flow's cases
    instead (a removed flow's blocks must not quietly do that)."""
    flow = page_names.flow_of(ref.block, ref.props, page.flow, next(iter(in_flow), None))
    for n in page_names.names_in(ref.block, ref.props):
        if n.name in n.others:
            continue
        if n.holds in page_names.IN_DOC:
            known, what = in_doc[n.holds], page_names.IN_DOC[n.holds]
        elif flow in in_flow and n.holds in in_flow[flow]:
            known = in_flow[flow][n.holds]
            what = f"{page_names.IN_FLOW[n.holds]} flow '{flow}'"
        else:  # its flow or its flow's start form is unknown: reported there
            continue
        if n.name not in known:
            hint = page_names.did_you_mean(n.name, [*known, *n.others])
            yield join(*n.at), f"'{n.name}' is not {what}{hint}"


def _trend_kpi(ref: BlockRef, kpis: Mapping[str, Kpi]) -> Iterator[tuple[str, str]]:
    """A trend charts a monthly count (S3-40): adding up a series of snapshots (`open`,
    `overdue`) or medians (`duration`, `stage_duration`) means nothing, and a KPI without
    `per: month` has no monthly points."""
    charts = ref.block in ("trend_chart", "case_chart")
    key = ref.props.get("measure", {}).get("kpi") if charts else None
    if key in kpis and (kpis[key].type != "count" or kpis[key].per != "month"):
        yield "measure.kpi", f"'{key}' is not a count per month: a trend adds it up"


def _case_table_twin_tabs(block: str, props: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """(path under `props`, message) for each case_table tab (S3-36) with the same kind and stage
    as an earlier one: both would be the same `?tab=`, so picking one would pick both."""
    if block != "case_table":
        return
    seen: dict[tuple[str, str | None], int] = {}
    for i, t in enumerate(props.get("tabs", [])):
        twin = seen.setdefault((t.get("kind"), t.get("stage")), i)
        if twin != i:
            what = f"kind '{t.get('kind')}'" + (
                f" and stage '{t['stage']}'" if t.get("stage") else ""
            )
            yield join("tabs", i), f"tab {i} has the same {what} as tab {twin}"


def _not_owned(
    ref: BlockRef, owner: str | None, owns: Mapping[str, Collection[str]]
) -> Iterator[tuple[str, str]]:
    """An owned_cases block lists cases that belong to the page's (issue 728). An unknown flow is
    reported as one. `owns`: each flow's own."""
    listed = ref.props.get("flow") if ref.block == OWNED_BLOCK else None
    if owner in owns and listed in owns and listed not in owns[owner]:
        yield (
            "flow",
            f"a case of '{listed}' doesn't belong to one of '{owner}': set `belongs_to` on"
            f" '{listed}', or remove the block",
        )


def roles_used(wf: WorkflowV1) -> dict[str, list[str]]:
    """Role key -> what uses it: `start of <flow>`, `task <id>`, `approval of <task id>` (issue
    509: a chain step `{role}`) or `field <key>` (who it may pick)."""
    out: dict[str, list[str]] = {}
    stages: list[Stage] = [st for sub in wf.subflows.values() for st in sub.stages]
    for flow in wf.flows:
        for p in flow.start.performers:
            if isinstance(p, RolePerformer):
                out.setdefault(p.role, []).append(f"start of {flow.key}")
        stages += [st for st in flow.stages if isinstance(st, Stage)]
    for stage in stages:
        for t, _, _ in stage_tasks(stage, ""):
            who = getattr(t.performer, "fallback", None) or t.performer
            if isinstance(who, RolePerformer):
                out.setdefault(who.role, []).append(f"task {t.id}")
            named = [s.approver for s in t.approval.chain] if t.approval else []
            for who in [*named, t.approval and t.approval.if_all_barred]:
                if isinstance(who, RoleApprover):
                    uses = out.setdefault(who.role, [])
                    if f"approval of {t.id}" not in uses:
                        uses.append(f"approval of {t.id}")
    for key, f in wf.fields.items():
        for one in picks.entries(f.pick_from):
            if isinstance(one, PickRole) and not f.hidden:
                out.setdefault(one.role, []).append(f"field {key} (who it may pick)")
    return out


UNREADABLE_WHY = "is an EL word or a name the engine sets"


def reserved_names(
    stages: Iterable[str],
    tasks: Iterable[str],
    openers: Iterable[str],
    rules: Mapping[str, Iterable[str]],
    limits: Iterable[str] = (),
) -> dict[str, tuple[str, str] | None]:
    """What a field so named would read instead of its value: EL words and the engine's own
    objects (None), and the variables the compiler sets, each with what it is set for (`stage`,
    `step`, `rule table` or `limit`, and its key). A field that no rule reads may have such a name.
    `openers`: the steps that start a case (#223); `rules`: each rule table's output keys."""
    out: dict[str, tuple[str, str] | None] = {}
    for k in stages:
        out |= dict.fromkeys((f"m_{k}", f"{k}_result"), ("stage", k))  # #216
    for k in tasks:
        out |= dict.fromkeys((f"{k}_outcome", f"{k}_comment", did_var(k)), ("step", k))
    for k in openers:
        sets = (f"{k}_{x}" for x in ("outcome", "comment", "child", "result"))
        out |= dict.fromkeys(sets, ("step", k))
    for k, outputs in rules.items():
        out |= dict.fromkeys((rule_tables.var(k, o) for o in outputs), ("rule table", k))
    out |= {limit_var(k): ("limit", k) for k in limits}  # issue 494
    return out | dict.fromkeys(UNREADABLE)


def engine_names(doc: WorkflowV1) -> dict[str, tuple[str, str] | None]:
    """The `reserved_names` of a document."""
    stages = [s for unit in [*doc.flows, *doc.subflows.values()] for s in unit.stages]
    real = [s for s in stages if isinstance(s, Stage)]  # sub-flow uses have no tasks
    return reserved_names(
        [s.key for s in stages],
        [t.id for s in real for t, _, _ in stage_tasks(s, "")],
        [
            i.id
            for s in real
            for i, _, _ in stage_items(s.tasks, "", Place(()))
            if isinstance(i, StartCaseStep)
        ],
        {k: [o.key for o in table.outputs] for k, table in doc.rules.items()},
        doc.limits,
    )


def empty_errors(doc: WorkflowV1) -> list[Error]:
    """Issue 536: each flow with no stage and each stage with no step. A draft may hold them while
    it is built; nothing that is compiled may, since a case would have nowhere to go."""
    errs = [
        Error(join("flows", i, "stages"), f"flow '{flow.key}' has no stages: add at least one")
        for i, flow in enumerate(doc.flows)
        if not flow.stages
    ]
    holders = [(join("flows", i), flow.stages) for i, flow in enumerate(doc.flows)]
    holders += [(join("subflows", key), list(sub.stages)) for key, sub in doc.subflows.items()]
    return errs + [
        Error(join(at, "stages", i, "tasks"), f"stage '{st.key}' has no steps: add at least one")
        for at, stages in holders
        for i, st in enumerate(stages)
        if isinstance(st, Stage) and not st.tasks
    ]


def filled_before(doc: WorkflowV1) -> dict[str, set[str]]:
    """Each step's path → the fields filled before it (issue 539), as an approver's field must
    be; for a sub-flow's step, before it in every flow that uses the sub-flow."""
    out: dict[str, set[str]] = {}
    semantic_errors(doc, draft=True, known=out)
    return out


def brief_person_errors(
    doc: WorkflowV1, who: BriefPerson, at: str, err: Callable[[str, str], None]
) -> None:
    """A person the brief describes (#528) holds something, and only what the org has."""
    levels = {d.key: {lv.n for lv in d.levels} for d in doc.org.departments}
    regions = {r.key for r in doc.org.regions}
    roles = {r.key for r in doc.org.roles}
    if not who.memberships and not who.roles:
        err(at, f"'{who.name}' holds no department level or role")
    seen: set[str] = set()
    for k, m in enumerate(who.memberships):
        path = join(f"{at}.memberships", k)
        if m.department not in levels:
            err(join(path, "department"), f"no department '{m.department}'")
        elif m.level not in levels[m.department]:
            err(join(path, "level"), f"'{m.department}' has no level {m.level}")
        elif m.department in seen:
            err(join(path, "department"), f"'{m.department}' is listed twice")
        if m.region is not None and m.region not in regions:
            err(join(path, "region"), f"no region '{m.region}'")
        seen.add(m.department)
    for k, r in enumerate(who.roles):
        if r not in roles:
            err(join(f"{at}.roles", k), f"no role '{r}'")


def semantic_errors(
    doc: WorkflowV1,
    *,
    rules: bool = True,
    draft: bool = False,
    known: dict[str, set[str]] | None = None,
) -> list[Error]:
    """`known` collects `filled_before`."""
    errs: list[Error] = [] if draft else empty_errors(doc)
    outside: dict[str, set[str]] = {}  # sub-flow → what every flow using it fills before it
    err = lambda path, msg: errs.append(Error(path, msg))  # noqa: E731
    event_keys = {e.key for e in doc.events}
    event_sets = {e.key: {x.field for x in e.sets} for e in doc.events}

    # #352: the brief's items are upserted by id
    brief_ids: set[str] = set()
    for i, item in enumerate(doc.brief.items):
        if item.id in brief_ids:
            err(join("brief.items", i, "id"), f"duplicate brief item id '{item.id}'")
        brief_ids.add(item.id)
        for j, who in enumerate(item.people):  # #528: whom the cast and preview add
            at = join("brief.items", i, "people", j)
            brief_person_errors(doc, who, at, err)

    def check_validate(ftype: str, v: ValueChecks, path: str) -> None:
        """A field's (or a table column's) checks suit its type (#221); bounds in order; a
        pattern RE2-safe."""
        allowed = {
            "min": NUMBER_TYPES - {"computed"},
            "max": NUMBER_TYPES - {"computed"},
            "min_length": {"text", "textarea"},
            "max_length": {"text", "textarea"},
            "pattern": {"text", "textarea"},
            "message": {"text", "textarea"} | CHOICE_TYPES,
            "min_date": {"date"},
            "max_date": {"date"},
            "must_be": CHOICE_TYPES,
            "min_rows": {"line_items"},
            "columns": {"line_items"},
        }
        for name in sorted(v.model_fields_set):
            if getattr(v, name) is not None and ftype not in allowed[name]:
                err(join(path, name), f"a {ftype} field takes no {name}")
        for lo, hi in (("min", "max"), ("min_length", "max_length")):
            a, b = getattr(v, lo), getattr(v, hi)
            if isinstance(a, int | float) and isinstance(b, int | float) and a > b:
                err(join(path, lo), f"{lo} is more than {hi}")
        if v.pattern is not None and (problem := pattern_problem(v.pattern)):
            err(join(path, "pattern"), problem)
        if v.message is not None and v.pattern is None and getattr(v, "must_be", None) is None:
            err(join(path, "message"), "a message is for a pattern or a must_be")
        columns = getattr(v, "columns", None)
        for name, kind in (("label", "text"), ("amount", "number")):  # issue 479
            if (checks := getattr(columns, name, None)) is not None:
                check_validate(kind, checks, join(path, "columns", name))
                for bound in limits_from(checks):  # issue 480: for a field's own limits only
                    err(join(path, "columns", name, bound), "a column's limit is a plain value")

    def check_must_be(f: FieldDef, must: list[str], path: str) -> None:
        """Issue 479: the accepted answers are ones the field has, and it can't be left blank."""
        if f.type not in CHOICE_TYPES:
            return  # said already
        if f.options_from is not None:
            err(path, "its options come from a list, which can change: use `options`")
            return
        can = {"yes_no": ["yes", "no"], "checklist": ["yes", "no", "na"]}.get(
            f.type, [o.id for o in f.options or []]
        )
        for i, answer in enumerate(must):
            if answer not in can:
                err(join(path, i), f"'{answer}' is not one of its answers: {', '.join(can)}")
        if not f.required and f.required_if is None:
            err(
                path,
                "make the field `required` (or give it a `required_if`): left blank, it would pass",
            )

    asks: list[tuple[str, str, LevelPerformer]] = []
    """Issue 492: where a rule asks, for which field, and whom."""

    def check_text(text: str, path: str) -> None:
        if any(e in text for e in EXPRESSION):
            err(path, "must not contain ${ or #{: the engine would run it as an expression")

    # ── org ──
    levels: dict[str, set[int]] = {}
    for i, d in enumerate(doc.org.departments):
        p = join("org.departments", i)
        check_text(d.name, join(p, "name"))
        for li, lv in enumerate(d.levels):
            check_text(lv.name, join(p, "levels", li, "name"))
        if d.key in levels:
            err(join(p, "key"), f"duplicate department key '{d.key}'")
            continue
        ns = [lv.n for lv in d.levels]
        if sorted(ns) != list(range(1, len(ns) + 1)):
            err(join(p, "levels"), f"levels must be numbered 1..{len(ns)} without gaps, got {ns}")
        bad = [g for g in (group_id(d.key, n) for n in ns) if not GROUP_ID.fullmatch(g)]
        if bad:
            err(join(p, "key"), f"group id '{bad[0]}' is not allowed by Operaton ([a-zA-Z0-9_-]+)")
        levels[d.key] = set(ns)

    # issue 332: `from` names the live release's org (checked at publish, which knows it), `to`
    # the draft's; each department or level moves once, and somewhere else
    moved: dict[str, set[int | None]] = {}
    for i, mv in enumerate(doc.org.moves):
        p = join("org.moves", i)
        src, dst = mv.from_, mv.to
        if (src.level is None) != (dst.level is None):
            err(p, "give a level on both sides of a move, or on neither (every level moves)")
        if dst.department not in levels:
            err(join(p, "to", "department"), f"unknown department '{dst.department}'")
        elif dst.level is not None and dst.level not in levels[dst.department]:
            err(
                join(p, "to", "level"),
                f"department '{dst.department}' has no level {dst.level}",
            )
        if (src.department, src.level) == (dst.department, dst.level):
            err(p, f"nothing moves: '{src.department}' stays where it is")
        taken = moved.setdefault(src.department, set())
        if src.level in taken or None in taken or (src.level is None and taken):
            what = src.department if src.level is None else f"{src.department} L{src.level}"
            err(join(p, "from"), f"{what} already moves: a department or level moves once")
        taken.add(src.level)

    role_keys: set[str] = set()
    for i, r in enumerate(doc.org.roles):
        p = join("org.roles", i)
        check_text(r.name, join(p, "name"))
        if r.key in role_keys:
            err(join(p, "key"), f"duplicate role key '{r.key}'")
        role_keys.add(r.key)
        if r.department is not None and r.department not in levels:
            err(join(p, "department"), f"unknown department '{r.department}'")
        if r.read_only and r.may:
            err(join(p, "may"), "a read-only role may do nothing")
        if len(set(r.may)) != len(r.may):
            err(join(p, "may"), "a capability is listed twice")
    read_only_roles = {r.key for r in doc.org.roles if r.read_only}

    region_keys: list[str] = []  # issue 256: opt-in region groups
    for i, rg in enumerate(doc.org.regions):
        p = join("org.regions", i)
        check_text(rg.name, join(p, "name"))
        if rg.key in region_keys:
            err(join(p, "key"), f"duplicate region key '{rg.key}'")
        region_keys.append(rg.key)

    def check_dept_level(dl: DeptLevel | LevelPerformer | PickFrom, path: str) -> None:
        if dl.department not in levels:
            err(join(path, "department"), f"unknown department '{dl.department}'")
        elif dl.level not in levels[dl.department]:
            err(join(path, "level"), f"department '{dl.department}' has no level {dl.level}")

    def check_relative(a: RelativeApprover, path: str, flow: Flow) -> None:
        """#217: the initiator's level is read in the flow's one starting department."""
        found = {p.department for p in flow.start.performers if isinstance(p, LevelPerformer)}
        if len(found) != 1:
            err(
                path,
                "a relative approver needs the flow's starters in one department's levels",
            )
            return
        d = found.pop()
        n = len(levels.get(d, ()))
        if a.up >= n:
            err(
                join(path, "up"),
                f"department '{d}' has {n} levels: none is {a.up} above a starter",
            )

    def check_approver(a: object, path: str, unit: object) -> None:
        if isinstance(a, DeptLevel):
            check_dept_level(a, path)
        elif isinstance(a, FieldApprover):
            f = doc.fields.get(a.from_field)
            if f is None or f.type != "user":
                err(join(path, "from_field"), f"'{a.from_field}' is not a user-type field")
            elif rules and a.from_field in unreadable:  # the assignee is `${<from_field>}`
                msg = f"'{a.from_field}' {UNREADABLE_WHY}: rename the field to assign from it"
                err(join(path, "from_field"), msg)
        elif isinstance(a, RelativeApprover) and isinstance(unit, Flow):
            check_relative(a, path, unit)
        elif isinstance(a, RoleApprover):  # issue 509
            if a.role not in role_keys:
                err(join(path, "role"), f"role '{a.role}' is not in org.roles")
            elif a.role in read_only_roles:  # issue 510
                msg = f"role '{a.role}' is read-only: its holders only look"
                err(join(path, "role"), msg)
        elif isinstance(a, ManagerApprover):  # issue 256
            if a.manager_of != "initiator":
                f = doc.fields.get(a.manager_of)
                if f is None or f.type != "user" or f.multiple:
                    msg = f"'{a.manager_of}' is not \"initiator\" or a one-person user field"
                    err(join(path, "manager_of"), msg)
            if a.fallback is not None:
                check_dept_level(a.fallback, join(path, "fallback"))
        elif isinstance(a, RegionApprover):  # issue 256
            check_dept_level(a, path)
            for problem in region_field_problems(a.region_from):
                err(join(path, "region_from"), problem)
        elif isinstance(a, RuleApprover):
            table = doc.rules.get(a.rule)
            out = next((o for o in table.outputs if o.key == a.output), None) if table else None
            if table is None:
                err(join(path, "rule"), f"unknown rule table '{a.rule}'")
            elif table.into is not None:
                msg = f"'{a.rule}' gives a list, not one approver: make an approval for each"
                err(join(path, "rule"), f"{msg}, its `when` the field '{table.into}' contains it")
            elif out is None or out.type != "group":
                err(join(path, "output"), f"'{a.output}' is not a group output of '{a.rule}'")
            elif rule_tables.default_row(table) is None and table.ask is None:
                # the engine's candidate groups can't be empty: no match, a skipped step or a
                # migrated case falls back to the default row's group, or to who is asked
                msg = (
                    f"'{a.rule}' picks an approver: give it a default row, every cell 'any',"
                    " or who to ask (`ask`)"
                )
                err(join(path, "rule"), msg)

    def region_field_problems(key: str, *, routes: bool = True) -> list[str]:
        """Issue 256: a `region_from` field is a `select` whose option ids are the region keys;
        one that `routes` is read by the engine, so its name must be readable there."""
        if not region_keys:
            return ["Set regions first: org.regions is empty (set_regions)"]
        f = doc.fields.get(key)
        if f is None or f.type != "select" or f.multiple or f.options_from is not None:
            return [f"'{key}' is not a select field with its own options"]
        if routes and rules and key in unreadable:
            return [f"'{key}' {UNREADABLE_WHY}: rename the field to route by it"]
        ids = [o.id for o in f.options or []]
        missing = [k for k in region_keys if k not in ids]
        extra = [o for o in ids if o not in region_keys]
        out = []
        if missing:
            out.append(f"'{key}' lacks the region option(s) {', '.join(missing)}")
        if extra:
            out.append(f"'{key}' has option(s) {', '.join(extra)} that are not regions")
        return out

    def check_pick(rule: object, path: str) -> None:
        """Issue 508: each entry names a level, a role or a region field that exists."""
        for i, one in enumerate(picks.entries(rule)):
            at = join(path, i) if isinstance(rule, list) else path
            if isinstance(one, PickFrom):
                check_dept_level(one, at)
            elif isinstance(one, PickRole) and one.role not in role_keys:
                err(join(at, "role"), f"role '{one.role}' is not in org.roles")
            if key := getattr(one, "region_from", None):
                for problem in region_field_problems(key, routes=False):
                    err(join(at, "region_from"), problem)

    def check_mode(step: ApprovalStep, path: str) -> None:
        """Issue 218: `of` and `k` fit the step's mode, and several people can be asked."""
        if step.mode == "one":
            for name in ("of", "k"):
                if getattr(step, name) is not None:
                    err(join(path, name), f"'{name}' is only for mode all or at_least")
            return
        if step.of is None:
            err(join(path, "of"), f"mode {step.mode} needs 'of': how many people decide")
        if step.mode == "all" and step.k is not None:
            err(join(path, "k"), "mode all takes no 'k': each of 'of' people must approve")
        if step.mode == "at_least":
            if step.k is None:
                err(join(path, "k"), "mode at_least needs 'k': how many approvals are enough")
            elif step.of is not None and step.k > step.of:
                err(join(path, "k"), f"k ({step.k}) is more than of ({step.of})")
        if isinstance(step.approver, FieldApprover):
            err(join(path, "mode"), "a field names one person: only mode one fits it")
        if isinstance(step.approver, ManagerApprover):  # issue 256
            err(join(path, "mode"), "a manager is one person: only mode one fits it")
        if step.form is not None:  # issue 505
            err(
                join(path, "form"),
                "several people decide this step, each writing over the others' answers: ask"
                " on a step of its own",
            )

    def check_approval_form(t: Task, step: ApprovalStep, path: str) -> set[str]:
        """Issue 505: what an approver names their step and fills in; the fields it holds."""
        if step.name is not None:
            check_text(step.name, join(path, "name"))
        held = check_form(step.form, join(path, "form"))
        for key in sorted(held & form_fields.get(t.form or "", set())):
            if (f := doc.fields.get(key)) is not None and f.type != "info":
                err(
                    join(path, "form"),
                    f"'{key}' is filled in by '{t.id}', the step this approves, and the approver"
                    " would write over it: give the approver a field of their own",
                )
        return held

    def fills_of(t: Task) -> set[str]:
        """The fields the forms of a step and its approvers hold."""
        return {f for k in t.forms for f in form_fields.get(k, ())}

    def check_for_each(b: ForEachBlock, path: str, before: set[str]) -> None:
        """Issue 218: a list field filled before the block; inside, nothing the engine would share
        between the items at once (a case opened, an N-of-M count, a chain's rounds, the case's
        approved status) or that ends the stage."""
        at = join(path, "for_each")
        f = doc.fields.get(b.for_each)
        if f is None or f.type not in FOR_EACH_TYPES:
            err(at, f"'{b.for_each}' is not a multi_select, checklist or line_items field")
        elif b.for_each not in before:
            err(at, f"field '{b.for_each}' is not filled by an earlier step")
        if count_var(b.for_each) in doc.fields:
            err(at, f"'{count_var(b.for_each)}' is a field: the block counts its items under it")
        for inner, ip, _ in stage_items(b.steps, join(path, "steps"), Place(())):
            for where, late in breaches(inner):  # issue 516
                if late.do == "end_stage":
                    err(
                        join(ip, where, "do"),
                        "inside a for-each a deadline can't end the stage: its other items go on",
                    )
            if isinstance(inner, ForEachBlock):
                err(ip, "a for-each can't hold another for-each")
            elif isinstance(inner, StartCaseStep):
                err(ip, "a step inside a for-each can't open a case")
            elif isinstance(inner, IntegrationStep):  # every item would fill the same fields
                err(ip, "a step inside a for-each can't run a connector")
            elif isinstance(inner, RuleStep) and rule_tables.rule_fills(doc.rules, inner.rule):
                err(ip, "a rule table that fills a field can't run inside a for-each")
            elif isinstance(inner, Task) and inner.approval is not None:
                if inner.approval.on_reject == "end_stage":
                    err(
                        join(ip, "approval.on_reject"),
                        "inside a for-each a reject can't end the stage: reject the case, or send "
                        "it back to a step of the block",
                    )
                if len(inner.approval.chain) > 1:  # rounds are per task id, not per item
                    err(
                        join(ip, "approval.chain"),
                        "inside a for-each an approval has one step: chain the steps after it",
                    )
                if inner.approval.sets_status and inner.approval.sets_status.approved:
                    err(
                        join(ip, "approval.sets_status.approved"),
                        "one item's approval doesn't approve the case: set the status after the "
                        "block",
                    )
                for ci, step in enumerate(inner.approval.chain):
                    if step.mode != "one":
                        err(
                            join(ip, "approval.chain", ci, "mode"),
                            "inside a for-each an approval step has one approver",
                        )
                    if step.form is not None:  # issue 505
                        err(
                            join(ip, "approval.chain", ci, "form"),
                            "inside a for-each an approver has no form: ask on a step after the"
                            " approval",
                        )

    def check_audience(visible_to: list[str] | None, path: str, *, roles: bool = True) -> None:
        """`visible_to` entries (#56): `"*"`, `"<dept>"` or `"<dept>:<n>"` of a real level, or
        `"role:<key>"` of a role (#510) where `roles`: a page, menu item or KPI, not a section."""
        for vi, v in enumerate(visible_to or []):
            if (role := audience.role_of(v)) is not None:
                if not roles:
                    err(join(path, vi), "a section's audience names departments, not roles")
                elif role not in role_keys:
                    err(join(path, vi), f"role '{role}' is not in org.roles")
                continue
            try:
                rule = audience.parse(v)
            except ValueError as e:
                err(join(path, vi), str(e))
                continue
            if rule is None:
                continue
            department, level = rule
            if department not in levels:
                err(join(path, vi), f"unknown department '{department}'")
            elif ":" in v and level not in levels[department]:
                err(join(path, vi), f"department '{department}' has no level {level}")

    # ── fields and forms ──
    # who did a step (issue 493) and a case's limits (494): an answer of a field so named would
    # replace the one the case holds, also when no rule reads the field
    set_by = [(n, w) for n, w in engine_names(doc).items() if w]
    kept = {n: w for n, w in set_by if n in (did_var(w[1]), limit_var(w[1]))}
    for key, f in doc.fields.items():
        p = join("fields", key)
        if (whose := kept.get(key)) is not None:
            err(p, f"'{key}' is the name the engine keeps {whose[0]} '{whose[1]}' under: rename it")
        if not FIELD_KEY.fullmatch(key):
            err(p, f"field key '{key}' must match {FIELD_KEY.pattern}")
        elif key == "sum":  # a formula's own word: no formula could read a field named so
            err(p, "'sum' is reserved: formulas use it. Name it e.g. 'sum_value'")
        if (
            f.type in {"select", "multi_select", "checklist"}
            and not f.options
            and (f.options_from is None or f.type == "checklist")
        ):
            err(join(p, "options"), f"a {f.type} field needs options")
        ids = [o.id for o in f.options or []]
        dupes = sorted({x for x in ids if ids.count(x) > 1})
        if dupes:
            err(join(p, "options"), f"duplicate option id '{dupes[0]}'")
        if f.multiple and f.type != "user":
            err(join(p, "multiple"), "multiple is only for a user field")
        if f.unit is not None and f.type not in {"number", "computed"}:  # issue 339
            err(
                join(p, "unit"),
                f"'{key}' is a {f.type} field: only a number or computed field takes a unit",
            )
        if f.on_conflict != "refuse" and f.type in {"computed", "info"}:  # issue 477
            err(join(p, "on_conflict"), f"'{key}' is {f.type}: nobody saves a value of it")
        if f.type == "document" and f.document is None:
            err(join(p, "document"), "a document field needs a document rule (accept, max_mb)")
        d = f.document
        if d and d.min_files and d.max_files and d.min_files > d.max_files:
            err(join(p, "document.min_files"), "min_files is more than max_files")
        if f.validate_ is not None:
            check_validate(f.type, f.validate_, join(p, "validate"))
            for bound, ref in limits_from(f.validate_).items():
                kind, types = ("date", {"date"}) if "date" in bound else ("number", NUMBER_TYPES)
                other = doc.fields.get(ref)
                if other is None or ref == key or other.type not in types:
                    err(join(p, "validate", bound, "field"), f"'{ref}' is not another {kind} field")
            if f.validate_.must_be is not None:
                check_must_be(f, f.validate_.must_be, join(p, "validate.must_be"))
        if f.pick_from is not None:
            if f.type != "user":
                err(join(p, "pick_from"), "only a user field has pick_from")
            check_pick(f.pick_from, join(p, "pick_from"))
        # #53: line items' starting rows, computed formulas
        if (f.template_rows or f.seed_from) and f.type != "line_items":
            err(p, "template_rows and seed_from are for line_items fields")
        if f.seed_from is not None:
            src = doc.fields.get(f.seed_from)
            if src is None or src.type != "line_items" or f.seed_from == key:
                err(join(p, "seed_from"), f"'{f.seed_from}' is not another line_items field")
        if f.default_from is not None:  # issue 475
            at, src = join(p, "default_from"), doc.fields.get(f.default_from.field)
            if src is None or f.default_from.field == key:
                err(join(at, "field"), f"'{f.default_from.field}' is not another field")
            elif why := _cant_start(f, src, f.default_from.field):
                err(join(at, "field"), why)
            if f.default_from.edit == "locked":
                what = None
                if f.type == "user":
                    what = "a person who left"
                elif f.options_from or (src and src.options_from):
                    what = "an option its list no longer offers"
                elif f.validate_ is not None:
                    what = "a value its checks refuse"
                if what:
                    err(
                        join(at, "edit"), f"locked, nobody could put {what} right: make it editable"
                    )
        # a computed field without a formula (as before #53) shows no value
        if f.formula is not None and f.type != "computed":
            err(join(p, "formula"), "only a computed field has a formula")
        elif f.formula is not None:
            try:
                reads, sums = formula.references(formula.parse(f.formula))
            except formula.FormulaError as e:
                err(join(p, "formula"), str(e))
            else:
                for name in sorted(reads):
                    t = doc.fields[name].type if name in doc.fields else None
                    if t not in NUMBER_TYPES:
                        err(join(p, "formula"), f"'{name}' is not a number field")
                for name in sorted(sums):
                    if name not in doc.fields or doc.fields[name].type != "line_items":
                        err(join(p, "formula"), f"sum() takes a line_items field, not '{name}'")

    # computed fields that read each other in a loop could never be computed
    reads_of: dict[str, set[str]] = {}
    for key, f in doc.fields.items():
        if f.type == "computed" and f.formula:
            try:
                reads_of[key] = formula.references(formula.parse(f.formula))[0] & {
                    k for k, x in doc.fields.items() if x.type == "computed"
                }
            except formula.FormulaError:
                pass
    for start in sorted(reads_of):
        seen, todo = set(), list(reads_of[start])
        while todo:
            k = todo.pop()
            if k == start:
                err(
                    join("fields", start, "formula"),
                    "the formula reads itself, through computed fields",
                )
                break
            if k not in seen:
                seen.add(k)
                todo.extend(reads_of.get(k, ()))

    form_fields: dict[str, set[str]] = {}
    placed_on: dict[str, dict[str, list[Section]]] = {}
    for fid, form in doc.forms.items():
        used: set[str] = set()
        sections_of: dict[str, list[Section]] = {}
        for si, s in enumerate(form.sections):
            sp = join("forms", fid, "sections", si)
            if s.hidden_below_level:
                check_dept_level(s.hidden_below_level, join(sp, "hidden_below_level"))
            check_audience(s.visible_to, join(sp, "visible_to"), roles=False)
            for ri, row in enumerate(s.rows):
                for ci, cell in enumerate(row):
                    if cell.field not in doc.fields:
                        err(join(sp, "rows", ri, ci, "field"), f"unknown field '{cell.field}'")
                    used.add(cell.field)
                    sections_of.setdefault(cell.field, []).append(s)
                if sum(c.span for c in row) > 12:
                    err(join(sp, "rows", ri), "a row spans more than 12 columns")
        form_fields[fid] = used
        placed_on[fid] = sections_of

    # what is taken from another field (a computed value, a starting one, a limit) mustn't show it
    # to someone that field's section hides (#56): each section placing it is seen by no one an
    # input's section, here or else on every other form (issue 475), hides it from
    for fid, sections_of in placed_on.items():
        for name in sorted(sections_of):
            for how, read in taken_from(doc.fields.get(name)):
                there = sections_of.get(read) or [
                    s for on in placed_on.values() for s in on.get(read, [])
                ]
                for placed in sections_of[name] if there else []:
                    if not any(_no_wider(placed, s) for s in there):
                        err(
                            join("forms", fid),
                            f"{how} '{name}' in section '{placed.key}' reads '{read}', which"
                            f" is hidden from some who see that section: place it with '{read}',"
                            " or hide its section the same way",
                        )

    def check_form(form: str | None, path: str) -> set[str]:
        if form is None:
            return set()
        if form not in doc.forms:
            err(path, f"unknown form '{form}'")
            return set()
        return form_fields[form]

    def check_performer(perf: object, path: str) -> None:
        if (fallback := getattr(perf, "fallback", None)) is not None:  # issue 488
            check_performer(fallback, join(path, "fallback"))
        if isinstance(perf, LevelPerformer | DeptLevel):
            check_dept_level(perf, path)
        elif isinstance(perf, FieldPerformer):
            f = doc.fields.get(perf.from_field)
            if f is None or f.type != "user":
                err(join(path, "from_field"), f"'{perf.from_field}' is not a user-type field")
            elif f.multiple:
                err(
                    join(path, "from_field"),
                    f"'{perf.from_field}' holds several people: use people_from_field",
                )
            elif rules and perf.from_field in unreadable:  # the assignee is `${<from_field>}`
                msg = f"'{perf.from_field}' {UNREADABLE_WHY}: rename the field to assign from it"
                err(join(path, "from_field"), msg)
        elif isinstance(perf, PeopleFromFieldPerformer):
            f = doc.fields.get(perf.people_from_field)
            if f is None or f.type != "user" or not f.multiple:
                err(
                    join(path, "people_from_field"),
                    "people_from_field needs a user field with multiple: true",
                )
        elif isinstance(perf, RolePerformer) and perf.role not in role_keys:
            err(path, f"role '{perf.role}' is not in org.roles")
        elif isinstance(perf, RolePerformer) and perf.role in read_only_roles:
            err(path, f"role '{perf.role}' is read-only: its holders only look")

    def check_wait_until(key: str, path: str, before: set[str]) -> None:
        """A wait's date (issue 220): the timer reads it when the stage reaches the wait."""
        f = doc.fields.get(key)
        if f is None or f.type != "date":
            err(path, f"'{key}' is not a date field")
        elif rules and key in unreadable:
            err(path, f"'{key}' {UNREADABLE_WHY}: rename the field to wait on it")
        elif rules and key not in before:
            err(path, f"'{key}' is not filled before this wait: collect it in an earlier step")

    def check_sla(
        sla: Sla,
        path: str,
        task: Task,
        approval: Approval | None,
        before: set[str],
        steps_of: Sequence[tuple[str, object]],
    ) -> None:
        """#219: `approval` set: the SLA of steps of its chain; else the task's own. `steps_of`:
        each step it is for, in words, with its performer or approver."""
        weekly_off = set((doc.org.calendar or Calendar()).weekly_off)
        steps = [
            *((join("remind", i), r) for i, r in enumerate(sla.reminders)),
            *((join("escalate", i), e) for i, e in enumerate(sla.escalate)),
            *((("on_breach", sla.on_breach),) if sla.on_breach else ()),
        ]
        for where, x in steps:  # issue 514
            if x.from_ == "due" and sla.due is None:
                err(
                    join(path, where),
                    "counts from the due date, and there is none: set due, or use from: created",
                )
            # a reminder may: published releases have them, and it goes out as the step opens
            elif not isinstance(x, Reminder) and before_opening(sla, x, weekly_off):
                err(
                    join(path, where),
                    "falls before the step opens, or can when that is on a day off:"
                    " due is sooner than that",
                )
        # issue 257: a week of working days isn't a fixed length
        durations = [
            *((("due", sla.due, sla.count),) if isinstance(sla.due, str) else ()),
            *(
                (join(where, k), d, sla.counts(x))
                for where, x in steps
                for k, d in (("after", x.after), ("before", x.before))
                if d is not None
            ),
        ]
        for where, d, count in durations:
            if count == "working" and "W" in d:
                err(join(path, where), "a working-day SLA counts days: use P5D, not P1W")
        if isinstance(sla.due, DueField):
            f = doc.fields.get(sla.due.field)
            if f is None or f.type != "date":
                err(join(path, "due.field"), f"'{sla.due.field}' is not a date field")
            elif rules and sla.due.field not in before:
                # the timers are set when the user task is created, so the date must exist by then
                err(
                    join(path, "due.field"),
                    f"'{sla.due.field}' is not filled before task '{task.id}' starts: collect it "
                    "on the start form or an earlier task",
                )
        for ei, e in enumerate(sla.escalate):
            to, ep = e.to, join(path, "escalate", ei, "to")
            if (top := e.top_level_to) is not None:  # issue 519
                tp = join(path, "escalate", ei, "top_level_to")
                if to != "next_level":
                    err(tp, "only next_level takes top_level_to")
                elif top == "holders_manager":
                    if e.action == "reassign":
                        err(tp, "holders_manager takes add or notify only")
                elif isinstance(top, DeptLevel):
                    check_dept_level(top, tp)
                else:
                    check_performer(top, tp)
            if (
                e.action == "reassign"
                and approval is None
                and isinstance(task.performer, PeopleFromFieldPerformer)
            ):
                # its candidates come from a field at run time: a reassign can't name them to remove
                err(
                    join(path, "escalate", ei, "action"),
                    "a task done by people_from_field can't be reassigned: use add",
                )
            if e.channel is not None and e.action != "notify":
                err(join(path, "escalate", ei, "channel"), "only action notify takes a channel")
            if to == "performer":
                if e.action != "notify":
                    err(ep, "the performer has the step already: use action notify")
                continue
            if to == "holders_manager":  # issue 256: the worker adds them, it never takes it away
                if e.action == "reassign":
                    err(
                        join(path, "escalate", ei, "action"),
                        "holders_manager takes add or notify only",
                    )
                continue
            if to == "next_level":
                # only a fixed-level step has a level above it (not a relative or by-field one)
                fixed = [
                    (which, who)
                    for which, who in steps_of
                    if isinstance(who, LevelPerformer | DeptLevel)
                ]
                if not fixed:
                    err(ep, "next_level needs a task done by a department level")
                for which, who in fixed:
                    if top is None and who.level + 1 not in levels.get(who.department, set()):
                        err(
                            ep,
                            f"department '{who.department}' has no level {who.level + 1} above"
                            f" {which}: say who it goes to in top_level_to (a role, a level or"
                            " holders_manager)",
                        )
            elif isinstance(to, DeptLevel):
                check_dept_level(to, ep)
            else:
                check_performer(to, ep)
        b = sla.on_breach
        if b is None:
            return
        bp = join(path, "on_breach", "do")
        for ei, e in enumerate(sla.escalate if rules else []):  # issue 516
            if sla_later(sla, e, b):
                err(join(path, "escalate", ei), "never happens: on_breach ends the step by then")
        if (b.outcome is not None) != (b.do == "outcome"):
            say = "say which outcome" if b.do == "outcome" else "only do: outcome takes one"
            err(join(path, "on_breach", "outcome"), say)
        if (b.to is not None) != (approval is None and b.do == "send_back"):
            say = (
                "say which earlier step it goes back to"
                if b.to is None
                else "an approval goes back where its send_back_to says"
                if b.do == "send_back"
                else "only do: send_back takes one"
            )
            err(join(path, "on_breach", "to"), say)
        if approval is None:
            if b.do in ("approve", "reject"):
                err(bp, "only an approval's breach may approve or reject: name an outcome")
            elif b.do == "outcome" and b.outcome not in {None, *(o.id for o in task.outcomes)}:
                err(join(path, "on_breach", "outcome"), f"'{b.outcome}' is not an outcome of it")
        elif b.do == "outcome":
            err(bp, "an approval's breach approves, rejects or sends back")
        elif b.do == "reject" and not approval.allow_reject:
            err(bp, "reject needs allow_reject")
        elif b.do == "send_back" and isinstance(approval.send_back_to, list):
            if len(approval.send_back_to) != 1:
                err(bp, "send_back needs a single send-back target")

    units_stages = [s for u in [*doc.flows, *doc.subflows.values()] for s in u.stages]
    real_stages = [s for s in units_stages if isinstance(s, Stage)]  # sub-flow uses have no tasks
    outcomes_of = {
        t.id: {o.id for o in t.outcomes} for s in real_stages for t, _, _ in stage_tasks(s, "")
    }
    # a start-case step's "outcome" is how the case it opened ended (#223); only a waiting step has
    waits = {
        i.id: i.start_case.wait
        for s in real_stages
        for i, _, _ in stage_items(s.tasks, "", Place(()))
        if isinstance(i, StartCaseStep)
    }
    outcomes_of |= {k: set(CASE_RESULTS) for k in waits}  # a set each: none is shared
    unreadable = engine_names(doc).keys()
    # issue 218: the fields filled inside the for-each being walked. Every item writes them to
    # the one case at once, so nothing inside may read them back (rules, show, assignees, SLAs)
    each_filled: set[str] = set()
    # issue 507: a step that doesn't hold its stage may still be open wherever the case is. The
    # fields such steps of the flow being checked fill
    side_fills: dict[str, str] = {}

    def too_early(name: str) -> str:
        if name not in side_fills:
            return f"'{name}' is filled after this point"
        return (
            f"'{name}' may be empty here: step '{side_fills[name]}', which fills it, doesn't hold"
            " its stage"
        )

    EACH_WHY = "is filled inside the for-each, and every item overwrites it"
    all_stage_keys = {s.key for s in units_stages}
    if (cal := doc.org.calendar) is not None:  # issue 257
        if len(set(cal.weekly_off)) != len(cal.weekly_off):
            err("org.calendar.weekly_off", "each weekly off day once")
        if cal.region_field is not None:
            for problem in region_field_problems(cal.region_field):
                err("org.calendar.region_field", problem)

    # ── limits a client admin may change (issue 494) ──
    for lk, limit in doc.limits.items():
        lp = join("limits", lk)
        low, high = limit.min, limit.max
        if low is not None and high is not None and low > high:
            err(join(lp, "min"), f"min ({low}) is more than max ({high})")
        elif (low is not None and limit.value < low) or (high is not None and limit.value > high):
            err(join(lp, "value"), "the published value is outside its own min and max")

    # ── rule tables (#228) ──
    org_groups = rule_tables.org_groups(doc.org)
    for rk, table in doc.rules.items():
        rp = join("rules", rk)
        check_text(table.name, join(rp, "name"))
        for problem in rule_tables.table_problems(table, doc.fields, doc.org):
            if not problem.warning:
                err(join(rp, problem.path), problem.message)
        for ii, key in enumerate(table.inputs):
            if rules and key in unreadable and key in doc.fields:
                err(join(rp, "inputs", ii), f"'{key}' {UNREADABLE_WHY}: rename the field")
            name = rule_tables.person_var(key)
            if rule_tables.input_type(key, doc.fields) == "user" and name in doc.fields:
                err(join(rp, "inputs", ii), f"'{name}' is a field key too: rename one")
        if table.ask is not None:
            check_dept_level(table.ask, join(rp, "ask"))
        for oi, o in enumerate(table.outputs):
            if (name := rule_tables.var(rk, o.key)) in doc.fields:
                err(join(rp, "outputs", oi, "key"), f"'{name}' is a field key too: rename one")

    def check_rule_output(c: RuleOutputRule, path: str, decided: set[str]) -> None:
        table = doc.rules.get(c.rule)
        out = next((o for o in table.outputs if o.key == c.output), None) if table else None
        if table is None:
            err(join(path, "rule"), f"unknown rule table '{c.rule}'")
        elif table.into is not None:
            msg = f"'{c.rule}' puts its result in the field '{table.into}': test that field"
            err(join(path, "rule"), msg)
        elif out is None:
            err(join(path, "output"), f"'{c.output}' is not an output of rule table '{c.rule}'")
        elif bad := rule_tables.output_problem(
            out.type, [x.id for x in out.options or []], org_groups, c.is_
        ):
            err(join(path, "is"), bad)
        elif rules and f"rule:{c.rule}" not in decided:
            err(join(path, "rule"), f"no step looks up rule table '{c.rule}' before this point")

    def no_today(cond: Condition, path: str, why: str) -> None:
        """Issue 497: only a rule read as the case comes to it, or as someone looks, may compare a
        date with today."""
        if reads_today(cond):
            err(path, f"it can't compare a date with today: {why}")

    def no_limit(cond: Condition, path: str, ok: bool = False) -> None:
        """Issue 494: a case keeps the limit it started with: only a rule on its way reads one."""
        if limits_of(cond) and not ok:
            err(path, "a limit is read only on a case's way: a step's skip rule, routes and "
                      "priority, a decision, an approval step's `when`, a for-each's `until` or a "
                      "stage's `run_if`")  # fmt: skip

    WHO = "who may see or act on a case would change overnight"

    def check_rule(
        cond: Condition,
        path: str,
        before: set[str],
        decided: set[str],
        stages: frozenset[str] = frozenset(),
        *,
        stops: bool = False,
        limits: bool = False,
    ) -> None:
        """A rule (#214): every field it reads exists, takes its op and value, and is filled
        before the rule runs (`before`); every outcome it reads is of a task decided by then.
        Without `rules` (a live release's deploy gate) only what the compiler needs is checked:
        a migrated v1 rule ran before, and a field filled later reads null, as it always did.
        `stages`: the stages whose result it may read (a stage's `run_if`: those before it).
        `stops`: whether the case can wait there for a person to fill a field (issue 492).
        `limits`: whether the engine reads it for a case, which holds the client's limits (494)."""
        no_limit(cond, path, limits)
        depth, count = depth_and_leaves(cond)
        if rules and depth > MAX_DEPTH:
            err(path, f"nests {depth} levels deep: {MAX_DEPTH} at most")
        if rules and count > MAX_LEAVES:
            err(path, f"has {count} conditions: {MAX_LEAVES} at most")
        check_condition(cond, path, before, decided, stages)
        for key, who in asks_for(cond).items():
            f = doc.fields.get(key)
            named = [x.if_empty for x in leaves(cond)
                     if isinstance(x, FieldCondition) and key in fields_of(x)]  # fmt: skip
            if any(isinstance(e, AskEmpty) and e.ask != who for e in named):
                err(path, f"one rule asks two different people for '{key}': name the same one")
            if not stops:
                err(path, "a case can't wait here for someone to fill a field: only a step's skip "
                          "rule and routes, a decision's branches and an approval step's `when` "
                          "take `if_empty: {ask}`")  # fmt: skip
                return
            check_dept_level(who, join(path, "if_empty.ask"))
            if f is not None and (f.type == "computed" or f.hidden):
                why = "computed" if f.type == "computed" else "hidden"
                err(path, f"nobody can be asked for '{key}': it is {why}")
            asks.append((path, key, who))

    def check_condition(
        c: Condition, path: str, before: set[str], decided: set[str], stages: frozenset[str]
    ) -> None:
        if isinstance(c, AllOf | AnyOf):
            key = "all" if isinstance(c, AllOf) else "any"
            for i, x in enumerate(c.all if isinstance(c, AllOf) else c.any):
                check_condition(x, join(path, key, i), before, decided, stages)
        elif isinstance(c, NotOf):
            check_condition(c.not_, join(path, "not"), before, decided, stages)
        elif isinstance(c, StageRule):
            # its `<stage>_result` is set when that stage ends or is skipped: only a stage after
            # it can read it, at its gateway (#216)
            if "run_if" not in path:
                err(path, "a stage's result is read only by a later stage's run_if")
            elif c.stage not in stages:
                err(join(path, "stage"), f"'{c.stage}' is not a stage this one runs after")
        elif isinstance(c, InitiatorAtLeastRule):
            check_dept_level(c.initiator_at_least, join(path, "initiator_at_least"))
        elif isinstance(c, InitiatorInRule):
            if c.initiator_in not in levels:
                err(join(path, "initiator_in"), f"unknown department '{c.initiator_in}'")
        elif isinstance(c, PersonRule):
            check_person(c, path, before, decided)
        elif isinstance(c, OutcomeRule):
            task, outcome = c.outcome.task, c.outcome.is_
            if task not in outcomes_of:
                err(join(path, "outcome.task"), f"unknown task '{task}'")
            elif waits.get(task) is False:
                err(join(path, "outcome.task"), f"Step '{task}' doesn't wait, so it has no result")
            elif rules and task not in decided:
                err(join(path, "outcome.task"), f"task '{task}' is not decided before this point")
            elif outcome not in outcomes_of[task]:
                err(join(path, "outcome.is"), f"'{outcome}' is not an outcome of task '{task}'")
        elif isinstance(c, RuleOutputRule):
            check_rule_output(c, path, decided)
        elif isinstance(c, LegacyRule):
            if rules:
                err(path, "a schema v1 rule the migration couldn't type: rewrite it as a condition")
        else:
            check_field_condition(c, path, before)

    each_steps = {
        t.id
        for st in real_stages
        for b, _, _ in stage_items(st.tasks, "", Place(()))
        if isinstance(b, ForEachBlock)
        for t, _, _ in stage_items(b.steps, "", Place(()))
        if isinstance(t, Task)
    }

    done_by_people = {t.id for st in real_stages for t, _, _ in stage_tasks(st, "")}

    def check_person(c: PersonRule, path: str, before: set[str], decided: set[str]) -> None:
        """Issue 493: a person known by then, asked for a place the org has."""
        at, who = join(path, "person"), c.is_
        if isinstance(c.person, PersonField):
            name = c.person.field
            f = doc.fields.get(name)
            if f is None:
                err(join(at, "field"), f"unknown field '{name}'")
            elif f.type != "user" or f.multiple:
                why = "holds several people" if f.type == "user" else "is not a user field"
                err(join(at, "field"), f"'{name}' {why}: a rule asks this of one person")
            elif rules and name in each_filled:
                err(join(at, "field"), f"'{name}' {EACH_WHY}: a rule inside it can't read it")
            elif rules and name not in before:
                err(join(at, "field"), too_early(name))
            if f is not None and (taken := rule_tables.person_var(name)) in doc.fields:
                err(join(at, "field"), f"'{taken}' is a field key too: rename one")
        elif isinstance(c.person, PersonDid):
            step = c.person.did
            if step not in done_by_people:
                err(join(at, "did"), f"'{step}' is not a step a person does")
            elif step in each_steps:
                err(join(at, "did"), f"'{step}' is done once per item: no one person did it")
            elif rules and step not in decided:
                err(join(at, "did"), f"step '{step}' is not done before this point")
        elif c.if_empty is not None:
            err(join(path, "if_empty"), "a case always has an initiator: leave if_empty out")
        placed = [k for k in ("department", "level", "region") if getattr(who, k) is not None]
        if who.or_above and who.level is None:
            err(join(path, "is.or_above"), "or_above goes with a level")
        if who.role is not None:
            if placed:
                err(
                    join(path, "is"),
                    "ask for a role, or for a place in the org: use `all` for both",
                )
            if who.role not in role_keys:
                err(join(path, "is.role"), f"role '{who.role}' is not in org.roles")
        elif not placed:
            err(join(path, "is"), "say what the person must be: a department, a level or a role")
        elif who.department is not None and who.department not in levels:
            err(join(path, "is.department"), f"unknown department '{who.department}'")
        elif who.region is not None and who.region not in {r.key for r in doc.org.regions}:
            err(join(path, "is.region"), f"unknown region '{who.region}'")
        elif not place_groups(levels, who):
            has = f"department '{who.department}' has no" if who.department else "no department has"
            err(join(path, "is.level"), f"{has} level {who.level}")

    def check_field_condition(c: FieldLeaf, path: str, before: set[str]) -> None:
        at, name = tested(c)  # `field`, or a line_items field's `sum` or `count`
        f = doc.fields.get(name)
        if f is None:
            err(join(path, at), f"unknown field '{name}'")
            return
        if bad := op_problem(c, f.type):
            err(join(path, bad[0]), bad[1])
            return
        ftype = f.type if at == "field" else "number"
        if at != "field" and (var := f"{name}_{at}") in doc.fields.keys() | unreadable:
            err(join(path, at), f"the rule reads this {at} as '{var}', which is taken: rename that")
        options = [o.id for o in f.options or []]
        # a field a rule reads reaches the engine as a variable (so does a performer's from_field,
        # checked there); a field no rule reads never does, so these don't concern it. Draft and
        # Publish only: a live rule on one ran so before (and the migration never types one)
        if rules and at == "field" and name in unreadable:
            err(join(path, "field"), f"'{name}' {UNREADABLE_WHY}: rename the field to test it")
        # a list reaches the engine as `,a,b,` (D5): an id with a comma would read as two
        comma = next((x for x in options if "," in x), None) if f.type in LIST else None
        if rules and comma:
            msg = f"option '{comma}' of '{name}' has a comma: a rule can't test this field"
            err(join(path, "field"), msg)
        # a list-backed select's options are the list's rows, data: any text may be one
        listed = None if f.options_from is not None else options
        if problem := value_problem(c, ftype, listed):
            err(join(path, "value"), problem)
        elif isinstance(c.value, LimitRef):
            if c.value.limit not in doc.limits:
                err(join(path, "value.limit"), f"unknown limit '{c.value.limit}': add it first")
        elif isinstance(c.value, FieldRef):
            other = doc.fields.get(c.value.field)
            if other is None:
                err(join(path, "value.field"), f"unknown field '{c.value.field}'")
            elif rules and c.value.field in unreadable:
                msg = f"'{c.value.field}' {UNREADABLE_WHY}: rename the field"
                err(join(path, "value.field"), msg)
            elif problem := pair_problem(ftype, f, c.value.field, other):
                err(join(path, "value.field"), problem)
            elif rules and c.value.field not in before:
                err(join(path, "value.field"), too_early(c.value.field))
        if rules and name not in before:
            err(join(path, at), too_early(name))
        for key, read in ((at, name), ("value.field", getattr(c.value, "field", None))):
            if rules and read in each_filled:
                err(join(path, key), f"'{read}' {EACH_WHY}: a rule inside it can't read it")

    # ── form rules (#221): a field's or a section's visible_if and required_if read only the
    # fields of each form that places it (the form shows and hides them as it is filled), and a
    # date bound's {field} is a date field there too
    def check_form_rule(cond: Condition, path: str, allowed: set[str], where: str) -> None:
        for leaf in leaves(cond):
            if not isinstance(leaf, FieldLeaf):
                err(path, "a form rule reads only fields: no outcome, initiator or stage")
                return
            for name in fields_of(leaf):
                if name in doc.fields and name not in allowed:
                    err(path, f"'{name}' is not on {where}: a form rule reads its own form")
                    return
        check_rule(cond, path, allowed, set())

    # a field that assigns a step (a performer's or an approver's from_field) is required
    # wherever it shows: one a visible_if hides could never be filled, and the form never sent
    assigners = (
        {
            who.from_field
            for st in real_stages
            for t, _, _ in stage_tasks(st, "")
            for who in [
                t.performer,
                *(x.approver for x in (t.approval.chain if t.approval else [])),
            ]
            if isinstance(who, FieldPerformer | FieldApprover)
        }
        | {  # issue 256: a manager's person and a region pick a step's people too
            who.manager_of if isinstance(who, ManagerApprover) else who.region_from
            for st in real_stages
            for t, _, _ in stage_tasks(st, "")
            for who in (x.approver for x in (t.approval.chain if t.approval else []))
            if isinstance(who, ManagerApprover | RegionApprover)
        }
        | {  # people_from_field (#250) assigns a step too
            t.performer.people_from_field
            for st in real_stages
            for t, _, _ in stage_tasks(st, "")
            if isinstance(t.performer, PeopleFromFieldPerformer)
        }
    )
    for key in sorted(assigners & doc.fields.keys()):
        if doc.fields[key].visible_if is not None:
            msg = f"'{key}' assigns a step, so it always shows: it takes no visible_if"
            err(join("fields", key, "visible_if"), msg)
    for fid, form in doc.forms.items():
        used = form_fields[fid]
        for si, section in enumerate(form.sections):
            sp = join("forms", fid, "sections", si)
            own = {c.field for row in section.rows for c in row}
            if section.visible_if is not None and (found := sorted(own & assigners)):
                msg = f"'{found[0]}' assigns a step, so it always shows: no visible_if here"
                err(join(sp, "visible_if"), msg)
            for name in ("visible_if", "required_if"):
                cond = getattr(section, name)
                if cond is not None:  # its own fields would hide or need the section itself
                    check_form_rule(cond, join(sp, name), used - own, f"form '{fid}' outside it")
        for key in sorted(used & doc.fields.keys()):
            f = doc.fields[key]
            for name in ("visible_if", "required_if"):
                cond = getattr(f, name)
                if cond is not None:
                    path = join("fields", key, name)
                    check_form_rule(cond, path, used - {key}, f"form '{fid}' (or is the field)")

    def _uses(flow: Flow, sub: str) -> Iterator[bool]:
        return (True for st in flow.stages if isinstance(st, SubflowUse) and st.use == sub)

    NOTIFY_ON = {
        "task_assigned",
        "approved",
        "rejected",
        "sent_back",
        "stage_completed",
        "case_completed",
        "case_rejected",
        "case_closed",
        "case_withdrawn",
        "due_soon",
        "overdue",
        "deadline_action",
        "escalated",
        "step_taken",
        "step_released",
        "step_reassigned",
        "help_asked",
        "help_answered",
    }

    def check_recipient(to: object, path: str) -> None:
        if isinstance(to, DeptLevel):
            check_dept_level(to, path)
        elif isinstance(to, RolePerformer):
            if to.role not in role_keys:
                err(path, f"role '{to.role}' is not in org.roles")
        elif isinstance(to, FieldPerformer):
            f = doc.fields.get(to.from_field)
            if f is None or f.type != "user":
                err(join(path, "from_field"), f"'{to.from_field}' is not a user field")

    watch_keys: dict[str, str] = {}

    def check_watch(w: Watch, path: str, unseen: Mapping[str, str]) -> set[str]:
        """Issue 249: a key unique in the document (its flag is a case variable); a rule over
        fields only, any of them (it fires when one is written, whenever that is); `repeat` over
        one field (a rule over several runs on every write, its own steps' too); recipients that
        exist. `unseen`: the flow's fields only a side step fills. Returns the fields it reads."""
        if w.key in watch_keys:
            err(join(path, "key"), f"watch key '{w.key}' already used at {watch_keys[w.key]}")
        watch_keys.setdefault(w.key, join(path, "key"))
        for ni, n in enumerate(w.then.notify or []):
            at = join(path, "then.notify", ni, "to")
            if n.to == "performer":
                err(
                    at, "a watch has no performer: notify the initiator, a level, a role or a field"
                )
            if n.to == "holders_manager":
                err(at, "a watch has no step, so no holder: notify a level, a role or a field")
            check_recipient(n.to, at)
        if any(not isinstance(x, FieldLeaf) for x in leaves(w.when)):
            err(join(path, "when"), "a watch reads only fields: no outcome, initiator or stage")
            return set()
        check_rule(w.when, join(path, "when"), set(doc.fields), set())
        no_today(w.when, join(path, "when"), "a watch runs when a value changes, not on a day")
        # the engine wakes a watch for one variable; a list's total and its count are two (#214)
        tests = {tested(x) for x in leaves(w.when) if isinstance(x, FieldLeaf)}
        read = watched_fields(w)
        for name in sorted(read & unseen.keys()):  # filled in the case's own process
            why = f"step '{unseen[name]}', which fills it, doesn't hold its stage"
            err(join(path, "when"), f"a watch can't see '{name}': {why}")
        if w.repeat and w.then.exits:
            err(join(path, "repeat"), "a watch that ends the stage or the case fires once")
        if w.repeat and (len(read) != 1 or len(tests) != 1):
            msg = "repeat needs a rule that reads one field (of a list, its total or its count)"
            err(join(path, "repeat"), msg)
        return read

    def check_statuses_and_notify(flow: Flow, fp: str) -> set[str]:
        """#231: unique status keys; every notify rule names a real event and recipient."""
        keys: set[str] = set()
        for i, st in enumerate(flow.statuses):
            check_text(st.label, join(fp, "statuses", i, "label"))
            if st.key in keys:
                err(join(fp, "statuses", i, "key"), f"duplicate status key '{st.key}'")
            keys.add(st.key)
        for i, rule in enumerate(flow.notify or []):
            rp = join(fp, "notify", i)
            if rule.on.startswith("status_changed:"):
                if rule.on.removeprefix("status_changed:") not in keys:
                    err(join(rp, "on"), f"'{rule.on}' does not name a status of this flow")
            elif rule.on not in NOTIFY_ON:
                err(join(rp, "on"), f"unknown event '{rule.on}'")
            to = rule.to
            check_recipient(to, join(rp, "to"))
            if to == "holders_manager" and rule.on not in HOLDER_EVENTS:
                err(join(rp, "to"), f"holders_manager goes with {', '.join(HOLDER_EVENTS)} only")
            if rule.on == "due_soon" and to == "performer" and rule.channel == "email":
                err(rp, "Reminders already email the performer")
        return keys

    def check_reasons(reasons: list[Option], path: str) -> None:
        for ri, r in enumerate(reasons):
            if [x.id for x in reasons].index(r.id) != ri:
                err(join(path, ri, "id"), f"duplicate reason id '{r.id}'")

    def check_status(key: str | None, keys: set[str] | None, path: str) -> None:
        if key is not None and keys is not None and key not in keys:
            err(path, f"'{key}' is not a status of this flow")

    # the fields people are asked for; the rest come from a connector, an event or a formula
    asked = {
        c.field
        for form in doc.forms.values()
        for s in form.sections
        for row in s.rows
        for c in row
        if c.field in doc.fields and doc.fields[c.field].type != "computed"
    }

    # (error path, source field, fields filled before the step inside the sub-flow), per sub-flow
    sub_steps: dict[str, list[tuple[str, str, set[str]]]] = {}
    picks_said: set[tuple[str, str]] = set()

    def check_integration(
        it: Integration, path: str, here: Flow | Subflow, before: set[str], here_key: str = ""
    ) -> None:
        """A connector's step (#245): its connector's own inputs and outputs, each input read from
        a field filled before the step (one in a text never empty: the step would fail on every
        try), each output a field its result can fill."""
        manifest = CONNECTORS[it.connector]
        if manifest.connection and it.connection is None:
            err(path, f"{it.connector} needs a `connection`: a name for the client's endpoint")
        if not manifest.connection and it.connection is not None:
            err(join(path, "connection"), f"{it.connector} takes no connection")
        if not manifest.free:
            for what, given, known in (
                ("inputs", it.inputs, manifest.inputs),
                ("outputs", it.outputs, manifest.outputs),
            ):
                for key in sorted(set(given) - set(known)):
                    err(join(path, what, key), f"{it.connector} has no '{key}'")
                for key in sorted(set(known) - set(given)):
                    err(join(path, what), f"{it.connector} needs '{key}'")
        for key, value in it.inputs.items():
            at = join(path, "inputs", key)
            ref = isinstance(value, FieldRef)
            as_text = not ref or not manifest.free
            for name in [value.field] if ref else placeholders(str(value)):
                if name not in doc.fields:
                    err(at, f"unknown field '{name}'")
                elif doc.fields[name].type in ("document", "info"):
                    err(at, f"a connector can't send '{name}': it is a {doc.fields[name].type}")
                elif as_text and doc.fields[name].type in NO_TEXT:
                    err(at, f"'{name}' can't be written as text: it is a {doc.fields[name].type}")
                elif as_text and name in asked and not doc.fields[name].required:
                    err(at, f"'{name}' may be left empty, and this text needs it: make it required")
                elif isinstance(here, Flow):
                    if name not in before:
                        err(at, f"field '{name}' is not filled before this step")
                else:  # as a start-case step's: checked for each flow that uses the sub-flow
                    sub_steps.setdefault(here_key, []).append((at, name, before))
        filled: set[str] = set()
        for key, name in it.outputs.items():
            at = join(path, "outputs", key)
            target = doc.fields.get(name)
            want = manifest.outputs.get(key)
            if target is None:
                err(at, f"unknown field '{name}'")
            elif want is not None and target.type != want:
                err(at, f"'{name}' is not a {want} field")
            elif want == "document" and target.document and "pdf" not in target.document.accept:
                err(at, f"'{name}' doesn't accept a pdf")
            elif want == "document" and many_files(target):
                err(at, f"'{name}' holds several files; a connector fills one")
            elif want is None and target.type not in EVENT_TYPES:
                err(at, f"a connector can't fill '{name}': it is a {target.type} field")
            elif name in filled:
                err(at, f"'{name}' is filled twice")
            filled.add(name)

    def check_start_case(
        step: StartCaseStep, path: str, here: Flow | Subflow, before: set[str], here_key: str = ""
    ) -> None:
        """A step that opens a case of another flow (#223): the flow exists and isn't this one,
        every map key is a field of its start form, every value is filled before the step, and
        every required start field is mapped."""
        sc = step.start_case
        child = next((f for f in doc.flows if f.key == sc.flow), None)
        if child is None:
            err(join(path, "flow"), f"unknown flow '{sc.flow}'")
            return
        if child is here:
            err(join(path, "flow"), "a step can't open a case of its own flow")
            return
        form = doc.forms.get(child.start.form)
        accepted = (
            {c.field for s in form.sections for row in s.rows for c in row} if form else set()
        )
        for key, value in sc.map.items():
            if key not in accepted:
                err(join(path, "map", key), f"'{key}' is not a field of '{sc.flow}' start form")
            if value not in doc.fields:
                err(join(path, "map", key), f"unknown field '{value}'")
                continue
            # a start only takes unclaimed uploads, so a document can't be handed across
            target = doc.fields.get(key)
            if doc.fields[value].type == "document" or (target and target.type == "document"):
                err(join(path, "map", key), "A document can't be copied into another case")
            elif isinstance(here, Flow):
                if value not in before:
                    err(join(path, "map", key), f"field '{value}' is not filled before this step")
            else:  # a sub-flow can't know its user's fields: checked for each flow that uses it
                sub_steps.setdefault(here_key, []).append((join(path, "map", key), value, before))
        missing = sorted(
            k
            for k in accepted
            if (f := doc.fields.get(k)) is not None
            and f.required
            and not f.hidden
            and f.type not in {"info", "computed"}
            and k not in sc.map
        )
        if missing:
            err(join(path, "map"), f"map the required start fields of '{sc.flow}': {missing}")

    def check_step_ref(
        stage: Stage,
        a: StepRef,
        beside: Iterable[Trigger],
        at: str,
        own: Mapping[int, Stage],
        flow: Flow | Subflow,
        entry: Stage | Task,
    ) -> None:
        """#409: a milestone names a task of another of the flow's own stages, and one of its
        outcomes that goes the normal way on (the marker sits on that way). `beside`: what is
        always waited for with it, and the rest of its `any`. `entry`: who waits, the stage or a
        step of it (issue 548), which may name a step of its own stage."""
        if not isinstance(flow, Flow):
            err(at, "a sub-flow's stages wait for whole stages: name the stage, not a step")
            return
        target = next((st for st in own.values() if st.key == a.stage), None)
        if a.stage == stage.key and entry is stage:
            err(join(at, "stage"), "a stage can't wait for a step of its own")
        elif target is None:
            err(join(at, "stage"), f"'{a.stage}' is not one of the flow's own stages")
        elif a.stage in {after_key(x) for x in beside if not isinstance(x, StepRef)}:
            err(at, f"stage '{a.stage}' is in `after` already: name the stage or its step")
        else:
            root = Place(())
            task = next(
                (
                    i
                    for i, _, _ in stage_items(target.tasks, "", root)
                    if isinstance(i, Task) and i.id == a.step
                ),
                None,
            )
            if task is None:
                err(join(at, "step"), f"stage '{a.stage}' has no step '{a.step}'")
            elif task.holds_stage and task.beside:  # issue 775
                err(
                    join(at, "step"),
                    f"the case may go on without '{a.step}', so nothing can wait for the step"
                    " itself: wait for its stage, or take `go_on_without` off the step",
                )
            elif not task.holds_stage:  # issue 507
                err(
                    join(at, "step"),
                    f"step '{a.step}' doesn't hold its stage, so nothing can wait for it: set"
                    " `holds_stage` to true on it, or wait for another step",
                )
            elif isinstance(entry, Task) and task is entry:
                err(join(at, "step"), "a step can't wait for itself")
            elif (
                isinstance(entry, Task)
                and target is stage
                and step_order(stage.tasks, a.step, entry.id) == "apart"
            ):
                err(
                    join(at, "step"),
                    f"'{a.step}' is in another branch of the same decision: only one of the two"
                    " ever runs",
                )
            elif a.outcome is not None:
                out = next((o for o in task.outcomes if o.id == a.outcome), None)
                if out is None:
                    err(join(at, "outcome"), f"step '{a.step}' has no outcome '{a.outcome}'")
                elif out.to is not None:
                    err(
                        join(at, "outcome"),
                        f"outcome '{a.outcome}' goes to '{out.to}', not on its normal way: wait"
                        " for the step it goes to, or for the stage",
                    )

    def check_undoes(stage: Stage, step: str, at: str) -> None:
        """Issue 525: a clean-up step undoes a task of its own stage that can go its normal way on
        (its mark sits there, as a milestone's)."""
        items = (i for i, _, _ in stage_items(stage.tasks, "", Place(())))
        task = next((i for i in items if isinstance(i, Task) and i.id == step), None)
        if task is None:
            err(at, f"stage '{stage.key}' has no step '{step}'")
        elif task.outcomes and all(o.to is not None for o in task.outcomes):
            to = ", ".join(dict.fromkeys(f"'{o.to}'" for o in task.outcomes))
            err(at, f"every button of '{step}' leads elsewhere ({to}): name a step they lead to")

    def check_needed_by(
        stage: Stage, sp: str, keys: list[str], order: dict[str, set[str]], label: str
    ) -> None:
        """Issue 844: an approval names stages that can still be ahead of its own."""
        before = ancestors(order, stage.key)
        for t, tp, _ in stage_tasks(stage, sp):
            for ci, link in enumerate(t.approval.chain if t.approval else []):
                for ni, k in enumerate(link.needed_by):
                    at = join(tp, "approval.chain", ci, "needed_by", ni)
                    if is_cleanup(tp):
                        err(at, "a clean-up step runs as the case closes: no stage waits for it")
                    elif k not in keys:
                        err(at, f"unknown stage '{k}' in {label}")
                    elif k == stage.key:
                        err(at, "this is the approval's own stage: name a later one")
                    elif k in before:
                        err(at, f"stage '{k}' starts before '{stage.key}': name a later one")
                    elif k in link.needed_by[:ni]:
                        err(at, "listed twice")

    def check_not_done_by(flow: Flow | Subflow, fp: str) -> None:
        """Issue 504: a step is kept apart from steps that are surely over when it opens, or their
        doer could still do them after it. One that opens on demand (a watch's, a broadcast) has no
        fixed place, so its order isn't checked."""
        from zm_schema.at_once import surely_over

        mine: list[tuple[str, Task, str, Place]] = []
        known: dict[str, tuple[str, Task, str, Place]] = {}
        for si, s in enumerate(flow.stages):
            sp = join(fp, "stages", si)
            if isinstance(s, Stage):
                mine += [(s.key, t, tp, place) for t, tp, place in stage_tasks(s, sp)]
            elif (sub := doc.subflows.get(s.use)) is not None:
                for ii, inner in enumerate(sub.stages):
                    ip = join("subflows", s.use, "stages", ii)
                    known |= {t.id: (s.key, t, tp, at) for t, tp, at in stage_tasks(inner, ip)}
        for bi, b in enumerate(flow.broadcasts if isinstance(flow, Flow) else []):
            mine.append(("", b.step, join(fp, "broadcasts", bi, "step"), Place(())))
        known |= {x[1].id: x for x in mine}
        if not any(x[1].not_done_by for x in mine):
            return
        over = surely_over(doc, flow, fp)

        def earlier(one: tuple[str, Task, str, Place], other: tuple[str, Task, str, Place]) -> bool:
            (at, _, tp, place), (there, o, op, oplace) = one, other
            if "" in (at, there) or any(p.endswith("then.add_step") for p in (tp, op)):
                return True
            if is_cleanup(tp) != is_cleanup(op):  # a cleanup opens once every other step is gone
                return is_cleanup(tp)
            if (there, op) in over.get((at, tp), ()):
                return True
            # what follows a step that doesn't hold its stage may find it open still (issue 507),
            # and so may what follows one the case may go on without (issue 775)
            return there == at and not o.beside and comes_after(tp, place, op, oplace)

        for one in mine:
            _, t, tp, _ = one
            for i, key in enumerate(t.not_done_by):
                at = join(tp, "not_done_by", i)
                if key == t.id:
                    err(at, "a step can't be kept apart from itself")
                elif (other := known.get(key)) is None:
                    err(at, f"'{key}' is not a step of this flow that a person does")
                elif not earlier(one, other):
                    err(at, f"'{key}' may still be open when '{t.id}' opens, and one person could"
                            f" do both then: name steps that are over by then")  # fmt: skip
                elif isinstance(t.performer, InitiatorPerformer | FieldPerformer) and (
                    t.performer == other[1].performer
                ):
                    err(at, f"'{key}' and '{t.id}' always go to the same person, so nobody could"
                            f" do '{t.id}'")  # fmt: skip

    def check_step_after(
        stage: Stage, t: Task, tp: str, own: Mapping[int, Stage], flow: Flow | Subflow
    ) -> None:
        """Issue 548: a step's own triggers, only where its stage's process can hold the wait."""
        at = join(tp, "after")
        looped = [x for x, _, _ in stage_items(stage.tasks, "", Place(()))]
        looped = [x for b in looped if isinstance(b, ForEachBlock) for x in _walk_steps(b.steps)]
        if not isinstance(flow, Flow):
            err(at, "a step of a sub-flow can't have a trigger of its own")
        elif is_cleanup(tp) or tp.endswith("then.add_step"):
            err(at, "a cleanup step or a watch's step can't have a trigger of its own")
        elif any(x is t for x in looped):
            err(at, "a step in a for-each can't have a trigger of its own: put it on a step"
                    " outside the block")  # fmt: skip
        else:
            for n, a in after_places(t.after):
                if after_reopened(a) not in (None, "keep_going"):  # issue 550
                    err(join(at, *n, "if_reopened"), "a step with a trigger of its own keeps going"
                        " when that is reopened: leave `if_reopened` out, or give the trigger to"
                        " its stage")  # fmt: skip
                if isinstance(a, StepRef):
                    check_step_ref(stage, a, waited_with(t, n[0]), join(at, *n), own, flow, t)
                elif after_key(a) == stage.key:
                    err(join(at, *n), "a step can't wait for its own stage: the stage ends only"
                                      " once the step is done")  # fmt: skip

    def check_side_step(stage: Stage, t: Task, tp: str, flow: Flow | Subflow) -> None:
        """Issue 507: a step that doesn't hold its stage runs in the case's main process, beside
        every stage: it opens and is done, and leads nowhere. So does one the case may go on
        without (issue 775), which its stage waits for until someone says so."""
        at = join(tp, "holds_stage")
        items = list(stage_items(stage.tasks, "", Place(())))
        blocks = [b for b, _, _ in items if isinstance(b, ForEachBlock)]
        what = "a step that doesn't hold its stage"
        if t.go_on_without:
            at, what = join(tp, "go_on_without"), "a step the case may go on without"
            lanes = [lane for b, _, _ in items if isinstance(b, Parallel) for lane in b.lanes]
            if not t.holds_stage:
                err(at, "a step that doesn't hold its stage holds nothing up: leave"
                        " `go_on_without` out")  # fmt: skip
            elif not isinstance(flow, Flow):
                err(at, "a case can't go on without a step of a sub-flow")
            elif not any(len(lane) == 1 and lane[0] is t for lane in lanes) or any(
                x is t for b in blocks for x in _walk_steps(b.steps)
            ):
                err(at, "a case can go on without only the one step of a lane: put the step in a"
                        " parallel block, in a lane of its own")  # fmt: skip
        elif not isinstance(flow, Flow):
            err(at, "a step of a sub-flow always holds its stage")
        elif is_cleanup(tp):
            err(at, "a cleanup step always holds: the case ends once the cleanup is done")
        elif any(x is t for b in blocks for x in _walk_steps(b.steps)):
            err(at, "a step in a for-each always holds its stage: put it outside the block")
        if t.after:
            err(join(tp, "after"), f"{what} can't have a trigger of its own: it opens when the"
                                   " case gets to it")  # fmt: skip
        ends = f"{what} can't end or move {'its stage' if t.holds_stage else 'it'}, or the case: "
        if any(o.to is not None for o in t.outcomes) or t.route:
            err(tp, ends + "take `to` off its buttons, and its routes")
        if t.approval and t.approval.allow_reject:
            err(join(tp, "approval.allow_reject"), ends + "send it back instead of rejecting it")
        if t.approval and t.approval.send_back_to not in (None, t.id, [t.id]):
            err(join(tp, "approval.send_back_to"), ends + "send it back to itself only")
        for where, b in breaches(t):
            if b.do in ("end_stage", "reject_case", "close_case") or b.to is not None:
                err(join(tp, where, "do"), ends + "choose another action for its deadline")

    def check_after(
        entry: Stage | SubflowUse | Task,
        sp: str,
        keys: list[str],
        label: str,
        statuses: set[str] | None,
    ) -> None:
        """The whole stages an entry waits for, and the status its `if_not_met` sets."""
        for at, a in after_places(entry.after):
            if isinstance(a, StepRef):
                if isinstance(entry, SubflowUse):
                    err(join(sp, "after", *at), "a sub-flow waits for whole stages, not a step")
            elif after_key(a) not in keys:
                err(join(sp, "after", *at), f"unknown stage '{after_key(a)}' in {label}")

        def same(x: Trigger) -> tuple[str, ...]:
            return (x.stage, x.step, x.outcome or "") if isinstance(x, StepRef) else (after_key(x),)

        always = {same(a) for a in entry.after if not isinstance(a, AnyTrigger)}
        for ai, a in enumerate(entry.after):  # issue 547: one met twice would count twice
            seen = set(always)
            for n, x in enumerate(a.any if isinstance(a, AnyTrigger) else []):
                if same(x) in seen:
                    msg = f"'{after_words(x)}' is in `after` already: name it once"
                    err(join(sp, "after", ai, "any", n), msg)
                seen.add(same(x))
        if isinstance(entry.if_not_met, NotMetReject):
            check_text(entry.if_not_met.reason, join(sp, "if_not_met.reason"))
            check_status(entry.if_not_met.sets_status, statuses, join(sp, "if_not_met.sets_status"))

    def check_start_rules(flow: Flow, fp: str, tasks: set[str]) -> None:
        """#394: a rule opens a broadcast's step, or a stage of the flow's own with an `after`
        of plain stages and no `run_if` (it starts at a gate of its own); who exists; `when`
        reads fields only; `while_pending` names tasks someone can have open on a case of the
        flow (`tasks`: its stages' tasks, those its watches add and its cleanup steps, and its
        broadcasts' steps); `where` and `max_open` are a step's."""
        keys: set[str] = set()
        stages = {st.key: st for st in flow.stages}
        broadcasts = {b.key for b in flow.broadcasts}
        for ri, r in enumerate(flow.start_rules):
            rp = join(fp, "start_rules", ri)
            check_text(r.label, join(rp, "label"))
            if r.key in keys:
                err(join(rp, "key"), f"start rule key '{r.key}' already used in this flow")
            keys.add(r.key)
            if isinstance(r.opens, OpensStep):
                if r.opens.step not in broadcasts:
                    err(join(rp, "opens.step"), f"'{r.opens.step}' is not a broadcast of the flow")
            else:
                at, st = join(rp, "opens.stage"), stages.get(r.opens.stage)
                if not isinstance(st, Stage):
                    err(at, f"'{r.opens.stage}' is not one of the flow's own stages")
                elif not st.after:
                    err(at, f"stage '{st.key}' has no `after`: it starts with the case already")
                elif st.run_if is not None:
                    err(at, f"stage '{st.key}' has a run_if: a stage that may be skipped can't"
                            " start early")  # fmt: skip
                elif any(map(after_step, after_triggers(st.after))):
                    err(at, f"stage '{st.key}' waits for a step (a milestone): it has a gate of"
                            " its own and can't start early")  # fmt: skip
                elif bad := [
                    k for k in after_keys(st.after) if not isinstance(stages.get(k), Stage)
                ]:
                    err(at, f"stage '{st.key}' runs after sub-flow {bad[0]!r}: it can't start"
                            " early")  # fmt: skip
                elif [x for x in flow.start_rules[:ri] if x.opens == r.opens]:
                    err(at, f"another start rule already opens stage '{st.key}'")
                for name in ("where", "max_open"):
                    if getattr(r, name) is not None:
                        err(join(rp, name), "only a step's start rule takes it")
            for wi, perf in enumerate(r.who):
                check_performer(perf, join(rp, "who", wi))
            if r.when is not None:
                if any(not isinstance(x, FieldLeaf) for x in leaves(r.when)):
                    err(join(rp, "when"), "a start rule reads only fields: no outcome or stage")
                else:
                    check_rule(r.when, join(rp, "when"), set(doc.fields), set())
            for pi, task in enumerate(r.while_pending):
                if task not in tasks:
                    err(join(rp, "while_pending", pi), f"'{task}' is not a task of the flow")

    def check_archive(flow: Flow, fp: str) -> None:
        """Issue 555: `when` reads fields only, and an archived case can always be brought back."""
        controls = flow.controls
        for kind in ("archive", "restore"):
            control = getattr(controls, kind, None)
            if control is None or control.when is None:
                continue
            at = join(fp, "controls", kind, "when")
            if any(not isinstance(x, FieldLeaf) for x in leaves(control.when)):
                err(at, "this rule reads only fields: no outcome or stage")
            else:
                check_rule(control.when, at, set(doc.fields), set())
        if controls and controls.restore and not (controls.restore.who or controls.restore.admins):
            err(join(fp, "controls.restore.who"), "name who may bring an archived case back")
        if controls and controls.junk and not (controls.junk.who or controls.junk.admins):
            # the same people take it out again (issue 556)
            err(join(fp, "controls.junk.who"), "name who may move a case to Junk")

    def check_step_policy(flow: Flow, policy: ReassignPolicy, at: str) -> None:
        """Who may see, take, reassign and release a step (issue 501): each entry names a level or
        a role that exists and may act, its condition reads only fields, and each exception names
        a stage or a step of the flow, once."""

        def check_by(by: object, path: str) -> None:
            for ei, entry in enumerate(by if isinstance(by, list) else []):
                ep = join(path, ei)
                check_performer(entry, ep)
                if entry.when is None:
                    continue
                if any(not isinstance(x, FieldLeaf) for x in leaves(entry.when)):
                    err(join(ep, "when"), "a policy reads only fields: no outcome or stage")
                else:
                    check_rule(entry.when, join(ep, "when"), set(doc.fields), set())
                    no_today(entry.when, join(ep, "when"), WHO)

        check_by(policy.by, join(at, "by"))
        stages = flat_stage_models(doc, flow)
        steps = {t.id: t for st in stages for t, _, _ in stage_tasks(st, "")}
        steps |= {b.step.id: b.step for b in flow.broadcasts}
        seen: set[tuple[str | None, str | None, str | None]] = set()
        for xi, x in enumerate(policy.exceptions):
            xp = join(at, "exceptions", xi)
            if x.stage is None and x.step is None and x.only is None:
                err(xp, "an exception names a stage or a step, or `only` approvals or work")
            if x.stage is not None and x.step is not None:
                err(join(xp, "stage"), "a step has its stage already: give only one of them")
            if x.stage is not None and x.stage not in {st.key for st in stages}:
                err(join(xp, "stage"), f"unknown stage '{x.stage}'")
            if x.step is not None and x.step not in steps:
                err(join(xp, "step"), f"'{x.step}' is not a task of the flow")
            elif x.step is not None and x.only == "approvals" and not steps[x.step].approval:
                err(join(xp, "only"), f"task '{x.step}' has no approval")
            if (x.stage, x.step, x.only) in seen:
                err(xp, "another exception already covers exactly this")
            seen.add((x.stage, x.step, x.only))
            check_by(x.by, join(xp, "by"))

    def check_extend_by(flow: Flow, policy: ExtendPolicy, at: str) -> None:
        """Who may give more time (issue 720): levels and roles that exist, each able to give more
        days than the one before, and exceptions for a stage or a step of the flow, once each."""

        def check_rungs(rungs: list[ExtendRung], path: str) -> None:
            for ri, rung in enumerate(rungs):
                if not isinstance(rung.who, str):
                    check_performer(rung.who, join(path, ri, "who"))
                if rung.max_days is None and ri < len(rungs) - 1:
                    err(join(path, ri), "only the last one may have no limit: give `max_days`")
                before = rungs[ri - 1].max_days if ri else None
                if before and rung.max_days is not None and rung.max_days <= before:
                    err(join(path, ri, "max_days"), f"more than the one before ({before}) can give")

        check_rungs(policy.rungs, join(at, "rungs"))
        stages = flat_stage_models(doc, flow)
        known = {"stage": {s.key for s in stages}, "step": set[str]()}
        known["step"] = {t.id for s in stages for t, _, _ in stage_tasks(s, "")}
        seen: set[tuple[str | None, str | None]] = set()
        for xi, x in enumerate(policy.exceptions):
            xp = join(at, "exceptions", xi)
            if (x.stage is None) == (x.step is None):
                err(xp, "an exception names a stage or a step: one of them")
            for kind, name in (("stage", x.stage), ("step", x.step)):
                if name is not None and name not in known[kind]:
                    err(join(xp, kind), f"'{name}' is not a {kind} of the flow")
            if (x.stage, x.step) in seen:
                err(xp, "another exception already covers exactly this")
            seen.add((x.stage, x.step))
            check_rungs(x.rungs, join(xp, "rungs"))

    def check_correct_by(flow: Flow, at: str) -> None:
        """Each entry names a level or a role that may act, and `only` (issue 476) fields, forms and
        departments that reach a field a form of the flow holds."""
        for ei, entry in enumerate(flow.correct_by or []):
            check_performer(entry, join(at, ei))
            if entry.only is None:
                continue
            only = entry.only.model_dump()
            if not any(only.values()):
                err(join(at, ei, "only"), "name a field, a form or a department")
            whole = doc.model_dump(by_alias=True, include={"subflows", "forms"})
            mine = flow.model_dump(by_alias=True)
            for kind, names in only.items():
                for ni, name in enumerate(names):
                    if not reached(whole, mine, {kind: [name]}):
                        why = f"no form of flow '{flow.key}' {CORRECT_WHY[kind].format(name)}"
                        err(join(at, ei, "only", kind, ni), why)

    def check_broadcasts(flow: Flow, fp: str, own: set[str], start_fields: set[str]) -> None:
        """Issue 248: a broadcast's step opens at any moment its stage runs, in a sequence of its
        own: it reads only the start form's fields, and it can't jump, route, skip or need an
        approval."""
        keys: set[str] = set()
        for bi, b in enumerate(flow.broadcasts):
            bp = join(fp, "broadcasts", bi)
            check_text(b.label, join(bp, "label"))
            if b.key in keys:
                err(join(bp, "key"), f"broadcast key '{b.key}' already used in this flow")
            keys.add(b.key)
            for si, st in enumerate(b.stages):
                if st not in own:
                    err(join(bp, "stages", si), f"'{st}' is not one of the flow's own stages")
                elif st in b.stages[:si]:
                    err(join(bp, "stages", si), "listed twice")
            t, tp = b.step, join(bp, "step")
            check_text(t.name, join(tp, "name"))
            if not isinstance(t.performer, LevelPerformer | RolePerformer):
                err(
                    join(tp, "performer"),
                    "a broadcast step is done by a department level or a role",
                )
            else:
                check_performer(t.performer, join(tp, "performer"))
            check_form(t.form, join(tp, "form"))
            for name in ("approval", "skip_if", "sla", "sets_status", "after"):
                if getattr(t, name):
                    err(join(tp, name), f"a broadcast step takes no {name}")
            if t.route:
                err(join(tp, "route"), "a broadcast step takes no route")
            if not t.holds_stage:
                err(join(tp, "holds_stage"), "a broadcast step always holds its stage")
            if t.go_on_without:
                err(join(tp, "go_on_without"), "a case can't go on without a broadcast step")
            for oi, o in enumerate(t.outcomes):
                if o.to is not None or o.sets_status is not None:
                    err(
                        join(tp, "outcomes", oi),
                        "a broadcast step's outcome can't jump or set a status",
                    )
            for shi, key in enumerate(t.show):
                if key not in start_fields:
                    err(join(tp, "show", shi), f"field '{key}' is not on the start form")
            if t.id.startswith(BROADCAST_PREFIX) or t.id.startswith(ESCALATE_NODE):
                err(join(tp, "id"), "'zm_bc__' and 'zm_escalate' are reserved")
            if t.id in task_seen:
                err(join(tp, "id"), f"task id '{t.id}' already used at {task_seen[t.id]}")
            else:
                task_seen[t.id] = join(tp, "id")

    # ── flows ──
    fillable: set[str] = set()
    """Issue 483: what the flow's stages may fill at some time."""
    passed: dict[str, tuple[set[str], set[str]]] = {}
    """What is filled and decided once each step has gone on (issue 483)."""
    flow_keys: set[str] = set()
    task_seen: dict[str, str] = {}
    asking: dict[str, str] = {}
    """Each node the compiler adds for a rule step whose table asks someone (issue 498) → the
    step's id: the ask's task and form, and the gateway before it."""
    stage_keys_all: set[str] = set()
    sub_filled: dict[str, set[str]] = {}
    sub_tasks: dict[str, set[str]] = {}  # a sub-flow's task ids: decided once its use is done
    units: list[tuple[str, str | int, Flow | Subflow]] = [
        ("subflows", k, sub) for k, sub in doc.subflows.items()
    ] + [("flows", fi, flow) for fi, flow in enumerate(doc.flows)]
    for unit, ref, flow in units:
        fp = join(unit, ref)
        if isinstance(flow, Flow):
            label = f"flow '{flow.key}'"
            if flow.key in flow_keys:
                err(join(fp, "key"), f"duplicate flow key '{flow.key}'")
            flow_keys.add(flow.key)
            if flow.key == "sub" or flow.key.startswith("sub__"):
                err(
                    join(fp, "key"),
                    "'sub' and keys starting 'sub__' are reserved for sub-flow processes",
                )
            for pi, perf in enumerate(flow.start.performers):
                check_performer(perf, join(fp, "start.performers", pi))
            for ri, perf in enumerate(flow.repair_by or []):  # #511: levels or roles
                check_performer(perf, join(fp, "repair_by", ri))
            if rules:
                check_correct_by(flow, join(fp, "correct_by"))
            for kind, control in (
                ("withdraw", flow.controls.withdraw if flow.controls else None),
                ("hold", flow.controls.hold if flow.controls else None),
                ("close", flow.controls.close if flow.controls else None),
                ("archive", flow.controls.archive if flow.controls else None),
                ("restore", flow.controls.restore if flow.controls else None),
                ("junk", flow.controls.junk if flow.controls else None),
                ("delete", flow.controls.delete if flow.controls else None),
            ):
                for wi, perf in enumerate(control.who if control else []):
                    check_performer(perf, join(fp, "controls", kind, "who", wi))
            held = flow.controls.hold if flow.controls else None
            for wi, perf in enumerate((held and held.extend_by) or []):  # issue 720
                check_performer(perf, join(fp, "controls.hold.extend_by", wi))
            for vi, seen_by in enumerate(flow.taken_visible_to or []):  # issue 500
                if seen_by in (flow.taken_visible_to or [])[:vi]:
                    err(join(fp, "taken_visible_to", vi), "listed twice")
            check_archive(flow, fp)
            for ei, to in enumerate(flow.escalate_to or []):  # issue 248
                if isinstance(to, DeptLevel):
                    check_dept_level(to, join(fp, "escalate_to", ei))
                elif isinstance(to, RolePerformer):
                    check_performer(to, join(fp, "escalate_to", ei))
                if to in (flow.escalate_to or [])[:ei]:
                    err(join(fp, "escalate_to", ei), "listed twice")
            if rules and flow.escalate_action != "note" and not flow.escalate_to:  # issue 506
                err(
                    join(fp, "escalate_action"),
                    "nobody can escalate a step of this flow by hand: set escalate_to too",
                )
            start_fields = check_form(flow.start.form, join(fp, "start.form"))
            status_keys = check_statuses_and_notify(flow, fp)
        else:
            label = f"sub-flow '{ref}'"
            start_fields = set()
            # a shared sub-flow may only set what every flow using it defines (#231); one no flow
            # uses yet is not checked (removing the last flow that used it can't leave an error)
            users = [f.statuses for f in doc.flows if any(_uses(f, ref))]
            status_keys = set.intersection(*({s.key for s in x} for x in users)) if users else None

        own = [(si, st) for si, st in enumerate(flow.stages) if isinstance(st, Stage)]
        real_keys = {st.key for _, st in own}
        uses = [(si, u) for si, u in enumerate(flow.stages) if isinstance(u, SubflowUse)]
        # keys the flow's stages may name in `after`: its stages and its sub-flow uses
        keys = [st.key for _, st in own] + [u.key for _, u in uses]
        stage_keys_all.update(keys)
        # after expansion every key is one process name part (`call_<k>`, `m_<k>`): unique
        seen_keys: set[str] = set()
        for si, st in own:
            if st.key in seen_keys:
                err(
                    join(fp, "stages", si, "key"),
                    f"duplicate stage key '{st.key}' in {label}",
                )
            seen_keys.add(st.key)
        used_subflows: set[str] = set()
        for si, u in uses:
            sp = join(fp, "stages", si)
            if u.key in seen_keys:
                err(join(sp, "key"), f"duplicate stage key '{u.key}' in {label}")
            seen_keys.add(u.key)
            sub = doc.subflows.get(u.use)
            if sub is None:
                err(join(sp, "use"), f"unknown sub-flow '{u.use}'")
            elif u.use in used_subflows:
                err(join(sp, "use"), f"sub-flow '{u.use}' is used twice in {label}")
            else:
                used_subflows.add(u.use)
                if isinstance(flow, Flow):  # a sub-flow's relative approvers read this flow's start
                    for inner_stage in sub.stages:
                        for t, _, _ in stage_tasks(inner_stage, ""):
                            for step in t.approval.chain if t.approval else []:
                                if isinstance(step.approver, RelativeApprover):
                                    check_relative(step.approver, join(sp, "use"), flow)
                for inner in sub.stages:
                    stage_keys_all.add(inner.key)
                    if inner.key in seen_keys:
                        err(
                            join(sp, "use"),
                            f"stage '{inner.key}' of sub-flow '{u.use}' clashes with a stage "
                            f"key in {label}",
                        )
                    seen_keys.add(inner.key)
            check_after(u, sp, keys, label, status_keys)
        filled_by_stage: dict[str, set[str]] = {
            u.key: sub_filled.get(u.use, set()) for _, u in uses
        }
        tasks_by_stage: dict[str, set[str]] = {u.key: sub_tasks.get(u.use, set()) for _, u in uses}
        for si, stage in own:
            sp = join(fp, "stages", si)
            if stage.department not in levels:
                err(join(sp, "department"), f"unknown department '{stage.department}'")
            for at, a in after_places(stage.after):
                if isinstance(a, StepRef):
                    beside = waited_with(stage, at[0])
                    check_step_ref(stage, a, beside, join(sp, "after", *at), dict(own), flow, stage)
            check_after(stage, sp, keys, label, status_keys)
            if not isinstance(flow, Flow):
                for at, a in after_places(stage.after):
                    if after_reopened(a):
                        msg = "a repair can't move back inside a sub-flow: leave `if_reopened` out"
                        err(join(sp, "after", *at, "if_reopened"), msg)
            if stage.sets_status is not None:
                check_status(stage.sets_status.start, status_keys, join(sp, "sets_status.start"))
                check_status(stage.sets_status.end, status_keys, join(sp, "sets_status.end"))
            starts: set[str] = set()
            # ids of tasks and steps share one namespace (a step's `<id>_result` is a variable too)
            for item, ip, _ in stage_items(stage.tasks, join(sp, "tasks"), Place(())):
                if isinstance(item, StartCaseStep):
                    check_text(item.name, join(ip, "name"))
                    tasks_by_stage.setdefault(stage.key, set()).add(item.id)
                    starts.add(item.id)
                    if item.id in all_stage_keys:  # #216: a stage sets `<stage>_result` too
                        err(
                            join(ip, "id"),
                            f"'{item.id}' is a stage key too: both would set {item.id}_result",
                        )
                if isinstance(item, RuleStep):
                    check_text(item.name, join(ip, "name"))
                    starts.add(item.id)
                    tasks_by_stage.setdefault(stage.key, set()).add(f"rule:{item.rule}")
                    if item.rule not in doc.rules:
                        err(join(ip, "rule"), f"unknown rule table '{item.rule}'")
                    else:
                        if doc.rules[item.rule].ask is not None:
                            asking |= {f"{item.id}__ask": item.id, f"{item.id}_gw": item.id}
                        if doc.rules[item.rule].into is not None:
                            asking[f"{item.id}__fill"] = item.id
                if isinstance(item, WaitStep):  # issue 220: its id names its timer event
                    check_text(item.name, join(ip, "name"))
                    starts.add(item.id)
                    if item.wait.event is not None and item.wait.event not in event_keys:
                        err(join(ip, "wait.event"), f"unknown event '{item.wait.event}'")
                if isinstance(item, IntegrationStep):
                    check_text(item.name, join(ip, "name"))
                    starts.add(item.id)
                if isinstance(item, Task | StartCaseStep | RuleStep | WaitStep | IntegrationStep):
                    if WATCH_PREFIX in item.id:  # a watch's node ids are `watch__<key>…`
                        err(join(ip, "id"), f"'{WATCH_PREFIX}' is reserved for watch rules")
                    if rules and ASK.search(item.id.removesuffix("__ask")):  # that one: `asking`
                        err(
                            join(ip, "id"),
                            "'__ask<n>_' is reserved for the steps that ask a person",
                        )
                    if item.id in task_seen:
                        err(
                            join(ip, "id"),
                            f"task id '{item.id}' already used at {task_seen[item.id]}",
                        )
                    else:
                        task_seen[item.id] = join(ip, "id")
            if stage.cleanup and not isinstance(flow, Flow):
                err(
                    join(sp, "cleanup"),
                    "a sub-flow's stage can't have cleanup: the engine can't undo work through "
                    "the sub-flow's call. Add it to the flow's own stages",
                )
            for t, tp, _ in [*watch_steps(stage, sp), *cleanup_steps(stage, sp)]:
                if WATCH_PREFIX in t.id:
                    err(join(tp, "id"), f"'{WATCH_PREFIX}' is reserved for watch rules")
                if rules and ASK.search(t.id.removesuffix("__ask")):  # that one: `asking`
                    err(join(tp, "id"), "'__ask<n>_' is reserved for the steps that ask a person")
                if t.id in task_seen:
                    err(join(tp, "id"), f"task id '{t.id}' already used at {task_seen[t.id]}")
                else:
                    task_seen[t.id] = join(tp, "id")
            for ci, c in enumerate(stage.cleanup):
                if c.undoes is not None:
                    check_undoes(stage, c.undoes, join(sp, "cleanup", ci, "undoes"))
            tasks = list(stage_tasks(stage, sp))
            in_stage = {t.id: place for t, _, place in tasks}
            step_ids = set(in_stage) | starts
            block_keys: dict[str, str] = {}
            for item, ip, _ in stage_items(stage.tasks, join(sp, "tasks"), Place(())):
                if isinstance(item, Parallel | Decision | ForEachBlock):
                    # a block's key names its gateways in the stage's process, beside the tasks
                    if item.key in block_keys or item.key in step_ids:
                        err(join(ip, "key"), f"'{item.key}' is already a step or block here")
                    elif clashes_with_node_ids(item.key, step_ids):
                        err(
                            join(ip, "key"),
                            f"'{item.key}' is reserved: the compiler uses that name for its own "
                            "nodes. Pick another key",
                        )
                    block_keys.setdefault(item.key, ip)
            where_is = {t.id: (path, place) for t, path, place in tasks}
            sides = {t.id for t, _, _ in tasks if not t.holds_stage}
            answered = {t.id for t, _, _ in tasks if any(b.do == "outcome" for _, b in breaches(t))}

            def check_round(to: str, path: str, answered: set[str] = answered) -> None:
                """Issue 516: nobody does either step, so a past due date would go round at once."""
                if to in answered:
                    err(path, f"goes back to '{to}', which its own deadline answers: the case could"
                              " go round for ever")  # fmt: skip

            root = join(sp, "tasks")
            for item, ip, place in stage_items(stage.tasks, root, Place((root,))):
                on, at = None, join(ip, "wait.on_timeout.to")
                if isinstance(item, WaitStep):
                    on = item.wait.on_timeout
                elif isinstance(item, IntegrationStep):  # #245
                    on, at = item.integration.on_error, join(ip, "integration.on_error.to")
                if isinstance(on, TimeoutTo):  # issue 244: as a route's `to`
                    if on.to not in in_stage:
                        err(at, f"'{on.to}' is not a task in stage '{stage.key}'")
                    elif not place.reaches(in_stage[on.to]):
                        err(at, f"'{on.to}' is in another lane or branch: it can't be reached here")
                    elif on.to in sides:
                        err(at, f"'{on.to}' {NO_WAY_TO}")
                    if on.to in where_is and comes_after(ip, place, *where_is[on.to]):
                        check_round(on.to, at)
            for t, tp, place in tasks:
                check_text(t.name, join(tp, "name"))
                check_status(t.sets_status, status_keys, join(tp, "sets_status"))
                if t.after:
                    check_step_after(stage, t, tp, dict(own), flow)
                    check_after(t, tp, keys, label, status_keys)
                for gi, perf in enumerate(t.go_on_without):
                    check_performer(perf, join(tp, "go_on_without", gi))
                if t.beside:
                    check_side_step(stage, t, tp, flow)
                if t.holds_stage and t.at_stage_end != "stay_open":
                    err(join(tp, "at_stage_end"), "only a step with `holds_stage: false` takes it")
                for oi, o in enumerate(t.outcomes):
                    check_status(
                        o.sets_status, status_keys, join(tp, "outcomes", oi, "sets_status")
                    )
                if t.approval and t.approval.sets_status is not None:
                    for name in ("approved", "rejected", "sent_back"):
                        at = join(tp, "approval.sets_status", name)
                        check_status(getattr(t.approval.sets_status, name), status_keys, at)
                check_performer(t.performer, join(tp, "performer"))
                filled = check_form(t.form, join(tp, "form"))
                # a watch's step may never run (issue 249), nor a cleanup step (issue 247); a side
                # step may still be open (issue 507)
                if not tp.endswith("then.add_step") and not is_cleanup(tp) and t.holds_stage:
                    filled_by_stage.setdefault(stage.key, set()).update(filled)
                    tasks_by_stage.setdefault(stage.key, set()).add(t.id)

                # an id is the outcome's XOR condition: a repeat could never be taken
                outcome_ids: set[str] = set()
                for oi, o in enumerate(t.outcomes):
                    if o.id in outcome_ids:
                        err(join(tp, "outcomes", oi, "id"), f"duplicate outcome id '{o.id}'")
                    outcome_ids.add(o.id)
                    if o.reject_reasons and o.to != "@reject":
                        err(
                            join(tp, "outcomes", oi, "reject_reasons"),
                            "reasons need `to: @reject`: only a rejection takes one",
                        )
                    check_reasons(o.reject_reasons, join(tp, "outcomes", oi, "reject_reasons"))

                targets = [
                    (o.to, join(tp, "outcomes", oi, "to")) for oi, o in enumerate(t.outcomes)
                ]
                targets += [(r.to, join(tp, "route", ri, "to")) for ri, r in enumerate(t.route)]
                may_end = {p for _, p in targets}  # what may go to an ending
                for ri, r in enumerate(t.route):  # issue 496
                    if r.sets_status is not None:  # issue 495
                        at = join(tp, "route", ri, "sets_status")
                        check_status(r.sets_status, status_keys, at)
                        if r.to not in ENDS_CASE:
                            err(at, "a route sets a status only with `to: @reject` or `@close`")
                    if r.outcome is not None:
                        if r.outcome not in outcome_ids:
                            err(
                                join(tp, "route", ri, "outcome"),
                                f"'{r.outcome}' is not an outcome of this task",
                            )
                        # issue 552: what it asks for and the history record a rejection
                        elif any(o.id == r.outcome and o.to == "@reject" for o in t.outcomes):
                            err(
                                join(tp, "route", ri, "outcome"),
                                f"'{r.outcome}' always rejects the case, so no route can follow it",
                            )
                    elif outcome_ids and rules:  # a live release ran with it ignored
                        ids = ", ".join(o.id for o in t.outcomes)
                        err(
                            join(tp, "route", ri),
                            "a task with decision buttons needs each route to say which button it"
                            f" follows: set its `outcome` to one of {ids}, or remove the route",
                        )
                if t.approval and t.approval.send_back_to is not None:
                    back = t.approval.send_back_to
                    if isinstance(back, str):
                        targets.append((back, join(tp, "approval.send_back_to")))
                    else:  # several targets, the approver's choice (#52)
                        if not back:
                            err(join(tp, "approval.send_back_to"), "list at least one task")
                        for bi, b in enumerate(back):
                            at_b = join(tp, "approval.send_back_to", bi)
                            if back.index(b) != bi:
                                err(at_b, f"'{b}' is listed twice")
                            # each becomes the outcome id `send_back__<task>`, an Id (64 at most)
                            if len(b) > 64 - len("send_back__"):
                                err(
                                    at_b,
                                    f"'{b}' is too long to send back to: 53 characters at most",
                                )
                            targets.append((b, at_b))
                on_reject = t.approval.on_reject if t.approval else None
                # the default says nothing: only a choice of its own needs the reject
                chosen = on_reject == "end_stage" or isinstance(on_reject, RejectTo)
                if chosen and t.approval and not t.approval.allow_reject:
                    err(join(tp, "approval.on_reject"), "on_reject needs allow_reject")
                if isinstance(on_reject, RejectTo):  # a rework loop, as a send-back (#216)
                    targets.append((on_reject.to, join(tp, "approval.on_reject.to")))
                if t.approval and t.approval.reject_reasons:
                    reasons = t.approval.reject_reasons
                    if not t.approval.allow_reject:
                        err(join(tp, "approval.reject_reasons"), "reasons need allow_reject")
                    check_reasons(reasons, join(tp, "approval.reject_reasons"))
                late = breaches(t)
                for where, b in late:  # issue 516
                    check_status(b.sets_status, status_keys, join(tp, where, "sets_status"))
                    if b.to is not None:
                        targets.append((b.to, join(tp, where, "to")))
                        if b.to in where_is and not comes_after(tp, place, *where_is[b.to]):
                            err(join(tp, where, "to"), f"'{b.to}' isn't before this step")
                    for to in _late_back(t, where, b):
                        check_round(to, join(tp, where))
                    if b.do == "outcome":
                        ways = [o.to for o in t.outcomes if o.id == b.outcome]
                        ways += [r.to for r in t.route if r.outcome == b.outcome]
                        if any(to == t.id or (to in where_is and
                               comes_after(tp, place, *where_is[to])) for to in ways):  # fmt: skip
                            err(
                                join(tp, where, "outcome"),
                                f"'{b.outcome}' goes back to an earlier step: use do: send_back",
                            )
                if tp.endswith("then.add_step"):
                    if (
                        any(to == "@end" for to, _ in targets)
                        or on_reject == "end_stage"
                        or any(b.do == "end_stage" for _, b in late)
                    ):
                        err(tp, "A watch's step can't end the stage: it runs beside it")
                if is_cleanup(tp) and (
                    any(to in TERMINALS for to, _ in targets)
                    or (t.approval is not None and t.approval.allow_reject)
                    or any(b.do in ("end_stage", "reject_case", "close_case") for _, b in late)
                ):
                    err(
                        tp,
                        "A cleanup step can't close the case or end a stage: it runs as the "
                        "case closes (its approval needs allow_reject: false)",
                    )
                for to, path in targets:
                    if to == "@end" and path in may_end and place.lane > 0:
                        err(
                            path,
                            "A step inside parallel lanes or a for-each can't end the stage: "
                            "its other lanes or items would wait forever",
                        )
                    if to is None or (to in TERMINALS and path in may_end):
                        continue
                    if to not in in_stage:
                        err(path, f"'{to}' is not a task in stage '{stage.key}'")
                    elif not place.reaches(in_stage[to]):
                        # #215: into a block, or out of a lane, a token would be lost or left
                        # waiting
                        err(path, f"'{to}' is in another lane or branch: it can't be reached here")
                    elif to in sides and to != t.id:
                        err(path, f"'{to}' {NO_WAY_TO}")
                if t.approval:
                    # issue 503
                    check_approver(
                        t.approval.if_all_barred, join(tp, "approval.if_all_barred"), flow
                    )
                    for ci, step in enumerate(t.approval.chain):
                        at = join(tp, "approval.chain", ci, "approver")
                        check_approver(step.approver, at, flow)
                        check_mode(step, join(tp, "approval.chain", ci))
                        held = check_approval_form(t, step, join(tp, "approval.chain", ci))
                        if t.id in tasks_by_stage.get(stage.key, ()):
                            filled_by_stage[stage.key] |= held

        # stage order: no cycles
        order = {
            s.key: set(after_keys(s.after)) & set(keys) for s in flow.stages if isinstance(s, Stage)
        }
        order |= {u.key: set(after_keys(u.after)) & set(keys) for _, u in uses}
        graph = fill_graph(flow.stages, order)
        pending = {k: set(v) for k, v in order.items()}
        while pending:
            ready = [k for k, deps in pending.items() if not deps]
            if not ready:
                err(join(fp, "stages"), f"stage order has a cycle among {sorted(pending)}")
                break
            for k in ready:
                del pending[k]
            for deps in pending.values():
                deps.difference_update(ready)
        for si, stage in own:
            check_needed_by(stage, join(fp, "stages", si), keys, order, label)
        check_not_done_by(flow, fp)
        if not pending and (loop := trigger_loop(flow.stages)):
            err(join(fp, "stages"), f"these wait for each other in a loop: {', '.join(loop)}")

        # `show` and rules: only fields filled earlier (start form, ancestor stages, earlier tasks
        # here; a route runs after its task, so its own form too) and outcomes decided earlier
        def check_pick_regions(
            form: str | None,
            known: set[str],
            mine: set[str],
            here: Flow | Subflow = flow,
            here_key: str = str(ref),
        ) -> None:
            """Issue 508: a person field limited to the case's region is filled once the region
            is known: before that its entry matches nobody."""
            for key in sorted(form_fields.get(form or "", set()) & doc.fields.keys()):
                rule = doc.fields[key].pick_from
                for i, one in enumerate(picks.entries(rule) if not doc.fields[key].hidden else []):
                    read = getattr(one, "region_from", None)
                    if read not in doc.fields or read == key:
                        continue  # unset, or `check_pick` has said so
                    at = join("fields", key, "pick_from", *([i] if isinstance(rule, list) else []))
                    at = join(at, "region_from")
                    if read in each_filled and read not in mine:
                        msg = f"'{read}' {EACH_WHY}: it can't limit who is picked"
                    elif read in known:
                        continue
                    elif not isinstance(here, Flow):  # its callers may have filled it
                        sub_steps.setdefault(here_key, []).append((at, read, known))
                        continue
                    else:
                        msg = (
                            f"'{read}' is not filled on form '{form}' or before it, so nobody"
                            " could be picked there: ask for it first"
                        )
                    if (at, msg) not in picks_said:  # several steps may use one form
                        picks_said.add((at, msg))
                        err(at, msg)

        def check_taken(
            form: str | None,
            known: set[str],
            here: Flow | Subflow = flow,
            here_key: str = str(ref),
        ) -> None:
            """Issue 475: what the form's fields take from others (a formula's, a starting value, a
            limit) is on it, or filled by an earlier step."""
            mine = form_fields.get(form or "", set())
            for name in sorted(mine):
                fd = doc.fields.get(name)
                for how, read in taken_from(fd) if fd is not None and not fd.hidden else []:
                    at = join("forms", form or "")
                    if read not in doc.fields or (how != STARTS and read in mine):
                        continue  # reported on the field, or read from this form
                    if read in mine:
                        msg = (
                            f"'{name}' starts from '{read}', which is on this form too: it would"
                            " open with the value from before this step"
                        )
                    elif read in each_filled:
                        msg = f"{how} '{name}' reads '{read}': it {EACH_WHY}"
                    elif read in known:
                        continue
                    elif not isinstance(here, Flow):  # its callers may fill it
                        sub_steps.setdefault(here_key, []).append((at, read, known))
                        continue
                    else:
                        msg = (
                            f"{how} '{name}' reads '{read}', which this form doesn't place and no"
                            " earlier step fills"
                        )
                    if (at, msg) not in picks_said:  # several steps may use one form
                        picks_said.add((at, msg))
                        err(at, msg)

        if isinstance(flow, Flow):
            check_pick_regions(flow.start.form, start_fields, start_fields)
            check_taken(flow.start.form, set())

        def check_documents(key: str, t: Task, at: str, before: set[str]) -> None:
            """Issue 557: the list that says which documents a step asks for."""
            f = doc.fields.get(key)
            if f is None or f.type != "multi_select" or f.options_from is not None:
                err(at, f"'{key}' is not a multi_select field with its own options")
                return
            if key in each_filled:
                err(at, f"'{key}' {EACH_WHY}")
            elif key not in before:
                err(at, f"field '{key}' is not filled by an earlier step")
            asks = form_fields.get(t.form or "", set())
            for o in f.options or []:
                doc_field = doc.fields.get(o.id)
                if o.id not in asks or doc_field is None or doc_field.type != "document":
                    err(at, f"option '{o.id}' of '{key}' is not a document field on this form")

        def check_task(t: Task, tp: str, before: set[str], decided: set[str]) -> set[str]:
            """Checks one task's `show` and rules; returns the fields its forms fill."""
            if known is not None:
                known[tp] = set(before)
            for shi, key in enumerate(t.show):
                if key not in doc.fields:
                    err(join(tp, "show", shi), f"unknown field '{key}'")
                elif key in each_filled:
                    err(join(tp, "show", shi), f"'{key}' {EACH_WHY}: show it after the block")
                elif key not in before and key not in t.show_unfilled:
                    hint = ": list it in `show_unfilled` too to show it as not filled yet"
                    err(
                        join(tp, "show", shi),
                        f"field '{key}' is not filled by an earlier step"
                        + (hint if key in fillable else ""),
                    )
                elif key not in before | fillable:
                    err(join(tp, "show", shi), f"no step of the flow fills field '{key}'")
            for ui, key in enumerate(t.show_unfilled):
                if key not in t.show:
                    err(join(tp, "show_unfilled", ui), f"'{key}' is not in `show`")
            if (key := t.documents_from) is not None:
                check_documents(key, t, join(tp, "documents_from"), before)
            assignees = [(join(tp, "performer"), t.performer)] + [
                (join(tp, "approval.chain", ci, "approver"), step.approver)
                for ci, step in enumerate(t.approval.chain if t.approval else [])
            ]
            for at, who in assignees:
                for attr in ("from_field", "people_from_field"):
                    read = getattr(who, attr, None)
                    if rules and read in each_filled:
                        err(join(at, attr), f"'{read}' {EACH_WHY}: it can't assign a step")
            due = getattr(t.sla.due if t.sla else None, "field", None)
            if rules and due in each_filled:
                err(join(tp, "sla.due.field"), f"'{due}' {EACH_WHY}: it can't set a due date")
            mine = form_fields.get(t.form, set()) if t.form else set()
            check_pick_regions(t.form, before | mine, mine)
            check_taken(t.form, before)
            if t.sla is not None:
                who = [(f"step '{t.id}'", t.performer)]
                check_sla(t.sla, join(tp, "sla"), t, None, before, who)
            if t.approval is not None:
                shared: list[tuple[str, object]] = []
                for ci, step in enumerate(t.approval.chain):
                    one = (f"approval {ci + 1} of step '{t.id}'", step.approver)
                    if step.sla is None:
                        shared.append(one)
                    else:  # issue 519
                        at = join(tp, "approval.chain", ci, "sla")
                        check_sla(step.sla, at, t, t.approval, before, [one])
                if t.approval.sla is not None and shared:
                    check_sla(
                        t.approval.sla, join(tp, "approval.sla"), t, t.approval, before, shared
                    )
            if t.skip_if is not None:
                check_rule(t.skip_if, join(tp, "skip_if"), before, decided, stops=True, limits=True)
            for ri, r in enumerate(t.route):
                at = join(tp, "route", ri, "when")
                check_rule(r.when, at, before | mine, decided, stops=True, limits=True)
            for ci, step in enumerate(t.approval.chain if t.approval else []):
                # an approval step runs after its task: it reads what the task filled, and the
                # approvers before it (issue 505)
                at = join(tp, "approval.chain", ci)
                if step.when is not None:
                    known_ = decided | {t.id}
                    check_rule(
                        step.when, join(at, "when"), before | mine, known_, stops=True, limits=True
                    )
                a = step.approver
                if rules and isinstance(a, RuleApprover) and f"rule:{a.rule}" not in decided:
                    err(
                        join(at, "approver.rule"),
                        f"no step looks up rule table '{a.rule}' before this approval",
                    )
                if (
                    rules
                    and isinstance(a, FieldApprover)
                    and a.from_field in doc.fields
                    and a.from_field not in before | mine
                ):
                    err(
                        join(at, "approver.from_field"),
                        f"field '{a.from_field}' is not filled by this or an earlier step",
                    )
                # issue 256: the manager is looked up, and the region read, by then
                read, attr = (
                    (a.manager_of, "manager_of")
                    if isinstance(a, ManagerApprover)
                    else (a.region_from, "region_from")
                    if isinstance(a, RegionApprover)
                    else (None, "")
                )
                if rules and read in doc.fields and read not in before | mine:
                    err(
                        join(at, "approver", attr),
                        f"field '{read}' is not filled by this or an earlier step",
                    )
                if rules and read in each_filled:
                    err(join(at, "approver", attr), f"'{read}' {EACH_WHY}: it can't pick a step")
                asked = form_fields.get(step.form or "", set())
                check_pick_regions(step.form, before | mine | asked, asked)
                check_taken(step.form, before | mine)
                mine = mine | asked
            if isinstance(t.priority, PriorityRule):  # read when the task is created
                check_rule(t.priority.when, join(tp, "priority.when"), before, decided, limits=True)
            return mine

        def check_until(b: ForEachBlock, path: str, after_item: tuple[set[str], set[str]]) -> None:
            """Issue 262: an early stop only one item at a time (at once it would close the other
            items' open tasks), reading what the block fills or decides: else it never changes
            between items."""
            assert b.until is not None
            check_rule(b.until, path, *after_item, limits=True)
            if b.order != "sequential":
                err(path, "only a sequential for-each stops early: set order to sequential")
            inside = [t for t, _, _ in stage_items(b.steps, path, Place(()))]
            mine = {t.id for t in inside if isinstance(t, Task | StartCaseStep)}
            mine |= {f for t in inside if isinstance(t, Task) for f in fills_of(t)}
            reads = [
                x
                for leaf in leaves(b.until)
                for x in ([leaf.outcome.task] if isinstance(leaf, OutcomeRule) else fields_of(leaf))
            ]
            if rules and not any(x in mine for x in reads):
                msg = "it reads nothing the block's steps fill or decide, so it never changes"
                err(path, msg)

        # what is filled and decided before each stage
        stage_before: dict[str, tuple[set[str], set[str]]] = {}
        own_triggers = any(t.after for _, s in own for t, _, _ in stage_tasks(s, ""))

        def by_triggers(
            t: Task,
            fills: Mapping[str, set[str]] = filled_by_stage,
            does: Mapping[str, set[str]] = tasks_by_stage,
            known_at: Mapping[str, tuple[set[str], set[str]]] = stage_before,
        ) -> tuple[set[str], set[str]]:
            """What is filled and decided once a step's own triggers are met (issue 548), as for a
            stage; nothing of an `any`, as another of its triggers may have been enough."""
            found = [passed.get(a.step) for a in sure_steps(t)]
            for k in sure_stages(t):
                found += [(fills.get(k, set()), does.get(k, set())), known_at.get(k)]
            known_by = [x for x in found if x is not None]
            return set().union(*(f for f, _ in known_by)), set().union(*(d for _, d in known_by))

        def walk(
            items: Iterable[object],
            base: str,
            before: set[str],
            decided: set[str],
            here: Flow | Subflow = flow,
            here_key: str = str(ref),
        ) -> tuple[set[str], set[str]]:
            """Checks a sequence in order (#215); returns what is filled and decided after it.
            A lane sees only what came before its block; after the block, every lane's work is
            done. After a decision, only what every way through it did."""
            before, decided = set(before), set(decided)
            for i, item in enumerate(items):
                ip = join(base, i)
                if isinstance(item, Parallel):
                    ends = [
                        walk(lane, join(ip, "lanes", li), before, decided)
                        for li, lane in enumerate(item.lanes)
                    ]
                    before = before.union(*(f for f, _ in ends))
                    decided = decided.union(*(d for _, d in ends))
                elif isinstance(item, Decision):
                    ends = []
                    for bi, b in enumerate(item.branches):
                        bp = join(ip, "branches", bi)
                        check_rule(
                            b.when, join(bp, "when"), before, decided, stops=True, limits=True
                        )
                        if asks_for(b.when):  # the decision's name is the asking step's
                            check_text(item.name, join(ip, "name"))
                        ends.append(walk(b.steps, join(bp, "steps"), before, decided))
                    ends.append(walk(item.otherwise, join(ip, "otherwise"), before, decided))
                    # mode all: a branch may not run, so only what all of them did is sure
                    before = set.intersection(*(f for f, _ in ends))
                    decided = set.intersection(*(d for _, d in ends))
                elif isinstance(item, ForEachBlock):  # none of it is sure to run: no items
                    check_for_each(item, ip, before)
                    each_filled.update(
                        f
                        for t, _, _ in stage_items(item.steps, ip, Place(()))
                        if isinstance(t, Task) and t.form
                        for f in form_fields.get(t.form, set())
                    )
                    after_item = walk(item.steps, join(ip, "steps"), before, decided)
                    for t, _, _ in stage_items(item.steps, "", Place(())):
                        if isinstance(t, Task):  # each item has its own: none is the case's
                            passed[t.id] = set(before), set(decided)
                    each_filled.clear()  # a for-each holds no for-each
                    if item.until is not None:  # issue 262: read once an item is done
                        check_until(item, join(ip, "until"), after_item)
                elif isinstance(item, StartCaseStep):
                    check_start_case(item, join(ip, "start_case"), here, before, here_key)
                    decided.add(item.id)
                elif isinstance(item, RuleStep):
                    table = doc.rules.get(item.rule)
                    for key in table.inputs if table and rules else []:
                        if key in doc.fields and key not in before:
                            msg = f"input '{key}' of '{item.rule}' is filled after this step"
                            err(join(ip, "rule"), msg)
                    decided.add(f"rule:{item.rule}")
                    before |= rule_tables.rule_fills(doc.rules, item.rule)  # issue 557
                elif isinstance(item, IntegrationStep):
                    check_integration(
                        item.integration, join(ip, "integration"), here, before, here_key
                    )
                    before |= set(item.integration.outputs.values())
                elif isinstance(item, WaitStep) and item.wait.until is not None:
                    check_wait_until(item.wait.until, join(ip, "wait.until"), before)
                elif isinstance(item, WaitStep) and item.wait.event in event_sets:
                    before |= event_sets[item.wait.event]  # issue 244: the event filled them
                elif isinstance(item, Task):
                    told_f, told_d = by_triggers(item)
                    before, decided = before | told_f, decided | told_d
                    mine = check_task(item, ip, before, decided)
                    if not item.holds_stage:  # issue 507: the steps after it don't wait for it
                        passed[item.id] = before | mine, decided | {item.id}
                        continue
                    before |= mine
                    decided.add(item.id)
                    passed[item.id] = set(before), set(decided)
            return before, decided

        held = set(start_fields).union(*filled_by_stage.values())  # what other steps fill
        side_fills.clear()
        for _, s in own:
            for item, _, _ in stage_items(s.tasks, "", Place(())):
                if isinstance(item, IntegrationStep):
                    held |= set(item.integration.outputs.values())
                elif isinstance(item, WaitStep):
                    held |= event_sets.get(item.wait.event or "", set())
            for t, _, _ in stage_tasks(s, ""):
                asked_for = fills_of(t)
                if t.holds_stage:
                    held |= asked_for
                else:
                    side_fills.update(dict.fromkeys(asked_for, t.id))
        unseen = {f: k for f, k in side_fills.items() if f not in held}
        fillable.clear()
        fillable.update(*filled_by_stage.values(), *(stage_fills(doc, s) for _, s in own))
        if not isinstance(flow, Flow):  # its callers may fill any
            fillable.update(doc.fields)
        for _, s in own:
            for item, _, _ in stage_items(s.tasks, "", Place(())):
                if isinstance(item, WaitStep):
                    fillable.update(event_sets.get(item.wait.event or "", set()))
        while True:
            said, picked = len(errs), set(picks_said)
            was = dict(passed), dict(stage_before)
            # a stage after those it waits for: each of them waits for fewer
            for si, stage in sorted(own, key=lambda x: len(ancestors(order, x[1].key))):
                sp = join(fp, "stages", si)
                before = set(start_fields)
                decided: set[str] = set()
                for a in ancestors(graph, stage.key):
                    before |= filled_by_stage.get(a, set())
                    decided |= tasks_by_stage.get(a, set())
                told = [stage_before.get(a) for a in ancestors(graph, stage.key)]
                told += [passed.get(a.step) for a in sure_steps(stage)]
                for f, d in filter(None, told):
                    before |= f
                    decided |= d
                stage_before[stage.key] = before, decided
                if stage.run_if is not None:  # #216: at the gateway before the stage's call
                    runs_after = frozenset(ancestors(graph, stage.key)) & real_keys
                    met = [
                        passed.get(a.step, (set(), set())) for a in sure_steps(stage, run_if=True)
                    ]
                    check_rule(
                        stage.run_if,
                        join(sp, "run_if"),
                        before.union(*(f for f, _ in met)),
                        decided.union(*(d for _, d in met)),
                        runs_after,
                        limits=True,
                    )
                    if stage.after and stage.if_not_met == "wait":
                        why = "a stage that waits until its rule holds isn't started by a day"
                        no_today(stage.run_if, join(sp, "run_if"), why)
                done_f, done_d = walk(stage.tasks, join(sp, "tasks"), before, decided)
                # issue 247: cleanup runs once the stage finished: it sees what the stage did. A
                # step that undoes one (issue 525) may run earlier: it sees what was there once that
                # was done, and what the clean-up steps surely done before it filled
                seen = {None: (done_f, done_d)}
                done_by: dict[str, set[str]] = {}
                sure = None
                if len({c.undoes for c in stage.cleanup}) > 1:
                    from zm_schema.reach import surely_cleaned

                    sure = surely_cleaned(doc, stage)
                for ci, c in enumerate(stage.cleanup):
                    f, d = seen.get(c.undoes) or passed.get(c.undoes or "", (done_f, done_d))
                    for b in stage.cleanup[:ci]:
                        if b.undoes != c.undoes and sure and sure(b, c):
                            f, d = f | done_by[b.id], d | {b.id}
                    done_by[c.id] = check_task(c, join(sp, "cleanup", ci), f, d)
                    seen[c.undoes] = f | done_by[c.id], d | {c.id}
                for wi, w in enumerate(stage.watch):
                    wp = join(sp, "watch", wi)
                    read = check_watch(w, wp, unseen)
                    step = w.then.add_step
                    if step is not None:  # opens mid-stage, once what it reads is written
                        check_task(step, join(wp, "then.add_step"), before | read, decided)
                        # a write of the same value fires a repeat again: its own submit would
                        if w.repeat and read & fills_of(step):
                            msg = "its own step fills a field it reads: each submit would reopen it"
                            err(join(wp, "repeat"), msg)
            # issue 548: a step may wait for one of a stage checked after its own: again, until
            # nothing more is known before any step
            if not own_triggers or was == (passed, stage_before):
                break
            del errs[said:]
            picks_said.clear()
            picks_said.update(picked)

        # a start-case step in a used sub-flow reads a field filled before the step in the
        # sub-flow, or before the use in the calling flow
        for _, u in uses:
            outer = set(start_fields)
            for a in ancestors(graph, u.key):
                outer |= filled_by_stage.get(a, set())
                outer |= stage_before.get(a, (set(), set()))[0]
            outside[u.use] = outside.get(u.use, outer) & outer
            for path, value, inside in sub_steps.get(u.use, []):
                if isinstance(flow, Flow):
                    if value not in inside and value not in outer:
                        msg = f"field '{value}' is not filled before this step (used by {label})"
                        err(path, msg)
                else:  # a sub-flow inside a sub-flow: its own callers decide
                    sub_steps.setdefault(str(ref), []).append((path, value, inside | outer))

        for wi, w in enumerate(flow.watch if isinstance(flow, Flow) else []):
            wp = join(fp, "watch", wi)
            check_watch(w, wp, unseen)
            if w.then.add_step is not None:
                err(
                    join(wp, "then.add_step"),
                    "a flow's watch only notifies: add a step from a stage's watch",
                )
            if w.then.exits:
                err(
                    join(wp, "then"),
                    "a flow's watch can't close the case or end a stage: put it on a stage",
                )
        if isinstance(flow, Flow):
            check_broadcasts(flow, fp, real_keys, start_fields)
            for b in flow.broadcasts:
                check_taken(b.step.form, start_fields)
            for b in flow.broadcasts:
                asked = form_fields.get(b.step.form or "", set())
                check_pick_regions(b.step.form, start_fields | asked, asked)
            pending = {t.id for _, st in own for t, _, _ in stage_tasks(st, fp)}
            check_start_rules(flow, fp, pending | {b.step.id for b in flow.broadcasts})
            if rules and flow.reassign is not None:
                check_step_policy(flow, flow.reassign, join(fp, "reassign"))
            if flow.extend_by is not None:
                check_extend_by(flow, flow.extend_by, join(fp, "extend_by"))
        if not isinstance(flow, Flow):
            sub_filled[str(ref)] = set().union(*filled_by_stage.values())
            sub_tasks[str(ref)] = set().union(*tasks_by_stage.values())

    for made, step in asking.items():
        if made in task_seen:
            err(task_seen[made], f"'{made}' is reserved for rule step '{step}': pick another id")

    # ── whoever fills a form sees its required fields (#56) ──
    # A section hidden from the person doing the step drops out of their form, required fields
    # and all, so the step would complete without them.
    def hides(section: Any, lv: dict[str, int]) -> str | None:
        """The key hiding `section` from someone at `lv`, or None."""
        rule = section.hidden_below_level
        if rule and lv.get(rule.department, 0) < rule.level:
            return "hidden_below_level"
        return None if audience.admits(section.visible_to, lv) else "visible_to"

    def fillers(perf: object, picker: dict[str, str], starters: list[dict[str, int]]) -> list:
        """Each level that can do a step: the performer's (and above with `or_above`), every
        level of a picked person's department (and the fallback's, issue 488), or the starters
        for the initiator."""
        if isinstance(perf, DeptLevel):
            return [{perf.department: perf.level}]
        if (fallback := getattr(perf, "fallback", None)) is not None:
            picked = perf.model_copy(update={"fallback": None})  # type: ignore[attr-defined]
            return fillers(picked, picker, starters) + fillers(fallback, picker, starters)
        if isinstance(perf, LevelPerformer):
            ns = sorted(levels.get(perf.department, set()))
            return [
                {perf.department: n}
                for n in ns
                if n == perf.level or (perf.or_above and n > perf.level)
            ]
        if isinstance(perf, FieldPerformer):
            d = picker.get(perf.from_field)
            return [{d: n} for n in sorted(levels.get(d, set()))] if d else []
        if isinstance(perf, PeopleFromFieldPerformer):
            d = picker.get(perf.people_from_field)
            return [{d: n} for n in sorted(levels.get(d, set()))] if d else []
        if isinstance(perf, RolePerformer):
            return []
        return starters  # the initiator

    def by_role(perf: object) -> bool:
        return isinstance(getattr(perf, "fallback", None) or perf, RolePerformer)

    reported: set[str] = set()

    def check_comment(task: Task, tp: str, who: list[dict[str, int]]) -> None:
        """An outcome that needs a comment compiles to a required `<task id>_comment` (the
        form's `then.required`): a field of that name placed only in sections hidden from a
        performer leaves them unable to submit the outcome."""
        form = doc.forms.get(task.form or "")
        comment = f"{task.id}_comment"
        if form is None or comment not in doc.fields:
            return
        for oi, o in enumerate(task.outcomes):
            path = join(tp, "outcomes", oi, "comment_required")
            if not o.needs_comment or path in reported:
                continue
            for lv in who:
                placing = [
                    s for s in form.sections for row in s.rows for c in row if c.field == comment
                ]
                if placing and all(hides(s, lv) for s in placing):
                    reported.add(path)
                    [(d, n)] = lv.items()
                    err(
                        path,
                        f"outcome '{o.id}' requires '{comment}', but {d} L{n} fills this form "
                        "and can't see the section holding it",
                    )
                    break

    def check_fillers(
        form_id: str | None, who: list[dict[str, int]], *, role: bool = False
    ) -> None:
        """`role`: a role holder's levels are unknown, so they count as the most restricted
        viewer (no levels at all)."""
        form = doc.forms.get(form_id or "")
        if form is None:
            return
        for lv in [{}] if role else who:
            shown = {
                c.field
                for s in form.sections
                if hides(s, lv) is None
                for row in s.rows
                for c in row
            }
            for si, s in enumerate(form.sections):
                if (key := hides(s, lv)) is None:
                    continue
                needed = [
                    c.field
                    for row in s.rows
                    for c in row
                    if (f := doc.fields.get(c.field)) is not None
                    and f.required
                    and not f.hidden
                    and f.type not in {"info", "computed"}
                    and c.field not in shown
                ]
                path = join("forms", form_id, "sections", si, key)
                if needed and path not in reported:
                    reported.add(path)
                    if role:
                        err(
                            path,
                            f"a role holder may not see required field '{needed[0]}'"
                            f" (section '{s.key}')",
                        )
                        continue
                    [(d, n)] = lv.items()
                    err(
                        path,
                        f"'{needed[0]}' is required, but {d} L{n} fills this form and can't see it",
                    )

    def approver_fillers(t: Task, picker: dict[str, str], starters: list[dict[str, int]]) -> None:
        """Whoever approves sees what their form requires too (issue 505). A level's: that level
        and, with `or_above`, those above it; a manager's or a rule table's isn't known."""
        for step in t.approval.chain if t.approval else []:
            a = step.approver
            if isinstance(a, RoleApprover):
                check_fillers(step.form, [], role=True)
            elif isinstance(a, DeptLevel):
                above = sorted(levels.get(a.department, set())) if a.or_above else [a.level]
                check_fillers(step.form, [{a.department: n} for n in above if n >= a.level])
            elif isinstance(a, RegionApprover):
                check_fillers(step.form, [{a.department: a.level}])
            elif isinstance(a, FieldApprover):
                who = FieldPerformer(from_field=a.from_field)
                check_fillers(step.form, fillers(who, picker, starters))

    for path, key, who in asks:  # issue 492: they must see the field they are asked for
        held = [s for fm in doc.forms.values() for s in fm.sections]
        held = [s for s in held if any(c.field == key for row in s.rows for c in row)]
        for lv in fillers(who, {}, []):
            if held and all(hides(s, lv) for s in held):
                [(d, n)] = lv.items()
                err(path, f"{d} L{n} is asked for '{key}' but can't see it in any form")
                break

    for unit, ref, flow in units:
        steps = [
            (st, t, tp)
            for si, st in enumerate(flow.stages)
            if isinstance(st, Stage)
            for t, tp, _ in stage_tasks(st, join(unit, ref, "stages", si))
        ]
        if not isinstance(flow, Flow):  # who starts a case is the using flow's business
            for _, t, tp in steps:
                who = fillers(t.performer, {}, [])
                check_fillers(t.form, who)
                check_comment(t, tp, who)
                if by_role(t.performer):
                    check_fillers(t.form, [], role=True)
                approver_fillers(t, {}, [])
            continue
        picker: dict[str, str] = {}
        for st, t, _ in steps:
            if isinstance(t.performer, FieldPerformer):
                picker.setdefault(t.performer.from_field, st.department)
            elif isinstance(t.performer, PeopleFromFieldPerformer):
                picker.setdefault(t.performer.people_from_field, st.department)
        starters = [lv for p in flow.start.performers for lv in fillers(p, picker, [])]
        check_fillers(flow.start.form, starters)
        if any(isinstance(p, RolePerformer) for p in flow.start.performers):
            check_fillers(flow.start.form, [], role=True)
        for _, t, tp in steps:
            who = fillers(t.performer, picker, starters)
            check_fillers(t.form, who)
            check_comment(t, tp, who)
            if by_role(t.performer):
                check_fillers(t.form, [], role=True)
            approver_fillers(t, picker, starters)

    # ── date rules and schedules (issue 246) ──
    flows_by_key = {f.key: f for f in doc.flows}

    def flow_fields(flow: Flow) -> set[str]:
        """Every field a flow's forms place: its start form's and each step's."""
        used = set(form_fields.get(flow.start.form, set()))
        for st in flat_stage_models(doc, flow):
            for t, _, _ in stage_tasks(st, ""):
                used |= fills_of(t)
        return used

    def check_period(value: str, path: str) -> None:
        try:
            calendar_period(value)
        except ValueError as e:
            err(path, str(e))

    def check_copy(src: Flow | None, dst: Flow, copy: list[str], path: str) -> None:
        """Copied fields are on the source flow and the destination's start form and aren't
        computed; the child's required start fields are all copied (nobody fills it in)."""
        theirs = form_fields.get(dst.start.form, set())
        mine = flow_fields(src) if src is not None else set()
        for i, name in enumerate(copy):
            f = doc.fields.get(name)
            if src is None or name not in mine:
                err(join(path, i), f"'{name}' is not a field of both flows")
            elif name not in theirs:
                err(join(path, i), f"'{name}' isn't on {dst.key}'s start form")
            elif f is not None and f.type == "computed":
                err(join(path, i), f"'{name}' is computed: it is never copied")
        form = doc.forms.get(dst.start.form)
        accepted = (
            {c.field for s in form.sections for row in s.rows for c in row} if form else set()
        )
        missing = sorted(
            k
            for k in accepted
            if (f := doc.fields.get(k)) is not None
            and f.required
            and not f.hidden
            and f.type not in {"info", "computed"}
            and k not in copy
        )
        if missing:
            err(path, f"copy the required start fields of '{dst.key}': {missing}")

    def check_automatic(target: Flow, path: str) -> None:
        for st in flat_stage_models(doc, target):
            if any(isinstance(t.performer, InitiatorPerformer) for t, _, _ in stage_tasks(st, "")):
                err(path, "A flow started automatically can't give a step to its initiator")
                return

    for i, rule in enumerate(doc.date_rules):
        rp = join("date_rules", i)
        if any(r.key == rule.key for r in doc.date_rules[:i]):
            err(join(rp, "key"), f"duplicate date rule key '{rule.key}'")
        check_period(rule.offset, join(rp, "offset"))
        src, dst = flows_by_key.get(rule.flow), flows_by_key.get(rule.start_flow)
        if src is None:
            err(join(rp, "flow"), f"unknown flow '{rule.flow}'")
        else:
            f = doc.fields.get(rule.field)
            if f is None or f.type != "date" or rule.field not in flow_fields(src):
                err(join(rp, "field"), f"'{rule.field}' is not a date field filled in '{src.key}'")
        if dst is None:
            err(join(rp, "start_flow"), f"unknown flow '{rule.start_flow}'")
            continue
        check_copy(src, dst, rule.copy_fields, join(rp, "copy_fields"))
        check_automatic(dst, join(rp, "start_flow"))

    # ── events from outside (issue 244) ──
    for i, ev in enumerate(doc.events):
        ep = join("events", i)
        if any(e.key == ev.key for e in doc.events[:i]):
            err(join(ep, "key"), f"duplicate event key '{ev.key}'")
        if "__" in ev.key:  # its message is `zm_<key>`; `__` is the compiler's separator
            err(join(ep, "key"), "an event key can't contain '__'")
        if ev.key in RESERVED_EVENTS and any(f.escalate_to for f in doc.flows):
            # issue 248: its message would be the escalation's
            err(join(ep, "key"), f"'{ev.key}' is reserved while a flow sets escalate_to")
        for si, s in enumerate(ev.sets):
            f = doc.fields.get(s.field)
            if f is None or f.type not in EVENT_TYPES:
                err(join(ep, "sets", si, "field"), f"'{s.field}' is not a field an event can fill")
            elif [x.field for x in ev.sets].index(s.field) != si:
                err(join(ep, "sets", si, "field"), f"'{s.field}' is filled twice")

    for i, flow in enumerate(doc.flows):
        sched = flow.schedule
        if sched is None:
            continue
        sp = join("flows", i, "schedule")
        check_period(sched.every, join(sp, "every"))
        try:
            if calendar_period(sched.every)[0] < 0 or not any(calendar_period(sched.every)[1:]):
                err(join(sp, "every"), "a schedule's period must be positive")
        except ValueError:
            pass  # said above
        each = None
        if sched.for_each is not None:
            each = flows_by_key.get(sched.for_each.flow)
            if each is None:
                err(join(sp, "for_each", "flow"), f"unknown flow '{sched.for_each.flow}'")
        elif sched.copy_fields:
            err(
                join(sp, "copy_fields"), "copy_fields needs for_each: there is no case to copy from"
            )
        if sched.for_each is None or each is not None:
            check_copy(each, flow, sched.copy_fields, join(sp, "copy_fields"))
        check_automatic(flow, sp)

    # ── cases that open cases in a ring (issue 487) ──
    for path in case_loops(doc) if rules else []:
        if path.startswith("date_rules"):
            why = (
                "the new case gets the same date, so it is due as well and opens the next, without"
                " end: don't copy the date"
            )
        elif path.endswith("for_each.flow"):
            why = (
                "each period would open cases for the cases it opened itself, more every time:"
                " schedule it for another flow, or give a step in between a `limit`"
            )
        else:
            why = "cases of these flows would open each other without end: give a step a `limit`"
        err(path, why)

    # ── unique fields (#481) ──
    def flow_fills(flow: Flow) -> set[str]:
        return filled_in(doc, flow)

    def each_fills(flow: Flow) -> set[str]:
        """The fields a for-each block fills: one value per item, so none is the case's."""
        out: set[str] = set()
        for st in flat_stage_models(doc, flow):
            for item, _, _ in stage_items(st.tasks, "", Place(())):
                if isinstance(item, ForEachBlock):
                    for t, _, _ in stage_items(item.steps, "", Place(())):
                        if isinstance(t, Task):
                            out |= fills_of(t)
        return out

    def placed(flow: Flow) -> Iterator[tuple[int, Stage]]:
        """The flow's stages, a shared subflow's in place of its use, each with its entry."""
        for i, entry in enumerate(flow.stages):
            if isinstance(entry, Stage):
                yield i, entry
            elif entry.use in doc.subflows:
                yield from ((i, st) for st in doc.subflows[entry.use].stages)

    def approval_misses(flow: Flow, wanted: Collection[str]) -> bool:
        """A step fills one of the fields, and no approval comes after it: on the step itself,
        later in its sequence, or in a stage that waits for its stage, whatever else is met."""
        from zm_schema.reach import ancestors_ended

        outer = {s.key: s for s in flow.stages}
        inner = {
            i: {s.key: s for s in doc.subflows[u.use].stages}
            for i, u in enumerate(flow.stages)
            if isinstance(u, SubflowUse) and u.use in doc.subflows
        }
        filling: list[tuple[tuple[int, str, str, Place], bool]] = []
        """Where one is filled, and whether the step's own approval comes after."""
        approvals: list[tuple[int, str, str, Place]] = []

        def last_form(t: Task) -> set[str]:
            """Issue 505: what the step's last approver fills in: nobody of its chain is left."""
            form = t.approval.chain[-1].form if t.approval else None
            return form_fields.get(form or "", set())

        for i, st in placed(flow):
            for item, path, place in stage_items(st.tasks, "tasks", Place(("tasks",))):
                got: set[str] = set()
                if isinstance(item, IntegrationStep):
                    got = set(item.integration.outputs.values())
                elif isinstance(item, RuleStep):
                    got = rule_tables.rule_fills(doc.rules, item.rule)
                elif isinstance(item, WaitStep) and item.wait.event is not None:
                    got = event_sets.get(item.wait.event, set())
                elif isinstance(item, Task):
                    got = fills_of(item)
                    if item.approval:
                        approvals.append((i, st.key, path, place))
                    if last_form(item) & set(wanted):
                        filling.append(((i, st.key, path, place), False))
                if got & set(wanted):
                    filling.append(((i, st.key, path, place), True))
            for t, path, place in watch_steps(st, ""):  # at any moment of the stage
                if fills_of(t) & set(wanted):
                    filling.append(((i, st.key, path, place), not last_form(t) & set(wanted)))
                    if t.approval:
                        approvals.append((i, st.key, path, place))

        def follows(
            a: tuple[int, str, str, Place], f: tuple[int, str, str, Place], own: bool
        ) -> bool:
            if a[0] != f[0]:
                return flow.stages[f[0]].key in ancestors_ended(outer, flow.stages[a[0]].key, ())
            if a[1] != f[1]:
                return f[1] in ancestors_ended(inner.get(a[0], {}), a[1], ())
            return own if a[2] == f[2] else comes_after(a[2], a[3], f[2], f[3])

        return not approvals or any(not any(follows(a, *f) for a in approvals) for f in filling)

    def copied(src: str, dst: str, rule: UniqueRule) -> bool:
        """Some copy hands every field of the rule from a case of `src` to a new one of `dst`."""
        pairs: list[set[str]] = []
        for d in doc.date_rules:
            if (d.flow, d.start_flow) == (src, dst):
                pairs.append(set(d.copy_fields))
        target = flows_by_key[dst].schedule
        if target is not None and target.for_each is not None and target.for_each.flow == src:
            pairs.append(set(target.copy_fields))
        for st in flat_stage_models(doc, flows_by_key[src]):
            for item, _, _ in stage_items(st.tasks, "", Place(())):
                if isinstance(item, StartCaseStep) and item.start_case.flow == dst:
                    pairs.append({k for k, v in item.start_case.map.items() if k == v})
        return any(set(rule.fields) <= p for p in pairs)

    for i, flow in enumerate(doc.flows):  # issue 558
        if flow.priority is None:
            continue
        pp = join("flows", i, "priority")
        for wi, perf in enumerate(flow.priority.set_by or []):
            check_performer(perf, join(pp, "set_by", wi))
        if (ref := flow.priority.table) is None:
            continue
        table = doc.rules.get(ref.rule)
        if table is None:
            err(join(pp, "table.rule"), f"unknown rule table '{ref.rule}'")
            continue
        if ref.output not in {o.key for o in table.outputs}:
            msg = f"'{ref.output}' is not an output of rule table '{ref.rule}'"
            err(join(pp, "table.output"), msg)
        if table.into is not None:  # issue 557
            msg = f"'{ref.rule}' takes every row that matches: a priority needs one that takes one"
            err(join(pp, "table.rule"), msg)
            continue
        for ri, row in enumerate(table.rows):
            given = row.then.get(ref.output)
            if ref.output in row.then and given not in PRIORITY_VALUES:
                msg = (
                    f"row {ri + 1} of '{ref.rule}' gives '{given}': use low, normal, high or urgent"
                )
                err(join(pp, "table.output"), msg)
        fills, per_item = flow_fills(flow), each_fills(flow)
        for name in table.inputs:
            of = doc.fields.get(name)
            # `look_up` has a case's values, not the departments a person's rows test (issue 498)
            if name == "initiator" or (of is not None and of.type == "user"):
                msg = f"'{ref.rule}' reads who '{name}' is: a priority can't follow a person"
                err(join(pp, "table.rule"), msg)
            elif of is not None and name not in fills:  # an unknown one is the table's own error
                msg = f"'{ref.rule}' reads '{name}', which no step of '{flow.key}' fills"
                err(join(pp, "table.rule"), msg)
            elif name in per_item:
                msg = f"'{ref.rule}' reads '{name}', filled once per item, not once per case"
                err(join(pp, "table.rule"), msg)

    for i, flow in enumerate(doc.flows):
        if (named := flow.case_code.field) is not None:  # issue 482
            at, of = join("flows", i, "case_code.field"), doc.fields.get(named)
            binding = [
                *flow.unique,
                *(r for f in doc.flows for r in f.unique if flow.key in r.across),
            ]
            if of is None:
                err(at, f"unknown field '{named}'")
            elif of.type not in CODE_TYPES:
                err(at, f"'{named}' is a {of.type} field: a business code is a text or a number")
            elif not any(keeps_codes(r.fields, r.on_clash, named) for r in binding):
                err(at, f"two cases could share a code: give '{flow.key}' a unique rule on"
                        f" '{named}' alone that refuses clashes")  # fmt: skip
        for ri, rule in enumerate(flow.unique):
            rp = join("flows", i, "unique", ri)
            if any(r.key == rule.key for r in flow.unique[:ri]):
                err(join(rp, "key"), f"duplicate unique rule key '{rule.key}'")
            if len(set(rule.fields)) != len(rule.fields):
                err(join(rp, "fields"), "a field is listed twice")
            covered = [flow.key]
            for ai, other in enumerate(rule.across):
                if other not in flows_by_key:
                    err(join(rp, "across", ai), f"unknown flow '{other}'")
                elif other in covered:
                    err(join(rp, "across", ai), f"'{other}' is already covered by this rule")
                else:
                    covered.append(other)
            for fi, name in enumerate(rule.fields):
                f = doc.fields.get(name)
                fp = join(rp, "fields", fi)
                if f is None:
                    err(fp, f"unknown field '{name}'")
                    continue
                if f.type not in UNIQUE_TYPES or f.multiple:
                    err(fp, f"'{name}' is a {f.type} field: it can't identify a case")
                    continue
                for k in covered:
                    if name not in flow_fills(flows_by_key[k]):
                        err(fp, f"'{name}' is not a field of '{k}'")
                    elif name in each_fills(flows_by_key[k]):
                        err(fp, f"'{name}' is filled once per item in '{k}', not once per case")
            for k in covered:
                if rule.on_clash == "warn" and approval_misses(flows_by_key[k], rule.fields):
                    msg = f"'{k}' has no approval after these fields are filled: nobody could"
                    err(join(rp, "on_clash"), f"{msg} accept a clash. Add one, or refuse clashes")
                # a source case still holds the value it hands over, unless its state doesn't count
                held = rule.on_clash == "refuse" and {"open", "completed"} <= set(rule.counts)
                for other in covered:
                    if held and copied(k, other, rule):
                        msg = f"'{k}' copies these fields into a new '{other}' case, which would"
                        err(rp, f"{msg} always be refused: its source holds them")

    # ── cases that belong to a case of another flow (issue 728) ──
    theirs = {"flows": {"__all__": {"key", "belongs_to"}}, "fields": {"__all__": {"source"}}}
    plain = doc.model_dump(include=theirs)
    owns = {f.key: [o.flow for o in owned_flows(plain, f.key)] for f in doc.flows}
    owner_of = {mine: owner for owner, each in owns.items() for mine in each}
    for i, flow in enumerate(doc.flows):
        if flow.belongs_to is None:
            continue
        at, name = join("flows", i, "belongs_to.field"), flow.belongs_to.field
        of, on = doc.fields.get(name), placed_on.get(flow.start.form, {}).get(name, [])
        if of is None:
            err(at, f"unknown field '{name}'{page_names.did_you_mean(name, doc.fields)}")
        elif of.type != "lookup":
            err(at, f"'{name}' is a {of.type} field: a lookup picks the case it belongs to")
        elif isinstance(of.source, ListSource):
            err(at, f"'{name}' picks from a list: a case belongs to a case of another flow")
        elif not on:
            err(at, f"'{name}' isn't on the start form '{flow.start.form}', where it is picked")
        elif of.hidden or of.visible_if or any(s.visible_if for s in on):
            err(at, f"'{name}' must always show on the start form: every case has an owner")
        elif not of.required:
            err(at, f"'{name}' must be required: every case has an owner")
        chain = [flow.key]
        while (up := owner_of.get(chain[-1])) is not None and up not in chain:
            chain.append(up)
        if up == flow.key:
            err(at, f"these flows belong to each other in a loop: {', '.join(chain)}")

    # ── apps: the look and each page against the UI packages (catalogue.json, #37) ──
    ui = catalogue.load()
    if doc.apps.theme not in ui["presets"]:
        err("apps.theme", f"unknown theme preset '{doc.apps.theme}'")
    if doc.apps.accent is not None and doc.apps.accent not in ui["accents"]:
        err("apps.accent", f"unknown accent '{doc.apps.accent}'")
    image_keys: set[str] = set()
    for ii, image in enumerate(doc.apps.brand.images):
        if image.key in image_keys:
            err(join("apps.brand.images", ii, "key"), f"duplicate brand image key '{image.key}'")
        image_keys.add(image.key)
    kpis = {k.key: k for k in doc.kpis}
    in_flow: dict[str, dict[str, list[str]]] = {}
    for f in doc.flows:
        in_flow.setdefault(f.key, _known_in_flow(doc, f, flow_fills(f)))
    in_doc = {
        "flow": list(in_flow),
        "kpi": list(kpis),
        "list": [x.key for x in doc.lists],
        "image": sorted(image_keys),
        "department": list(levels),
    }
    # The shell (apps/web Shell.tsx) opens `/app` on the menu's first page, routes a menu item
    # only to a non-case page, and draws a case on the first case page of its flow.
    page_keys: set[str] = set()
    case_pages: dict[str, str] = {}  # flow -> its case page
    for pi, page in enumerate(doc.apps.pages):
        pp = join("apps.pages", pi)
        if page.key in page_keys:
            err(join(pp, "key"), f"duplicate page key '{page.key}'")
        page_keys.add(page.key)
        if page.department is not None and page.department not in levels:
            err(join(pp, "department"), f"unknown department '{page.department}'")
        check_audience(page.visible_to, join(pp, "visible_to"))
        if page.visible_to is not None and page.layout == "case":
            # the shell opens any case on a default page anyway: a rule here would hide nothing
            # (who sees a case is its scope, #56)
            err(join(pp, "visible_to"), "a case page can't have visible_to: cases follow scope")
        if page.flow is not None and page.flow not in flow_keys:
            hint = page_names.did_you_mean(page.flow, flow_keys)
            err(join(pp, "flow"), f"unknown flow '{page.flow}'{hint}")
        on = f"page '{page.key}'"
        if page.layout == "case" and page.flow is not None:
            first = case_pages.setdefault(page.flow, page.key)
            if first != page.key:
                err(join(pp, "flow"), f"{on}: flow '{page.flow}' already has case page '{first}'")
        layout = ui["layouts"].get(page.layout)
        if layout is None:
            err(join(pp, "layout"), f"{on}: unknown layout '{page.layout}'")
            continue
        for need in layout.get("requires", []):
            if getattr(page, need, None) is None:
                err(join(pp, need), f"{on}: layout '{page.layout}' needs {need}")
        regions = {r["key"]: r for r in layout["regions"]}
        if page.tabs and page.layout != "case":
            err(join(pp, "tabs"), f"{on}: only a page of layout 'case' has tabs")
        elif page.tabs:
            listed: set[str] = set()
            # a tab left out is drawn after the listed ones, under its region's name
            names = regions.keys() - {"header"} - {t.region for t in page.tabs}
            for ti, tab in enumerate(page.tabs):
                tp = join(pp, "tabs", ti)
                if tab.region == "header" or tab.region not in regions:
                    err(join(tp, "region"), f"{on}: layout 'case' has no tab '{tab.region}'")
                    continue
                if tab.region in listed:
                    err(join(tp, "region"), f"{on}: tab '{tab.region}' is listed twice")
                    continue
                listed.add(tab.region)
                name = tab.label or tab.region
                if name.casefold() in names:
                    err(join(tp, "label"), f"{on}: two tabs are named '{name}'")
                names.add(name.casefold())
        for key, placed in page.regions.items():
            rp = join(pp, "regions", key)
            region = regions.get(key)
            if region is None:
                err(rp, f"{on}: layout '{page.layout}' has no region '{key}'")
                continue
            if "max" in region and len(placed) > region["max"]:
                err(rp, f"{on}: region '{key}' holds at most {region['max']}")
            for bi, ref in enumerate(placed):
                bp, versions = join(rp, bi), ui["blocks"].get(ref.block)
                if not versions:
                    err(join(bp, "block"), f"{on}: unknown block '{ref.block}'")
                    continue
                if ref.block not in region["allowed_blocks"]:
                    err(
                        join(bp, "block"),
                        f"{on}: region '{key}' of layout '{page.layout}'"
                        f" doesn't take block '{ref.block}'",
                    )
                    continue
                # A page names no block version: props any version takes pass (the shell draws the
                # newest that takes them, PageRenderer's Slot); otherwise the newest one's errors.
                if any(
                    Draft202012Validator(m["props"]).is_valid(ref.props) for m in versions.values()
                ):
                    for at, msg in [
                        # a wrong name draws an empty place, it breaks nothing: a live release
                        # that has one keeps running (`rules=False`), its republish is refused
                        *(_unknown_names(ref, page, in_doc, in_flow) if rules else ()),
                        *_case_table_twin_tabs(ref.block, ref.props),
                        *_trend_kpi(ref, kpis),
                        *_not_owned(ref, page.flow, owns),
                    ]:
                        err(
                            join(bp, "props", at),
                            f"{on}, region '{key}': block '{ref.block}': {msg}",
                        )
                    continue
                newest = max(versions.values(), key=lambda m: m["version"])
                for e in Draft202012Validator(newest["props"]).iter_errors(ref.props):
                    at = join(bp, "props", *e.absolute_path)
                    err(at, f"{on}, region '{key}': block '{ref.block}': {e.message}")
    if doc.apps.pages and not doc.apps.nav:
        err("apps.nav", "the app opens on the menu's first page, so pages need a menu")
    for ni, nav in enumerate(doc.apps.nav):
        np_ = join("apps.nav", ni)
        if nav.page not in page_keys:
            err(join(np_, "page"), f"unknown page '{nav.page}'")
        elif any(p.key == nav.page and p.layout == "case" for p in doc.apps.pages):
            err(
                join(np_, "page"),
                f"page '{nav.page}' is a case page: it opens on a case, not from the menu",
            )
        check_audience(nav.visible_to, join(np_, "visible_to"))

    # ── kpis ──
    def check_cases(k: Kpi, flows: list[Flow], kp: str) -> None:
        """Issues 457 and 458: a sum or an average reads a number the KPI's flows fill, and a
        figure over cases is narrowed and split by something those cases have."""
        lone = {"field": AMOUNTS, "reason": ENDINGS}
        for name in ("field", "by", "where", "reason"):
            takes = k.type in lone.get(name, (*AMOUNTS, *ENDINGS, "count", "open", "overdue"))
            if getattr(k, name) is not None and not takes:
                err(join(kp, name), f"a {k.type} KPI takes no '{name}'")
                return
        filled = {s.field for e in doc.events for s in e.sets}.union(*map(flow_fills, flows))
        where = f"in '{k.flow}'" if k.flow else "by any flow"
        f = doc.fields.get(k.field or "")
        if k.type in AMOUNTS and k.field is None:
            err(kp, f"a {k.type} KPI needs a 'field'")
        elif k.field and (f is None or f.type not in NUMBER_TYPES or k.field not in filled):
            err(join(kp, "field"), f"'{k.field}' is not a number filled {where}")
        elif f is not None and f.type == "percent" and k.type == "sum":
            err(join(kp, "field"), f"'{k.field}' is a percent: average it, a sum means nothing")
        for name, pick in (("by", k.by), ("where", k.where)):
            if not isinstance(pick, ByField | KpiWhere):
                continue
            f = doc.fields.get(pick.field)
            if f is None or f.type != "select" or pick.field not in filled:
                msg = f"'{pick.field}' is not a select field filled {where}"
                err(join(kp, name, "field"), msg)
            elif isinstance(pick, KpiWhere) and f.options is not None:
                if pick.value not in {o.id for o in f.options}:
                    msg = f"'{pick.value}' is not an option of '{pick.field}'"
                    err(join(kp, name, "value"), msg)
        if k.plan is not None:
            f = doc.fields.get(k.plan)
            if k.type != "count":
                err(join(kp, "plan"), f"a {k.type} KPI takes no 'plan'")
            elif f is None or f.type != "date" or k.plan not in filled:
                err(join(kp, "plan"), f"'{k.plan}' is not a date filled {where}")
        if k.by == "status" and not any(flow.statuses for flow in flows):
            err(join(kp, "by"), "no flow here has business statuses (`statuses`)")
        elif k.by == "reason" and k.type not in ENDINGS:
            err(join(kp, "by"), "only a rejected or closed KPI is split by reason")
        if k.reason is not None and k.reason not in {
            r.id
            for flow in flows
            for s in flat_stage_models(doc, flow)
            for t, _, _ in stage_tasks(s, "")
            for reasons in (
                t.approval.reject_reasons if t.approval else [],
                *(o.reject_reasons for o in t.outcomes),
            )
            for r in reasons
        }:
            err(join(kp, "reason"), f"'{k.reason}' is not a reason a rejection gives {where}")

    kpi_keys: set[str] = set()
    for ki, k in enumerate(doc.kpis):
        kp = join("kpis", ki)
        if k.key in kpi_keys:
            err(join(kp, "key"), f"duplicate kpi key '{k.key}'")
        kpi_keys.add(k.key)
        of_flow = next((f for f in doc.flows if f.key == k.flow), None)
        if k.flow is not None and of_flow is None:
            err(join(kp, "flow"), f"unknown flow '{k.flow}'")
        in_flow = (
            None
            if of_flow is None
            else {
                *(s.key for s in flat_stage_models(doc, of_flow)),
                *(s.key for s in of_flow.stages),
            }
        )
        # count and duration's milestones are checked by the agent's KPI tools, not here: releases
        # published before S3-41 hold KPIs (a count with only `from`) the live gate must pass.
        # The types S3-41 added take none, and no release before it has them.
        for name, value in (("from", k.from_), ("to", k.to)):
            if value is None:
                continue
            if k.type not in ("count", "duration", *(AMOUNTS if name == "to" else ())):
                err(join(kp, name), f"a {k.type} KPI takes no '{name}'")
            elif value not in stage_keys_all:
                err(join(kp, name), f"unknown stage '{value}'")
            elif in_flow is not None and value not in in_flow:
                err(join(kp, name), f"'{value}' is not a stage of flow '{k.flow}'")
        check_cases(k, [of_flow] if of_flow is not None else doc.flows, kp)
        if k.status is not None:  # issue 465
            if k.type not in ("open", "overdue"):
                err(join(kp, "status"), f"a {k.type} KPI takes no 'status'")
            flows = doc.flows if of_flow is None else [of_flow]
            if k.status not in {s.key for f in flows for s in f.statuses}:
                err(join(kp, "status"), f"unknown status '{k.status}'")
        if k.status_of is not None:
            if k.status is None:
                err(join(kp, "status_of"), "needs a 'status'")
            if k.status_of not in levels:
                err(join(kp, "status_of"), f"unknown department '{k.status_of}'")
        check_audience(k.visible_to, join(kp, "visible_to"))

    # ── what a role's holders see (#510) ──
    for ri, r in enumerate(doc.org.roles):
        sp = join("org.roles", ri, "sees")
        if isinstance(r.sees, SeesRegion):
            for problem in region_field_problems(r.sees.region_from):
                err(join(sp, "region_from"), problem)
        elif isinstance(r.sees, SeesWhen):
            for leaf in leaves(r.sees.when):
                if not isinstance(leaf, FieldLeaf):
                    msg = "a role sees by fields only: no outcome, initiator or stage"
                    err(join(sp, "when"), msg)
                    break
            else:  # a case's latest values: any field may have been filled
                no_limit(r.sees.when, join(sp, "when"))
                check_condition(r.sees.when, join(sp, "when"), set(doc.fields), set(), frozenset())
                no_today(r.sees.when, join(sp, "when"), WHO)

    # ── data lists and lookups (S3-56) ──
    lists_by_key: dict[str, Any] = {}
    for li, dl in enumerate(doc.lists):
        lp = join("lists", li)
        if dl.key in lists_by_key:
            err(join(lp, "key"), f"duplicate list key '{dl.key}'")
        lists_by_key[dl.key] = dl
        cols = [c.key for c in dl.columns]
        if dupe := next((c for c in cols if cols.count(c) > 1), None):
            err(join(lp, "columns"), f"duplicate column key '{dupe}'")
    for key, f in doc.fields.items():
        p = join("fields", key)
        lookup_only = {"source": f.source, "show": f.show, "fills": f.fills}
        if f.type != "lookup":
            for name, value in lookup_only.items():
                if value:
                    err(join(p, name), f"only a lookup field has {name}")
            if f.allow_self:
                err(join(p, "allow_self"), "only a lookup field has allow_self")
        if f.options_from is not None:
            if f.type not in {"select", "multi_select"}:
                err(join(p, "options_from"), "only a select or multi_select has options_from")
            elif f.options:
                err(join(p, "options"), "options_from replaces options: give one of them")
            src_list = lists_by_key.get(f.options_from.list)
            if src_list is None:
                err(join(p, "options_from.list"), f"unknown list '{f.options_from.list}'")
            elif f.options_from.label not in {c.key for c in src_list.columns}:
                err(
                    join(p, "options_from.label"),
                    f"list '{src_list.key}' has no column '{f.options_from.label}'",
                )
        if f.type != "lookup":
            continue
        if f.source is None:
            err(join(p, "source"), "a lookup field needs a source: a list or a flow")
            continue
        types: dict[str, str] | None = None  # the source's columns → their field type
        if isinstance(f.source, ListSource):
            src_list = lists_by_key.get(f.source.list)
            if src_list is None:
                err(join(p, "source.list"), f"unknown list '{f.source.list}'")
            else:
                types = {c.key: c.type for c in src_list.columns}
        else:
            src_flow = flows_by_key.get(f.source.flow)
            if src_flow is None:
                err(join(p, "source.flow"), f"unknown flow '{f.source.flow}'")
            else:
                types = {k: doc.fields[k].type for k in flow_fields(src_flow) if k in doc.fields}
                types["code"] = "text"
                if f.source.where is not None:
                    for name in sorted(_condition_fields(f.source.where) - set(types)):
                        err(join(p, "source.where"), f"flow '{src_flow.key}' has no field '{name}'")
                    no_today(
                        f.source.where, join(p, "source.where"), "a lookup's filter reads fields"
                    )
                users = [
                    fl.key for fl in doc.flows if key in flow_fields(fl) and fl.key == src_flow.key
                ]
                if users and not f.allow_self:
                    err(
                        join(p, "source.flow"),
                        "a lookup to its own flow needs allow_self: true",
                    )
        if not f.show:
            err(join(p, "show"), "a lookup shows at least one column")
        if types is None:
            continue
        for si, col in enumerate(f.show):
            if col not in types:
                err(join(p, "show", si), f"the source has no column or field '{col}'")
        forms_with = [fid for fid, used in form_fields.items() if key in used]
        for fi, fill in enumerate(f.fills):
            fp = join(p, "fills", fi)
            if fill.from_ not in types:
                err(join(fp, "from"), f"the source has no column or field '{fill.from_}'")
                continue
            target = doc.fields.get(fill.to)
            if target is None or fill.to == key:
                err(join(fp, "to"), f"'{fill.to}' is not another field")
                continue
            for fid in forms_with:
                if fill.to not in form_fields[fid]:
                    err(join(fp, "to"), f"form '{fid}' places '{key}' but not '{fill.to}'")
            if not fill_fits(types[fill.from_], target.type):
                err(
                    join(fp, "to"),
                    f"a {types[fill.from_]} value can't fill the {target.type} field '{fill.to}'",
                )

    if known is None and not errs:  # the ways through a stage are read from a sound document
        from zm_schema.reach import deadlocks, endless, failing

        for path, entry, a in failing(doc):
            err(path, _unanswered(doc, entry, a))
        for path, loop in deadlocks(doc):
            why = "once a step they wait for is skipped or rejected (its stage's end shows it)"
            err(path, f"these wait for each other in a loop {why}: {', '.join(loop)}")
        for path, to in endless(doc) if rules else ():  # issue 487
            err(
                path,
                f"nothing from '{to}' to here changes what this rule reads, so a case it sends back"
                " is sent back every time: read something those steps fill, or let a button send it"
                " back",
            )

    if rules:  # issue 488; not where an error already says the field isn't filled
        from zm_schema.missing import check

        told = {e.path for e in errs}
        errs += [e for e in check(doc)[0] if e.path not in told]
    for at, before in (known or {}).items():
        for use, outer in outside.items():
            if at.startswith(f"subflows.{use}."):
                before |= outer
    return errs


FILL_TARGETS: dict[str, set[str]] = {
    "text": {"text", "textarea"},
    "textarea": {"textarea"},
    "number": {"number", "currency", "percent"},
    "currency": {"currency", "number"},
    "percent": {"percent", "number"},
    "date": {"date", "text"},
    "select": {"select", "text"},
    "yes_no": {"yes_no"},
    "user": {"user"},
}
"""What a lookup's source value (a list column's type or a flow field's) may fill (S3-56)."""


def _unanswered(doc: WorkflowV1, entry: Stage | SubflowUse | Task, a: Trigger | AnyTrigger) -> str:
    """Issue 546: a trigger that can fail, on a stage (or a step, issue 548) that doesn't say what
    happens then."""
    units = [*(f.stages for f in doc.flows), *(s.stages for s in doc.subflows.values())]
    unit = next(
        u for u in units
        if any(e is entry or (isinstance(e, Stage) and any(t is entry for t in
               _walk_steps(e.tasks))) for e in u)
    )  # fmt: skip
    on = f"step '{entry.id}'" if isinstance(entry, Task) else f"stage '{entry.key}'"
    waits = f"step '{entry.name}'" if isinstance(entry, Task) else on
    if isinstance(entry, Stage):
        first = next((t.name for t, _, _ in stage_tasks(entry, "")), None)
        waits = f"'{first}' (stage '{entry.key}')" if first else waits

    def what(x: Trigger) -> str:
        source = next(e for e in unit if e.key == after_key(x))
        said = f"stage '{source.key}'"
        if isinstance(x, StepRef) and isinstance(source, Stage):
            step = next(t for t, _, _ in stage_tasks(source, "") if t.id == x.step)
            said = f"step '{step.name}' of {said}" + (f" ({x.outcome})" if x.outcome else "")
        return said

    if isinstance(a, AnyTrigger):
        named = f"{enough_words(a.at_least)} {', '.join(map(what, a.any))}"
        how = "too few of which may succeed (the others skipped, rejected or ended another way)"
        end = "their end"
    else:
        named, end = what(a), "its end"
        how = "which can end without success (skipped, rejected or ended another way)"
    return (
        f"{waits} waits for {named}, {how}: set `if_not_met` on {on} to say what"
        f" happens then: skip, start, wait, or reject the case (or wait only for {end}:"
        " `needs: ended`)"
    )


def _condition_fields(cond: Condition) -> set[str]:
    """The fields a condition reads: its leaves' and those they compare with."""
    return {name for leaf in leaves(cond) for name in fields_of(leaf)}


def fill_fits(source: str, target: str) -> bool:
    """Whether a value of type `source` may fill a field of type `target`: the same type, a
    number type into another, or a plain value into text."""
    return target == source or target in FILL_TARGETS.get(source, set())


def _restriction(section: Section) -> tuple[object, frozenset[str] | None]:
    """Who a section hides its fields from (#56): its level floor and its audience (None: all)."""
    audience_ = section.visible_to
    seen = None if audience_ is None or "*" in audience_ else frozenset(audience_)
    floor = section.hidden_below_level
    return (None if floor is None else (floor.department, floor.level)), seen


STARTS = "starting value"


def taken_from(f: FieldDef | None) -> list[tuple[str, str]]:
    """The fields the field's value, or what it may be, comes from: `("computed", <field>)` for each
    its formula reads, `(STARTS, <field>)` for the one it starts from (issue 475), `("the limit of",
    <field>)` for each that limits it (issue 480: a refused value is told the limit)."""
    if f is None:
        return []
    if f.type != "computed" or not f.formula:
        limits = [("the limit of", x) for x in limits_from(f.validate_).values()]
        return ([(STARTS, f.default_from.field)] if f.default_from else []) + limits
    try:
        reads, sums = formula.references(formula.parse(f.formula))
    except formula.FormulaError:
        return []  # reported on the field
    return [("computed", x) for x in sorted(reads | sums)]


def _cant_start(f: FieldDef, src: FieldDef, name: str) -> str | None:
    """Why `f` can't start from `src` (the field `name`): a value of `src` must fit `f`."""
    if f.type == "line_items":
        return "a line_items field takes seed_from"
    if f.type in {"computed", "info", "document", "lookup"}:
        return f"a {f.type} field can't start from another field"
    amounts = {"number", "currency", "computed"}
    if f.type != src.type and not (
        {f.type, src.type} <= amounts or (src.type, f.type) == ("text", "textarea")
    ):
        return f"a {f.type} field can't start from a {src.type} field"
    if f.multiple != src.multiple:
        return "one of them takes several people, the other one"
    if f.options_from != src.options_from:
        return f"its options come from another list than those of '{name}'"
    if gone := {o.id for o in src.options or []} - {o.id for o in f.options or []}:
        return f"it lacks the options {', '.join(sorted(gone))} of '{name}'"
    return None


def _no_wider(placed: Section, there: Section) -> bool:
    """Whether `placed` is seen by no one `there` hides its fields from: `there` hides nothing,
    or both hide the same way."""
    shown = _restriction(there)
    return shown == (None, None) or _restriction(placed) == shown


def watched_fields(w: Watch) -> set[str]:
    """The fields a watch's rule reads (issue 249)."""
    return _condition_fields(w.when)


def stage_fills(doc: WorkflowV1, stage: Stage) -> set[str]:
    """The fields the forms of a stage's steps hold (a watch's step's too), its connectors' outputs
    (#245) and what its rule steps fill (issue 557)."""
    out: set[str] = set()
    for item, _, _ in stage_items(stage.tasks, "", Place(())):
        if isinstance(item, IntegrationStep):
            out |= set(item.integration.outputs.values())
        elif isinstance(item, RuleStep):
            out |= rule_tables.rule_fills(doc.rules, item.rule)
    for t, _, _ in stage_tasks(stage, ""):
        for form in (doc.forms[k] for k in t.forms if k in doc.forms):
            out |= {c.field for s in form.sections for row in s.rows for c in row}
    return out


def filled_in(doc: WorkflowV1, flow: Flow) -> set[str]:
    """Every field a case of the flow can get: its forms', its connectors' and, as an event
    reaches any flow that waits for it, the events it waits for."""
    forms = [flow.start.form, *(b.step.form for b in flow.broadcasts)]
    held = [doc.forms[f] for f in forms if f in doc.forms]
    out = {c.field for form in held for s in form.sections for row in s.rows for c in row}
    events = {e.key: {x.field for x in e.sets} for e in doc.events}
    for st in flat_stage_models(doc, flow):
        out |= stage_fills(doc, st)
        for item, _, _ in stage_items(st.tasks, "", Place(())):
            if isinstance(item, WaitStep) and item.wait.event is not None:
                out |= events.get(item.wait.event, set())
    return out


@dataclass(frozen=True)
class Opens:
    """A way a case opens another one (issue 487)."""

    at: Hashable
    to: Hashable
    path: str
    due: tuple[str, str] | None = None
    """A date rule's: the date it watches, by the first case's field, and its offset."""


def case_loops(doc: WorkflowV1) -> list[str]:
    """Issue 487: the paths of what makes cases open cases in a ring: start-case steps without a
    `limit`, schedules per case, and date rules that hand on the date they watch, so the copy is
    due as well. A date a person fills in again is a renewal, however often, and rules on one date
    that are never due together (`due_together`) stop by themselves."""

    def opening(stages: Iterable[Stage | SubflowUse], base: str) -> Iterator[tuple[str, StartCase]]:
        for si, st in enumerate(stages):
            if isinstance(st, SubflowUse):
                if st.use in doc.subflows:
                    yield from opening(doc.subflows[st.use].stages, f"subflows.{st.use}.stages")
                continue
            for item, path, _ in stage_items(st.tasks, join(base, si, "tasks"), Place(())):
                if isinstance(item, StartCaseStep) and item.start_case.limit is None:
                    yield join(path, "start_case.flow"), item.start_case

    def ring(edges: Collection[Opens]) -> list[Opens]:
        """Those that lie on a ring."""

        def reach(at: Hashable) -> set[Hashable]:
            seen, todo = set[Hashable](), [at]
            while todo:
                if (k := todo.pop()) not in seen:
                    seen.add(k)
                    todo += [e.to for e in edges if e.at == k]
            return seen

        return [e for e in edges if e.at in reach(e.to)]

    def offset(rule: DateRule) -> str:
        return rule.offset if PERIOD.fullmatch(rule.offset) else "P0D"  # refused elsewhere

    steps = [
        (f.key, path, s)
        for fi, f in enumerate(doc.flows)
        for path, s in opening(f.stages, join("flows", fi, "stages"))
        # its own flow, from its own stages: refused already, `limit` or not
        if s.flow != f.key or path.startswith("subflows.")
    ]
    schedules = [
        (f.schedule.for_each.flow, f.key, f.schedule, join("flows", fi, "schedule.for_each.flow"))
        for fi, f in enumerate(doc.flows)
        if f.schedule is not None and f.schedule.for_each is not None
    ]
    found = [
        e.path
        for e in ring(
            [Opens(a, s.flow, path) for a, path, s in steps]
            + [Opens(a, b, path) for a, b, _, path in schedules]
        )
    ]
    # each way a case opens another: from, to, what each field is copied from, path, and the date
    # rule when it is one
    copies: list[tuple[str, str, dict[str, str], str, DateRule | None]] = [
        *((a, s.flow, s.map, path, None) for a, path, s in steps),
        *((a, b, {k: k for k in s.copy_fields}, path, None) for a, b, s, path in schedules),
        *(
            (
                d.flow,
                d.start_flow,
                {k: k for k in d.copy_fields},
                join("date_rules", i, "start_flow"),
                d,
            )
            for i, d in enumerate(doc.date_rules)
        ),
    ]
    dates, more = set[str](), {d.field for d in doc.date_rules}
    while more:  # the fields a watched date can come from
        dates |= more
        more = {m[k] for _, _, m, _, _ in copies for k in dates & m.keys()} - dates
    # followed with which of the first case's dates each field still holds, whatever its name by
    # then: a flow reached again with the same ones goes round for good
    links = set[Opens]()
    todo = [(d.flow, frozenset((k, k) for k in dates)) for d in doc.date_rules]
    seen = set[tuple[str, frozenset[tuple[str, str]]]]()
    while todo:
        if (at := todo.pop()) in seen:
            continue
        seen.add(at)
        held = dict(at[1])
        for flow, opens, mapping, path, rule in copies:
            if flow == at[0] and (rule is None or rule.field in held):
                to = opens, frozenset((k, held[src]) for k, src in mapping.items() if src in held)
                due = None if rule is None else (held[rule.field], offset(rule))
                links.add(Opens(at, to, path, due))
                todo.append(to)
    # a ring whose rules on one date are too far apart stops: look among those due together
    tries, tried = [frozenset(ring(links))], set[frozenset[Opens]]()
    while tries:
        if (some := tries.pop()) in tried:
            continue
        tried.add(some)
        by_date: dict[str, set[str]] = {}
        for e in some:
            if e.due is not None:
                by_date.setdefault(e.due[0], set()).add(e.due[1])
        for name, offsets in by_date.items():
            if (groups := due_together(frozenset(offsets))) != [offsets]:
                for g in groups:
                    kept = [e for e in some if not e.due or e.due[0] != name or e.due[1] in g]
                    tries.append(frozenset(ring(kept)))
                break
        else:
            found += [e.path for e in some if e.due is not None]
    order = {path: i for i, (*_, path, _) in enumerate(copies)}
    return sorted(set(found), key=lambda p: order[p])


def watch_warnings(doc: WorkflowV1) -> list[Error]:
    """Watches that can't see a field they read change (issue 249); advice, not an error. A
    flow's watch runs in the flow's own stages that fill a field it reads: on none, it never
    fires. A stage's watch sees only its own stage's writes (and a correction): a field only
    other stages fill, it sees only as the stage starts."""
    out: list[Error] = []
    units: list[tuple[str, Flow | Subflow]] = [
        (join("flows", fi), f) for fi, f in enumerate(doc.flows)
    ] + [(join("subflows", k), sub) for k, sub in doc.subflows.items()]
    for fp, unit in units:
        own = [st for st in unit.stages if isinstance(st, Stage)]
        filled = set().union(*(stage_fills(doc, st) for st in own))
        for wi, w in enumerate(unit.watch if isinstance(unit, Flow) else []):
            for key in sorted(watched_fields(w) - filled):
                msg = f"no stage of this flow fills '{key}': this watch never sees it change"
                out.append(Error(join(fp, "watch", wi, "when"), msg))
        for si, st in enumerate(unit.stages):
            for wi, w in enumerate(st.watch if isinstance(st, Stage) else []):
                for key in sorted(watched_fields(w) - stage_fills(doc, st)):
                    msg = f"this stage doesn't fill '{key}': the watch sees it only as it starts"
                    out.append(Error(join(fp, "stages", si, "watch", wi, "when"), msg))
    return out


def start_rule_warnings(doc: WorkflowV1) -> list[Error]:
    """Advice, not an error, on a stage a start rule may start early. #394: it reads fields only
    the stages before it fill, so it may find them empty. Issue 551: a later stage waits for the
    held-up work only through it, so once it is done that stage opens with the work still open."""
    out: list[Error] = []
    for fi, flow in enumerate(doc.flows):
        stages = {st.key: st for st in flow.stages if isinstance(st, Stage)}
        after = {st.key: after_keys(st.after) for st in flow.stages}
        early = {r.opens.stage for r in flow.start_rules if isinstance(r.opens, OpensStage)}
        normally = _Opened(doc, flow, set())
        now = _Opened(doc, flow, early)
        for ri, r in enumerate(flow.start_rules):
            st = stages.get(getattr(r.opens, "stage", ""))
            if st is None:
                continue
            at = join("flows", fi, "start_rules", ri, "opens.stage")
            before = ancestors({k: set(v) for k, v in after.items()}, st.key)
            fills = set().union(*(stage_fills(doc, stages[k]) for k in before if k in stages))
            reads = _reads(st.model_dump(by_alias=True, exclude_none=True), doc)
            late = (reads & fills) - stage_fills(doc, st)
            for key in sorted(late):
                msg = (
                    f"stage '{st.key}' can start before '{key}' is filled (by a stage before it):"
                    " started early, it finds it empty"
                )
                out.append(Error(at, msg))
            too_soon: dict[tuple[str, ...], list[str]] = {}  # the work missed: who misses it
            held = normally.before[st.key]
            alone, others = _Opened(doc, flow, {st.key}), _Opened(doc, flow, early - {st.key})
            for k in after:
                if st.key not in ancestors({x: set(v) for x, v in after.items()}, k):
                    continue
                missed = (held & normally.before[k]) - now.before[k] - now.chosen[k]
                if st.key not in normally.before[k]:  # one of an `any`: only if it is to blame
                    missed = {
                        m for m in missed if m not in alone.before[k] or m in others.before[k]
                    }
                # waiting for the last of them is waiting for those before it too, unless it may
                # start early itself
                last = missed.difference(*(now.done[m] - {m} for m in missed))
                if last:
                    too_soon.setdefault(tuple(x for x in after if x in last), []).append(k)
            for work, later in too_soon.items():
                first = [k for k in later if not (now.before[k] - early) & set(later)]
                msg = (
                    f"started early, stage '{st.key}' lets {_quoted(later)} open without waiting"
                    f" for {_quoted(work)}: if that is too soon, add {_quoted(work)} to the"
                    f" `after` of {_quoted(first)}"
                )
                out.append(Error(at, msg))
    return out


class _Opened:
    """What each stage of a flow has surely waited for once it opens, if those in `early` may have
    started early (issue 551). A milestone counts as its stage, whose other steps it is its
    author's choice not to wait for, and as what that stage waited for up to the step."""

    def __init__(self, doc: WorkflowV1, flow: Flow, early: Collection[str]) -> None:
        from zm_schema.reach import _Graph, _Sets

        self.own = {st.key: st for st in flow.stages}
        self.before: dict[str, set[str]] = {k: set() for k in self.own}
        self.done: dict[str, set[str]] = {k: {k} for k in self.own}
        """What is surely done once the stage is: its steps may have waited too (issue 548)."""
        self.waits: dict[str, tuple[_Graph, list[Task]]] = {}
        """Per stage, its ways through and its steps with a trigger of their own."""
        for k, st in self.own.items():
            tasks = _walk_steps(st.tasks) if isinstance(st, Stage) else []
            waiting = [x for x in tasks if x.after]
            if isinstance(st, Stage) and waiting:
                self.waits[k] = _Graph(st.tasks, [], _Sets(doc)), waiting
        # a stage that may be left out is done without its steps
        left_out = {
            k
            for k, st in self.own.items()
            if isinstance(st, Stage) and (st.run_if is not None or st.if_not_met == "skip")
        }
        entries: list[Stage | SubflowUse | Task] = [*self.own.values()]
        entries += [t for st in flow.stages if isinstance(st, Stage) for t in _walk_steps(st.tasks)]
        steps = {
            (a.stage, a.step)
            for x in entries
            for a in after_triggers(x.after)
            if isinstance(a, StepRef) and a.stage in self.own
        }
        self.reached: dict[tuple[str, str], set[str]] = {at: set() for at in steps}
        """The same once a step that something waits for is."""
        while True:
            before = {k: self._waited(st) for k, st in self.own.items()}
            done = {
                k: {k}.union(
                    before[k] if k not in early else (), self._held(k) if k not in left_out else ()
                )
                for k in self.own
            }
            reached = {
                (k, s): {k}.union(before[k] if k not in early else (), self._held(k, s))
                for k, s in steps
            }
            if (before, done, reached) == (self.before, self.done, self.reached):
                break
            self.before, self.done, self.reached = before, done, reached
        self.chosen = {k: self._held(k) for k in self.own}
        """What the stage's own steps surely wait for before it ends, once it opens."""

    def _held(self, key: str, step: str | None = None) -> set[str]:
        """What no case gets through the stage (or to `step`'s going on) without waiting for: every
        way there has a step that does, if not the same one. Whether the stage may be left out
        doesn't matter here: then it doesn't open at all."""
        from zm_schema.reach import END

        st = self.own[key]
        if key not in self.waits:
            return set()
        if step is None and isinstance(st, Stage) and any(w.then.end_stage for w in st.watch):
            return set()
        graph, steps = self.waits[key]
        waited = {t.id: self._waited(t) for t in steps}
        goal = END if step is None else ("ms", step)
        return {
            work
            for work in set().union(*waited.values())
            if goal not in graph.passes({("in", s) for s, found in waited.items() if work in found})
        }

    def _waited(self, entry: Stage | SubflowUse | Task) -> set[str]:
        """Of an `any` (issue 547) only what enough of its triggers share."""
        out = set[str]()
        for a in entry.after:
            triggers, need = after_any(a) or ([a], 1)
            on = ("start", "wait", "skip") if isinstance(entry, Task) else ("start", "wait")
            each = Counter(x for t in triggers for x in self._over(t, entry.if_not_met in on))
            spare = len(triggers) - need  # behind more than these: behind one that was met
            if entry.if_not_met in on:  # or it goes on once too many have failed
                spare = max(spare, need - 1)
            out |= {x for x, n in each.items() if n > spare}
        return out

    def _over(self, a: Trigger, goes_on: bool) -> set[str]:
        """What is surely done once a trigger is met or, if `goes_on`, can't be any more."""
        done = self.done.get(after_key(a), set())
        if not isinstance(a, StepRef):
            return done
        reached = self.reached.get((a.stage, a.step), set())
        return reached & done if goes_on or a.needs == "ended" else reached


def _quoted(keys: Iterable[str]) -> str:
    return ", ".join(f"'{k}'" for k in keys)


FIELD_REFS = ("field", "from_field", "people_from_field", "region_from", "for_each", "sum",
              "count", "documents_from")  # fmt: skip
"""Keys whose string value names a field a stage reads (#394): a condition's, a performer's
(`from_field`, `people_from_field`, a region-wise approver's `region_from`), a for-each's list, a
step's documents."""


def _reads(node: Any, doc: WorkflowV1) -> set[str]:
    """The fields a stage reads (#394): its rules, performers, shown fields and for-each lists,
    and the inputs of each rule table it looks up (a rule step, a `{rule, output}` leaf or
    approver)."""
    out: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            if k in FIELD_REFS and isinstance(v, str):
                out.add(v)
            elif k == "rule" and isinstance(v, str) and v in doc.rules:
                out |= set(doc.rules[v].inputs)
            elif k == "show" and isinstance(v, list):
                out |= {x for x in v if isinstance(x, str)}
            else:
                out |= _reads(v, doc)
    elif isinstance(node, list):
        for v in node:
            out |= _reads(v, doc)
    return out


def limit_warnings(doc: WorkflowV1) -> list[Error]:
    """Issue 480: a number's limits that leave no value, whatever the fields they name hold: the
    least a field's own `min` lets it be is more than the greatest the other limit can be. Only
    what is certain is said; two plain numbers are an error already. Advice, not an error."""

    def edge(bound: object, name: str) -> float | None:
        if isinstance(bound, FieldRef):
            other = doc.fields.get(bound.field)
            bound = getattr(other.validate_, name) if other and other.validate_ else None
        return bound if isinstance(bound, int | float) else None

    out: list[Error] = []
    for key, f in doc.fields.items():
        if f.validate_ is None or not {"min", "max"} & limits_from(f.validate_).keys():
            continue
        low, high = edge(f.validate_.min, "min"), edge(f.validate_.max, "max")
        if low is not None and high is not None and low > high:
            msg = f"no value fits '{key}': its min is at least {low:g}, its max at most {high:g}"
            out.append(Error(join("fields", key, "validate.min"), msg))
    return out


def must_be_warnings(doc: WorkflowV1) -> list[Error]:
    """Buttons that end the case or send it back, on a step whose form takes only certain answers
    (issue 479): every button submits the form, so whoever answers otherwise can't press them
    either. Advice, not an error. Only for a field that is always asked for and required, and beside
    a button that goes on: else the owner may well mean it."""
    out: list[Error] = []
    units: list[tuple[str, Flow | Subflow]] = [
        (join("flows", fi), f) for fi, f in enumerate(doc.flows)
    ] + [(join("subflows", k), sub) for k, sub in doc.subflows.items()]
    for fp, unit in units:
        # each step, its path, and what a button of it can send the case back to
        steps: list[tuple[Task, str, set[str]]] = []
        for si, st in enumerate(unit.stages):
            done: set[str] = set()
            if not isinstance(st, Stage):
                continue
            for t, tp, _ in stage_tasks(st, join(fp, "stages", si)):
                done.add(t.id)
                steps.append((t, tp, set(done)))
        for bi, b in enumerate(unit.broadcasts if isinstance(unit, Flow) else ()):
            steps.append((b.step, join(fp, "broadcasts", bi, "step"), {b.step.id}))
        for t, tp, done in steps:
            back = [oi for oi, o in enumerate(t.outcomes) if o.to in ENDS_CASE or o.to in done]
            held = [f"'{doc.fields[k].label}'" for k in _always_held(doc, t.form)]
            if not held or len(back) == len(t.outcomes):
                continue
            for oi in back:
                msg = (
                    f"step '{t.id}': its form takes only certain answers for {', '.join(held)}, so"
                    f" whoever answers otherwise can't press '{t.outcomes[oi].label}' either. If"
                    " they should, drop the field's must_be, or ask it on a step after this one"
                )
                out.append(Error(join(tp, "outcomes", oi), msg))
    return out


def _always_held(doc: WorkflowV1, form_id: str | None) -> list[str]:
    """The fields of a form that everyone who submits it must give an answer `must_be` accepts,
    where there is another answer to give."""
    form = doc.forms.get(form_id or "")
    out = []
    for s in form.sections if form else []:
        if s.visible_if:  # hidden from some people: whoever fills the form sees it (#56)
            continue
        for key in (c.field for row in s.rows for c in row):
            f = doc.fields.get(key)
            must = f.validate_.must_be if f and f.validate_ else None
            if f is None or not must or not f.required or f.visible_if or f.hidden:
                continue
            every = {"yes_no": {"yes", "no"}, "checklist": {"yes", "no", "na"}}.get(
                f.type, {o.id for o in f.options or []}
            )
            if f.type == "multi_select" or every - set(must):
                out.append(key)
    return out


STAGE_SHORT = 12
"""The longest `Stage.short`: a longer name with no short one crowds a case card's stage strip."""


def priority_warnings(doc: WorkflowV1) -> list[Error]:
    """A flow with a priority and a field called `case_priority` (issue 558): a list's column of
    that name shows the field, and none can name the priority's. Advice, not an error."""
    return [
        Error(
            join("flows", fi, "priority"),
            f"flow '{flow.key}' has a field called '{page_names.PRIORITY}' too: a list's"
            f" '{page_names.PRIORITY}' column shows the field, not the case's priority."
            " Give the field another key to have both",
        )
        for fi, flow in enumerate(doc.flows)
        if flow.priority is not None and page_names.PRIORITY in filled_in(doc, flow)
    ]


def table_warnings(doc: WorkflowV1) -> list[Error]:
    """What the client's rule tables leave to chance (issues 228 and 498): rows no case reaches,
    and combinations of inputs no row covers. Advice, not an error."""
    return [
        Error(join("rules", key, p.path), p.message)
        for key, table in doc.rules.items()
        for p in rule_tables.table_problems(table, doc.fields, doc.org)
        if p.warning
    ]


def page_warnings(doc: WorkflowV1) -> list[Error]:
    """Pages that don't look finished (S3-43); advice, not an error. A page that is one table
    with nothing above it reads as a spreadsheet: a hero or metric block, or cards instead, fix
    it. A flow a cards list shows (case_table `view: cards`; no `flow`: the first) draws each
    stage's short name in the card's strip, else its full name: one longer than a short name
    may be crowds the strip."""
    out: list[Error] = []
    first = doc.flows[0].key if doc.flows else None
    carded: set[str | None] = set()
    for pi, page in enumerate(doc.apps.pages):
        placed = [ref for refs in page.regions.values() for ref in refs]
        tables = [ref for ref in placed if ref.block == "case_table"]
        carded |= {r.props.get("flow", first) for r in tables if r.props.get("view") == "cards"}
        if len(placed) == 1 and tables and tables[0].props.get("view") != "cards":
            out.append(
                Error(
                    join("apps.pages", pi),
                    f"page '{page.key}' is a single table with no hero:"
                    " add a hero or metric block, or show the cases as cards",
                )
            )
    for fi, flow in enumerate(doc.flows):
        if flow.key not in carded:
            continue
        for si, st in enumerate(flow.stages):
            if isinstance(st, Stage) and st.short is None and len(st.name) > STAGE_SHORT:
                out.append(
                    Error(
                        join("flows", fi, "stages", si, "short"),
                        f"stage '{st.key}' has no short name:"
                        f" its strip will show the full name '{st.name}'",
                    )
                )
    return out
