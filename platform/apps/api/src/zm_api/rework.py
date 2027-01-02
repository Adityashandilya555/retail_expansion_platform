"""Redo one step of a running stage, and what a redone step or stage means for the work that
started on it (issue 550). `repair` uses it; nothing here calls the engine but `paused`.

**Reopening a step** is one modification of its stage's own process instance: start it again and
take away the token that went past it (`plan_step`). Where that token is decides what else moves:

- on the step's own approval, or on a later step of its lane: that work is cancelled, and comes
  again after the step;
- at the join of its lanes, the other lanes still at work: that token goes, the other lanes stay;
- past the join: what runs after it is cancelled, and the join gets back the tokens of the lanes
  that aren't redone.

A step inside a for-each block is refused (which item?), as is one the case hasn't passed.

**Work started on it.** The step's mark (`compile.milestone_flag`), and those of the steps that come
again after it, are taken back: a stage that still waits for one waits again, and a second
completion can't start a stage twice (its gate is gone). A mark is deleted, never set to another
value: a stage's process copies the case's variables in and back out, so a value would return with
it. A stage that has started follows the trigger's `if_reopened` (`effects`): it keeps going and its
holders are told, it is paused, or it starts again at its gate.

A pause is a fact of the repair (`app.case_repairs.effects`), read with the marks as they are now
(`paused`), so it ends by itself when the trigger is met again and works on a release of any age.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, Literal

from sqlalchemy import text

from zm_api import approvals, tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict
from zm_api.operaton import Json
from zm_compiler.compile import (
    go_flag,
    go_on_gate,
    kept_flag,
    lanes_read,
    milestone_flag,
    over_flag,
    step_gate,
    step_ref,
    step_unmet,
    trigger_marks,
    trigger_state,
)
from zm_schema.blocks import is_block, sequences, steps_in, tasks_in, waiting_steps
from zm_schema.models import Stage, after_key, after_reopened, after_step, after_triggers, gated

BODY = "#multiInstanceBody"
"""The engine's suffix of the activity that holds a for-each's, or an N-of-M step's, instances."""

How = Literal["keep_going", "pause", "restart"]
RANK: dict[str, int] = {"keep_going": 0, "pause": 1, "restart": 2}


# --- one step ------------------------------------------------------------------------------------


def _path(items: list[Any], step: str) -> list[tuple[list[Any], int]] | None:
    """Where the task is: each sequence it is in, outermost first, with its place there."""
    for i, item in enumerate(items):
        if is_block(item):
            for seq in sequences(item):
                if (inner := _path(seq, step)) is not None:
                    return [(items, i), *inner]
        elif item.get("id") == step and "performer" in item:
            return [(items, i)]
    return None


def _ids(item: Mapping[str, Any]) -> set[str]:
    """The activities of the stage's process a step or block can be at."""
    if is_block(item):
        inside = set().union(*(_ids(x) for seq in sequences(item) for x in seq), set())
        return {item["key"], f"{item['key']}__join", *inside} if "key" in item else inside
    gates = {step_gate(item["id"]), step_unmet(item["id"]), go_on_gate(item["id"])}
    waits = {item["id"], f"{item['id']}_wait", *gates}
    return waits | set(approvals.step_ids(item) if item.get("approval") else ())


def _lanes(block: Mapping[str, Any]) -> int:
    """How many tokens the block's join takes; 0 for a block with none (a `first` decision)."""
    if "lanes" in block:
        return len(block["lanes"])
    if "branches" in block and block.get("mode") == "all":
        return len(block["branches"]) + bool(block.get("otherwise"))
    return 0


@dataclass(frozen=True)
class StepPlan:
    instructions: list[Json]
    cancelled: set[str]
    """The steps, blocks and approval steps (activity ids) whose work is cancelled."""
    again: list[dict[str, Any]]
    """The tasks after it that the case comes to again."""


