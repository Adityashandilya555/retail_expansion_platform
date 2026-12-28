"""Rule tables (#228): which cell ops suit which input, a table's own problems, and the overlap
and shadow checks of its rows.

A cell is a #214 op on its input (`CELL_OPS`), or `any`; the compiler turns each into a FEEL
unary test (`zm_compiler.dmn`), so a cell never holds FEEL an author wrote. A `unique` table
whose rows overlap is an error naming both; in a `first` table, a row an earlier row covers in
every input is never reached: a warning (`table_problems`), as are the values no row covers
(`gaps`, issue 498).

A table of any other `hit` takes every row that matches (issue 557). The engine only says which
rows those are, in row order; `collected` makes the one value they give, which the worker writes
to the table's `into` field.

A person is an input too: `initiator`, or a user field. The engine holds their groups (`person_var`,
`,finance__L3,legal__L1,`), and an `is` cell tests them.
"""

import math
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from operator import eq
from typing import Any

from zm_schema.conditions import (
    CONTROL,
    NUMBER,
    OR_TODAY,
    TEXT,
    evaluate,
    from_today,
    value_problem,
)
from zm_schema.forms import percent_checks
from zm_schema.groups import group_id, region_group, role_group
from zm_schema.models import FieldCondition, FieldDef, Org, PersonIs, RuleCell, RuleRow, RuleTable

CELL_OPS: dict[str, tuple[str, ...]] = {
    **{t: ("any", "eq", "gt", "gte", "lt", "lte", "between") for t in NUMBER},
    **{t: ("any", "eq", "ne") for t in TEXT},
    "select": ("any", "eq", "ne", "in", "not_in"),
    "yes_no": ("any", "is_true", "is_false"),
    "date": ("any", "before", "after", "on_or_before", "on_or_after", "between"),
    "user": ("any", "is"),
}
"""The ops a cell takes, by its input field's type; other types can't be an input."""
INITIATOR = "initiator"
"""The input that is whoever started the case (issue 498); its type is `user`."""
FEEL_UNSAFE = ('"', "\\")
"""Refused in a table's text: a FEEL string literal would need them escaped."""
FEEL_WORDS = frozenset(
    "true false null not and or in for if then else some every satisfies instance of function"
    " between return".split()
)
"""FEEL keywords: an input field so named couldn't be read by the table."""
COLLECT_INTO = {
    "collect": ("multi_select",),
    "sum": ("number", "currency", "percent"),
    "highest": ("number", "currency", "percent"),
    "lowest": ("number", "currency", "percent"),
    "count": ("number",),
}
"""The `hit`s that take every row that matches (issue 557) -> the field types `into` can be."""
ROW = "zm_row"
"""The DMN output holding the matched row's number, from 1: no table output may take it."""


def var(rule: str, output: str) -> str:
    """The case variable a `rule` step sets for one output of its table."""
    return f"{rule}__{output}"


def found_var(step: str) -> str:
    """The case variable holding the rows a step's collecting table matched, e.g. `[1, 3]`."""
    return f"zm_found__{step}"


def collected(table: Mapping[str, Any], rows: Iterable[int]) -> Any:
    """What the matched rows (from 1, in row order) of a collecting table (plain JSON) give."""
    given = [next(iter(table["rows"][n - 1]["then"].values())) for n in rows]
    match table["hit"]:
        case "collect":
            return list(dict.fromkeys(given))
        case "count":
            return len(given)
        case "sum":  # in decimals: 0.1 + 0.2 is 0.3
            total = sum((Decimal(str(x)) for x in given), Decimal(0))
            return int(total) if total == total.to_integral_value() else float(total)
        case "highest":
            return max(given, default=None)
        case "lowest":
            return min(given, default=None)
    raise ValueError(f"hit {table['hit']!r} doesn't collect")


def rule_fills(rules: Mapping[str, RuleTable], rule: str) -> set[str]:
    """The field a rule step of table `rule` fills (issue 557); most fill none."""
    table = rules.get(rule)
    return {table.into} if table is not None and table.into is not None else set()


