"""Typed rule conditions (#214, schema v2): which ops suit which field type, what each means, and
the v1 → v2 rule migration.

One meaning, three places: `evaluate` here (the API, simulation, forms), the JUEL the compiler
emits (`zm_compiler.conditions`), and #221's TypeScript evaluator. `tests/condition_vectors.json`
holds the cases all of them must agree on. The meaning:
- A comparison on an unset field (or against an unset `{field}`) is false, `ne` and `not_in`
  included, or true with `if_empty: match` (issue 492). With `if_empty: {ask}` a person fills the
  field before the rule is read, so it is as false until then.
- Text, select, date and user values count as unset when empty (""), lists when they have no
  items. A number or yes_no never holds "" (the form schema refuses it), so what a rule says of
  one is undefined: the JUEL has no `''` guard there (it would coerce '' to 0, or to false for
  `is_false`), and `evaluate` just calls it unset rather than fail.
- A date may be compared with today, `today` or an offset from it (`P30D`, `-P1M`), as a form's
  date limits are written (issue 497). Today is the date in the client's timezone
  (`org.calendar.timezone`) at the moment the rule is read, never one stored before: the engine
  works it out in the expression, the form and the API from their clock.
- multi_select and checklist reach the engine as comma-wrapped strings (`,a,b,`, see
  `engine_value`), as `initiator_groups` does: the engine takes no lists (D5).
- A line_items field is tested by its total (`{sum}`, unset until every row has an amount) or
  its number of rows (`{count}`, 0 until it is filled, as a for-each counts it). The engine holds
  them as `<field>_sum` and `<field>_count`.
"""

import math
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from zm_schema.blocks import count_var, for_each_count, sum_var
from zm_schema.formula import Sum
from zm_schema.formula import evaluate as compute
from zm_schema.groups import did_var, level_groups, place_groups
from zm_schema.models import (
    AllOf,
    AnyOf,
    AskEmpty,
    Condition,
    CountCondition,
    FieldCondition,
    FieldDef,
    FieldRef,
    InitiatorAtLeastRule,
    InitiatorInRule,
    LegacyRule,
    LevelPerformer,
    LimitRef,
    NotOf,
    OutcomeRule,
    PersonDid,
    PersonField,
    PersonRule,
    RuleOutputRule,
    StageRule,
    SumCondition,
)

FieldLeaf = FieldCondition | SumCondition | CountCondition
"""The leaves that test a field."""

NUMBER = {"number", "currency", "percent", "rating", "computed"}
TEXT = {"text", "textarea"}
LIST = {"multi_select", "checklist"}

OPS: dict[str, tuple[str, ...]] = {
    **{t: ("eq", "ne", "gt", "gte", "lt", "lte", "between", "is_set", "is_empty") for t in NUMBER},
    **{t: ("eq", "ne", "contains", "is_set", "is_empty") for t in TEXT},
    "select": ("eq", "ne", "in", "not_in", "is_set", "is_empty"),
    **{t: ("contains", "contains_any", "contains_all", "is_set", "is_empty") for t in LIST},
    "yes_no": ("is_true", "is_false", "is_set", "is_empty"),
    "date": ("before", "after", "on_or_before", "on_or_after", "is_set", "is_empty"),
    "user": ("is_set", "is_empty"),
    "document": ("is_uploaded", "is_set", "is_empty"),
    **dict.fromkeys(("address", "date_range", "lookup", "line_items"), ("is_set", "is_empty")),
}
"""The ops a field of each type takes; an info field holds no value, so none. A line_items field's
rows are compared by its `{sum}` or `{count}`."""
FILLED = "filled"
"""What the engine holds of a filled object it can't take whole (an address, a list's rows)."""
OBJECT = {"address", "date_range", "lookup", "line_items"}
EMPTINESS = {"is_set", "is_empty", "is_uploaded"}