def plan_step(stage: Mapping[str, Any], step: str, tree: Mapping[str, Any]) -> StepPlan:
    """How the stage's process, now at `tree`, goes back to `step` alone. 409 when it can't."""
    path = _path(stage.get("tasks") or [], step)
    if path is None:
        raise Conflict("That isn't a step a repair can reopen: move the case to its stage instead")
    if any("for_each" in seq[i] for seq, i in path):
        raise Conflict(
            "That step is done once for each item, so it can't be reopened on its own: move the"
            " case to its stage instead"
        )
    kinds = (("childActivityInstances", "activityInstanceId"),
             ("childTransitionInstances", "transitionInstanceId"))  # fmt: skip
    live = [
        (str(a.get("activityId")).removesuffix(BODY), {"type": "cancel", kind: a["id"]})
        for of, kind in kinds
        for a in tree.get(of) or []
    ]

    def at(items: Iterable[Mapping[str, Any]]) -> list[tuple[str, Json]]:
        ids = set().union(*map(_ids, items), set())
        # one the compiler adds to a step, e.g. who its rule asks (issues 492, 498), is its step's
        return [x for x in live if x[0] in ids or tasks.step_id(x[0]) in ids]

    seq, i = path[-1]
    own = at([seq[i]])
    if any(k == step for k, _ in own):
        raise Conflict("That step is open already")
    gone, cut = own, _ids(seq[i])
    joins: list[Json] = []
    again: list[dict[str, Any]] = []
    for depth in range(len(path) - 1, -1, -1):
        if gone:
            break
        seq, i = path[depth]
        if at(seq[:i]):  # sent back to before it
            break
        again += [t for x in seq[i + 1 :] for t in tasks_in([x])]
        if gone := at(seq[i + 1 :]):
            cut = set().union(*map(_ids, seq[i + 1 :]))
            break
        if depth == 0:
            break
        outer, j = path[depth - 1]
        block = outer[j]
        if lanes := _lanes(block):
            join = f"{block['key']}__join"
            if waiting := [x for x in live if x[0] == join]:
                gone, cut = waiting[:1], set()
                break
            joins += [{"type": "startBeforeActivity", "activityId": join}] * (lanes - 1)
    if not gone:
        raise Conflict("The case isn't past that step, so there is nothing to reopen")
    return StepPlan(
        # start first (#261): the last activity cancelled first would end the stage
        [{"type": "startBeforeActivity", "activityId": step}, *joins, *(c for _, c in gone)],
        cut | {k for k, _ in gone},
        again,
    )


def kept(
    steps: Iterable[Mapping[str, Any]],
    ran: Iterable[Mapping[str, Any]],
    live: Iterable[str],
    values: Mapping[str, Any],
    apart: Mapping[str, bool],
) -> list[str]:
    """Those of `steps` whose approval stands (`if_reopened: keep`): it was given in full, on what
    the step sent last, or an earlier repair let it stand for that (`kept_flag`).
    `ran`: the user tasks of the stage's process so far, oldest first. `apart`: the steps an
    approval was asked for after they were done (issue 844), and whether they have it now."""
    ended = {
        str(a["activityId"]): n
        for n, a in enumerate(ran)
        if a.get("endTime") and not a.get("canceled")
    }
    at, out = set(live), []
    for t in steps:
        approval = t.get("approval") or {}
        if approval.get("if_reopened") != "keep" or t["id"] not in ended:
            continue
        if not apart.get(t["id"], True):
            continue
        ids = approvals.step_ids(t)
        last = max((x for x in ids if x in ended), key=ended.__getitem__, default=None)
        if last is None and t["id"] in apart and not at & {t["id"], *ids}:
            out.append(t["id"])  # all of it was asked for, and given, after the step
        elif (
            last is not None
            and not at & {t["id"], *ids}
            and (ended[last] > ended[t["id"]] or values.get(kept_flag(t["id"])) == "kept")
            and values.get(f"{last}_outcome") == "approve"
        ):
            out.append(t["id"])
    return out


# --- the work that started on it -----------------------------------------------------------------