def person_var(key: str) -> str:
    """The case variable holding the groups of the person an input names (issue 498)."""
    return f"{key}_groups"


def _people(doc: Any) -> list[dict[str, Any]]:
    """Whom each `{person, is}` rule of a workflow (plain JSON) is about, but the initiator."""
    out: list[dict[str, Any]] = []
    stack: list[Any] = [doc.get("flows"), doc.get("subflows")]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            if "is" in x and isinstance(x.get("person"), dict):
                out.append(x["person"])
            stack += x.values()
        elif isinstance(x, list):
            stack += x
    return out


def asks_role(doc: Any) -> bool:
    """Whether some rule asks if a person holds a role."""
    stack: list[Any] = [doc.get("flows"), doc.get("subflows")]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            if "person" in x and isinstance(x.get("is"), dict) and x["is"].get("role"):
                return True
            stack += x.values()
        elif isinstance(x, list):
            stack += x
    return False


def doers_read(doc: Any) -> set[str]:
    """The steps whose doer some rule of a workflow (plain JSON) reads (issue 493)."""
    return {str(p["did"]) for p in _people(doc) if "did" in p}


def person_inputs(doc: Any) -> set[str]:
    """The user fields a workflow's (plain JSON) rule tables and rules read a person's place of."""
    fields = doc.get("fields") or {}
    read = {k for t in (doc.get("rules") or {}).values() for k in t.get("inputs") or []}
    read |= {str(p["field"]) for p in _people(doc) if "field" in p}
    return {k for k in read if (fields.get(k) or {}).get("type") == "user"}


def input_type(key: str, fields: Mapping[str, FieldDef]) -> str | None:
    """The type of a table's input; None for a field the draft doesn't have."""
    if key == INITIATOR:
        return "user"
    return fields[key].type if key in fields else None


Place = tuple[str, int, str | None]
"""One membership: a department, the level in it and its region, if any."""


def places(org: Org) -> list[Place]:
    """Every membership a person can have."""
    regions = [None, *(r.key for r in org.regions)]
    return [(d.key, lv.n, r) for d in org.departments for lv in d.levels for r in regions]


def fits(who: PersonIs, place: Place) -> bool:
    department, level, region = place
    return (
        who.department in (None, department)
        and (who.level is None or level == who.level or (who.or_above and level > who.level))
        and who.region in (None, region)
    )


def person_groups(who: PersonIs, org: Org) -> list[str]:
    """The groups of which a person `who` describes holds one."""
    found = [p for p in places(org) if fits(who, p)]
    if who.region is None:
        return list(dict.fromkeys(group_id(d, n) for d, n, _ in found))
    return [region_group(d, n, who.region) for d, n, _ in found]