NO_VALUE = {"is_set", "is_empty", "is_true", "is_false", "is_uploaded"}
CHOICES = {"in", "not_in", "contains_any", "contains_all"}
MAX_DEPTH = 4
MAX_LEAVES = 20
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EL_RESERVED = frozenset(
    "and or not eq ne lt gt le ge true false null empty div mod instanceof".split()
)
"""EL's reserved words (JSR-245 1.17): a field so named can't be a rule variable."""
ENGINE_NAMES = frozenset(
    {"execution", "task", "authenticatedUserId", "externalTask"}  # VariableScopeElResolver
    | {"stage", "case_status", "initiator", "initiator_groups"}  # the compiler and API set them
)
"""Names Operaton resolves to its own objects before variables (VariableScopeElResolver.java:
64-100), and variables the compiler's listeners or the API set: a field so named reads those."""
UNREADABLE = EL_RESERVED | ENGINE_NAMES
MAX_ENGINE_TEXT = 4000
"""Operaton keeps a String variable in TEXT_ varchar(4000) (activiti.postgres.create.engine.sql:
222): a longer value goes as null, which a rule reads as empty."""
OR_TODAY = ", `today` or an offset from it like P30D or -P1M"
MAX_YEARS = 100
"""The furthest from today a rule may look (issue 497)."""
MAX_LONG = 2**63 - 1
"""JUEL parses an integer literal as a Java long (Parser.java:140-147)."""
CONTROL = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]")
"""What XML 1.0 refuses (control characters, lone surrogates, U+FFFE/FFFF), plus tab, newline
and DEL: the BPMN carries rule values as XML text."""
CHECKED = "yes"
"""A checklist item counts as ticked when its answer is `yes` (`no` and `na` don't)."""


# ── values ───────────────────────────────────────────────────────────────────


def _items(value: Any) -> set[str] | None:
    """A multi_select or checklist value as its set of items: a list, a checklist object
    (`{item: yes|no|na}`) or the engine's comma-wrapped string."""
    if value is None:
        return None
    if isinstance(value, str):
        return {x for x in value.split(",") if x}
    if isinstance(value, dict):
        return {k for k, v in value.items() if v == CHECKED}
    return {str(x) for x in value}


def _is_document(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("key"), str) and "sha256" in value


def engine_value(value: Any) -> Any:
    """A form value as the engine can hold it (D5): a list of options or a checklist becomes
    `,a,b,`; an uploaded document its storage key. Other objects and lists can't go: only that
    there is one (`FILLED`), or None. A checklist nobody answered is None, one with nothing ticked
    `,,`: both are empty to a rule, but only the first is asked for (issue 492)."""
    if value == {}:
        return None
    if _is_document(value):
        return value["key"]
    if isinstance(value, list) and value and all(_is_document(x) for x in value):
        return ",".join(x["key"] for x in value)  # a slot's files (#221): set when there is one
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return "," + ",".join(value) + ","
    if isinstance(value, dict) and all(v in ("yes", "no", "na") for v in value.values()):
        return "," + ",".join(sorted(_items(value) or ())) + ","
    if isinstance(value, dict | list):
        return FILLED if _set(value) else None
    return value


def rows_sum(rows: Any) -> float | None:
    """The total of a line_items value, as a formula's `sum()`: None until every row has one."""
    return compute(Sum("rows"), {"rows": rows})


def rows_value(name: str, rows: Any) -> float | None:
    """What the engine holds under `name`, a `count_var` or `sum_var`, for a list's value."""
    return for_each_count(rows) if name.endswith(count_var("")) else rows_sum(rows)


def rows_vars(node: Any) -> set[str]:
    """The `count_var` and `sum_var` names the `{count}` and `{sum}` rules in `node` (any part of
    a workflow as JSON) read."""
    out: set[str] = set()
    stack = [node]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            for key, var in (("count", count_var), ("sum", sum_var)):
                if "op" in x and isinstance(x.get(key), str):
                    out.add(var(x[key]))
            stack += x.values()
        elif isinstance(x, list):
            stack += x
    return out


def _set(value: Any) -> bool:
    """Filled: not None, not "", a list (as a set of items, or a slot's files) with something in
    it, an object with a part that is filled (an address may be `{"text": ""}`)."""
    if isinstance(value, dict):
        return any(map(_set, value.values()))
    return value is not None and value not in ("", set(), [])


# ── today (issue 497) ────────────────────────────────────────────────────────

_FROM_TODAY = re.compile(r"^(?:today|([+-]?)P(\d{1,4})([DWMY]))$")


def from_today(x: Any) -> tuple[int, int] | None:
    """(months, days) from today that `today` or an offset (`P30D`, `-P2W`, `P1M`, `-P1Y`) means;
    None for anything else, a calendar date too. Months first: 31 January and a month is the last
    day of February."""
    m = _FROM_TODAY.match(x) if isinstance(x, str) else None
    if m is None:
        return None
    n = int(m[2] or 0) * (-1 if m[1] == "-" else 1)
    unit = m[3] or "D"
    if unit in "DW":
        return 0, n * (7 if unit == "W" else 1)
    return n * (12 if unit == "Y" else 1), 0


