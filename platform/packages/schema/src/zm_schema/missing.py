"""Values a step relies on that a case may reach it without (issue 488).

A field counts as filled only where every way through the flow fills it: a skipped step or stage,
a jump, a stage that ends early or a form that leaves it optional all leave it empty. `check`
follows each flow in order and keeps, for each field, the ways a case can get here with it empty,
each with the rules known to hold on it. A reader that rules a way out (it is skipped by the same
rule, or tests for empty itself) isn't told of it.

Where it can't tell, it stays quiet: an event, a connector or a required lookup is taken to fill
what it says it fills."""

from __future__ import annotations

import itertools
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from functools import cached_property, lru_cache
from typing import Any

from pydantic import BaseModel

from zm_schema import formula
from zm_schema.conditions import (
    NUMBER,
    TEXT,
    FieldLeaf,
    evaluate,
    fields_of,
    leaves,
    today_in,
)
from zm_schema.connectors import CONNECTORS, placeholders
from zm_schema.errors import Error, join
from zm_schema.forms import limits_from
from zm_schema.models import (
    AllOf,
    AnyOf,
    AnyTrigger,
    AskEmpty,
    Calendar,
    Condition,
    CountCondition,
    Decision,
    DueField,
    FieldApprover,
    FieldCondition,
    FieldPerformer,
    FieldRef,
    ForEachBlock,
    IntegrationStep,
    ManagerApprover,
    NotOf,
    OpensStage,
    OutcomeRule,
    Parallel,
    PeopleFromFieldPerformer,
    PersonDid,
    PersonRule,
    PriorityRule,
    RegionApprover,
    RejectTo,
    RuleOutputRule,
    RuleStep,
    Stage,
    StageRule,
    StartCaseStep,
    StartRule,
    StepRef,
    SubflowUse,
    Task,
    TimeoutTo,
    Trigger,
    WaitStep,
    WorkflowV1,
    after_key,
    after_keys,
    after_triggers,
    after_words,
)
from zm_schema.reach import fallible
from zm_schema.rules import default_row, rule_fills
from zm_schema.semantics import (
    Place,
    ancestors,
    comes_after,
    skips_unruled,
    stage_items,
    stage_tasks,
    sure_stages,
    sure_steps,
    taken_from,
)

MAY_BE_EMPTY = ", which may be empty"
EMPTY_FIX = ". Say with `if_empty` what the rule answers then"
SHOWN = 2
"""At most this many ways are named in a message."""
AUTOMATIC = (IntegrationStep, RuleStep, StartCaseStep, WaitStep)
"""The steps with no performer."""
WENT_ON = "the case went on without the step that fills it"
"""The way of a field of a step a case is to go on without (issue 775)."""
CAME_WITHOUT = "the case came in without it"
"""The way of a field a case placed past its first stages doesn't hold (issue 530)."""
ROUNDS = 50
"""A stage's jumps settle in a few rounds; past this many the last one is used."""


# ── what is known on a way ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Fact:
    """A rule known to hold, or to fail."""

    key: str
    holds: bool
    cond: Any = field(compare=False)

    @cached_property
    def reads(self) -> frozenset[str]:
        """What it is about: `<field>`, `outcome:<step>`, `stage:<key>`, `rule:<table>`."""
        out: set[str] = set()
        for leaf in leaves(self.cond):
            out |= set(fields_of(leaf))
            if isinstance(leaf, OutcomeRule):
                out.add(f"outcome:{leaf.outcome.task}")
            elif isinstance(leaf, StageRule):
                out.add(f"stage:{leaf.stage}")
            elif isinstance(leaf, RuleOutputRule):
                out.add(f"rule:{leaf.rule}")
        return frozenset(out)

    @cached_property
    def parts(self) -> list[list[Fact]] | None:
        """For an `any` that holds or an `all` that fails: its parts, one of which is so."""
        c = self.cond
        if isinstance(c, AnyOf if self.holds else AllOf):
            return [facts(x, self.holds) for x in (c.any if isinstance(c, AnyOf) else c.all)]
        return None

    @cached_property
    def needs(self) -> frozenset[str]:
        """The fields that can't be empty if this is so."""
        c = self.cond
        if self.parts is not None or isinstance(c, CountCondition):
            return frozenset()
        empty = getattr(c, "if_empty", None)
        if isinstance(empty, AskEmpty):  # issue 492: a person filled it before the rule was read
            return frozenset(fields_of(c))
        filled = getattr(c, "op", None) != "is_empty" and empty != "match"
        return frozenset(fields_of(c)) if self.holds == filled else frozenset()

    @cached_property
    def empty(self) -> str | None:
        """The field that is empty if this is so."""
        c = self.cond
        if not isinstance(c, FieldCondition):
            return None
        tests = ("is_empty",) if self.holds else ("is_set", "is_uploaded")
        return c.field if c.op in tests else None

    @property
    def tests_empty(self) -> bool:
        return getattr(self.cond, "op", None) in ("is_empty", "is_set", "is_uploaded")

    @cached_property
    def says(self) -> tuple[str, Any] | None:
        """(what, its value) for a rule on something that has one value at a time."""
        c = self.cond
        if self.holds and isinstance(c, OutcomeRule):
            return c.outcome.task, c.outcome.is_
        if self.holds and isinstance(c, StageRule):
            return c.stage, c.is_
        if self.holds and isinstance(c, RuleOutputRule):
            return c.output, c.is_
        return None


Facts = frozenset[Fact]
Ways = Mapping[str, Facts]
"""How a case gets here with a field empty: why -> what holds then. None: it is always filled."""


def facts(cond: Condition, holds: bool) -> list[Fact]:
    """What `cond` holding (or failing) says, each part on its own."""
    if isinstance(cond, NotOf):
        return facts(cond.not_, not holds)
    if isinstance(cond, AllOf if holds else AnyOf):
        parts = cond.all if isinstance(cond, AllOf) else cond.any
        return [f for x in parts for f in facts(x, holds)]
    return [Fact(cond.model_dump_json(by_alias=True), holds, cond)]


@lru_cache(maxsize=1024)
def is_empty(key: str) -> Fact:
    return facts(FieldCondition(field=key, op="is_empty"), True)[0]


def _samples(a: FieldCondition, b: FieldCondition, ftype: str) -> list[Any]:
    """Values around the ones two rules on a field name; [] when that can't settle it."""
    said = [v for c in (a, b) for v in (c.value if isinstance(c.value, list) else [c.value])]
    if ftype == "yes_no":
        return [True, False]
    if any(c.op in ("contains", "is_set", "is_empty") for c in (a, b)):
        return []
    if ftype in NUMBER and all(isinstance(v, int | float) for v in said):
        ns = sorted(said)
        return [
            ns[0] - 1,
            *ns,
            *((x + y) / 2 for x, y in zip(ns, ns[1:], strict=False)),
            ns[-1] + 1,
        ]
    if ftype == "date" and all(isinstance(v, str) for v in said):
        try:
            days = [date.fromisoformat(v) + timedelta(days=n) for v in said for n in (-1, 0, 1)]
        except (ValueError, OverflowError):
            return []
        return [d.isoformat() for d in days]
    if ftype in TEXT | {"select"} and all(isinstance(v, str) for v in said):
        return [*said, "\0another"]
    return []