def org_groups(org: Org) -> set[str]:
    """The candidate groups the org makes, region-wise ones aside: what a `group` output gives."""
    return {group_id(d, n) for d, n, _ in places(org)} | {role_group(r.key) for r in org.roles}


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
    table: RuleTable, fields: Mapping[str, FieldDef], org: Org | None = None
) -> list[Problem]:
    """Everything wrong with `table` on its own (paths under it), in the client's `org`. Rows are
    checked for overlap, shadowing and what they leave uncovered only when every cell is sound."""
    out: list[Problem] = []
    types: list[str] = []
    groups = org_groups(org) if org is not None else set()
    for i, key in enumerate(table.inputs):
        ftype = input_type(key, fields)
        if ftype is None:
            out.append(Problem(f"inputs[{i}]", f"unknown field '{key}'"))
        elif ftype not in CELL_OPS:
            out.append(Problem(f"inputs[{i}]", f"a rule table can't test a {ftype} field"))
        elif key in fields and fields[key].multiple:
            out.append(Problem(f"inputs[{i}]", f"'{key}' can hold several: a cell tests one"))
        elif key in FEEL_WORDS:
            out.append(Problem(f"inputs[{i}]", f"'{key}' is a FEEL word: rename the field"))
        elif key in table.inputs[:i]:
            out.append(Problem(f"inputs[{i}]", f"'{key}' is an input twice"))
        types.append(ftype if ftype in CELL_OPS else "")
    out += _into_problems(table, fields)
    if table.hit == "unique" and "user" in types:
        msg = "someone in two departments can match two rows: use hit first"
        out.append(Problem("hit", msg))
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
            if bad := _cell_problem(cell, table.inputs[ci], ftype, fields, org):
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
        out += _row_problems(table, types, fields, org)
        if table.ask is None:  # else a person answers for what no row covers
            fix = "add a row, a default row (every cell 'any') or who to ask (`ask`)"
            found = gaps(table, fields, org)
            if found is None:
                fix = "a default row (every cell 'any') or who to ask (`ask`) settles it"
                out.append(Problem("rows", f"{UNCHECKED}: {fix}", warning=True))
            for gap in found or []:
                out.append(Problem("rows", f"no row covers {gap}: {fix}", warning=True))
    return out


def _into_problems(table: RuleTable, fields: Mapping[str, FieldDef]) -> list[Problem]:
    """Issue 557: a collecting table has one output, and a field its result can fill."""
    fits = COLLECT_INTO.get(table.hit)
    if fits is None:
        msg = f"hit {table.hit} gives its outputs: only {', '.join(COLLECT_INTO)} fill a field"
        return [Problem("into", msg)] if table.into is not None else []
    out = []
    if len(table.outputs) != 1:
        out.append(Problem("outputs", f"hit {table.hit} takes one output: use a table for each"))
    given = table.outputs[0]
    if table.hit in ("sum", "highest", "lowest") and given.type != "number":
        out.append(Problem("outputs[0].type", f"hit {table.hit} needs a number output"))
    if table.hit == "collect" and given.type not in ("text", "select", "group"):
        out.append(Problem("outputs[0].type", "hit collect needs a text, select or group output"))
    f = fields.get(table.into or "")
    if table.into is None:
        out.append(Problem("into", f"hit {table.hit} needs `into`: the field its result fills"))
    elif f is None:
        out.append(Problem("into", f"unknown field '{table.into}'"))
    elif f.type not in fits:
        msg = f"hit {table.hit} fills a {' or '.join(fits)} field, and '{table.into}' is {f.type}"
        out.append(Problem("into", msg))
    elif table.into in table.inputs:
        out.append(Problem("into", f"'{table.into}' is an input of this table too"))
    elif table.hit == "collect" and f.options_from is not None:
        out.append(
            Problem("into", f"'{table.into}' takes its options from a list: give it its own")
        )
    elif table.hit == "collect":
        options = {o.id for o in f.options or []}
        for ri, row in enumerate(table.rows):
            x = row.then.get(given.key)
            if x is not None and x not in options:
                at = f"rows[{ri}].then.{given.key}"
                out.append(Problem(at, f"'{x}' is not an option of '{table.into}'"))
    return out


def _cell_problem(
    cell: RuleCell,
    key: str,
    ftype: str,
    fields: Mapping[str, FieldDef],
    org: Org | None = None,
) -> str | None:
    if not ftype:
        return None  # the input is reported
    if cell.op not in CELL_OPS.get(ftype, ()):
        return f"'{cell.op}' doesn't suit a {ftype} field: use {', '.join(CELL_OPS[ftype])}"
    if cell.op == "any":
        return None if cell.value is None else "'any' takes no value"
    if cell.op == "is":
        who = cell.value
        if not isinstance(who, PersonIs) or who == PersonIs(or_above=who.or_above):
            return "'is' needs a department, a level or a region"
        if org is not None and not person_groups(who, org):
            return "nobody can be that: no such department, level or region"
        return None
    if isinstance(cell.value, PersonIs):
        return f"'{cell.op}' doesn't take a person"
    f = fields[key]
    options = None if f.options_from is not None else [o.id for o in f.options or []]
    c = FieldCondition(field=key, op=cell.op, value=cell.value)
    if bad := value_problem(c, ftype, options):
        return bad.removesuffix(OR_TODAY)
    values = cell.value if isinstance(cell.value, list) else [cell.value]
    if ftype == "date" and any(from_today(v) is not None for v in values):  # issue 497
        return "a rule table compares with calendar dates (YYYY-MM-DD), not with today"
    return next((f"a value {bad}" for v in values if (bad := _text_problem(v))), None)


