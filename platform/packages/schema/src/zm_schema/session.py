"""The guided setup session (issue 229): five short rounds in order, and what is still to be asked.

`session(doc)` reads it all from the saved draft, so a session that is refreshed, or started again
by another assistant, goes on from the first round that isn't settled. A round is settled once each
of its questions has an answer under its id and none of its items is `open`; it opens when the
rounds before it are settled, and an answer may always be changed. A saved item keeps the `part` it
was saved with, from before there were rounds too: `round_of` says which round that is (issue 742).
An `open` item with an answer was said and not agreed (issue 689): its question is asked with those
words, also in a round to come.

Two kinds of brief exist. One of the session has the central object's questions by id (the blank
template ships them as `example`): each part's questions count. An older one, or a template's, has
items of its own ids and part names: a part is settled when it has any and none is open.

The steps are settled one department at a time: one row for each, filled with what the draft does
today, so one yes settles them and changes nothing. Words are asked for only where the draft can't
decide (`_undecided`): what happens to a step when the one it waits for is skipped or rejected, and
whether a no may stop what another department is doing meanwhile."""

import hashlib
import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from zm_schema import step_table
from zm_schema.at_once import Step, _early, _Pairs
from zm_schema.models import (
    AnyTrigger,
    Approval,
    Flow,
    IntegrationStep,
    LevelPerformer,
    NotMetReject,
    RejectTo,
    RuleStep,
    Stage,
    StartCaseStep,
    StepRef,
    SubflowUse,
    Task,
    TimeoutTo,
    WaitStep,
    WorkflowV1,
    after_key,
    after_triggers,
)
from zm_schema.reach import CLOSE, END, Guard, Node, _Graph, _Reach, _Sets, _walk
from zm_schema.semantics import breaches, filled_in
from zm_schema.subflows import flat_stage_models

Doc = Mapping[str, Any]
SETTLED = ("answered", "default", "not_needed", "later")


@dataclass(frozen=True)
class Question:
    id: str
    """The brief item that holds its answer."""
    part: str
    ask: str
    default: str
    """What to offer: a yes settles it."""
    needed: bool = False
    """Compulsory: an answer in words, never `not_needed` or `later`."""
    said: str = ""
    """The owner's words on it so far, which nobody agreed to yet (issue 689)."""
    round: str = ""
    """The round it is asked in, where that isn't its part's (`PART_ROUND`)."""
    rows: tuple[Mapping[str, Any], ...] = ()
    """A department's steps as the draft has them: show them as a table, one yes settles all."""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "part": self.part, "ask": self.ask}
        out |= {"default": self.default}
        out |= {"compulsory": True} if self.needed else {}
        out |= {"rows": [dict(r) for r in self.rows]} if self.rows else {}
        return out | ({"said": self.said} if self.said else {})


PARTS: dict[str, str] = {
    "central_object": "Central object",
    "associated_objects": "Associated objects",
    "organisation": "Organisation and people",
    "tasks": "Tasks and what starts them",
    "approvals": "Conditional approvals",
    "roles": "Managerial roles",
    "deadlines": "Deadlines",
    "pages": "Pages",
}
"""The parts a brief's item may have, with their titles."""

ROUNDS: dict[str, str] = {
    "people": "The thing and the people",
    "way": "The way through",
    "steps": "The steps, one department at a time",
    "exceptions": "When it doesn't go to plan",
    "screens": "Screens",
}
"""The rounds in the order they are settled, with their titles."""

PART_ROUND: dict[str, str] = {
    "central_object": "people",
    "associated_objects": "people",
    "organisation": "people",
    "roles": "people",
    "tasks": "steps",
    "approvals": "steps",
    "deadlines": "exceptions",
    "pages": "screens",
}
FIGURE = "figure_"
"""What the id of a figure the owner wants begins with; its `refs` name the fields it adds up."""
TOLD = "told_case"
"""The owner's yes to one case told from start to end, kept with the process it was told of."""

OLDER: dict[str, str] = {
    "objects": "central_object",
    "actors": "organisation",
    "lifecycle": "tasks",
    "steps": "tasks",
    "data": "tasks",
    "repeats": "tasks",
    "automation": "tasks",
    "exits": "tasks",
    "conditions": "approvals",
    "time": "deadlines",
    "telling": "deadlines",
    "views": "pages",
}
"""The part names from before the session (#352), each with the part it belongs to."""