# ── where a case is ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class State:
    """What a case brings to a point of the flow. `ways`: the fields some way here fills, each
    with the ways that don't. `live` False: no case gets here."""

    ways: Mapping[str, Ways]
    known: Facts = frozenset()
    live: bool = True
    cleared: frozenset[tuple[str, str]] = frozenset()
    """(field, way) wherever a form on the way here may have hidden a field, which empties it."""

    def forget(self, names: Iterable[str]) -> State:
        """Once `names` change, a rule that read one says nothing any more."""
        gone = frozenset(names)
        keep = lambda fs: frozenset(f for f in fs if not f.reads & gone)  # noqa: E731
        ways = {k: {w: keep(fs) for w, fs in ws.items()} for k, ws in self.ways.items()}
        return replace(self, ways=ways, known=keep(self.known))


def _either(ends: Sequence[tuple[State, str]], keys: Iterable[str] | None = None) -> State:
    """A case came one of these ways, each named: a field one of them doesn't fill is empty on it.
    `keys`: the fields that count (default: those any of them fills)."""
    keys = set().union(*(s.ways for s, _ in ends)) if keys is None else set(keys)
    live = [(s, why) for s, why in ends if s.live]
    if not live:
        return State({k: {} for k in keys}, live=False)
    out: dict[str, dict[str, Facts]] = {k: {} for k in keys}
    for s, why in live:
        for k in keys:
            for way, known in s.ways.get(k, {why: s.known}).items():
                out[k][way] = out[k][way] & known if way in out[k] else known
    cleared = frozenset[tuple[str, str]]().union(*(s.cleared for s, _ in live))
    return State(out, frozenset.intersection(*(s.known for s, _ in live)), cleared=cleared)


def _together(ends: Sequence[State]) -> State:
    """All of these are done: a field one of them surely fills is filled, unless another, beside
    it, may have emptied it. (One that had the emptying behind it already has filled it again.)"""
    out: dict[str, Ways] = {}
    for k in set().union(*(s.ways for s in ends)):
        found = [s.ways[k] for s in ends if k in s.ways]
        kept = min(found, key=lambda ws: (len(ws), -sum(len(fs) for fs in ws.values())))
        gone = {
            way: known
            for s in ends
            for way, known in s.ways.get(k, {}).items()
            if (k, way) in s.cleared
            and all(way in o.ways.get(k, {}) or (k, way) not in o.cleared for o in ends)
        }
        out[k] = {**gone, **kept}
    known = frozenset[Fact]().union(*(s.known for s in ends))
    cleared = frozenset[tuple[str, str]]().union(*(s.cleared for s in ends))
    return State(out, known, all(s.live for s in ends), cleared)


def _asked(node: Any) -> set[str]:
    """The step outcomes and stage results some rule asks about, named as `Fact.reads` does."""
    if isinstance(node, list):
        return set().union(*(_asked(x) for x in node))
    if not isinstance(node, dict):
        return set()
    out = set().union(*(_asked(x) for x in node.values()))
    if isinstance(o := node.get("outcome"), dict) and "task" in o:
        out.add(f"outcome:{o['task']}")
    if "stage" in node and "is" in node:
        out.add(f"stage:{node['stage']}")
    return out


@dataclass
class _Run:
    """One pass over a stage's steps: the jumps it makes, and how it ends early."""

    stage: str
    came: dict[tuple[str, str], dict[str, State]] = field(default_factory=dict)
    """The jumps of the pass before: (`in` or, past the target's skip rule, `do`; the step) ->
    how -> the case then."""
    jumps: dict[tuple[str, str], dict[str, State]] = field(default_factory=dict)
    ends: list[tuple[State, str]] = field(default_factory=list)
    won: list[tuple[State, str]] = field(default_factory=list)
    """Those of `ends` that complete the stage."""


def waiting(s: Stage | SubflowUse) -> list[Task]:
    """The steps of a stage with a trigger of their own (issue 548)."""
    return [t for t, _, _ in stage_tasks(s, "") if t.after] if isinstance(s, Stage) else []


