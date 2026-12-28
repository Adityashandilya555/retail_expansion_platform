"""Typed conditions → JUEL (#214): the only place the engine's rule expressions come from.

The engine evaluates JUEL with no sandbox, so nothing an author wrote reaches it as code: field
keys are checked identifiers, text is an escaped string literal, numbers are formatted here, and
the only methods called are `String.contains` (on text, and on the comma-wrapped list strings) and
those that work out today's date (`today`, issue 497).
Every comparison is null-safe and means what `zm_schema.conditions.evaluate` says.
"""

import math
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from zm_compiler.bpmn import CompileError
from zm_schema.blocks import count_var, sum_var
from zm_schema.conditions import (
    CONTROL,
    LIST,
    MAX_LONG,
    NUMBER,
    OBJECT,
    UNREADABLE,
    FieldLeaf,
    fields_of,
    from_today,
    leaves,
    limit_var,
    limits_of,
    person_name,
)
from zm_schema.groups import level_groups, place_groups
from zm_schema.models import (
    AllOf,
    AnyOf,
    Condition,
    CountCondition,
    FieldCondition,
    FieldRef,
    InitiatorAtLeastRule,
    InitiatorInRule,
    LegacyRule,
    LimitRef,
    NotOf,
    OutcomeRule,
    PersonRule,
    RuleOutputRule,
    StageRule,
    SumCondition,
)

ZONE = re.compile(r"^[A-Za-z0-9_+/-]+$")
"""An IANA timezone's name, which goes into the expression as text."""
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


def today(zone: str | None, months: int, days: int) -> str:
    """Today in the client's timezone, moved by months or days, as `YYYY-MM-DD` text, which a date
    field's value is too (issue 497). `dateTime()` is the engine's clock as a Joda DateTime
    (DateTimeFunctions.java:39), read each time the expression is: no variable holds a date that
    may be old. `plusMonths` keeps to the month's last day, as `zm_schema.conditions.day_from`."""
    if zone is None or not ZONE.fullmatch(zone):
        raise CompileError(f"a rule on today's date needs the client's timezone, not {zone!r}")
    moved = "".join(
        f".{'plus' if n > 0 else 'minus'}{unit}({abs(n)})"
        for unit, n in (("Months", months), ("Days", days))
        if n
    )
    local = f"dateTime().withZone(dateTime().getZone().forID('{zone}')).toLocalDate()"
    return f"{local}{moved}.toString()"


def juel(
    cond: Condition,
    types: Mapping[str, str],
    groups: Mapping[str, Iterable[int]],
    steps: Collection[str] = (),
    zone: str | None = None,
) -> str:
    """`cond` as a JUEL expression (without `${}`). `types`: field key → type; `groups`: each
    department's level numbers (initiator checks read the `initiator_groups` string); `steps`:
    the ids of start-case steps, whose `{outcome: {task, is}}` reads `<step>_result` (#223); `zone`:
    the client's timezone, for a date compared with today."""
    if isinstance(cond, AllOf):
        return "(" + " && ".join(juel(c, types, groups, steps, zone) for c in cond.all) + ")"
    if isinstance(cond, AnyOf):
        return "(" + " || ".join(juel(c, types, groups, steps, zone) for c in cond.any) + ")"
    if isinstance(cond, NotOf):
        return (
            "!(" + juel(cond.not_, types, groups, steps, zone) + ")"
        )  # always: `(a) || (b)` isn't one group
    if isinstance(cond, InitiatorAtLeastRule):
        dl = cond.initiator_at_least
        return _initiator(level_groups(groups, dl.department, dl.level, or_above=True))
    if isinstance(cond, InitiatorInRule):
        return _initiator(level_groups(groups, cond.initiator_in, 1, or_above=True))
    if isinstance(cond, PersonRule):  # issue 493: null when there is nobody
        var = person_name(cond)
        if var != "initiator_groups":
            var = _name(var)
        ids = place_groups(groups, cond.is_)
        checks = [f"{var}.contains({literal(f',{g},')})" for g in ids] or ["false"]
        some = "(" + " || ".join(checks) + ")"
        if cond.if_empty == "match":
            return f"({var} == null || {some})"
        return f"({var} != null && {some})"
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
    assert isinstance(cond, FieldLeaf)
    ftype = types.get(cond.field, "") if isinstance(cond, FieldCondition) else "number"
    return _leaf(cond, ftype, zone)