QUESTIONS: tuple[Question, ...] = (
    Question(
        "central_name",
        "central_object",
        "What is one case about, and what do you call one and many of them (Site and Sites,"
        " Vendor and Vendors)? How should its code look?",
        "The thing your own words name most, coded with its first letters and four digits.",
        needed=True,
    ),
    Question(
        "central_start",
        "central_object",
        "Which details are filled in when a case is started, and which one names it in lists?",
        "Its name only; every other detail is asked by the step that needs it.",
        needed=True,
    ),
    Question(
        "central_unique",
        "central_object",
        "Which of its details may no two cases share (a site's CA code, a GSTIN, an address and"
        " city together)?",
        "None: the case code is unique by itself.",
        needed=True,
    ),
    Question(
        "associated_objects",
        "associated_objects",
        "Which other things with a life of their own belong to it (a vendor, a purchase order, a"
        " contract)? For each: its own cases now, or in a later release?",
        "None now: they are fields and documents of the case.",
    ),
    Question(
        "org_departments",
        "organisation",
        "Which departments work on a case, and what are each one's levels, the most junior first?",
        "One level for a department you give none.",
        needed=True,
    ),
    Question(
        "org_starters",
        "organisation",
        "Which department and level start a case?",
        "The lowest level of the first department, and those above it.",
        needed=True,
    ),
    Question(
        "org_people",
        "organisation",
        "Who works at each level: their names and work emails?",
        "Later: your admin adds them on People.",
    ),
    Question(
        "way_normal",
        "tasks",
        "Tell me one normal case from its start to its end: who does what, in which order?",
        "The steps as the draft has them.",
        round="way",
    ),
    Question(
        "approvals_who",
        "approvals",
        "Does anyone approve a step besides those in the tables, and in which order?",
        "No approvals besides those you named.",
    ),
    Question(
        "approvals_when",
        "approvals",
        "Which approvals are needed only sometimes: from which amount, for which region or kind?",
        "Each approval is always needed.",
    ),
    Question(
        "approvals_reject",
        "approvals",
        "When an approver says no: does the case close, does only that stage end, or does it go"
        " back to a step?",
        "The case closes; Send back returns it to the step it came from.",
        round="exceptions",
    ),
    Question(
        "roles_named",
        "roles",
        "Which people act by position and not by level (a CFO, a Legal Head), and for what?",
        "None: levels are enough.",
    ),
    Question(
        "roles_oversee",
        "roles",
        "Who may withdraw a case, put it on hold, close it,"
        " or give someone's task to another person?",
        "Nobody withdraws, holds or closes a case; the level above reassigns, with a reason.",
        round="exceptions",
    ),
    Question(
        "roles_repair",
        "roles",
        "When a case went wrong, who of yours may move it to another stage, skip one or open a"
        " finished one again?",
        "Nobody of yours: ask us, and we do it.",
        round="exceptions",
    ),
    Question(
        "deadlines_late",
        "deadlines",
        "When a step is late, who is reminded, who takes over and after how long? Does an approver"
        " of a chain have a time of their own? Where the level above takes over: who does when the"
        " step is with a department's highest level already (a role, a level, or the manager of"
        " whoever has it)?",
        "Only the person who has it sees it is late.",
    ),
    Question(
        "deadlines_more_time",
        "deadlines",
        "When someone needs more time for a step, who may give it, and up to how many days? Who"
        " decides beyond that, and who while a case is on hold?",
        "Whoever may reassign the step gives it, with a reason and no limit; client admins while a"
        " case is on hold.",
    ),
    Question(
        "deadlines_told",
        "deadlines",
        "Who else is told of what happens to a case?",
        "The usual notifications.",
    ),
    Question(
        "pages_statuses",
        "pages",
        "Which words say where a case stands (Site found, Agreement signed, Open)?",
        "None: a case shows as open or completed, with its stage.",
    ),
    Question(
        "pages_departments",
        "pages",
        "Which list and which columns does each department need?",
        "A list of all cases, the case's page, and a page for each department that owns a stage.",
    ),
    Question(
        "pages_home",
        "pages",
        "Which three or four figures should people see first (open cases, total rent agreed)? For"
        " one of a month: of the cases started in it, or of those finished in it?",
        "Open cases, cases waiting for me, completed this month, and overdue ones.",
        round="way",
    ),
)
"""The questions that don't depend on the draft; the steps have one for each department, and one
for each thing the draft can't decide. Their ids never change: saved answers are kept under them."""

ADDED = ("roles_repair", "pages_statuses")
"""Questions of issue 742, which a setup that was finished before it isn't asked any more."""
ANSWERS: dict[str, str] = {
    "flow_exits": "roles_oversee",
    "repair_by": "roles_repair",
    "flow_statuses": "pages_statuses",
    "flow_list_page": "pages_departments",
    "flow_case_page": "pages_departments",
    "department_page": "pages_departments",
    "feature_place": "pages_departments",
    "home_hero": "pages_home",
    "deadline_nobody": "deadlines_late",
    "approver_holder": "org_departments",
    "policy_reach": "roles_oversee",
}
"""Each thing `coverage` may find missing from a new client's draft, with the question that settles
it (issue 742): nothing is reported that nobody was asked."""
NONE_SAID = ("flow_exits", "repair_by", "flow_statuses")
"""Those whose default is to have none: once that is agreed, having none isn't missing."""

OBJECT = tuple(q.id for q in QUESTIONS if q.part == "central_object")


@dataclass(frozen=True)
class Session:
    settled: Mapping[str, bool]
    """Every round, in order."""
    ask: tuple[Question, ...]
    """What the open round still has to ask, all in one message; of the steps, one department's."""
    guided: bool
    """The brief is one of the session, and not an older one or a template's."""
    figures: tuple[str, ...] = ()
    """The figures the owner wants whose number no form collects."""

    @property
    def part(self) -> str | None:
        """The open round: the first that isn't settled; None once all are."""
        return next((p for p, done in self.settled.items() if not done), None)

    def as_dict(self) -> dict[str, Any]:
        at = self.part
        parts = [
            {
                "part": p,
                "title": ROUNDS[p],
                "state": "settled" if done else "open" if p == at else "waiting",
            }
            for p, done in self.settled.items()
        ]
        out = {"part": at, "ask": [q.as_dict() for q in self.ask], "parts": parts}
        return out | ({"figures": list(self.figures)} if self.figures else {})


