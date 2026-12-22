"""The guided setup session (issue 229): the brief's parts in order, and what is still to be asked.

`session(doc)` reads it all from the saved draft, so a session that is refreshed, or started again
by another assistant, goes on from the first part that isn't settled. A part is settled once each
of its questions has an answer under its id and none of its items is `open`; it opens when the
parts before it are settled, and an answer may always be changed.

Two kinds of brief exist. One of the session has the central object's questions by id (the blank
template ships them as `example`): each part's questions count. An older one, or a template's, has
items of its own ids and part names: a part is settled when it has any and none is open.

The steps' questions name what is around each step in the draft (`zm_schema.reach`'s graph): what
starts it, and what happens to it when that is skipped or rejected. Their default is what the draft
does today, so a yes changes nothing."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from zm_schema.models import (
    Approval,
    Flow,
    RejectTo,
    RuleStep,
    Stage,
    StepRef,
    Task,
    WorkflowV1,
)
from zm_schema.reach import END, Node, _Graph, _Sets, _walk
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

    def as_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "part": self.part, "ask": self.ask, "default": self.default}
        return out | ({"compulsory": True} if self.needed else {})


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
"""The parts in the order they are settled, with their titles."""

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
        "approvals_who",
        "approvals",
        "Which steps does someone approve, and who, in which order?",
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
    ),
    Question(
        "deadlines_late",
        "deadlines",
        "When a step is late, who is reminded, who takes over and after how long?",
        "Only the person who has it sees it is late.",
    ),
    Question(
        "deadlines_told",
        "deadlines",
        "Who else is told of what happens to a case?",
        "The usual notifications.",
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
        "Which three or four figures should people see first?",
        "Open cases, cases waiting for me, completed this month, and overdue ones.",
    ),
)
"""The questions that don't depend on the draft. `tasks` has one per department and per step."""

OBJECT = tuple(q.id for q in QUESTIONS if q.part == "central_object")


@dataclass(frozen=True)
class Session:
    settled: Mapping[str, bool]
    """Every part, in order."""
    ask: tuple[Question, ...]
    """What the open part still has to ask, all in one message."""
    guided: bool
    """The brief is one of the session, and not an older one or a template's."""

    @property
    def part(self) -> str | None:
        """The open part: the first that isn't settled; None once all are."""
        return next((p for p, done in self.settled.items() if not done), None)

    def as_dict(self) -> dict[str, Any]:
        at = self.part
        parts = [
            {
                "part": p,
                "title": PARTS[p],
                "state": "settled" if done else "open" if p == at else "waiting",
            }
            for p, done in self.settled.items()
        ]
        return {"part": at, "ask": [q.as_dict() for q in self.ask], "parts": parts}


def session(doc: Doc) -> Session:
    items = _items(doc)
    guided = any(i in items for i in OBJECT)
    settled, ask = {}, None
    for part in PARTS:
        left = [q for q in _questions(doc, items, part) if not _answered(q, items.get(q.id))]
        own = [i for i in items.values() if _part(i) == part]
        waiting = [i for i in own if i.get("state", "open") == "open"]
        settled[part] = not waiting and (not left if guided else bool(own))
        if not settled[part] and ask is None:
            ask = left
    # asked already: in the words it was asked in
    said = {k: str(i["ask"]) for k, i in items.items() if i.get("state") == "open" and i.get("ask")}
    return Session(
        settled,
        tuple(Question(q.id, q.part, said.get(q.id, q.ask), q.default, q.needed)
              for q in ask or ()),
        guided,
    )  # fmt: skip


def object_unsettled(doc: Doc) -> list[str]:
    """The central object's questions the brief holds and nobody has answered. A brief without
    them (a template's, one from before the session) has none."""
    items = _items(doc)
    return [
        q.id
        for q in QUESTIONS
        if q.part == "central_object" and q.id in items and not _answered(q, items[q.id])
    ]


