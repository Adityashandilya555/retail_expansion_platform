"""Values one step of a case may silently replace for another (issue 644), found while a client is
set up. Most such conflicts are a design problem: a field each, an order or a confirmation step
ends them.

**Who writes a value of a case**, and what is compared here:

- the form of a step, of an approver, of a watch's step or a cleanup: a person. Of two people the
  second is asked before replacing the first's answer, unless the field is `last_wins`;
- a connector's outputs, the event a step waits for, and a collecting rule table's `into`: nobody
  is asked, whoever wrote it before;
- a step sent to running cases (a broadcast): twice, if someone sends it twice;
- an item of a for-each: every item writes the one field the case has, and nobody is asked
  (`tasks.guarded_fields` leaves such steps out).

Not compared: a correction, missing details, an import and handing a step over, which a person
does on purpose, once, and which tell every running stage; and a linked case, which has values of
its own. An event nobody waits for saves nothing. A step that is sent back is done again with the
rules after it; a stage beside it that went by its value before is not found.

**What is found** (`Kind`): two that may be open at once, items of a for-each that share a field a
later rule reads, and a value that changes after a rule went by it. It holds up going live only
where a value is replaced without anyone being asked and a rule reads it; the rest is advice."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

from zm_schema import formula
from zm_schema.at_once import Step, _early, _Pairs
from zm_schema.errors import join
from zm_schema.models import (
    Broadcast,
    Decision,
    Flow,
    ForEachBlock,
    IntegrationStep,
    RuleStep,
    Stage,
    SubflowUse,
    Task,
    WaitStep,
    WorkflowV1,
)
from zm_schema.rules import rule_fills
from zm_schema.semantics import _condition_fields, comes_after

Kind = Literal["at_once", "items", "later"]
ASKS = "whoever submits second is asked before replacing the other's answer"
SHOWN = 3
"""How many rules a message names."""


@dataclass(frozen=True)
class Overwrite:
    kind: Kind
    path: str
    field: str
    message: str
    silent: bool
    """A value is replaced without anyone being asked, and a rule reads it."""


@dataclass(frozen=True)
class _Reader:
    """A rule that reads fields: `at` the step it belongs to, None as its stage starts."""

    stage: str
    at: Step | None
    fields: frozenset[str]
    words: str


def _quoted(text: Any) -> str:
    return f"'{text}'"


def _all(words: Sequence[str]) -> str:
    shown = list(dict.fromkeys(words))
    rest = len(shown) - SHOWN
    more = [f"{rest} more"] if rest > 0 else []
    parts = [*shown[:SHOWN], *more]
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


class _Finder(_Pairs):
    def __init__(self, doc: WorkflowV1, start: set[str]) -> None:
        super().__init__(doc)
        self.sets = {e.key: {s.field for s in e.sets} for e in doc.events}
        self.start = start
        """What the start form fills."""
        self.out: dict[tuple[str, ...], Overwrite] = {}
        self.reads: dict[str, list[str]] = {}
        """Field → every rule of the flow that reads it, in words."""
        self.pairs: list[tuple[Step, Step, str]] = []
        self.looped: set[str] = set()
        """The paths of the steps a for-each repeats."""

    # --- who writes what

    def writes(self, step: Any) -> dict[str, str]:
        """The fields a step fills, each with who does: a person, a connector, an event or a rule
        table."""
        keys: dict[str, str] = {}
        if isinstance(step, Task):
            forms = [self.doc.forms[k] for k in step.forms if k in self.doc.forms]
            keys = {c.field: "person" for f in forms for s in f.sections for r in s.rows for c in r}
        elif isinstance(step, IntegrationStep):
            keys = dict.fromkeys(step.integration.outputs.values(), "connector")
        elif isinstance(step, WaitStep):
            keys = dict.fromkeys(self.sets.get(step.wait.event or "", set()), "event")
        elif isinstance(step, RuleStep):
            keys = dict.fromkeys(rule_fills(self.doc.rules, step.rule), "rule table")
        return {
            k: how
            for k, how in keys.items()
            if (f := self.doc.fields.get(k)) is not None and f.type not in {"computed", "info"}
        }

    def silent(self, field: str, *hows: str) -> bool:
        """Whether one of these writers replaces another's value without asking anyone."""
        return self.doc.fields[field].on_conflict == "last_wins" or set(hows) != {"person"}

    # --- the rules that read

    def behind(self, fields: Iterable[str]) -> frozenset[str]:
        """`fields`, and what the formulas of those computed are worked out from."""
        found: set[str] = set()
        ahead = list(fields)
        while ahead:
            if (key := ahead.pop()) in found:
                continue
            found.add(key)
            f = self.doc.fields.get(key)
            if f is not None and f.type == "computed" and f.formula:
                with suppress(formula.FormulaError):
                    ahead += set[str]().union(*formula.references(formula.parse(f.formula)))
        return frozenset(found)

    def rules_of(self, item: Any) -> Iterator[tuple[set[str], str]]:
        if isinstance(item, Task):
            name = _quoted(item.name)
            if item.skip_if is not None:
                yield _condition_fields(item.skip_if), f"the skip rule of {name}"
            for route in item.route:
                yield _condition_fields(route.when), f"a route of {name}"
            for link in item.approval.chain if item.approval else ():
                if link.when is not None:
                    yield _condition_fields(link.when), f"an approval of {name}"
        elif isinstance(item, Decision):
            for branch in item.branches:
                yield _condition_fields(branch.when), f"the branches of {_quoted(item.key)}"
        elif isinstance(item, ForEachBlock) and item.until is not None:
            yield _condition_fields(item.until), f"the end of the loop {_quoted(item.key)}"
        elif isinstance(item, RuleStep) and item.rule in self.doc.rules:
            table = self.doc.rules[item.rule]
            yield set(table.inputs), f"rule table {_quoted(table.name)}"

    def readers(
        self, entries: Sequence[Stage | SubflowUse], steps: Mapping[str, list[Step]]
    ) -> list[_Reader]:
        found: list[_Reader] = []
        for s in entries:
            if s.run_if is not None:
                words = f"the condition of stage {_quoted(getattr(s, 'name', s.key))}"
                found.append(_Reader(s.key, None, self.behind(_condition_fields(s.run_if)), words))
            if not isinstance(s, Stage):
                continue
            for step in steps[s.key]:
                for fields, words in self.rules_of(step[0]):
                    found.append(_Reader(s.key, step, self.behind(fields), words))
        return found

    # --- the kinds

    def clash(self, a: Step, b: Step) -> None:
        for field in self.writes(a[0]).keys() & self.writes(b[0]).keys():
            self.pairs.append((a, b, field))

    def stages(
        self,
        entries: Sequence[Stage | SubflowUse],
        p: str,
        early: set[str],
        broadcasts: Sequence[Broadcast] = (),
    ) -> list[Step]:
        found = super().stages(entries, p, early, broadcasts)
        steps, _ = self.laid_once
        before = self.before(entries, steps, early)
        every = [x for found_ in steps.values() for x in found_]
        loops = tuple(f"{path}." for item, path, _ in every if isinstance(item, ForEachBlock))
        self.looped |= {path for _, path, _ in every if path.startswith(loops)}
        readers = self.readers(entries, steps)
        watched = [
            (self.behind(_condition_fields(w.when)), f"the watch {_quoted(w.key)}")
            for s in entries if isinstance(s, Stage) for w in s.watch
        ]  # fmt: skip
        for fields, words in [*((r.fields, r.words) for r in readers), *watched]:
            for field in fields:
                self.reads.setdefault(field, []).append(words)
        for s in entries:
            if isinstance(s, Stage):
                self.items(s.key, steps[s.key], readers, before)
        self.later(steps, readers, before)
        return found

    def laid(self, *args: Any, **kw: Any) -> Any:
        """Kept: `stages` lays its entries out, a sub-flow's first, then compares them."""
        self.laid_once = super().laid(*args, **kw)
        return self.laid_once

    def settled(self, r: _Reader, stage: str, step: Step, before: Mapping[Any, Any]) -> bool:
        """Whether `step` was over for sure, or is `r`'s own, when the rule is read."""
        if r.at is None:
            own = {(r.stage, x) for (k, x) in before if k == r.stage}
            return any((stage, step[1]) in before[at] for at in own)
        same = stage == r.stage and (
            step[1] == r.at[1] or comes_after(r.at[1], r.at[2], step[1], step[2])
        )
        return same or (stage, step[1]) in before[(r.stage, r.at[1])]

    def ahead(self, r: _Reader, stage: str, step: Step, before: Mapping[Any, Any]) -> bool:
        """Whether `step` opens only after the rule was read."""
        if stage == r.stage:
            if r.at is None:
                return True
            # a decision is read before its branches; a loop's end, after each item
            inside = isinstance(r.at[0], Decision) and step[1].startswith(f"{r.at[1]}.")
            return inside or comes_after(step[1], step[2], r.at[1], r.at[2])
        done = before.get((stage, step[1]), set())
        if r.at is None:
            return any(k == r.stage for k, _ in done)
        return (r.stage, r.at[1]) in done

    def items(
        self, key: str, steps: list[Step], readers: list[_Reader], before: Mapping[Any, Any]
    ) -> None:
        """A for-each whose items all fill the case's one field, with a rule after it."""
        for block, path, place in steps:
            if not isinstance(block, ForEachBlock):
                continue
            for step in (x for x in steps if x[1].startswith(f"{path}.")):
                for field in self.writes(step[0]):
                    rules = [
                        r.words for r in readers
                        if field in r.fields and not (r.at and r.at[1].startswith(f"{path}."))
                        and (
                            (r.at is not None and r.stage == key
                             and comes_after(r.at[1], r.at[2], path, place))
                            or (r.stage != key and self.settled(r, key, step, before))
                        )
                    ]  # fmt: skip
                    if not rules:
                        continue
                    self.add(
                        "items", step[1], field, True,
                        f"every item of {_quoted(block.key)} fills '{field}' in"
                        f" {_quoted(step[0].id)}: each replaces the one before without asking, so"
                        f" {_all(rules)} goes by the last one only. Collect them in a line_items"
                        " column (add_field), or count them with a rule table (set_rule_table)",
                    )  # fmt: skip

    def later(
        self,
        steps: Mapping[str, list[Step]],
        readers: list[_Reader],
        before: Mapping[Any, Any],
    ) -> None:
        """A value a rule went by, which a later step may change: the rule isn't run again."""
        writers = [(k, x, self.writes(x[0])) for k, found in steps.items() for x in found]
        for stage, step, fields in writers:
            for field in fields:
                rules = [
                    r.words for r in readers
                    if field in r.fields
                    and self.ahead(r, stage, step, before)
                    and (field in self.start or any(
                        field in had and self.settled(r, k, x, before) for k, x, had in writers
                        if x is not step))
                ]  # fmt: skip
                if rules:
                    verb = "aren't" if len(set(rules)) > 1 else "isn't"
                    self.add(
                        "later", step[1], field, False,
                        f"{_quoted(step[0].id)} may change '{field}' after {_all(rules)} went by"
                        f" it, which {verb} run again. Move the rule after it, confirm the value in"
                        " a step before the rule (add_task), or show it there without asking for it"
                        " again (set_show)",
                    )  # fmt: skip

    def add(
        self, kind: Kind, path: str, field: str, silent: bool, message: str, other: str = ""
    ) -> None:
        """`other`: where the other writer is, so that one conflict never hides the next."""
        key = (kind, path, field, other)
        self.out.setdefault(key, Overwrite(kind, path, field, message, silent))

    def at_once(self) -> None:
        """Once every rule is known: those that may be open at once."""
        for (one, there, _), (two, path, _), field in self.pairs:
            hows = tuple(
                "loop" if at in self.looped and how == "person" else how
                for at, how in ((there, self.writes(one)[field]), (path, self.writes(two)[field]))
            )
            rules = self.reads.get(field, [])
            quiet = self.silent(field, *hows)
            if not rules and (one is two or (quiet and set(hows) == {"person"})):
                continue  # sent twice, or last_wins, and nothing decides on it: as it was meant
            who = f"'{one.id}' and '{two.id}'" if one.id != two.id else f"'{one.id}', used twice,"
            if one is two:
                who = f"'{one.id}', sent twice,"
            other = next((h for h in hows if h != "person"), None)
            if other is not None:
                by = {"event": "an event", "loop": "an item of a for-each"}.get(other, f"a {other}")
                today = f"{by} replaces the other's value without asking"
            else:
                today = "the last one's stands, and nobody is asked" if quiet else ASKS
            read = f". {_all(rules).capitalize()} may go by either" if rules else ""
            ways = "Give each step a field of its own (add_field, arrange_form)"
            if other is not None or one is two:
                ways += ", or have one wait for the other (set_after)"
            elif quiet:
                ways += ", or set the field's on_conflict to refuse (update_field)"
            else:
                ways += (
                    ", have one wait for the other (set_after)"
                    + (", add a step that confirms it before the rule (add_task)" if rules else "")
                    + ", or set the field's on_conflict to last_wins"
                )
            self.add(
                "at_once", path, field, quiet and bool(rules),
                f"{who} may be open at once and both fill '{field}': {today}{read}. {ways}",
                there,
            )  # fmt: skip


