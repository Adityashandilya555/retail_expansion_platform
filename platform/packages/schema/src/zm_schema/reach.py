"""Which ways through a draft no case can take (issue 490): a branch an earlier one always wins, a
skip rule that always holds, a step nothing leads to. `paths` leaves them out, or a draft could
never be proved to its end.

It only rules out what it can be sure of. A rule is tried on sample values around every value it
names; a field counts as filled only where every case fills it first. Whatever it can't decide (a
rule over a total, too many combinations, a value a later step may change) stays listed.

Each stage's steps are read as a graph, as the compiler wires them."""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from graphlib import CycleError, TopologicalSorter
from typing import Any, TypeGuard

from zm_schema.conditions import (
    LIST,
    NUMBER,
    TEXT,
    day_from,
    evaluate,
    fields_of,
    from_today,
    leaves,
    limit_var,
    limits_of,
    reads_today,
)
from zm_schema.errors import Error, join
from zm_schema.groups import group_id
from zm_schema.models import (
    AnyTrigger,
    Calendar,
    CleanupTask,
    Condition,
    CountCondition,
    Decision,
    FieldCondition,
    FieldDef,
    FieldRef,
    Flow,
    ForEachBlock,
    InitiatorAtLeastRule,
    InitiatorInRule,
    IntegrationStep,
    LegacyRule,
    LevelPerformer,
    Limit,
    LimitRef,
    NotMetReject,
    OpensStage,
    OutcomeRule,
    Parallel,
    PersonDid,
    PersonRule,
    RejectTo,
    RuleOutputRule,
    RuleStep,
    Sla,
    Stage,
    StageRule,
    StartCaseStep,
    StepRef,
    SubflowUse,
    SumCondition,
    Task,
    TimeoutTo,
    Trigger,
    WaitStep,
    WorkflowV1,
    after_any,
    after_key,
    after_keys,
    after_triggers,
)
from zm_schema.rules import default_row, rule_fills
from zm_schema.semantics import (
    breaches,
    duration_seconds,
    skips_unruled,
    stage_tasks,
    step_order,
    sure_steps,
    trigger_loop,
)

TRIES = 4000
"""At most this many sets of sample values are tried for a rule; past it, it may hold."""

STEPS = 3000
"""At most this many places are tried to find a case that a route sends back for good (issue 487);
past it, the route is left alone."""

WORK = 20_000
"""At most this many sets of values are tried in that search, all its places together."""

TODAY = date(2026, 1, 1)
"""The day a rule on today is tried on (issue 497): the dates it is tried with lie around it."""

Node = tuple[Any, ...]
Guard = tuple[Any, ...]
Holds = tuple[Condition, bool]
"""A rule, and whether it must hold or fail."""
END: Node = ("end",)
"""The stage is over: its last step, `@end`, or a reject that ends it."""
CLOSE: Node = ("close",)
"""The case is over."""
_ENDS = {"@end": END, "@reject_stage": END, "@close": CLOSE, "@reject": CLOSE}


@dataclass(frozen=True)
class Dead:
    """What no case can take."""

    ids: frozenset[str] = frozenset()
    """Path ids."""
    where: tuple[str, ...] = ()
    """JSON paths: everything at or under one of them."""

    def __contains__(self, path: object) -> bool:
        pid, where = getattr(path, "id", ""), getattr(path, "where", "")
        return pid in self.ids or any(
            where == w or where.startswith((f"{w}.", f"{w}[")) for w in self.where
        )


def dead(doc: Mapping[str, Any]) -> Dead:
    """What no case of `doc` can take; nothing while the draft can't be read."""
    try:
        wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
        return _Reach(wf).dead()
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return Dead()


def endless(wf: WorkflowV1) -> Iterator[tuple[str, str]]:
    """Issue 487: each route back no case gets out of, by the JSON path of its `to`, with the step
    it goes back to. For a document with no other error."""
    if not any(
        isinstance(t, Task) and t.route
        for f in [*wf.flows, *wf.subflows.values()]
        for s in f.stages
        if isinstance(s, Stage)
        for t in _walk([*s.tasks, *s.cleanup])
    ):
        return
    reach = _Reach(wf)
    for u in reach.units:
        at = {id(t): tp for t, tp, _ in stage_tasks(u.stage, u.at)}
        for g in (u.graph, _Graph(u.stage.cleanup, [], reach.sets)):
            for t in g.steps.values():
                if isinstance(t, Task) and not t.outcomes:  # with buttons, a person picks the way
                    for i, r in enumerate(t.route):
                        if reach.endless(u, g, t, i):
                            yield join(at[id(t)], "route", i, "to"), r.to


Entry = Stage | SubflowUse | Task
"""What can have an `after`: a stage, a sub-flow's use, a step (issue 548)."""


def _step_triggers(stage: Stage | SubflowUse, at: str) -> list[tuple[str, Task]]:
    """The steps of a stage with a trigger of their own (issue 548), with their JSON paths."""
    steps = stage_tasks(stage, at) if isinstance(stage, Stage) else ()
    return [(tp, t) for t, tp, _ in steps if t.after]


def failing(wf: WorkflowV1) -> Iterator[tuple[str, Entry, Trigger | AnyTrigger]]:
    """Issue 546: each trigger that can fail for good on an entry that doesn't say what happens
    then, with the trigger's JSON path. For a document with no other error."""
    units = [(join("flows", i, "stages"), f.stages) for i, f in enumerate(wf.flows)]
    units += [(f"subflows.{k}.stages", s.stages) for k, s in wf.subflows.items()]
    entries: list[tuple[str, Entry]] = []
    for at, stages in units:
        for si, s in enumerate(stages):
            entries += [(join(at, si), s), *_step_triggers(s, join(at, si))]
    entries = [(at, e) for at, e in entries if e.after and e.if_not_met is None]
    if not entries:
        return
    reach = _Reach(wf)
    for at, e in entries:
        if id(e) in reach.own:
            for ai, a in enumerate(e.after):
                if reach.fails(e, a):
                    yield join(at, "after", ai), e, a


def deadlocks(wf: WorkflowV1) -> Iterator[tuple[str, list[str]]]:
    """Issue 548: each flow whose steps would wait for each other once a step they wait for is
    skipped or rejected, as `trigger_loop` names them. For a document with no other error."""
    if not any(_step_triggers(s, "") for f in wf.flows for s in f.stages):
        return
    reach = _Reach(wf)
    for fi, flow in enumerate(wf.flows):
        own = {s.key: s for s in flow.stages if isinstance(s, Stage)}
        loop = trigger_loop(
            flow.stages, lambda k, ref, own=own: reach._misses(own[k], ref), reach.fails
        )
        if loop:
            yield join("flows", fi, "stages"), loop


def fallible(wf: WorkflowV1) -> Callable[[Stage | SubflowUse, Trigger], bool]:
    """Whether a trigger of an entry can fail for good; for a document that may have errors, where
    one that can't be read may."""
    try:
        reach = _Reach(wf)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return lambda _entry, _a: True

    def fails(entry: Stage | SubflowUse, a: Trigger) -> bool:
        try:
            return reach.fails(entry, a)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return True

    return fails


DAY = 86_400


def tight_targets(wf: WorkflowV1) -> list[Error]:
    """Issue 520: the stages whose steps' deadlines, on the longest way through, take longer than
    the stage's own target: a case shows as overdue there while every step is on time. Advice, not
    an error. A step repeated one item at a time counts for each item its list can have; once when
    its list has no fixed options, which the message says."""
    week = 7 - len(set(wf.org.calendar.weekly_off if wf.org.calendar else Calendar().weekly_off))
    sets = _Sets(wf)

    def length(sla: Sla | None) -> float:
        """The deadline in calendar days, a working day being its share of a week."""
        if sla is None or not isinstance(sla.due, str):
            return 0
        days, rest = divmod(duration_seconds(sla.due), DAY)
        return days * (7 / week if sla.count == "working" else 1) + rest / DAY

    def takes(graph: _Graph, n: Node) -> float:
        it = graph.steps.get(n[1]) if len(n) > 1 else None
        if isinstance(it, WaitStep) and it.wait.after is not None:
            return duration_seconds(it.wait.after) / DAY
        if not isinstance(it, Task) or n[0] not in ("do", "appr"):
            return 0
        if not it.holds_stage:  # issue 507: the stage goes on, and ends, without it
            return 0
        if n[0] == "do" or it.approval is None:
            return length(it.sla)
        return sum(length(it.approval.sla_of(x)) for x in it.approval.chain)

    out: list[Error] = []
    units = [(join("flows", i), f.stages) for i, f in enumerate(wf.flows)]
    units += [(join("subflows", k), s.stages) for k, s in wf.subflows.items()]
    for at, stages in units:
        for si, s in enumerate(stages):
            if not isinstance(s, Stage) or s.sla_days is None or not s.tasks:
                continue
            graph = _Graph(s.tasks, [], sets)
            times, unknown = _repeats(wf, s.tasks)
            one = 7 / week if s.sla_count == "working" else 1
            longest = (
                _longest(
                    s,
                    graph,
                    lambda n, g=graph, by=times: takes(g, n) * (by.get(n[1], 1) if n[1:] else 1),
                )
                / one
            )
            if longest > s.sla_days + 1e-6:
                kind = "working days" if s.sla_count == "working" else "days"
                message = (
                    f"the deadlines of its steps add up to {math.ceil(longest * 10 - 1e-6) / 10:g}"
                    f" {kind}, more than the {s.sla_days} the stage may take: a case shows as"
                    " overdue here while every step is on time (raise the target or shorten a step)"
                )
                if unknown:
                    message += (
                        "; steps repeated one at a time for each of"
                        f" {', '.join(map(repr, unknown))} are counted once: how many there will be"
                        " isn't known, so it can take longer still"
                    )
                out.append(Error(join(at, "stages", si, "sla_days"), message))
    return out