def day_from(today: date, months: int, days: int) -> date:
    """`today` moved by months, then days (`from_today`)."""
    at = today.month - 1 + months
    y, m = today.year + at // 12, at % 12 + 1
    last = (date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(today.day, last)) + timedelta(days=days)


def today_in(zone: str, now: datetime | None = None) -> date:
    """The date it is in the client's timezone (at `now`, which has one)."""
    return (now or datetime.now(UTC)).astimezone(ZoneInfo(zone)).date()


def limit_var(key: str) -> str:
    """The case variable holding the limit a case started with (issue 494)."""
    return f"zm_limit__{key}"


def limits_of(cond: Condition) -> list[str]:
    """The limits `cond` compares with (issue 494)."""
    found = (getattr(leaf, "value", None) for leaf in leaves(cond))
    return [x.limit for x in found if isinstance(x, LimitRef)]


def reads_today(cond: Condition) -> bool:
    """Whether some part of `cond` compares a date with today."""
    return any(from_today(getattr(leaf, "value", None)) is not None and _on_date(leaf)
               for leaf in leaves(cond))  # fmt: skip


def _on_date(leaf: Condition) -> bool:
    return isinstance(leaf, FieldCondition) and leaf.op in OPS["date"]


# ── evaluation ───────────────────────────────────────────────────────────────


def evaluate(
    cond: Condition,
    values: Mapping[str, Any],
    types: Mapping[str, str],
    levels: Mapping[str, Iterable[int]] | None = None,
    today: date | None = None,
) -> bool:
    """Whether `cond` holds for a case's `values` (form values by field key, or as the engine
    holds them, but a line_items field always as its rows; plus `initiator_groups`, a person's
    groups under `person_name` (issue 493),
    `<task>_outcome`, `<stage>_result` and a rule table's `<rule>__<output>`). `types`: each
    field's type; `levels`: each department's level numbers, for the initiator checks; `today`:
    the client's date now (`today_in`), without which comparing a date with today raises
    ValueError, as a `legacy` rule does: neither can be evaluated here."""
    if isinstance(cond, AllOf):
        return all(evaluate(c, values, types, levels, today) for c in cond.all)
    if isinstance(cond, AnyOf):
        return any(evaluate(c, values, types, levels, today) for c in cond.any)
    if isinstance(cond, NotOf):
        return not evaluate(cond.not_, values, types, levels, today)
    if isinstance(cond, InitiatorAtLeastRule):
        dl = cond.initiator_at_least
        groups = level_groups(levels or {}, dl.department, dl.level, or_above=True)
        return bool(_items(values.get("initiator_groups")) & set(groups))
    if isinstance(cond, InitiatorInRule):
        groups = level_groups(levels or {}, cond.initiator_in, 1, or_above=True)
        return bool(_items(values.get("initiator_groups")) & set(groups))
    if isinstance(cond, PersonRule):
        held = values.get(person_name(cond))
        if held is None:
            return cond.if_empty == "match"
        return bool((_items(held) or set()) & set(place_groups(levels or {}, cond.is_)))
    if isinstance(cond, OutcomeRule):
        task = cond.outcome.task  # a task's outcome, or a waiting start-case step's result
        return cond.outcome.is_ in (values.get(f"{task}_outcome"), values.get(f"{task}_result"))
    if isinstance(cond, StageRule):
        return values.get(f"{cond.stage}_result") == cond.is_
    if isinstance(cond, RuleOutputRule):  # the variable a `rule` step sets (#228, rules.var)
        return values.get(f"{cond.rule}__{cond.output}") == cond.is_
    if isinstance(cond, LegacyRule):
        raise ValueError("a legacy rule runs only in the engine: rewrite it as a condition")
    if isinstance(cond, SumCondition):
        return _leaf(cond, rows_sum(values.get(cond.sum)), values, "number")
    if isinstance(cond, CountCondition):
        return _leaf(cond, for_each_count(values.get(cond.count)), values, "number")
    assert isinstance(cond, FieldCondition)
    return _leaf(cond, values.get(cond.field), values, types.get(cond.field, ""), today)


