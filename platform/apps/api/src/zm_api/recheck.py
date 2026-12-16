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
- `approval`: an approval step's `when`, by `<task>#<n>` (its place in the chain);
- `rule_table`: the table a rule step looks up, by the step's id.

What happened comes from our own records (`app.submissions`, the stage marks `m_<stage>` and
where the case is), except a rule table's outputs, which come from Operaton's decision history
(history level full) on the stage instance that ran it.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_api.errors import ApiError
from zm_api.operaton import OperatonClient
from zm_api.releases import ReleaseRow
from zm_schema.approvals import step_ids
from zm_schema.blocks import blocks_in, steps_in
from zm_schema.conditions import evaluate
from zm_schema.models import Condition
from zm_schema.rules import ROW

_CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)
OTHERWISE = "Otherwise"
NEXT = "Next step"
FINISHED = ("done", "skipped")


@dataclass(frozen=True)
class Rule:
    kind: str
    id: str
    stage: str
    body: Any
    """What is compared across releases."""
    item: Any = field(compare=False, hash=False)
    """The stage, block or step holding it."""


@dataclass(frozen=True)
class Recheck:
    kind: str
    rule: str
    stage: str
    was: str
    now: str


def flow_rules(workflow: Mapping[str, Any], flow_key: str) -> dict[tuple[str, str], Rule]:
    """Every rule of the flow, by `(kind, id)`."""
    flow = tasks._flow(workflow, flow_key)
    if flow is None:
        return {}
    out: dict[tuple[str, str], Rule] = {}

    def add(kind: str, id_: str, stage: str, body: Any, item: Any) -> None:
        out[(kind, id_)] = Rule(kind, id_, stage, body, item)

    for stage in tasks.flat_flow(workflow, flow)["stages"]:
        k, items = stage["key"], stage.get("tasks") or []
        if stage.get("run_if"):
            add("run_if", k, k, stage["run_if"], stage)
        for b in blocks_in(items):
            if "branches" in b:
                branches = [{"label": x["label"], "when": x["when"]} for x in b["branches"]]
                add("decision", b["key"], k, {"mode": b.get("mode", "first"), "b": branches}, b)
        for t in steps_in(items):
            if "rule" in t:
                add("rule_table", t["id"], k, workflow.get("rules", {}).get(t["rule"]), t)
            if t.get("skip_if"):
                add("skip_if", t["id"], k, t["skip_if"], t)
            if t.get("route"):
                add("route", t["id"], k, t["route"], t)
            for i, link in enumerate((t.get("approval") or {}).get("chain", [])):
                if link.get("when"):
                    add("approval", f"{t['id']}#{i}", k, link["when"], t)
    return out


def _canon(x: Any) -> str:
    return json.dumps(x, sort_keys=True)


def changed_rules(old: Mapping[str, Any], new: Mapping[str, Any], flow_key: str) -> list[Rule]:
    """The new release's rules that the old one has too, changed (a rule table: its DMN, which
    is compiled from the table alone)."""
    was = flow_rules(old, flow_key)
    return [
        r
        for key, r in flow_rules(new, flow_key).items()
        if key in was and _canon(was[key].body) != _canon(r.body)
    ]


@dataclass
class Facts:
    """One case, as the rules read it."""

    values: dict[str, Any]
    """Its latest field values and step outcomes (`<task>_outcome`), plus `initiator_groups`."""
    types: dict[str, str]
    levels: dict[str, list[int]]
    done: dict[str, list[datetime]] = field(default_factory=dict)
    """Task id → when it was submitted (`app.submissions`)."""
    at: Mapping[str, set[str]] = field(default_factory=dict)
    """Stage key → the activity ids the case is at."""
    marks: dict[str, Any] = field(default_factory=dict)
    """Stage key → its `m_<stage>` mark."""
    tables: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Rule step id → (its outputs then, its outputs now)."""

    def holds(self, cond: Any) -> bool | None:
        """Whether a rule holds on the case's values now; None when it can't be read here: a
        `legacy` rule, one this API can't parse, or one reading an engine variable (a stage's
        result, a rule table's output) or an outcome the case has no record of."""
        if not _needs(cond) <= self.values.keys():
            return None
        try:
            return evaluate(_CONDITION.validate_python(cond), self.values, self.types, self.levels)
        except (ValidationError, ValueError, TypeError):
            return None

    def touched(self, ids: set[str], stage: str) -> bool:
        """A step of `ids` was submitted, or the case is at it (or at one of its approvals)."""
        here = {a.split("#", 1)[0].split("__appr_", 1)[0] for a in self.at.get(stage, ())}
        return bool(ids & (set(self.done) | here))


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
        for v in cond.values():
            out |= _needs(v)
    return out