class _Check:
    def __init__(self, doc: WorkflowV1) -> None:
        self.doc = doc
        self.types = {k: f.type for k, f in doc.fields.items()}
        self.events = {e.key: {x.field for x in e.sets} for e in doc.events}
        self.found: dict[str, tuple[str, bool]] = {}
        """Path -> (message, whether it is an error whatever the draft's setting)."""
        self.reporting = False
        self.lists = {  # issue 557: what a table fills may be a list with nothing in it
            t.into
            for t in doc.rules.values()
            if t.hit == "collect" and t.ask is None and default_row(t) is None
        }
        self.noisy: frozenset[str] = frozenset()
        """What work going on beside this may change at any moment."""
        self.flow = ""
        self.opened: dict[str, list[State]] = {}
        """Each step of the flow -> the case as it opens."""
        self.won: dict[str, State] = {}
        """Each stage -> the case once it completed (issue 546)."""
        self.passed: dict[tuple[str, str | None], State] = {}
        """Each step (with a button of its a stage waits for) -> the case once it has gone its
        normal way on (issue 483); one in a for-each: as the block starts."""
        self.sent: dict[str, State] = {}
        """Each step -> the case once its form is sent."""
        self.triggers = {
            (a.step, a.outcome)
            for f in doc.flows
            for s in f.stages
            for x in (s, *(waiting(s)))
            for a in after_triggers(x.after)
            if isinstance(a, StepRef) and a.outcome is not None
        }
        self.asked = _asked(doc.model_dump(by_alias=True, exclude_none=True))
        self.nobody: dict[str, dict[str, None]] = {}
        """`without_holder`: a field the case came without -> the names of the steps it leaves
        with nobody, in order."""
        self.gone: tuple[str, dict[str, Ways]] | None = None
        """`without_step`: the step the case goes on without, and what is empty from there on."""
        self.needed: dict[str, list[str]] = {}
        """`without_step`: each of those something can't do without -> where that is read."""
        self._pairs: dict[tuple[Fact, Fact], bool] = {}
        self._facts: dict[tuple[int, bool], list[Fact]] = {}

    @cached_property
    def fails(self) -> Callable[[Stage | SubflowUse, Trigger], bool]:
        return fallible(self.doc)

    # ── rules ──

    def facts(self, cond: Condition, holds: bool) -> list[Fact]:
        key = (id(cond), holds)
        if key not in self._facts:
            self._facts[key] = facts(cond, holds)
        return self._facts[key]

    def _pair(self, a: Fact, b: Fact) -> bool:
        """Whether two facts can't both be so."""
        if (a, b) not in self._pairs:
            self._pairs[a, b] = self._differ(a, b)
        return self._pairs[a, b]

    def _differ(self, a: Fact, b: Fact) -> bool:
        if a.key == b.key and a.holds != b.holds:
            return True
        if a.empty in b.needs or b.empty in a.needs:
            return True
        if a.says and b.says and a.says[0] == b.says[0] and a.says[1] != b.says[1]:
            return type(a.cond) is type(b.cond)
        x, y = a.cond, b.cond
        if not (isinstance(x, FieldCondition) and isinstance(y, FieldCondition)):
            return False
        if x.field != y.field or x.field not in self.types:
            return False
        ftype = self.types[x.field]
        tries = _samples(x, y, ftype)
        if not tries:
            return False
        so = lambda v: all(  # noqa: E731
            evaluate(f.cond, {x.field: v}, self.types) == f.holds for f in (a, b)
        )
        try:
            return not any(so(v) for v in [None, *tries])
        except (TypeError, ValueError):  # a value of the wrong type: the validator says so
            return False

    def _clash(self, known: Iterable[Fact], new: Fact) -> bool:
        """Whether `new` can't be so where `known` is."""
        for k in known:
            if new.parts is None and not k.reads & new.reads and k.key != new.key:
                continue
            if k.parts is not None and new.parts is None:
                if all(any(self._pair(p, new) for p in part) for part in k.parts):
                    return True
            if self._pair(k, new):
                return True
        if new.parts is not None:
            known = list(known)
            return all(any(self._clash(known, p) for p in part) for part in new.parts)
        return False

    def assume(self, st: State, cond: Condition | None, holds: bool = True) -> State:
        """The case where `cond` holds (or fails)."""
        return st if cond is None else self._learn(st, self.facts(cond, holds))

    def _learn(self, st: State, new: Sequence[Fact]) -> State:
        if not st.live or not new:
            return st
        for f in new:
            if self._clash(st.known, f) or st.ways.get(f.empty or "") == {}:
                return replace(st, live=False)
        keep = frozenset(f for f in new if not f.reads & self.noisy)
        ways: dict[str, Ways] = {}
        for k, ws in st.ways.items():
            blank = is_empty(k) if ws else None
            ways[k] = {
                why: known | keep
                for why, known in ws.items()
                if not any(self._clash([blank, *known], f) for f in new)
            }
        for k in frozenset[str]().union(*(f.needs for f in new)):
            ways[k] = {}
        return replace(st, ways=ways, known=st.known | keep)

    # ── what reads a field ──

    def _say(self, st: State, key: str, path: str, reader: str, fix: str, strict: bool) -> None:
        ways = st.ways.get(key)
        if not self.reporting or not st.live or ways == {} or path in self.found:
            return
        if ways is None:
            if not strict or key not in self.types:  # a rule or `show`: already an error
                return
            why = f"no earlier step fills it in flow '{self.flow}'"
        else:
            whys = sorted(ways)
            why = " or ".join(whys[:SHOWN])
            if len(whys) > SHOWN:
                why += f" (and {len(whys) - SHOWN} more)"
        self.found[path] = (f"{reader} '{key}'{MAY_BE_EMPTY}: {why}{fix}", strict)

    def _needs(self, st: State, key: str, path: str) -> None:
        """Issue 775: whoever reads `key` at `path` needs it; a computed one's way names what it
        is computed from."""
        if self.reporting and st.live and any(WENT_ON in w for w in st.ways.get(key, {})):
            self.needed.setdefault(key, []).append(path)

    def _inputs(self, it: object) -> list[str]:
        """Issue 775: the fields a step with no performer can't do without: a connector's texts (it
        fails on every try), a wait's date (it waits for nothing) and what the start form of the
        case it opens requires."""
        if isinstance(it, IntegrationStep):
            free = CONNECTORS[it.integration.connector].free  # a field of its own is sent as null
            given = it.integration.inputs.values()
            refs = [x.field for x in given if isinstance(x, FieldRef) and not free]
            return refs + [k for x in given if isinstance(x, str) for k in placeholders(x)]
        if isinstance(it, WaitStep):
            return [it.wait.until] if it.wait.until is not None else []
        if isinstance(it, StartCaseStep):
            fields = self.doc.fields
            return [v for k, v in it.start_case.map.items() if k in fields and fields[k].required]
        return []

    def who(self, t: Task, st: State, key: str, path: str, reader: str, fix: str) -> None:
        self._needs(st, key, path)
        if self.reporting and st.live and CAME_WITHOUT in st.ways.get(key, {}):
            self.nobody.setdefault(key, {})[t.name] = None
        self._say(st, key, path, reader, f". {fix}", True)

    def rule(self, st: State, cond: Condition | None, path: str, name: str) -> None:
        """The fields a rule reads, each where the rule's other parts leave it to decide."""
        if cond is None or not self.reporting or not st.live:
            return
        if isinstance(cond, NotOf):
            self.rule(st, cond.not_, path, name)
        elif isinstance(cond, AllOf | AnyOf):
            holds = isinstance(cond, AllOf)
            parts = cond.all if isinstance(cond, AllOf) else cond.any
            for part in parts:
                mine = {f for leaf in leaves(part) for f in fields_of(leaf)}
                theirs = [f for o in parts if o is not part for f in self.facts(o, holds)]
                # two tests of one field don't vouch for each other, a test for empty does
                here = self._learn(st, [f for f in theirs if not f.reads & mine or f.tests_empty])
                self.rule(here, part, path, name)
        elif (
            not isinstance(cond, CountCondition)
            and not self.facts(cond, True)[0].tests_empty
            and getattr(cond, "if_empty", None) is None  # issue 492: said what an empty one means
        ):
            for key in fields_of(cond):
                self._needs(st, key, path)
                self._say(st, key, path, f"{name} reads", EMPTY_FIX, False)
            if isinstance(cond, OutcomeRule):
                self._needs(st, f"outcome:{cond.outcome.task}", path)
            elif isinstance(cond, PersonRule) and isinstance(cond.person, PersonDid):
                self._needs(st, f"outcome:{cond.person.did}", path)

    # ── what fills one ──

    def _read_before(self, key: str, placed: Container[str]) -> list[str]:
        """What the computed field `key` of a form reads, itself or through another computed field
        of it, that the form doesn't place: an earlier step filled it (issue 475)."""
        found, todo = {key}, [key]
        while todo:
            for how, read in taken_from(self.doc.fields[todo.pop()]):
                if how == "computed" and read in self.doc.fields and read not in found:
                    found.add(read)
                    todo += [read] if read in placed else []
        return sorted(k for k in found if k not in placed)

    def fill(self, st: State, form_id: str | None, where: str, path: str = "") -> State:
        """The case once `where`'s form is sent (`path`: the step's)."""
        form = self.doc.forms.get(form_id or "")
        if form is None:
            return st
        placed: dict[str, list[Any]] = {}
        for s in form.sections:
            for row in s.rows:
                for c in row:
                    if c.field in self.doc.fields:
                        placed.setdefault(c.field, []).append(s)
        asked = {k for k in placed if not self.doc.fields[k].hidden and self.types[k] != "info"}
        for k in sorted(asked):  # issue 480
            for bound, ref in limits_from(self.doc.fields[k].validate_).items():
                at = join("fields", k, "validate", bound, "field")
                fix = "Fill it on every path: while it is empty, nothing limits the answer"
                reader = f"the limit of '{k}' on {where} reads"
                reads = [ref]
                if ref in placed:  # a computed one is empty too when what it reads is
                    reader += f" '{ref}', computed from"
                    reads = self._read_before(ref, placed) if ref in self.doc.fields else []
                for read in reads:
                    if st.ways.get(read) is not None:  # else already an error
                        self._needs(st, read, path)
                        self._say(st, read, at, reader, f". {fix}", True)
        st = st.forget(asked)
        ways = dict(st.ways)
        for k in asked:
            ways[k] = {}
        out = dict(ways)
        copied = {
            fill.to: k for k in asked for fill in self.doc.fields[k].fills if fill.to in asked
        }

        hidden = f"it isn't always shown in {where}"

        def asks(k: str) -> dict[str, Facts]:
            """The ways `where` leaves `k` empty: in the section that asks it most often."""
            f = self.doc.fields[k]
            start = f.default_from  # locked, it is that field's value (issue 475)
            copy = start and start.edit == "locked" and st.ways.get(start.field) == {}
            found = []
            for s in placed[k]:
                shows = [c for c in (s.visible_if, f.visible_if) if c is not None]
                gaps = [(hidden, self.facts(c, False)) for c in shows]
                if not f.required and not copy:
                    needed = [c for c in (s.required_if, f.required_if) if c is not None]
                    known = [x for c in shows for x in self.facts(c, True)]
                    known += [x for c in needed for x in self.facts(c, False)]
                    gaps.append((f"it is {'only sometimes required' if needed else 'optional'}"
                                 f" in {where}", known))  # fmt: skip
                section: dict[str, Facts] = {}
                for why, known in gaps:
                    now = frozenset(known) | st.known
                    section[why] = section[why] & now if why in section else now
                found.append(section)
            return min(found, key=len)

        for k in asked:
            if self.types[k] != "computed":
                out[k] = asks(copied.get(k, k) if not self.doc.fields[k].required else k)
        computed = [k for k in asked if self.types[k] == "computed"]
        for _ in computed:  # one may read another
            for k in computed:
                try:
                    nums, sums = formula.references(
                        formula.parse(self.doc.fields[k].formula or "0")
                    )
                except formula.FormulaError:
                    continue
                out[k] = {
                    f"it is computed from '{r}', and {why}" if not why.startswith("it is comp")
                    else why: known
                    for r in sorted((nums | sums) & set(out))
                    for why, known in out[r].items()
                }  # fmt: skip
        for k in placed.keys() - asked:
            if self.types[k] != "info":
                out.setdefault(k, {f"{where} no longer asks for it": st.known})
        sent = State(out, st.known, st.live)
        # without the ways no case takes, e.g. where a field's `required_if` always holds
        real = {
            k: {w: fs for w, fs in out[k].items() if self._learn(sent, list(fs)).live}
            for k in asked
        }
        cleared = st.cleared | {(k, hidden) for k in asked if hidden in real[k]}
        filled = replace(sent, ways={**out, **real}, cleared=cleared)
        for k in sorted(asked):  # issue 480: a limit given on the same form, where `k` is shown
            f = self.doc.fields[k]
            shown = [[c for c in (s.visible_if, f.visible_if) if c is not None] for s in placed[k]]
            for bound, ref in limits_from(f.validate_).items():
                if ref not in asked:
                    continue
                at = join("fields", k, "validate", bound, "field")
                fix = ". While it is empty, nothing limits the answer"
                reader = f"the limit of '{k}' on {where} reads"
                for conds in shown:
                    here = self._learn(filled, [x for c in conds for x in self.facts(c, True)])
                    self._say(here, ref, at, reader, fix, False)
        return filled

    def surely(self, st: State, keys: Iterable[str]) -> State:
        keys = [k for k in keys if k in self.types]
        st = st.forget(keys)
        return replace(st, ways={**st.ways, **{k: {} for k in keys}})

    def writes(self, items: Iterable[object]) -> frozenset[str]:
        """What some steps may change, named as `Fact.reads` does."""
        out: set[str] = set()
        for it, _, _ in stage_items(items, "", Place(())):
            if isinstance(it, Task | StartCaseStep):
                out.add(f"outcome:{it.id}")
            if isinstance(it, Task):
                forms = [self.doc.forms[k] for k in it.forms if k in self.doc.forms]
                out |= {c.field for f in forms for s in f.sections for row in s.rows for c in row}
            elif isinstance(it, IntegrationStep):
                out |= set(it.integration.outputs.values())
            elif isinstance(it, RuleStep):
                out |= {f"rule:{it.rule}", *rule_fills(self.doc.rules, it.rule)}
            elif isinstance(it, WaitStep):
                out |= self.events.get(it.wait.event or "", set())
        return frozenset(out)

    # ── steps ──

    def walk(self, items: Sequence[Any], base: str, st: State, run: _Run) -> State:
        """The case after a sequence of steps, in order."""
        for i, it in enumerate(items):
            p = join(base, i)
            if isinstance(it, Task) and self.gone is not None and it.id == self.gone[0]:
                st = replace(st, ways={**st.ways, **self.gone[1]})
            elif isinstance(it, Task):
                done = self.task(it, p, st, run)
                if not it.holds_stage:  # issue 507
                    done = _either([(done, ""), (st, f"step '{it.id}' may still be open")])
                st = done
            elif isinstance(it, Parallel):
                lanes = [(lane, join(p, "lanes", n)) for n, lane in enumerate(it.lanes)]
                st = _together(self.lanes(lanes, [st] * len(lanes), run))
            elif isinstance(it, Decision):
                st = self.decision(it, p, st, run)
            elif isinstance(it, ForEachBlock):
                self._needs(st, it.for_each, join(p, "for_each"))
                done = self.walk(it.steps, join(p, "steps"), st, run)
                for x, _, _ in stage_items(it.steps, "", Place(())):
                    if isinstance(x, Task):
                        self.passed |= {k: st for k in self.passed if k[0] == x.id}
                self.rule(done, it.until, join(p, "until"), f"the until rule of '{it.key}'")
                none = st  # a list with no item: a required multi_select has one
                if self.types.get(it.for_each) == "multi_select" and it.for_each not in self.lists:
                    none = self._learn(st, [is_empty(it.for_each)])
                st = _either([(done, ""), (none, f"'{it.for_each}' has no items")])
            else:
                st = self._arrive(st, "in", it.id, run)
                for key in self._inputs(it):
                    self._needs(st, key, p)
                if isinstance(it, RuleStep):
                    self.table(it, p, st)
                    st = self.collects(it, st.forget({f"rule:{it.rule}"}))
                elif isinstance(it, IntegrationStep):
                    if isinstance(on := it.integration.on_error, TimeoutTo):
                        self.jump(st, on.to, "in", f"step '{it.id}'", "refused", run)
                    st = self.surely(st, it.integration.outputs.values())
                elif isinstance(it, WaitStep):
                    if isinstance(on := it.wait.on_timeout, TimeoutTo):
                        self.jump(st, on.to, "in", f"step '{it.id}'", "timed out", run)
                    st = self.surely(st, self.events.get(it.wait.event or "", ()))
                elif isinstance(it, StartCaseStep):
                    st = st.forget({f"outcome:{it.id}"})
        return st

    def lanes(
        self, lanes: Sequence[tuple[Sequence[Any], str]], starts: Sequence[State], run: _Run
    ) -> list[State]:
        """Each lane's end: what the others change meanwhile isn't relied on."""
        out, outer = [], self.noisy
        changes = [self.writes(steps) for steps, _ in lanes]
        for i, ((steps, p), st) in enumerate(zip(lanes, starts, strict=True)):
            others = frozenset[str]().union(*(c for j, c in enumerate(changes) if j != i))
            self.noisy = outer | others
            out.append(self.walk(steps, p, st.forget(others), run))
        self.noisy = outer
        return out

    def decision(self, d: Decision, p: str, st: State, run: _Run) -> State:
        first = d.mode == "first"
        rest, starts, skipped = st, [], []
        for i, b in enumerate(d.branches):
            seen = rest if first else st
            name = f"the rule of branch '{b.label}' of decision '{d.key}'"
            self.rule(seen, b.when, join(p, "branches", i, "when"), name)
            starts.append(self.assume(seen, b.when))
            skipped.append(self.assume(st, b.when, False))
            rest = self.assume(rest, b.when, False)
        seqs = [(b.steps, join(p, "branches", i, "steps")) for i, b in enumerate(d.branches)]
        seqs.append((d.otherwise, join(p, "otherwise")))
        starts.append(rest)
        names = [f"decision '{d.key}' goes to '{b.label}'" for b in d.branches]
        names.append(f"no branch of decision '{d.key}' holds")
        if first:
            ends = [self.walk(s, at, x, run) for (s, at), x in zip(seqs, starts, strict=True)]
            return _either(list(zip(ends, names, strict=True)))
        ends = self.lanes(seqs, starts, run)
        skipped.append(st)
        ways = [
            _either([(done, ""), (no, f"decision '{d.key}' doesn't go to '{label}'")])
            for done, no, label in zip(
                ends, skipped, [*(b.label for b in d.branches), "otherwise"], strict=True
            )
        ]
        out = _together(ways)
        # one of them runs, whichever it is: what each fills is filled
        every = _either(list(zip(ends, names, strict=True)))
        sure = {k: w for k, w in every.ways.items() if not w}
        return replace(out, ways={**out.ways, **sure}, live=out.live and every.live)

    def collects(self, it: RuleStep, st: State) -> State:
        """The case once a collecting table filled its field (issue 557): a list, a sum and a count
        always have a value; the highest and the lowest of nothing have none."""
        t = self.doc.rules.get(it.rule)
        if t is None or t.into not in self.types:
            return st
        st = self.surely(st, [t.into])
        if t.hit not in ("highest", "lowest") or t.ask is not None or default_row(t) is not None:
            return st
        why = f"no row of rule table '{it.rule}' may match"
        return replace(st, ways={**st.ways, t.into: {why: st.known}})

    def table(self, it: RuleStep, p: str, st: State) -> None:
        table = self.doc.rules.get(it.rule)
        for i, key in enumerate(table.inputs if table else []):
            if any(len(r.when) > i and r.when[i].op != "any" for r in table.rows if table):
                self._needs(st, key, join(p, "rule"))
                self._say(st, key, join(p, "rule"), f"rule table '{it.rule}' reads", "", False)

    def jump(self, st: State, to: str, how: str, who: str, why: str, run: _Run) -> None:
        if st.live:
            made = run.jumps.setdefault((how, to), {})
            why = f"{who} goes to '{to}' ({why})"
            made[why] = _either([(made[why], ""), (st, "")]) if why in made else st

    def _arrive(self, st: State, how: str, step: str, run: _Run) -> State:
        """`st`, or a jump that comes in here."""
        jumps = run.came.get((how, step))
        if not jumps:
            return st
        return _either([(st, ""), *((s, why) for why, s in jumps.items())], st.ways)

    def reads(self, t: Task, p: str, st: State) -> None:
        """What a step reads as it opens."""
        if self.reporting and st.live:
            self.opened.setdefault(t.id, []).append(st)
        name = f"step '{t.id}'"
        for i, key in enumerate(t.show):
            if key in t.show_unfilled:  # issue 483: it says so
                continue
            self._say(st, key, join(p, "show", i), f"{name} shows", "", False)
        for attr, kind in (("from_field", FieldPerformer),
                           ("people_from_field", PeopleFromFieldPerformer)):  # fmt: skip
            if isinstance(t.performer, kind) and getattr(t.performer, "fallback", None) is None:
                fix = "Fill it on every path, or give the performer a fallback (a level or a role)"
                at = join(p, "performer", attr)
                self.who(t, st, getattr(t.performer, attr), at, f"{name} is assigned from", fix)
        if t.documents_from is not None:  # issue 557: empty, it asks for none
            at = join(p, "documents_from")
            self._needs(st, t.documents_from, at)
            self._say(st, t.documents_from, at, f"{name} takes its documents from", "", False)
        if isinstance(t.priority, PriorityRule):
            at = join(p, "priority.when")
            self.rule(st, t.priority.when, at, f"the priority rule of {name}")

    def task(self, t: Task, p: str, st: State, run: _Run) -> State:
        name = f"step '{t.id}'"
        came = st = self._arrive(st, "in", t.id, run)
        st = self._triggered(t, st, run)
        self.rule(st, t.skip_if, join(p, "skip_if"), f"the skip rule of {name}")
        skipped = self.assume(st, t.skip_if) if t.skip_if is not None else None
        st = self._arrive(self.assume(st, t.skip_if, False), "do", t.id, run)
        self.reads(t, p, st)
        slas = [t.sla, *(t.approval.sla_of(x) for x in t.approval.chain)] if t.approval else [t.sla]
        for sla in slas:
            if sla is not None and isinstance(sla.due, DueField):
                self._needs(st, sla.due.field, join(p, "sla"))
        opened, st = st, self.fill(st, t.form, name, p).forget({f"outcome:{t.id}"})
        if t.documents_from in self.types:  # issue 557: those the list names are required
            key, ways = t.documents_from, dict(st.ways)
            for o in self.doc.fields[key].options or []:
                named = FieldCondition(field=key, op="contains", value=o.id)
                ways[o.id] = {f"'{key}' doesn't name it": frozenset(self.facts(named, False))}
            st = replace(st, ways=ways)
        self.sent[t.id] = st
        ends: list[tuple[State, str]] = []
        chosen: dict[str, list[tuple[State, str]]] = {}
        pressed = [(o, st) for o in t.outcomes]
        if t.sla is not None and (late := t.sla.on_breach) is not None:  # issue 516: no form sent
            why = f"{name} passes its deadline"
            left = _either([(opened.forget({f"outcome:{t.id}"}), why)], {*opened.ways, *st.ways})
            pressed += [(o, left) for o in t.outcomes if late.outcome == o.id]
            if late.to is not None:
                self.jump(left, late.to, "do", name, "late", run)
            elif late.do == "end_stage":
                run.ends.append((self._ended(left, run.stage, "rejected"), why))
        for o, sent in pressed:
            took = self._result(sent, OutcomeRule, {"outcome": {"task": t.id, "is": o.id}})
            took = self._routed(t, p, took, run, o.id)
            if o.to is None:
                ends.append((took, ""))
                chosen.setdefault(o.id, []).append((took, ""))
            elif o.to == "@end":
                self._leaves(took, name, run)
            elif not o.to.startswith("@"):  # the others end the case
                self.jump(took, o.to, "in", name, f"'{o.label}'", run)
        if not t.outcomes:
            ends.append((self._routed(t, p, st, run, None), ""))
        # every button leads elsewhere: no case goes on, though the next steps may be jumped to
        st = _either(ends) if ends else replace(st, live=False)
        if t.approval is not None:
            st = self.approval(t, p, st, run)
        self.passed[t.id, None] = st
        reporting, self.reporting = self.reporting, False
        for button in [b for b in chosen if (t.id, b) in self.triggers]:
            took = _either(chosen[button])
            if t.approval is not None:
                took = self.approval(t, p, took, _Run(run.stage))
            self.passed[t.id, button] = took
        self.reporting = reporting
        ways = [(st, "")] if skipped is None else [(st, ""), (skipped, f"{name} is skipped")]
        if t.after and t.if_not_met == "skip":  # issue 548
            ways.append((came, f"{name} is skipped, as what it waits for can't happen"))
        return _either(ways) if len(ways) > 1 else st

    def _triggered(self, t: Task, st: State, run: _Run) -> State:
        """The case once a step's own triggers are met (issue 548), as `_ends` for a stage's: what
        was filled by then too. Nothing more where it may start without them."""
        by_key = {s.key: s for f in self.doc.flows if f.key == self.flow for s in f.stages}
        found = [(a.stage, self._past(a, st, t)) for a in sure_steps(t)]
        found += [(k, self.won[k]) for k in sure_stages(t) if k in self.won]
        ends = [
            x.forget(self.noisy - self._stage_writes(by_key[k])) for k, x in found if k in by_key
        ]
        return _together([st, *ends]) if ends else st

    def _leaves(self, st: State, name: str, run: _Run) -> None:
        """The case where a button or a route of `name` goes to `@end`."""
        over = (
            self._ended(st, run.stage, "completed"),
            f"stage '{run.stage}' ends early at {name}",
        )
        run.ends.append(over)
        run.won.append(over)

    def _routed(self, t: Task, p: str, st: State, run: _Run, button: str | None) -> State:
        """The jumps of the routes that follow `button` (issue 496; None: a step with none), and the
        case when none of them holds."""
        for i, r in enumerate(t.route):
            if r.outcome != button:
                continue
            at, name = join(p, "route", i, "when"), f"step '{t.id}'"
            self.rule(st, r.when, at, f"the rule of route '{r.label}' of {name}")
            if r.to == "@end":
                self._leaves(self.assume(st, r.when), name, run)
            elif not r.to.startswith("@"):  # the others end the case
                self.jump(self.assume(st, r.when), r.to, "in", name, f"'{r.label}'", run)
            st = self.assume(st, r.when, False)
        return st

    def approval(self, t: Task, p: str, st: State, run: _Run) -> State:
        assert t.approval is not None
        name = f"the approval of step '{t.id}'"
        back = t.approval.send_back_to or t.id
        for i, link in enumerate(t.approval.chain):
            at = join(p, "approval.chain", i)
            self.rule(st, link.when, join(at, "when"), f"the rule of approval {i + 1} of '{t.id}'")
            here, a = self.assume(st, link.when), link.approver
            fix = "Fill it on every path"
            if isinstance(a, FieldApprover):
                fix += (
                    ", or make it two approvals: this one `when` it is_set, a level's when it isn't"
                )
                self.who(t, here, a.from_field, join(at, "approver.from_field"),
                         f"{name} goes to the person in", fix)  # fmt: skip
            elif isinstance(a, ManagerApprover) and a.manager_of != "initiator":
                if a.fallback is not None:
                    fix += " (its fallback is for a person with no manager)"
                self.who(t, here, a.manager_of, join(at, "approver.manager_of"),
                         f"{name} goes to the manager of", fix)  # fmt: skip
            elif isinstance(a, RegionApprover):
                self.who(t, here, a.region_from, join(at, "approver.region_from"),
                         f"{name} goes to the region in", fix)  # fmt: skip
            for to in [back] if isinstance(back, str) else back:
                self.jump(here, to, "do", name, "sent back", run)
            if t.approval.allow_reject:
                on = t.approval.on_reject
                if isinstance(on, RejectTo):
                    self.jump(here, on.to, "do", name, "rejected", run)
                elif on == "end_stage":
                    why = f"stage '{run.stage}' ends early at step '{t.id}'"
                    run.ends.append((self._ended(here, run.stage, "rejected"), why))
            sla = t.approval.sla_of(link)
            if sla is not None and sla.on_breach is not None and sla.on_breach.do == "end_stage":
                why = f"the approval of step '{t.id}' passes its deadline"
                run.ends.append((self._ended(here, run.stage, "rejected"), why))
            if link.form is not None:  # issue 505: filled in with Approve, not by a deadline's
                sent = self.fill(here, link.form, f"approval {i + 1} of step '{t.id}'", p)
                late = sla is not None and sla.on_breach is not None and sla.on_breach.do
                why = f"approval {i + 1} of step '{t.id}' passes its deadline"
                here = _either([(sent, ""), (here, why)]) if late == "approve" else sent
                if link.when is None:
                    st = here
            if link.when is not None:
                st = _either([(here, ""), (self.assume(st, link.when, False), "")])
        return st

    # ── stages ──

    def _ended(self, st: State, stage: str, result: str) -> State:
        return self._result(st, StageRule, {"stage": stage, "is": result})

    def _result(self, st: State, kind: type[OutcomeRule | StageRule], rule: Any) -> State:
        """`st` once a step or a stage ended so: kept only where some rule asks."""
        new = facts(kind.model_validate(rule), True)
        return self._learn(st, new) if new[0].reads & self.asked else st

    def stage(self, s: Stage, p: str, st: State) -> State:
        st = st.forget({f"stage:{s.key}"})
        self.rule(st, s.run_if, join(p, "run_if"), f"the run_if of stage '{s.key}'")
        waits = s.if_not_met == "wait" and bool(s.after)
        # issue 483: someone may start a stage that waits although its rule doesn't hold
        runs = st if waits else self.assume(st, s.run_if)
        reporting, self.reporting = self.reporting, False
        at, run = join(p, "tasks"), _Run(s.key)
        for _ in range(ROUNDS):  # a jump back changes what the steps before it start from
            last, run = run, _Run(s.key, run.jumps)
            self.walk(s.tasks, at, runs, run)
            if run.jumps == last.jumps:
                break
        self.reporting = reporting
        run = _Run(s.key, run.jumps)
        done = self.walk(s.tasks, at, runs, run)
        ends = [(self._ended(done, s.key, "completed"), "")]
        self.won[s.key] = _either([*ends, *run.won]).forget(self.writes(s.cleanup))
        ends += run.ends
        within = runs.forget(self.writes(s.tasks))
        for i, w in enumerate(s.watch):
            fired = self.assume(within, w.when)
            if w.then.end_stage:
                why = f"watch '{w.key}' ends stage '{s.key}'"
                ends.append((self._ended(fired, s.key, "rejected"), why))
            if w.then.add_step is not None:
                self.task(w.then.add_step, join(p, "watch", i, "then.add_step"), fired, _Run(s.key))
        out = _either(ends)
        self.walk(s.cleanup, join(p, "cleanup"), out, _Run(s.key))
        if s.run_if is None or not skips_unruled(s):
            return out
        skipped = self._ended(self.assume(st, s.run_if, False), s.key, "skipped")
        return _either([(out, ""), (skipped, f"stage '{s.key}' is skipped")])

    def early(self, r: StartRule, start: State, before: Sequence[State]) -> State:
        """The case when `r` opens its stage (#394), at any moment while the stages in `before`
        still run: only the start form is sure to be sent, or what comes before the step it waits
        on. What one of those stages may empty may be empty already."""
        why = f"start rule '{r.key}' can open stage '{getattr(r.opens, 'stage', '')}' early"
        pending = [st for t in r.while_pending for st in self.opened.get(t, [])]
        sure = all(t in self.opened for t in r.while_pending)
        ends = pending if pending and sure else [start, *before]
        return self.assume(_either([(st, why) for st in ends]), r.when)

    def stages(
        self,
        stages: Sequence[Stage | SubflowUse],
        p: str,
        start: State,
        rules: Sequence[StartRule] = (),
    ) -> State:
        """The case once every one of `stages` is over. `rules`: the flow's own, for stages."""
        by_key = {s.key: (i, s) for i, s in enumerate(stages)}
        order = {k: set(after_keys(s.after)) & set(by_key) for k, (_, s) in by_key.items()}
        # issue 547: a stage of an `any` may still run, or go on, beside the one waiting for it
        sure = {
            k: set(after_keys(a for a in s.after if not isinstance(a, AnyTrigger))) & set(by_key)
            for k, (_, s) in by_key.items()
        }
        before = {k: ancestors(order, k) for k in order}
        early = {r.opens.stage: r for r in rules if isinstance(r.opens, OpensStage)}
        # as compiled: a stage a rule may open waits for none, nor do those after it for its own
        waits = {k: set() if k in early else deps for k, deps in sure.items()}
        ended = {k: ancestors(waits, k) for k in order}
        changes = {k: self._stage_writes(s) for k, (_, s) in by_key.items()}
        came: dict[str, State] = {}
        out: dict[str, State] = {}
        won: dict[str, State] = {}
        outer = self.noisy
        while ready := [k for k in by_key if k not in out and order[k] <= out.keys()]:
            for k in ready:  # none is ready in a cycle: the validator says so
                i, s = by_key[k]
                beside = [x for x in by_key if x != k and x not in ended[k] and k not in ended[x]]
                loud = frozenset[str]().union(*(changes[x] for x in beside))
                after = [x for x in beside if x not in before[k]]
                # a milestone's stage (#409) goes on: only what it started from is there
                ends = self._ends(s, came, out, won, failed=True)
                here = _together(ends) if ends else start
                stir = frozenset[str]().union(*(changes[x] for x in after))
                unmet = here.forget(stir)
                if ends and s.if_not_met not in ("start", "wait"):  # it opens only once all are met
                    here = _together(self._ends(s, came, out, won))
                came[k] = here.forget(stir)
                if k in early:
                    soon = self.early(early[k], start, [out[x] for x in by_key if x in before[k]])
                    came[k] = _either([(came[k], ""), (soon.forget(loud), "")])
                self.noisy = outer | loud
                if isinstance(s, Stage):
                    out[k] = self.stage(s, join(p, "stages", i), came[k])
                elif s.use in self.doc.subflows:
                    inner = self.doc.subflows[s.use].stages
                    out[k] = self.stages(inner, join("subflows", s.use), came[k])
                else:
                    out[k] = came[k]
                won[k] = self.won[k] if isinstance(s, Stage) else out[k]
                if s.if_not_met == "skip":
                    skipped = self._ended(unmet, k, "skipped")
                    out[k] = _either([(out[k], ""), (skipped, f"stage '{k}' is skipped")])
                self.noisy = outer
        last = [st for k, st in out.items() if not any(k in deps for deps in sure.values())]
        return _together(last) if last else start

    def flow_stages(
        self,
        stages: Sequence[Stage | SubflowUse],
        p: str,
        start: State,
        rules: Sequence[StartRule],
    ) -> None:
        """`stages` of a flow. A step may wait for one of a stage looked at after its own (issue
        548): first without reporting, until nothing more is known where each step goes on."""
        self.won = {}
        reporting, self.reporting = self.reporting, False
        for _ in [t for s in stages for t in waiting(s)]:  # each round settles one at least
            was = dict(self.passed), dict(self.won)
            self.stages(stages, p, start, rules)
            if was == (self.passed, self.won):
                break
        self.reporting = reporting
        self.stages(stages, p, start, rules)

    def _ends(
        self,
        s: Stage | SubflowUse,
        came: Mapping[str, State],
        out: Mapping[str, State],
        won: Mapping[str, State],
        *,
        failed: bool = False,
    ) -> list[State]:
        """The case at each entry of `s`'s `after`: once it is met; `failed`: also once it can't
        be. An `any` (issue 547) is met by whichever triggers are enough, and out of reach once too
        many of those that can fail did: only what each such way fills is there. A stage that isn't
        among these is behind the case (issue 530): it counts as met."""

        def over(x: Trigger) -> State:  # its step may not have gone on (issue 483)
            return (came if isinstance(x, StepRef) else out)[after_key(x)]

        found = []
        for a in s.after:
            if not isinstance(a, AnyTrigger):
                if after_key(a) in out:
                    found.append(over(a) if failed else self._met(a, came, out, won))
                continue
            known = [x for x in a.any if after_key(x) in out]
            each = [(after_words(x), self._met(x, came, out, won)) for x in known]
            need = a.at_least - (len(a.any) - len(known))
            if need <= 0:
                continue
            ways = list(itertools.combinations(each, need))
            if failed:
                lost = [(after_words(x), over(x)) for x in known if self.fails(s, x)]
                ways += itertools.combinations(lost, len(a.any) - a.at_least + 1)
            if ways:
                found.append(_either([
                    (_together([st for _, st in w]),
                     f"stage '{s.key}' starts after {' and '.join(x for x, _ in w)}")
                    for w in ways
                ]))  # fmt: skip
        return found

    def _met(
        self,
        entry: Trigger,
        came: Mapping[str, State],
        out: Mapping[str, State],
        won: Mapping[str, State],
    ) -> State:
        """The case once a trigger is met (issue 546). After a step: what was filled by then."""
        k = after_key(entry)
        if isinstance(entry, StepRef):
            if entry.needs == "ended":
                return came[k]
            return self._past(entry, came[k])
        return out[k] if getattr(entry, "needs", "success") == "ended" else won[k]

    def _past(self, ref: StepRef, came: State, waiter: Task | None = None) -> State:
        """The case once a step has gone on (issue 483): its stage hands over what it filled. A
        step after it may fill a field again, and leave it empty, before this is read; not one that
        comes only after `waiter`, a step that waits for it (issue 548)."""
        st = self.passed.get((ref.step, ref.outcome))
        stage = next((s for f in self.doc.flows if f.key == self.flow
                      for s in f.stages if s.key == ref.stage), None)  # fmt: skip
        items = list(stage_items(stage.tasks, "", Place(("",)))) if isinstance(stage, Stage) else []
        found = next(((p, w) for it, p, w in items if getattr(it, "id", None) == ref.step), None)
        if st is None or found is None or not isinstance(stage, Stage):
            return came
        at, place = found
        mine = next(((p, w) for it, p, w in items if it is waiter), None)
        later = [
            it
            for it, p, w in items
            if not isinstance(it, Parallel | Decision | ForEachBlock)
            and p != at
            and not comes_after(at, place, p, w)
            and not (mine and (it is waiter or comes_after(p, w, *mine)))
        ]
        later += [w.then.add_step for w in stage.watch if w.then.add_step is not None]
        st = st.forget(self.writes(later))
        ways = dict(st.ways)
        for t in later:
            if isinstance(t, Task) and t.id in self.sent:
                for k in self.writes([t]) & ways.keys():
                    ways[k] = {**self.sent[t.id].ways.get(k, {}), **ways[k]}
        return replace(st, ways=ways)

    def _stage_writes(self, s: Stage | SubflowUse) -> frozenset[str]:
        if isinstance(s, Stage):
            return self.writes([*s.tasks, *(t for t, _, _ in stage_tasks(s, ""))])
        sub = self.doc.subflows.get(s.use)
        return frozenset[str]().union(*(self._stage_writes(x) for x in (sub.stages if sub else [])))

    def run(self) -> None:
        self.reporting = True
        for fi, flow in enumerate(self.doc.flows):
            self.flow = flow.key
            start = self.fill(State({}), flow.start.form, "the start form")
            self.opened, self.passed, self.sent = {}, {}, {}
            self.flow_stages(flow.stages, join("flows", fi), start, flow.start_rules)
            for bi, b in enumerate(flow.broadcasts):
                self.reads(b.step, join("flows", fi, "broadcasts", bi, "step"), start)