def _variable(c: FieldLeaf) -> str:
    """The engine variable a leaf tests: the field, or its rows' total or number."""
    if isinstance(c, SumCondition):
        return _name(sum_var(c.sum))
    return _name(count_var(c.count) if isinstance(c, CountCondition) else c.field)


def _name(key: str) -> str:
    bad = not key.replace("_", "").isalnum() or not key.isascii() or key[0].isdigit()
    if bad or key in UNREADABLE:
        raise CompileError(f"{key!r} can't be a rule variable")
    return key


def _initiator(ids: list[str]) -> str:
    checks = [f"initiator_groups.contains({literal(f',{g},')})" for g in ids]
    return "(" + (" || ".join(checks) or "false") + ")"


def _leaf(c: FieldLeaf, ftype: str, zone: str | None) -> str:
    f, op, x = _variable(c), c.op, c.value
    # what counts as empty besides null: "" for text-like values, ",," for an empty list; a number
    # or a yes_no has none (JUEL would coerce '' to 0 or false, and call that empty)
    blank_ = "" if ftype not in LIST | OBJECT else ",,"
    empty = None if ftype in NUMBER | {"yes_no"} else literal(blank_)
    if getattr(c, "if_empty", None) == "match":  # issue 492
        read = [f, *([_name(x.field)] if isinstance(x, FieldRef) else [])]
        blank_or = [f"{v} == null" + ("" if empty is None else f" || {v} == {empty}") for v in read]
        settled = c.model_copy(update={"if_empty": None})
        return "(" + " || ".join([*blank_or, _leaf(settled, ftype, zone)]) + ")"
    if op in ("is_set", "is_uploaded"):
        return f"({f} != null)" if empty is None else f"({f} != null && {f} != {empty})"
    if op == "is_empty":
        return f"({f} == null)" if empty is None else f"({f} == null || {f} == {empty})"
    if op in ("is_true", "is_false"):
        return f"({f} == {'true' if op == 'is_true' else 'false'})"
    # "" is unset too, except on a number ('' == 0 in JUEL) and a list (its contains are false)
    blank = "" if ftype in NUMBER | LIST else " && {0} != ''"
    guards = [f"{f} != null" + blank.format(f)]
    if isinstance(c, CountCondition):  # a list nobody filled has no rows, as a for-each reads it
        f, guards = f"({f} == null ? 0 : {f})", []
    if isinstance(x, FieldRef):
        other = _name(x.field)
        guards.append(f"{other} != null" + blank.format(other))
        rhs = other
    elif isinstance(x, LimitRef):  # issue 494: null in a case that never held one
        name = limit_var(x.limit)
        rhs = f"({name} == null ? {literal(x._published)} : {name})"
    elif ftype == "date" and (away := from_today(x)) is not None:
        rhs = today(zone, *away)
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
    """The variables `cond` reads for its fields (a field key, or its `<field>_sum` or
    `<field>_count`) and its people (`person_name`), in order, then its limits (issue 494): they
    must reach the engine (routing vars, D5)."""
    found: list[str] = []
    for c in leaves(cond):
        if isinstance(c, FieldLeaf):
            found += [_variable(c), *fields_of(c)[1:]]
        elif isinstance(c, PersonRule):
            found.append(person_name(c))
    return list(dict.fromkeys([*found, *map(limit_var, limits_of(cond))]))