def _leaf(
    c: FieldLeaf, v: Any, values: Mapping[str, Any], ftype: str, today: date | None = None
) -> bool:
    """`c`'s op on `v`, the value of what it tests."""
    op = c.op
    if ftype in LIST:
        v = _items(v)
    elif v == "" or (ftype in OBJECT and v == ",,"):
        v = None  # "" is unset (the JUEL guards `f != ''` too), and an object with nothing in it
    if op in ("is_set", "is_uploaded"):
        return _set(v)
    if op == "is_empty":
        return not _set(v)
    x: Any = c.value
    if isinstance(x, FieldRef):
        x = values.get(x.field)
        x = None if x == "" else x
    elif isinstance(x, LimitRef):  # issue 494: the case's, else the published one
        x = own if (own := values.get(limit_var(x.limit))) is not None else x._published
    if not _set(v) or (x is None and op not in ("is_true", "is_false")):
        return getattr(c, "if_empty", None) == "match"
    if op in ("is_true", "is_false"):
        return v is (op == "is_true")
    if ftype == "date" and (away := from_today(x)) is not None:
        if today is None:
            raise ValueError("a rule on today's date can't be evaluated without it")
        x = day_from(today, *away).isoformat()
    match op:
        case "eq":
            return v == x
        case "ne":
            return v != x
        case "gt" | "after":
            return v > x
        case "gte" | "on_or_after":
            return v >= x
        case "lt" | "before":
            return v < x
        case "lte" | "on_or_before":
            return v <= x
        case "between":
            return x[0] <= v <= x[1]
        case "in":
            return v in x
        case "not_in":
            return v not in x
        case "contains":
            return x in v  # an item of a list, or a substring of text
        case "contains_any":
            return bool(set(x) & v)
        case "contains_all":
            return set(x) <= v
    raise ValueError(f"unknown op {op!r}")  # pragma: no cover - the model's Literal


def asks_for(cond: Condition) -> dict[str, LevelPerformer]:
    """The fields `cond` has a person fill first when they are empty (issue 492), each with who:
    the first leaf that says so."""
    out: dict[str, LevelPerformer] = {}
    for leaf in leaves(cond):
        if isinstance(empty := getattr(leaf, "if_empty", None), AskEmpty):
            for key in fields_of(leaf):
                out.setdefault(key, empty.ask)
    return out


def _settled(cond: Condition, holds: bool) -> Condition:
    """`cond` with each comparison that asks taken the way that makes it hold (or not) while its
    field is empty."""
    if isinstance(cond, AllOf):
        return cond.model_copy(update={"all": [_settled(c, holds) for c in cond.all]})
    if isinstance(cond, AnyOf):
        return cond.model_copy(update={"any": [_settled(c, holds) for c in cond.any]})
    if isinstance(cond, NotOf):
        return cond.model_copy(update={"not_": _settled(cond.not_, not holds)})
    if isinstance(getattr(cond, "if_empty", None), AskEmpty):
        return cond.model_copy(update={"if_empty": "match" if holds else "no_match"})
    return cond


def turns_on(cond: Condition, key: str) -> Condition:
    """Whether a person is asked for field `key` before `cond` is read (issue 492): it is empty
    and the fields still empty decide the rule."""
    # An answered checklist with nothing ticked is empty here too: the compiler leaves it out.
    # shortcut: with two of them empty, the first may be asked for though only the other decides;
    # trying each on its own would need a rule per combination
    parts = [
        FieldCondition(field=key, op="is_empty"),
        _settled(cond, True),
        NotOf(not_=_settled(cond, False)),
    ]
    return AllOf(all=parts)


def certain(cond: Condition, values: Mapping[str, Any], types: Mapping[str, str]) -> bool | None:
    """`cond` over a case's fields for deciding who gets access (issue 501): as `evaluate`, but
    None when what it reads isn't known, so that `not` or `ne` never turns a missing or odd value
    into a yes. Unknown: a field `types` hasn't, one with no value (`is_empty` and `is_set` do read
    that) or a value its type can't hold, and any leaf that isn't about a field. `all` is false
    once a part is, `any` true once a part is."""
    if isinstance(cond, AllOf | AnyOf):
        decides = isinstance(cond, AnyOf)
        parts = [certain(c, values, types) for c in (cond.any if decides else cond.all)]  # type: ignore[union-attr]
        if decides in parts:
            return decides
        return None if None in parts else not decides
    if isinstance(cond, NotOf):
        found = certain(cond.not_, values, types)
        return None if found is None else not found
    if not isinstance(cond, FieldLeaf) or any(f not in types for f in fields_of(cond)):
        return None
    if cond.op not in EMPTINESS:
        settled = getattr(cond, "if_empty", None) in ("match", "no_match")  # issue 492: said
        read = [values.get(f) for f in fields_of(cond)]
        if not all(
            _readable(v, types[f]) or (settled and not _set(v))
            for f, v in zip(fields_of(cond), read, strict=True)
        ):
            return None
        if isinstance(cond, SumCondition) and rows_sum(read[0]) is None and not settled:
            return None
    try:
        return evaluate(cond, values, types)
    except (TypeError, ValueError, LookupError):
        return None


