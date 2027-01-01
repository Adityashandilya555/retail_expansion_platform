"""Issue 366: a move re-checks the rules a case already passed.

Moving a case (`migration`) changes its position only; no decision is taken again. So, as
Flowable's CMMN does across a migration (a fact is carried while the rule's text is unchanged, a
changed rule is evaluated again on the case's current variables), the impact compares each rule
of the case's release with the target's and, for one that changed and that the case has passed,
says what it decided then and what it would decide now. Nothing is written: no table, no engine
change, and the only Operaton calls are reads and a decision evaluation, which starts nothing.

A rule is `(kind, id)` within a flow:

- `run_if`: a stage's, by the stage's key;
- `decision`: a decision block's branches, by the block's key;
- `skip_if` and `route`: a step's, by the step's id;
- `approval`: an approval step's `when`, by the approval step's id (`step_ids`: by approver);
- `rule_table`: the table a rule step looks up, by the step's id.

A `run_if`, `skip_if` or approval `when` that one release has and the other hasn't is compared
with what no condition decides (`DEFAULT`): the stage runs, the step isn't skipped, the link asks.
A rule is only rechecked where our records show the case passed it; without that evidence (a
branch that leaves no submission, a block never reached) it says nothing rather than guess.

An approval step only the new release has, on a step both have, is a missing approval of a case
that finished the step (issue 691): Operaton won't go back to ask it. It isn't missing when the new
flow still asks it (the case isn't past the step, or was sent back to it or before it), wouldn't
have (its `when`, a rejection or a button before it), or when the same or a higher level of its
department approved these answers (a deadline that approved is nobody's approval). An approval step
that needs more people now is missing the same way until that many approved: the engine gives a
case that waits at it no more places than it opened with.

What happened comes from our own records (`app.submissions`, the stage marks `m_<stage>` and
where the case is), except a rule table's outputs, which come from Operaton's decision history
(history level full) on the stage instance that ran it.
"""

import json
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal, NamedTuple
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import org_moves, tasks
from zm_api.errors import ApiError
from zm_api.operaton import OperatonClient, time_of
from zm_api.org_moves import Place, Plan
from zm_api.releases import ReleaseRow
from zm_schema.approvals import approver, needed, step_ids, step_name
from zm_schema.blocks import blocks_in, is_block, is_step, sequences, steps_in, watch_steps
from zm_schema.conditions import certain, evaluate, limit_var, today_in
from zm_schema.groups import did_var
from zm_schema.models import DEFAULT_TIMEZONE, Condition
from zm_schema.rules import INITIATOR, ROW, person_var

_CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)
OTHERWISE = "Otherwise"
NEXT = "Next step"
FINISHED = ("done", "skipped")
DEFAULT = {"run_if": True, "skip_if": False, "approval": True}
"""What a missing condition decides: the stage runs, the step isn't skipped, the link asks."""


@dataclass(frozen=True)
class Added:
    """What an approval step adds that the case's release doesn't have on its step, or has for
    fewer people (issue 691)."""

    why: str
    """Why a site past the step misses it."""
    link: Mapping[str, Any]
    """Its chain link."""
    needed: int
    """How many approvals it takes, those of the same approver's earlier steps included."""
    had: Mapping[str, Mapping[str, Any]]
    """The approval steps the old release has there, each with its chain link."""
    then: str = ""
    """Its id in `had` when it was there for fewer people; "": it is new."""


class Sent(NamedTuple):
    """One submission of a step."""

    at: datetime
    outcome: str | None
    on: int
    """The release it was sent on."""
    id: UUID | None = None
    item: str | None = None
    """In a for-each, the item it was for (`tasks.item_key`); None: not known."""
    values: Mapping[str, Any] | None = None
    """An item's answers: the case's own latest value of such a field may be another item's."""
    waived: bool = False
    """No approval: a client admin let the case go on without that one (issue 844)."""


class Run(NamedTuple):
    """One time a step was done that lacks an approval: the only one, or one item's."""

    id: UUID | None
    """Its submission; None: its stage was done before the case was imported."""
    item: str | None
    need: int
    """How many approvals it lacks."""
    sure: bool
    """False: whether it is needed can't be told yet."""


State = Literal["before", "asked", "away", "no", "covered", "missing"]


@dataclass(frozen=True)
class Verdict:
    """Whether a case misses an approval of the new release (issue 844). `before`: the flow comes
    to it by itself; `asked`: it is open; `away`: the flow went another way, or refused it; `no`:
    its rule says no; `covered`: it was given; `missing`: `runs` lack it."""

    state: State
    runs: tuple[Run, ...] = ()