def session(doc: Doc) -> Session:
    items = items_of(doc)
    guided = any(i in items for i in OBJECT)
    settled, ask = {}, None
    for part in ROUNDS:
        left = [q for q in _questions(doc, items, part) if not _answered(q, items.get(q.id))]
        own = [i for i in items.values() if round_of(i) == part]
        waiting = [i for i in own if i.get("state", "open") == "open"]
        # no brief from before the rounds has anything of the second
        settled[part] = not waiting and (not left if guided else bool(own) or part == "way")
        if not settled[part] and ask is None:
            ask = left
    # asked already: in the words it was asked in
    opened = {k: i for k, i in items.items() if i.get("state") == "open"}
    asked = tuple(_heard(q, opened.get(q.id, {})) for q in ask or ())
    return Session(settled, asked, guided, tuple(figures(doc)))


def _heard(q: Question, item: Mapping[str, Any]) -> Question:
    """`q` in the words it was asked in, with what the owner said to it."""
    said = str(item.get("answer") or "").strip()
    return replace(q, ask=str(item.get("ask") or q.ask), said=said)


def object_unsettled(doc: Doc) -> list[str]:
    """The central object's questions the brief holds and nobody has answered. A brief without
    them (a template's, one from before the session) has none."""
    items = items_of(doc)
    return [
        q.id
        for q in QUESTIONS
        if q.part == "central_object" and q.id in items and not _answered(q, items[q.id])
    ]


def items_of(doc: Doc) -> dict[str, Mapping[str, Any]]:
    brief = doc.get("brief")
    items = brief.get("items") if isinstance(brief, Mapping) else None
    return {
        i["id"]: i
        for i in (items if isinstance(items, list) else [])
        if isinstance(i, Mapping) and isinstance(i.get("id"), str)
    }


def part_of(item: Mapping[str, Any]) -> str | None:
    part = item.get("part")
    return OLDER.get(part, part) if isinstance(part, str) else None


_ROUND = {q.id: q.round or PART_ROUND[q.part] for q in QUESTIONS}


def round_of(item: Mapping[str, Any]) -> str | None:
    """The round an item belongs to: its question's, a figure's, or else its part's."""
    key = str(item.get("id"))
    if key.startswith(FIGURE):
        return "way"
    return _ROUND.get(key) or PART_ROUND.get(part_of(item) or "")


def none_said(doc: Doc, rule: str) -> bool:
    """Whether the owner agreed to have none of what `rule` misses."""
    item = items_of(doc).get(ANSWERS[rule], {}) if rule in NONE_SAID else {}
    return item.get("state") in ("default", "not_needed")


def figures(doc: Doc) -> Iterator[str]:
    """Each figure the owner wants whose number nothing in the draft collects."""
    wanted = [
        (key, item)
        for key, item in items_of(doc).items()
        if key.startswith(FIGURE) and item.get("state") not in ("not_needed", "later")
    ]
    if not wanted:
        return
    try:
        wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
        filled = set().union(*(filled_in(wf, flow) for flow in wf.flows))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return  # nothing can be said of a draft that can't be read
    fields = wf.fields
    for key, item in wanted:
        refs = item.get("refs")
        found = (re.match(r"/?fields[./](\w+)", str(r)) for r in (refs or []))
        for name in dict.fromkeys(m[1] for m in found if m):
            computed = name in fields and fields[name].type == "computed"
            if not computed and name not in filled:
                said = " ".join(str(item.get("answer") or item.get("ask") or key).split())[:120]
                yield f"The figure '{said}' needs '{name}', which no form asks for"


def _answered(q: Question, item: Mapping[str, Any] | None) -> bool:
    if item is None or item.get("state") not in SETTLED:
        return False
    if not q.needed:
        return True
    return item["state"] in ("answered", "default") and bool(str(item.get("answer") or "").strip())


def _questions(doc: Doc, items: Mapping[str, Any], part: str) -> list[Question]:
    mine = [q for q in QUESTIONS if _ROUND[q.id] == part]
    before = "way_normal" not in items and any(
        k.startswith(("tasks_", "step_")) and i.get("state") in SETTLED for k, i in items.items()
    )
    if before:  # the steps were told already, in a setup from before the rounds
        done = (q for q in QUESTIONS if q.id not in (*ADDED, "way_normal"))
        over = all(_answered(q, items.get(q.id)) for q in done)
        mine = [q for q in mine if q.id != "way_normal" and not (over and q.id in ADDED)]
    if part != "steps":
        return mine
    # one department at a time: the first with something left
    for found in _departments(doc):
        if not all(_answered(q, items.get(q.id)) for q in found):
            return found
    return mine


def _id(kind: str, key: str) -> str:
    """The brief item's id: `<kind>_<key>`, or where that is no `Id` (a hyphen, over 64
    characters), as much of it as fits and a fingerprint of the key."""
    whole = f"{kind}_{key}"
    if re.fullmatch(r"[A-Za-z0-9_]{1,64}", whole):
        return whole
    mark = hashlib.sha256(key.encode()).hexdigest()[:10]
    return f"{re.sub('[^A-Za-z0-9_]', '_', whole)[:53]}_{mark}"