@dataclass(frozen=True)
class Effect:
    stage: str
    name: str
    how: Literal["keep_going", "pause", "restart", "waits", "done"]
    """`waits`: it hasn't started, and waits again. `done`: it is finished and stays so."""
    of: str
    """What it relied on, in words: "Sign LOI in Legal"."""
    after: list[Any] = field(default_factory=list)
    """The `after` entries no longer met."""
    tasks: frozenset[str] = frozenset()
    """For one step of the stage, by its own trigger (issue 548): its task and approval steps."""

    @property
    def words(self) -> str:
        """What the preview says of it."""
        return {
            "keep_going": f"{self.name} has already started and keeps going",
            "pause": f"{self.name} is paused: its open steps can't be submitted until {self.of}"
            " is done again",
            "restart": f"{self.name} is cancelled. It starts again, with its earlier answers, once"
            f" {self.of} is done again",
            "waits": f"{self.name} hasn't started: it waits until {self.of} is done again",
            "done": f"{self.name} has finished and stays as it is",
        }[self.how]


@dataclass(frozen=True)
class Redo:
    effects: list[Effect]
    marks: list[str]
    """The variables to take back, wherever the case holds them."""


def words(trigger: Any, stages: Mapping[str, Mapping[str, Any]]) -> str:
    """A trigger as people read it: "Sign LOI in Legal", or the stage's name."""
    stage = stages.get(after_key(trigger), {})
    name = str(stage.get("name", after_key(trigger)))
    if not after_step(trigger):
        return name
    found = (t for t in steps_in(stage.get("tasks")) if t.get("id") == trigger["step"])
    return f"{next(found, {}).get('name', trigger['step'])} in {name}"


def _unmet(
    entries: Iterable[Any], held: Mapping[str, Any], now: Mapping[str, Any], version: Any
) -> list[Any]:
    """Those met by the marks `held` and no longer by those left, `now`."""
    return [
        a
        for a in entries
        if trigger_state(a, held, version) == "met" and trigger_state(a, now, version) != "met"
    ]


def lost_steps(
    stage: Mapping[str, Any],
    workflow: Mapping[str, Any],
    flow: str,
    held: Mapping[str, Any],
    marks: Iterable[str],
    again: set[str],
) -> list[tuple[Mapping[str, Any], Effect]]:
    """The steps of `stage` whose own trigger (issue 548) isn't met without `marks`, but those that
    come `again` anyway; the caller says how each goes on."""
    version, gone, out = workflow.get("schema_version"), set(marks), []
    now = {k: v for k, v in held.items() if k not in gone}
    names = {s["key"]: s for f in workflow["flows"] if f["key"] == flow for s in f["stages"]}
    for t in waiting_steps(stage):
        if t["id"] in again or not (lost := _unmet(t["after"], held, now, version)):
            continue
        hit = _unmet(after_triggers(lost), held, now, version)
        of = " and ".join(dict.fromkeys(words(x, names) for x in hit))
        ids = {t["id"], *(approvals.step_ids(t) if t.get("approval") else ())}
        name = f"{t.get('name', t['id'])} in {stage.get('name', stage['key'])}"
        out.append((t, Effect(stage["key"], name, "waits", of, lost, frozenset(ids))))
    return out


def lanes_open_again(stage: Mapping[str, Any], step: str) -> list[str]:
    """The marks of the ended lanes `step` is in (issue 548): once it is open again, a step beside
    it that waits for one of theirs may still get it."""
    if not waiting_steps(stage):
        return []
    read, path = lanes_read(Stage.model_validate(stage)), _path(stage["tasks"], step) or []
    out = []
    for (outer, i), (inner, _) in pairwise(path):
        lane = next(n for n, q in enumerate(sequences(outer[i])) if q is inner)
        if (outer[i].get("key"), lane) in read:
            out.append(over_flag(outer[i]["key"], lane))
    return out