def _finder(doc: WorkflowV1, flow: Flow, p: str) -> _Finder:
    """One flow read: what its steps write and its rules read."""
    form = doc.forms.get(flow.start.form) if flow.start.form else None
    start = {c.field for s in (form.sections if form else ()) for r in s.rows for c in r}
    finder = _Finder(doc, start)
    finder.stages(flow.stages, p, _early(flow), flow.broadcasts)
    finder.cleanups(flow.stages, p)
    steps = finder.laid_once[0] if hasattr(finder, "laid_once") else {}
    for step in {x[1]: x for each in steps.values() for x in each}.values():
        if step[1].startswith(f"{p}.broadcasts["):
            finder.clash(step, step)
    for fields, words in (
        *((_condition_fields(w.when), f"the watch {_quoted(w.key)}") for w in flow.watch),
        *((_condition_fields(x.when), f"the start rule {_quoted(x.label)}")
          for x in flow.start_rules if x.when is not None),
    ):  # fmt: skip
        for field in finder.behind(fields):
            finder.reads.setdefault(field, []).append(words)
    return finder


def rules_reading(doc: WorkflowV1, flow: Flow) -> dict[str, list[str]]:
    """Field → the rules of `flow` that read it, in words."""
    found = _finder(doc, flow, join("flows", doc.flows.index(flow)))
    return {field: list(dict.fromkeys(words)) for field, words in found.reads.items()}


def overwrites(doc: WorkflowV1) -> list[Overwrite]:
    """Every value of the draft one step may replace for another, by flow, in the draft's order of
    paths; those of a sub-flow once."""
    found: dict[tuple[str, ...], Overwrite] = {}
    for fi, flow in enumerate(doc.flows):
        finder = _finder(doc, flow, join("flows", fi))
        finder.at_once()
        for key, one in finder.out.items():
            found.setdefault(key, one)
    return sorted(found.values(), key=lambda o: (o.path, o.field, o.kind))