def _departments(doc: Doc) -> Iterator[list[Question]]:
    """Each department's steps as one question, and then what the draft can't decide of them."""
    rows, open_ = _table(doc)
    org = doc.get("org")
    departments = org.get("departments") if isinstance(org, Mapping) else None
    for dept in departments if isinstance(departments, list) else []:
        key = dept.get("key") if isinstance(dept, Mapping) else None
        if not isinstance(key, str):
            continue
        name, mine = dept.get("name") or key, tuple(rows.get(key, ()))
        table = Question(
            _id("tasks", key),
            "tasks",
            f"Is each of {name}'s steps right: who does it, what it waits for, what is filled in"
            " and uploaded, who approves it and from which amount, how long it may take, and what"
            " a no does?",
            "Yes, as the table has them.",
            rows=mine,
        )
        nothing = Question(
            table.id,
            "tasks",
            f"What does {name} do for a case, step by step: who does each step, what do they fill"
            " in or upload, and what must be done before it can start?",
            "Nothing of its own: it only approves.",
        )
        yield [table if mine else nothing, *open_.get(key, ())]


# --- the steps -------------------------------------------------------------------------------

Table = tuple[dict[str, list[Mapping[str, Any]]], dict[str, list[Question]]]


def _table(doc: Doc) -> Table:
    """By department: its steps' rows, and the questions of those the draft can't decide. Nothing
    while the draft can't be read."""
    try:
        wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
        plain = wf.model_dump(mode="json", by_alias=True, exclude_unset=True)
        rows: dict[str, list[Mapping[str, Any]]] = {}
        open_: dict[str, list[Question]] = {}
        seen: set[str] = set()
        for flow in wf.flows:
            around, left = _Around(wf, flow), _undecided(wf, flow)
            for stage in around.stages.values():
                for step in _walk(stage.tasks):
                    if isinstance(step, RuleStep) or step.id in seen:
                        continue
                    seen.add(step.id)  # a sub-flow's steps once
                    dept = _department(stage, step)
                    rows.setdefault(dept, []).append(around.row(plain, stage, step))
                    if step.id in left:
                        q = around._question(stage, step)
                        more = left[step.id]
                        ask = " ".join([*([q.ask] if None in more else []), *filter(None, more)])
                        if None not in more:
                            q = replace(q, default="Yes: that work stops with the case.")
                        open_.setdefault(dept, []).append(replace(q, ask=ask))
        return rows, open_
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return {}, {}


def _department(stage: Stage, step: Any) -> str:
    """Whose table a step is in: its doer's, or its stage's where a role, a field or a system does
    it."""
    by = step.performer if isinstance(step, Task) else None
    return by.department if isinstance(by, LevelPerformer) else stage.department


def _undecided(wf: WorkflowV1, flow: Flow) -> dict[str, list[str | None]]:
    """The steps of `flow` to ask about in words: None, what happens when what it waits for is
    skipped or rejected; or the question a no that stops other departments' work needs."""
    out: dict[str, list[str | None]] = {}
    reach = _Reach(wf)
    flows = [flow, *(wf.subflows[s.use] for s in flow.stages if isinstance(s, SubflowUse))]
    for entry in [s for f in flows for s in f.stages]:
        stages = wf.subflows[entry.use].stages if isinstance(entry, SubflowUse) else [entry]
        steps = [s for st in stages for s in _walk(st.tasks) if not isinstance(s, RuleStep)]
        waits = [(entry, steps[0].id)] if steps else []
        waits += [(s, s.id) for s in steps if isinstance(s, Task) and s.after]
        for one, step in waits:
            if one.if_not_met is None and any(reach.fails(one, a) for a in one.after):
                out.setdefault(step, []).append(None)
    for step, others in _stopped(wf, flow).items():
        names = {d.key: d.name for d in wf.org.departments}
        who = " and ".join(names.get(d, d) for d in others)
        out.setdefault(step.id, []).append(
            f"A no at '{step.name}' ends the whole case, also while {who} still works on it. Should"
            " it, or should it end only its own stage?"
        )
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


class _Beside(_Pairs):
    """Who may be at work while a step is open."""

    def __init__(self, doc: WorkflowV1) -> None:
        super().__init__(doc)
        self.beside: list[tuple[Step, Step]] = []

    def clash(self, a: Step, b: Step) -> None:
        self.beside.append((a, b))


class _Ended:
    """A task by its id: models can't be a dict's key."""

    def __init__(self, task: Task) -> None:
        self.id, self.name = task.id, task.name


def _stopped(wf: WorkflowV1, flow: Flow) -> dict[_Ended, list[str]]:
    """Each step whose no ends the case, with the other departments that may be at work then."""
    found = _Beside(wf)
    found.stages(flow.stages, "flows", _early(flow))
    of = {
        s.id: _department(stage, s)
        for stage in flat_stage_models(wf, flow)
        for s in [*_walk(stage.tasks), *(w.then.add_step for w in stage.watch)]
        if isinstance(s, Task)
    }
    out: dict[str, tuple[_Ended, dict[str, None]]] = {}
    for a, b in found.beside:
        for (mine, _, _), (other, _, _) in ((a, b), (b, a)):
            if not isinstance(mine, Task) or not isinstance(other, Task) or not _ends_case(mine):
                continue
            own, theirs = of.get(mine.id), of.get(other.id)  # a broadcast's step is in no stage
            if own is not None and theirs is not None and own != theirs:
                out.setdefault(mine.id, (_Ended(mine), {}))[1][theirs] = None
    return {task: list(others) for task, others in out.values()}


