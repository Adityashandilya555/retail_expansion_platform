"""Submission validation against a compiled form (#19 `FormSpec.schema`), for the API's 422 (#26).

Paths and messages mirror @zm/forms (packages/zm-forms/src/validate.ts); the shared fixtures in
tests/fixtures/*.cases.json keep the two in step (#28). The form rules (#221: `x-zm-validate`,
`x-zm-visible-if`, `x-zm-required-if`, a section's `visible_if` and `required_if`, a document's
file counts) are checked here too: a field its rule hides is never required, and
`visible_values` drops its value before a submit is stored.
"""

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from jsonschema import Draft202012Validator
from pydantic import TypeAdapter

from zm_schema.conditions import day_from, evaluate, from_today, today_in
from zm_schema.countries import INDIA
from zm_schema.models import DEFAULT_TIMEZONE, Condition, FieldRef

_CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)
PERCENT = {"min": 0, "max": 100}
"""A percent's bounds when its `validate` sets none (S3-55)."""


def percent_checks(checks: dict[str, Any] | None) -> dict[str, Any]:
    """A percent's checks with the 0-100 default for each bound `validate` leaves unset, when the
    bound it sets allows it: `{min: 150}` stays as it is, `{max: -5}` gets no `min: 0`, and
    `{min: -10}` (a rent cut) gets `max: 100` (S3-55)."""
    out = dict(checks or {})
    # one another field gives (issue 480) isn't known here: it leaves the other's default
    low, high = (
        x if isinstance(x := out.get(k), int | float) else PERCENT[k] for k in ("min", "max")
    )
    if "min" not in out and high >= PERCENT["min"]:
        out["min"] = PERCENT["min"]
    if "max" not in out and low <= PERCENT["max"]:
        out["max"] = PERCENT["max"]
    return out