def _repeats(wf: WorkflowV1, items: Iterable[Any], by: int = 1) -> tuple[dict[str, int], list[str]]:
    """How often each step in a for-each that takes one item at a time can come in a row: its
    list's fixed options; with the fields whose lists have none, which count once."""
    times: dict[str, int] = {}
    unknown: list[str] = []
    for it in items:
        n, inner = by, []
        if isinstance(it, Parallel):
            inner = [x for lane in it.lanes for x in lane]
        elif isinstance(it, Decision):
            inner = [*(x for b in it.branches for x in b.steps), *it.otherwise]
        elif isinstance(it, ForEachBlock):
            inner = it.steps
            if it.order == "sequential":
                f = wf.fields.get(it.for_each)
                if f is not None and f.options and f.options_from is None:
                    n *= len(f.options)
                else:
                    unknown.append(it.for_each)
        else:
            times[it.id] = by
        more, missing = _repeats(wf, inner, n) if inner else ({}, [])
        times |= more
        unknown += missing
    return times, list(dict.fromkeys(unknown))


def _longest(stage: Stage, graph: _Graph, takes: Callable[[Node], float]) -> float:
    """The longest way through a stage, each step once: no way back to an earlier one is followed. A
    step with triggers of its own (issue 548) starts once those in the stage are met; what it waits
    for elsewhere takes no time here.
    shortcut: rules aren't read, so two steps no case does both of count as both."""
    place = {step: i for i, step in enumerate(graph.steps)}

    def back(a: Node, b: Node) -> bool:
        if len(a) < 2 or len(b) < 2 or b[0] not in ("in", "do") or not {a[1], b[1]} <= {*place}:
            return False
        return a[0] != "in" if a[1] == b[1] else place[b[1]] < place[a[1]]

    before: dict[Node, set[Node]] = {}
    for a in graph.reach(pruned=False):
        for b, _ in graph.edges.get(a, []):
            if not back(a, b):
                before.setdefault(b, set()).add(a)
    waits: dict[Node, list[tuple[list[Node | None], int]]] = {}
    for t in graph.steps.values():
        for a in t.after if isinstance(t, Task) else []:
            triggers, need = after_any(a) or ([a], 1)
            ends: list[Node | None] = [
                ("ms", x.step) if isinstance(x, StepRef) and x.stage == stage.key else None
                for x in triggers
            ]
            waits.setdefault(_entry(t), []).append((ends, need))
    order = {n: {*found} for n, found in before.items()}
    for n, entries in waits.items():
        order.setdefault(n, set()).update(e for ends, _ in entries for e in ends if e is not None)
    best: dict[Node, float] = {}
    try:
        nodes = [*TopologicalSorter(order).static_order()]
    except CycleError:  # steps that wait for each other: an error of its own
        nodes, waits = [*TopologicalSorter(before).static_order()], {}
    for n in nodes:
        met = [  # of an `any` (issue 547), once enough of them are
            sorted(best.get(e, 0) if e is not None else 0 for e in ends)[need - 1]
            for ends, need in waits.get(n, [])
        ]
        best[n] = takes(n) + max([*met, *(best[p] for p in before.get(n, ()))], default=0)
    return max(best.values(), default=0)


def surely_cleaned(wf: WorkflowV1, stage: Stage) -> Callable[[CleanupTask, CleanupTask], bool]:
    """Issue 525: whether an earlier clean-up step of the stage was surely done by the time a later
    one opens: nothing leads past it, and what it undoes was done whenever what the later one
    undoes (none: the whole stage) was. For a document that may have errors, where one that can't
    be read says no."""
    try:
        sets = _Sets(wf)
        tasks, cleanup = _Graph(stage.tasks, [], sets), _Graph(stage.cleanup, [], sets)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return lambda _first, _then: False
    cut = any(w.then.end_stage for w in stage.watch)  # it may end the stage at any step

    def sure(first: CleanupTask, then: CleanupTask) -> bool:
        at = first.undoes
        if at not in tasks.jumpable or (then.undoes is None and cut):
            return False
        undone = END if then.undoes is None else ("ms", then.undoes)
        return undone not in tasks.reach(
            None, {("ms", at), *tasks.beside[at]}, pruned=False
        ) and _entry(then) not in cleanup.reach(None, {("ms", first.id)}, pruned=False)

    return sure


# --- a stage's steps as a graph -------------------------------------------------------------------


@dataclass
class _Place:
    """Where a rule is read: the node, and the rules that hold there already, each with what
    could have changed its answer since."""

    node: Node
    given: list[tuple[Holds, frozenset[str]]] = field(default_factory=list)


class _Graph:
    """A sequence of steps (a stage's, a watch's one step, a cleanup's). `edges`: what follows
    each node, with the guard that must hold; `guards`: each guard's rules and place."""

    def __init__(
        self, items: Sequence[Any], given: Sequence[tuple[Holds, frozenset[str]]], sets: _Sets
    ) -> None:
        self.edges: dict[Node, list[tuple[Node, Guard | None]]] = {}
        self.guards: dict[Guard, tuple[list[Holds], _Place]] = {}
        self.steps: dict[str, Any] = {}
        self.beside: dict[str, frozenset[Node]] = {}
        """Per step, the ends of the lanes beside its own: they wait for it."""
        self.partners: dict[str, list[Any]] = {}
        """Per step, the items that may still be open beside it."""
        self.stops: set[str] = set()
        """The steps in a for-each that may stop before its last item (`until`)."""
        self.never: set[Guard] | None = None
        """The guards no case passes; None until they are worked out."""
        self.over: dict[Any, str] = {}
        """Per for-each block, the list it goes through."""
        self.sets = sets
        self.all = sets.of(items)
        self.jumpable = {t.id for t in _walk(items) if isinstance(t, Task)}
        self.first = _entry(items[0]) if items else END
        self._seen: dict[tuple[Any, ...], set[Node]] = {}
        self._build(items, END, list(given), frozenset(), [], shared=False)

    def _edge(self, a: Node, b: Node, guard: Guard | None = None) -> None:
        self.edges.setdefault(a, []).append((b, guard))

    def _to(self, to: str) -> Node:
        return _ENDS.get(to, ("in", to))

    def _straight(self, to: str) -> Node:
        """A send-back's target: past its skip rule."""
        return ("do", to) if to in self.jumpable else ("in", to)

    def _build(
        self,
        items: Sequence[Any],
        nxt: Node,
        given: list[tuple[Holds, frozenset[str]]],
        beside: frozenset[Node],
        partners: list[Any],
        *,
        shared: bool,
    ) -> None:
        """`shared`: other steps of the stage may run at the same time."""
        for i, it in enumerate(items):
            after = _entry(items[i + 1]) if i + 1 < len(items) else nxt
            here = _entry(it)
            if isinstance(it, Parallel):
                self._lanes(it.key, it.lanes, [None] * len(it.lanes), after, given, beside,
                            partners)  # fmt: skip
            elif isinstance(it, Decision):
                self._decision(it, after, given, beside, partners, shared=shared)
            elif isinstance(it, ForEachBlock):
                end = ("lane", it.key, 0)
                self.over[it.key] = it.for_each
                self._edge(here, _entry(it.steps[0]))
                f = self.sets.wf.fields.get(it.for_each)
                guard = None
                if f is not None and f.type == "multi_select":  # a required one has an item
                    guard = ("none", it.key)
                    empty = FieldCondition(field=it.for_each, op="is_empty")
                    self.guards[guard] = [(empty, True)], _Place(here, given)
                self._edge(here, after, guard)  # a list with no item
                self._edge(end, after)
                if it.until is not None:
                    self.stops |= {x.id for x in _walk(it.steps)}
                more = partners if it.order == "sequential" else [*partners, *it.steps]
                self._build(it.steps, end, [], beside, more, shared=True)
            else:
                self.steps[it.id] = it
                self.beside[it.id], self.partners[it.id] = beside, partners
                self._step(it, after, given)

    def _decision(
        self,
        d: Decision,
        nxt: Node,
        given: list[tuple[Holds, frozenset[str]]],
        beside: frozenset[Node],
        partners: list[Any],
        *,
        shared: bool,
    ) -> None:
        here = _entry(d)
        whens = [b.when for b in d.branches]
        place = _Place(here, given)
        none: list[Holds] = [(w, False) for w in whens]
        self.guards["branch", d.key, "otherwise"] = none, place
        if d.mode == "all":
            for bi, w in enumerate(whens):
                self.guards["branch", d.key, bi] = [(w, True)], place
                self.guards["not", d.key, bi] = [(w, False)], place
            seqs = [*(b.steps for b in d.branches), *([d.otherwise] if d.otherwise else [])]
            keys: list[Any] = [*range(len(whens)), *(["otherwise"] if d.otherwise else [])]
            self._lanes(d.key, seqs, keys, nxt, given, beside, partners)
            return
        for bi, b in enumerate(d.branches):
            holds: list[Holds] = [*((w, False) for w in whens[:bi]), (b.when, True)]
            self.guards["branch", d.key, bi] = holds, place
            self._edge(here, _entry(b.steps[0]), ("branch", d.key, bi))
            inside = [*given, *self._given(holds, b.steps, shared)]
            self._build(b.steps, nxt, inside, beside, partners, shared=shared)
        first = _entry(d.otherwise[0]) if d.otherwise else nxt
        self._edge(here, first, ("branch", d.key, "otherwise"))
        inside = [*given, *self._given(none, d.otherwise, shared)]
        self._build(d.otherwise, nxt, inside, beside, partners, shared=shared)

    def _given(
        self, holds: list[Holds], steps: Sequence[Any], shared: bool
    ) -> list[tuple[Holds, frozenset[str]]]:
        changed = self.all if shared else self.sets.of(steps)
        return [(h, changed) for h in holds]

    def _lanes(
        self,
        key: str,
        seqs: Sequence[Sequence[Any]],
        branches: Sequence[Any],
        nxt: Node,
        given: list[tuple[Holds, frozenset[str]]],
        beside: frozenset[Node],
        partners: list[Any],
    ) -> None:
        """Lanes at once; `branches`: each lane's branch in a `mode: all` decision, else None."""
        here, ends = ("in", key), [("lane", key, i) for i in range(len(seqs))]
        for i, (steps, branch) in enumerate(zip(seqs, branches, strict=True)):
            guard = None if branch is None else ("branch", key, branch)
            self._edge(here, _entry(steps[0]), guard)
            if branch is not None:  # not needed: straight to the join
                self._edge(here, ends[i], ("not", key, branch))
            self._edge(ends[i], nxt)
            others = [x for j, s in enumerate(seqs) if j != i for x in s]
            holds: list[Holds] = [] if guard is None else self.guards[guard][0]
            self._build(
                steps,
                ends[i],
                [*given, *((h, self.all) for h in holds)],
                beside | {e for e in ends if e != ends[i]},
                [*partners, *others],
                shared=True,
            )

    def _step(self, it: Any, nxt: Node, given: list[tuple[Holds, frozenset[str]]]) -> None:
        here = _entry(it)
        if isinstance(it, Task):
            self._task(it, nxt, given)
            return
        self._edge(here, nxt)
        if isinstance(it, WaitStep):
            on = it.wait.on_timeout
            if on == "close_case":
                self._edge(here, CLOSE)
        else:
            on = it.integration.on_error if isinstance(it, IntegrationStep) else None
        if isinstance(on, TimeoutTo):
            self._edge(here, self._to(on.to))

    def _task(self, t: Task, nxt: Node, given: list[tuple[Holds, frozenset[str]]]) -> None:
        here, do, appr, ms = _entry(t), ("do", t.id), ("appr", t.id), ("ms", t.id)
        if not t.holds_stage:  # issue 507: the case goes on while it is open
            self._edge(here, nxt)
        if t.after and t.if_not_met == "skip":  # issue 548; counted even if no trigger can fail
            self._edge(here, nxt)
        elif t.after and isinstance(t.if_not_met, NotMetReject):
            self._edge(here, CLOSE)
        if t.skip_if is None:
            self._edge(here, do)
        else:
            for name, to, holds in (("skipped", nxt, True), ("done", do, False)):
                self.guards["skip", t.id, name] = [(t.skip_if, holds)], _Place(here, given)
                self._edge(here, to, ("skip", t.id, name))
        after = ms if t.approval is None else appr
        self._edge(ms, nxt)
        # a button's routes are tried once it is chosen (issue 496); one that names no button, on a
        # step with some, is never read
        for oid, to in [(o.id, o.to) for o in t.outcomes] or [(None, None)]:
            failed: list[Holds] = []
            for ri, r in enumerate(t.route):
                if r.outcome == oid:
                    guard = ("route", t.id, ri)
                    self.guards[guard] = [*failed, (r.when, True)], _Place(do, given)
                    self._edge(do, self._to(r.to), guard)
                    failed.append((r.when, False))
            guard = ("route", t.id, "otherwise" if oid is None else f"{oid}:otherwise")
            self.guards[guard] = failed, _Place(do, given)
            self._edge(do, after if to is None else self._to(to), guard)
        if (late := self.late(t)) is not None:
            self._edge(do, late)
        if t.approval is None:
            return
        self._edge(appr, ms)
        whens = [x.when for x in t.approval.chain]
        for n, w in enumerate(whens):
            if w is not None:
                for side, holds in (("above", True), ("below", False)):
                    self.guards["when", t.id, n, side] = [(w, holds)], _Place(appr, given)
        back = t.approval.send_back_to or t.id
        for b in [back] if isinstance(back, str) else back:
            self._edge(appr, self._straight(b), ("judged", t.id))
        if t.approval.allow_reject:
            on = t.approval.on_reject
            to = self._straight(on.to) if isinstance(on, RejectTo) else CLOSE
            self._edge(appr, END if on == "end_stage" else to, ("judged", t.id))
        for at, breach in breaches(t):
            if at != "sla.on_breach" and breach.do in ("end_stage", "reject_case", "close_case"):
                self._edge(appr, END if breach.do == "end_stage" else CLOSE)

    def late(self, t: Task) -> Node | None:
        """Where the task's own deadline sends the case; None: nowhere, or where a button does."""
        late = t.sla.on_breach if t.sla else None
        if late is None or late.do == "outcome":
            return None
        return self._straight(late.to) if late.to else END if late.do == "end_stage" else CLOSE

    def reach(
        self,
        start: Node | None = None,
        without: Collection[Node] = (),
        *,
        pruned: bool = True,
    ) -> set[Node]:
        """The nodes a case can get to from `start` (the first step), never through `without`;
        `pruned`: without the guards that can't hold."""
        key = (start or self.first, frozenset(without), pruned)
        if key in self._seen:
            return self._seen[key]
        seen: set[Node] = set()
        todo = [key[0]]
        while todo:
            n = todo.pop()
            if n in seen or n in key[1]:
                continue
            seen.add(n)
            todo += [
                b for b, g in self.edges.get(n, []) if not (pruned and g in (self.never or ()))
            ]
        self._seen[key] = seen
        return seen

    def passes(self, without: Collection[Node]) -> set[Node]:
        """The nodes a case can get to never through `without`, lanes at once taken together: past
        them only if each of them can end."""
        shut = set(without)
        blocks: dict[str, set[Node]] = {}
        for n in self.edges:
            if n[0] == "lane":
                blocks.setdefault(n[1], set()).add(n)
        while True:
            seen = self.reach(None, shut, pruned=False)
            more = {e for ends in blocks.values() if not ends <= seen for e in ends} - shut
            if not more:
                return seen
            shut |= more

    def done(self, step: str) -> Node:
        """The node a case passes when `step` is done."""
        return ("do", step) if step in self.jumpable else ("in", step)

    def waits(self, node: Node) -> bool:
        """Whether a case can rest at `node`: a step waits there for someone or something. A
        task's skip rule and a rule step are passed at once."""
        step = self.steps.get(node[1]) if len(node) > 1 else None
        if isinstance(step, Task):
            return node[0] in ("do", "appr")
        return step is not None and not isinstance(step, RuleStep)

    def surely(self, step: str, node: Node) -> bool:
        """Whether every case at `node` did `step` before."""
        at = self.done(step)
        if node == ("appr", step):  # its approval reads what the step itself filled
            return True
        return node not in self.reach(None, {at, *self.beside[step]}, pruned=False)


