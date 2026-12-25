"""Rule tables (#228): which cell ops suit which input, a table's own problems, and the overlap
and shadow checks of its rows.

A cell is a #214 op on its input (`CELL_OPS`), or `any`; the compiler turns each into a FEEL
unary test (`zm_compiler.dmn`), so a cell never holds FEEL an author wrote. A `unique` table
whose rows overlap is an error naming both; in a `first` table, a row an earlier row covers in
every input is never reached: a warning (`table_problems`).
"""

import math
from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import Any

from zm_schema.conditions import CONTROL, NUMBER, TEXT, evaluate, value_problem
from zm_schema.models import FieldCondition, FieldDef, RuleCell, RuleRow, RuleTable

CELL_OPS: dict[str, tuple[str, ...]] = {
    **{t: ("any", "eq", "gt", "gte", "lt", "lte", "between") for t in NUMBER},
    **{t: ("any", "eq", "ne") for t in TEXT},
    "select": ("any", "eq", "ne", "in", "not_in"),
    "yes_no": ("any", "is_true", "is_false"),
}
"""The ops a cell takes, by its input field's type; other types can't be an input."""
FEEL_UNSAFE = ('"', "\\")
"""Refused in a table's text: a FEEL string literal would need them escaped."""
FEEL_WORDS = frozenset(
    "true false null not and or in for if then else some every satisfies instance of function"
    " between return".split()
)
"""FEEL keywords: an input field so named couldn't be read by the table."""
ROW = "zm_row"
"""The DMN output holding the matched row's number, from 1: no table output may take it."""


def var(rule: str, output: str) -> str:
    """The case variable a `rule` step sets for one output of its table."""
    return f"{rule}__{output}"


def uses(doc: Any, key: str) -> list[str]:
    """Where a draft (plain JSON) reads rule table `key`: its steps, conditions and approvers,
    as JSON pointers."""
    found: list[str] = []
    stack: list[tuple[str, Any]] = [("", {k: v for k, v in doc.items() if k != "rules"})]
    while stack:
        at, node = stack.pop()
        if isinstance(node, dict):
            if node.get("rule") == key:
                found.append(at)
            stack += [(f"{at}/{k}", v) for k, v in node.items()]
        elif isinstance(node, list):
            stack += [(f"{at}/{i}", v) for i, v in enumerate(node)]
    return sorted(found)


def default_row(table: RuleTable) -> RuleRow | None:
    """The first row whose every cell is `any`: what the table gives when nothing else matches,
    and what an approver it picks falls back to when its step never ran (`compile.approver`)."""
    return next((r for r in table.rows if all(c.op == "any" for c in r.when)), None)


def look_up(
    table: RuleTable, values: Mapping[str, Any], types: Mapping[str, str]
) -> Mapping[str, Any] | None:
    """The outputs of the row a case's `values` match, as the engine's decision gives them (the
    first; a `unique` table has no two); None when none does. An empty field meets only `any`.
    `types`: each field's type. A row that tests a person can't be read here: `semantic_errors`
    refuses such a table for a priority."""

    def met(key: str, cell: RuleCell) -> bool:
        if cell.op == "any":
            return True
        test = FieldCondition(field=key, op=cell.op, value=cell.value)
        return evaluate(test, values, types)

    return next(
        (r.then for r in table.rows if all(map(met, table.inputs, r.when))),
        None,
    )


# ── a table's own problems ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Problem:
    path: str
    """Under the table, e.g. `rows[2].when[0].value`."""
    message: str
    warning: bool = False


def _text_problem(x: Any) -> str | None:
    if isinstance(x, str) and CONTROL.search(x):
        return "can't hold control characters (line breaks, tabs)"
    if isinstance(x, str) and any(c in x for c in FEEL_UNSAFE):
        return "can't hold \" or \\"
    return None