def _pointer(parts: list[Any]) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def submission_errors(
    schema: dict[str, Any],
    values: Any,
    today: date | None = None,
    given: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """`[{path, message}]` sorted by JSON Pointer, one per path; `[]` when valid.

    A missing or unknown property is reported at that property (as Ajv's `missingProperty` /
    `additionalProperty`), every other error where it occurs. Then the form rules: none at a
    field they hide; `today` for a date bound of `today` or an offset. Unset, the API can't know
    the sender's time zone: `today` is any date it is somewhere on earth now (UTC-12 to UTC+14),
    so a lower bound reads the earliest and an upper bound the latest, and no one is refused a
    date that is today where they are. `given`: the case's values that the form's limits read and
    it doesn't ask for (`limits_from`, issue 480).
    """
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    out: dict[str, str] = {}
    hidden = hidden_fields(schema, values) if isinstance(values, dict) else set()
    for e in validator.iter_errors(values):
        at = list(e.absolute_path)
        if e.validator == "required":
            for p in e.validator_value:
                if p not in e.instance:
                    out.setdefault(_pointer([*at, p]), "Required")
        elif e.validator == "additionalProperties":
            for p in set(e.instance) - set(e.schema.get("properties", {})):
                out.setdefault(_pointer([*at, p]), "Not a field of this form")
        elif e.validator in ("minLength", "minItems") and e.validator_value == 1:
            out.setdefault(_pointer(at), "Required")
        elif e.validator == "pattern" and e.validator_value == r"\S":  # only spaces
            out.setdefault(_pointer(at), "Required")
        elif e.validator == "pattern" and at[-1:] == ["pin"]:  # an address's postal code (S3-55)
            # a form compiled before countries (S3-55's) has neither: an Indian PIN code
            title = e.schema.get("title")
            message = e.schema.get("x-zm-message") or (
                f"Enter a valid {str(title).lower()}" if title else INDIA.postal_message
            )
            out.setdefault(_pointer(at), message)
        elif e.validator == "format" and e.validator_value == "date":
            out.setdefault(_pointer(at), "Enter a valid date")
        elif e.validator == "enum":
            out.setdefault(_pointer(at), "Choose one of the options")
        else:
            out.setdefault(_pointer(at), e.message)
    for p in [p for p in out if p.split("/")[1:2] and _unpointer(p.split("/")[1]) in hidden]:
        del out[p]
    if isinstance(values, dict):
        for path, message in rule_errors(schema, values, hidden, _todays(today), given).items():
            out.setdefault(path, message)
    return [{"path": p, "message": out[p]} for p in sorted(out)]


def misfits(schema: Mapping[str, Any], values: Mapping[str, Any]) -> set[str]:
    """The fields whose value isn't one their property takes, each read alone (issue 474: a value
    kept from an older release). What is required, and the form's rules, are for the submit."""
    props = schema.get("properties", {})
    return {k for k, v in values.items() if not Draft202012Validator(props[k]).is_valid(v)}


def _unpointer(part: str) -> str:
    return part.replace("~1", "/").replace("~0", "~")


def _todays(today: date | None) -> tuple[date, date]:
    """The earliest and the latest date it is now: `today` twice when given, else the dates at
    UTC-12 and UTC+14."""
    if today is not None:
        return today, today
    now = datetime.now(UTC)
    return (now - timedelta(hours=12)).date(), (now + timedelta(hours=14)).date()


# ── form rules (#221) ───────────────────────────────────────────────────────


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


Clock = Mapping[str, Any]
"""What says the timezone a rule's `today` is in (issue 497): the field, as compiled
(`x-zm-timezone`), or its section (`timezone`). Only one whose rule reads today has it."""


def _holds(
    rule: Any,
    values: Mapping[str, Any],
    types: Mapping[str, str],
    clock: Clock,
    now: datetime | None = None,
) -> bool:
    zone = clock.get("x-zm-timezone") or clock.get("timezone") or DEFAULT_TIMEZONE
    return evaluate(_CONDITION.validate_python(rule), values, types, None, today_in(zone, now))


def unasked_fields(schema: Mapping[str, Any], values: Mapping[str, Any]) -> set[str]:
    """The fields an approver's form doesn't ask for with the decision `values` hold (issue 505):
    all of them unless it is one of the compiled `x-zm-asked-for`; none while there is none yet."""
    wanted, props = schema.get("x-zm-asked-for"), schema.get("properties", {})
    if not wanted:
        return set()
    key = next(k for k, p in props.items() if p.get("x-zm-type") == "outcome")
    if values.get(key) in (None, *wanted):
        return set()
    return props.keys() - {key, key.removesuffix("_outcome") + "_comment"}


def hidden_fields(
    schema: Mapping[str, Any], values: Mapping[str, Any], now: datetime | None = None
) -> set[str]:
    """The fields a `visible_if` (the field's, or its section's) hides, over `values` with the
    hidden ones taken out: a rule reading a hidden field reads it as empty; and those the
    decision leaves unasked (`unasked_fields`). `now`: when `values`
    were sent, for answers read again later; a rule may compare a date with today (issue 497)."""
    props = schema.get("properties", {})
    types = {k: p.get("x-zm-type", "") for k, p in props.items()}
    hidden: set[str] = set()
    for _ in range(len(props) + 1):  # each round can only hide more; stops when nothing changes
        seen = {k: v for k, v in values.items() if k not in hidden}
        gone = {k for k, p in props.items() if "x-zm-visible-if" in p}
        gone = {
            k for k in gone if not _holds(props[k]["x-zm-visible-if"], seen, types, props[k], now)
        }
        for section in schema.get("x-zm-layout", []):
            if "visible_if" in section and not _holds(
                section["visible_if"], seen, types, section, now
            ):
                gone |= {c["field"] for row in section["rows"] for c in row}
        if gone == hidden:
            break
        hidden = gone
    return (hidden & set(props)) | unasked_fields(schema, values)


def reads_today(schema: Mapping[str, Any]) -> bool:
    """Whether a rule of the form compares a date with today (`_holds`: only those say where)."""
    return any("x-zm-timezone" in p for p in schema.get("properties", {}).values()) or any(
        "timezone" in s for s in schema.get("x-zm-layout", [])
    )


def visible_values(schema: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """`values` without the fields the form's rules hide: a stale value never drives a route."""
    hidden = hidden_fields(schema, values)
    return {k: v for k, v in values.items() if k not in hidden}


def limits_from(checks: Any) -> dict[str, str]:
    """A field's limits that another field gives (`{field}`): `{min: <field>, ...}`. `checks`: its
    `validate`, a model or as compiled."""
    get = checks.get if isinstance(checks, Mapping) else lambda name: getattr(checks, name, None)
    found = ((name, get(name)) for name in ("min", "max", "min_date", "max_date"))
    return {
        name: bound["field"] if isinstance(bound, dict) else bound.field
        for name, bound in found
        if isinstance(bound, dict | FieldRef)
    }


def _amount(bound: Any, values: Mapping[str, Any]) -> float | None:
    """A number's bound: the number, or a field's value; None while that field has none."""
    n = values.get(bound.get("field", "")) if isinstance(bound, dict) else bound
    return n if isinstance(n, int | float) and not isinstance(n, bool) else None


def _bound(bound: Any, values: Mapping[str, Any], today: date) -> str | None:
    """A date bound as YYYY-MM-DD: `today`, an offset from it, or a date field's value."""
    if isinstance(bound, dict):
        v = values.get(bound.get("field", ""))
        return v if isinstance(v, str) and v else None
    away = from_today(str(bound))
    return None if away is None else day_from(today, *away).isoformat()


def _plain(n: Any) -> str:
    return str(int(n)) if isinstance(n, float) and n.is_integer() else str(n)


def rule_errors(
    schema: Mapping[str, Any],
    values: Mapping[str, Any],
    hidden: set[str],
    today: date | tuple[date, date],
    given: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """JSON Pointer → the first form rule the value there breaks: required_if (the field's or its
    section's), then its checks (`x-zm-validate`; a table's, in each row too), then a list of
    files: each once, and its counts. `today`: the date, or the earliest and the latest it may be
    (`_todays`)."""
    days = today if isinstance(today, tuple) else (today, today)
    props = schema.get("properties", {})
    known = {**(given or {}), **values}
    types = {k: p.get("x-zm-type", "") for k, p in props.items()}
    seen = {k: v for k, v in values.items() if k not in hidden}
    needed = {k for k, p in props.items() if "x-zm-required-if" in p}
    needed = {k for k in needed if _holds(props[k]["x-zm-required-if"], seen, types, props[k])}
    for section in schema.get("x-zm-layout", []):
        if "required_if" in section and _holds(section["required_if"], seen, types, section):
            needed |= {c["field"] for row in section["rows"] for c in row}
    out: dict[str, str] = {}
    for name, p in props.items():
        v, k = values.get(name), _pointer([name])
        if name in hidden or p.get("readOnly"):
            continue
        if _empty(v):
            if name in needed:
                out[k] = "Required"
            continue
        checks = p.get("x-zm-validate", {})
        if "must_be" in checks and not _accepted(checks["must_be"], v, p):
            out[k] = checks.get("message") or "Not an accepted answer"
        elif problem := _check(checks, v, known, days):
            out[k] = problem
        if isinstance(v, list) and len(v) < checks.get("min_rows", 0):
            out[k] = f"Add at least {checks['min_rows']} rows"
        for col, rule in checks.get("columns", {}).items():
            for i, row in enumerate(v if isinstance(v, list) else []):
                cell = row.get(col) if isinstance(row, dict) else None
                blank = cell == "" and rule.get("min_length")
                if problem := "Required" if blank else _check(rule, cell, values, days):
                    out[_pointer([name, i, col])] = problem
        if p.get("x-zm-type") == "date_range" and _backwards(v):
            out[k] = "The end is before the start"
        rule = p.get("x-zm-document", {})
        keys = [f.get("key") for f in v if isinstance(f, dict)] if isinstance(v, list) else []
        if rule and len(set(keys)) < len(keys):  # one upload twice must not make up a count
            out.setdefault(k, "Add each file only once")
        if isinstance(v, list) and len(v) < rule.get("min_files", 0):
            out.setdefault(k, f"Add at least {rule['min_files']} files")
        if isinstance(v, list) and len(v) > rule.get("max_files", len(v)):
            out.setdefault(k, f"At most {rule['max_files']} files")
    return out


def _accepted(must: list[str], v: Any, p: Mapping[str, Any]) -> bool:
    """Whether an answer is one `must_be` takes (issue 479): a list ticks each of them, a
    checklist answers every item with one of them."""
    if isinstance(v, bool):
        return ("yes" if v else "no") in must
    if isinstance(v, list):
        return all(m in v for m in must)
    if isinstance(v, dict):
        return all(v.get(item) in must for item in p.get("properties", {}))
    return v in must


def _backwards(v: Any) -> bool:
    """A date range whose `to` is before its `from` (S3-55): JSON Schema can't compare the two."""
    if not isinstance(v, dict):
        return False
    start, end = v.get("from"), v.get("to")
    return isinstance(start, str) and isinstance(end, str) and bool(start and end) and end < start


def _check(
    rule: Mapping[str, Any], v: Any, values: Mapping[str, Any], days: tuple[date, date]
) -> str | None:
    number = isinstance(v, int | float) and not isinstance(v, bool)
    least, most = _amount(rule.get("min"), values), _amount(rule.get("max"), values)
    if number and least is not None and v < least:
        return f"At least {_plain(least)}"
    if number and most is not None and v > most:
        return f"At most {_plain(most)}"
    if not isinstance(v, str):
        return None
    if "min_length" in rule and len(v) < rule["min_length"]:
        return f"At least {rule['min_length']} characters"
    if "max_length" in rule and len(v) > rule["max_length"]:
        return f"At most {rule['max_length']} characters"
    # ASCII: \d and \w as the browser's RegExp reads them, not every script's digits
    if "pattern" in rule and re.fullmatch(rule["pattern"], v, re.ASCII) is None:
        return rule.get("message") or "Not in the expected format"
    low = _bound(rule["min_date"], values, days[0]) if "min_date" in rule else None
    if low and v < low:
        return f"On or after {low}"
    high = _bound(rule["max_date"], values, days[1]) if "max_date" in rule else None
    if high and v > high:
        return f"On or before {high}"
    return None


# A pattern runs in Python's `re` (the API, with re.ASCII) and JS RegExp (@zm/forms), over a
# whole value: only their common subset, and nothing that backtracks without end (RE2-safe, #221).
_ENGINE_ESCAPES = "123456789kgpPAZzG"
_BOUNDED = re.compile(r"\{(\d+)(?:(,)(\d*))?\}")


def _repeats(pattern: str, i: int) -> bool:
    """Whether a quantifier at `i` repeats (`*`, `+`, `{2}`, `{1,}`, ...; not `?` or `{0,1}`)."""
    if pattern[i : i + 1] in ("*", "+"):
        return True
    m = _BOUNDED.match(pattern, i)
    if m is None:
        return False
    high = m[3] if m[2] else m[1]
    return high == "" or int(high) > 1


def _varies(pattern: str, i: int) -> bool:
    """Whether a `{...}` at `i` matches a varying count (`{2,}`, `{2,5}`; not `{3}`)."""
    m = _BOUNDED.match(pattern, i)
    return m is not None and bool(m[2]) and m[3] != m[1]


def _shape_problem(pattern: str) -> str | None:
    """A look-around, back-reference or engine-specific escape, or a repeated group that itself
    repeats or has alternatives (`(a+)+`, `((a+))+`, `(a|aa)*`, `(a?){30}`): `re` can take
    exponential time over such a group."""
    risky = [False]  # per open group: a varying quantifier or an alternative inside it
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            if pattern[i + 1 : i + 2] and pattern[i + 1] in _ENGINE_ESCAPES:
                return "no back-references or engine-specific escapes"
            i += 2
            continue
        if c == "[":  # a class: nothing in it groups or repeats
            i += 1
            i += pattern[i : i + 1] == "^"
            i += pattern[i : i + 1] == "]"
            while i < len(pattern) and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
        elif c == "(":
            if pattern[i + 1 : i + 2] == "?":
                if pattern[i + 2 : i + 3] != ":":
                    return "no look-arounds, named groups or flags: only (?:...)"
                i += 2
            risky.append(False)
        elif c == ")" and len(risky) > 1:
            inner = risky.pop()
            repeats = _repeats(pattern, i + 1)
            if inner and repeats:
                return "no repeat of a group that repeats or has alternatives"
            risky[-1] = risky[-1] or inner or repeats
        elif c in "|*+?" or (c == "{" and _varies(pattern, i)):
            risky[-1] = True
        i += 1
    return None


def pattern_problem(pattern: str) -> str | None:
    """Why `pattern` can't be a field's check, or None."""
    if len(pattern) > 200:
        return "a pattern has 200 characters at most"
    if problem := _shape_problem(pattern):
        return f"not RE2-safe: {problem}"
    try:
        re.compile(pattern, re.ASCII)
    except re.error as e:
        return f"not a valid pattern: {e}"
    return None