def _entry(it: Any) -> Node:
    return ("in", it.key if isinstance(it, Parallel | Decision | ForEachBlock) else it.id)


def _walk(items: Iterable[Any]) -> Iterator[Any]:
    """Every step of `items`, those inside blocks included."""
    for it in items:
        if isinstance(it, Parallel):
            yield from _walk(x for lane in it.lanes for x in lane)
        elif isinstance(it, Decision):
            yield from _walk([*(x for b in it.branches for x in b.steps), *it.otherwise])
        elif isinstance(it, ForEachBlock):
            yield from _walk(it.steps)
        else:
            yield it


class _Sets:
    """What steps change, by name: `<field>`, `outcome:<step>`, `rule:<table>`."""

    def __init__(self, wf: WorkflowV1) -> None:
        self.wf = wf
        self.events = {e.key: [s.field for s in e.sets] for e in wf.events}

    def of(self, items: Iterable[Any]) -> frozenset[str]:
        out: set[str] = set()
        for it in _walk(items):
            out.add(f"outcome:{it.id}")
            if isinstance(it, Task):
                out |= {f for k in it.forms for f in self.form(k)}
            elif isinstance(it, IntegrationStep):
                out |= set(it.integration.outputs.values())
            elif isinstance(it, RuleStep):
                out |= {f"rule:{it.rule}", *rule_fills(self.wf.rules, it.rule)}
            elif isinstance(it, WaitStep) and it.wait.event:
                out |= set(self.events.get(it.wait.event, []))
        return frozenset(out)

    def form(self, form_id: str | None) -> list[str]:
        form = self.wf.forms.get(form_id) if form_id else None
        return [c.field for s in (form.sections if form else []) for row in s.rows for c in row]


# --- the whole draft ------------------------------------------------------------------------------


@dataclass
class _Unit:
    """A stage where it runs: its flow (or its sub-flow, and the flows using it)."""

    stage: Stage
    at: str
    scope: str
    users: list[Flow]
    before: list[Stage]
    """The stages every case has finished (or skipped) when this one starts."""
    beside: frozenset[str]
    """What stages not surely over before this one change."""
    during: frozenset[str]
    """Of those, what may change while this one runs: not by stages that wait for it."""
    graph: _Graph