@dataclass(frozen=True)
class Rule:
    kind: str
    id: str
    stage: str
    body: Any
    """What is compared across releases."""
    item: Any = field(compare=False, hash=False)
    """The stage, block or step holding it."""
    seq: tuple[str, ...] = field(default=(), compare=False, hash=False)
    """The ids of the steps of the sequence holding the item, in order."""
    nested: bool = field(default=False, compare=False, hash=False)
    """That sequence is inside a block (a branch, a lane, a for-each), not the stage's own."""
    gates: tuple[Any, ...] = field(default=(), compare=False, hash=False)
    """The `when` of each branch holding the item: its sequence runs only while they hold."""
    before: tuple[str, ...] = field(default=(), compare=False, hash=False)
    """The ids of the steps and blocks that lead to the item; in a for-each, to that block (another
    item may be at the block's earlier steps)."""
    looped: bool = field(default=False, compare=False, hash=False)
    """The item is in a for-each: done once for each of its items."""
    added: Added | None = field(default=None, compare=False, hash=False)


@dataclass(frozen=True)
class Recheck:
    kind: str
    rule: str
    stage: str
    was: str
    now: str
    why: str = ""
    """For a missing approval: the site's reason (issue 691)."""
    imported: bool = False
    """Its step was done before the site was imported."""

    @property
    def missing(self) -> bool:
        """An approval the site lacks, so it can be asked for (issue 844)."""
        return self.kind == "approval" and self.now != _asked(False)


def _placed(items: list[Any], nested: bool = False, **up: Any) -> Any:
    """Each step and block of `items`, with where it is (`Rule`): the ids of its sequence's steps,
    whether that sequence is inside a block, the branch conditions it runs under, the steps that
    lead to it, and whether it is in a for-each."""
    seq = tuple(s["id"] for s in steps_in(items))
    gates, before, looped = up.get("gates", ()), up.get("before", ()), up.get("looped", False)
    for item in items:
        if not isinstance(item, dict):
            continue
        where = {"gates": gates, "before": before, "looped": looped}
        yield item, {"seq": seq, "nested": nested, **where}
        if is_block(item):
            whens = [b.get("when") for b in item.get("branches") or []]
            where["looped"] = looped or "for_each" in item
            if "branches" in item and not looped:  # what it asks first (issue 492)
                where["before"] = (*before, item["key"])
            for i, inner in enumerate(sequences(item)):
                more = (whens[i],) if i < len(whens) and whens[i] else ()
                yield from _placed(inner, True, **where | {"gates": gates + more})
        if not looped:
            before += tuple(s["id"] for s in steps_in([item]))
            before += tuple(b["key"] for b in blocks_in([item]) if b.get("key"))


def flow_rules(workflow: Mapping[str, Any], flow_key: str) -> dict[tuple[str, str], Rule]:
    """Every rule of the flow, by `(kind, id)`; a stage's `run_if`, a step's `skip_if` and an
    approval step's `when` also when unset (body None: `DEFAULT`)."""
    flow = tasks._flow(workflow, flow_key)
    if flow is None:
        return {}
    out: dict[tuple[str, str], Rule] = {}

    for stage in tasks.flat_flow(workflow, flow)["stages"]:
        k = stage["key"]
        out[("run_if", k)] = Rule("run_if", k, k, stage.get("run_if"), stage)
        # a watch's step and the cleanup are paths of their own, like a branch: entered only when
        # the watch fired or the cleanup ran, not by the stage finishing (Greptile on #380)
        own = stage.get("tasks") if isinstance(stage.get("tasks"), list) else []
        cleanup = stage.get("cleanup") if isinstance(stage.get("cleanup"), list) else []
        paths = [_placed(own), *(_placed([w], True) for w in watch_steps(stage))]
        paths.append(_placed(cleanup, True))
        for item, place in (x for path in paths for x in path):
            where = {"stage": k, "item": item, **place}
            if is_block(item):
                if "branches" in item:
                    branches = [{"label": x["label"], "when": x["when"]} for x in item["branches"]]
                    body = {"mode": item.get("mode", "first"), "b": branches}
                    out[("decision", item["key"])] = Rule(
                        "decision", item["key"], body=body, **where
                    )
                continue
            found = [("skip_if", item["id"], item.get("skip_if"))]
            if "rule" in item:
                found.append(
                    ("rule_table", item["id"], workflow.get("rules", {}).get(item["rule"]))
                )
            if item.get("route"):
                found.append(("route", item["id"], item["route"]))
            chain = (item.get("approval") or {}).get("chain", [])
            found += [
                ("approval", aid, link.get("when"))
                for aid, link in zip(step_ids(item["id"], chain), chain, strict=True)
            ]
            for kind, id_, body in found:
                out[(kind, id_)] = Rule(kind, id_, body=body, **where)
    return out


def _canon(x: Any) -> str:
    return json.dumps(x, sort_keys=True)


def _renumbered(link: Mapping[str, Any], moved: Mapping[Place, Place]) -> Mapping[str, Any]:
    """A chain link with its level where the org moves `moved` took it."""
    a = approver(link)
    if "department" not in a or (at := (a["department"], a["level"])) not in moved:
        return link
    department, level = moved[at]
    return {**link, "approver": {**a, "department": department, "level": level}}