def redo(
    stages: list[Mapping[str, Any]],
    version: Any,
    held: Mapping[str, Any],
    steps: Mapping[str, set[str]],
    whole: set[str],
    running: set[str],
    done: set[str],
) -> Redo:
    """What becomes of the gated stages that relied on what is redone: `steps`, by stage, and the
    stages in `whole`, every step of theirs. `held`: the marks the case has; `running` and `done`:
    its other stages. A stage that starts again redoes its own steps in turn."""
    names = {s["key"]: s for s in stages}
    whole, found = set(whole), dict[str, Effect]()
    while True:
        back = set()
        for s in stages:
            after = [a for x in (s, *waiting_steps(s)) for a in x.get("after") or []]
            for t in after_triggers(after):
                k = after_key(t)
                if k in whole:
                    back |= set(trigger_marks(t, version))
                elif after_step(t) and t["step"] in steps.get(k, ()):
                    back.add(milestone_flag(step_ref(t, version)))
        now = {k: v for k, v in held.items() if k not in back}
        again = False
        for s in stages:
            k = s["key"]
            if not gated(s) or k in whole or (k in found and found[k].how == "restart"):
                continue
            if not (lost := _unmet(s["after"], held, now, version)):
                continue
            hit = _unmet(after_triggers(lost), held, now, version)
            how: Any = "done" if k in done else "waits"
            if k in running:
                how = max((after_reopened(t) or "keep_going" for t in hit), key=RANK.__getitem__)
            of = " and ".join(dict.fromkeys(words(t, names) for t in hit))
            found[k] = Effect(k, str(s.get("name", k)), how, of, lost)
            if how == "restart":  # its steps come again, so what started on them is asked too
                whole.add(k)
                again = True
        if not again:
            for k in (k for k, e in found.items() if e.how == "restart"):
                back |= {go_flag(k), f"m_{k}", f"{k}_result"}  # as one that never started
            return Redo(list(found.values()), sorted(back))


# --- a paused step -------------------------------------------------------------------------------


async def paused(
    ctx: ClientContext, case: tasks.Case, workflow: Mapping[str, Any], task_def_key: str
) -> str | None:
    """Why a step can't be submitted now: a repair reopened what its stage relied on, and the
    trigger says `pause`. None: it can."""
    stage = tasks.stage_of(workflow, task_def_key) or {}
    key = stage.get("via") or stage.get("key")
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select action, stage, reason, effects from app.case_repairs"
                    " where case_id = :c order by at, id"
                ),
                {"c": case.id},
            )
        ).all()
    waiting: list[tuple[Any, str]] = []
    for r in rows:
        if key in (r.effects.get("started") or []) or r.action == "reopen":
            waiting = []  # it started anew since, on what it needs or by someone's choice
        if r.action == "skip":  # someone decided to go on without it
            waiting = [w for w in waiting if r.stage not in map(after_key, after_triggers([w[0]]))]
        waiting += [
            (a, r.reason) for p in r.effects.get("paused") or [] if p["stage"] == key
            for a in p["after"]
        ]  # fmt: skip
    if not waiting:
        return None
    version = workflow.get("schema_version")
    names = list(dict.fromkeys(n for a, _ in waiting for n in trigger_marks(a, version)))
    held = await ctx.operaton.values(case.process_instance_id)
    held = {n: held.get(n) for n in names}
    flow = tasks._flow(workflow, case.flow) or {"stages": []}
    stages = {s["key"]: s for s in flow["stages"]}
    raw = next(f for f in workflow["flows"] if f["key"] == case.flow)
    unmet = next((s.get("if_not_met") for s in raw["stages"] if s["key"] == key), None)
    for entry, reason in reversed(waiting):
        state = trigger_state(entry, held, version)
        if state == "met" or (state == "failed" and unmet == "start"):
            continue
        open_ = [t for t in after_triggers([entry]) if trigger_state(t, held, version) != "met"]
        what = " and ".join(dict.fromkeys(words(t, stages) for t in open_))
        if state == "failed":
            return (
                f"Paused: {what} was reopened and didn't succeed again ({reason})."
                " Someone who can repair the case decides how it goes on"
            )
        return f"Paused until {what} is done again: {reason}"
    return None


async def refuse_if_paused(
    ctx: ClientContext, case: tasks.Case, workflow: Mapping[str, Any], task_def_key: str
) -> None:
    """409, with why, on a paused step: its submit, its approval and a connector's done by hand."""
    if (why := await paused(ctx, case, workflow, task_def_key)) is not None:
        raise Conflict(why)
