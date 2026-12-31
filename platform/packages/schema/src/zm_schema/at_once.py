"""Steps that may be open at the same time and fill the same field (issue 477): the second to
submit replaces what the first one saved, or is asked first (`FieldDef.on_conflict`)."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations, product
from typing import Any

from zm_schema.errors import Error, join
from zm_schema.models import (
    AnyTrigger,
    Broadcast,
    Decision,
    Flow,
    IntegrationStep,
    OpensStage,
    OthersAtEnd,
    Parallel,
    Stage,
    StepRef,
    Subflow,
    SubflowUse,
    Task,
    Trigger,
    WaitStep,
    WorkflowV1,
    after_key,
)
from zm_schema.semantics import Place, comes_after, ends_stage, stage_items, watch_steps

Step = tuple[Any, str, Place]
"""A step, its path and where it sits in its stage."""


class _Pairs:
    def __init__(self, doc: WorkflowV1) -> None:
        self.doc = doc
        self.sets = {e.key: {s.field for s in e.sets} for e in doc.events}
        self.found: dict[tuple[str, str], str] = {}
        """(where, field) → the warning."""
        self.ended: dict[int, set[tuple[str, str]]] = {}
        """What `over` found for each stage, and `waited` for each step, by its `id()`."""

    def fills(self, step: Any) -> set[str]:
        """The fields a step saves an answer of that someone else's may differ from."""
        keys: set[str] = set()
        if isinstance(step, Task):
            forms = [self.doc.forms[k] for k in step.forms if k in self.doc.forms]
            keys = {c.field for f in forms for s in f.sections for r in s.rows for c in r}
        elif isinstance(step, IntegrationStep):
            keys = set(step.integration.outputs.values())
        elif isinstance(step, WaitStep):
            keys = self.sets.get(step.wait.event or "", set())
        return {
            k
            for k in keys
            if (f := self.doc.fields.get(k)) is not None
            and f.type not in {"computed", "info"}
            and f.on_conflict != "last_wins"
        }

    def clash(self, a: Step, b: Step) -> None:
        """`a` and `b` may be open at once."""
        (one, _, _), (two, path, _) = a, b
        for field in self.fills(one) & self.fills(two):
            who = f"'{one.id}' and '{two.id}'" if one.id != two.id else f"'{one.id}', used twice,"
            self.found.setdefault(
                (path, field),
                f"{who} may be open at once and both fill '{field}': whoever submits second is"
                " asked before replacing the other's answer. Give each step a field of its own, or"
                " set the field's on_conflict to last_wins",
            )

    def stage(
        self, st: Stage, p: str, sent: Sequence[Step] = ()
    ) -> tuple[list[Step], list[tuple[Step, Step]]]:
        """The stage's steps, and those beside each other in it; `sent`, the broadcasts that open
        in it, are beside everything there."""
        root = join(p, "tasks")
        items = list(stage_items(st.tasks, root, Place((root,))))
        beside: list[tuple[Step, Step]] = []

        def cross(groups: Sequence[Sequence[Step]]) -> None:
            for i, group in enumerate(groups):
                beside.extend((a, b) for b in group for g in groups[:i] for a in g)

        for item, path, _ in items:
            if isinstance(item, Parallel):
                parts = [join(path, "lanes", i) for i in range(len(item.lanes))]
            elif isinstance(item, Decision) and item.mode == "all":
                parts = [join(path, "branches", i) for i in range(len(item.branches))]
            else:
                continue
            cross([[s for s in items if s[1].startswith((f"{x}.", f"{x}["))] for x in parts])
        for one in items:  # the case goes on past a side step as it opens
            if _side(one[0]):
                beside += [(one, x) for x in items if comes_after(x[1], x[2], one[1], one[2])]
        added = [[w] for w in (*watch_steps(st, p), *sent)]
        cross([items, *added])
        return [*items, *(w for one in added for w in one)], beside

    def laid(
        self,
        entries: Sequence[Stage | SubflowUse],
        p: str,
        early: set[str],
        broadcasts: Sequence[Broadcast] = (),
    ) -> tuple[dict[str, list[Step]], list[tuple[str, Step, str, Step]]]:
        """The steps of each of `entries`, and those beside each other, each with its stage."""
        sent = [
            (b, (b.step, join(p, "broadcasts", i, "step"), Place(())))
            for i, b in enumerate(broadcasts)
        ]
        own = {s.key: s for s in entries}
        steps: dict[str, list[Step]] = {}
        beside: list[tuple[str, Step, str, Step]] = []
        for i, s in enumerate(entries):
            if isinstance(s, Stage):
                here = [step for b, step in sent if s.key in b.stages]
                steps[s.key], pairs = self.stage(s, join(p, "stages", i), here)
                beside += [(s.key, a, s.key, b) for a, b in pairs]
            else:
                sub = self.doc.subflows.get(s.use)
                steps[s.key] = (
                    self.stages(sub.stages, join("subflows", s.use), set()) if sub else []
                )
        for i, one in enumerate(own):
            for two in list(own)[i + 1 :]:
                beside += [(one, a, two, b) for a in steps[one] for b in steps[two]]
        return steps, beside

    def before(
        self,
        entries: Sequence[Stage | SubflowUse],
        steps: Mapping[str, list[Step]],
        early: set[str],
    ) -> dict[tuple[str, str], set[tuple[str, str]]]:
        """What is surely over once each step opens, by its stage's and its own triggers: not the
        steps before it in its own sequence."""
        own = {s.key: s for s in entries}

        def done(k: str, step: Step) -> set[tuple[str, str]]:
            return self.over(own, steps, k, early) | self.waited(own, steps, k, step, early)

        return {(k, x[1]): done(k, x) for k, found in steps.items() for x in found}

    def stages(
        self,
        entries: Sequence[Stage | SubflowUse],
        p: str,
        early: set[str],
        broadcasts: Sequence[Broadcast] = (),
    ) -> list[Step]:
        """The steps of all `entries`, those of stages that run beside each other compared."""
        steps, beside = self.laid(entries, p, early, broadcasts)
        before = self.before(entries, steps, early)
        for one, a, two, b in beside:
            at, there = (one, a[1]), (two, b[1])
            if at not in before[there] and there not in before[at]:
                self.clash(a, b)
        return [x for one in steps.values() for x in one]

    def cleanups(self, stages: Sequence[Stage | SubflowUse], p: str) -> None:
        """Once the case closes and every other step is gone, the cleanup of each finished stage
        opens at once (issue 247); one stage's steps run in order."""
        each = [
            [(c, join(p, "stages", i, "cleanup", n), Place(())) for n, c in enumerate(s.cleanup)]
            for i, s in enumerate(stages)
            if isinstance(s, Stage)
        ]
        for one, two in combinations(each, 2):
            for a, b in product(one, two):
                self.clash(a, b)

    def over(
        self,
        own: Mapping[str, Stage | SubflowUse],
        steps: Mapping[str, list[Step]],
        key: str,
        early: set[str],
    ) -> set[tuple[str, str]]:
        """What is surely over, as (stage, path), once stage `key` runs: the stages it comes after,
        of a milestone's (#409) only what its step comes after; of an `any` (issue 547) only what
        enough of its triggers share. A stage a start rule may open (#394) waits for none."""
        if key not in own or key in early:
            return set()
        entry = own[key]
        if id(entry) not in self.ended:
            self.ended[id(entry)] = set()  # a draft whose stages wait for each other ends here
            self.ended[id(entry)] = self.met(own, steps, entry, early)
        return self.ended[id(entry)]

    def waited(
        self,
        own: Mapping[str, Stage | SubflowUse],
        steps: Mapping[str, list[Step]],
        key: str,
        step: Step,
        early: set[str],
    ) -> set[tuple[str, str]]:
        """What is surely over once `step` of stage `key` opens, by its own `after` (issue 548) and
        that of the steps it comes after. One of those in a branch may not have run."""
        item, path, place = step
        if id(item) in self.ended:
            return self.ended[id(item)]
        self.ended[id(item)] = set()
        found = set[tuple[str, str]]()
        for x, at, there in steps[key]:
            if not getattr(x, "after", None):
                continue
            if x is item or (sure(at, path) and comes_after(path, place, at, there)):
                found |= self.met(own, steps, x, early)
        self.ended[id(item)] = found
        return found

    def met(
        self,
        own: Mapping[str, Stage | SubflowUse],
        steps: Mapping[str, list[Step]],
        entry: Stage | SubflowUse | Task,
        early: set[str],
    ) -> set[tuple[str, str]]:
        """What is surely over once the triggers of `entry` let it start."""
        found = set[tuple[str, str]]()
        for a in entry.after:
            if not isinstance(a, AnyTrigger):
                found |= self.past(own, steps, a, early)
                continue
            each = Counter(x for t in a.any for x in self.past(own, steps, t, early))
            spare = len(a.any) - a.at_least  # over in more than these: in one that was met
            if entry.if_not_met in ("start", "wait"):  # or it runs once too many have failed
                spare = max(spare, a.at_least - 1)
            found |= {x for x, n in each.items() if n > spare}
        return found

    def past(
        self,
        own: Mapping[str, Stage | SubflowUse],
        steps: Mapping[str, list[Step]],
        trigger: Trigger,
        early: set[str],
    ) -> set[tuple[str, str]]:
        """What is surely over once `trigger` is met."""
        before = after_key(trigger)
        there = steps.get(before, [])
        found = set(self.over(own, steps, before, early))
        if not isinstance(trigger, StepRef):
            return found | {
                (before, path)
                for x, path, _ in there
                if not _side(x) or x.at_stage_end == "close"  # else open beyond its stage
            }
        for ref in (s for s in there if getattr(s[0], "id", None) == trigger.step):
            found |= self.waited(own, steps, before, ref, early)
            found |= {(before, ref[1])} | {
                (before, path)
                for x, path, place in there
                if not _side(x) and comes_after(ref[1], ref[2], path, place)
            }
        return found