def _stands_for(had: Mapping[str, Any], link: Mapping[str, Any], own: bool = False) -> bool:
    """Whether an approval given on chain link `had` does for `link`: the same approver, or the
    same or a higher level of its department (and of its region, if it names one). `own`: that
    very level only."""
    a, b = approver(had), approver(link)
    if "department" not in a or "department" not in b:
        return dict(a) == dict(b)
    region = b.get("region_from")
    same = region is None or region == a.get("region_from")
    enough = a["level"] == b["level"] if own else a["level"] >= b["level"]
    return bool(a["department"] == b["department"] and enough and same)


def link_of(rule: Rule) -> tuple[Mapping[str, Any], int]:
    """Approval step `rule`'s chain link, and how many approvals it takes, those of the same
    approver's earlier steps included."""
    task, chain = rule.item["id"], rule.item["approval"]["chain"]
    i = step_ids(task, chain).index(rule.id)
    link = chain[i]
    same = [x for x in chain[: i + 1] if step_ids(task, [x]) == step_ids(task, [link])]
    return link, sum(needed(x) for x in same)


def _added(
    new: Mapping[str, Any],
    rule: Rule,
    chain_then: Sequence[Mapping[str, Any]],
    then: str,
) -> Added:
    """`rule`, an approval step that its step, with the chain `chain_then`, didn't have or had for
    fewer people (as `then`)."""
    task, name = rule.item["id"], rule.item["name"]
    link, wanted = link_of(rule)
    how = f"needed {needed(link)} people" if then else "was added"
    asked = step_name(new, name, {**link, "mode": "one"} if then else link)
    return Added(
        f"finished {name} before the {asked.removeprefix(f'{name}: ')} {how}",
        link,
        wanted,
        dict(zip(step_ids(task, chain_then), chain_then, strict=True)),
        then,
    )


def changed_rules(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    flow_key: str,
    moved: Mapping[Place, Place] | None = None,
) -> list[Rule]:
    """The new release's rules that the old one has too, changed (a rule table: its DMN, which
    is compiled from the table alone), and the approval steps it adds to a step the old one has or
    asks of more people there (`Rule.added`). `moved`: where the org moves since the old release
    took each level: a step's id names its level, so a renumbered one has another, and an added one
    may take an old one's."""
    was = flow_rules(old, flow_key)
    out = []
    for key, r in flow_rules(new, flow_key).items():
        then, before, fewer = was.get(key), None, ""
        if r.kind == "approval" and (step := was.get(("skip_if", r.item["id"]))):
            before = (step.item.get("approval") or {}).get("chain", [])
            ids = step_ids(step.id, [_renumbered(x, moved or {}) for x in before])
            links = dict(zip(ids, zip(step_ids(step.id, before), before, strict=True), strict=True))
            id_then, link_then = links.get(r.id, ("", None))
            then = was.get(("approval", id_then))
            chain = r.item["approval"]["chain"]
            link = chain[step_ids(step.id, chain).index(r.id)]
            if link_then is not None and needed(link) > needed(link_then):
                fewer = id_then
        if then is not None and not fewer:
            if _canon(then.body) == _canon(r.body):
                continue
            if then.id == r.id:
                out.append(r)
                continue
        if before is not None:
            out.append(replace(r, added=_added(new, r, before, fewer)))
    return out