def _ends_case(task: Task) -> bool:
    """By a person's no: an approval's reject or a button, not a deadline or a rule."""
    approval = task.approval
    if approval is not None and approval.allow_reject:
        if approval.on_reject in ("reject_case", "close_case"):
            return True
    return any(o.to in ("@reject", "@close") for o in task.outcomes)


@dataclass(frozen=True)
class _Before:
    """A step another one waits for."""

    step: Any
    stage: Stage
    alone: bool = False
    """The stage waits for this step only, not for the whole stage it is in."""
    outcome: str | None = None
    """The button it must be answered with."""


@dataclass(frozen=True)
class _Way:
    """What starts a step: all of `parts` (lanes, the stages before), or else any one of them
    (branches, buttons). None there: nothing before the step is needed."""

    parts: tuple["_Before | _Way | None", ...]
    every: bool
    maybe: bool = False
    """A `mode: all` branch: only when its rule holds."""
    least: int = 0
    """Issue 547: this many of `parts` are enough; 0: as `every` says."""

    def steps(self) -> Iterator[_Before]:
        for part in self.parts:
            if isinstance(part, _Way):
                yield from part.steps()
            elif part is not None:
                yield part


class _Around:
    """What is before each step of a flow."""

    def __init__(self, wf: WorkflowV1, flow: Flow) -> None:
        self.wf = wf
        self.departments = {d.key: d.name for d in wf.org.departments}
        self.stages = {s.key: s for s in flat_stage_models(wf, flow)}
        sets = _Sets(wf)
        self.graphs = {k: _Graph(s.tasks, [], sets) for k, s in self.stages.items()}
        self.into: dict[str, dict[Node, list[tuple[Node, Guard | None]]]] = {}
        for key, graph in self.graphs.items():
            into = self.into[key] = {}
            for a, ways in graph.edges.items():
                for b, guard in ways:
                    into.setdefault(b, []).append((a, guard))

    def _way(
        self, stage: Stage, node: Node, among: Collection[str] | None, seen: set[Node]
    ) -> _Way | None:
        """How a case comes to `node`, blocks and rule steps passed over: by one of the steps
        `among` (None: any), or by the start of the stage. None when only by others."""
        if node in seen:
            return None
        seen.add(node)
        graph = self.graphs[stage.key]
        ways: list[_Before | _Way | None] = []
        lanes: dict[str, list[_Before | _Way | None]] = {}
        maybe = False
        for a, guard in self.into[stage.key].get(node, []):
            step = graph.steps.get(a[1]) if a[0] in ("in", "do", "appr", "ms") else None
            if guard is not None and guard[0] == "not":
                maybe = True  # the branch isn't needed: its lane is over at once
            elif step is not None and not isinstance(step, RuleStep):
                if among is None or step.id in among:
                    ways.append(_Before(step, stage))
            elif (way := self._way(stage, a, among, seen)) is not None:
                (lanes.setdefault(a[1], []) if a[0] == "lane" else ways).append(way)
        ways += [_Way(tuple(parts), every=True) for parts in lanes.values()]
        if node == graph.first:
            ways.append(self._opens(stage))
        return _Way(tuple(ways), every=False, maybe=maybe) if ways else None

    def _opens(self, stage: Stage) -> _Way | None:
        """What starts a stage; None when it starts with the case."""
        parts = self._triggers(stage.after)
        return _Way(tuple(parts), every=True) if parts else None

    def _triggers(self, after: Iterable[Any]) -> list[_Before | _Way | None]:
        parts: list[_Before | _Way | None] = []
        for entry in after:
            if isinstance(entry, AnyTrigger):
                some = self._triggers(entry.any)
                parts.append(_Way(tuple(some), every=False, least=entry.at_least))
            elif isinstance(entry, StepRef):
                source = self.graphs[entry.stage].steps[entry.step]
                label = next((o.label for o in _buttons(source) if o.id == entry.outcome), None)
                parts.append(_Before(source, self.stages[entry.stage], alone=True, outcome=label))
            elif (way := self._way(self.stages[after_key(entry)], END, None, set())) is not None:
                parts.append(way)
        return parts

    def _question(self, stage: Stage, step: Any) -> Question:
        name = f"'{step.name}'"
        # a button may lead back to it from a later step, which isn't what starts it
        order = [x.id for x in _walk(stage.tasks)]
        way = self._way(stage, ("in", step.id), set(order[: order.index(step.id)]), set())
        own = self._triggers(step.after) if isinstance(step, Task) else []
        if own:  # issue 548: once the case gets to it, for what it waits for itself
            way = _Way((*([way] if way and any(way.steps()) else []), *own), every=True)
        waits = {b.step.id for p in own for b in ([p] if isinstance(p, _Before) else p.steps())}
        found = list({b.step.id: b for b in way.steps()}.values()) if way else []
        ask = f"{name} ({self.departments.get(stage.department, stage.department)}):"
        if way and found:
            one = _any([f"'{b.step.name}'" for b in found])
            ask += f" what starts it, and what happens to {name} if {one} is skipped or rejected?"
            says = [f"It starts when {_when(way)}."]
            for b in found:
                mine = isinstance(step, Task) and b.step.id in waits
                then = self._own_unmet(b, stage, step) if mine else self._unmet(b, stage, name)
                says.append(f"If '{b.step.name}' is {then}.")
        else:
            ask += " what starts it?"
            says = ["It starts with the case."]
        if isinstance(step, Task):
            ask += (
                f" If {name} itself is rejected or can't be done, what does that do to the case?"
                " How long may it take?"
            )
            leaving = [f"{b} {self._lands(stage, to)}" for b, to in self._leaving(stage, step)]
            says.append(_fails(step, leaving))
            due = step.sla.due if step.sla else None
            deadline = "No deadline." if due is None else "Its deadline stays as the draft has it."
            says.append(deadline)
        else:
            more, does = self._by_itself(stage, step)
            ask += f" {more}"
            says.append(f"{does[0].upper()}{does[1:]}.")
        return Question(_id("step", step.id), "tasks", ask, " ".join(says))

    def row(self, doc: Doc, stage: Stage, step: Any) -> dict[str, Any]:
        """The step in a department's table: what the draft does today."""
        order = [x.id for x in _walk(stage.tasks)]
        way = self._way(stage, ("in", step.id), set(order[: order.index(step.id)]), set())
        own = self._triggers(step.after) if isinstance(step, Task) else []
        if own:
            way = _Way((*([way] if way and any(way.steps()) else []), *own), every=True)
        starts = _when(way) if way and any(way.steps()) else "the case's start"
        row: dict[str, Any] = {"step": step.name, "stage": stage.name, "waits_for": starts}
        first = next((x for x in _walk(stage.tasks) if not isinstance(x, RuleStep)), None)
        entry = step if own else stage if step is first and stage.after else None
        if entry is not None and entry.if_not_met is not None:
            row["if_that_cant_be_met"] = _not_met(entry)
        if not isinstance(step, Task):
            return {**row, "who": "nobody: it goes by itself",
                    "does": self._by_itself(stage, step)[1]}  # fmt: skip
        plain = step.model_dump(mode="json", by_alias=True, exclude_unset=True)
        fills, uploads = step_table.asks(doc, step.form)
        leaving = [f"{b} {self._lands(stage, to)}" for b, to in self._leaving(stage, step)]
        row |= {"who": step_table.who(doc, plain.get("performer"))}
        row |= {"fills_in": fills} if fills else {}
        row |= {"uploads": uploads} if uploads else {}
        asked = step_table.approvers_ask(doc, plain.get("approval"))
        row |= {"approvers_fill_in": asked} if asked else {}
        return row | {
            "approval": step_table.approvals(doc, plain.get("approval")),
            "time": _allowed(step),
            "a_no": _fails(step, leaving),
        }

    def _by_itself(self, stage: Stage, step: Any) -> tuple[str, str]:
        """What to ask about a step nobody does, and what the draft has it do today."""
        if isinstance(step, WaitStep):
            wait, ends = step.wait, f"what does that do to the case if '{step.name}' never comes?"
            if wait.until is not None:
                field = self.wf.fields.get(wait.until)
                return (
                    "How long does the case wait there?",
                    f"the case waits until the date in '{field.label if field else wait.until}'",
                )
            if wait.after is not None:
                return "How long does the case wait there?", f"the case waits {_time(wait.after)}"
            event = next((e.label for e in self.wf.events if e.key == wait.event), wait.event)
            ask = f"How long may it wait for '{event}', and {ends}"
            if wait.timeout is None:
                return ask, f"the case waits for '{event}' with no limit"
            return ask, f"if '{event}' hasn't come after {_time(wait.timeout)}, " + (
                "its department is reminded and the case waits again"
                if wait.on_timeout == "remind"
                else self._goes(stage, wait.on_timeout)
            )
        if isinstance(step, StartCaseStep):
            key = step.start_case.flow
            opened = next((f.name for f in self.wf.flows if f.key == key), key)
            ask = f"Does the case wait until the {opened} case it opens ends, and what if that one"
            return f"{ask} is rejected or withdrawn?", (
                f"the case waits until the {opened} case ends, and goes on however it ended"
                if step.start_case.wait
                else f"the case goes on at once, without waiting for the {opened} case"
            )
        assert isinstance(step, IntegrationStep)
        on_error = step.integration.on_error
        return "What happens to the case if the other side refuses the data?", (
            "if the other side refuses the data, "
            + (self._goes(stage, on_error) if on_error else "the case waits under Needs attention")
        )

    def _goes(self, stage: Stage, to: TimeoutTo | str | None) -> str:
        graph = self.graphs[stage.key]
        node = graph._to(to.to) if isinstance(to, TimeoutTo) else CLOSE
        if node in (CLOSE, END):
            return "the case closes" if node == CLOSE else "the stage ends"
        return f"the case {self._lands(stage, node)}"

    def _lands(self, stage: Stage, node: Node) -> str:
        if node == END:
            return "ends the stage"
        return f"goes to '{self.graphs[stage.key].steps[node[1]].name}'"

    def _leaving(self, stage: Stage, task: Task) -> list[tuple[str, Node]]:
        """The buttons of `task` that leave its normal way without closing the case, and its routes
        that end the stage (issue 495), each with where it goes. They pass its approval by."""
        graph = self.graphs[stage.key]
        onward = graph.edges["ms", task.id][0][0]
        found = [(o.label, graph._to(o.to)) for o in task.outcomes if o.to is not None]
        found += [(r.label, END) for r in task.route if r.to == "@end"]
        normal = (CLOSE, onward) if task.approval is None else (CLOSE,)
        return [(f"'{label}'", node) for label, node in found if node not in normal]

    def _own_unmet(self, b: _Before, stage: Stage, step: Task) -> str:
        """`_unmet` for a trigger of the step's own (issue 548)."""
        name = f"'{step.name}'"
        match step.if_not_met:
            case "skip":
                fails = f"{name} is skipped"
            case "wait" | None:
                fails = f"{name} doesn't start by itself: someone has to start it"
            case NotMetReject():
                fails = f'the case is rejected ("{step.if_not_met.reason}")'
            case _:
                fails = f"{name} starts anyway"
        entry = next(
            (a for a in after_triggers(step.after)
             if (a.step == b.step.id if isinstance(a, StepRef) else after_key(a) == b.stage.key)),
            None,
        )  # fmt: skip
        if entry is not None and getattr(entry, "needs", "success") == "ended":
            fails = f"{name} starts anyway"
        late = fails if b.stage is stage else f"once '{b.stage.name}' ends {fails}"
        if any(isinstance(a, AnyTrigger) for a in step.after):
            late = f"the others can still start {name}, and once too few are left {fails}"
        more = "".join(f"; {c} and {name} never starts" for c in _closing(b.step)
                       if isinstance(b.step, Task))  # fmt: skip
        if b.outcome:
            more = f"; answered otherwise, {late}{more}"
        approval = b.step.approval if isinstance(b.step, Task) else None
        if approval is None or not approval.allow_reject:
            return f"skipped, {late}{more}"
        if approval.on_reject in ("reject_case", "close_case"):
            ends = "is rejected" if approval.on_reject == "reject_case" else "closes"
            said = f"the case {ends} and {name} never starts"
        elif isinstance(approval.on_reject, RejectTo):
            said = f"it goes back to be redone and {name} waits"
        else:
            said = f"the stage ends without {name}" if b.stage is stage else late
        return f"skipped, {late}; if it is rejected, {said}{more}"

    def _unmet(self, b: _Before, stage: Stage, name: str) -> str:
        """What the draft does today when `b` doesn't go its normal way."""
        starts = f"{name} starts anyway"
        if b.alone:
            starts += f" once '{b.stage.name}' ends"
        if b.stage is not stage and stage.run_if is not None:
            starts += f", if the rule of '{stage.name}' holds"
        # issue 546: what the waiting stage's `if_not_met` does, once the trigger can't be met
        late = f"{name} waits until '{b.stage.name}' ends"
        fails = starts
        among, entry = next(
            ((e, a) for e in stage.after for a in after_triggers([e])
             if after_key(a) == b.stage.key and isinstance(a, StepRef) == b.alone
             and (not isinstance(a, StepRef) or a.step == b.step.id)),
            (None, None),
        )  # fmt: skip
        if b.stage is not stage and (isinstance(entry, str) or (entry and entry.needs != "ended")):
            match stage.if_not_met:
                case "skip":
                    fails = f"'{stage.name}' is skipped"
                case "wait" | None:
                    fails = f"{name} doesn't start by itself: someone has to start it"
                case NotMetReject():
                    fails = f'the case is rejected ("{stage.if_not_met.reason}")'
            if isinstance(among, AnyTrigger):  # issue 547
                fails = f"the others can still start {name}, and once too few are left {fails}"
            if fails != starts:
                late = f"once '{b.stage.name}' ends {fails}"
        if b.alone:  # a step skipped in a stage waited for as a whole is done with
            starts = fails if fails == starts else late
        if not isinstance(b.step, Task):
            return f"skipped, {starts}; {self._by_itself(b.stage, b.step)[1]}"
        approval = b.step.approval
        more = "".join(f"; {c} and {name} never starts" for c in _closing(b.step))
        leaving = [] if b.outcome else self._leaving(b.stage, b.step)
        if b.alone and leaving:
            more += f"; answered {_any([w for w, _ in leaving])}, {late}"
        elif b.stage is stage:
            for button, node in leaving:
                lands = self._lands(stage, node)
                if lands != f"goes to {name}":  # that starts it
                    more += f"; {button} {lands}" + (f" without {name}" if node == END else "")
        if b.outcome:
            more = f"; answered otherwise, {late}{more}"
        if approval is None or not approval.allow_reject:
            return f"skipped, {starts}{more or '; nobody can reject it'}"
        if approval.on_reject in ("reject_case", "close_case"):
            ends = "is rejected" if approval.on_reject == "reject_case" else "closes"
            said = f"the case {ends} and {name} never starts"
        elif isinstance(approval.on_reject, RejectTo):
            said = f"it goes back to be redone and {name} waits"
        elif b.stage is stage:
            said = f"the stage ends without {name}"
        else:
            said = starts if b.alone else fails
        return f"skipped, {starts}; if it is rejected, {said}{more}"