def _items(doc: Doc) -> dict[str, Mapping[str, Any]]:
    brief = doc.get("brief")
    items = brief.get("items") if isinstance(brief, Mapping) else None
    return {
        i["id"]: i
        for i in (items if isinstance(items, list) else [])
        if isinstance(i, Mapping) and isinstance(i.get("id"), str)
    }


def _part(item: Mapping[str, Any]) -> str | None:
    part = item.get("part")
    return OLDER.get(part, part) if isinstance(part, str) else None


def _answered(q: Question, item: Mapping[str, Any] | None) -> bool:
    if item is None or item.get("state") not in SETTLED:
        return False
    if not q.needed:
        return True
    return item["state"] in ("answered", "default") and bool(str(item.get("answer") or "").strip())


def _questions(doc: Doc, items: Mapping[str, Any], part: str) -> list[Question]:
    if part != "tasks":
        return [q for q in QUESTIONS if q.part == part]
    found = list(_departments(doc))
    if all(_answered(q, items.get(q.id)) for q in found):
        # what each department does is known, so the draft may hold its steps
        found += _steps(doc)
    return found


def _id(kind: str, key: str) -> str:
    return f"{kind}_{key}"[:64]  # an `Id`'s limit


def _departments(doc: Doc) -> Iterator[Question]:
    org = doc.get("org")
    departments = org.get("departments") if isinstance(org, Mapping) else None
    for dept in departments if isinstance(departments, list) else []:
        key = dept.get("key") if isinstance(dept, Mapping) else None
        if not isinstance(key, str):
            continue
        yield Question(
            _id("tasks", key),
            "tasks",
            f"What does {dept.get('name') or key} do for a case, step by step: who does each step,"
            " what do they fill in or upload, and what must be done before it can start?",
            "Nothing of its own: it only approves.",
        )


# --- a question per step ---------------------------------------------------------------------


def _steps(doc: Doc) -> list[Question]:
    """One question per task, in flow order; none while the draft can't be read."""
    try:
        wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
        found: dict[str, Question] = {}
        for flow in wf.flows:
            for q in _Around(wf, flow).questions():
                found.setdefault(q.id, q)  # a sub-flow's steps once
        return list(found.values())
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return []


@dataclass(frozen=True)
class _Before:
    """A step another one waits for."""

    step: Any
    stage: Stage
    alone: bool = False
    """The stage waits for this step only, not for the whole stage it is in."""