def _readable(value: Any, ftype: str) -> bool:
    """A filled value of the shape a field of type `ftype` holds."""
    if not _set(value):
        return False
    if ftype in NUMBER:
        return _number(value)
    if ftype == "date":
        return _date(value)
    if ftype == "yes_no":
        return isinstance(value, bool)
    if ftype in LIST:
        if isinstance(value, dict):  # a checklist answered no throughout is answered
            return bool(value) and all(v in ("yes", "no", "na") for v in value.values())
        return bool(_items(value))
    return isinstance(value, list) if ftype == "line_items" else isinstance(value, str)


# ── shape checks the validator runs ──────────────────────────────────────────


def depth_and_leaves(cond: Condition) -> tuple[int, int]:
    """How deep `cond` nests (a leaf is 1) and how many leaves it has."""
    if isinstance(cond, AllOf | AnyOf):
        parts = [depth_and_leaves(c) for c in (cond.all if isinstance(cond, AllOf) else cond.any)]
        return 1 + max(d for d, _ in parts), sum(n for _, n in parts)
    if isinstance(cond, NotOf):
        d, n = depth_and_leaves(cond.not_)
        return 1 + d, n
    return 1, 1


def leaves(cond: Condition) -> list[Condition]:
    """Every leaf of `cond`, in order."""
    if isinstance(cond, AllOf | AnyOf):
        return [x for c in (cond.all if isinstance(cond, AllOf) else cond.any) for x in leaves(c)]
    if isinstance(cond, NotOf):
        return leaves(cond.not_)
    return [cond]


def tested(c: FieldLeaf) -> tuple[str, str]:
    """(`field`, `sum` or `count`, the field a leaf tests)."""
    if isinstance(c, SumCondition):
        return "sum", c.sum
    if isinstance(c, CountCondition):
        return "count", c.count
    return "field", c.field


def person_name(rule: PersonRule) -> str:
    """The variable holding the groups of the person a rule is about (issue 493), as a rule table's
    person (`rules.person_var`): `,g1,g2,`, or null when there is nobody."""
    if isinstance(rule.person, PersonField):
        return f"{rule.person.field}_groups"
    if isinstance(rule.person, PersonDid):
        return did_var(rule.person.did)
    return "initiator_groups"


def fields_of(leaf: Condition) -> list[str]:
    """The fields a leaf reads: the one it tests, then the one it compares with."""
    if isinstance(leaf, PersonRule) and isinstance(leaf.person, PersonField):
        return [leaf.person.field]
    if not isinstance(leaf, FieldLeaf):
        return []
    return [tested(leaf)[1]] + ([leaf.value.field] if isinstance(leaf.value, FieldRef) else [])


def op_problem(c: FieldLeaf, ftype: str) -> tuple[str, str] | None:
    """(the member at fault, why) when a field of type `ftype` can't be tested as `c` does."""
    key, name = tested(c)
    if key != "field":
        wrong = ftype != "line_items"
        return (key, f"{key} takes a line_items field, not '{name}'") if wrong else None
    ops = OPS.get(ftype, ())
    if not ops:
        return "field", f"a rule can't test a {ftype} field"
    if c.op not in ops:
        how = ", or {sum} or {count}" if ftype == "line_items" else ""
        return "op", f"'{c.op}' doesn't suit a {ftype} field: use {', '.join(ops)}{how}"
    if c.op in EMPTINESS and getattr(c, "if_empty", None) is not None:
        return "if_empty", f"'{c.op}' tests for empty itself: leave if_empty out"
    return None


def comparable(ftype: str) -> set[str]:
    """The field types a rule may compare a field of type `ftype` with (a `{field}` value)."""
    return next((g for g in (NUMBER, TEXT, {"date"}) if ftype in g), {ftype})