class _Reach:
    def __init__(self, wf: WorkflowV1) -> None:
        self.wf = wf
        self.sets = _Sets(wf)
        self.levels = {d.key: [lv.n for lv in d.levels] for d in wf.org.departments}
        self.types = {k: f.type for k, f in wf.fields.items()}
        self.limits = {limit_var(k): x for k, x in wf.limits.items()}
        self.required = self._required()
        self.opened = {  # by a schedule or another case: whoever that is may be its initiator
            i.start_case.flow
            for f in [*wf.flows, *wf.subflows.values()]
            for st in f.stages
            if isinstance(st, Stage)
            for i in _walk(st.tasks)
            if isinstance(i, StartCaseStep)
        } | {f.key for f in wf.flows if f.schedule is not None}
        self.runs: dict[int, tuple[bool, bool]] = {}
        """Per stage (by identity), whether it can run and whether it can be skipped."""
        self.own: dict[int, Mapping[str, Stage | SubflowUse]] = {}
        """Per entry (by identity), its flow's (or sub-flow's) entries by key."""
        self.home: dict[int, Stage] = {}
        """Per step with a trigger of its own (by identity), its stage (issue 548)."""
        self.units: list[_Unit] = []
        self.by_stage: dict[int, _Unit] = {}
        for fi, flow in enumerate(wf.flows):
            self._add(flow.stages, join("flows", fi, "stages"), flow.key, [flow], _early(flow))
        for key, sub in wf.subflows.items():
            users = [f for f in wf.flows if any(_uses(s, key) for s in f.stages)]
            if users:
                self._add(sub.stages, f"subflows.{key}.stages", f"subflows.{key}", users, set())

    def _required(self) -> set[str]:
        """The fields a form that holds them never leaves empty. Not a checklist: a required one
        is answered for every item, and with no item answered `yes` a rule reads it as empty,
        unless each must be."""
        out = {
            k
            for k, f in self.wf.fields.items()
            if f.required and not f.hidden and f.visible_if is None
            and (f.type not in ("checklist", "info", "computed", "lookup") or _all_ticked(f))
        }  # fmt: skip
        for form in self.wf.forms.values():
            for s in form.sections:
                if s.visible_if or s.hidden_below_level or s.visible_to:
                    out -= {c.field for row in s.rows for c in row}
        for ev in self.wf.events:  # another system's value may be empty
            out -= {s.field for s in ev.sets}
        for unit in [*self.wf.flows, *self.wf.subflows.values()]:
            for st in unit.stages:
                for i in _walk(st.tasks) if isinstance(st, Stage) else ():
                    if isinstance(i, IntegrationStep):
                        out -= set(i.integration.outputs.values())
                    elif isinstance(i, RuleStep):  # no row may match
                        out -= rule_fills(self.wf.rules, i.rule)
                    elif isinstance(i, Task) and i.documents_from in self.wf.fields:
                        out -= {o.id for o in self.wf.fields[i.documents_from].options or []}
        return out

    def _add(
        self,
        entries: Sequence[Stage | SubflowUse],
        base: str,
        scope: str,
        users: list[Flow],
        early: set[str],
    ) -> None:
        own = {s.key: s for s in entries}
        self.own |= {id(s): own for s in entries}
        for si, st in enumerate(entries):
            if not isinstance(st, Stage):
                continue
            for _, t in _step_triggers(st, ""):
                self.own[id(t)], self.home[id(t)] = own, st
            ended = ancestors_ended(own, st.key, early) if st.key not in early else set()
            before = [s for k in ended if isinstance(s := own[k], Stage)]
            others = {k: s for k, s in own.items() if k != st.key and k not in ended}
            extra: frozenset[str] = frozenset()
            for f in users if scope.startswith("subflows.") else []:
                extra |= self._changes(f.stages)  # what the calling flow does is not placed
            for f in users:
                extra |= self.sets.of(b.step for b in f.broadcasts)
            extra |= self.sets.of(w.then.add_step for w in st.watch if w.then.add_step)
            changed = extra | self._changes(others.values())
            during = extra | self._changes(
                s for k, s in others.items() if st.key not in ancestors_ended(own, k, early)
            )
            given: list[tuple[Holds, frozenset[str]]] = []
            if st.run_if is not None:
                given.append(((st.run_if, True), self.sets.of(st.tasks) | changed))
            graph = _Graph(st.tasks, given, self.sets)
            unit = _Unit(st, join(base, si), scope, users, before, changed, during, graph)
            self.units.append(unit)
            self.by_stage[id(st)] = unit

    def _changes(self, entries: Iterable[Stage | SubflowUse]) -> frozenset[str]:
        out: frozenset[str] = frozenset()
        for s in entries:
            if isinstance(s, SubflowUse):
                sub = self.wf.subflows.get(s.use)
                out |= self._changes(sub.stages) if sub else frozenset()
            else:
                steps = [w.then.add_step for w in s.watch if w.then.add_step]
                out |= self.sets.of([*s.tasks, *steps])
        return out

    def endless(self, u: _Unit, graph: _Graph, t: Task, route: int) -> bool:
        """Whether a case this route sends back comes round again for good: nothing on the way
        round, or beside it, changes what the rule reads (or the rules tried before it), and there
        is no other way out. A button is one, and so is this step's deadline when it ends the
        stage; a rule, or a watch that ends the stage, only when what it reads can change. Closing
        the case is none. It takes a case to show it: a route that none is found to take, again
        and again, is left alone.
        """
        at, do = _entry(t), ("do", t.id)
        to = ("in", t.route[route].to)
        order = list(graph.steps)
        if to[1] not in graph.steps or order.index(to[1]) > order.index(t.id):
            return False
        self._prune(u, graph)
        gone = ("route", t.id, route) in (graph.never or ()) or do not in graph.reach()
        if gone or not self._run(u)[0]:
            return False
        if to != at and do not in graph.reach(to, pruned=False):
            return False
        # what a case passes on its way back to `t`, from the route or from its deadline
        late = graph.late(t)
        ahead = graph.reach(to, {do}, pruned=False)
        if late is not None:
            ahead = ahead | graph.reach(late, {do}, pruned=False)
        loop = {n for n in ahead if do in graph.reach(n, pruned=False)} | {do}
        if late is not None and late not in loop and END in graph.reach(late, pruned=False):
            return False
        inside = [s for n in loop if (s := graph.steps.get(n[1])) is not None]
        changed = self.sets.of([*inside, *graph.partners[t.id]]) | u.during
        changed -= {  # looked up again, the same inputs give the same answer
            f"rule:{s.rule}"
            for s in inside
            if isinstance(s, RuleStep) and not changed & set(self.wf.rules[s.rule].inputs)
        }

        # where a person chooses, even when a route then takes the button (issue 496)
        pressed = {("do", s.id) for s in inside if isinstance(s, Task) and s.outcomes}

        def fixed(rules: Iterable[Condition]) -> bool:
            found = [leaf for c in rules for leaf in leaves(c)]
            reads = {n for x in found for n in _names(x)}
            unknown = {n for n in reads if ":" not in n and n not in self.wf.fields}
            return not (unknown or reads & changed or any(isinstance(x, LegacyRule) for x in found))

        if any(w.then.end_stage and not fixed([w.when]) for w in u.stage.watch):
            return False
        if not fixed(r.when for r in t.route[: route + 1]):
            return False
        # ways out whose rules never change: they must not hold for the case that goes round
        shut = [[(w.when, True)] for w in u.stage.watch if w.then.exits and fixed([w.when])]
        for n in loop - {do}:
            edges, step = graph.edges.get(n, []), graph.steps.get(n[1])
            if _unmet(step, n) and not any(self.fails(step, a) for a in step.after):
                edges = edges[1:]  # its trigger is always met
            for b, g in edges:
                if b in loop:
                    continue
                known = n not in pressed and g in graph.guards
                if known and fixed(c for c, _ in graph.guards[g][0]):  # type: ignore[index]
                    shut.append(graph.guards[g][0])  # type: ignore[index]
                elif END in graph.reach(b, pruned=False):
                    return False
        holds = graph.guards["route", t.id, route][0]
        return any(_Trip(self, u, f, graph, do, holds, shut).found() for f in u.users)

    # --- what is dead ---

    def dead(self) -> Dead:
        ids: set[str] = set()
        where: list[str] = []
        for u in self.units:
            st = u.stage
            runs, skips = self._run(u)
            if st.run_if is not None:
                sid = f"stage:{u.scope}:{st.key}"
                ids |= {sid + end for end, ok in ((":runs", runs), (":skipped", skips)) if not ok}
            if not runs:
                where += [join(u.at, part) for part in ("tasks", "watch", "cleanup")]
                ids |= {
                    f"broadcast:{f.key}:{b.key}:{st.key}" for f in u.users for b in f.broadcasts
                }
                continue
            self._prune(u, u.graph)
            self._dead_items(u, st.tasks, join(u.at, "tasks"), u.graph, ids, where)
            for wi, w in enumerate(st.watch):
                if w.then.add_step is not None:
                    at = join(u.at, "watch", wi, "then.add_step")
                    self._apart(u, [w.then.add_step], [at], ids, where)
            # issue 525: a step that undoes one also runs for a stage the close cut short
            runs = {c.undoes is None: self._undone(u, c.undoes is None) for c in st.cleanup}
            if st.cleanup and not any(runs.values()):
                where.append(join(u.at, "cleanup"))
            elif st.cleanup:
                ats = [join(u.at, "cleanup", i) for i in range(len(st.cleanup))]
                where += [
                    at for at, c in zip(ats, st.cleanup, strict=True) if not runs[c.undoes is None]
                ]
                self._apart(u, st.cleanup, ats, ids, where)
        for flow in self.wf.flows:
            ids |= self._triggers(flow)
        return Dead(frozenset(ids), tuple(where))

    def _apart(
        self, u: _Unit, steps: Sequence[Task], ats: list[str], ids: set[str], where: list[str]
    ) -> None:
        """Steps beside the stage's own: a watch's, or its cleanup."""
        graph = self._alone(u, steps)
        seen = graph.reach()
        for t, at in zip(steps, ats, strict=True):
            self._dead_step(t, at, graph, seen, ids, where)

    def _alone(self, u: _Unit, steps: Sequence[Task]) -> _Graph:
        graph = _Graph(steps, [], self.sets)
        self._prune(u, graph)
        return graph

    def _run(self, u: _Unit) -> tuple[bool, bool]:
        """Whether the stage can run, and whether its `run_if` can skip it."""
        cond = u.stage.run_if
        if cond is None:
            return True, False
        key = id(u.stage)
        if key not in self.runs:
            self.runs[key] = True, True  # while it is worked out (a cycle in a broken draft)
            place = _Place(("run",))
            self.runs[key] = (
                self.may(u, None, [(cond, True)], place),
                self.may(u, None, [(cond, False)], place),
            )
        return self.runs[key]

    def _prune(self, u: _Unit, graph: _Graph) -> None:
        if graph.never is not None:
            return
        never = {g for g, (holds, at) in graph.guards.items() if not self.may(u, graph, holds, at)}
        for t in graph.steps.values():
            if isinstance(t, Task) and t.approval is not None:
                chain = enumerate(t.approval.chain)
                if all(s.when and ("when", t.id, n, "above") in never for n, s in chain):
                    never.add(("judged", t.id))  # no approver ever sees it
        graph.never = never

    def _dead_items(
        self,
        u: _Unit,
        items: Sequence[Any],
        base: str,
        graph: _Graph,
        ids: set[str],
        where: list[str],
    ) -> None:
        seen = graph.reach()
        for i, it in enumerate(items):
            at = join(base, i)
            if _entry(it) not in seen and not (isinstance(it, Task) and ("do", it.id) in seen):
                where.append(at)
            elif isinstance(it, Parallel):
                for li, lane in enumerate(it.lanes):
                    self._dead_items(u, lane, join(at, "lanes", li), graph, ids, where)
            elif isinstance(it, Decision):
                for bi, b in enumerate(it.branches):
                    if ("branch", it.key, bi) in (graph.never or ()):
                        where.append(join(at, "branches", bi))
                    else:
                        inner = join(at, "branches", bi, "steps")
                        self._dead_items(u, b.steps, inner, graph, ids, where)
                if ("branch", it.key, "otherwise") in (graph.never or ()):
                    where.append(join(at, "otherwise"))
                else:
                    self._dead_items(u, it.otherwise, join(at, "otherwise"), graph, ids, where)
            elif isinstance(it, ForEachBlock):
                self._dead_items(u, it.steps, join(at, "steps"), graph, ids, where)
            elif isinstance(it, Task):
                self._dead_step(it, at, graph, seen, ids, where)

    def _dead_step(
        self, t: Task, at: str, graph: _Graph, seen: set[Node], ids: set[str], where: list[str]
    ) -> None:
        never = graph.never or set()
        ids |= {f"skip:{t.id}:{x}" for x in ("skipped", "done") if ("skip", t.id, x) in never}
        ids |= {f"route:{g[1]}:{g[2]}" for g in never if g[:2] == ("route", t.id)}
        ids |= {f"approval:{t.id}:{g[2]}:{g[3]}" for g in never if g[:2] == ("when", t.id)}
        if _entry(t) not in seen:  # only sent back to: its skip rule is never read
            ids |= {f"skip:{t.id}:skipped", f"skip:{t.id}:done"}
        if ("do", t.id) not in seen:
            where += [join(at, "outcomes"), join(at, "route"), join(at, "approval")]
        elif t.approval is not None and ("appr", t.id) not in seen:
            where.append(join(at, "approval"))
        elif ("judged", t.id) in never:
            approval = t.approval
            assert approval is not None
            on, back = approval.on_reject, approval.send_back_to or t.id
            ids.add(f"reject:{t.id}:{on.to if isinstance(on, RejectTo) else on}")
            ids |= {f"send_back:{t.id}:{b}" for b in ([back] if isinstance(back, str) else back)}

    # --- stages ---

    def _ends(self, stage: Stage) -> bool:
        """Whether a reject or an exit watch can end the stage as `rejected`."""
        u = self.by_stage[id(stage)]
        if not self._run(u)[0]:
            return False
        if any(w.then.end_stage for w in stage.watch):
            return True
        self._prune(u, u.graph)
        seen = u.graph.reach()
        return (
            any(
                isinstance(t, Task)
                and t.approval is not None
                and t.approval.allow_reject
                and t.approval.on_reject == "end_stage"
                and ("appr", t.id) in seen
                and ("judged", t.id) not in (u.graph.never or ())
                for t in u.graph.steps.values()
            )
            or any(  # issue 516
                b.do == "end_stage"
                and ("appr" if at.startswith("approval") else "do", t.id) in seen
                for t in u.graph.steps.values()
                for at, b in breaches(t)
            )
            or any(  # issue 552
                x.to == "@reject_stage" and ("do", t.id) in seen
                for t in u.graph.steps.values()
                if isinstance(t, Task)
                for x in [*t.outcomes, *t.route]
            )
        )

    def _skipped(self, stage: Stage) -> bool:
        """Whether its `run_if` can skip the stage."""
        return skips_unruled(stage) and self._run(self.by_stage[id(stage)])[1]

    def left_out(self, entry: Stage | SubflowUse) -> bool:
        """Whether a trigger that fails can skip the entry (issue 546)."""
        return entry.if_not_met == "skip" and any(self.fails(entry, a) for a in entry.after)

    def fails(self, entry: Entry, a: Trigger | AnyTrigger) -> bool:
        """Whether trigger `a` of `entry` can be out of reach for good (issue 546): its step, or
        its stage, can be skipped or rejected; of an `any`, so many that too few are left."""
        if isinstance(a, AnyTrigger):
            return sum(self.fails(entry, x) for x in a.any) > len(a.any) - a.at_least
        source = self.own[id(entry)].get(after_key(a))
        if source is None or (not isinstance(a, str) and a.needs == "ended"):
            return False
        if isinstance(source, SubflowUse):
            return self.left_out(source)
        if isinstance(a, StepRef):
            beside = isinstance(entry, Task) and self.home[id(entry)] is source
            return self._misses(source, a, entry if beside else None)
        return self._skipped(source) or self.left_out(source) or self._ends(source)

    def _undone(self, u: _Unit, finished: bool) -> bool:
        """Whether the stage's cleanup can run: the case is closed or withdrawn once the stage
        has finished, so some other stage is still running then; or, not `finished`, by the stage
        itself."""
        [flow] = u.users
        withdraw = flow.controls is not None and flow.controls.withdraw is not None
        for s in flow.stages:
            if (finished and s is u.stage) or any(s is b for b in u.before):
                continue
            if isinstance(s.if_not_met, NotMetReject) and s.after:
                ruled = isinstance(s, Stage) and self._run(self.by_stage[id(s)])[1]
                if ruled or any(self.fails(s, a) for a in s.after):
                    return True
            stages = self.wf.subflows[s.use].stages if isinstance(s, SubflowUse) else [s]
            for x in stages:
                other = self.by_stage[id(x)]
                if not self._run(other)[0]:
                    continue
                self._prune(other, other.graph)
                if (
                    withdraw
                    or any(w.then.close_case for w in x.watch)
                    or CLOSE in other.graph.reach()
                ):
                    return True
        return False

    def _triggers(self, flow: Flow) -> set[str]:
        """The results of the flow's step triggers (a stage's `after` a step) no case can see."""
        own = {s.key: s for s in flow.stages}
        early = _early(flow)
        out: set[str] = set()
        waits: list[tuple[Stage | SubflowUse, str, Entry]] = []
        for st in flow.stages:
            waits.append((st, st.key, st))
            waits += [(st, f"{st.key}/{t.id}", t) for _, t in _step_triggers(st, "")]
        for st, key, entry in waits:
            refs = [a for a in after_triggers(entry.after) if isinstance(a, StepRef)]
            ended = ancestors_ended(own, st.key, early)
            for ref in refs:
                source = own.get(ref.stage)
                if not isinstance(source, Stage):
                    continue
                tid = trigger_id(flow.key, key, ref.stage, ref.step, ref.outcome)
                if ref.stage in ended or not self._leaves_open(source, ref, flow):
                    out.add(f"{tid}:open")
                if not self._misses(source, ref):
                    out.add(f"{tid}:not_met")
        return out

    def _leaves_open(self, stage: Stage, ref: StepRef, flow: Flow) -> bool:
        """Whether the stage can still have something open once the step has gone on."""
        u = self.by_stage[id(stage)]
        if ref.step not in u.graph.steps or not self._run(u)[0]:
            return False
        self._prune(u, u.graph)
        ms, reached = ("ms", ref.step), u.graph.reach()
        if ms not in reached:
            return False
        for w in stage.watch:
            if w.then.add_step:
                beside = self._alone(u, [w.then.add_step])
                if any(beside.waits(n) for n in beside.reach()):
                    return True
        if any(stage.key in b.stages for b in flow.broadcasts):
            return True
        partners = {s.id for s in _walk(u.graph.partners[ref.step])}
        if any(u.graph.waits(n) and n[1] in partners for n in reached):
            return True
        return any(u.graph.waits(n) for n in u.graph.reach(ms))

    def _misses(self, stage: Stage, ref: StepRef, waiter: Task | None = None) -> bool:
        """Whether the stage can end (or be skipped) without the step going its normal way on.
        `waiter`: a step of the same stage that waits for it (issue 548): whether the case can get
        to it, or the step's lane beside it can end, without."""
        u = self.by_stage[id(stage)]
        runs, _ = self._run(u)
        if waiter is None and (
            self._skipped(stage)
            or self.left_out(stage)
            or any(w.then.end_stage for w in stage.watch)
        ):
            return True
        if ref.step in u.graph.stops:
            return True
        step = u.graph.steps.get(ref.step)
        if not runs or step is None:
            return False
        self._prune(u, u.graph)
        ms = ("ms", ref.step)
        if ref.outcome is not None and ms in u.graph.reach():
            if any(o.to is None and o.id != ref.outcome for o in step.outcomes):
                return True  # another button goes the same way
        over = END
        if waiter is not None:
            order = step_order(stage.tasks, ref.step, waiter.id)
            over = ("lane", *order) if isinstance(order, tuple) else ("in", waiter.id)
        return over in u.graph.reach(None, {ms, *u.graph.beside[ref.step]})

    # --- can a rule hold here? ---

    def may(self, u: _Unit, graph: _Graph | None, holds: list[Holds], at: _Place) -> bool:
        """Whether some case at `at` makes each of `holds` true (or false, as it says)."""
        all_, before = [*holds], []
        for held, changed in at.given:
            names = {n for leaf in leaves(held[0]) for n in _names(leaf)}
            if not names & (changed | u.beside):
                # read on the way here, maybe days ago
                (before if reads_today(held[0]) else all_).append(held)
        try:
            return self._try(u, graph, all_, at.node, before)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return True  # not one it can decide

    def _try(
        self,
        u: _Unit,
        graph: _Graph | None,
        holds: list[Holds],
        node: Node,
        before: Sequence[Holds] = (),
    ) -> bool:
        """`before`: rules on today that held, on this day or an earlier one."""
        found = [leaf for c, _ in [*holds, *before] for leaf in leaves(c)]
        if any(
            isinstance(x, SumCondition | CountCondition | PersonRule | LegacyRule) for x in found
        ):
            return True
        samples: dict[str, list[Any]] = {}
        tests = [x for x in found if isinstance(x, FieldCondition)]
        for key in dict.fromkeys(k for x in tests for k in fields_of(x)):
            empty = [] if self._filled(u, graph, key, node) else [None]
            samples[key] = [*_samples(key, self.wf.fields, tests, self.limits), *empty]
        for name in dict.fromkeys(limit_var(k) for x in tests for k in limits_of(x)):
            samples[name] = _limit_samples(name, self.wf.fields, tests, self.limits)
        for x in found:
            if isinstance(x, OutcomeRule):
                task = x.outcome.task
                samples[f"{task}_outcome"] = self._outcomes(u, graph, task, node)
            elif isinstance(x, StageRule):
                samples[f"{x.stage}_result"] = self._results(u, x.stage)
            elif isinstance(x, RuleOutputRule):
                samples[f"{x.rule}__{x.output}"] = self._outputs(u, graph, x, node)
        groups = [x for x in found if isinstance(x, InitiatorAtLeastRule | InitiatorInRule)]
        if groups:
            samples["initiator_groups"] = self._groups(u, groups)
        names = list(samples)
        tries = 0
        for values in itertools.product(*samples.values()):
            tries += 1
            if tries > TRIES:
                return True
            case = dict(zip(names, values, strict=True))
            if all(
                evaluate(c, case, self.types, self.levels, TODAY) is want for c, want in holds
            ) and all(
                any(evaluate(c, case, self.types, self.levels, d) is want for d in _days(c, case))
                for c, want in before
            ):
                return True
        return False

    def _did(self, u: _Unit, graph: _Graph | None, node: Node, does: Callable[[Any], bool]) -> bool:
        """Whether every case at `node` has done a step that `does` it."""
        if graph is not None:
            if any(does(s) and graph.surely(k, node) for k, s in graph.steps.items()):
                return True
            if node[0] == "do" and does(graph.steps[node[1]]):
                return True  # a route reads what its own step filled
        for stage in u.before:
            other = self.by_stage[id(stage)]
            if stage.run_if is not None or stage.if_not_met == "skip":
                continue
            if any(w.then.exits for w in stage.watch):
                continue
            if any(does(s) and other.graph.surely(k, END) for k, s in other.graph.steps.items()):
                return True
        refs = sure_steps(u.stage)  # issue 483: what came before a step it waits for
        if graph is not None:  # issue 548: and one a step here, or on the way here, waits for
            refs = refs + [
                r
                for t in graph.steps.values()
                if isinstance(t, Task) and t.after
                if node == ("do", t.id) or graph.surely(t.id, node)
                for r in sure_steps(t)
                if r.stage != u.stage.key
            ]
        for ref in refs:
            source = self.own[id(u.stage)].get(ref.stage)
            if isinstance(source, Stage):
                g = self.by_stage[id(source)].graph
                if any(does(s) and g.surely(k, ("ms", ref.step)) for k, s in g.steps.items()):
                    return True
        return False

    def _filled(self, u: _Unit, graph: _Graph | None, key: str, node: Node) -> bool:
        """Whether no case gets to `node` with field `key` empty."""
        if key not in self.required:
            return False
        if all(key in self.sets.form(f.start.form) for f in u.users):
            return True

        def fills(s: Any) -> bool:  # not a step its deadline may answer without its form (516)
            answered = isinstance(s, Task) and any(b.do == "outcome" for _, b in breaches(s))
            return isinstance(s, Task) and key in self.sets.form(s.form) and not answered

        return self._did(u, graph, node, fills)

    def _outcomes(self, u: _Unit, graph: _Graph | None, task: str, node: Node) -> list[Any]:
        """What `task`'s outcome can be at `node`: the buttons that lead there; None: not done."""
        done = self._did(u, graph, node, lambda s: s.id == task)
        out: list[Any] = [] if done else [None]
        where = graph if graph is not None and task in graph.steps else None
        if where is None:
            unit = next(x for x in self.units if task in x.graph.steps)
            where, node = unit.graph, END
            if not any(unit.stage is b for b in u.before):  # beside this one: whatever it was
                return [*out, *(o.id for o in unit.graph.steps[task].outcomes)]
        step = where.steps[task]
        if isinstance(step, StartCaseStep):
            return [*out, "completed", "rejected", "withdrawn"]
        for o in step.outcomes:
            to = where._to(o.to) if o.to is not None else ("ms", task)
            if o.to is None and step.approval is not None:
                to = ("appr", task)
            if node in where.reach(to, {("do", task)}, pruned=False):
                out.append(o.id)
        return out or [None]

    def _results(self, u: _Unit, key: str) -> list[Any]:
        stage = next((s for s in u.before if s.key == key), None)
        if stage is None:  # it may still run, or be a sub-flow's
            return [None, "completed", "rejected", "skipped"]
        runs, _ = self._run(self.by_stage[id(stage)])
        skips = self._skipped(stage) or self.left_out(stage)
        rejected = ["rejected"] if self._ends(stage) else []
        return [*(["completed"] if runs else []), *rejected, *(["skipped"] if skips else [])]

    def _outputs(self, u: _Unit, graph: _Graph | None, x: RuleOutputRule, node: Node) -> list[Any]:
        table = self.wf.rules[x.rule]
        given = list(dict.fromkeys(r.then.get(x.output) for r in table.rows))
        if table.ask is not None:  # issue 498: a person can give any value
            out = next((o for o in table.outputs if o.key == x.output), None)
            if out is None or out.type not in ("yes_no", "select"):
                raise ValueError("any value")
            given = [True, False] if out.type == "yes_no" else [o.id for o in out.options]
        sure = (default_row(table) is not None or table.ask is not None) and self._did(
            u, graph, node, lambda s: isinstance(s, RuleStep) and s.rule == x.rule
        )
        return given if sure or None in given else [None, *given]

    def _groups(self, u: _Unit, tests: Sequence[Any]) -> list[Any]:
        """The initiator's groups, as far as the rules read them: at most one level of each
        department they name, and one a flow's start allows. ValueError past `TRIES` of them."""
        read = {
            t.initiator_in if isinstance(t, InitiatorInRule) else t.initiator_at_least.department
            for t in tests
        }
        depts = sorted(read)
        picks = [[None, *(group_id(d, n) for n in self.levels[d])] for d in depts]
        if math.prod(map(len, picks)) > TRIES:
            raise ValueError("too many groups")
        allowed: list[Mapping[str, set[str]] | None] = []
        for f in u.users:
            for p in f.start.performers:
                if not isinstance(p, LevelPerformer) or f.key in self.opened:
                    allowed.append(None)  # anyone
                    continue
                levels = [n for n in self.levels[p.department] if n >= p.level]
                mine = levels if p.or_above else [p.level]
                allowed.append({p.department: {group_id(p.department, n) for n in mine}})

        def starts(pick: tuple[str | None, ...]) -> bool:
            has = dict(zip(depts, pick, strict=True))
            return any(
                a is None or all(has[d] in gs for d, gs in a.items() if d in has) for a in allowed
            )

        return [
            "," + ",".join(g for g in pick if g) + ","
            for pick in itertools.product(*picks)
            if starts(pick)
        ]


