"""Conditions, people and approvers of a workflow in plain words: for `sandbox.explain` and the
draft diff (`draft_diff`)."""

import re
from collections.abc import Mapping
from typing import Any

from zm_schema import approvals as policy

_OPS = {
    "eq": "is",
    "ne": "is not",
    "gt": "is more than",
    "gte": "is at least",
    "lt": "is less than",
    "lte": "is at most",
    "between": "is between",
    "contains": "contains",
    "in": "is one of",
    "not_in": "is none of",
    "contains_any": "has any of",
    "contains_all": "has all of",
}
_UNARY = {
    "is_set": "is filled",
    "is_empty": "is empty",
    "is_true": "is ticked",
    "is_false": "isn't ticked",
    "is_uploaded": "is uploaded",
}

_TIMES = {"W": "week", "D": "day", "H": "hour", "M": "minute", "S": "second"}


def span_words(iso: str, working: bool = False) -> str:
    """`P1DT4H` as "1 day 4 hours" ("1 working day 4 hours"); "" for no time at all."""
    out = []
    for n, u in re.findall(r"(\d+)([WDHMS])", iso):
        if int(n):
            unit = f"working {_TIMES[u]}" if working and u == "D" else _TIMES[u]
            out.append(f"{int(n)} {unit}{'' if int(n) == 1 else 's'}")
    return " ".join(out)


def deadline_words(sla: Mapping[str, Any], x: Mapping[str, Any], version: int = 8) -> str:
    """When an escalation or breach `x` of a step's SLA came, for the case's history (issue 516),
    e.g. "30 days after it was due". Before schema v7 a missing `from` meant the opening."""
    opened = (x.get("from") or ("due" if version >= 7 else "created")) == "created"
    start = "it opened" if opened else "it was due"
    working = (x.get("count") or sla.get("count")) == "working"
    span = span_words(x.get("after") or x.get("before") or "", working)
    return f"{span} {'after' if x.get('after') else 'before'} {start}" if span else f"when {start}"


def day_words(value: Any) -> Any:
    """`today`, or an offset from it (`P30D`) as "today + 30 days"; a calendar date as it is."""
    m = re.fullmatch(r"([+-]?)P(\d+)([DWMY])", value) if isinstance(value, str) else None
    if m is None:
        return value
    n = int(m[2])
    unit = {"D": "day", "W": "week", "M": "month", "Y": "year"}[m[3]]
    return (
        f"today {'-' if m[1] == '-' else '+'} {n} {unit}{'' if n == 1 else 's'}" if n else "today"
    )


_DATE_OPS = {"before", "after", "on_or_before", "on_or_after"}