@dataclass
class Facts:
    """One case, as the rules read it."""

    values: dict[str, Any]
    """Its latest field values and step outcomes (`<task>_outcome`), plus `initiator_groups`."""
    types: dict[str, str]
    levels: dict[str, list[int]]
    zone: str = DEFAULT_TIMEZONE
    """The client's timezone: a rule on today's date is read on the day of the check (497)."""
    now: datetime | None = None
    """When the rule was read, for one the engine went by then; None: now."""
    done: dict[str, list[datetime]] = field(default_factory=dict)
    """Task id → when it was submitted (`app.submissions`)."""
    at: Mapping[str, set[str]] = field(default_factory=dict)
    """Stage key → the activity ids the case is at."""
    marks: dict[str, Any] = field(default_factory=dict)
    """Stage key → its `m_<stage>` mark."""
    tables: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Rule step id → (its outputs then, its outputs now)."""
    sent: dict[str, list[Sent]] = field(default_factory=dict)
    """Task id → its submissions, oldest first: those `done` times."""
    beside: set[str] = field(default_factory=set)
    """The activity ids its main process is at: a step its stage doesn't wait for (issue 507)."""
    again: set[str] = field(default_factory=set)
    """The stages it comes to again: it was sent back to one that leads to them."""
    left: set[str] = field(default_factory=set)
    """The stages it isn't at and doesn't come to, whatever their mark (`migration._left`)."""
    due: set[str] = field(default_factory=set)
    """The fields the new release still asks of the case."""
    on: int = 0
    """The release it runs on."""
    moves: Sequence[Plan] = ()
    """The releases with org moves (`org_moves.since`)."""
    imported: set[str] = field(default_factory=set)
    """The stages done before the case was imported: their steps left no submission."""
    busy: dict[str, set[str]] = field(default_factory=dict)
    """A for-each's step → the items that are at it or at its approval."""

    def holds(self, cond: Any) -> bool | None:
        """Whether a rule holds on the case's values now; None when it can't be read here: a
        `legacy` rule, one this API can't parse, or one reading an engine variable (a stage's
        result, a rule table's output) or an outcome the case has no record of."""
        if not _needs(cond) <= self.values.keys():
            return None
        try:
            return evaluate(
                _CONDITION.validate_python(cond),
                self.values,
                self.types,
                self.levels,
                today_in(self.zone, self.now),
            )
        except (ValidationError, ValueError, TypeError):
            return None

    def sure(self, cond: Any) -> bool | None:
        """`holds`, but None too when a field with no value yet can turn it."""
        try:
            return certain(_CONDITION.validate_python(cond), self.values, self.types)
        except (ValidationError, ValueError, TypeError):
            return None

    def touched(self, ids: set[str], stage: str) -> bool:
        """A step of `ids` was submitted, or the case is at it (or at one of its approvals)."""
        here = {a.split("#", 1)[0].split("__appr_", 1)[0] for a in self.at.get(stage, ())}
        return bool(ids & (set(self.done) | here))

    def since(self, ids: set[str], stage: str, after: datetime) -> bool:
        """A step of `ids` was submitted after `after`, or the case is at it now."""
        here = {a.split("#", 1)[0].split("__appr_", 1)[0] for a in self.at.get(stage, ())}
        return bool(ids & here) or any(t > after for i in ids for t in self.done.get(i, []))

    def decides(self, rule: Rule) -> bool | None:
        """`holds` on the rule's condition, or `DEFAULT` for one it lacks."""
        return DEFAULT[rule.kind] if rule.body is None else self.holds(rule.body)


def _needs(cond: Any) -> set[str]:
    """The variables other than fields a rule reads: `<task>_outcome`, `<stage>_result`,
    `<rule>__<output>`."""
    out: set[str] = set()
    if isinstance(cond, list):
        for c in cond:
            out |= _needs(c)
    elif isinstance(cond, dict):
        if isinstance(cond.get("outcome"), dict):
            out.add(f"{cond['outcome'].get('task')}_outcome")
        elif "stage" in cond and "is" in cond:
            out.add(f"{cond['stage']}_result")
        elif "rule" in cond and "output" in cond:
            out.add(f"{cond['rule']}__{cond['output']}")
        elif "is" in cond and isinstance(who := cond.get("person"), dict):  # issue 493
            out.add(did_var(who["did"]) if "did" in who else person_var(str(who.get("field"))))
        if isinstance(cond.get("limit"), str):  # issue 494
            out.add(limit_var(cond["limit"]))
        for v in cond.values():
            out |= _needs(v)
    return out


def names(cond: Any) -> set[str]:
    """Every variable a rule reads: its fields, those `_needs` names, and who started the case."""
    out = _needs(cond)
    todo = [cond]
    while todo:
        x = todo.pop()
        if isinstance(x, list):
            todo += x
        elif isinstance(x, dict):
            todo += x.values()
            if isinstance(x.get("field"), str):
                out.add(x["field"])
            if "initiator_in" in x or "initiator_at_least" in x or x.get("person") == INITIATOR:
                out.add("initiator_groups")
    return out


def _ids(items: Any) -> set[str]:
    return {s["id"] for s in steps_in(items)}


def _silent(step: Mapping[str, Any]) -> bool:
    """A step that can run, or be passed, without a submission: one that is no task (a rule
    table's, a wait, a connector), or one its `skip_if` may skip."""
    return is_step(step) or bool(step.get("skip_if"))


def _runs(yes: bool) -> str:
    return "Runs" if yes else "Skipped"


def _asked(yes: bool) -> str:
    return "Asked" if yes else "Not asked"


def _step(activity: str) -> str:
    """The step (or the decision, for what it asks first) an activity of a stage belongs to: the
    step's own, its trigger's gate, what it asks first, and its approval steps."""
    return tasks.step_id(re.split("#|__appr_|(?:__after$)", activity, maxsplit=1)[0])


def _open(activity: str) -> str:
    """The user task an activity instance is of, also for one of several people's."""
    return activity.split("#", 1)[0]


def _decided(rule: Rule, f: Facts) -> list[tuple[str, Sent]]:
    """The decisions of the rule's task's approval steps on the answers as they are now: since the
    task was last sent; in a for-each, on any item's."""
    task = rule.item["id"]
    keys = [k for k in f.sent if k.startswith(f"{task}__appr_")]
    if task not in f.done:  # done before the case was imported: each of them came after it
        return [(k, x) for k in keys for x in f.sent[k]]
    since = min(f.done[task]) if rule.looped else max(f.done[task])
    return [(k, x) for k in keys for x in f.sent[k] if x.at > since]


def _refused(x: Sent) -> bool:
    return x.outcome not in (None, "approve")