def _rejects(step: Any, node: Node, guard: Guard | None) -> bool:
    """Whether the way out of `node` that `guard` is on, one to the stage's end, rejects it."""
    if node[0] == "appr":
        return True
    if not isinstance(step, Task) or node[0] != "do":
        return False
    if guard is None:  # its deadline
        return True
    if isinstance(guard[2], int):
        return step.route[guard[2]].to == "@reject_stage"
    return any(f"{o.id}:otherwise" == guard[2] and o.to == "@reject_stage" for o in step.outcomes)


class _Trip:
    """Looks for one case that starts and gets to a task's routes with `holds` true and none of
    `shut` (issue 487). A field gets one value for the whole case, whenever a form fills it; the
    value is picked when first needed. What it can't follow (a total, a computed or a sometimes
    hidden field, a value a step beside may have filled) is no way there, so it may miss a case but
    never makes one up."""

    def __init__(
        self,
        r: _Reach,
        u: _Unit,
        flow: Flow,
        graph: _Graph,
        goal: Node,
        holds: list[Holds],
        shut: list[list[Holds]],
    ) -> None:
        self.r, self.u, self.goal, self.holds, self.shut = r, u, goal, holds, shut
        self.flow = flow
        entries = r.wf.subflows[u.scope[9:]].stages if u.scope[:9] == "subflows." else flow.stages
        self.own = {s.key: s for s in entries}
        before = sorted(u.before, key=lambda s: len(ancestors_ended(self.own, s.key, set())))
        self.walks = [(r.by_stage[id(s)], r.by_stage[id(s)].graph) for s in before]
        self.walks.append((u, u.graph))
        if graph is not u.graph:  # its cleanup, once it has ended
            self.walks.append((u, graph))
        rules = [c for hs in (holds, *shut) for c, _ in hs]
        rules += [c for _, g in self.walks for hs, _ in g.guards.values() for c, _ in hs]
        for unit, _ in self.walks:
            rules += [unit.stage.run_if] if unit.stage.run_if is not None else []
            rules += [w.when for w in unit.stage.watch if w.then.exits]
        found = [x for c in rules for x in leaves(c)]
        self.tests = [x for x in found if isinstance(x, FieldCondition)]
        for step in [x for _, g in self.walks for x in g.steps.values()]:
            if isinstance(step, RuleStep):
                for row in r.wf.rules[step.rule].rows:
                    self.tests += self._cells(step.rule, row)
        self.groups = [x for x in found if isinstance(x, InitiatorAtLeastRule | InitiatorInRule)]
        self.picks: dict[str, list[Any]] = {}
        self.work = WORK
        self.odd = {  # not always asked for, or always left out: no telling what a case holds
            k
            for k, f in r.wf.fields.items()
            if f.hidden or f.visible_if or f.required_if or f.type in ("computed", "lookup")
        }
        for form in r.wf.forms.values():
            for s in form.sections:
                if s.visible_if or s.required_if or s.hidden_below_level or s.visible_to:
                    self.odd |= {c.field for row in s.rows for c in row}

    def _cells(self, rule: str, row: Any) -> list[FieldCondition]:
        inputs = self.r.wf.rules[rule].inputs
        return [
            FieldCondition(field=k, op=c.op, value=c.value)
            for k, c in zip(inputs, row.when, strict=True)
            if c.op != "any"
        ]

    def _picks(self, name: str) -> list[Any]:
        """The values to try for a field, None: left empty; or for the initiator's groups."""
        if name == "initiator_groups":
            return self.r._groups(replace(self.u, users=[self.flow]), self.groups)
        if name in self.r.limits:  # what an admin may have set it to when the case started
            return _limit_samples(name, self.r.wf.fields, self.tests, self.r.limits)
        if name in self.odd:
            return []
        f = self.r.wf.fields[name]
        checks = f.validate_
        out = _samples(name, self.r.wf.fields, self.tests, self.r.limits)
        if f.options_from is not None or (checks and (checks.min_date or checks.max_date)):
            out = []  # rows and days that move
        elif f.type == "rating":
            out = [v for v in out if v in (1, 2, 3, 4, 5)]
        elif f.type == "percent":  # 0 to 100 unless it says so
            # a limit another field gives (issue 480) isn't known here
            low = checks.min if checks and isinstance(checks.min, int | float) else 0
            high = checks.max if checks and isinstance(checks.max, int | float) else 100
            out = [v for v in out if low <= v <= high]
        elif f.type in TEXT and checks:
            least, most = checks.min_length or 0, checks.max_length
            # a pattern isn't run: this one may be broken, or take for ever
            out = [v for v in out if least <= len(v) <= (most or len(v)) and not checks.pattern]
        elif f.type in LIST:  # "…" stands for an option no rule names
            real = [o.id for o in f.options or []]
            spare = next((o for o in real if o not in _literals(self.tests, name)), None)
            tried = [[spare if v == "\u2026" else v for v in x] for x in out]
            out = [x for x in tried if all(v in real for v in x)]
        return out if name in self.r.required else [None, *out]

    def _reads(self, holds: Iterable[Holds]) -> list[str]:
        """The fields (and the initiator's groups and the limits) the rules read; ValueError when
        one can't be followed."""
        out: list[str] = []
        for x in (x for c, _ in holds for x in leaves(c)):
            if isinstance(x, SumCondition | CountCondition | PersonRule | LegacyRule):
                raise ValueError("not one it can follow")
            if isinstance(x, InitiatorAtLeastRule | InitiatorInRule):
                out.append("initiator_groups")
            out += [*fields_of(x), *map(limit_var, limits_of(x))]
        return out

    def _known(
        self, case: dict[str, Any], has: frozenset[str], murky: frozenset[str], names: list[str]
    ) -> Iterator[dict[str, Any]]:
        """`case` with a value for each of `names` a form filled already, in every way."""
        if any(n in murky and n not in has for n in names):
            return
        new = [n for n in dict.fromkeys(names) if n in has and n not in case]
        for n in new:
            if n not in self.picks:
                self.picks[n] = self._picks(n)
        for values in itertools.product(*(self.picks[n] for n in new)):
            self.work -= 1
            if self.work < 0:
                raise ValueError("too many values to try")
            yield case | dict(zip(new, values, strict=True))

    def _hold(
        self, holds: list[Holds], case: dict[str, Any], has: frozenset[str], day: date = TODAY
    ) -> bool:
        seen = {k: v for k, v in case.items() if k in has}
        types, levels = self.r.types, self.r.levels
        return all(evaluate(c, seen, types, levels, day) is want for c, want in holds)

    def _met(self, entry: Entry, case: Mapping[str, Any]) -> bool | None:
        """Whether the triggers of `entry` are met in this case; None: it can't tell."""
        each = [self._one(entry, a, case) for a in entry.after]
        return False if False in each else None if None in each else True

    def _one(self, entry: Entry, a: Trigger | AnyTrigger, case: Mapping[str, Any]) -> bool | None:
        if not self.r.fails(entry, a):
            return True
        if isinstance(a, AnyTrigger):
            each = [self._one(entry, x, case) for x in a.any]
            if each.count(True) >= a.at_least:
                return True
            return False if each.count(False) > len(each) - a.at_least else None
        ended = case.get(f"{after_key(a)}_result")
        return None if ended is None or isinstance(a, StepRef) else ended == "completed"

    def found(self) -> bool:
        try:
            return self._found()
        except (ValueError, OverflowError):  # a rule or a field it can't follow; a mistake shows
            return False

    def _found(self) -> bool:
        r, last = self.r, len(self.walks) - 1
        if last and self.walks[-1][0] is self.walks[-2][0]:  # a cleanup: does it ever run
            if len(self.u.users) > 1 or not r._undone(self.u):
                return False
        for v, g in self.walks:
            r._prune(v, g)
        # a case holds its limits from the start, and nothing changes them
        has = frozenset({"initiator_groups", *r.limits, *r.sets.form(self.flow.start.form)})
        murky: frozenset[str] = frozenset()
        if self.u.scope.startswith("subflows."):  # what the calling flow does before is not placed
            murky |= r._changes(self.flow.stages)
        earlier, walked = [self.u.stage.key], {v.stage.key for v, _ in self.walks}
        for k in earlier:  # a sub-flow, or a stage that may be only partly done
            entry = self.own[k]
            steps = [t for _, t in _step_triggers(entry, "")]  # what they wait for too (548)
            keys = after_keys(a for e in (entry, *steps) for a in e.after)
            earlier += [a for a in dict.fromkeys(keys) if a in self.own and a not in earlier]
        murky |= r._changes(self.own[k] for k in earlier if k not in walked)
        # what the route reads first, so that a wrong value is dropped before the way there
        needs = self._reads([h for hs in (self.holds, *self.shut) for h in hs])
        every = frozenset(needs)
        firsts = list(itertools.islice(self._known({}, every, frozenset(), needs), TRIES))
        firsts.sort(key=lambda c: self._hold(self.holds, c, every))  # taken from the end
        todo: list[Any] = [(0, ("begin",), c, has, murky) for c in firsts]
        seen: set[Any] = set()
        for _ in range(STEPS):
            if not todo:
                return False
            i, node, case, has, murky = at = todo.pop()
            if (key := (i, node, repr(sorted(case.items())), has, murky)) in seen:
                continue
            seen.add(key)
            if node == self.goal and i == last:
                if self._goes_round(case, has, murky):
                    return True
            todo += self._next(*at)
        return False

    def _goes_round(self, case: dict[str, Any], has: frozenset[str], murky: frozenset[str]) -> bool:
        rules = [self.holds, *self.shut]
        names = {n for hs in rules for c, _ in hs for x in leaves(c) for n in _names(x)}
        tables = {n for n in names if n.startswith("rule:")}
        if names & (murky - has) or tables - has:
            return False
        # days go by on the way round (issue 497): it must be sent back on each of them
        days = {d for hs in rules for c, _ in hs for d in _days(c, case, ahead=True)} | {TODAY}
        return all(
            self._hold(self.holds, case, has, d)
            and not any(self._hold(hs, case, has, d) for hs in self.shut)
            for d in days
        )

    def _next(
        self, i: int, node: Node, case: dict[str, Any], has: frozenset[str], murky: frozenset[str]
    ) -> Iterator[tuple[int, Node, dict[str, Any], frozenset[str], frozenset[str]]]:
        """Where the case can go from `node`, with what it holds there."""
        (u, graph), cleanup = self.walks[i], i > 0 and self.walks[i][0] is self.walks[i - 1][0]
        result = f"{u.stage.key}_result"
        if node == ("begin",):
            met = cleanup or self._met(u.stage, case)
            if not met and u.stage.if_not_met not in ("start", "wait"):
                if met is False and u.stage.if_not_met == "skip" and i + 1 < len(self.walks):
                    yield i + 1, ("begin",), case | {result: "skipped"}, has | {result}, murky
                return
            if u.stage.run_if is None or cleanup:
                yield from self._enter(i, graph.first, case, has, murky)
                return
            for x in leaves(u.stage.run_if):
                if isinstance(x, StageRule) and f"{x.stage}_result" not in has:
                    return
                if set(_names(x)) & (murky - has):
                    return
            for c in self._known(case, has, murky, self._reads([(u.stage.run_if, True)])):
                if self._hold([(u.stage.run_if, True)], c, has):
                    yield from self._enter(i, graph.first, c, has, murky)
                elif i + 1 < len(self.walks) and self.walks[i + 1][0] is not u:
                    yield i + 1, ("begin",), c | {result: "skipped"}, has | {result}, murky
            return
        step = graph.steps.get(node[1]) if len(node) > 1 else None
        edges = graph.edges.get(node, [])
        if step is not None and not isinstance(step, Task):
            edges = edges[:1]  # it did what it is for
        if isinstance(step, Task) and node[0] == "in" and step.after:
            met = self._met(step, case)
            if not met and step.if_not_met not in ("start", "wait"):
                edges = edges[:1] if met is False and step.if_not_met == "skip" else []
            elif _unmet(step, node):
                edges = edges[1:]
        if step is None and (items := graph.over.get(node[-1])) is not None:
            if items not in has or items in case and case[items] is None:
                edges = edges[1:]  # no item to go through
        for to, g in edges:
            if to == CLOSE or g in (graph.never or ()):
                continue
            holds = graph.guards[g][0] if g in graph.guards else []
            if any(isinstance(x, SumCondition | CountCondition | PersonRule | LegacyRule)
                   for c, _ in holds for x in leaves(c)):  # fmt: skip
                continue
            read = {n for c, _ in holds for x in leaves(c) for n in _names(x)}
            if read & (murky - has):
                continue
            now, had, dim = case, has, murky
            if isinstance(step, Task) and step.outcomes and node[0] == "do" and g is not None:
                pressed = step.route[g[2]].outcome if isinstance(g[2], int) else g[2][:-10]
                now, had = case | {f"{step.id}_outcome": pressed}, has | {f"{step.id}_outcome"}
            if g is not None and g[0] == "not":  # what the lanes beside it fill
                dim = murky | graph.all
            for c in self._known(now, had, dim, self._reads(holds)):
                if not self._hold(holds, c, had):
                    continue
                if to != END:
                    yield from self._enter(i, to, c, had, dim)
                elif i + 1 < len(self.walks):
                    ended = "rejected" if _rejects(step, node, g) else "completed"
                    exits = [w.when for w in u.stage.watch if w.then.exits]
                    for d in self._known(c, had, dim, self._reads((w, True) for w in exits)):
                        if not any(self._hold([(w, True)], d, had) for w in exits):
                            yield i + 1, ("begin",), d | {result: ended}, had | {result}, dim

    def _enter(
        self, i: int, node: Node, case: dict[str, Any], has: frozenset[str], murky: frozenset[str]
    ) -> Iterator[tuple[int, Node, dict[str, Any], frozenset[str], frozenset[str]]]:
        """The case at `node`, with what is filled there."""
        graph, sets = self.walks[i][1], self.r.sets
        step = graph.steps.get(node[1]) if len(node) > 1 else None
        if step is None or (isinstance(step, Task) and node[0] != "do"):
            yield i, node, case, has, murky
            return
        murky |= sets.of(graph.partners[step.id])
        fills = sets.of([step])
        if isinstance(step, StartCaseStep) and step.start_case.wait:
            for how in ("completed", "rejected", "withdrawn"):
                name = f"{step.id}_outcome"
                yield i, node, case | {name: how}, has | fills | {name}, murky
            return
        if not isinstance(step, RuleStep):
            yield i, node, case, has | fills, murky
            return
        table = self.r.wf.rules[step.rule]
        for c in self._known(case, has, murky, list(table.inputs)):
            for row in table.rows:
                if self._hold([(x, True) for x in self._cells(step.rule, row)], c, has):
                    out = {f"{step.rule}__{o}": v for o, v in row.then.items()}
                    yield i, node, c | out, has | fills | set(out), murky
                    break