def pair_problem(ftype: str, f: FieldDef, name: str, other: FieldDef) -> str | None:
    """Why a rule can't compare field `f`, tested as `ftype`, with the field `name`, or None. Two
    selects must offer the same choices, by id (what a case stores) in any order, or from the same
    column of the same list (issue 491): a pick only one of them offers could never be equal, so
    `ne` would say "changed" of every case with it. A list's rows have no id in a case: it stores
    the text as picked, so one an admin rewords since reads as another choice."""
    if other.type not in comparable(ftype):
        return f"'{name}' is a {other.type} field"
    if ftype != "select":
        return None
    if f.options_from is not None or other.options_from is not None:
        if f.options_from == other.options_from:
            return None
        return f"'{name}' doesn't take its options from the same list: a rule can't compare them"
    mine, theirs = {o.id for o in f.options or []}, {o.id for o in other.options or []}

    def some(ids: set[str]) -> str:
        return ", ".join(sorted(ids)[:5]) + (", …" if len(ids) > 5 else "")

    odd = [f"lacks {some(mine - theirs)}"] if mine - theirs else []
    if theirs - mine:
        odd.append(f"has {some(theirs - mine)}, which the field compared with it lacks")
    return f"'{name}' {' and '.join(odd)}: give both fields the same options" if odd else None


def value_problem(c: FieldLeaf, ftype: str, options: list[str] | None) -> str | None:
    """Why `c.value` doesn't suit op `c.op` on a field of type `ftype`, or None. A `{field}`
    value is checked by the caller (it needs the other field). `options` None: a select whose
    options come from a data list (`options_from`, S3-56 review), which change with no publish,
    so any text is a possible option."""
    op, x = c.op, c.value
    if op in NO_VALUE:
        return None if x is None else f"'{op}' takes no value"
    if x is None:
        return f"'{op}' needs a value"
    if isinstance(x, FieldRef):
        refs = ftype in NUMBER | {"date"} or (ftype in TEXT | {"select"} and op in ("eq", "ne"))
        return None if refs and op != "between" else f"'{op}' takes a literal, not {{field}}"
    if isinstance(x, LimitRef):  # that there is such a limit is the caller's to check
        fits = ftype in NUMBER and op != "between"
        return None if fits else f"'{op}' on a {ftype} field takes no {{limit}}: it is one number"
    if any(isinstance(w, str) and CONTROL.search(w) for w in (x if isinstance(x, list) else [x])):
        return "a rule value can't hold control characters (line breaks, tabs)"
    if any(isinstance(w, int) and abs(w) > MAX_LONG for w in (x if isinstance(x, list) else [x])):
        return f"a rule number must fit in 64 bits (±{MAX_LONG})"
    if op == "between":
        fits, what = (_date, "dates as YYYY-MM-DD") if ftype == "date" else (_number, "numbers")
        if not (isinstance(x, list) and len(x) == 2 and all(fits(n) for n in x)):
            return f"'between' needs [low, high], two {what}"
        return None if x[0] <= x[1] else "'between' needs low <= high"
    if ftype in NUMBER:
        return None if _number(x) else f"'{op}' on a number field needs a number"
    if x == "" or (isinstance(x, list) and "" in x):
        return f"'{op}' needs a value that isn't empty: use is_set or is_empty for that"
    if ftype in TEXT:
        return None if isinstance(x, str) else f"'{op}' on a text field needs text"
    if ftype == "date":
        if (away := from_today(x)) is not None:  # issue 497
            far = abs(away[0]) > 12 * MAX_YEARS or abs(away[1]) > 366 * MAX_YEARS
            return f"'{x}' is more than {MAX_YEARS} years from today" if far else None
        return None if _date(x) else f"'{op}' on a date field needs a date as YYYY-MM-DD{OR_TODAY}"
    # select, multi_select, checklist: option ids
    wanted = x if op in CHOICES else [x]
    if op in CHOICES and (not isinstance(x, list) or not x):
        return f"'{op}' needs a list of options"
    for w in wanted:
        if not isinstance(w, str) or (options is not None and w not in options):
            return f"{w!r} is not an option of this field"
    return None


def _number(x: Any) -> bool:
    if not isinstance(x, int | float) or isinstance(x, bool) or not math.isfinite(x):
        return False
    return not isinstance(x, int) or abs(x) <= MAX_LONG


def _option_ids(f: Mapping[str, Any]) -> list[Any]:
    options = f.get("options")
    if not isinstance(options, list):
        return []
    return [o.get("id") for o in options if isinstance(o, dict)]


