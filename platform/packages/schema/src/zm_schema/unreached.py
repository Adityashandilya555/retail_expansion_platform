"""The steps, and the approvals, that no case ever comes to (issue 751), and why: the buttons that
go past them, or a rule that can never hold. `zm_schema.reach` finds them; here they are in words.

A step that is only sent back to, or opened by a route, a watch, a trigger, a broadcast or a
clean-up, is reached. Steps lost for one reason are one problem."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from zm_schema.approvals import role_name
from zm_schema.models import Decision, ForEachBlock, Parallel, RuleStep, Stage, Task, WorkflowV1
from zm_schema.reach import CLOSE, END, Node, _Graph, _Reach, _Unit, _walk
from zm_schema.semantics import stage_tasks

Cause = tuple[Any, ...]
"""`("buttons", step)`, `("rule", guard)`, `("stage", key)` or `("judged", step)`."""


@dataclass(frozen=True)
class Unreached:
    at: str
    """The JSON path of the first of them."""
    steps: tuple[str, ...]
    """Their ids; an approval's is its step's with `:approval`."""
    message: str
    tool: str
    """The agent tool that mends it."""


def unreached(doc: Mapping[str, Any]) -> list[Unreached]:
    """One for each reason, in the document's order; none while the draft can't be read."""
    try:
        wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
        for stages in [f.stages for f in [*wf.flows, *wf.subflows.values()]]:
            for stage in stages:
                if isinstance(stage, Stage) and stage.after and stage.if_not_met == "wait":
                    stage.run_if = None  # a person may start it, whatever its rule says
        reach = _Reach(wf)
        return [one for u in reach.units for one in _of_stage(wf, reach, u)]
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return []


def _of_stage(wf: WorkflowV1, reach: _Reach, u: _Unit) -> Iterator[Unreached]:
    steps = [s for s in _walk(u.stage.tasks) if not isinstance(s, RuleStep)]  # one only looks up
    if not steps:
        return
    at = {t.id: path for t, path, _ in stage_tasks(u.stage, u.at)}
    runs, _ = reach._run(u)
    if not runs:
        yield _said(wf, u, [(s, False) for s in steps], (("stage", u.stage.key),), at)
        return
    reach._prune(u, u.graph)
    seen = u.graph.reach()
    into: dict[Node, list[tuple[Node, Any]]] = {}
    for a, ways in u.graph.edges.items():
        for b, guard in ways:
            into.setdefault(b, []).append((a, guard))
    groups: dict[tuple[Cause, ...], list[tuple[Any, bool]]] = {}
    for s in steps:
        node = ("do", s.id) if isinstance(s, Task) else ("in", s.id)
        approval = isinstance(s, Task) and s.approval is not None
        if node not in seen:
            groups.setdefault(_why(node, seen, into), []).append((s, False))
        elif approval and ("judged", s.id) in (u.graph.never or ()):
            groups[("judged", s.id),] = [(s, True)]  # it is come to, and every approver passed over
        elif approval and ("appr", s.id) not in seen:
            groups.setdefault(_why(("appr", s.id), seen, into), []).append((s, True))
    for causes, lost in groups.items():
        yield _said(wf, u, lost, causes, at)


def _why(
    node: Node, seen: set[Node], into: Mapping[Node, Sequence[tuple[Node, Any]]]
) -> tuple[Cause, ...]:
    """Back from `node` to what every case does instead: where it comes to last."""
    causes: dict[Cause, None] = {}
    todo, been = [node], {node}
    while todo:
        n = todo.pop(0)
        if n[0] in ("ms", "appr") and ("do", n[1]) in seen:
            causes["buttons", n[1]] = None  # it is done, and none of its ways goes on
            continue
        for a, guard in into.get(n, ()):
            if a in seen:
                causes["rule", guard] = None  # else a case would come here
            elif a not in been:
                been.add(a)
                todo.append(a)
    return tuple(causes)


# --- in words ------------------------------------------------------------------------------------


def _said(
    wf: WorkflowV1,
    u: _Unit,
    lost: Sequence[tuple[Any, bool]],
    causes: tuple[Cause, ...],
    at: Mapping[str, str],
) -> Unreached:
    graph = u.graph
    names = [f"the approval of '{s.name}'" if only else f"'{s.name}'" for s, only in lost]
    why, fix, tool = [], "", "update_task"
    for cause in causes or (("nothing",),):
        said, ask, by = _cause(wf, u, graph, cause, lost[0][0], lost[0][1])
        why.append(said)
        fix, tool = fix or ask, by if not fix else tool
    nobody = list(
        dict.fromkeys(
            who
            for s, _ in lost
            if isinstance(s, Task) and s.approval is not None
            for link in s.approval.chain
            if (who := _who(wf, link.model_dump(mode="json")["approver"]))
        )
    )
    text = f"No case reaches {_and(names)}: {'; '.join(why)}."
    if nobody:
        text += f" {_and(nobody)} will never be asked to approve."
    first, only = lost[0]
    return Unreached(
        at.get(first.id, u.at) + (".approval" if only else ""),
        tuple(f"{s.id}:approval" if only else s.id for s, only in lost),
        f"{text} {fix}".strip(),
        tool,
    )


def _cause(
    wf: WorkflowV1, u: _Unit, graph: _Graph, cause: Cause, first: Any, approval: bool
) -> tuple[str, str, str]:
    """What happens instead, a fix to ask about, and the tool for it."""
    target = f"the approval of '{first.name}'" if approval else f"'{first.name}'"
    if cause[0] == "buttons":
        return _buttons(graph, graph.steps[cause[1]], target)
    if cause[0] == "judged":
        return (
            "none of the rules of its approvers can ever hold",
            f"When should {target} be asked for, and of whom?",
            "set_approval_chain",
        )
    if cause[0] == "stage":
        name = u.stage.name
        return (
            f"the rule of stage '{name}' can never hold",
            f"When should '{name}' run?",
            "update_stage",
        )
    if cause[0] != "rule" or cause[1] is None:
        return "nothing leads there", "What should come before it?", "move_task"
    kind, key, which = cause[1][:3]
    if kind == "skip":
        name = graph.steps[key].name
        return (
            f"the skip rule of '{name}' always holds",
            f"When should '{name}' be done?",
            "set_skip_if",
        )
    if kind == "branch":
        block = _block(u.stage.tasks, key)
        if which == "otherwise" or not isinstance(block, Decision):
            return (
                f"one of the rules of {_titled(block, key)} always holds",
                f"When should a case go to {target}?",
                "update_decision",
            )
        label = block.branches[which].label or f"branch {which + 1}"
        return (
            f"the rule of '{label}' in {_titled(block, key)} can never hold",
            f"When should a case take '{label}'?",
            "update_decision",
        )
    if kind == "route":
        task = graph.steps[key]
        if isinstance(which, int):
            label = task.route[which].label
            return (
                f"the rule '{label}' of '{task.name}' can never hold",
                f"When should a case go from '{task.name}' to {target}?",
                "set_routes",
            )
        return (
            f"one of the rules of '{task.name}' always holds, so it never simply goes on",
            f"When should '{task.name}' go on to {target}?",
            "set_routes",
        )
    return "nothing leads there", "What should come before it?", "move_task"


def _buttons(graph: _Graph, task: Any, target: str) -> tuple[str, str, str]:
    """ "'Yes' of 'Choose vendor' goes to 'Send contract' and 'No' rejects the case"."""
    ways, onward = [], None
    for o in task.outcomes:
        if o.to is None:
            continue
        ways.append(f"'{o.label}' {_lands(graph, o.to)}")
        if onward is None and graph._to(o.to) != CLOSE:
            onward = o.label
    if not ways:
        return f"'{task.name}' never goes on", f"What should lead to {target}?", "update_task"
    ask = (
        f"Should '{onward}' go to {target} first?"
        if onward is not None
        else f"Which button of '{task.name}' should go on to {target}?"
    )
    return f"on '{task.name}', {_and(ways)}", ask, "set_outcomes"


def _lands(graph: _Graph, to: str) -> str:
    if to in ("@reject", "@close"):
        return "rejects the case" if to == "@reject" else "closes the case"
    node = graph._to(to)
    if node == END:
        return "ends the stage"
    step = graph.steps.get(node[1])
    return f"goes to '{step.name if step is not None else node[1]}'"


def _titled(block: Any, key: str) -> str:
    return f"'{getattr(block, 'name', None) or key}'"


def _block(items: Sequence[Any], key: str) -> Any:
    """The block with this key, wherever it is."""
    for it in items:
        inner: list[Sequence[Any]] = []
        if isinstance(it, Parallel):
            inner = list(it.lanes)
        elif isinstance(it, Decision):
            inner = [*(b.steps for b in it.branches), it.otherwise]
        elif isinstance(it, ForEachBlock):
            inner = [it.steps]
        if inner and it.key == key:
            return it
        for part in inner:
            if (found := _block(part, key)) is not None:
                return found
    return None


def _who(wf: WorkflowV1, a: Mapping[str, Any]) -> str:
    """Whoever an approver is, as people call them."""
    if a.get("role"):
        return role_name(wf.model_dump(mode="json", include={"org"}), a["role"])
    if a.get("department"):
        name = next((d.name for d in wf.org.departments if d.key == a["department"]), None)
        return f"{name or a['department']} L{a.get('level', 1)}"
    if key := a.get("from_field"):
        field = wf.fields.get(key)
        return f"whoever '{field.label if field else key}' names"
    if a.get("manager_of"):
        return "the manager"
    return "the level above" if a.get("relative") else ""


def _and(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def new_ones(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[Unreached]:
    """Those `after` has and `before` hadn't: what an edit caused."""
    now = unreached(after)
    had = {step for one in unreached(before) for step in one.steps} if now else set()
    return [one for one in now if not set(one.steps) <= had]