def _unmet(step: Any, node: Node) -> TypeGuard[Task]:
    """Whether the first edge from `node` is the way of a step whose trigger failed (issue 548)."""
    return (
        isinstance(step, Task)
        and node[0] == "in"
        and bool(step.after)
        and (step.if_not_met == "skip" or isinstance(step.if_not_met, NotMetReject))
    )


def trigger_id(flow: str, stage: str, source: str, step: str, outcome: str | None) -> str:
    """The start of a step trigger's two path ids: `stage` starts after `step` of `source`; for a
    step's own trigger (issue 548), `<stage>/<step>`."""
    return f"trigger:{flow}:{stage}:{source}:{step}" + (f":{outcome}" if outcome else "")


def ancestors_ended(
    own: Mapping[str, Stage | SubflowUse], key: str, early: Collection[str]
) -> set[str]:
    """The stages that have surely ended (or were skipped) once `key`'s wait is over. A stage
    waiting for a step (#409) has that step's stage before it only as far as it started; one a
    start rule may start early (#394) has none. Of an `any` (issue 547) only what is behind so
    many of its triggers that no way in (enough of them met, or too few left) goes without it."""
    known: dict[str, set[str]] = {}
    seen: set[str] = set()

    def of(k: str) -> set[str]:
        if k in own and k not in early and k not in seen:
            seen.add(k)
            known[k] = set().union(*map(behind, own[k].after))
        return known.get(k, set())  # none yet: it is being worked out (a cycle in a broken draft)

    def behind(a: Trigger | AnyTrigger) -> set[str]:
        if isinstance(a, AnyTrigger):
            each = [behind(x) for x in a.any]
            need = max(a.at_least, len(each) - a.at_least + 1)
            return {k for k in set().union(*each) if sum(k in e for e in each) >= need}
        k = after_key(a)
        return of(k) if isinstance(a, StepRef) or k not in own else {k, *of(k)}

    return of(key)


