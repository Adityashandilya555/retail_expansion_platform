"""Typed conditions → JUEL (#214): the only place the engine's rule expressions come from.

The engine evaluates JUEL with no sandbox, so nothing an author wrote reaches it as code: field
keys are checked identifiers, text is an escaped string literal, numbers are formatted here, and
the only method called is `String.contains` (on text, and on the comma-wrapped list strings).
Every comparison is null-safe and means what `zm_schema.conditions.evaluate` says.
"""

import math
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from zm_compiler.bpmn import CompileError
from zm_schema.conditions import CONTROL, LIST, MAX_LONG, NUMBER, UNREADABLE
from zm_schema.groups import level_groups
from zm_schema.models import (
    AllOf,
    AnyOf,
    Condition,
    FieldCondition,
    FieldRef,
    InitiatorAtLeastRule,
    InitiatorInRule,
    LegacyRule,
    NotOf,
    OutcomeRule,
    RuleOutputRule,
    StageRule,
)

_CMP = {
    "eq": "==",
    "ne": "!=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "after": ">",
    "on_or_after": ">=",
    "before": "<",
    "on_or_before": "<=",
}


def literal(x: Any) -> str:
    """A JUEL literal: a single-quoted string with `\\` and `'` escaped, or a number."""
    if isinstance(x, bool) or not isinstance(x, int | float | str):
        raise CompileError(f"a rule value must be text or a number, not {x!r}")
    if isinstance(x, float) and not math.isfinite(x):
        raise CompileError(f"a rule number must be finite, not {x!r}")
    if isinstance(x, int) and abs(x) > MAX_LONG:  # JUEL reads an integer as a Java long
        raise CompileError(f"a rule number must fit in 64 bits, not {x!r}")
    if isinstance(x, str) and CONTROL.search(x):
        raise CompileError(f"a rule value can't hold control characters: {x!r}")
    if isinstance(x, str):
        return "'" + x.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if isinstance(x, float) and x.is_integer() and abs(x) <= MAX_LONG:
        return str(int(x))
    return repr(x)


def juel(
    cond: Condition,
    types: Mapping[str, str],
    groups: Mapping[str, Iterable[int]],
    steps: Collection[str] = (),
) -> str:
    """`cond` as a JUEL expression (without `${}`). `types`: field key → type; `groups`: each
    department's level numbers (initiator checks read the `initiator_groups` string); `steps`:
    the ids of start-case steps, whose `{outcome: {task, is}}` reads `<step>_result` (#223)."""
    if isinstance(cond, AllOf):
        return "(" + " && ".join(juel(c, types, groups, steps) for c in cond.all) + ")"
    if isinstance(cond, AnyOf):
        return "(" + " || ".join(juel(c, types, groups, steps) for c in cond.any) + ")"
    if isinstance(cond, NotOf):
        return (
            "!(" + juel(cond.not_, types, groups, steps) + ")"
        )  # always: `(a) || (b)` isn't one group
    if isinstance(cond, InitiatorAtLeastRule):
        dl = cond.initiator_at_least
        return _initiator(level_groups(groups, dl.department, dl.level, or_above=True))
    if isinstance(cond, InitiatorInRule):
        return _initiator(level_groups(groups, cond.initiator_in, 1, or_above=True))
    if isinstance(cond, OutcomeRule):
        task = cond.outcome.task
        var = f"{task}_result" if task in steps else f"{task}_outcome"
        return f"({_name(var)} == {literal(cond.outcome.is_)})"
    if isinstance(cond, StageRule):  # unset after a repair skip or a migration: read null-safe
        var = literal(_name(cond.stage + "_result"))
        return f"(execution.getVariable({var}) == {literal(cond.is_)})"
    if isinstance(cond, RuleOutputRule):  # unset when no `rule` step ran on this path (#228)
        var = literal(_name(f"{cond.rule}__{cond.output}"))
        x = cond.is_
        value = ("true" if x else "false") if isinstance(x, bool) else literal(x)
        return f"(execution.getVariable({var}) == {value})"
    if isinstance(cond, LegacyRule):
        return f"({cond.legacy})"  # a v1 rule of a live release, emitted as it always was
    assert isinstance(cond, FieldCondition)
    return _leaf(cond, types.get(cond.field, ""))


def _name(key: str) -> str:
    bad = not key.replace("_", "").isalnum() or not key.isascii() or key[0].isdigit()
    if bad or key in UNREADABLE:
        raise CompileError(f"{key!r} can't be a rule variable")
    return key


def _initiator(ids: list[str]) -> str:
    checks = [f"initiator_groups.contains({literal(f',{g},')})" for g in ids]
    return "(" + (" || ".join(checks) or "false") + ")"


def _leaf(c: FieldCondition, ftype: str) -> str:
    f, op, x = _name(c.field), c.op, c.value
    # what counts as empty besides null: "" for text-like values, ",," for an empty list; a
    # number has none (JUEL would coerce '' to 0 and call 0 empty)
    empty = None if ftype in NUMBER else literal(",," if ftype in LIST else "")
    if op in ("is_set", "is_uploaded"):
        return f"({f} != null)" if empty is None else f"({f} != null && {f} != {empty})"
    if op == "is_empty":
        return f"({f} == null)" if empty is None else f"({f} == null || {f} == {empty})"
    if op in ("is_true", "is_false"):
        return f"({f} == {'true' if op == 'is_true' else 'false'})"
    # "" is unset too, except on a number ('' == 0 in JUEL) and a list (its contains are false)
    blank = "" if ftype in NUMBER | LIST else " && {0} != ''"
    guards = [f"{f} != null" + blank.format(f)]
    if isinstance(x, FieldRef):
        other = _name(x.field)
        guards.append(f"{other} != null" + blank.format(other))
        rhs = other
    elif op not in ("between", "in", "not_in", "contains_any", "contains_all"):
        rhs = literal(x)
    if op in _CMP:
        test = f"{f} {_CMP[op]} {rhs}"
    elif op == "between":
        lo, hi = x  # type: ignore[misc]
        test = f"{f} >= {literal(lo)} && {f} <= {literal(hi)}"
    elif op == "in":
        test = "(" + " || ".join(f"{f} == {literal(v)}" for v in x) + ")"  # type: ignore[union-attr]
    elif op == "not_in":
        test = " && ".join(f"{f} != {literal(v)}" for v in x)  # type: ignore[union-attr]
    elif ftype in LIST:  # contains, contains_any, contains_all: a comma-wrapped string
        wanted = [x] if op == "contains" else list(x)  # type: ignore[arg-type]
        tests = [f"{f}.contains({literal(f',{v},')})" for v in wanted]
        test = "(" + (" || " if op == "contains_any" else " && ").join(tests) + ")"
    else:  # contains on text
        test = f"{f}.contains({rhs})"
    return "(" + " && ".join([*guards, test]) + ")"


def fields_read(cond: Condition) -> list[str]:
    """The field keys `cond` reads, in order: they must reach the engine (routing vars, D5)."""
    out: list[str] = []
    stack: list[Any] = [cond]
    while stack:
        c = stack.pop(0)
        if isinstance(c, AllOf):
            stack[:0] = c.all
        elif isinstance(c, AnyOf):
            stack[:0] = c.any
        elif isinstance(c, NotOf):
            stack.insert(0, c.not_)
        elif isinstance(c, FieldCondition):
            out.append(c.field)
            if isinstance(c.value, FieldRef):
                out.append(c.value.field)
    return list(dict.fromkeys(out))