class _Around:
    """What is before each step of a flow."""

    def __init__(self, wf: WorkflowV1, flow: Flow) -> None:
        self.departments = {d.key: d.name for d in wf.org.departments}
        self.stages = {s.key: s for s in flat_stage_models(wf, flow)}
        sets = _Sets(wf)
        self.graphs = {k: _Graph(s.tasks, [], sets) for k, s in self.stages.items()}
        self.into: dict[str, dict[Node, list[Node]]] = {}
        for key, graph in self.graphs.items():
            into = self.into[key] = {}
            for a, ways in graph.edges.items():
                for b, _ in ways:
                    into.setdefault(b, []).append(a)

    def _straight_before(self, stage: str, node: Node) -> tuple[list[Any], bool]:
        """The steps a case comes from to `node`, blocks and rule steps passed over, and whether
        it can come from the start of the stage."""
        graph, into = self.graphs[stage], self.into[stage]
        found: dict[str, Any] = {}
        seen: set[Node] = set()
        first = False
        todo = [node]
        while todo:
            at = todo.pop()
            if at in seen:
                continue
            seen.add(at)
            first = first or at == graph.first
            for a in into.get(at, []):
                step = graph.steps.get(a[1]) if a[0] in ("in", "do", "appr", "ms") else None
                if step is None or isinstance(step, RuleStep):
                    todo.append(a)
                else:
                    found[step.id] = step
        return [x for x in _walk(self.stages[stage].tasks) if x.id in found], first

    def before(self, stage: Stage, task: Task) -> list[_Before]:
        steps, first = self._straight_before(stage.key, ("in", task.id))
        # a button may lead back to it from a later step, which isn't what starts it
        order = [x.id for x in _walk(stage.tasks)]
        earlier = set(order[: order.index(task.id)])
        found = [_Before(s, stage) for s in steps if s.id in earlier]
        for entry in stage.after if first else []:
            if isinstance(entry, StepRef):
                source = self.graphs[entry.stage].steps[entry.step]
                found.append(_Before(source, self.stages[entry.stage], alone=True))
            else:
                last, _ = self._straight_before(entry, END)
                found += [_Before(s, self.stages[entry]) for s in last]
        return found

    def questions(self) -> Iterator[Question]:
        for stage in self.stages.values():
            for task in _walk(stage.tasks):
                if isinstance(task, Task):
                    yield self._question(stage, task)

    def _question(self, stage: Stage, task: Task) -> Question:
        name = f"'{task.name}'"
        found = self.before(stage, task)
        ask = f"{name} ({self.departments.get(stage.department, stage.department)}):"
        if found:
            one = _any([f"'{b.step.name}'" for b in found])
            ask += f" what starts it, and what happens to {name} if {one} is skipped or rejected?"
            says = [f"It starts when {_all([_done(b) for b in found])}."]
            says += [f"If '{b.step.name}' is {self._unmet(b, stage, name)}." for b in found]
        else:
            ask += " what starts it?"
            says = ["It starts with the case."]
        ask += (
            f" If {name} itself is rejected or can't be done, what does that do to the case? How"
            " long may it take?"
        )
        says.append(_fails(task))
        due = task.sla.due if task.sla else None
        says.append("No deadline." if due is None else "Its deadline stays as the draft has it.")
        return Question(_id("step", task.id), "tasks", ask, " ".join(says))

    def _unmet(self, b: _Before, stage: Stage, name: str) -> str:
        """What the draft does today when `b` doesn't go its normal way."""
        starts = f"{name} starts anyway"
        if b.alone:
            starts += f" once '{b.stage.name}' ends"
        if b.stage is not stage and stage.run_if is not None:
            starts += f", if the rule of '{stage.name}' holds"
        approval = b.step.approval if isinstance(b.step, Task) else None
        if approval is None or not approval.allow_reject:
            if closes := _closes(b.step):
                return f"skipped, {starts}; '{closes}' closes the case and {name} never starts"
            return f"skipped, {starts}; nobody can reject it"
        if approval.on_reject == "close_case":
            said = f"the case closes and {name} never starts"
        elif isinstance(approval.on_reject, RejectTo):
            said = f"it goes back to be redone and {name} waits"
        elif b.stage is stage:
            said = f"the stage ends without {name}"
        else:
            said = starts
        return f"skipped, {starts}; if it is rejected, {said}"


def _done(b: _Before) -> str:
    approved = isinstance(b.step, Task) and b.step.approval is not None
    return f"'{b.step.name}' is {'approved' if approved else 'done'}"


def _fails(task: Task) -> str:
    approval: Approval | None = task.approval
    if approval is not None and approval.allow_reject:
        if approval.on_reject == "close_case":
            return "Rejected, it closes the case."
        if isinstance(approval.on_reject, RejectTo):
            return "Rejected, it goes back to be redone."
        return "Rejected, it ends its stage and the case goes on."
    if closes := _closes(task):
        return f"'{closes}' closes the case."
    return "It can't fail: the case waits until it is done."


def _closes(step: Any) -> str | None:
    """The button of `step` that closes the case."""
    outcomes = step.outcomes if isinstance(step, Task) else []
    return next((o.label for o in outcomes if o.to == "@close"), None)


def _all(words: list[str]) -> str:
    return " and ".join(dict.fromkeys(words))


def _any(words: list[str]) -> str:
    return " or ".join(dict.fromkeys(words))