def _buttons_away(step: Mapping[str, Any]) -> set[str]:
    """The buttons of a step that lead past its approvals."""
    return {o["id"] for o in step.get("outcomes") or [] if o.get("to")}


def _turn(rule: Rule, f: Facts, open_: set[str]) -> Literal["before", "away", "passed"] | None:
    """Where the case, its task done, is as to approval step `rule`, which it wasn't asked:
    `before` it, so the flow still asks it; gone another way before it (`away`); or past it. None
    when a route that may have led away can't be read. `open_`: the task's activities the case is
    at."""
    task, k = rule.item["id"], rule.stage
    # an earlier stage runs again, and this one after it; not once a repair took the case out of it
    if k in f.again or (k not in f.at and k not in f.left and f.marks.get(k) is None):
        return "before"
    if {_step(a) for a in f.at.get(k, ())} & set(rule.before):
        return "before"  # sent back to before the step
    if rule.looped:
        return "passed"  # some item is done, whichever the others are at
    chain = step_ids(task, rule.item["approval"]["chain"])
    past = {rule.id} if rule.added and rule.id in rule.added.had else set()  # as it opened then
    if open_ - set(chain[chain.index(rule.id) + 1 :]) - past:
        return "before"  # the task or an earlier link is open
    if any(_refused(x) for _, x in _decided(rule, f)):
        return "away"
    button = f.sent[task][-1].outcome if f.sent.get(task) else None
    routes = [r for r in rule.item.get("route") or [] if r.get("outcome") in (None, button)]
    away = [button in _buttons_away(rule.item), *(f.holds(r["when"]) for r in routes)]
    return "away" if True in away else None if None in away else "passed"


def _lacking(rule: Rule, f: Facts, open_: set[str]) -> list[tuple[Sent | None, int]]:
    """Each time the rule's step was done that has too few approvals, with how many it lacks: the
    last time it was sent, or in a for-each each item's last. Done before the import, nothing tells
    its items apart: once, for them all."""
    task, decided = rule.item["id"], _decided(rule, f)
    link, wanted = link_of(rule)
    had = rule.added.had if rule.added else {}

    def stands(key: str, on: int, waived: bool = False) -> bool:
        then = had.get(key)
        if then is None:  # an earlier release's: its id names the level
            m = re.fullmatch(r"(.+)_L(\d+)(?:_\d+)?", key.removeprefix(f"{task}__appr_"))
            if m is None:
                return key == rule.id
            then = {"department": m[1], "level": int(m[2])}
        # a waiver, and a decision taken since the approval was added, are for their own step only
        own = waived or on > f.on
        return _stands_for(_renumbered(then, org_moves.since(f.moves, on)), link, own)

    # at the step itself the new count holds, of the places it opened with
    waits = [
        int(x.get("of") or 1) if k == rule.id else needed(x)
        for k, x in had.items()
        if k in open_ and stands(k, f.on)
    ]
    sent = f.sent.get(task, [])
    if not rule.looped or not sent:
        given = [
            k
            for k, x in decided
            if k not in open_ and not _refused(x) and stands(k, x.on, x.waived)
        ]
        lacks = wanted - sum(waits) - len(given)
        return [(sent[-1] if sent else None, lacks)] if lacks > 0 else []

    away = _buttons_away(rule.item)
    last = {x.item: x for x in sent if x.item is not None}  # oldest first: each item's last
    out: list[tuple[Sent | None, int]] = []
    for x in last.values():
        mine = [(k, d) for k, d in decided if d.item == x.item and d.at > x.at]
        if x.outcome in away or any(_refused(d) for _, d in mine):
            continue
        if x.item in f.busy.get(task, ()):
            continue  # the flow is at this item's approval, or at the item again
        if (lacks := wanted - len([k for k, d in mine if stands(k, d.on, d.waived)])) > 0:
            out.append((x, lacks))
    # those whose item isn't known are told apart by their number only
    rest = [x for x in sent if x.item is None and x.outcome not in away]
    loose = [(k, d) for k, d in decided if d.item is None]
    rest = rest[len([d for _, d in loose if _refused(d)]) :]
    spare = sum(waits)
    spare += len(
        [k for k, d in loose if k not in open_ and not _refused(d) and stands(k, d.on, d.waived)]
    )
    for x in rest:
        took = min(wanted, spare)
        spare -= took
        if took < wanted:
            out.append((x, wanted - took))
    return out