def output_problem(out_type: str, options: list[str], groups: Set[str], x: Any) -> str | None:
    if out_type == "yes_no":
        return None if isinstance(x, bool) else "needs true or false"
    if out_type == "number":
        ok = isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x)
        return None if ok else "needs a number"
    if not isinstance(x, str) or x == "":
        return "needs text"
    if bad := _text_problem(x):
        return bad
    if out_type == "select" and x not in options:
        return f"'{x}' is not an option of this output"
    if out_type == "group" and x not in groups:
        return f"'{x}' is not a department level or role group, e.g. finance__L3"
    return None


def table_problems(
    table: RuleTable, fields: Mapping[str, FieldDef], groups: Set[str]
) -> list[Problem]:
    """Everything wrong with `table` on its own (paths under it); `groups`: the candidate
    groups the org makes. Rows are checked for overlap and shadowing only when every cell is
    sound."""
    out: list[Problem] = []
    types: list[str] = []
    for i, key in enumerate(table.inputs):
        f = fields.get(key)
        if f is None:
            out.append(Problem(f"inputs[{i}]", f"unknown field '{key}'"))
        elif f.type not in CELL_OPS:
            out.append(Problem(f"inputs[{i}]", f"a rule table can't test a {f.type} field"))
        elif key in FEEL_WORDS:
            out.append(Problem(f"inputs[{i}]", f"'{key}' is a FEEL word: rename the field"))
        elif key in table.inputs[:i]:
            out.append(Problem(f"inputs[{i}]", f"'{key}' is an input twice"))
        types.append(f.type if f is not None and f.type in CELL_OPS else "")
    keys = [o.key for o in table.outputs]
    for i, o in enumerate(table.outputs):
        if o.key in keys[:i]:
            out.append(Problem(f"outputs[{i}].key", f"duplicate output '{o.key}'"))
        if o.key == ROW:
            out.append(Problem(f"outputs[{i}].key", f"'{ROW}' is reserved for the matched row"))
        if (o.type == "select") != bool(o.options):
            msg = (
                "a select output needs options" if o.type == "select" else "only select has options"
            )
            out.append(Problem(f"outputs[{i}].options", msg))
        for oi, opt in enumerate(o.options or []):
            if bad := _text_problem(opt.id):
                out.append(Problem(f"outputs[{i}].options[{oi}].id", f"an option {bad}"))
    sound = not out
    for ri, row in enumerate(table.rows):
        rp = f"rows[{ri}]"
        if len(row.when) != len(table.inputs):
            out.append(Problem(f"{rp}.when", f"needs {len(table.inputs)} cells, one per input"))
            sound = False
        for ci, (cell, ftype) in enumerate(zip(row.when, types, strict=False)):
            if bad := _cell_problem(cell, table.inputs[ci], ftype, fields):
                out.append(Problem(f"{rp}.when[{ci}]", bad))
                sound = False
        if set(row.then) != set(keys):
            out.append(Problem(f"{rp}.then", f"give every output: {', '.join(keys)}"))
        for o in table.outputs:
            if o.key in row.then:
                options = [x.id for x in o.options or []]
                if bad := output_problem(o.type, options, groups, row.then[o.key]):
                    out.append(Problem(f"{rp}.then.{o.key}", bad))
    if sound:
        out += _row_problems(table, types, fields)
    return out


def _cell_problem(
    cell: RuleCell, key: str, ftype: str, fields: Mapping[str, FieldDef]
) -> str | None:
    if not ftype:
        return None  # the input is reported
    if cell.op not in CELL_OPS.get(ftype, ()):
        return f"'{cell.op}' doesn't suit a {ftype} field: use {', '.join(CELL_OPS[ftype])}"
    if cell.op == "any":
        return None if cell.value is None else "'any' takes no value"
    f = fields[key]
    options = None if f.options_from is not None else [o.id for o in f.options or []]
    c = FieldCondition(field=key, op=cell.op, value=cell.value)
    if bad := value_problem(c, ftype, options):
        return bad
    values = cell.value if isinstance(cell.value, list) else [cell.value]
    return next((f"a value {bad}" for v in values if (bad := _text_problem(v))), None)


# ── overlap and shadowing ────────────────────────────────────────────────────