def _early(flow: Flow) -> set[str]:
    return {r.opens.stage for r in flow.start_rules if isinstance(r.opens, OpensStage)}


def _uses(entry: Stage | SubflowUse, sub: str) -> bool:
    return isinstance(entry, SubflowUse) and entry.use == sub


# --- sample values --------------------------------------------------------------------------------


def _names(leaf: Condition) -> list[str]:
    """What a leaf reads, as `_Sets` names it."""
    if isinstance(leaf, OutcomeRule):
        return [f"outcome:{leaf.outcome.task}"]
    if isinstance(leaf, RuleOutputRule):
        return [f"rule:{leaf.rule}"]
    if isinstance(leaf, PersonRule) and isinstance(leaf.person, PersonDid):  # issue 493
        return [f"outcome:{leaf.person.did}"]
    return fields_of(leaf)


def _on_today(cond: Condition) -> Iterator[tuple[FieldCondition, tuple[int, int]]]:
    """Each comparison with today in `cond`, and how far from today it looks."""
    for leaf in leaves(cond):
        if isinstance(leaf, FieldCondition) and reads_today(leaf):
            away = from_today(leaf.value)
            assert away is not None
            yield leaf, away


def _days(cond: Condition, case: Mapping[str, Any], *, ahead: bool = False) -> set[date]:
    """The days up to `TODAY` that together stand for every one `cond` may have been read on, or
    (`ahead`) from it for every one it may still be: those around where one of its comparisons with
    today changes."""
    out = {TODAY}
    for leaf, (months, days) in _on_today(cond):
        if v := case.get(leaf.field):
            turns = day_from(date.fromisoformat(v), -months, -days)
            around = 4 if months else 1  # a month back and one on may end some days apart
            out |= {turns + timedelta(days=n) for n in range(-around, around + 1)}
    return {d for d in out if (d >= TODAY if ahead else d <= TODAY)}


