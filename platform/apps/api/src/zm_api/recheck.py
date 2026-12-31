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
department approved these answers.

What happened comes from our own records (`app.submissions`, the stage marks `m_<stage>` and
where the case is), except a rule table's outputs, which come from Operaton's decision history
(history level full) on the stage instance that ran it.
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_api.errors import ApiError
from zm_api.operaton import OperatonClient
from zm_api.org_moves import Place
from zm_api.releases import ReleaseRow
from zm_schema.approvals import approver, needed, step_ids, step_name
from zm_schema.blocks import is_block, is_step, sequences, steps_in, watch_steps
from zm_schema.conditions import evaluate, limit_var, today_in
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
    """What an approval step the case's release doesn't have on its step adds (issue 691)."""

    why: str
    """Why a site past the step misses it."""
    covers: tuple[str, ...]
    """The approval steps that stand for it: its own and those of the same or a higher level."""
    needed: int
    """How many approvals of theirs it takes."""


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
    """The ids of the steps that lead to the item; in a for-each, to the block (another item may be
    at the block's earlier steps)."""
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
            for i, inner in enumerate(sequences(item)):
                more = (whens[i],) if i < len(whens) and whens[i] else ()
                yield from _placed(inner, True, **where | {"gates": gates + more})
        if not looped:
            before += tuple(s["id"] for s in steps_in([item]))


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


def _stands_for(had: Mapping[str, Any], link: Mapping[str, Any], moved: Mapping[Any, Any]) -> bool:
    """Whether an approval given on chain link `had` does for `link`: the same approver, or the
    same or a higher level of its department (and of its region, if it names one)."""
    a, b = approver(had), approver(link)
    if "department" not in a or "department" not in b:
        return dict(a) == dict(b)
    department, level = moved.get(at := (a["department"], a["level"]), at)
    region = b.get("region_from")
    same = region is None or region == a.get("region_from")
    return bool(department == b["department"] and level >= b["level"] and same)


def _added(
    new: Mapping[str, Any], rule: Rule, before: Mapping[str, Any], moved: Mapping[Any, Any]
) -> Added:
    """`rule`, an approval step that its step (`before`) didn't have in the old release."""
    task, name, chain = rule.item["id"], rule.item["name"], rule.item["approval"]["chain"]
    i = step_ids(task, chain).index(rule.id)
    link, had = chain[i], (before.get("approval") or {}).get("chain", [])
    covers = [
        a for a, x in zip(step_ids(task, had), had, strict=True) if _stands_for(x, link, moved)
    ]
    same = [x for x in chain[: i + 1] if step_ids(task, [x]) == step_ids(task, [link])]
    asked = step_name(new, name, link).removeprefix(f"{name}: ")
    return Added(
        f"finished {name} before the {asked} was added",
        (rule.id, *covers),
        sum(needed(x) for x in same),  # an approver's second step needs an approval of its own
    )


def changed_rules(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    flow_key: str,
    moved: Mapping[Place, Place] | None = None,
) -> list[Rule]:
    """The new release's rules that the old one has too, changed (a rule table: its DMN, which
    is compiled from the table alone), and the approval steps it adds to a step the old one has
    (`Rule.added`). `moved`: where the org moves since the old release took each level."""
    was = flow_rules(old, flow_key)
    out = []
    for key, r in flow_rules(new, flow_key).items():
        if key in was:
            if _canon(was[key].body) != _canon(r.body):
                out.append(r)
        elif r.kind == "approval" and (step := was.get(("skip_if", r.item["id"]))):
            out.append(replace(r, added=_added(new, r, step.item, moved or {})))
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
    beside: set[str] = field(default_factory=set)
    """The activity ids its main process is at: a step its stage doesn't wait for (issue 507)."""
    due: set[str] = field(default_factory=set)
    """The fields the new release still asks of the case."""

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


def _turn_passed(rule: Rule, f: Facts, open_: set[str]) -> bool:
    """Whether the case, its task done, is past approval step `rule`, which it wasn't asked: the
    flow neither asks it still nor would have gone another way before it. `open_`: the task and
    those of its approval steps the case is at."""
    task, k = rule.item["id"], rule.stage
    if k not in f.at and f.marks.get(k) is None:
        return False  # an earlier stage runs again, and this one after it
    here = {tasks.step_id(re.split("#|__appr_", a, maxsplit=1)[0]) for a in f.at.get(k, ())}
    if here & set(rule.before):
        return False  # sent back to before the step
    if rule.looped:
        return True  # some item is done, whichever the others are at
    chain = step_ids(task, rule.item["approval"]["chain"])
    if open_ - set(chain[chain.index(rule.id) + 1 :]):
        return False  # the task or an earlier link is open
    if any(f.values.get(f"{a}_outcome", "approve") != "approve" for a in _given(rule, f)):
        return False  # rejected or sent back
    outcomes, routes = rule.item.get("outcomes") or [], rule.item.get("route") or []
    picked = f.values.get(f"{task}_outcome") if outcomes else None
    away = any(o["id"] == picked and o.get("to") for o in outcomes)
    return not away and not any(r.get("outcome") == picked and f.holds(r["when"]) for r in routes)


def _given(rule: Rule, f: Facts) -> list[str]:
    """The approval steps of the rule's task decided on the answers as they are now (since the task
    was last sent; in a for-each, on any item's), one entry for each decision.
    ponytail: an approval kept over a reopened step (issue 550) reads as not given, so its site is
    listed; read `kept_flag` if that comes up."""
    task = rule.item["id"]
    since = min(f.done[task]) if rule.looped else max(f.done[task])
    approvals = [a for a in f.done if a.startswith(f"{task}__appr_")]
    return [a for a in approvals for t in f.done[a] if t > since]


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
        if task not in f.done:
            return None
        here = {a.split("#", 1)[0] for a in (*f.at.get(k, ()), *f.beside)}
        open_ = {a for a in here if a == task or a.startswith(f"{task}__appr_")}
        asked = rule.id in open_ or (rule.id in f.done and added is None)
        if not asked and not _turn_passed(rule, f, open_):
            return None
        holds = f.decides(rule)
        if added is not None:
            # in a for-each the chain has one link: each time the task was sent takes an approval
            wanted = len(f.done[task]) if rule.looped else added.needed
            given = [a for a in _given(rule, f) if a in added.covers]
            if open_ & set(added.covers) or len(given) >= wanted:
                return None
            if holds is None or names(rule.body) & f.due:
                why = f"{added.why}, and whether it is needed can't be told yet"
                return Recheck(rule.kind, rule.id, k, _asked(False), "Can't tell yet", why)
        return None if holds is None else out(_asked(asked), _asked(holds))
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
            "select case_id, task_def_key, outcome, created_at from app.submissions"
            " where case_id = any(:ids) and status <> 'failed' order by created_at"
        ),
        {"ids": case_ids},
    )
    for r in done:
        out[r.case_id].done.setdefault(r.task_def_key, []).append(r.created_at)
        if r.outcome is not None:  # the latest: rows come oldest first
            out[r.case_id].values[f"{r.task_def_key}_outcome"] = r.outcome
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