def verdict(rule: Rule, f: Facts) -> Verdict:
    """Whether the case lacks approval step `rule`, which the new release added, asks of more
    people, or asks by another condition: one reading for the list of sites a release change shows
    and for what is asked for after the move (issue 844)."""
    task = rule.item["id"]
    if task not in f.done and rule.stage not in f.imported:
        return Verdict("before")
    here = (*f.at.get(rule.stage, ()), *f.beside)
    open_ = {_open(a) for a in here if _step(a) == task}
    turn = _turn(rule, f, open_)
    at_it = rule.id in open_ and not rule.looped
    if turn == "before" or turn == "away":
        return Verdict("asked" if at_it else turn)
    lacking = _lacking(rule, f, open_)
    runs = []
    for x, lacks in lacking:
        g = replace(f, values={**f.values, **x.values}) if x and x.values else f
        holds = g.decides(rule)
        if holds is None or names(rule.body) & f.due:
            holds = g.sure(rule.body)
        if holds is not False:
            sure = holds is True and turn is not None
            runs.append(Run(x.id if x else None, x.item if x else None, lacks, sure))
    if at_it:
        return Verdict("asked", tuple(runs))
    state: State = "missing" if runs else "no" if lacking else "covered"
    return Verdict(state, tuple(runs))


def recheck(rule: Rule, f: Facts) -> Recheck | None:
    """What the changed `rule` decided for the case, and what it would decide now; None when the
    case hasn't passed it, it would decide the same, or it can't be read here."""
    k = rule.stage
    mark = f.marks.get(k)
    finished = mark in FINISHED
    if mark == "skipped" and rule.kind != "run_if":
        return None  # nothing in a stage its run_if skipped was decided
    # the item's sequence was entered and the stage finished: the case passed the item
    passed = mark == "done" and (not rule.nested or f.touched(set(rule.seq), k))

    def out(was: str, now: str) -> Recheck | None:
        why = rule.added.why if rule.added else ""
        return None if was == now else Recheck(rule.kind, rule.id, k, was, now, why)

    if rule.kind == "run_if":
        if not finished and k not in f.at:
            return None
        holds = f.decides(rule)
        return None if holds is None else out(_runs(mark != "skipped"), _runs(holds))
    if rule.kind == "skip_if":
        ran = f.touched({rule.id}, k)
        if not ran and (not passed or is_step(rule.item)):
            return None  # not reached, or a step that leaves no record when it runs
        skip = f.decides(rule)
        return None if skip is None else out(_runs(ran), _runs(not skip))
    if rule.kind == "approval":
        task, added = rule.item["id"], rule.added
        imported = task not in f.done
        if imported and k not in f.imported:
            return None
        if added and added.then == rule.id:  # its `when` may have changed as well
            when = added.had[rule.id].get("when")
            if _canon(when) != _canon(rule.body) and (x := recheck(replace(rule, added=None), f)):
                return x
        here = {_open(a) for a in (*f.at.get(k, ()), *f.beside)}
        if added is None and (rule.id in here or rule.id in f.done):
            holds = f.decides(rule)
            if not (holds and rule.looped):  # else an item may not have been asked
                return None if holds is None else out(_asked(True), _asked(holds))
        runs = verdict(rule, f).runs
        told = any(r.sure for r in runs)
        if not runs or added is None and not told:
            return None
        was, now, why = _asked(False), _asked(True), added.why if added else ""
        if added and (added.then in here or added.then in f.done):
            had = needed(added.had[added.then])
            was, now = f"{had} approval{'s' * (had > 1)}", f"{needed(added.link)} approvals"
        if not told:
            now = "Can't tell yet"
            why += ", and whether it is needed can't be told yet"
        return Recheck(rule.kind, rule.id, k, was, now, why, imported)
    if rule.kind == "decision":
        branches = rule.item["branches"]
        hit = [b["label"] for b in branches if f.touched(_ids(b["steps"]), k)]
        if not hit and not f.touched(_ids(rule.item.get("otherwise")), k):
            # no branch left a record: the otherwise was taken only if the block was passed and
            # every branch would have left one. ponytail: an empty `otherwise` taken by a case
            # still in the stage isn't seen; compare its position with the block's
            # (migration._position) if that case comes up
            if not passed or any(all(_silent(s) for s in steps_in(b["steps"])) for b in branches):
                return None
        holds = [f.holds(b["when"]) for b in branches]
        if None in holds:
            return None
        now = [b["label"] for b, h in zip(branches, holds, strict=True) if h]
        if rule.item.get("mode", "first") == "first":
            now = now[:1]
        return out(", ".join(hit) or OTHERWISE, ", ".join(now) or OTHERWISE)
    if rule.kind == "route":
        if rule.id not in f.done:
            return None
        after = max(f.done[rule.id])  # the latest pass decided where it went
        routes, otherwise = rule.item["route"], NEXT
        if outcomes := rule.item.get("outcomes"):  # issue 496: only the chosen button's routes
            picked = f.values.get(f"{rule.id}_outcome")
            otherwise = next((o["label"] for o in outcomes if o["id"] == picked), None)
            if otherwise is None:
                return None
            routes = [r for r in routes if r.get("outcome") == picked]
        seq = list(rule.seq)
        at = seq.index(rule.id) if rule.id in seq else len(seq)
        taken = None
        for r in routes:
            if not f.since({r["to"]}, k, after):
                continue
            if r["to"] in seq and seq.index(r["to"]) > at:
                # ponytail: steps in between that leave no record (a rule table's, a skipped one)
                # read as jumped over; keep the step dicts on the rule if that comes up
                if f.since(set(seq[at + 1 : seq.index(r["to"])]), k, after):
                    continue  # the steps in between ran: it got there the default way
            taken = r["label"]
            break
        if taken is None:
            later = f.since(set(seq[at + 1 :]), k, after)
            if not (later or passed):
                return None  # it hasn't moved on yet
            if not later and any(r["to"] == "@end" for r in routes):
                return None  # issue 495: a route may have ended the stage, which leaves no record
            taken = otherwise
        holds = [f.holds(r["when"]) for r in routes]
        if None in holds:
            return None
        now = next((r["label"] for r, h in zip(routes, holds, strict=True) if h), otherwise)
        return out(taken, now)
    if rule.kind == "rule_table" and rule.id in f.tables:
        return out(*f.tables[rule.id])
    return None


