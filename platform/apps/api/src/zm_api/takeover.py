"""Who may see, take, reassign and release a step that isn't theirs (#232, issue 501): the flow's
`reassign` policy, with exceptions per stage or step. Pure rules over a release's workflow; the
reads are `reassign.facts`' and `team.find`'s.

- Unset or `level_above`: as before the policy covered seeing. Level 2 and above of the step's
  department see its steps, and a member of the stage's department above the step's level may
  reassign and release them. They don't take one: that is for the step's own people.
- `same_or_above`: that, and a member at the step's own level sees and reassigns it too.
- A list: exactly the people it names, and only on the cases their entry's `when` holds for and,
  for a role that `sees` a region or a condition, that the role reaches. They see the step, take
  it (an unassigned one, or by reassigning it to themselves), reassign it and release it. Nobody
  else sees a step that isn't theirs, level 2 or not.

A step's own people (its holder, whoever asked a colleague, its candidates) are never the policy's
to refuse. What can't be read never admits: an unknown field, a value nobody filled yet, a role
or region that isn't there (`zm_schema.conditions.certain`).
"""

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from zm_api.scope import Holdings
from zm_schema.conditions import certain
from zm_schema.models import Condition

Standing = Literal["takes", "reads", "refused"]
"""What the policy gives someone on a step that isn't theirs: `takes` (sees it and does anything a
holder's supervisor may, take included), `reads` (sees and reassigns it) or `refused` (404). None
in its place: the default, level 2 and above of the step's department."""

By = str | list[dict[str, Any]]
_CONDITION: TypeAdapter[Condition] = TypeAdapter(Condition)


@dataclass(frozen=True)
class Facts:
    """What a policy reads besides levels and roles; empty, a conditional entry admits nobody."""

    values: Mapping[str, Any] = field(default_factory=dict)
    """The case's latest value of each field the policy reads."""
    holdings: Holdings = field(default_factory=dict)
    """The regions the person holds each role for."""


NOTHING = Facts()


def by_of(flow: Mapping[str, Any] | None, stage: Mapping[str, Any], task_def_key: str) -> By:
    """Who acts on a step of `stage`: the `by` of the most specific exception that fits it (a
    step's, then a stage's, then one of all approvals or all work), else the flow's."""
    policy = (flow or {}).get("reassign") or {}
    task, approval, _ = task_def_key.partition("__appr_")
    part = "approvals" if approval else "work"
    best, rank = policy.get("by", "level_above"), (False, False, False)
    for x in policy.get("exceptions") or []:
        wanted = (x.get("step"), x.get("stage"), x.get("only"))
        fits = all(
            w is None or w == is_ for w, is_ in zip(wanted, (task, stage["key"], part), strict=True)
        )
        mine = tuple(w is not None for w in wanted)
        if fits and mine > rank:
            best, rank = x["by"], mine  # type: ignore[assignment]
    return best


def _rules(flow: Mapping[str, Any]) -> Iterator[By]:
    """Every `by` of a flow's policy."""
    policy = flow.get("reassign") or {}
    yield policy.get("by", "level_above")
    for x in policy.get("exceptions") or []:
        yield x["by"]


def _names(entry: Mapping[str, Any], levels: Mapping[str, int], roles: Collection[str]) -> bool:
    if "role" in entry:
        return entry["role"] in roles
    return levels.get(entry["department"], 0) >= entry["level"]


def named(
    workflow: Mapping[str, Any],
    by: list[dict[str, Any]],
    levels: Mapping[str, int],
    roles: Collection[str],
    facts: Facts = NOTHING,
) -> bool:
    """Whether an entry of a list names the person, on a case with these facts."""
    return any(_names(e, levels, roles) and _applies(workflow, e, facts) for e in by)


def _sees(workflow: Mapping[str, Any], entry: Mapping[str, Any]) -> Mapping[str, Any]:
    """The region or condition the entry's role is limited to; {} when it has none."""
    roles = workflow.get("org", {}).get("roles") or []
    sees = next((r.get("sees") for r in roles if r["key"] == entry.get("role")), None)
    return sees if isinstance(sees, Mapping) else {}


def _applies(workflow: Mapping[str, Any], entry: Mapping[str, Any], facts: Facts) -> bool:
    sees = _sees(workflow, entry)
    if "region_from" in sees and facts.values.get(sees["region_from"]) not in (
        facts.holdings.get(entry["role"]) or ()
    ):
        return False
    types = {k: f.get("type", "text") for k, f in (workflow.get("fields") or {}).items()}
    for when in (sees.get("when"), entry.get("when")):
        if when is None:
            continue
        try:
            if certain(_CONDITION.validate_python(when), facts.values, types) is not True:
                return False
        except ValidationError:  # refused at publish; never widens access
            return False
    return True


def reads(workflow: Mapping[str, Any], flow: Mapping[str, Any] | None) -> set[str]:
    """The fields the flow's policy reads: none, and there is nothing to look up."""
    out: set[str] = set()
    for by in _rules(flow or {}):
        for entry in by if isinstance(by, list) else []:
            sees = _sees(workflow, entry)
            if "region_from" in sees:
                out.add(sees["region_from"])
            out |= _fields(sees.get("when")) | _fields(entry.get("when"))
    return out


def _fields(node: Any) -> set[str]:
    if isinstance(node, Mapping):
        found = {node[k] for k in ("field", "sum", "count") if isinstance(node.get(k), str)}
        return found.union(*(_fields(v) for v in node.values()))
    return set().union(*(_fields(v) for v in node)) if isinstance(node, list) else set()


def may_name(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    levels: Mapping[str, int],
    roles: Collection[str],
) -> bool:
    """Whether the flow's policy lets the person act on some step whatever their level, on some
    case: a list naming them, or `same_or_above` in a department of its stages. `flow` has its
    stages flattened. False: only the default rule, level 2 and above, is left."""
    departments = {s["department"] for s in flow["stages"]}
    return any(
        any(_names(e, levels, roles) for e in by)
        if isinstance(by, list)
        else by == "same_or_above" and bool(departments & levels.keys())
        for by in _rules(flow)
    )