def rule_words(
    rule: Any,
    fields: Mapping[str, Any],
    names: Mapping[str, str] = {},  # noqa: B006
    steps: Mapping[str, str] = {},  # noqa: B006
) -> str:
    """A condition (schema v2+) in plain words; `names`: department key → name, `steps`: task id
    → name."""
    if not isinstance(rule, dict):
        return str(rule)

    def label(key: str) -> str:
        return (fields.get(key) or {}).get("label") or key

    if "all" in rule:
        return " and ".join(f"({rule_words(r, fields, names, steps)})" for r in rule["all"])
    if "any" in rule:
        return " or ".join(f"({rule_words(r, fields, names, steps)})" for r in rule["any"])
    if "not" in rule:
        return f"not ({rule_words(rule['not'], fields, names, steps)})"
    if "outcome" in rule:
        task = rule["outcome"]["task"]
        return f"{steps.get(task, task)} chose {rule['outcome']['is']}"
    if "stage" in rule:
        return f"stage {rule['stage']} was {rule['is']}"
    if "initiator_at_least" in rule:
        at = rule["initiator_at_least"]
        dept = names.get(at["department"], at["department"])
        return f"the initiator is at least {dept} L{at['level']}"
    if "initiator_in" in rule:
        return f"the initiator is in {rule['initiator_in']}"
    if "person" in rule:  # issue 493
        who, at = rule["person"], rule["is"]
        if isinstance(who, str):  # the draft's diff has said who already
            said = "the initiator" if who == "initiator" else who
        elif "did" in who:
            said = f"whoever did {steps.get(who['did'], who['did'])}"
        else:
            said = f"the person in {label(who['field'])}"
        then = {"match": " (yes when there is nobody)", "no_match": " (no when there is nobody)"}
        return f"{said} is {_place_words(at, names)}{then.get(rule.get('if_empty') or '', '')}"
    if "rule" in rule:  # issue 228: an output of a rule table
        return f"rule table {rule['rule']} gave {rule['output']} {rule['is']}"
    if "legacy" in rule:
        return f"`{rule['legacy']}`"
    op = rule.get("op", "")
    if "sum" in rule:  # a line_items field's rows
        what = f"the total of {label(rule['sum'])}"
    elif "count" in rule:
        what = f"the number of rows in {label(rule['count'])}"
    else:
        what = label(rule["field"])
    # issue 492: what it answers when a field it reads is empty
    empty = rule.get("if_empty")
    if isinstance(empty, dict):
        then = f" ({who_words(empty['ask'], fields, names)} is asked when it is empty)"
    else:
        then = {"match": " (yes when empty)", "no_match": " (no when empty)"}.get(empty or "", "")
    if op in _UNARY:
        return f"{what} {_UNARY[op]}{then}"
    value = rule.get("value")
    if isinstance(value, dict) and "field" in value:
        value = label(value["field"])
    elif isinstance(value, dict) and "limit" in value:  # issue 494
        value = f"the limit {value['limit']}"
    elif op in _DATE_OPS or (fields.get(rule.get("field")) or {}).get("type") == "date":
        # issue 497. A date's own ops say so where the caller has no fields (the draft's diff)
        value = day_words(value)
    return f"{what} {_OPS.get(op, op)} {value}{then}"


def _place_words(at: Mapping[str, Any], names: Mapping[str, str]) -> str:
    """What a `{person, is}` rule asks a person to be (issue 493)."""
    if at.get("role"):
        return f"a holder of the {at['role']} role"
    dept, level = at.get("department"), at.get("level")
    said = " ".join(
        x for x in (names.get(dept, dept) if dept else "", f"L{level}" if level else "") if x
    )
    said = f"in {said or 'any department'}" + (" or above" if at.get("or_above") else "")
    return said + (f", region {at['region']}" if at.get("region") else "")


def who_words(p: Mapping[str, Any], fields: Mapping[str, Any], names: Mapping[str, str]) -> str:
    if back := p.get("fallback"):  # issue 488
        named = who_words({**p, "fallback": None}, fields, names)
        return f"{named}, or {who_words(back, fields, names)} when it is empty"
    if p.get("initiator"):
        return "whoever started the case"
    if "from_field" in p:
        return (
            f"the person in {(fields.get(p['from_field']) or {}).get('label') or p['from_field']}"
        )
    if "people_from_field" in p:  # #251: any one of several people
        key = p["people_from_field"]
        return f"one of the people in {(fields.get(key) or {}).get('label') or key}"
    if "role" in p:
        return f"the {p['role']} role"
    return f"{names.get(p['department'], p['department'])} L{p['level']}" + (
        " or above" if p.get("or_above") else ""
    )


def approver_words(
    link: Mapping[str, Any], fields: Mapping[str, Any], names: Mapping[str, str]
) -> str:
    a = policy.approver(link)
    if "relative" in a:
        return f"{a['up']} level{'s' if a['up'] > 1 else ''} above the initiator"
    if "rule" in a:
        return f"the {a['output']} rule table {a['rule']} gives"
    if "manager_of" in a:  # issue 256
        whose = a["manager_of"]
        whose = (
            "the initiator"
            if whose == "initiator"
            else f"the person in {(fields.get(whose) or {}).get('label') or whose}"
        )
        boss = "manager" if a.get("up", 1) == 1 else "manager's manager"
        return f"the {boss} of {whose}"
    if "region_from" in a:  # issue 256
        key = a["region_from"]
        label = (fields.get(key) or {}).get("label") or key
        return f"{who_words(a, fields, names)} of the region in {label}"
    return who_words(a, fields, names)