INF = math.inf


@dataclass(frozen=True)
class _Range:
    lo: float
    lo_in: bool
    hi: float
    hi_in: bool


@dataclass(frozen=True)
class _Set:
    """`values` (`out` False), or everything but them (`out` True)."""

    values: frozenset[Any]
    out: bool


def _shape(cell: RuleCell, ftype: str, options: list[str]) -> _Range | _Set:
    """The values a cell matches. A select's are its options; text's are endless."""
    op, x = cell.op, cell.value
    if ftype in NUMBER:
        return {
            "any": _Range(-INF, False, INF, False),
            "eq": _Range(x, True, x, True),  # type: ignore[arg-type]
            "gt": _Range(x, False, INF, False),  # type: ignore[arg-type]
            "gte": _Range(x, True, INF, False),  # type: ignore[arg-type]
            "lt": _Range(-INF, False, x, False),  # type: ignore[arg-type]
            "lte": _Range(-INF, False, x, True),  # type: ignore[arg-type]
        }.get(op) or _Range(x[0], True, x[1], True)  # type: ignore[index]
    if op in ("is_true", "is_false"):
        found = _Set(frozenset({op == "is_true"}), False)
    elif op == "any":
        found = _Set(frozenset(), True)
    else:
        many = frozenset(x if isinstance(x, list) else [x])
        found = _Set(many, op in ("ne", "not_in"))
    if ftype == "select" and found.out:  # a finite domain: name what's left
        return _Set(frozenset(options) - found.values, False)
    return found


def _meet(a: _Range | _Set, b: _Range | _Set) -> bool:
    """Some value matches both."""
    if isinstance(a, _Range) and isinstance(b, _Range):
        lo, hi = max(a.lo, b.lo), min(a.hi, b.hi)
        if lo != hi:
            return lo < hi
        return (
            (a.lo < lo or a.lo_in)
            and (b.lo < lo or b.lo_in)
            and (a.hi > hi or a.hi_in)
            and (b.hi > hi or b.hi_in)
        )
    assert isinstance(a, _Set) and isinstance(b, _Set)
    if a.out and b.out:
        return True  # endless text: something is in neither list
    if a.out:
        return bool(b.values - a.values)
    if b.out:
        return bool(a.values - b.values)
    return bool(a.values & b.values)


def _covers(big: _Range | _Set, small: _Range | _Set) -> bool:
    """Every value `small` matches, `big` matches too."""
    if isinstance(big, _Range) and isinstance(small, _Range):
        lo_ok = big.lo < small.lo or (big.lo == small.lo and (big.lo_in or not small.lo_in))
        hi_ok = big.hi > small.hi or (big.hi == small.hi and (big.hi_in or not small.hi_in))
        return lo_ok and hi_ok
    assert isinstance(big, _Set) and isinstance(small, _Set)
    if small.out:
        return big.out and big.values <= small.values
    return not (small.values & big.values) if big.out else small.values <= big.values


def _row_problems(
    table: RuleTable, types: list[str], fields: Mapping[str, FieldDef]
) -> list[Problem]:
    options = [[o.id for o in fields[k].options or []] for k in table.inputs]
    shapes = [
        [_shape(c, t, opts) for c, t, opts in zip(row.when, types, options, strict=True)]
        for row in table.rows
    ]
    out: list[Problem] = []
    for j, mine in enumerate(shapes):
        for i, earlier in enumerate(shapes[:j]):
            if table.hit == "unique" and all(map(_meet, earlier, mine)):
                msg = f"rows {i + 1} and {j + 1} overlap: a case can match both (hit unique)"
                out.append(Problem(f"rows[{j}]", msg))
            # shortcut: only one earlier row covering this one is found, not several together;
            # check the union of earlier rows if authors trip over the gap
            elif table.hit == "first" and all(map(_covers, earlier, mine)):
                msg = f"row {j + 1} is never reached: row {i + 1} matches every case it does"
                out.append(Problem(f"rows[{j}]", msg, warning=True))
                break
    return out