def check(doc: WorkflowV1) -> tuple[list[Error], list[Error]]:
    """(errors, warnings): who does or approves a step comes from a field that may be empty; a
    rule or `show` reads one. `checks.missing_values: error` makes the warnings errors."""
    c = _Check(doc)
    c.run()
    strict = doc.checks.missing_values == "error"
    errors, warnings = [], []
    for path, (message, always) in c.found.items():
        (errors if always or strict else warnings).append(Error(path, message))
    return errors, warnings


def _tests(node: Any) -> Iterator[FieldLeaf]:
    """Every rule part on a field's value anywhere in a document."""
    if isinstance(node, FieldLeaf):
        yield node
    elif isinstance(node, BaseModel):
        yield from _tests([getattr(node, k) for k in type(node).model_fields])
    elif isinstance(node, dict | list):
        for x in node.values() if isinstance(node, dict) else node:
            yield from _tests(x)


class Placed:
    """Cases of a flow that start past some of its stages (issue 530): imported and sample ones."""

    def __init__(self, doc: WorkflowV1, flow_key: str) -> None:
        self.doc = doc
        self.flow = next(f for f in doc.flows if f.key == flow_key)
        self._types = {k: f.type for k, f in doc.fields.items()}
        self._today = today_in((doc.org.calendar or Calendar()).timezone)
        self._rules = list({f.key: f for leaf in _tests(doc) for f in facts(leaf, True)}.values())
        # what an empty field can change: who does a step, a list's items, a rule or a total
        self._counts = {
            k for k, t in self._types.items() if t in ("user", "select", "multi_select")
        }
        self._counts |= {k for f in self._rules for k in f.reads}
        for f in doc.fields.values():
            with suppress(formula.FormulaError):
                self._counts |= set().union(*formula.references(formula.parse(f.formula or "0")))
        self._found: dict[frozenset[Any], dict[str, list[str]]] = {}

    def without_holder(
        self, done: Collection[str], values: Mapping[str, Any]
    ) -> dict[str, list[str]]:
        """Each field the case doesn't hold that would leave a step still to come with nobody to do
        or approve it -> those steps' names. `done`: the flow's stages behind the case. A step with
        a fallback, one its values skip and a field a later form asks for in time aren't named. A
        rule on today is read as of today, the only day known: the case may get there later."""
        held, known = self._now(values)
        lacks = self._counts - held.keys()
        key = frozenset([("done", k) for k in done] + [("lacks", k) for k in lacks] + list(known))
        if key not in self._found:  # rows alike to every rule are looked at once
            self._found[key] = self._look(set(done), lacks, frozenset(known))
        return self._found[key]

    def _now(self, values: Mapping[str, Any]) -> tuple[dict[str, Any], set[Fact]]:
        """What a case holds, and what each rule part of the document says of it."""
        held = {k: v for k, v in values.items() if v not in (None, "", [])}
        known = set()
        for f in self._rules:
            with suppress(TypeError, ValueError):  # a value of the wrong type says nothing
                known.add(replace(f, holds=evaluate(f.cond, held, self._types, today=self._today)))
            known |= {is_empty(k) for k in f.reads if k not in held}
        return held, known

    def without_step(
        self, step: str, done: Collection[str], values: Mapping[str, Any]
    ) -> dict[str, list[str]]:
        """Issue 775: each field of the step that the case doesn't hold and something after it
        can't do without (a rule, or who does or approves a step) -> the names of the steps and
        stages that read it; `""`: the step's own button. As `without_holder` otherwise: `done`
        are the stages behind the case, and one a later form asks for in time isn't named."""
        held, known = self._now(values)
        at = join("flows", self.doc.flows.index(self.flow))
        ahead = [x for x in self.flow.stages if x.key not in done]
        names: dict[str, str] = {}  # of the steps and stages to come, by the checker's path
        subs = [(join("subflows", k), v.stages) for k, v in self.doc.subflows.items()]
        for base, stages in [(at, ahead), *subs]:
            for i, x in enumerate(stages):
                if isinstance(x, Stage):
                    here = join(base, "stages", i)
                    names[here] = x.name
                    names |= {p: t.name for t, p, _ in stage_tasks(x, here)}
                    steps = stage_items(x.tasks, join(here, "tasks"), Place(()))
                    names |= {p: t.name for t, p, _ in steps if isinstance(t, AUTOMATIC)}
        gone = next(
            t
            for x in ahead
            if isinstance(x, Stage)
            for t, _, _ in stage_tasks(x, "")
            if t.id == step
        )
        c = _Check(self.doc)
        facts_now = frozenset(known)
        empty: dict[str, Ways] = {
            k: {WENT_ON: facts_now} for k in c.writes([gone]) if k not in held
        }
        c.reporting, c.flow, c.gone = True, self.flow.key, (step, empty)
        start = State({k: {} for k in self._types if k not in empty}, facts_now)
        c.flow_stages(ahead, at, start, self.flow.start_rules)
        out: dict[str, list[str]] = {}
        for key, paths in c.needed.items():
            found = [max((n for n in names if p.startswith(n)), key=len) for p in paths]
            field = "" if key.startswith("outcome:") else key
            out[field] = list(dict.fromkeys(names[n] for n in found))
        return out

    def _look(self, done: set[str], lacks: set[str], known: Facts) -> dict[str, list[str]]:
        c = _Check(self.doc)
        c.reporting, c.flow = True, self.flow.key
        start = State({k: {CAME_WITHOUT: known} if k in lacks else {} for k in self._types}, known)
        ahead = [s for s in self.flow.stages if s.key not in done]
        at = join("flows", self.doc.flows.index(self.flow))
        c.flow_stages(ahead, at, start, self.flow.start_rules)
        return {k: list(names) for k, names in c.nobody.items()}


def missing_values(doc: WorkflowV1) -> list[Error]:
    """The warnings of `check`: advice, not errors."""
    return check(doc)[1]