def _date(x: Any) -> bool:
    """A real calendar date as YYYY-MM-DD (`2026-13-45` matches the pattern but isn't one)."""
    if not isinstance(x, str) or not ISO_DATE.match(x):
        return False
    try:
        date.fromisoformat(x)
    except ValueError:
        return False
    return True


# ── v1 → v2: text rules become conditions ────────────────────────────────────

_TOKEN = re.compile(
    r"\s+|(?P<num>-?\d+(?:\.\d+)?)|(?P<str>'[^'\\]*'|\"[^\"\\]*\")"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*)|(?P<op>==|!=|<=|>=|&&|\|\||[<>!()])",
    re.ASCII,
)
_WORDS = {"and": "&&", "or": "||", "not": "!", "eq": "==", "ne": "!=", "lt": "<", "gt": ">"}
_WORDS |= {"le": "<=", "ge": ">="}
_NUMERIC_OPS = {"==": "eq", "!=": "ne", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte"}
_DATE_OPS = {">": "after", ">=": "on_or_after", "<": "before", "<=": "on_or_before"}
_FLIP = {"==": "==", "!=": "!=", ">": "<", ">=": "<=", "<": ">", "<=": ">="}


class _Untyped(ValueError):
    """The rule is outside the subset the migration types."""


def from_v1(rule: str, fields: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """A schema v1 text rule as a v2 condition (plain JSON), or `{legacy: rule}` when it uses
    anything outside the typed subset: comparisons of a field with a literal or another field,
    `&& || !` (and their words), brackets, a bare yes_no field (`x` is `is_true`) and `empty`.
    Whatever EL could read otherwise stays legacy: a null on both sides (`a == b`, `a <= b`), ""
    (`name == null`), `!` before a comparison."""
    try:
        tokens = _tokens(rule)
        parser = _Parser(tokens, fields)
        cond = parser.expr()
        if parser.pos != len(tokens) or _nesting(cond) > MAX_MIGRATED_DEPTH:
            raise _Untyped(rule)
        return cond
    except (_Untyped, RecursionError):  # a rule nested past Python's stack stays as written
        return {"legacy": rule}


MAX_MIGRATED_DEPTH = 64
"""Deeper, the model's own recursion guard refuses the condition: such a rule stays legacy."""


def _nesting(cond: dict[str, Any]) -> int:
    deepest, stack = 0, [(cond, 1)]
    while stack:
        c, d = stack.pop()
        deepest = max(deepest, d)
        stack += [(x, d + 1) for x in c.get("all", []) + c.get("any", [])]
        if "not" in c:
            stack.append((c["not"], d + 1))
    return deepest


def _tokens(rule: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    while pos < len(rule):
        m = _TOKEN.match(rule, pos)
        if m is None:
            raise _Untyped(rule)
        pos = m.end()
        kind = m.lastgroup
        if kind is None:
            continue  # whitespace
        tok = m.group()
        if kind == "name" and tok in _WORDS:
            kind, tok = "op", _WORDS[tok]
        out.append((kind, tok))
    return out


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], fields: Mapping[str, Mapping[str, Any]]):
        self.tokens, self.fields, self.pos = tokens, fields, 0

    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self, tok: str | None = None) -> tuple[str, str]:
        t = self.peek()
        if t is None or (tok is not None and t[1] != tok):
            raise _Untyped(tok or "end")
        self.pos += 1
        return t

    def expr(self) -> dict[str, Any]:
        parts = [self.conj()]
        while self.peek() == ("op", "||"):
            self.take()
            parts.append(self.conj())
        return parts[0] if len(parts) == 1 else {"any": parts}

    def conj(self) -> dict[str, Any]:
        parts = [self.unary()]
        while self.peek() == ("op", "&&"):
            self.take()
            parts.append(self.unary())
        return parts[0] if len(parts) == 1 else {"all": parts}

    def unary(self) -> dict[str, Any]:
        t = self.peek()
        if t in (("op", "!"), ("name", "empty"), ("op", "(")):
            return self.primary()
        return self.comparison()

    def primary(self) -> dict[str, Any]:
        """What `!` and `empty` bind to: in EL they bind tighter than a comparison, so
        `!ok == false` is `(!ok) == false`. A comparison after one leaves tokens over: legacy."""
        t = self.peek()
        if t == ("op", "!"):
            self.take()
            return {"not": self.primary()}
        if t == ("name", "empty"):
            self.take()
            key = self.field()
            ftype = self.fields[key].get("type", "")
            # a list reaches the engine as `,,` when nothing is picked: EL's `empty` says false
            if ftype in LIST or "is_empty" not in OPS.get(ftype, ()):
                raise _Untyped(key)
            return {"field": key, "op": "is_empty"}
        if t == ("op", "("):
            self.take()
            inner = self.expr()
            self.take(")")
            return inner
        key = self.field()
        if self.fields[key].get("type") != "yes_no":
            raise _Untyped(key)
        return {"field": key, "op": "is_true"}  # a bare yes_no field: JUEL truthiness

    def field(self) -> str:
        kind, tok = self.take()
        if kind != "name" or tok not in self.fields or tok in UNREADABLE:
            raise _Untyped(tok)
        return tok

    def operand(self) -> tuple[str, Any]:
        kind, tok = self.take()
        if kind == "num":
            return "lit", float(tok) if "." in tok else int(tok)
        if kind == "str":
            return "lit", tok[1:-1]
        if kind == "name" and tok in ("true", "false"):
            return "lit", tok == "true"
        if kind == "name" and tok == "null":
            return "null", None
        if kind == "name" and tok in self.fields and tok not in UNREADABLE:
            return "field", tok
        raise _Untyped(tok)

    def comparison(self) -> dict[str, Any]:
        left = self.operand()
        t = self.peek()
        if t is None or t[0] != "op" or t[1] not in _FLIP:
            if left[0] == "field" and self.fields[left[1]].get("type") == "yes_no":
                return {"field": left[1], "op": "is_true"}  # a bare yes_no field: JUEL truthiness
            raise _Untyped(str(left[1]))
        op = self.take()[1]
        right = self.operand()
        if left[0] != "field":
            left, right, op = right, left, _FLIP[op]
        if left[0] != "field":
            raise _Untyped(op)
        if op == "!=":  # JUEL's `a != b` is `!(a == b)`: true when a is null, unlike `ne`
            same = self.leaf(left[1], "==", right)
            return same["not"] if set(same) == {"not"} else {"not": same}
        return self.leaf(left[1], op, right)

    def leaf(self, key: str, op: str, right: tuple[str, Any]) -> dict[str, Any]:
        cond = self.typed(key, op, right)
        leaf = cond.get("not", cond)
        if "value" in leaf and not isinstance(leaf["value"], dict):
            f = self.fields[key]
            options = _option_ids(f)
            c = FieldCondition.model_validate(leaf)
            if value_problem(c, f.get("type", ""), options):
                raise _Untyped(key)  # `name == ''`, a bad date: the strict check would refuse it
        return cond

    def typed(self, key: str, op: str, right: tuple[str, Any]) -> dict[str, Any]:
        f = self.fields[key]
        ftype = f.get("type", "")
        kind, x = right
        if kind == "null":
            # only a number has no "" besides null: `name == null` is false for "" in v1
            if op != "==" or ftype not in NUMBER:
                raise _Untyped(key)
            set_op = {"field": key, "op": "is_set"}  # `x == null` (`!=` came wrapped in not)
            return {"not": set_op}
        if kind == "field":
            # `==` `<=` `>=` are true in EL when both sides are null, never in a condition
            if op not in (">", "<"):
                raise _Untyped(key)
            other = self.fields[x].get("type", "")
            if ftype == "date" and other == "date":
                return {"field": key, "op": _DATE_OPS[op], "value": {"field": x}}
            if ftype not in NUMBER or other not in NUMBER:
                raise _Untyped(key)
            return {"field": key, "op": _NUMERIC_OPS[op], "value": {"field": x}}
        if ftype == "yes_no" and isinstance(x, bool) and op == "==":
            return {"field": key, "op": "is_true" if x else "is_false"}
        if ftype in NUMBER and _number(x):
            return {"field": key, "op": _NUMERIC_OPS[op], "value": x}
        if ftype in TEXT and isinstance(x, str) and op == "==":
            return {"field": key, "op": _NUMERIC_OPS[op], "value": x}
        if ftype == "select" and isinstance(x, str) and op == "==":
            if x not in _option_ids(f):
                raise _Untyped(key)
            return {"field": key, "op": _NUMERIC_OPS[op], "value": x}
        if ftype == "date" and isinstance(x, str) and ISO_DATE.match(x) and op in _DATE_OPS:
            return {"field": key, "op": _DATE_OPS[op], "value": x}
        raise _Untyped(key)