def _side(item: Any) -> bool:
    """A step nothing waits for (issue 507): what comes after it may find it open still."""
    return isinstance(item, Task) and not item.holds_stage


def sure(at: str, path: str) -> bool:
    """Whether the step at `at` ran for sure if the one after it, at `path`, opens: it is in no
    branch of a decision that the other isn't in."""
    here = [at[: m.end()] for m in re.finditer(r"\.(?:branches\[\d+\]|otherwise)", at)]
    return all(path.startswith(x) for x in here)


def surely_over(
    doc: WorkflowV1, flow: Flow | Subflow, p: str
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """For each step of the flow at `p`, as (stage, path): the steps of other sequences that are
    surely over, or were skipped, once it opens."""
    pairs, early = _Pairs(doc), _early(flow) if isinstance(flow, Flow) else set[str]()
    return pairs.before(flow.stages, pairs.laid(flow.stages, p, early)[0], early)


def shared_fields(doc: WorkflowV1) -> list[Error]:
    """Advice, not an error: often it is meant, and the field's `on_conflict` settles it."""
    pairs = _Pairs(doc)
    for fi, flow in enumerate(doc.flows):
        p = join("flows", fi)
        pairs.stages(flow.stages, p, _early(flow), flow.broadcasts)
        pairs.cleanups(flow.stages, p)
    return [Error(path, message) for (path, _), message in sorted(pairs.found.items())]


def _early(flow: Flow) -> set[str]:
    return {r.opens.stage for r in flow.start_rules if isinstance(r.opens, OpensStage)}


@dataclass(frozen=True)
class Ender:
    """What ends its stage as rejected while other steps of it may be open (issue 552)."""

    at: str
    """Where its `others` goes, within the stage."""
    step: str | None
    """The step that ends it; None: a watch."""
    name: str
    who: str
    """The others, by team: "Finance ('Budget')"."""
    others: OthersAtEnd | None

    @property
    def words(self) -> dict[OthersAtEnd | None, str]:
        stop = f"The open steps of {self.who} are cancelled."
        finish = f"{self.who} finish their open steps, and the stage then ends as rejected."
        return {None: stop, "stop": stop, "finish": finish}


def stage_enders(doc: WorkflowV1, st: Stage, broadcasts: Sequence[Broadcast] = ()) -> list[Ender]:
    """Every way a step or a watch of `st` ends it while others may be open; `broadcasts`, those of
    its flow, whose steps may be too."""
    sent = [(b.step, "", Place(())) for b in broadcasts if st.key in b.stages]
    items, pairs = _Pairs(doc).stage(st, "", sent)
    open_with: dict[int, list[Any]] = {}
    for (a, _, _), (b, _, _) in pairs:
        open_with.setdefault(id(a), []).append(b)
        open_with.setdefault(id(b), []).append(a)
    departments = {d.key: d.name for d in doc.org.departments}
    roles = {r.key: r.name for r in doc.org.roles}

    def who(steps: Sequence[Any]) -> str:
        teams: dict[str, list[str]] = {}
        for x in steps:
            if not isinstance(x, Task) or _side(x):  # nobody does it, or it goes on whatever ends
                continue
            by = x.performer
            team = departments.get(getattr(by, "department", None) or "")
            team = team or roles.get(getattr(by, "role", None) or "") or "whoever does"
            named = teams.setdefault(team, [])
            if f"'{x.name}'" not in named:
                named.append(f"'{x.name}'")
        return " and ".join(f"{t} ({', '.join(names)})" for t, names in teams.items())

    found = []
    for item, path, _ in items:
        others = who(open_with.get(id(item), [])) if isinstance(item, Task) else ""
        if others:
            found += [
                Ender(join(path, at), item.id, item.name, others, says)
                for at, says, ends in ends_stage(item)
                if ends
            ]
    busy = who([x for x, _, _ in items])  # a watch is no step: whatever is open is beside it
    for i, w in enumerate(st.watch):
        if w.then.end_stage and busy:
            at = join("watch", i, "then.others")
            found.append(Ender(at, None, f"watch {w.key}", busy, w.then.others))
    return found