# ── overlap, shadowing and gaps ──────────────────────────────────────────────

INF = math.inf
FIRST_DAY, LAST_DAY = date.min.toordinal(), date.max.toordinal()
MAX_GAPS = 5
"""At most this many uncovered combinations are named."""
MAX_PIECES = 2000
"""With more pieces than this left and rows still to check, `gaps` gives up on that order."""
UNCHECKED = "the table is too large to check for combinations no row covers"


@dataclass(frozen=True)
class _Range:
    """Numbers, or days by their ordinal; `whole`: only whole ones count (days, ratings)."""

    lo: float
    lo_in: bool
    hi: float
    hi_in: bool
    whole: bool = False


@dataclass(frozen=True)
class _Set:
    """`values` (`out` False), or everything but them (`out` True)."""

    values: frozenset[Any]
    out: bool


_Shape = _Range | _Set


def _range(lo: float, lo_in: bool, hi: float, hi_in: bool, whole: bool) -> _Range | None:
    """The range, None when nothing is in it; one of whole values ends on them (above 2.5 is
    from 3)."""
    if whole:
        if lo != -INF:
            lo, lo_in = math.ceil(lo) if lo_in else math.floor(lo) + 1, True
        if hi != INF:
            hi, hi_in = math.floor(hi) if hi_in else math.ceil(hi) - 1, True
    if lo > hi or (lo == hi and not (lo_in and hi_in)):
        return None
    return _Range(lo, lo_in, hi, hi_in, whole)


def _and(a: _Shape, b: _Shape) -> _Shape | None:
    """What both match; None for nothing."""
    if isinstance(a, _Range) and isinstance(b, _Range):
        lo, hi = max(a.lo, b.lo), min(a.hi, b.hi)
        lo_in = (a.lo < lo or a.lo_in) and (b.lo < lo or b.lo_in)
        hi_in = (a.hi > hi or a.hi_in) and (b.hi > hi or b.hi_in)
        return _range(lo, lo_in, hi, hi_in, a.whole)
    assert isinstance(a, _Set) and isinstance(b, _Set)
    if a.out and b.out:
        return _Set(a.values | b.values, True)  # endless text: something is in neither list
    if a.out or b.out:
        inside, outside = (b, a) if a.out else (a, b)
        both = inside.values - outside.values
    else:
        both = a.values & b.values
    return _Set(both, False) if both else None


def _minus(a: _Shape, b: _Shape) -> list[_Shape]:
    """What `a` matches and `b` doesn't."""
    if isinstance(b, _Set):
        rest = [_and(a, _Set(b.values, not b.out))]
    else:
        below = _Range(-INF, False, b.lo, not b.lo_in, b.whole)
        above = _Range(b.hi, not b.hi_in, INF, False, b.whole)
        rest = [_and(a, below), _and(a, above)]
    return [x for x in rest if x is not None]