def _ids(items: Any) -> set[str]:
    return {s["id"] for s in steps_in(items)}


def _runs(yes: bool) -> str:
    return "Runs" if yes else "Skipped"


def _asked(yes: bool) -> str:
    return "Asked" if yes else "Not asked"


def recheck(rule: Rule, f: Facts) -> Recheck | None:
    """What the changed `rule` decided for the case, and what it would decide now; None when the
    case hasn't passed it, it would decide the same, or it can't be read here."""
    k = rule.stage
    finished = f.marks.get(k) in FINISHED

    def out(was: str, now: str) -> Recheck | None:
        return None if was == now else Recheck(rule.kind, rule.id, k, was, now)

    if rule.kind == "run_if":
        if not finished and k not in f.at:
            return None
        holds = f.holds(rule.body)
        return None if holds is None else out(_runs(f.marks.get(k) != "skipped"), _runs(holds))
    if rule.kind == "skip_if":
        ran = f.touched({rule.id}, k)
        if not ran and not finished:
            return None
        skip = f.holds(rule.body)
        return None if skip is None else out(_runs(ran), _runs(not skip))
    if rule.kind == "approval":
        task, i = rule.id.rsplit("#", 1)
        aid = step_ids(task, rule.item["approval"]["chain"])[int(i)]
        if task not in f.done:
            return None
        asked = aid in f.done or any(a.split("#", 1)[0] == aid for a in f.at.get(k, ()))
        if not asked and not finished:
            return None  # its turn hasn't come
        holds = f.holds(rule.body)
        return None if holds is None else out(_asked(asked), _asked(holds))
    if rule.kind == "decision":
        branches = rule.item["branches"]
        hit = [b["label"] for b in branches if f.touched(_ids(b["steps"]), k)]
        # ponytail: an empty `otherwise` taken by a case still in the stage isn't seen; compare
        # its position with the block's (migration._position) if that case comes up
        if not hit and not finished and not f.touched(_ids(rule.item.get("otherwise")), k):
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
        after = min(f.done[rule.id])
        routes = rule.item["route"]
        taken = next(
            (
                r["label"]
                for r in routes
                if any(t > after for t in f.done.get(r["to"], [])) or f.touched({r["to"]}, k)
            ),
            NEXT,
        )
        holds = [f.holds(r["when"]) for r in routes]
        if None in holds:
            return None
        now = next((r["label"] for r, h in zip(routes, holds, strict=True) if h), NEXT)
        return out(taken, now)
    if rule.kind == "rule_table" and rule.id in f.tables:
        return out(*f.tables[rule.id])
    return None


def would_run(new: Mapping[str, Any], flow_key: str, stage: str, task: str, f: Facts) -> bool:
    """A step the case skips on a move (issue 333): whether its own rules would let it run on the
    case's values now. Its stage's `run_if` must hold and its `skip_if` must not; a rule that
    can't be read here doesn't stop it."""
    rules = flow_rules(new, flow_key)
    run_if = rules.get(("run_if", stage))
    skip_if = rules.get(("skip_if", task))
    return (run_if is None or f.holds(run_if.body) is not False) and (
        skip_if is None or f.holds(skip_if.body) is not True
    )


def reads_initiator(
    new: Mapping[str, Any], flow_key: str, changed: list[Rule], skipped: list[Any]
) -> bool:
    """A rule to evaluate checks the initiator's groups: only then are they read."""
    rules = flow_rules(new, flow_key)
    bodies = [r.body for r in changed] + [
        r.body
        for s in skipped
        for r in (rules.get(("run_if", s.stage)), rules.get(("skip_if", s.task)))
        if r is not None
    ]
    return "initiator_" in _canon(bodies)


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


def _outputs(found: Mapping[str, Any]) -> str:
    shown = [f"{k}: {v}" for k, v in sorted(found.items()) if k != ROW]
    return ", ".join(shown) or "No row"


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
    on the case's values. Reads only."""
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
        then = {
            o.get("variableName") or o.get("clauseName"): o.get("value")
            for o in ran[-1].get("outputs", [])
        }
        try:
            decision = await operaton.decision_id(
                new.deployment_id, f"{prefix}__rule__{r.item['rule']}"
            )
            result = await operaton.evaluate_decision(
                decision, {k: values.get(k) for k in r.body.get("inputs", [])}
            )
        except ApiError:
            continue
        now = {k: v.get("value") for k, v in (result[0] if result else {}).items()}
        out[r.id] = (_outputs(then), _outputs(now))
    return out
