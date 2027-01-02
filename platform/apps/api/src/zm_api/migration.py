"""Move running cases to the active release (#66, blueprint §11 "Live changes").

By default a running case finishes on the release it started on (#43). The owner may move cases
of an older release to the active one, from the console, in two steps:

1. **Impact** (`impact`): for each older release that still has running cases, Operaton builds
   the migration plans (`POST /migration/generate`, `/migration/validate`) from that release's
   process definitions to the active one's, one per process: the flow's main process and each
   stage's. Operaton checks a plan only against the two definitions; whether a case can follow
   it is ours to check, before anything moves: every activity the case is in now (its main
   process's stage call activities and, inside each running stage, its open steps) must have an
   instruction. A case moves cleanly, or its problems say which stage or step the active release
   no longer has. Fields the active release requires of running cases (the owner's "running
   sites too" decision) that the case has no value for are listed as notes.
2. **Move** (`start`): the owner confirms some of the cases that move cleanly; the impact is
   computed again for them under a per-client lock (refused if any no longer moves), and
   Operaton migrates them in batches (`/migration/executeAsync`), one per pair of definitions:
   the running stages first, then the main processes. A called stage is a process of its own,
   which migrating its caller doesn't move (CallActivityBehavior.java:68-86), hence the pairs;
   once the main process runs the new definition, the stages it calls next come from the new
   release (`calledElementBinding="deployment"`, CallableElementUtil.java:94-96). Open tasks keep
   their ids and assignees (MigratingUserTaskInstance.java:64-83).

The move is recorded in `app.case_migrations` (0018). Reading it (`refresh`) asks Operaton how
far the batches are; once none is left running, each case's main process tells which release it
runs now, and `app.cases.release_version` follows: from then on the case shows the active
release's forms, labels and stages. The worker reads the running move each pass (`settle`), and
so does the next move, so this happens with the console closed too. A requirement added later
still binds only cases started from its release, unless the owner decided otherwise
(`tasks.binding`).

A release change (issue 434, `release_change`, client migration 0047) has the worker move them
instead of a person: the owner or the client admin opens one, or a publish with "Move running
sites" (issue 333) does; each pass, once no move runs, the oldest older release's cases it sorts
as moving, until none is left that would move later; the rest stay, listed with their problems.
Operaton moves a case's current position and never replays what came before it, so the impact
lists, per case, the new steps it will never reach (`skipped_steps`), and the move keeps them
(`app.case_migrations.skipped`) for Running sites to offer reopening their stage.
"""

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.engine import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    cases,
    corrections,
    imports,
    missing_approvals,
    missing_details,
    one_value,
    org_moves,
    quiet,
    reassign,
    recheck,
    releases,
    repair,
    step_gates,
    tasks,
)
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import ApiError, Conflict, NotFound, UnprocessableContent
from zm_api.operaton import Json, OperatonClient, OperatonError, time_of
from zm_api.releases import ReleaseRow
from zm_api.step_gates import activities
from zm_compiler.compile import (
    GATE_TURN,
    UNDOABLE,
    cleanup_marks,
    hold_node,
    hold_rule_node,
    milestone_flag,
    step_ref,
    trigger_marks,
    trigger_state,
)
from zm_schema import approvals as policy
from zm_schema.blocks import blocks_in, count_var, steps_in, sum_var, tasks_in
from zm_schema.conditions import limit_var
from zm_schema.groups import did_var, level_groups
from zm_schema.locale import timezone_of
from zm_schema.models import (
    StepRef,
    after_any,
    after_key,
    after_needs,
    after_step,
    after_triggers,
    enough_words,
)
from zm_schema.models import gated as gated_stage
from zm_schema.rules import doers_read, person_inputs, person_var
from zm_schema.rules import var as rule_var

log = logging.getLogger("zm_api.migration")

_PARALLEL = 8
"""Operaton calls in flight at once while reading the cases' activity trees."""


# --- the plans --------------------------------------------------------------------------------


@dataclass
class Plan:
    """One process's migration plan between two releases' definitions."""

    source_id: str
    target_id: str
    body: Json
    """As `/migration/generate` answered it: what `/migration/executeAsync` takes."""
    mapped: set[str]
    """The source activities with an instruction."""
    failures: dict[str, list[str]]
    """Source activity → why Operaton refuses its instruction (`/migration/validate`)."""