def _domain(key: str, ftype: str, fields: Mapping[str, FieldDef], org: Org | None) -> _Shape:
    """Every value an input can hold, a blank one aside. A select's are its options, and a person's
    their membership; text, and a select whose options are a list's rows, are endless."""
    if ftype == "user":
        return _Set(frozenset(places(org) if org is not None else ()), org is None)
    f = fields[key]
    if ftype == "yes_no":
        return _Set(frozenset({True, False}), False)
    if ftype == "select" and f.options_from is None:
        return _Set(frozenset(o.id for o in f.options or []), False)
    if ftype not in NUMBER and ftype != "date":
        return _Set(frozenset(), True)
    if ftype == "rating":
        return _Range(1, True, 5, True, True)
    if ftype == "date":
        return _Range(FIRST_DAY, True, LAST_DAY, True, True)
    checks = f.validate_.model_dump(exclude_none=True) if f.validate_ else {}
    # a limit that isn't a number (another field's value) isn't known here
    checks = {k: checks[k] for k in ("min", "max") if isinstance(checks.get(k), int | float)}
    if ftype == "percent":
        checks = percent_checks(checks)
    lo, hi = checks.get("min", -INF), checks.get("max", INF)
    return _Range(lo, lo > -INF, hi, hi < INF)


def _shape(cell: RuleCell, domain: _Shape) -> _Shape | None:
    """The values of `domain` a cell matches; None when it matches none of them."""
    op, x = cell.op, cell.value
    if op == "any":
        return domain
    if isinstance(domain, _Range):
        low, high = x if isinstance(x, list) else (x, x)
        if isinstance(low, str) and isinstance(high, str):
            low, high = date.fromisoformat(low).toordinal(), date.fromisoformat(high).toordinal()
        from_ = op in ("eq", "gt", "gte", "after", "on_or_after", "between")
        until = op in ("eq", "lt", "lte", "before", "on_or_before", "between")
        found: _Shape = _Range(
            low if from_ else -INF,  # type: ignore[arg-type]
            from_ and op not in ("gt", "after"),
            high if until else INF,  # type: ignore[arg-type]
            until and op not in ("lt", "before"),
            domain.whole,
        )
    elif isinstance(x, PersonIs):
        found = _Set(frozenset(p for p in domain.values if fits(x, p)), False)
    elif op in ("is_true", "is_false"):
        found = _Set(frozenset({op == "is_true"}), False)
    else:
        found = _Set(frozenset(x if isinstance(x, list) else [x]), op in ("ne", "not_in"))
    return _and(domain, found)


def _row_shapes(
    table: RuleTable, types: Sequence[str], fields: Mapping[str, FieldDef], org: Org | None
) -> tuple[list[_Shape], list[list[_Shape] | None]]:
    """What each input can hold, and what each row matches of it (None: nothing at all)."""
    domains = [_domain(k, t, fields, org) for k, t in zip(table.inputs, types, strict=True)]
    rows = [[_shape(c, d) for c, d in zip(r.when, domains, strict=True)] for r in table.rows]
    return domains, [None if None in row else row for row in rows]  # type: ignore[misc]


def _row_problems(
    table: RuleTable, types: list[str], fields: Mapping[str, FieldDef], org: Org | None
) -> list[Problem]:
    shapes = _row_shapes(table, types, fields, org)[1]
    out: list[Problem] = []
    for j, mine in enumerate(shapes):
        for i, earlier in enumerate(shapes[:j]):
            if mine is None or earlier is None:
                continue
            if table.hit == "unique" and None not in map(_and, earlier, mine):
                msg = f"rows {i + 1} and {j + 1} overlap: a case can match both (hit unique)"
                out.append(Problem(f"rows[{j}]", msg))
            # shortcut: only one earlier row covering this one is found, not several together;
            # check the union of earlier rows if authors trip over the gap
            elif table.hit == "first" and not any(map(_minus, mine, earlier)):
                msg = f"row {j + 1} is never reached: row {i + 1} matches every case it does"
                out.append(Problem(f"rows[{j}]", msg, warning=True))
                break
    return out