def _literals(tests: Iterable[FieldCondition], key: str | None) -> list[Any]:
    """The values rules compare field `key` with (None: any field), but a limit: it has many."""
    out: list[Any] = []
    for t in tests:
        if (key is None or t.field == key) and not isinstance(t.value, FieldRef):
            said = t.value if isinstance(t.value, list) else [t.value]
            out += [v for v in said if not isinstance(v, LimitRef)]
    return list(dict.fromkeys(v for v in out if v is not None))


def _all_ticked(f: FieldDef) -> bool:
    """A checklist whose every item must be answered yes (issue 479)."""
    must = f.validate_.must_be if f.validate_ else None
    return f.type == "checklist" and set(must or ()) == {"yes"}


def _between(points: Collection[float], room: int, low: Any, high: Any) -> list[Any]:
    """`points`, with `room` numbers before, after and between them, from `low` to `high`."""
    points = sorted(points) or [0]
    out = [*points, *(points[0] - n for n in range(1, room + 1))]
    out += [points[-1] + n for n in range(1, room + 1)]
    for a, b in itertools.pairwise(points):
        out += [a + n * (b - a) / (room + 1) for n in range(1, room + 1)]
    return [v for v in out if (low is None or v >= low) and (high is None or v <= high)]


def _mates(tests: Iterable[FieldCondition]) -> set[str]:
    """The fields and limits (by variable) compared with each other, not only with literals."""
    pairs = [t for t in tests if isinstance(t.value, FieldRef | LimitRef)]
    return {k for t in pairs for k in (*fields_of(t), *map(limit_var, limits_of(t)))}


def _shared(
    keys: Iterable[str],
    fields: Mapping[str, FieldDef],
    limits: Mapping[str, Limit],
    named: Iterable[Any],
) -> set[float]:
    """The numbers at which a rule on `keys` may change its answer: those `named`, and the bounds
    of each field and limit."""
    out = {v for v in named if isinstance(v, int | float) and not isinstance(v, bool)}
    for k in keys:
        c = limits[k] if k in limits else fields[k].validate_
        own = [c.min, c.max] if c else []
        out |= {v for v in own if isinstance(v, int | float)}
        if k in limits:
            out.add(limits[k].value)
    return out


def _limit_samples(
    name: str,
    fields: Mapping[str, FieldDef],
    tests: Sequence[FieldCondition],
    limits: Mapping[str, Limit],
) -> list[Any]:
    """Issue 494: values of a limit, by its variable, that together stand for every one an admin
    may set, beside those `_samples` gives the fields."""
    mates, x = _mates(tests), limits[name]
    points = _shared(mates, fields, limits, _literals(tests, None))
    return _between(points, max(2, len(mates)), x.min, x.max)


def _samples(
    key: str,
    fields: Mapping[str, FieldDef],
    tests: Sequence[FieldCondition],
    limits: Mapping[str, Limit],
) -> list[Any]:
    """Values of field `key` that together stand for every answer `tests` can give; ValueError
    when there is no such small set."""
    f = fields[key]
    # fields compared with each other, or with a limit an admin may change, share their points
    # (each one's literals and bounds), with room between any two for every one of them: so they
    # can be equal, or in any order
    mates = _mates(tests)
    paired = key in mates
    room = max(2, len(mates)) if paired else 2
    named = _literals(tests, None if paired else key)
    if f.type in NUMBER:
        points = _shared(mates if paired else [key], fields, limits, named)
        own = f.validate_
        # one another field gives (issue 480) rules nothing out here: the rules may not read it
        low = own.min if own and isinstance(own.min, int | float) else None
        high = own.max if own and isinstance(own.max, int | float) else None
        return _between(points, room, low, high)
    if f.type == "date":
        aways = [from_today(v) for v in named]
        if any(a is not None for a in aways):
            if None in aways:
                raise ValueError("a fixed date and today: how they compare changes by the day")
            some = [a for a in aways if a is not None]
            if any(m for m, _ in some) and any(d for _, d in some):
                raise ValueError("months and days from today: a month isn't always as long")
            named = [day_from(TODAY, *a).isoformat() for a in some]
        days = [date.fromisoformat(v) for v in named if isinstance(v, str)] or [TODAY]
        near = {d + timedelta(days=n) for d in days for n in range(-room, room + 1)}
        return [d.isoformat() for d in sorted(near)]
    must = (f.validate_.must_be if f.validate_ else None) or []  # issue 479
    if f.type == "yes_no":
        return [v for v in (True, False) if not must or ("yes" if v else "no") in must]
    if f.type in TEXT:
        if paired or len(named) > 4:
            raise ValueError("too many texts")
        # beside each text itself, one that holds it (or several) and is none of them
        around = [f"\u2026{'\u2026'.join(c)}\u2026" for n in range(1, len(named) + 1)
                  for c in itertools.combinations(named, n)]  # fmt: skip
        return ["\u2026", *named, *around]
    if f.type == "select":
        if f.options_from is not None:  # a row for each field compared with it (issue 491)
            rows = [f"\u2026{n}" for n in range(1, room + 1)] if paired else ["\u2026"]
            return [*(v for v in named if isinstance(v, str)), *rows]
        return [o.id for o in f.options or [] if not must or o.id in must]
    if f.type in LIST:
        if f.type == "checklist":  # its `must` says answers, not items
            if must and "yes" not in must:
                return []  # nobody may tick one: it reads as empty, which the caller tries
            must = [o.id for o in f.options or []] if _all_ticked(f) else []
        if len(named) > 6:
            raise ValueError("too many options")
        some = [list(c) for n in range(1, len(named) + 1)
                for c in itertools.combinations(named, n)]  # fmt: skip
        return [[*must, "\u2026"], *([*must, *c] for c in some)]
    if f.type == "document":
        return [{"key": "k", "sha256": "s"}]
    return ["\u2026"]  # a person: only whether it is filled is read