def _done(b: _Before) -> str:
    how = [f"answered '{b.outcome}'"] if b.outcome else []
    if isinstance(b.step, Task) and b.step.approval is not None:
        how.append("approved")
    return f"'{b.step.name}' is {' and '.join(how) or 'done'}"


def _when(way: _Way) -> str:
    """`way` in words: "'A' is done and ('B' is done or 'C' is done)"."""
    words: list[str] = []
    # the way with no step before it reads best last
    empty = lambda p: p is None or (isinstance(p, _Way) and not any(p.steps()))  # noqa: E731
    for part in sorted(way.parts, key=empty):
        if part is None:
            words.append("nothing before it is needed")
        elif isinstance(part, _Before):
            words.append(_done(part))
        else:
            one = _when(part)
            alone = len(way.parts) == 1 or (len(_leaves(part)) == 1 and not part.maybe)
            plain = alone or (part.every == way.every and part.least < 2 and way.least < 2)
            words.append(one if plain else f"({one})")
    said = (_all if way.every else _any)(words)
    if way.least > 1:
        said = f"at least {way.least} of these hold: {', '.join(words)}"
    return f"{said}, if the case needs it" if way.maybe else said


def _leaves(way: _Way) -> list[Any]:
    return [x for p in way.parts for x in (_leaves(p) if isinstance(p, _Way) else [p])]