def gaps(
    table: RuleTable, fields: Mapping[str, FieldDef], org: Org | None = None
) -> list[str] | None:
    """The combinations of inputs no row of a sound `table` covers, in words (issue 498), e.g.
    "Region North, Amount above 5,000,000". An input left blank isn't listed: only `any`
    matches one. None: too large a table to say, so nothing is known of what it leaves."""
    if default_row(table) is not None or table.hit in ("collect", "sum", "count"):
        return []  # an empty list, a sum of 0 and a count of 0 are answers too (issue 557)
    types = [input_type(k, fields) or "" for k in table.inputs]
    domains, rows = _row_shapes(table, types, fields, org)
    sound = [row for row in rows if row is not None]
    left = _left(domains, sound)
    if left is None:  # the rows with the most `any` first: they take the most, in few pieces
        left = _left(domains, sorted(sound, key=lambda row: -sum(map(eq, row, domains))))
    if left is None:
        return None
    found = [_words(box, domains, table.inputs, fields, org) for box in left[:MAX_GAPS]]
    more = len(left) - MAX_GAPS
    return found + ([f"{more} more combinations"] if more > 0 else [])


def _left(domains: list[_Shape], rows: Sequence[list[_Shape]]) -> list[list[_Shape]] | None:
    """What `rows` leave of `domains`, in pieces that don't overlap; None past `MAX_PIECES`."""
    left = [domains]
    for row in rows:
        if len(left) > MAX_PIECES:
            return None
        rest: list[list[_Shape]] = []
        for box in left:
            both = [_and(a, b) for a, b in zip(box, row, strict=True)]
            if None in both:  # the row takes nothing from it
                rest.append(box)
                continue
            for i, cell in enumerate(row):  # what the row takes up to here, less this cell
                rest += [[*both[:i], part, *box[i + 1 :]] for part in _minus(box[i], cell)]  # type: ignore[list-item]
        left = rest
    return left


def _words(
    box: Sequence[_Shape],
    domains: Sequence[_Shape],
    keys: Sequence[str],
    fields: Mapping[str, FieldDef],
    org: Org | None,
) -> str:
    said = []
    for shape, domain, key in zip(box, domains, keys, strict=True):
        if shape == domain:
            continue
        label = "whoever started it" if key == INITIATOR else fields[key].label
        if isinstance(shape, _Range):
            said.append(f"{label} {_range_words(shape, day=fields[key].type == 'date')}")
        elif key == INITIATOR or fields[key].type == "user":
            said.append(f"{label} in {_people_words(shape.values, org)}")
        else:
            names = {o.id: o.label for o in fields[key].options or []} | {True: "yes", False: "no"}
            values = " or ".join(sorted(str(names.get(v, v)) for v in shape.values))
            said.append(f"{label} {'other than ' if shape.out else ''}{values}")
    return ", ".join(said) or "anything"


def _range_words(r: _Range, *, day: bool) -> str:
    def say(x: float) -> str:
        return date.fromordinal(int(x)).isoformat() if day else f"{x:,}"

    if r.lo == r.hi:
        return say(r.lo)
    first, last = (FIRST_DAY, LAST_DAY) if day else (-INF, INF)
    low = "" if r.lo == first else f"{'from' if r.lo_in else 'above'} {say(r.lo)}"
    high = "" if r.hi == last else f"{'up to' if r.hi_in else 'below'} {say(r.hi)}"
    return " ".join(filter(None, (low, high)))


def _people_words(found: Iterable[Place], org: Org | None) -> str:
    """e.g. "Finance L1 or L2 or Legal": a department alone is all of its levels."""
    assert org is not None
    held, said = set(found), []
    for d in org.departments:
        every = [p for p in places(org) if p[0] == d.key]
        mine = [p for p in every if p in held]
        if mine == every:
            said.append(d.name)
        elif mine:
            regions = {r.key: r.name for r in org.regions}
            whole = {n for n in {p[1] for p in mine} if all(p in held for p in every if p[1] == n)}
            said += [f"{d.name} L{n}" for n in sorted(whole)]
            said += [
                f"{d.name} L{n} ({regions.get(r or '', 'no region')})"
                for _, n, r in mine
                if n not in whole
            ]
    return " or ".join(said)