def would_run(new: Mapping[str, Any], flow_key: str, stage: str, task: str, f: Facts) -> bool:
    """A step the case skips on a move (issue 333): whether its own rules would let it run on the
    case's values now. Its stage's `run_if` must hold, its `skip_if` must not, and so must the
    `when` of each branch holding it; a rule that can't be read here doesn't stop it."""
    rules = flow_rules(new, flow_key)
    run_if = rules.get(("run_if", stage))
    skip_if = rules.get(("skip_if", task))
    return (
        (run_if is None or f.decides(run_if) is not False)
        and (skip_if is None or f.decides(skip_if) is not True)
        and (skip_if is None or all(f.holds(g) is not False for g in skip_if.gates))
    )


def reads_initiator(
    new: Mapping[str, Any], flow_key: str, changed: list[Rule], skipped: list[Any]
) -> bool:
    """A rule to evaluate checks the initiator's groups: only then are they read."""
    rules = flow_rules(new, flow_key)
    bodies = [r.body for r in changed] + [
        x
        for s in skipped
        for r in (rules.get(("run_if", s.stage)), rules.get(("skip_if", s.task)))
        if r is not None
        for x in (r.body, *r.gates)
    ]
    return '"initiator' in _canon(bodies)  # a rule's `initiator_in`, a table's `initiator`


# --- reads ----------------------------------------------------------------------------------


@dataclass
class CaseRecords:
    values: dict[str, Any] = field(default_factory=dict)
    done: dict[str, list[datetime]] = field(default_factory=dict)
    sent: dict[str, list[Sent]] = field(default_factory=dict)


async def records(conn: AsyncConnection, case_ids: list[UUID]) -> dict[UUID, CaseRecords]:
    """Each case's latest field values and its submissions' times, in two queries."""
    out: dict[UUID, CaseRecords] = {i: CaseRecords() for i in case_ids}
    values = await conn.execute(
        text(
            "select distinct on (case_id, field) case_id, field, value from app.case_values"
            " where case_id = any(:ids) order by case_id, field, at desc, id desc"
        ),
        {"ids": case_ids},
    )
    for r in values:
        out[r.case_id].values[r.field] = r.value
    done = await conn.execute(
        text(
            "select id, case_id, task_def_key, outcome, created_at, release_version, item,"
            " case when item is not null then values end as values"
            " from app.submissions where case_id = any(:ids) and status <> 'failed'"
            " order by created_at"
        ),
        {"ids": case_ids},
    )
    for r in done:
        out[r.case_id].done.setdefault(r.task_def_key, []).append(r.created_at)
        sent = Sent(r.created_at, r.outcome, r.release_version, r.id, r.item, r._mapping["values"])
        out[r.case_id].sent.setdefault(r.task_def_key, []).append(sent)
        if r.outcome is not None:  # the latest: rows come oldest first
            out[r.case_id].values[f"{r.task_def_key}_outcome"] = r.outcome
    waived = await conn.execute(
        text(
            "select case_id, step, runs, release_version, closed_at from app.missing_approvals"
            " where case_id = any(:ids) and status = 'waived' order by closed_at"
        ),
        {"ids": case_ids},
    )
    for r in waived:  # issue 844: a client admin let it go on without, so nothing asks it again
        for run in r.runs:
            given = Sent(r.closed_at, "approve", r.release_version, None, run["item"], waived=True)
            out[r.case_id].sent.setdefault(r.step, []).extend([given] * run["need"])
            out[r.case_id].done.setdefault(r.step, []).extend([r.closed_at] * run["need"])
    return out


_EVALUATED: dict[tuple[str, str, str], list[Any]] = {}
"""(deployment, table, inputs) → its evaluation. A deployed decision never changes, so one result
serves every later impact: evaluating writes a history row (history level full,
HistoryDecisionEvaluationListener), and the worker's auto-move asks again every pass."""
_EVALUATED_MAX = 10_000
# ponytail: cleared whole when full; an LRU if a client's tables × inputs outgrow it