_UNITS = {"W": "week", "D": "day", "H": "hour", "M": "minute", "S": "second"}


def _time(iso: str) -> str:
    """`P2DT4H` as "2 days and 4 hours"."""
    found = re.findall(r"(\d+)([WDHMS])", iso)
    return " and ".join(f"{n} {_UNITS[u]}{'' if n == '1' else 's'}" for n, u in found) or iso


def _not_met(entry: Stage | Task) -> str:
    """What the draft does with a stage, or a step, once what it waits for can't be met any more."""
    match entry.if_not_met:
        case NotMetReject():
            return f'the case is rejected ("{entry.if_not_met.reason}")'
        case "skip":
            return "it is skipped"
        case "start":
            return "it starts anyway"
    return "it waits until someone starts it"


def _allowed(task: Task) -> str:
    """The step's own time and its approvals', each that has one."""

    def said(sla: Any) -> str | None:
        due = sla.due if sla is not None else None
        return None if due is None else _time(due) if isinstance(due, str) else "until a date"

    found = [said(task.sla)]
    if (approval := task.approval) is not None:
        for n, link in enumerate(approval.chain, 1):
            if (due := said(approval.sla_of(link))) is not None:
                found.append(f"approval {n}: {due}")
    return "; ".join(x for x in found if x) or "no limit"