class Plans:
    """The plans from one release to another, generated once per process key as cases need them.
    A key the target release doesn't have has no plan (None)."""

    def __init__(
        self,
        operaton: OperatonClient,
        source: list[Json],
        target: list[Json],
        renames: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self.operaton = operaton
        self.renames = renames or {}
        self.key_of = {d["id"]: d["key"] for d in source}
        self.source = {d["key"]: d["id"] for d in source}
        self.target = {d["key"]: d["id"] for d in target}
        self._plans: dict[str, asyncio.Task[Plan | None]] = {}

    @classmethod
    async def between(cls, operaton: OperatonClient, old: ReleaseRow, new: ReleaseRow) -> "Plans":
        source, target = await asyncio.gather(
            operaton.definitions_in(old.deployment_id), operaton.definitions_in(new.deployment_id)
        )
        return cls(operaton, source, target, parallel_renames(old, new))

    async def _generate(self, key: str) -> Plan | None:
        if key not in self.source or key not in self.target:
            return None
        body = await self.operaton.generate_migration(self.source[key], self.target[key])
        # the gateways of a parallel group were renamed in schema v4 (issue 215): the generated
        # plan maps only equal ids, so those are mapped here
        have = {a for i in body.get("instructions") or [] for a in i.get("sourceActivityIds") or []}
        extra = [
            {"sourceActivityIds": [old], "targetActivityIds": [new]}
            for old, new in self.renames.get(key, {}).items()
            if old not in have
        ]
        if extra:
            body = {**body, "instructions": [*(body.get("instructions") or []), *extra]}
        report = await self.operaton.validate_migration(body)
        failures: dict[str, list[str]] = {}
        for found in report.get("instructionReports") or []:
            for activity in (found.get("instruction") or {}).get("sourceActivityIds") or []:
                failures.setdefault(activity, []).extend(found.get("failures") or [])
        mapped = {
            a for i in body.get("instructions") or [] for a in i.get("sourceActivityIds") or []
        }
        return Plan(self.source[key], self.target[key], body, mapped, failures)

    async def of(self, key: str) -> Plan | None:
        if key not in self._plans:
            self._plans[key] = asyncio.ensure_future(self._generate(key))
        return await self._plans[key]


def _stage_units(
    workflow: Mapping[str, Any], main: str, flow_key: str
) -> Iterable[tuple[str, Any]]:
    """(process key, stage) for every stage of a flow and of the sub-flows (S3-54)."""
    flow = next((f for f in workflow.get("flows") or [] if f.get("key") == flow_key), {})
    for stage in flow.get("stages") or []:
        yield f"{main}__{stage.get('key')}", stage
    prefix = main.removesuffix("__" + flow_key) + "__sub__"
    for name, sub in (workflow.get("subflows") or {}).items():
        for stage in sub.get("stages") or []:
            yield f"{prefix}{name}__{stage.get('key')}", stage


def parallel_renames(old: ReleaseRow, new: ReleaseRow) -> dict[str, dict[str, str]]:
    """Process key → {old gateway id: new gateway id}, for a release from schema v3 or older to
    v4 or later (issue 215). A v3 parallel group at item `i` of a stage had the gateways
    `split{i}` and `join{i}`; a v4 block `<key>` has `<key>__split` and `<key>__join`. The
    groups and the blocks are matched by position (the n-th group of a stage, the n-th parallel
    block of it), and only in a stage where their counts agree: a case waiting at a join can then
    move. (The v3 compiler had no `enter{i}` node: the flow entered a group at `split{i}`.)"""
    # v4's blocks are what every later schema has (v5 added org moves only, #332)
    old_v, new_v = old.workflow.get("schema_version") or 0, new.workflow.get("schema_version") or 0
    if old_v > 3 or new_v < 4:
        return {}
    out: dict[str, dict[str, str]] = {}
    for flow_key, main in old.process_keys.items():
        target = dict(_stage_units(new.workflow, new.process_keys.get(flow_key, main), flow_key))
        for pkey, stage in _stage_units(old.workflow, main, flow_key):
            items = stage.get("tasks") or []
            groups = [i for i, x in enumerate(items) if isinstance(x, dict) and "parallel" in x]
            blocks = [
                x["key"]
                for x in (target.get(pkey) or {}).get("tasks") or []
                if isinstance(x, dict) and "lanes" in x
            ]
            if groups and len(groups) == len(blocks):
                for i, k in zip(groups, blocks, strict=True):
                    out.setdefault(pkey, {}).update(
                        {f"split{i}": f"{k}__split", f"join{i}": f"{k}__join"}
                    )
    return out


# --- milestone gates (#410) -------------------------------------------------------------------
# A stage that waits for a step of another (#409), or says what a failed trigger does (issue 546),
# waits at a gate of its own, `after_<stage>` (`early_<stage>` when a start rule may start it),
# which the main process starts with the case. A case started on a release without that gate has
# no token there, and a move can't add one: the stage would never start. So the move starts the
# gate itself once Operaton moved the case, and marks the milestones the case passed already.


def gated(workflow: Mapping[str, Any], flow_key: str) -> dict[str, list[Any]]:
    """The flow's stages that wait at a gate of their own, each with its `after`."""
    flow = next((f for f in workflow.get("flows", []) if f.get("key") == flow_key), {})
    return {s["key"]: s["after"] for s in flow.get("stages", []) if gated_stage(s)}


def to_open(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    flow_key: str,
    tree: Mapping[str, Any],
    marks: Mapping[str, Any],
) -> list[str]:
    """The stages whose gate a case moving from `old` to `new` needs: gated in `new` only, and the
    case is neither at the gate nor past it, i.e. the stage isn't waiting to start, running, or
    marked (`m_<stage>`: started, done or skipped). `tree`: the main instance's activities."""
    before = gated(old, flow_key)
    at = {str(a.get("activityId")) for a in activities(tree)}
    return [
        k
        for k in gated(new, flow_key)
        if k not in before
        and not {f"after_{k}", f"early_{k}", f"call_{k}", f"unmet_{k}"} & at
        and not {hold_node(k), hold_rule_node(k)} & at
        and marks.get(k) is None
    ]


async def passed(
    operaton: OperatonClient,
    code: str,
    main_key: str,
    refs: Iterable[StepRef | Mapping[str, Any]],
    loops: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The milestone marks (#409) a case already earned on a release without them: its step
    completed, nothing of it is open (neither the step, sent back, nor its approval chain), and,
    when the milestone names one, with that outcome. A skipped step, or one its chain rejected,
    earns none: the gate then waits for the step's stage to end, as #409's does. In a for-each
    (`loops`: its block's key), a mark of success takes every item, one of `ended` any."""
    refs = [StepRef.model_validate(r) for r in refs]
    if not refs:
        return {}
    runs = await operaton.history_instances(code)
    out: dict[str, str] = {}
    for ref in refs:
        for run in runs:
            # a side step (issue 507) ran in the case's main process
            if run.get("processDefinitionKey") not in (f"{main_key}__{ref.stage}", main_key):
                continue
            mine = [
                a
                for a in await operaton.history_activities(run["id"], "userTask")
                if a.get("activityId") == ref.step
                or str(a.get("activityId")).startswith(f"{ref.step}__appr_")
            ]
            done = any(
                a["activityId"] == ref.step and a.get("endTime") and not a.get("canceled")
                for a in mine
            )
            if not done or any(not a.get("endTime") for a in mine):
                continue
            block = (loops or {}).get(ref.step)
            each = ref.needs != "ended"
            if (
                block is not None
                and each
                and not await _every_item(operaton, run["id"], block, mine, ref)
            ):
                continue
            # each approval of its chain that ran: its last answer (the one its gateway read)
            chain = sorted({str(a["activityId"]) for a in mine} - {ref.step})
            names = [f"{x}_outcome" for x in chain]
            if ref.outcome is not None:
                names.append(f"{ref.step}_outcome")
            said: dict[str, set[Any]] = {}  # one answer, but for an item's in a for-each
            for v in await operaton.history_variables([run["id"]], names) if names else []:
                said.setdefault(str(v.get("name")), set()).add(v.get("value"))
            if not all(_said(said, x, "approve", each) for x in chain):
                continue  # rejected (or the case's chain ended otherwise): as #409's marker
            if ref.outcome is not None and not _said(said, ref.step, ref.outcome, each):
                continue
            out[milestone_flag(ref)] = "true"
            break
    return out


def _as_held(rule: Any) -> Any:
    """`rule` with a list's `{count}` and `{sum}` read as the variables the engine holds them in."""
    if isinstance(rule, list):
        return [_as_held(x) for x in rule]
    if not isinstance(rule, dict):
        return rule
    for key, var in (("count", count_var), ("sum", sum_var)):
        if "op" in rule and isinstance(rule.get(key), str):
            return {"field": var(rule[key]), **{k: v for k, v in rule.items() if k != key}}
    return {k: _as_held(v) for k, v in rule.items()}


async def ever_done(
    operaton: OperatonClient,
    code: str,
    main_key: str,
    main: str,
    steps: Collection[tuple[str, str]],
    old: Mapping[str, Any],
) -> set[tuple[str, str]]:
    """Which of `steps` (stage, step) went their normal way on at least once in this run of the
    case, as `old` compiled it (issue 525). As the mark a clean-up reads, which nothing takes back:
    what was done then is done, though the step was sent back since, is open again, or was left by
    a button that leads elsewhere. In a for-each, by any item."""
    if not steps:
        return set()
    flow = next((f for f in old["flows"] if main_key.endswith(f"__{f['key']}")), {})
    known = {
        (s["key"], t["id"]): t for s in flow.get("stages", []) for t in tasks_in(s.get("tasks"))
    }
    out: set[tuple[str, str]] = set()
    for run in await operaton.history_instances(code):
        if run.get("rootProcessInstanceId") != main:
            continue
        ran = run.get("processDefinitionKey")  # a side step (issue 507): in the main process
        here = [x for x in steps if ran in (main_key, f"{main_key}__{x[0]}")]
        if not (here := [x for x in here if x not in out]):
            continue
        acts = await operaton.history_activities(run["id"], "userTask")
        bodies = await operaton.history_activities(run["id"], "multiInstanceBody")
        updates = await operaton.history_detail(run["id"])
        out |= {
            x for x in here if _went_on(known.get(x) or {"id": x[1]}, acts, bodies, updates, old)
        }
    return out


def _went_on(
    step: Mapping[str, Any],
    acts: list[Json],
    bodies: list[Json],
    updates: list[Json],
    old: Mapping[str, Any],
) -> bool:
    """Whether any time the step was done, it went its normal way on: its button and routes led
    nowhere else, by the values of that moment, and then its approvals, if any, all passed."""
    key = step["id"]
    whole = {b["id"]: b for b in bodies}

    def scope(a: Json) -> Any:
        """What holds the step: an item of a for-each, else the stage (an approval several people
        give is in a body of its own)."""
        parent = a.get("parentActivityInstanceId")
        return whole[parent].get("parentActivityInstanceId") if parent in whole else parent

    def approved(asked: list[Json]) -> bool:
        body = whole.get(asked[0].get("parentActivityInstanceId"), {})
        given = [a for a in asked if a.get("endTime") and not a.get("canceled")]
        if not given or any(not a.get("endTime") for a in asked) or body.get("canceled"):
            return False
        last = max(time_of(a["endTime"]) for a in given)  # the answer its gateway read
        name = f"{asked[0]['activityId']}_outcome"
        return bool(_values_at(updates, last).get(name) == "approve")

    times = sorted((a for a in acts if a["activityId"] == key), key=lambda a: a["startTime"])
    chain = [a for a in acts if str(a["activityId"]).startswith(f"{key}__appr_")]
    for i, a in enumerate(times):
        if not a.get("endTime") or a.get("canceled"):
            continue
        end = time_of(a["endTime"])
        if not _onward(step, _values_at(updates, end), old, end):
            continue
        again = next(
            (time_of(b["startTime"]) for b in times[i + 1 :] if scope(b) == scope(a)), None
        )
        asked: dict[str, list[Json]] = {}
        for b in chain:
            at = time_of(b["startTime"])
            if scope(b) == scope(a) and at >= end and (again is None or at < again):
                asked.setdefault(b["activityId"], []).append(b)
        if all(map(approved, asked.values())):
            return True
    return False


def _values_at(updates: list[Json], at: datetime) -> dict[str, Any]:
    """A process's variables at a moment, from their updates, oldest first."""
    return {u["variableName"]: u.get("value") for u in updates if time_of(u["time"]) <= at}


def _onward(
    step: Mapping[str, Any], values: dict[str, Any], old: Mapping[str, Any], at: datetime
) -> bool:
    """Whether a step done with `values` goes its normal way on, as compiled: its button's routes
    in order, then the button's own `to`. `at`: when it was done, whose date a route compared with
    today went by (issue 497). A route that can't be read here doesn't count: a clean-up
    too many is seen, one missed isn't."""
    outs, routes = step.get("outcomes") or [], step.get("route") or []
    button = None
    if outs:
        said = values.get(f"{step['id']}_outcome")
        # one button and no gateway: it is what was pressed, and no route is read
        single = len(outs) == 1 and all(r.get("outcome") is None for r in routes)
        chosen = outs[0] if single else next((o for o in outs if o["id"] == said), None)
        if chosen is None or chosen.get("to") is not None:
            return False
        if single:
            return True
        button = chosen["id"]
    whens = [_as_held(r["when"]) for r in routes if r.get("outcome") == button]
    if not whens:
        return True
    names = {x for w in whens for x in recheck.names(w)}
    types = tasks.field_types(old, old.get("fields", {}))
    kinds = {n: types.get(n, "number") for n in names}  # not a field: a list's count or total
    facts = recheck.Facts(
        values=values, types=kinds, levels=tasks._org_levels(old), zone=timezone_of(old), now=at
    )
    return not any(facts.holds(w) for w in whens)


def _said(said: Mapping[str, set[Any]], step: str, want: str, each: bool) -> bool:
    """Whether a step's answer was `want`: in every item of a for-each, or in one."""
    found = said.get(f"{step}_outcome", set())
    return found == {want} if each else want in found


async def _every_item(
    operaton: OperatonClient, run: str, block: str, mine: list[Json], ref: StepRef
) -> bool:
    """Whether a for-each has ended with `ref`'s step done in each of its items."""
    bodies = await operaton.history_activities(run, "multiInstanceBody")
    whole = [a for a in bodies if a.get("activityId") == f"{block}#multiInstanceBody"]
    subs = await operaton.history_activities(run, "subProcess")
    items = {a["id"] for a in subs if a.get("activityId") == block}
    did = {a.get("parentActivityInstanceId") for a in mine if a["activityId"] == ref.step}
    ended = bool(whole) and all(a.get("endTime") and not a.get("canceled") for a in whole)
    return ended and bool(items) and items <= did


def new_triggers(old: ReleaseRow, new: ReleaseRow, flow_key: str) -> dict[str, list[Any]]:
    """`gated` in `new`, where `old` has no such gate or one that opens on something else: a case
    may lack the gate, or a step's mark, or wait at it for what the move just decided."""
    was, now = _conditions(old.workflow, flow_key), _conditions(new.workflow, flow_key)
    return {k: a for k, a in gated(new.workflow, flow_key).items() if was.get(k) != now[k]}


def _conditions(workflow: Mapping[str, Any], flow_key: str) -> dict[str, tuple[Any, Any]]:
    """Per gated stage, what its gate's condition is made of: each trigger with what it needs, and
    what a failed one does."""
    flow = next((f for f in workflow.get("flows", []) if f.get("key") == flow_key), {})
    version = workflow.get("schema_version")

    def made_of(e: Any) -> Any:
        if (some := after_any(e)) is not None:  # issue 547
            return frozenset(map(made_of, some[0])), some[1]
        return *trigger_marks(e, version), after_needs(e, version)

    return {
        s["key"]: (
            set(map(made_of, s["after"])),
            s.get("if_not_met") or "wait",
        )
        for s in flow.get("stages", [])
        if gated_stage(s)
    }


@dataclass(frozen=True)
class Gates:
    """What a move does for a case's new gates (#410)."""

    stages: list[str]
    """The stages whose gate it starts."""
    flags: dict[str, str]
    """The milestone marks it sets first, so a gate whose steps are done passes at once."""
    waiting: dict[str, list[Any]]
    """Per stage, the `after` entries it still waits for."""
    failed: dict[str, list[Any]] = field(default_factory=dict)
    """Per stage, the entries that can't be met any more (issue 546): its `if_not_met` decides.
    Also of a gate the case waits at already, whose condition the new release changed."""


async def gates(
    operaton: OperatonClient,
    old: ReleaseRow,
    new: ReleaseRow,
    flow_key: str,
    code: str,
    main: str,
    tree: Mapping[str, Any],
) -> Gates:
    """`to_open` and `passed` for one case from the engine's state now (`main`: its main
    instance, `tree` its activities): reading it again after the gates started finds none."""
    after = new_triggers(old, new, flow_key)
    if not after:
        return Gates([], {}, {})
    version = new.workflow.get("schema_version")
    read = {*(f"m_{k}" for k in after), *(n for a in after.values() for e in a
                                          for n in trigger_marks(e, version))}  # fmt: skip
    held: dict[str, Any] = {k: await operaton.variable(main, k) for k in sorted(read)}
    marks = {k: held[f"m_{k}"] for k in after}
    stages = to_open(old.workflow, new.workflow, flow_key, tree, marks)
    refs = [
        step_ref(e, version)
        for k in after
        if marks[k] is None
        for e in after_triggers(after[k])
        if after_step(e) and held[trigger_marks(e, version)[2]] is None
    ]
    flags = await passed(
        operaton, code, new.process_keys.get(flow_key, ""), refs, loops(new.workflow)
    )
    held |= flags
    found: dict[str, dict[str, list[Any]]] = {"open": {}, "failed": {}, "met": {}}
    for k in (k for k in after if marks[k] is None):
        for e in after[k]:
            found[trigger_state(e, held, version)].setdefault(k, []).append(e)
    waiting = {k: found["open"].get(k, []) for k in stages}
    return Gates(stages, flags, waiting, found["failed"])


def new_step_gates(old: ReleaseRow, new: ReleaseRow, flow_key: str) -> dict[str, list[Json]]:
    """Issue 548: per stage of `new` that changed, its steps with a trigger of their own. A case
    in it may lack the marks they read, or wait at a gate for what the move just decided."""
    flow = next((f for f in old.workflow.get("flows", []) if f.get("key") == flow_key), {})
    was = {s["key"]: s for s in flow.get("stages", [])}
    return {
        k: steps
        for k, (stage, steps) in step_gates.waiting(new.workflow, flow_key).items()
        if was.get(k) != stage
    }


async def step_flags(
    operaton: OperatonClient,
    new: ReleaseRow,
    flow_key: str,
    code: str,
    main: str,
    waits: Mapping[str, list[Json]],
) -> dict[str, str]:
    """The marks `new_step_gates` read that the case earned on a release without them."""
    version = new.workflow.get("schema_version")
    refs = [
        step_ref(a, version)
        for steps in waits.values()
        for t in steps
        for a in after_triggers(t["after"])
        if after_step(a)
    ]
    held = {n: await operaton.variable(main, n) for n in sorted(map(milestone_flag, refs))}
    refs = [r for r in refs if held[milestone_flag(r)] is None]
    return await passed(
        operaton, code, new.process_keys.get(flow_key, ""), refs, loops(new.workflow)
    )


def loops(workflow: Mapping[str, Any]) -> dict[str, str]:
    """Each step inside a for-each, and the block's key."""
    return {
        x["id"]: b["key"]
        for f in workflow.get("flows", [])
        for s in f.get("stages", [])
        for b in blocks_in(s.get("tasks"))
        if "for_each" in b
        for x in steps_in(b["steps"])
    }


def gate_notes(workflow: Mapping[str, Any], flow_key: str, found: Gates) -> list[str]:
    """The move's preview of its gates, in words: "Fit-out opens on the move: it starts once
    Legal's Sign LOI is done"."""
    flow = next((f for f in workflow.get("flows", []) if f.get("key") == flow_key), {})
    stages = {s["key"]: s for s in flow.get("stages", [])}

    def words(e: Any) -> str:
        if (some := after_any(e)) is not None:  # issue 547
            return f"{enough_words(some[1])} ({', '.join(map(words, some[0]))})"
        stage = stages.get(after_key(e), {})
        name = str(stage.get("name", after_key(e)))
        if not after_step(e):
            return name
        step = next((t for t in tasks_in(stage.get("tasks")) if t["id"] == e["step"]), {})
        said = f"{name}'s {step.get('name', e['step'])}"
        return said + (f" ({e['outcome']})" if e.get("outcome") else "")

    out = []
    for k in dict.fromkeys([*found.stages, *found.failed]):
        name = stages.get(k, {}).get("name", k)
        how = stages.get(k, {}).get("if_not_met")
        waiting = [words(e) for e in found.waiting.get(k, [])]
        failed = [words(e) for e in found.failed.get(k, [])]
        if failed and how != "start":  # issue 546
            why = f"{', '.join(failed)} can't succeed any more"
            then = {
                "skip": f"{name} will be skipped",
                "wait": f"{name} will wait until someone starts it",
                None: f"{name} will wait until someone starts it",
            }
            out.append(
                f"{why}: {'the move rejects the case' if isinstance(how, dict) else then[how]}"
            )
            continue
        when = (
            f"once {', '.join(waiting)} {'is' if len(waiting) == 1 else 'are'} done"
            if waiting
            else "at once"
        )
        out.append(f"{name} opens on the move: it starts {when}")
    return out


async def open_gates(
    operaton: OperatonClient, old: ReleaseRow, new: ReleaseRow, flow_key: str, code: str, main: str
) -> list[str]:
    """Starts the case's new gates, the milestones it passed marked first, once Operaton moved it
    to `new`; returns the stages it opened. Idempotent: a gate started, or a stage started or
    marked, needs nothing, so a second call (a retried pass) opens nothing twice. One
    modification is one transaction: refused, it changes nothing."""
    waits = new_step_gates(old, new, flow_key)
    if not new_triggers(old, new, flow_key) and not waits:  # most moves: no engine read
        return []
    tree = await operaton.activity_instances(main)
    found = await gates(operaton, old, new, flow_key, code, main, tree)
    first: dict[str, Any] = dict(found.flags)
    first |= await step_flags(operaton, new, flow_key, code, main, waits)
    # raised, so a gate the case already waits at reads its new condition now (issue 546)
    first[GATE_TURN] = int(await operaton.variable(main, GATE_TURN) or 0) + 1
    await operaton.set_variables(main, first)
    if waits:
        key = new.process_keys.get(flow_key, "")
        await step_gates.wake(operaton, new.workflow, flow_key, key, main, moved=True)
    if not found.stages:
        return []
    flow = next(f for f in new.workflow["flows"] if f["key"] == flow_key)
    early = {(r.get("opens") or {}).get("stage") for r in flow.get("start_rules") or []}
    starts: list[Json] = [
        {
            "type": "startBeforeActivity",
            "activityId": f"early_{k}" if k in early else f"after_{k}",
        }
        for k in found.stages
    ]
    names = ", ".join(found.stages)
    await operaton.modify(main, starts, f"Moved to v{new.version}: {names} now wait for a step")
    return found.stages


def _undoable(workflow: Mapping[str, Any], flow_key: str) -> dict[str, dict[str, str | None]]:
    """The flow's stages whose cleanup names the steps it undoes (issue 525): each mark it reads,
    and the step it is of (None: the stage)."""
    flow = next((f for f in workflow.get("flows", []) if f.get("key") == flow_key), {})
    return {
        s["key"]: dict(zip(marks, (c.get("undoes") for c in s["cleanup"]), strict=True))
        for s in flow.get("stages", [])
        if (marks := cleanup_marks(s))
    }


async def _entered_done(
    operaton: OperatonClient, code: str, main: str, stages: Collection[str], calls: list[Json]
) -> set[str]:
    """Which of `stages` were done already as the case entered the flow (an import, or a move from
    another flow): the first the run says of them is `done`, before it ran them, if it ever did.
    None in a case reopened after it closed: its run starts with the closed run's marks, and the
    close undid that work. `calls`: the run's stage calls."""
    runs = await operaton.history_instances(code)
    if any(r["id"] == main and r.get("restartedProcessInstanceId") for r in runs):
        return set()
    first: dict[str, Json] = {}
    for u in await operaton.history_detail(main):  # oldest first
        first.setdefault(str(u.get("variableName")), u)
    out = set()
    for k in stages:
        said = first.get(f"m_{k}", {})
        if said.get("value") != "done":
            continue
        at = time_of(said["time"])
        if all(a["activityId"] != f"call_{k}" or time_of(a["startTime"]) > at for a in calls):
            out.add(k)
    return out


async def keep_undoable(
    operaton: OperatonClient, old: ReleaseRow, new: ReleaseRow, flow_key: str, code: str, main: str
) -> list[str]:
    """Issue 525: a case moved to a release whose cleanup names the steps it undoes gets what a
    case started there has: the marks of what this run of it did already (as the engine, which
    forgets a finished stage's cleanup in a reopen) or came in with as done, and the cleanup
    registered, which the process's start does. Returns the stages registered; a second call finds
    nothing to do."""
    was, now = _undoable(old.workflow, flow_key), _undoable(new.workflow, flow_key)
    asked = {
        k: new_marks
        for k, marks in now.items()
        if (new_marks := {m: step for m, step in marks.items() if m not in was.get(k, {})})
    }
    if not asked:  # most moves: no engine read
        return []
    of = {m: (k, step) for k, marks in asked.items() for m, step in marks.items() if step}
    key = new.process_keys.get(flow_key, "")
    done = await ever_done(operaton, code, key, main, set(of.values()), old.workflow)
    held = {mark: "true" for mark, step in of.items() if step in done}
    calls = await operaton.history_activities(main)
    ended = {a.get("activityId") for a in calls if a.get("endTime") and not a.get("canceled")}
    for k, marks in asked.items():
        held |= {m: "true" for m, step in marks.items() if step is None and f"call_{k}" in ended}
    entered = await _entered_done(operaton, code, main, asked, calls)
    given = imports.done_marks(new.workflow, flow_key, entered)
    held |= {m: given[m] for k in entered for m in asked[k]}
    if held:
        await operaton.set_variables(main, held)
    # a stage that finished with a cleanup brought it along
    flow = next((f for f in old.workflow.get("flows", []) if f.get("key") == flow_key), {})
    cleaned = {f"call_{s['key']}" for s in flow.get("stages", []) if s.get("cleanup")}
    there = {a.get("activityId") for a in await operaton.history_activities(main, "task")}
    missing = [
        k for k in asked if f"{UNDOABLE}{k}" not in there and f"call_{k}" not in cleaned & ended
    ]
    if missing:
        starts: list[Json] = [
            {"type": "startBeforeActivity", "activityId": f"{UNDOABLE}{k}"} for k in missing
        ]
        names = ", ".join(missing)
        await operaton.modify(main, starts, f"Moved to v{new.version}: {names} can be undone")
    return missing


# --- impact -----------------------------------------------------------------------------------


Blocked = Literal["finishes", "fix", "later"]
BLOCKED: tuple[Blocked, ...] = ("finishes", "fix", "later")
"""Issue 434, most severe first: `finishes` runs to its end on its release, `fix` needs a person
(People, or our repair), `later` clears by itself."""


@dataclass
class Running:
    """One running case on an older release, as the impact screen shows it."""

    code: str
    flow: str
    stages: list[str] = field(default_factory=list)
    """The stages it is in now, by name."""
    open_steps: list[str] = field(default_factory=list)
    """Its open steps (user tasks), by name."""
    problems: list[str] = field(default_factory=list)
    """Why it can't move; empty: it moves cleanly."""
    notes: list[str] = field(default_factory=list)
    """What changes for it when it moves, e.g. a field now required that it has no value for."""
    instances: dict[str, str] = field(default_factory=dict)
    """Process instance id → its process key: the main process first, then each running stage."""
    ups: dict[str, str] = field(default_factory=dict)
    """`initiator_up_<n>` the new release's relative approvers need (#217), set on the move."""
    counts: dict[str, float | str | None] = field(default_factory=dict)
    """`tasks.count_names` of the new release (issue 218, #214), set on the move: only a
    form filling the field sends it, and the case's form may be behind it."""
    saved: dict[str, set[str]] = field(default_factory=dict)
    """Process instance id → the names of `counts` it keeps as they are: the groups a person had
    when their field was filled (issue 498)."""
    skipped: list["Skipped"] = field(default_factory=list)
    """Steps of the new release it will never reach (issue 333, `skipped_steps`)."""
    rechecks: list[recheck.Recheck] = field(default_factory=list)
    """Changed rules it passed that would decide otherwise now (issue 366); auto-move leaves it."""
    keep_only: bool = False
    """The stage "Reopen the stage" would reopen is one its rule now skips (#367): only Keep."""
    reopen_why: str | None = None
    """Why its stage can't be reopened, when `keep_only`."""
    blocks: list[tuple[Blocked, str]] = field(default_factory=list)
    """Issue 434: per problem, whether it clears by itself and what that means for the site."""
    asks: list[str] = field(default_factory=list)
    """#424: the labels of the fields asked as missing details once it moved."""
    can_ask: bool = False
    """The new release's processes wait where an approval is missing (issue 844)."""
    held_at: list[tuple[str, str, str]] = field(default_factory=list)
    """Where it waits for an approval the new release doesn't ask for before that stage: (process
    instance, waiting point, definition). `release_change` lets it on there, then moves it."""

    @property
    def moves(self) -> bool:
        return not self.problems

    @property
    def blocked(self) -> Blocked | None:
        """The most severe kind of its problems (issue 434); None: it moves cleanly."""
        kinds = {k for k, _ in self.blocks}
        return next((k for k in BLOCKED if k in kinds), "later" if self.problems else None)

    def block(self, kind: Blocked, problem: str, reason: str | None = None) -> None:
        """A problem (`problems`), its kind, and what it means for the site (`reason`, default
        the problem)."""
        if problem not in self.problems:
            self.problems.append(problem)
            self.blocks.append((kind, reason or problem))


@dataclass(frozen=True)
class Skipped:
    """A step of the new release a moved case never reaches (issue 333)."""

    stage: str
    """The stage's key: what a repair reopens."""
    stage_name: str
    task: str
    name: str
    would_run: bool = True
    """Its own rules (its stage's `run_if`, its `skip_if`) would run it on the case's values now
    (issue 366); False: it is skipped by its rule anyway."""


_GATEWAY = re.compile(r"(?:split|join|enter)(\d+)")
"""A schema ≤ 3 parallel group's gateways, by the group's position in its stage (issue 215)."""


def _position(items: list[Any], activity_id: str) -> int | None:
    """The position in a stage's `items` (a block counts as one) of the item an activity of its
    process belongs to: a step, its approval steps (`<task>__appr_…`) or a task of its
    own (`__remind`, `__ask`, `__fill`), a block's own nodes (`<key>__…`) or a v3 group's gateways.
    None: no item of the stage."""
    node = activity_id.split("#", 1)[0]  # a multi-instance body: `<id>#multiInstanceBody`
    task = node.split("__appr_", 1)[0]
    step = {task, tasks.step_id(task)}
    old = _GATEWAY.fullmatch(node)
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        if old is not None and int(old.group(1)) == i and "parallel" in item:
            return i
        if step & {s.get("id") for s in steps_in([item])}:
            return i
        keys = [k for b in blocks_in([item]) if (k := b.get("key"))]  # those inside it too
        if any(node == k or node.startswith(f"{k}__") for k in keys):
            return i
    return None


def _task_ids(workflow: Mapping[str, Any]) -> set[str]:
    return {
        t["id"]
        for f in tasks.flat_flows(workflow)
        for s in f["stages"]
        for t in tasks_in(s.get("tasks"))
    }


def skipped_steps(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    flow_key: str,
    finished: set[str],
    at: Mapping[str, set[str]],
) -> list[Skipped]:
    """Issue 333: the tasks of `flow_key` in the new release's workflow (`new`) that a case moved
    from `old` will never reach, in flow order. Operaton moves the case's current position and
    never replays what came before it, so a task the old release lacks is skipped when it is

    - in a stage the case finished (`finished`, stage keys), or in a stage new in `new` that
      runs before a stage the case is in now; or
    - in a stage it is in now (`at`: stage key → the activity ids its stage process is at),
      before its open step by position in the stage's `tasks` (a block, a parallel group
      included, is one position; a stage it is in with no step found starts at position 0).

    A task whose id the old release has is never listed: the case did it, or still reaches it."""
    had = _task_ids(old)
    flow = tasks._flow(new, flow_key)
    if flow is None:
        return []
    stages = flow["stages"]
    was = tasks._flow(old, flow_key)
    old_stages = {s["key"] for s in was["stages"]} if was else set()
    out: list[Skipped] = []
    for stage in stages:
        key, items = stage["key"], stage.get("tasks") or []
        if key in at:
            found = [p for a in at[key] if (p := _position(items, a)) is not None]
            before = items[: min(found, default=0)]
        elif key in finished or (key not in old_stages and cases._after(stages, key) & set(at)):
            before = items
        else:
            continue
        out += [
            Skipped(key, stage.get("name", key), t["id"], t.get("name", t["id"]))
            for t in tasks_in(before)
            if t["id"] not in had
        ]
    return list(dict.fromkeys(out))


def new_tasks(old: Mapping[str, Any], new: Mapping[str, Any], flow_key: str) -> dict[str, str]:
    """Stage key → its via (the sub-flow use holding it, or "") for each stage of `flow_key` in
    `new` holding a task `old` doesn't have: the stages whose finishing matters to
    `skipped_steps`. Empty: the case skips nothing, and nothing needs reading."""
    had = _task_ids(old)
    flow = tasks._flow(new, flow_key)
    return {
        s["key"]: s.get("via") or ""
        for s in (flow or {}).get("stages", [])
        if any(t["id"] not in had for t in tasks_in(s.get("tasks")))
    }


@dataclass
class _Case:
    id: UUID
    code: str
    flow: str
    release_version: int
    started_version: int
    process_instance_id: str


async def _cases(conn: AsyncConnection, below: int, codes: Iterable[str] | None) -> list[_Case]:
    sql = (
        "select id, code, flow_key as flow, release_version, started_version,"
        " process_instance_id from app.cases where release_version < :v and deleting_at is null"
    )
    params: dict[str, Any] = {"v": below}
    if codes is not None:
        sql += " and code = any(:codes)"
        params["codes"] = sorted(set(codes))
    rows = await conn.execute(text(sql + " order by created_at, code"), params)
    return [_Case(**r) for r in rows.mappings()]


async def _release(conn: AsyncConnection, version: int) -> ReleaseRow:
    cols = releases._COLUMNS
    row = (
        (
            await conn.execute(
                text(f"select {cols} from app.releases where version = :v"), {"v": version}
            )
        )
        .mappings()
        .one()
    )
    return ReleaseRow(**dict(row))


def _required(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    started: int,
    has: set[str],
    later: Iterable[str] = (),
) -> list[tuple[str, bool]]:
    """The fields the new release requires of this case that the old didn't, and it has no value
    for, by label: it is asked for them on the next form that places them, or, for those in
    `later` (True: no step ahead places them), as missing details once it moved (#424)."""
    later = set(later)
    out = []
    for key, f in new.items():
        if not f.get("required") or f.get("hidden") or key in has:
            continue
        if f.get("required_from_version", 0) > started:  # binds only newer cases
            continue
        if (old.get(key) or {}).get("required"):
            continue
        out.append((f.get("label", key), key in later))
    return out


def _required_note(label: str, asked: bool) -> str:
    how = "asked as missing details after the move" if asked else "it is asked on its next form"
    return f"{label} is now required: {how}"


def _required_notes(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    started: int,
    has: set[str],
    later: Iterable[str] = (),
) -> list[str]:
    return [_required_note(*x) for x in _required(old, new, started, has, later)]


def _rule_approvers(workflow: Mapping[str, Any], flow: Any) -> dict[str, tuple[str, str]]:
    """#228: each variable a rule approver of `flow` reads, with its table's name and what the
    approval falls back to when the variable is unset: its default row's group, or who it asks."""
    out: dict[str, tuple[str, str]] = {}
    tables = workflow.get("rules") or {}
    stack = [flow]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack += node
        elif isinstance(node, dict):
            stack += node.values()
            table = tables.get(node.get("rule"))
            if table and "output" in node and "is" not in node:
                rows = table.get("rows", [])
                row = next(
                    (r for r in rows if all(c.get("op", "any") == "any" for c in r["when"])), {}
                )
                group = (row.get("then") or {}).get(node["output"], "")
                back = f"{group}, the default row"
                if not row and (ask := table.get("ask")):  # issue 498
                    asked = level_groups(
                        tasks._org_levels(workflow),
                        ask["department"],
                        ask["level"],
                        ask.get("or_above", False),
                    )
                    back = f"{' or '.join(asked)}, who it asks"
                out[rule_var(node["rule"], node["output"])] = (table.get("name", ""), back)
    return out


def cleanup_changes(
    old_flow: Mapping[str, Any], new_flow: Mapping[str, Any] | None
) -> dict[str, tuple[str, bool]]:
    """Issue 247: each stage whose cleanup a move changes, with its name and True when the new
    release drops the cleanup, False when it adds one. Operaton moves a finished stage's cleanup
    when the stage maps (its key is in the new release, with cleanup), and drops it otherwise;
    cleanup new in the target doesn't apply to stages finished before the move, unless it names the
    steps it undoes (`keep_undoable`)."""
    old = {s["key"]: s for s in old_flow.get("stages", []) if "use" not in s}
    new = {s["key"]: s for s in (new_flow or {}).get("stages", []) if "use" not in s}
    out: dict[str, tuple[str, bool]] = {}
    for k in dict.fromkeys([*old, *new]):
        had, has = bool(old.get(k, {}).get("cleanup")), bool(new.get(k, {}).get("cleanup"))
        if had != has and not cleanup_marks(new.get(k) or {"key": k}):
            out[k] = ((old.get(k) or new[k]).get("name", k), had)
    return out


async def _skipped(
    operaton: OperatonClient,
    plans: Plans,
    old: ReleaseRow,
    new: ReleaseRow,
    case: _Case,
    children: list[Json],
    subflows: set[str],
    at: Mapping[str, set[str]],
) -> list[Skipped]:
    """`skipped_steps` for the case. A stage it isn't in counts as finished when its `m_<stage>`
    mark says `done`: set on the main process by the stage's call activity, or, for a stage of a
    sub-flow that still runs, on the sub-flow's process (it hands its variables up once it ends).
    Read only for the stages holding a task the old release lacks."""
    wanted = new_tasks(old.workflow, new.workflow, case.flow)
    if not wanted:
        return []
    subs = [c["id"] for c in children if plans.key_of.get(c.get("definitionId", "")) in subflows]
    finished: set[str] = set()
    for k, via in wanted.items():
        if k in at:
            continue
        for holder in [case.process_instance_id, *(subs if via else [])]:
            if await operaton.variable(holder, f"m_{k}") == "done":
                finished.add(k)
                break
    return skipped_steps(old.workflow, new.workflow, case.flow, finished, at)


def _again(workflow: Mapping[str, Any], flow_key: str, at: set[str]) -> set[str]:
    """The stages a case at `at` comes to again though their mark may still say `done`: the engine
    goes on to them from one it was sent back to."""
    if (flow := tasks._flow(workflow, flow_key)) is None:
        return set()
    entries = repair._entries(workflow, flow_key)  # a sub-flow's stages: by its use
    onward = repair._onward(entries, repair._early(flow), at) - at
    return {s["key"] for s in flow["stages"] if (s.get("via") or s["key"]) in onward}


def _left(
    workflow: Mapping[str, Any], flow_key: str, at: set[str], nodes: Collection[str]
) -> set[str]:
    """The stages a case neither is at nor comes to. Their mark says so, unless a repair took it out
    of a sub-flow, whose marks went with it. `nodes`: what its main process is at. None between two
    stages: it can't be told there."""
    if (flow := tasks._flow(workflow, flow_key)) is None:
        return set()
    entries = repair._entries(workflow, flow_key)
    here = at | {e["key"] for e in entries if repair._gate_nodes(e["key"]) & set(nodes)}
    if not here and hold_node(policy.END) not in nodes:
        return set()
    onward = repair._onward(entries, repair._early(flow), here)
    return {s["key"] for s in flow["stages"] if (s.get("via") or s["key"]) not in onward}


async def _mark(operaton: OperatonClient, holders: Iterable[str], stage: str) -> Any:
    """The stage's `m_<stage>` mark on the first of `holders` that has it: the main process, or a
    sub-flow's own while that runs."""
    for holder in holders:
        if (mark := await operaton.variable(holder, f"m_{stage}")) is not None:
            return mark
    return None


async def _keep_groups(
    operaton: OperatonClient,
    old: ReleaseRow,
    new: ReleaseRow,
    flow_key: str,
    instances: list[str],
    counts: Mapping[str, float | str | None],
) -> tuple[dict[str, float | str | None], dict[str, set[str]]]:
    """`counts` with the groups the case already holds for a person its rule tables read (issue
    498), and which of them each of `instances` (the main one first) keeps. A table reads what the
    person was when their field was filled; only an instance without that gets it on the move: from
    another instance of the case, or, when none has it, from their memberships now. A release that
    doesn't read the person doesn't keep the variable up to date, so nothing is kept from one."""
    counts, saved = dict(counts), {i: set[str]() for i in instances}
    # a blank field has no groups: none are kept either
    names = {v for k in person_inputs(new.workflow) if counts.get(v := person_var(k)) is not None}
    # who did a step (issue 493): once a release keeps it, null means nobody did (it was skipped, or
    # its deadline ended it), which the case's earlier submissions don't tell
    did = set(map(did_var, doers_read(new.workflow))) & counts.keys()
    names |= did
    flow = tasks._flow(old.workflow, flow_key) if names else None
    names &= tasks.flow_routing_names(old.routing_vars, flow) if flow else set()
    # a case keeps the limits it started with too (issue 494): it holds each its release had, also
    # one no rule of that release read, and nothing changes them while it runs
    names |= {limit_var(k) for k in new.workflow.get("limits") or {}} & counts.keys()
    for name in sorted(names):
        held = {i: v for i in instances if (v := await operaton.variable(i, name)) is not None}
        for i in instances if name in did else held:
            saved[i].add(name)
        if name in did and not held:
            counts[name] = None
        elif held:  # a running stage's own value, when it differs, is newer than the main one's
            main = held.get(instances[0])
            counts[name] = next((v for v in held.values() if v != main), main)
    return counts, saved


def _new_names(old: ReleaseRow, new: ReleaseRow, flow_key: str) -> set[str]:
    """What the steps of the flow send the engine on `new` and didn't on `old`: a rule of `new` may
    read it, and fails on a case that has no such variable."""
    flows = [(r, tasks._flow(r.workflow, flow_key)) for r in (new, old)]
    now, was = (tasks.flow_routing_names(r.routing_vars, f) if f else set() for r, f in flows)
    return now - was


async def _assess(
    operaton: OperatonClient,
    plans: Plans,
    old: ReleaseRow,
    new: ReleaseRow,
    case: _Case,
    instance: Json,
    has: set[str],
    gate: asyncio.Semaphore,
    counts: Mapping[str, float | str | None] | None = None,
    rec: recheck.CaseRecords | None = None,
    org: Sequence[org_moves.Plan] = (),
    release_of: Callable[[str], Awaitable[ReleaseRow]] | None = None,
    imported: Collection[str] = (),
    lacks: Collection[str] = (),
) -> Running:
    """The case as it runs now (`instance`: its main process in Operaton), and whether it can move
    from `old` to `new`. `rec`: its values and submissions, for the rules it passed (issue 366);
    `org`: the releases with org moves; `release_of`: finds a process definition's release;
    `imported`: the stages done before it was imported; `lacks`: the approval steps it waits for, as
    `new` names them."""
    flow = next((f for f in old.workflow.get("flows", []) if f.get("key") == case.flow), {})
    stage_names = {
        s["key"]: s.get("name", s["key"]) for s in tasks.flat_flow(old.workflow, flow)["stages"]
    }
    uses = {e["key"] for e in flow.get("stages", []) if "use" in e}
    out = Running(case.code, case.flow, can_ask=new.waits)
    main_key = old.process_keys.get(case.flow)
    # a sub-flow's process (S3-54) runs its stages one level further down
    subflows = (
        {
            f"{main_key.removesuffix('__' + case.flow)}__sub__{k}"
            for k in old.workflow.get("subflows", {})
        }
        if main_key
        else set()
    )
    async with gate:
        children = await operaton.find_instances({"superProcessInstance": case.process_instance_id})
        trees = await asyncio.gather(
            operaton.activity_instances(case.process_instance_id),
            *(operaton.activity_instances(c["id"]) for c in children),
        )
        inner: list[Json] = []
        for c in children:
            if plans.key_of.get(c.get("definitionId", "")) in subflows:
                inner += await operaton.find_instances({"superProcessInstance": c["id"]})
        trees = [
            *trees,
            *await asyncio.gather(*(operaton.activity_instances(c["id"]) for c in inner)),
        ]
        children = [*children, *inner]
    if main_key is None or main_key not in plans.target:
        out.block(
            "finishes",
            f"The {flow.get('name', case.flow)} flow isn't in v{new.version}",
            f"finishes on v{old.version}: its flow isn't in v{new.version}",
        )
    if instance.get("definitionId") not in plans.key_of:  # moved, and not recorded yet
        out.block(
            "later",
            f"It doesn't run on v{old.version} any more; look again once the running move finished",
            "moves once the running move is recorded",
        )
    out.instances[case.process_instance_id] = main_key or ""
    instances = [(case.process_instance_id, main_key, trees[0])]
    for child, tree in zip(children, trees[1:], strict=True):
        key = plans.key_of.get(child.get("definitionId", ""))
        if key is None:  # a stage of another release: a move that half failed (see refresh)
            out.block(
                "fix",
                "A stage of it runs on another release; move it from Operaton",
                "a stage of it runs on another release: the Z-Matrix team fixes it",
            )
            continue
        out.instances[child["id"]] = key
        instances.append((child["id"], key, tree))
    at: dict[str, set[str]] = {}  # issue 333: stage key → where in it the case is
    now = next((f for f in new.workflow.get("flows", []) if f.get("key") == case.flow), None)
    wanted = policy.points(new.workflow, now) if now else {}  # where the new release waits
    for instance_id, key, tree in instances:
        plan = await plans.of(key) if key else None
        callers = key == main_key or key in subflows
        if key and not callers:
            at.setdefault(key.rsplit("__", 1)[-1], set())
        for a in activities(tree):
            if callers and str(a.get("activityId")).startswith("call_"):
                at.setdefault(str(a["activityId"]).removeprefix("call_"), set())
            elif key and not callers:
                at[key.rsplit("__", 1)[-1]].add(str(a.get("activityId")))
            name = a.get("activityName") or a.get("activityId")
            kind = a.get("activityType")
            if kind == "callActivity" and str(a["activityId"]).removeprefix("call_") in uses:
                continue  # the use holds no stage of its own: its sub-flow's stages are listed
            if kind == "callActivity":
                out.stages.append(stage_names.get(str(a["activityId"]).removeprefix("call_"), name))
            elif kind == "userTask":
                out.open_steps.append(name)
            if plan is None:
                if key and key != main_key:
                    stage = key.rsplit("__", 1)[-1]
                    name = stage_names.get(stage, stage)
                    out.block(
                        "later",
                        f"Stage {name} isn't in v{new.version}",
                        f"moves once it is past {name}",
                    )
                continue
            if a.get("activityId") not in plan.mapped:
                # a release from before there were waits has none to compare with
                held = re.match("hold(?:rule)?_(.+)", str(a.get("activityId")))
                point = held[1] if held and new.waits else ""
                ends = point == policy.END  # all its stages are done: it finishes instead of moving
                if not {*lacks}.isdisjoint(wanted.get(point, ())):  # asked for there still
                    out.block(
                        "later",
                        "It waits for an approval",
                        "moves once the approval it waits for is given or waived",
                    )
                elif ends or f"call_{point}" in plan.mapped:
                    out.held_at.append((instance_id, point, plan.source_id))
                    out.block(
                        "later",
                        f"It waits for an approval v{new.version} doesn't ask for there",
                        f"{'finishes' if ends else 'moves'} once it is let on: it waits for an"
                        f" approval v{new.version} doesn't ask for there",
                    )
                elif kind == "parallelGateway":  # its id means nothing to the owner
                    out.block(
                        "later",
                        "A step is waiting for its other lane; move it once that lane finishes",
                        "moves once its other lane finishes",
                    )
                else:
                    out.block(
                        "later", f"{name} isn't in v{new.version}", f"moves once it is past {name}"
                    )
            for why in plan.failures.get(a.get("activityId"), []):
                out.block("later", f"{name}: {why}", f"moves once it is past {name}")
    async with gate:
        counts, out.saved = await _keep_groups(
            operaton, old, new, case.flow, [i for i, _, _ in instances], counts or {}
        )
    out.skipped = await _skipped(operaton, plans, old, new, case, children, subflows, at)
    rec = rec or recheck.CaseRecords()
    at_new = missing_details.places(
        new.workflow, new.forms, case.flow, case.started_version, rec.values
    )
    moved = org_moves.since(org, old.version)
    changed = recheck.changed_rules(old.workflow, new.workflow, case.flow, moved)
    if changed or out.skipped:  # issue 366: what the changed rules it passed would decide now
        main = case.process_instance_id
        holders = [main, *(i for i, key in out.instances.items() if key in subflows)]
        read = recheck.reads_initiator(new.workflow, case.flow, changed, out.skipped)
        beside = {str(a.get("activityId")) for a in activities(trees[0])}
        async with gate:  # its Operaton reads count against _PARALLEL like the ones above
            facts = recheck.Facts(
                values={
                    **rec.values,
                    **counts,
                    "initiator_groups": (
                        await operaton.variable(main, "initiator_groups") if read else None
                    ),
                },
                types=tasks.field_types(new.workflow, new.workflow.get("fields", {})),
                levels=tasks._org_levels(new.workflow),
                zone=timezone_of(new.workflow),
                done=dict(rec.done),
                sent=dict(rec.sent),
                at=at,
                marks={k: await _mark(operaton, holders, k) for k in {r.stage for r in changed}},
                beside=beside,
                again=_again(new.workflow, case.flow, set(at)),
                left=_left(new.workflow, case.flow, set(at), beside),
                due=set(at_new),
                on=old.version,
                moves=org,
                imported=set(imported),
            )
            fired_on = release_of if case.started_version != old.version else None
            await recheck.deadlines(
                operaton, old, plans.key_of, fired_on, case.flow, case.code, changed, facts
            )
            facts.tables = await recheck.tables(
                operaton, new, case.flow, case.code, changed, facts.values
            )
        out.rechecks = [x for r in changed if (x := recheck.recheck(r, facts))]
        out.reopen_why = reopen_target(new.workflow, case.flow, out.rechecks)[1]
        out.keep_only = out.reopen_why is not None
        out.skipped = [
            replace(x, would_run=recheck.would_run(new.workflow, case.flow, x.stage, x.task, facts))
            for x in out.skipped
        ]
    # #424: the fields no step ahead of it places are asked as missing details after the move
    behind = {s.task for s in out.skipped} | set(rec.done)
    async with gate:
        finished = {
            st
            for st in sorted(missing_details.to_read(at_new, behind))
            if await operaton.variable(case.process_instance_id, f"m_{st}") == "done"
        }
    later = [f for fs in missing_details.wanted(at_new, behind, finished).values() for f in fs]
    required = _required(
        old.workflow.get("fields", {}),
        new.workflow.get("fields", {}),
        case.started_version,
        has,
        later,
    )
    out.notes = [_required_note(label, asked) for label, asked in required]
    out.asks = [label for label, asked in required if asked]
    if main_key:  # #410: the stages that now wait for a step, and that the move opens
        async with gate:
            opening = await gates(
                operaton, old, new, case.flow, case.code, case.process_instance_id, trees[0]
            )
        out.notes += gate_notes(new.workflow, case.flow, opening)
    out.counts = dict(counts)
    fields = new.workflow.get("fields", {})
    each = tasks.for_each_names(new.workflow) - tasks.for_each_names(old.workflow)
    for name in sorted(each & set(out.counts)):
        key = name.removesuffix("_count")
        label = fields.get(key, {}).get("label", key)
        out.notes.append(f"A new for-each runs once per item of {label}: {out.counts[name]} now")
    # a relative approver (#217) of the new release: its group, from the initiator's levels then
    new_flow = tasks._flow(new.workflow, case.flow)
    if new_flow is not None and policy.relative_ups(new.workflow, new_flow):
        have = await operaton.variable(case.process_instance_id, "initiator_groups")
        try:
            out.ups = tasks.initiator_up(
                new.workflow, new_flow, [g for g in str(have or "").split(",") if g]
            )
        except UnprocessableContent as e:
            out.block("fix", e.detail or str(e))
    if names := _new_names(old, new, case.flow) - out.counts.keys():
        encode = tasks.encodes_lists(new.workflow)
        sent = tasks.routing_values(names, rec.values, encode=encode)
        # without a value, null as from the start, unless the engine has one (a rule table's answer)
        if empty := names - sent.keys():
            async with gate:
                for i in out.instances:
                    out.saved.setdefault(i, set()).update(empty & (await operaton.values(i)).keys())
        out.counts |= dict.fromkeys(empty) | sent
    # a rule approver (#228) whose table no step of this case looked up yet: had it passed that
    # step, its approvals go to the table's default row. A rule step sets its variable in its
    # stage's own process, which hands it to the case's only when the stage ends
    if any(s.get("cleanup") for s in flow.get("stages", [])):  # issue 247
        status = str(await operaton.variable(case.process_instance_id, "case_status") or "")
        # its compensation is under way: nothing to map it to (`closed`: a person closed it, #526)
        if status.startswith(("clos", "rejecting")):
            out.block(
                "finishes",
                "It is closing; it ends once its cleanup is done",
                f"finishes on v{old.version}: it is closing",
            )
    for k, (name, lost) in cleanup_changes(flow, new_flow).items():
        if await operaton.variable(case.process_instance_id, f"m_{k}") != "done":
            continue  # not finished: the new release's cleanup applies once it is
        if lost:
            out.notes.append(f"{name} is done: its cleanup won't run if the case closes")
        else:
            out.notes.append(f"{name} was done before the move: its new cleanup won't run for it")
    was = _undoable(old.workflow, case.flow)
    for s in (new_flow or {}).get("stages", []):
        # issue 525: registered at the case's start, and in the new release it runs whole
        if s["key"] not in was or not s.get("cleanup") or cleanup_marks(s):
            continue
        if await operaton.variable(case.process_instance_id, f"m_{s['key']}") != "done":
            out.notes.append(
                f"{s['name']} isn't done: its cleanup will run if the case closes before it is,"
                " and twice after"
            )
    holders = [case.process_instance_id, *(c["id"] for c in children)]
    for name, (table, group) in _rule_approvers(new.workflow, new_flow).items():
        if all([await operaton.variable(i, name) is None for i in holders]):
            out.notes.append(
                f"No step looked up {table} for it: approvals it picks go to {group}, "
                "unless a step ahead looks it up"
            )
    return out


@dataclass
class FromRelease:
    version: int
    cases: list[Running]


@dataclass
class Impact:
    to_version: int | None
    """The active release; None before the first publish."""
    releases: list[FromRelease]
    """Each older release with running cases, oldest first."""


async def _valued(conn: AsyncConnection, case_ids: list[UUID]) -> dict[UUID, set[str]]:
    rows = await conn.execute(
        text(
            "select distinct case_id, field from app.case_values"
            " where case_id = any(:ids) and value <> 'null'::jsonb"
        ),
        {"ids": case_ids},
    )
    out: dict[UUID, set[str]] = {}
    for r in rows:
        out.setdefault(r.case_id, set()).add(r.field)
    return out


FINISHING = ("Someone is finishing a step in it", "moves in a few minutes")


async def impact(
    ctx: ClientContext, *, from_version: int | None = None, codes: Iterable[str] | None = None
) -> Impact:
    """The running cases of older releases (or of `from_version`, or just `codes`) and what
    moving each to the active release would do."""
    async with ctx.db.connect() as conn:
        new = await releases.active_release(conn)
        if new is None:
            return Impact(None, [])
        found = await _cases(conn, new.version, codes)
    if from_version is not None:
        found = [c for c in found if c.release_version == from_version]
    # app.cases doesn't know which cases ended: one Operaton call keeps the running ones
    # ponytail: every older case's id in one body; add an ended mark to app.cases if that grows
    # past what one query takes
    running = await ctx.operaton.process_instances([c.process_instance_id for c in found])
    instances = {i["id"]: i for i in running}
    found = [c for c in found if c.process_instance_id in instances]
    async with ctx.db.connect() as conn:
        olds = {v: await _release(conn, v) for v in sorted({c.release_version for c in found})}
        valued = await _valued(conn, [c.id for c in found])
        counts = await tasks.case_counts(conn, [c.id for c in found], new.workflow)
        recs = await recheck.records(conn, [c.id for c in found])
        pending = await _pending_reopens(conn, [c.code for c in found])
        finishing = await _unsaved(conn, [c.id for c in found])
        ending = {c.code for c in found if c.id in finishing}
        org = await org_moves._move_releases(conn, new.version)
        rows = await conn.execute(
            text(
                "select case_id, array_agg(stage) from app.case_stage_imports"
                " where case_id = any(:ids) group by case_id"
            ),
            {"ids": [c.id for c in found]},
        )
        imported = {case_id: stages for case_id, stages in rows}
        lacks = await missing_approvals.live_steps(
            conn, [c.id for c in found], org, missing_approvals.HOLDS
        )
    gate = asyncio.Semaphore(_PARALLEL)
    out = []
    for version, old in olds.items():
        plans = await Plans.between(ctx.operaton, old, new)

        async def one(c: _Case, old: ReleaseRow = old, plans: Plans = plans) -> Running:
            try:
                return await _assess(
                    ctx.operaton,
                    plans,
                    old,
                    new,
                    c,
                    instances[c.process_instance_id],
                    valued.get(c.id, set()),
                    gate,
                    counts.get(c.id),
                    recs.get(c.id),
                    org,
                    partial(releases.release_for_task, ctx),
                    imported.get(c.id, ()),
                    lacks.get(c.id, ()),
                )
            except NotFound:  # a stage of it ended between two reads: the others still move
                r = Running(c.code, c.flow, can_ask=new.waits)
                r.block("later", *FINISHING)
                return r

        mine = [c for c in found if c.release_version == version]
        assessed = await asyncio.gather(*map(one, mine))
        for r in assessed:
            if r.code in ending:
                r.block("later", *FINISHING)
            if r.code in pending:  # a later move first, and the old reopen would restart its work
                r.block(
                    "later",
                    "Its stage reopens from the last move first: move it once it has",
                    "moves once its stage reopened from the last move",
                )
        out.append(FromRelease(version, list(assessed)))
    return Impact(new.version, out)


async def _pending_reopens(conn: AsyncConnection, codes: list[str]) -> set[str]:
    """The cases whose "Reopen the stage" from a move hasn't run yet (#367, `finish_reopens`)."""
    rows = await conn.execute(
        text(  # `->` on a move without rechecks (null, or json null) is null: no error
            "select c from unnest(cast(:c as text[])) c where exists (select from"
            " app.case_migrations m where m.rechecks -> c ->> 'choice' = 'reopen'"
            " and m.rechecks -> c ->> 'outcome' is null)"
        ),
        {"c": codes},
    )
    return set(rows.scalars().all())


# --- move -------------------------------------------------------------------------------------


Status = Literal["running", "done", "failed"]


@dataclass
class Batch:
    id: str
    process: str
    """The process key it migrates."""
    total: int = 0
    completed: int = 0
    failed: int = 0
    finished: bool = False


@dataclass
class Move:
    id: UUID
    from_version: int
    to_version: int
    cases: int
    status: Status
    batches: list[Batch]
    moved: int | None
    """Cases on `to_version` once it finished."""
    started_at: datetime
    finished_at: datetime | None
    started_by: UUID | None = None
    """The owner who confirmed it; None: the worker, for a release published with
    `move_running` (issue 333)."""
    skipped: dict[str, list[Skipped]] = field(default_factory=dict)
    """Case code → the steps of `to_version` it never reaches (issue 333), as the move started."""
    rechecks: dict[str, dict[str, Any]] = field(default_factory=dict)
    change_id: UUID | None = None
    """Issue 434: the release change it carries out."""
    change_by: str | None = None
    """Who opened that change: `owner`, `admin` or `publish`."""
    """Case code → its changed decisions as the owner settled them (#367, `settled`)."""


_MOVE_COLUMNS = (
    "id, from_version, to_version, case_ids, batches, status, moved, started_at, finished_at,"
    " started_by, skipped, rechecks, change_id, (select coalesce(rc.started_as, 'publish') from"
    " app.release_changes rc where rc.id = change_id) as change_by"
)
Choice = Literal["ask", "keep", "reopen"]


def _move(row: Mapping[str, Any]) -> Move:
    return Move(
        id=row["id"],
        from_version=row["from_version"],
        to_version=row["to_version"],
        cases=len(row["case_ids"]),
        status=row["status"],
        batches=[Batch(**b) for b in row["batches"]],
        moved=row["moved"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        started_by=row.get("started_by"),
        skipped={
            code: [Skipped(**s) for s in steps]
            for code, steps in (row.get("skipped") or {}).items()
        },
        rechecks=row.get("rechecks") or {},
        change_id=row.get("change_id"),
        change_by=row.get("change_by"),
    )


def reopen_target(
    workflow: Mapping[str, Any], flow_key: str, rechecks: list[recheck.Recheck]
) -> tuple[Mapping[str, Any], str | None]:
    """The stage "Reopen the stage" reopens (#367): of the stages with changed decisions, the one
    no other of them runs before (`after`), so reopening it reaches the rest; and why it can't be
    reopened, when only Keep is offered: changed decisions in stages that run side by side (one
    reopen reaches only one of them), or its own `run_if` now skipping it (a repair starts the
    stage itself, past that rule)."""
    stages = (tasks._flow(workflow, flow_key) or {"stages": []})["stages"]  # flat: keeps `via`
    ruled = {x.stage for x in rechecks}
    later = {k for o in ruled for k in cases._after(stages, o)}
    roots = [s for s in stages if s["key"] in ruled - later]
    first = roots[0] if roots else {}
    if len(roots) > 1:
        names = " and ".join(s.get("via_name") or s.get("name") or s["key"] for s in roots)
        return first, f"{names} run side by side, and one reopen reaches only one of them"
    if any(
        x.kind == "run_if" and x.stage == first.get("key") and x.now == "Skipped" for x in rechecks
    ):
        return first, "its stage's rule now skips it"
    return first, None


def settled(
    workflow: Mapping[str, Any],
    running: Iterable[Running],
    settle: Mapping[str, Choice],
    asks: Mapping[str, Collection[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """`app.case_migrations.rechecks` (#367): per case with changed decisions, the owner's choice
    and the stage "Reopen the stage" reopens: the earliest stage a changed rule is in (in a
    sub-flow: its use, as a repair reaches it). `asks`: per case to `ask`, the approval steps it is
    asked for (issue 844); left out, every one it missed."""
    out: dict[str, dict[str, Any]] = {}
    for r in running:
        if not r.rechecks:
            continue
        first, why = reopen_target(workflow, r.flow, r.rechecks)
        if settle[r.code] == "reopen" and why:
            raise UnprocessableContent(f"{r.code}: {why}, so it can't be reopened: keep it")
        missed = [x.rule for x in r.rechecks if x.missing]
        if settle[r.code] == "ask" and not (missed and r.can_ask):
            raise UnprocessableContent(f"{r.code}: there is no approval to ask for: keep it")
        out[r.code] = {
            "choice": settle[r.code],
            "stage": first.get("via") or first.get("key") or r.rechecks[0].stage,
            "stage_name": first.get("via_name") or first.get("name") or r.rechecks[0].stage,
            "rechecks": [x.__dict__ for x in r.rechecks],
            "outcome": None,
        }
        if settle[r.code] == "ask":
            out[r.code]["asks"] = sorted((asks or {}).get(r.code) or missed)
    return out


async def reopen_stage(ctx: ClientContext, by: UUID, code: str, stage: str, reason: str) -> str:
    """#367 "Reopen the stage" once the case moved: a repair `move` back to the stage (the stage
    it is in starts again at its first step), or `reopen` at it once the case closed. What
    happened, for the owner; never raises, so one case's failure doesn't stop the others."""
    try:
        async with ctx.db.connect() as conn:
            case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            return "Not reopened: no such case"
        action = "move" if await cases.status_of(ctx, case) == "open" else "reopen"
        body = repair.RepairIn(action=action, stage=stage, reason=reason)
        await repair.repair(ctx, by, "owner", code, body, restart_running=True)
        return "Reopened"
    except ApiError as e:
        return f"Not reopened: {e.detail or e}"
    except Exception as e:  # a transport error: say so, the next cases still run
        log.warning("reopen failed", extra={"code": code, "error": quiet.named(e)})
        return "Not reopened: the process engine didn't answer; reopen it by hand"


def skipped_of(running: Iterable[Running]) -> dict[str, list[dict[str, Any]]]:
    """`app.case_migrations.skipped` (issue 333): case code → its skipped steps, for the cases
    that skip any."""
    return {r.code: [s.__dict__ for s in r.skipped] for r in running if r.skipped}


async def chosen_release(conn: AsyncConnection, slug: str, change_id: UUID | None) -> int | None:
    """Keeps publish out until `conn`'s transaction ends, then says which release the release change
    moves cases to; None once it isn't open, or that release isn't the active one."""
    from zm_api import checks  # it reads modules that read this one

    await checks.hold(conn, slug)
    found = await conn.execute(
        text(
            "select r.version from app.releases r join app.release_changes c"
            " on c.to_version = r.version where r.active and c.id = :id and c.status = 'open'"
        ),
        {"id": change_id},
    )
    return found.scalar_one_or_none()


async def start(
    ctx: ClientContext,
    from_version: int,
    codes: list[str],
    by: UUID | None,
    *,
    to_version: int | None = None,
    choices: Mapping[str, Choice] | None = None,
    asks: Mapping[str, Collection[str]] | None = None,
    change_id: UUID | None = None,
) -> Move:
    """Move `codes` (cases of `from_version`) to the active release: each must still move
    cleanly (409 otherwise, naming why), and no other move may be running (409). `by` is the
    owner who confirmed it or whose release change it carries out, or None. The worker's move for
    a release change (issue 434, `release_change.carry_out`) names it (`change_id`) and the
    release it moves to (`to_version`): 409 unless that release is still the active one and the
    change still open. A case with changed decisions (issue 366) moves only once `choices` holds
    the choice for it (#367): keep what was decided, ask for the approvals it missed (`asks`, issue
    844), or reopen the stage once the move finished (`refresh`)."""
    codes = sorted(set(codes))
    choices = choices or {}
    if not codes:
        raise Conflict("Pick at least one case to move")
    slug = ctx.client.slug
    async with ctx.db.begin() as lock:
        # one move at a time; a publish meanwhile changes the active release, which this checks
        await lock.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"zm_migrate:{slug}"}
        )
        if to_version is not None or change_id is not None:
            # taken after the move lock, which publish never takes: no publish changes the active
            # release or supersedes the change until this move is recorded
            chosen = await chosen_release(lock, slug, change_id)
            if chosen is None or chosen != to_version:
                raise Conflict(f"The release change to v{to_version} is no longer open")
        if await settle(ctx):
            raise Conflict("A move is still running; wait for it to finish")
        found = await impact(ctx, from_version=from_version, codes=codes)
        if found.to_version is None or found.to_version == from_version:
            raise Conflict(f"v{from_version} is the active release: nothing to move")
        if to_version is not None and found.to_version != to_version:
            raise Conflict(f"v{to_version} is no longer the active release")
        running = {r.code: r for group in found.releases for r in group.cases}
        missing = [c for c in codes if c not in running]
        if missing:
            raise Conflict(
                f"Not running on v{from_version} any more: {', '.join(missing)}; look again"
            )
        stuck = [f"{r.code}: {'; '.join(r.problems)}" for r in running.values() if not r.moves]
        if stuck:
            raise Conflict("These cases can't move: " + " | ".join(stuck))
        unsettled = [c for c, r in running.items() if r.rechecks and c not in choices]
        if unsettled:
            raise Conflict("Settle the changed decisions first: " + ", ".join(unsettled))
        async with ctx.db.connect() as conn:
            old = await _release(conn, from_version)
            new = await _release(conn, found.to_version)
        # refuses a choice it can't carry out (422) before the engine changes anything
        rechecks = settled(new.workflow, running.values(), choices, asks)
        plans = await Plans.between(ctx.operaton, old, new)
        main_keys = {old.process_keys[r.flow] for r in running.values()}
        by_key: dict[str, list[str]] = {}
        for r in running.values():
            for instance, key in r.instances.items():
                by_key.setdefault(key, []).append(instance)
        begun = (await lock.execute(text("select now()"))).scalar_one()  # before any was looked at
        ids_of = {c: k.id for c, k in (await tasks._cases_by_code(lock, running)).items()}

        async def give(r: Running) -> None:
            """What the rules the move brings read: the steps it reaches resolve them."""
            if await _unsaved(lock, [ids_of[r.code]]):
                raise reassign.Busy  # the engine has newer values than are saved
            fresh = _new_names(old, new, r.flow)
            late = await _since(lock, new, ids_of[r.code], fresh | r.counts.keys(), begun)
            for instance in r.instances:
                # kept as it was, but for an answer that came since
                kept = r.saved.get(instance, set()) - (fresh & late.keys())
                sets = r.ups | {k: v for k, v in (r.counts | late).items() if k not in kept}
                if sets:
                    await one_value.seed(ctx.operaton, instance, sets)

        at = ""
        try:
            for r in running.values():
                if r.ups or r.counts:
                    at = f" in {r.code}"
                    # in the case's turn: the engine refuses a step that ends as its stage is
                    # written to
                    async with reassign.moving(ctx, ids_of[r.code]):
                        await give(r)
            # from here until the move is recorded nobody changes them: a step sent in between
            # wouldn't know that the engine has its case on `new` (`on_the_way`)
            at = ""
            await reassign.hold(lock, list(ids_of.values()))
            if await _unsaved(lock, list(ids_of.values())):
                raise reassign.Busy
            came = await _came(lock, list(ids_of.values()), begun)
            for r in running.values():
                if ids_of[r.code] in came:
                    at = f" in {r.code}"
                    await give(r)
        except (NotFound, reassign.Busy, OperatonError) as e:
            if isinstance(e, OperatonError) and not e.locked:
                raise
            # a stage of it ended, or is about to; nothing has moved yet
            raise Conflict(f"Someone is finishing a step{at}: look again") from e
        batches = []
        error: Exception | None = None
        try:
            # the stages first: a stage moved before its case finishes into the case either way
            for key in sorted(by_key, key=lambda k: (k in main_keys, k)):
                plan = await plans.of(key)
                if plan is None:  # each process of a case that moves cleanly has one
                    raise Conflict(f"v{found.to_version} has no {key} any more; look again")
                batch = await ctx.operaton.migrate_async(plan.body, sorted(by_key[key]))
                batches.append(Batch(batch["id"], key, total=batch.get("totalJobs") or 0))
        except Exception as e:  # noqa: BLE001 - re-raised below, once what started is recorded
            if not batches:
                raise
            error = e
        ids = (
            (
                await lock.execute(
                    text("select id from app.cases where code = any(:c)"), {"c": codes}
                )
            )
            .scalars()
            .all()
        )
        try:
            row = (
                (
                    await lock.execute(
                        text(
                            "insert into app.case_migrations (from_version, to_version, case_ids,"
                            " batches, started_by, skipped, rechecks, change_id) values (:f, :t,"
                            " :ids, cast(:b as jsonb), :by, cast(:s as jsonb), cast(:r as jsonb),"
                            " :ch)"
                            f" returning {_MOVE_COLUMNS}"
                        ),
                        {
                            "f": from_version,
                            "t": found.to_version,
                            "ids": list(ids),
                            "b": json.dumps([b.__dict__ for b in batches]),
                            "by": by,
                            "s": json.dumps(skipped_of(running.values())),
                            "r": json.dumps(rechecks),
                            "ch": change_id,
                        },
                    )
                )
                .mappings()
                .one()
            )
        except IntegrityError as e:  # the lock makes this unreachable short of a manual insert
            raise Conflict("A move is still running; wait for it to finish") from e
    if error is not None:  # the batches that did start are recorded: reading the move tracks them
        raise error
    return _move(row)


async def settle(ctx: ClientContext) -> bool:
    """Records the running move once Operaton finished it, as reading the moves does; True while
    it still runs. The worker calls it each pass, so the moved cases' `release_version` follows
    with the console closed, and so do their steps' groups (#422: `refresh` runs
    `org_moves.follow` for the moved cases)."""
    async with ctx.db.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        f"select {_MOVE_COLUMNS} from app.case_migrations where status = 'running'"
                    )
                )
            )
            .mappings()
            .one_or_none()  # one at most: case_migrations_one_running
        )
    return row is not None and (await refresh(ctx, _move(row))).status == "running"


async def _poll(operaton: OperatonClient, batch: Batch) -> Batch:
    if batch.finished:
        return batch
    stats = await operaton.batch_statistics(batch.id)
    if stats is None:  # Operaton removes a batch once every job ran
        try:
            done = await operaton.historic_batch(batch.id)
        except NotFound:
            done = {"endTime": "gone"}
        if done.get("endTime"):
            return Batch(batch.id, batch.process, batch.total, batch.total, 0, True)
        return batch
    completed, failed = stats.get("completedJobs") or 0, stats.get("failedJobs") or 0
    remaining = stats.get("remainingJobs") or 0
    # a job out of retries stays until someone fixes it: nothing more will happen on its own
    stalled = remaining > 0 and remaining == failed
    return Batch(batch.id, batch.process, batch.total, completed, failed, stalled)


async def _since(
    conn: AsyncConnection, new: ReleaseRow, case_id: UUID, names: Collection[str], begun: datetime
) -> dict[str, Any]:
    """Those of the engine's `names` that an answer saved since `begun` gives, as `new` sends them.
    Never a limit: a case keeps the one it started with (`_keep_groups`). Nor what a step gives
    anew that the engine may have taken, until that is settled. Within the case's lock."""
    if not names:
        return {}
    rows = await conn.execute(
        text(
            "select distinct on (field) field, value from app.case_values"
            " where case_id = :c and at >= :at and field not in (select jsonb_object_keys(values)"
            " from app.submissions where case_id = :c and status in ('pending', 'completed'))"
            " order by field, at desc, id desc"
        ),
        {"c": case_id, "at": begun},
    )
    late = await tasks.with_groups(conn, new.workflow, {r.field: r.value for r in rows})
    sent = tasks.routing_values(
        names,
        late,
        encode=tasks.encodes_lists(new.workflow),
        counts=tasks.count_names(new.workflow),
    )
    if steps := [s for s in doers_read(new.workflow) if did_var(s) in names]:  # who did it last
        done = await conn.execute(
            text(
                "select distinct on (task_def_key) task_def_key, submitted_by from app.submissions"
                " where case_id = :c and task_def_key = any(:t) and status = 'committed'"
                " and updated_at >= :at and task_def_key not in (select task_def_key"
                " from app.submissions where case_id = :c and status in ('pending', 'completed'))"
                " order by task_def_key, created_at desc, id desc"
            ),
            {"c": case_id, "t": steps, "at": begun},
        )
        for r in done.all():
            sent |= await tasks.with_groups(
                conn, new.workflow, {}, (r.task_def_key, r.submitted_by)
            )
    return sent


async def _unsaved(conn: AsyncConnection, case_ids: list[UUID]) -> set[UUID]:
    """The cases with a step the engine may have taken, its values not saved yet: none that is
    moved, as nobody could say which of its values count. The reconciler settles it."""
    rows = await conn.execute(
        text(
            "select distinct case_id from app.submissions"
            " where case_id = any(:c) and status in ('pending', 'completed')"
        ),
        {"c": case_ids},
    )
    return set(rows.scalars())


async def _came(conn: AsyncConnection, case_ids: list[UUID], since: datetime) -> set[UUID]:
    """The cases something was saved for since."""
    rows = await conn.execute(
        text(
            "select case_id from app.case_values where case_id = any(:c) and at >= :at"
            " union select case_id from app.submissions where case_id = any(:c)"
            " and status = 'committed' and updated_at >= :at"
        ),
        {"c": case_ids, "at": since},
    )
    return set(rows.scalars())


@dataclass(frozen=True)
class _Ahead:
    """The release a case is on, or on its way to, while something still goes by an earlier one."""

    new: ReleaseRow
    names: set[str]
    """What only `new` sends the engine."""
    begun: datetime | None
    """When the move to it began."""


async def _ahead(conn: AsyncConnection, case_id: UUID, version: int) -> _Ahead | None:
    """None for a case that isn't moving, and is on `version`."""
    row = (
        await conn.execute(
            text(
                "select c.flow_key, c.release_version, m.started_at, case when m.status = 'running'"
                " then m.to_version else c.release_version end as now_on from app.cases c"
                " left join lateral (select started_at, status, to_version from app.case_migrations"
                " where c.id = any(case_ids) and (status = 'running' or c.release_version <> :v)"
                " order by started_at desc limit 1) m on true where c.id = :c"
            ),
            {"c": case_id, "v": version},
        )
    ).one_or_none()
    if row is None or not (before := {row.release_version, version} - {row.now_on}):
        return None
    new = await _release(conn, row.now_on)
    olds = [await _release(conn, v) for v in sorted(before)]
    names = set[str]().union(*(_new_names(old, new, row.flow_key) for old in olds))
    return _Ahead(new, names, row.started_at)


async def on_the_way(
    ctx: ClientContext,
    case_id: UUID,
    version: int,
    values: Mapping[str, Any],
    did: tuple[str, UUID] | None = None,
) -> dict[str, Any]:
    """What a step of the case sent by release `version` must give the engine besides: a move may
    have the case on a later release there already, whose rules read more (`_new_names`) and are
    worked out as the step ends. That is every answer saved since the move began, which went by the
    release the case was recorded on, and the step's own `values`, if it was opened before. `did`:
    the step and who submits it. Within `reassign.moving`; nothing for a case that isn't moving."""
    async with ctx.db.connect() as conn:
        if (ahead := await _ahead(conn, case_id, version)) is None:
            return {}
        late: dict[str, Any] = {}
        if ahead.begun is not None:
            late = await _since(conn, ahead.new, case_id, ahead.names, ahead.begun)
        return late | await _own(conn, ahead, values, did)


async def _own(
    conn: AsyncConnection,
    ahead: _Ahead,
    values: Mapping[str, Any],
    did: tuple[str, UUID] | None = None,
) -> dict[str, Any]:
    return tasks.routing_values(
        ahead.names,
        await tasks.with_groups(conn, ahead.new.workflow, values, did),
        encode=tasks.encodes_lists(ahead.new.workflow),
        counts=tasks.count_names(ahead.new.workflow),
    )


async def read_ahead(
    ctx: ClientContext,
    case_id: UUID,
    version: int,
    values: Mapping[str, Any],
    did: tuple[str, UUID] | None = None,
) -> dict[str, Any]:
    """`on_the_way` for a change that ends no step (a correction, a detail): its own `values` only,
    for the rules that may run meanwhile. What else came the move sends, or the next step."""
    async with ctx.db.connect() as conn:
        ahead = await _ahead(conn, case_id, version)
        return {} if ahead is None else await _own(conn, ahead, values, did)


async def as_it_is(ctx: ClientContext, case_id: UUID, version: int, names: Iterable[str]) -> Json:
    """Those of `names` that `on_the_way` gave, as the case's saved values have them."""
    async with ctx.db.connect() as conn:
        ahead = await _ahead(conn, case_id, version)
        if ahead is None:
            return {}
        wanted = ahead.names & set(names)
        did = {v for s in doers_read(ahead.new.workflow) if (v := did_var(s)) in wanted}
        last = (
            await tasks.case_counts(conn, [case_id], ahead.new.workflow) if did else {case_id: {}}
        )
    back = await one_value.current(ctx, case_id, ahead.new.version, wanted - did)
    return back | {k: last[case_id][k] for k in did}


async def _send_answers(
    ctx: ClientContext,
    conn: AsyncConnection,
    old: ReleaseRow,
    new: ReleaseRow,
    begun: datetime,
    case: Row[Any],
) -> None:
    """Gives the engine what came while it moved the case and only `new` sends (`_new_names`):
    whoever filled it in went by `old`, which leaves it out. Within the case's lock."""
    sent = await _since(conn, new, case.id, _new_names(old, new, case.flow_key), begun)
    await one_value.tell_others(ctx.operaton, case.code, sent)


async def refresh(ctx: ClientContext, move: Move) -> Move:
    """`move` as Operaton has it now; once no batch runs, the cases it moved are recorded. Still
    running while someone, or a job of the engine, is at work on one of them, or another read
    records it now: the next read has it."""
    try:
        return await _refresh(ctx, move)
    except reassign.Busy:
        return move
    except OperatonError as e:
        if not e.locked:
            raise
        return move


def _brings(old: ReleaseRow, new: ReleaseRow, flow_key: str) -> bool:
    """Whether recording a move has anything to do in the engine for a case of the flow."""
    return bool(
        _new_names(old, new, flow_key)
        or new_triggers(old, new, flow_key)
        or new_step_gates(old, new, flow_key)
        or _undoable(old.workflow, flow_key) != _undoable(new.workflow, flow_key)
    )


async def _refresh(ctx: ClientContext, move: Move) -> Move:
    if move.status != "running":
        return move
    batches = list(await asyncio.gather(*(_poll(ctx.operaton, b) for b in move.batches)))
    if not all(b.finished for b in batches):
        async with ctx.db.begin() as conn:
            await conn.execute(
                text("update app.case_migrations set batches = cast(:b as jsonb) where id = :id"),
                {"id": move.id, "b": json.dumps([b.__dict__ for b in batches])},
            )
        return Move(**{**move.__dict__, "batches": batches})
    async with ctx.db.connect() as conn:
        old = await _release(conn, move.from_version)
        new = await _release(conn, move.to_version)
        rows = (
            await conn.execute(
                text(
                    "select c.id, c.code, c.process_instance_id, c.flow_key, c.started_version"
                    " from app.cases c join app.case_migrations m on c.id = any(m.case_ids)"
                    " where m.id = :id"
                ),
                {"id": move.id},
            )
        ).all()
    targets = {d["id"] for d in await ctx.operaton.definitions_in(new.deployment_id)}
    found = await ctx.operaton.process_instances([r.process_instance_id for r in rows])
    moved_instances = {i["id"] for i in found if i.get("definitionId") in targets}
    # a case that moved and then ended before this pass is only in the history, with the
    # definition it ended on: it moved too, and keeps its skipped steps
    running = {i["id"] for i in found}
    ended = [r.process_instance_id for r in rows if r.process_instance_id not in running]
    for instance, past in zip(
        ended,
        await asyncio.gather(*(ctx.operaton.history_instance(i) for i in ended)),
        strict=True,
    ):
        if past.get("processDefinitionId") in targets:
            moved_instances.add(instance)
    moved = [r.id for r in rows if r.process_instance_id in moved_instances]
    codes = {r.code for r in rows if r.process_instance_id in moved_instances}
    # only a case that moved skipped anything: one Operaton didn't move keeps its own steps
    skipped = {code: [s.__dict__ for s in found] for code, found in move.skipped.items()}
    skipped = {code: steps for code, steps in skipped.items() if code in codes}
    status: Status = "failed" if any(b.failed for b in batches) else "done"
    # #367: a case Operaton didn't move isn't reopened, nor in its activity (`moved` false); the
    # worker reopens the others (`finish_reopens`), never this read, so a dropped request can't
    # lose one
    rechecks = {
        code: s
        if code in codes
        else {**s, "moved": False}
        | ({"outcome": "Not moved, so not reopened"} if s.get("choice") == "reopen" else {})
        for code, s in move.rechecks.items()
    }
    # #424: what the new release requires of the moved cases still running that no step ahead asks
    opening = await missing_details.to_open(
        ctx,
        new,
        [
            missing_details.Moved(
                r.id, r.code, r.flow_key, r.started_version, r.process_instance_id
            )
            for r in rows
            if r.process_instance_id in moved_instances and r.process_instance_id in running
        ],
        skipped,
    )
    # issue 844: the approvals it added to steps those cases finished
    here = moved_instances & running
    asking = await missing_approvals.to_open(
        ctx,
        old,
        new,
        [r.code for r in rows if r.process_instance_id in here],
        move.rechecks,
        move.change_id,
        half=status == "failed",
    )
    async with ctx.db.begin() as conn:
        # #410: one reader finishes the move at a time, so the first one opens the new gates
        # before recording it; a pass cut off before that left it running, and the next opens
        # what is still closed (`open_gates` opens nothing twice). The others don't wait for it:
        # each would keep a connection, and the one at work needs a second
        lock = {"k": f"zm_move_done:{move.id}"}
        mine = await conn.execute(text("select pg_try_advisory_xact_lock(hashtext(:k))"), lock)
        if not mine.scalar_one():
            return move
        still = await conn.execute(
            text("select status = 'running' from app.case_migrations where id = :id"),
            {"id": move.id},
        )
        if still := still.scalar_one():
            went = [r for r in rows if r.process_instance_id in here]
            flows = {r.flow_key for r in went}
            bring = {f for f in flows if _brings(old, new, f)}

            async def tried(r: Row[Any], what: Awaitable[Any]) -> None:
                try:
                    await what
                except OperatonError as e:
                    if e.upstream_status is None or e.locked:  # the next pass tries again
                        raise
                    # refused: recording the move anyway, so later moves aren't held up
                    log.error(
                        "%s: the move to v%s couldn't tell the engine all it brings: %s",
                        r.code,
                        new.version,
                        e.fault,
                    )
                except NotFound:  # it ended meanwhile
                    pass

            turns = (await conn.execute(text("select clock_timestamp()"))).scalar_one()
            for r in went:
                if r.flow_key in bring:
                    where = (r.flow_key, r.code, r.process_instance_id)
                    async with reassign.moving(ctx, r.id):
                        await tried(r, _send_answers(ctx, conn, old, new, move.started_at, r))
                        await tried(r, open_gates(ctx.operaton, old, new, *where))
                        await tried(r, keep_undoable(ctx.operaton, old, new, *where))
            # before the cases are held, as nobody can work on them from then on
            await missing_details.open_requests(conn, new, opening)
            await missing_approvals.open_requests(conn, old, new, asking)
            # until it is recorded no step, correction or approval changes them, and after that what
            # they send goes by the new release: once more what came since the turns began
            await reassign.hold(conn, [r.id for r in went])
            came = await _came(conn, [r.id for r in went], turns) if bring else set[UUID]()
            for r in went:
                if r.id in came:
                    await tried(r, _send_answers(ctx, conn, old, new, move.started_at, r))
        if still and moved:  # else another read recorded it, and they may have moved on since
            await conn.execute(
                text("update app.cases set release_version = :v where id = any(:ids)"),
                {"v": move.to_version, "ids": moved},
            )
        row = (
            (
                await conn.execute(
                    text(
                        "update app.case_migrations set status = :s, moved = :m,"
                        " finished_at = now(), batches = cast(:b as jsonb),"
                        " skipped = cast(:sk as jsonb), rechecks = cast(:r as jsonb)"
                        " where id = :id and status = 'running'"
                        f" returning {_MOVE_COLUMNS}"
                    ),
                    {
                        "s": status,
                        "m": len(moved),
                        "b": json.dumps([b.__dict__ for b in batches]),
                        "sk": json.dumps(skipped),
                        "r": json.dumps(rechecks or None),
                        "id": move.id,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is not None:
            # those the cases had already, which the new release may not ask for: read again now
            await conn.execute(
                text(
                    "update app.missing_approvals a set checked_at = '-infinity' from app.cases c"
                    " where c.id = a.case_id and a.closed_at is null and c.code = any(:codes)"
                    " and a.release_version < :v"
                ),
                {"codes": sorted(codes), "v": new.version},
            )
    if row is None:  # another read finished it first
        return await _get(ctx, move.id)
    if codes:
        # #422: a step created under the old release before the move still carries its group
        # names, and the worker's pass looks only at cases on older releases: once, here
        try:
            await org_moves.follow(ctx, sorted(codes))
        except Exception:  # the move is recorded either way
            log.exception(
                "following org moves after move %s failed",
                move.id,
                extra={"client": ctx.client.slug},
            )
    return _move(row)


_PENDING = '$.* ? (@.choice == "reopen" && @.outcome == null)'
_CLAIM_TIMEOUT = "10 minutes"


async def finish_reopens(ctx: ClientContext) -> Counter[str]:
    """#367 "Reopen the stage" for the cases a finished move took to its release. The worker runs
    it each pass, never a request, so a dropped connection can't lose one. At most once a case:
    each is claimed (`claimed_at`) before its repair, so two workers never restart a stage twice;
    a claim whose worker died before writing the outcome is reported, not repeated, since a second
    restart would throw away the work done since the first."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select id, to_version, started_by, rechecks,"
                    f" now() - interval '{_CLAIM_TIMEOUT}' as stale"
                    " from app.case_migrations where status <> 'running'"
                    " and started_by is not null and jsonb_path_exists(rechecks, :p)"
                ),
                {"p": _PENDING},
            )
        ).all()
    for row in rows:
        for code, entry in row.rechecks.items():
            if entry.get("choice") != "reopen" or entry.get("outcome") is not None:
                continue
            claimed = entry.get("claimed_at")
            if claimed is not None:
                if datetime.fromisoformat(claimed) < row.stale:
                    await _reopened(
                        ctx,
                        row.id,
                        code,
                        "Not known: reopening was cut off; check the case, and reopen the stage"
                        " by hand if it didn't start again",
                    )
                    out["reopen_cut_off"] += 1
                continue
            async with ctx.db.begin() as conn:
                won = (
                    await conn.execute(
                        text(
                            "update app.case_migrations set rechecks = jsonb_set(rechecks,"
                            " array[cast(:c as text), 'claimed_at'], to_jsonb(now()))"
                            " where id = :id and rechecks->cast(:c as text)->>'outcome' is null"
                            " and rechecks->cast(:c as text)->>'claimed_at' is null"
                        ),
                        {"id": row.id, "c": code},
                    )
                ).rowcount
            if not won:  # another worker has it
                continue
            reason = f"Changed decision settled on the move {row.id} to v{row.to_version}: reopen"
            outcome = await reopen_stage(ctx, row.started_by, code, entry["stage"], reason)
            await _reopened(ctx, row.id, code, outcome)
            out["reopened" if outcome == "Reopened" else "reopen_refused"] += 1
    return out


async def _reopened(ctx: ClientContext, move_id: UUID, code: str, outcome: str) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.case_migrations set rechecks = jsonb_set(rechecks,"
                " array[cast(:c as text), 'outcome'], to_jsonb(cast(:o as text))) where id = :id"
            ),
            {"id": move_id, "c": code, "o": outcome},
        )


async def _get(ctx: ClientContext, move_id: UUID) -> Move:
    async with ctx.db.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(f"select {_MOVE_COLUMNS} from app.case_migrations where id = :id"),
                    {"id": move_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound("No such move")
    return _move(row)


async def moves(ctx: ClientContext, limit: int = 10) -> list[Move]:
    """The newest moves, newest first, a running one as Operaton has it now."""
    async with ctx.db.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(
                        f"select {_MOVE_COLUMNS} from app.case_migrations"
                        " order by started_at desc limit :n"
                    ),
                    {"n": limit},
                )
            )
            .mappings()
            .all()
        )
    return [await refresh(ctx, _move(r)) for r in rows]


# --- API: /owner/clients/{client_id}/migration ------------------------------------------------


class SkippedStepOut(BaseModel):
    """A step of the active release a moved case never reaches (issue 333): it passed the step's
    place before the move. Reopening the stage (a repair) runs it."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    stage: str
    """The stage's key, as a repair takes it."""
    stage_name: str
    task: str
    """The step's id."""
    name: str
    would_run: bool = True
    """Its own rules would run it on the case's values now (issue 366); False: its `skip_if` or
    its stage's `run_if` skips it anyway, so reopening the stage wouldn't run it."""


class RecheckOut(BaseModel):
    """A changed rule the case passed that would decide otherwise now (issue 366)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    kind: Literal["decision", "route", "skip_if", "run_if", "approval", "rule_table"]
    rule: str
    """The decision's key, the step's id (an approval step's is named by its approver), or the
    stage's key."""
    stage: str
    was: str
    """What it decided for the case, e.g. a branch's label."""
    now: str
    """What it would decide on the case's values now."""


def _skipped_out(found: list[Skipped]) -> list[SkippedStepOut]:
    return [SkippedStepOut(**s.__dict__) for s in found]


class RunningOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str
    flow: str
    stages: list[str]
    """The stages it is in now."""
    open_steps: list[str]
    moves: bool
    """True: it moves cleanly."""
    problems: list[str]
    """Why it can't move."""
    notes: list[str]
    """What changes for it when it moves."""
    skipped: list[SkippedStepOut] = []
    """Steps of the active release it would never reach once moved (issue 333): new steps in a
    stage it finished, or earlier in the stage it is in."""
    rechecks: list[RecheckOut] = []
    """Changed rules it passed that would decide otherwise now (issue 366). Not empty: a move
    on publish leaves it on its release, for a person to settle."""
    keep_only: bool = False
    """The stage "Reopen the stage" would reopen is one its rule now skips (issue 367): offer only
    Keep."""
    blocked: Blocked | None = None
    """Issue 434: the most severe kind of its problems: `later` clears by itself, `fix` needs a
    person, `finishes` runs to its end on its release; null: it moves cleanly."""


class FromReleaseOut(BaseModel):
    version: int
    cases: list[RunningOut]


class MigrationImpactOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    to_version: int | None
    """The active release, which cases move to; null before the first publish."""
    releases: list[FromReleaseOut]
    """Each older release with running cases, oldest first."""


class MoveIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True, extra="forbid")

    from_version: int = Field(ge=1)
    codes: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        min_length=1, max_length=500
    )
    settle: dict[Annotated[str, Field(max_length=100)], Choice] = Field({}, max_length=500)
    """Issue 367: case code → what to do with its changed decisions: `keep` what was decided, or
    `reopen` the stage once it moved. Every case with rechecks needs one (409 otherwise); a code
    not in `codes` is 422."""

    @model_validator(mode="after")
    def _settles_only_codes(self) -> "MoveIn":
        if extra := sorted(set(self.settle) - set(self.codes)):
            raise ValueError(f"settle names cases not in codes: {', '.join(extra)}")
        return self


class SettledOut(BaseModel):
    """A case's changed decisions as the owner settled them on the move (issue 367)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    choice: Choice
    stage: str
    """The stage `reopen` reopens."""
    stage_name: str
    rechecks: list[RecheckOut]
    outcome: str | None = None
    """`reopen`: "Reopened", or why not, once the worker reopened it (its next pass after the
    move finished); null before, and for `keep`."""


class BatchOut(BaseModel):
    id: str
    process: str
    total: int
    completed: int
    failed: int
    finished: bool


class MoveOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: UUID
    from_version: int
    to_version: int
    cases: int
    status: Status
    """`running` until every batch finished; `failed` when a batch has jobs Operaton gave up on
    (the cases it did move are recorded)."""
    batches: list[BatchOut]
    moved: int | None
    """How many cases run on `to_version` now; null while running."""
    started_at: datetime
    finished_at: datetime | None
    started_by: UUID | None = None
    """The owner who confirmed it; null: moved automatically on publish (issue 333)."""
    skipped: dict[str, list[SkippedStepOut]] = {}
    """Case code → the steps of `to_version` it never reaches (issue 333); only the cases that
    skip any."""
    rechecks: dict[str, SettledOut] = {}
    """Case code → its changed decisions and the owner's choice (issue 367); only the cases with
    any."""
    change_id: UUID | None = None
    """The release change it carries out (issue 434); null: an owner's move of chosen sites."""
    change_by: Literal["owner", "admin", "publish"] | None = None
    """Who opened that release change."""


def _impact_out(found: Impact) -> MigrationImpactOut:
    return MigrationImpactOut(
        to_version=found.to_version,
        releases=[
            FromReleaseOut(
                version=g.version,
                cases=[
                    RunningOut(
                        code=r.code,
                        flow=r.flow,
                        stages=r.stages,
                        open_steps=r.open_steps,
                        moves=r.moves,
                        problems=r.problems,
                        notes=r.notes,
                        skipped=_skipped_out(r.skipped),
                        rechecks=[RecheckOut(**x.__dict__) for x in r.rechecks],
                        keep_only=r.keep_only,
                        blocked=r.blocked,
                    )
                    for r in g.cases
                ],
            )
            for g in found.releases
        ],
    )


def _move_out(move: Move) -> MoveOut:
    return MoveOut(
        **{
            **move.__dict__,
            "batches": [BatchOut(**b.__dict__) for b in move.batches],
            "skipped": {code: _skipped_out(found) for code, found in move.skipped.items()},
            "rechecks": {code: SettledOut(**s) for code, s in move.rechecks.items()},
        }
    )


routes = owner_router()
MIGRATION = "/clients/{client_id}/migration"


@routes.get(MIGRATION)
async def get_impact(
    client_id: UUID, ctx: OwnedClient, from_version: Annotated[int | None, Query(ge=1)] = None
) -> MigrationImpactOut:
    """The impact screen: each older release's running cases and whether each can move to the
    active release (nothing moves until the owner confirms with POST)."""
    return _impact_out(await impact(ctx, from_version=from_version))


@routes.post(MIGRATION, status_code=201)
async def post_move(client_id: UUID, body: MoveIn, ctx: OwnedClient, owner: OwnerCtx) -> MoveOut:
    """Move the cases to the active release (a person confirms, never the agent): 409 when one
    can't move any more, has changed decisions not settled, or another move is running."""
    return _move_out(
        await start(ctx, body.from_version, body.codes, owner.owner_id, choices=body.settle)
    )


@routes.get(MIGRATION + "/moves")
async def get_moves(
    client_id: UUID, ctx: OwnedClient, limit: Annotated[int, Query(ge=1, le=50)] = 10
) -> list[MoveOut]:
    """The newest moves, newest first; reading a running one records it once it finished."""
    return [_move_out(m) for m in await moves(ctx, limit)]


REPAIR = "/clients/{client_id}/cases/{code}/repair"


@routes.get(REPAIR + "/stages")
async def get_repair_stages(
    client_id: UUID, code: str, ctx: OwnedClient
) -> list[repair.RepairStageOut]:
    """The stages of the case's own release: what an owner can repair it at."""
    return await repair.stages(ctx, code)


@routes.get(REPAIR + "/steps")
async def get_repair_steps(
    client_id: UUID, code: str, ctx: OwnedClient, owner: OwnerCtx
) -> list[repair.RepairStepOut]:
    """The steps of the case a repair can reopen now, one by one."""
    return await repair.steps(ctx, owner.owner_id, "owner", code)


@routes.get(REPAIR + "/preview")
async def get_repair_preview(
    client_id: UUID,
    code: str,
    ctx: OwnedClient,
    owner: OwnerCtx,
    action: repair.Action,
    stage: str,
    branches: Annotated[list[str] | None, Query()] = None,
    step: str | None = None,
) -> repair.RepairPreviewOut:
    """What a repair would cancel and start; changes nothing."""
    return await repair.preview(ctx, owner.owner_id, "owner", code, action, stage, branches, step)


@routes.post(REPAIR)
async def post_repair(
    client_id: UUID, code: str, body: repair.RepairIn, ctx: OwnedClient, owner: OwnerCtx
) -> repair.RepairOut:
    """Repair one of the client's cases as a platform owner (always allowed)."""
    return await repair.repair(ctx, owner.owner_id, "owner", code, body)


CORRECT = "/clients/{client_id}/cases/{code}/fields/{field}/correct"


@routes.get(CORRECT + "/preview")
async def get_correction_preview(
    client_id: UUID, code: str, field: str, ctx: OwnedClient, owner: OwnerCtx, value: str
) -> corrections.CorrectionPreviewOut:
    """What correcting the field to `value` (JSON) touches; changes nothing."""
    return await corrections.preview(
        ctx, owner.owner_id, "owner", code, field, corrections.parse_value(value)
    )


@routes.post(CORRECT)
async def post_correction(
    client_id: UUID,
    code: str,
    field: str,
    body: corrections.CorrectionIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
) -> corrections.CorrectionOut:
    """Correct a value of one of the client's cases as a platform owner (always allowed)."""
    return await corrections.correct(ctx, owner.owner_id, "owner", code, field, body)