def _outputs(rows: Iterable[Mapping[str, Any]]) -> str:
    """What the rows that matched give: one row's outputs, or each row's of a table that collects
    (issue 557)."""
    given = [
        ", ".join(f"{k}: {v}" for k, v in sorted(row.items()) if k != ROW)
        for row in sorted(rows, key=lambda r: r.get(ROW) or 0)
    ]
    return "; ".join(given) or "No row"


async def deadlines(
    operaton: OperatonClient,
    old: ReleaseRow,
    known: Collection[str],
    fired_on: Callable[[str], Awaitable[ReleaseRow]] | None,
    flow_key: str,
    code: str,
    changed: list[Rule],
    f: Facts,
) -> None:
    """Adds to `f` what a deadline did (#219) at the steps that get an approval, which leaves no
    submission: it pressed the task's button, or refused an approval. What it did is what the
    release it fired on says: `old`, whose process definitions are `known`, or for a case that
    moved before, the one `fired_on` finds by the definition."""
    from zm_api.case_controls import task_slas  # it reads modules that import this one

    came = {
        r.item["id"]: r.stage
        for r in changed
        if r.added and (r.stage in f.at or r.stage in f.left or f.marks.get(r.stage))
    }

    def late(release: ReleaseRow) -> dict[str, Any]:
        slas = {k: x.get("on_breach") for k, x in task_slas(release.workflow).items()}
        return {k: x for k, x in slas.items() if x and k.split("__appr_")[0] in came}

    if not came or not (fired_on or late(old)):
        return
    runs = {flow_key, *came.values()}  # the main process has the side steps (issue 507)
    for run in await operaton.history_instances(code):
        if str(run.get("processDefinitionKey", "")).rsplit("__", 1)[-1] not in runs:
            continue
        for b in await operaton.history_activities(run["id"], "boundaryTimer"):
            key, breach, _ = str(b.get("activityId")).rpartition("_breach")
            if not breach or key.split("__appr_")[0] not in came or not b.get("endTime"):
                continue
            definition = str(b.get("processDefinitionId"))
            release = old if fired_on is None or definition in known else await fired_on(definition)
            did = late(release).get(key) or {}
            outcome = did.get("outcome") if key in came else did.get("do")
            if outcome is None or (key not in came and outcome == "approve"):
                continue
            at = time_of(b["endTime"])
            f.done[key] = sorted([*f.done.get(key, ()), at])
            f.sent[key] = sorted(
                [*f.sent.get(key, ()), Sent(at, outcome, release.version)], key=lambda x: x.at
            )


async def tables(
    operaton: OperatonClient,
    new: ReleaseRow,
    flow_key: str,
    code: str,
    changed: list[Rule],
    values: Mapping[str, Any],
) -> dict[str, tuple[str, str]]:
    """Rule step id → (its outputs then, now), for each changed rule table the case looked up.
    Then: the stage instance's decision history; now: the target release's decision evaluated
    on the case's values (a person's groups under `<field>_groups`, issue 498). Reads only."""
    wanted = [r for r in changed if r.kind == "rule_table" and r.body]
    if not wanted:
        return {}
    main = new.process_keys.get(flow_key)
    if main is None:
        return {}
    prefix = main.removesuffix(f"__{flow_key}")
    stages: dict[str, list[str]] = {}
    for h in await operaton.history_instances(code):
        stages.setdefault(str(h.get("processDefinitionKey", "")).rsplit("__", 1)[-1], []).append(
            h["id"]
        )
    types = {k: f.get("type") for k, f in new.workflow.get("fields", {}).items()}
    out: dict[str, tuple[str, str]] = {}
    for r in wanted:
        ran = [
            d
            for i in stages.get(r.stage, [])
            for d in await operaton.decision_history(i)
            if d.get("activityId") == r.id
        ]
        if not ran:
            continue  # not looked up yet: the new table applies when it is
        latest = max(ran, key=lambda d: str(d.get("evaluationTime") or ""))  # across stage runs
        then: dict[Any, dict[str, Any]] = {}
        for o in latest.get("outputs", []):
            row = then.setdefault(o.get("ruleOrder"), {})
            row[o.get("variableName") or o.get("clauseName")] = o.get("value")
        names = [
            person_var(k) if k == INITIATOR or types.get(k) == "user" else k
            for k in r.body.get("inputs", [])
        ]
        inputs = {k: values.get(k) for k in names}
        key = (new.deployment_id, r.item["rule"], _canon(inputs))
        if key not in _EVALUATED:
            try:
                decision = await operaton.decision_id(
                    new.deployment_id, f"{prefix}__rule__{r.item['rule']}"
                )
                result = await operaton.evaluate_decision(decision, inputs)
            except ApiError:
                continue
            if len(_EVALUATED) >= _EVALUATED_MAX:
                _EVALUATED.clear()
            _EVALUATED[key] = result
        result = _EVALUATED[key]
        now = [{k: v.get("value") for k, v in row.items()} for row in result]
        out[r.id] = (_outputs(then.values()), _outputs(now))
    return out