_LATE = {
    "approve": "counts as approved",
    "reject": "counts as rejected",
    "send_back": "goes back to be redone",
    "end_stage": "ends its stage and the case goes on",
}


def _fails(task: Task, leaving: Sequence[str]) -> str:
    """`leaving`: what its buttons do that leave its normal way."""
    approval: Approval | None = task.approval
    said = []
    if approval is not None and approval.allow_reject:
        if approval.on_reject in ("reject_case", "close_case"):
            verb = "rejects" if approval.on_reject == "reject_case" else "closes"
            said.append(f"Rejected, it {verb} the case.")
        elif isinstance(approval.on_reject, RejectTo):
            said.append("Rejected, it goes back to be redone.")
        else:
            said.append("Rejected, it ends its stage and the case goes on.")
    said += [f"{c[0].upper()}{c[1:]}." for c in _closing(task)]
    late = task.sla.on_breach if task.sla else None
    if late is not None and late.do in ("send_back", "end_stage"):
        said.append(f"Not done in time, it {_LATE[late.do]}.")
    past = " without the approval" if approval is not None else ""
    said += [f"{b}{past}." for b in leaving]
    if not said:
        said.append("It can't fail: the case waits until it is done.")
    for where, late in breaches(task):
        if where != "sla.on_breach" and late.do in _LATE:
            own = re.search(r"chain\[(\d+)\]", where)  # issue 519: one approval's own deadline
            which = f" by approval {int(own[1]) + 1}" if own else ""
            said.append(f"Not approved in time{which}, it {_LATE[late.do]}.")
    return " ".join(said)


def _buttons(step: Any) -> list[Any]:
    return step.outcomes if isinstance(step, Task) else []


def _closing(task: Task) -> list[str]:
    """What ends the case at `task` besides its approval's reject, and how: its buttons, its routes
    (issue 495) and its deadlines."""
    does = {"@reject": "rejects the case", "@close": "closes the case"}
    ways = [f"'{o.label}' {does[o.to]}" for o in [*task.outcomes, *task.route] if o.to in does]
    ends = {"reject_case": "rejects the case", "close_case": "closes the case"}
    for where, late in breaches(task):
        by = {o.id: o.to for o in task.outcomes}.get(late.outcome or "")  # the button it takes
        if (does_it := ends.get(late.do) or does.get(by or "")) is not None:
            mine = where == "sla.on_breach"
            ways.append(f"{'missing its deadline' if mine else 'an approval that comes too late'}"
                        f" {does_it}")  # fmt: skip
    return list(dict.fromkeys(ways))


def _all(words: list[str]) -> str:
    return " and ".join(dict.fromkeys(words))


def _any(words: list[str]) -> str:
    return " or ".join(dict.fromkeys(words))
