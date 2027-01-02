"""One row per step, in the client's words, for the owner to say yes to (issue 742): who does it,
what they fill in and upload, who approves it and from when, and how long it may take. What it waits
for and what a no does is `zm_schema.session`'s, which reads the flow."""

from collections.abc import Mapping
from typing import Any

from zm_schema.approvals import approver, step_name

Doc = Mapping[str, Any]

_OPS = {
    "eq": "is",
    "ne": "isn't",
    "gt": "is above",
    "gte": "is at least",
    "lt": "is below",
    "lte": "is at most",
    "in": "is one of",
    "not_in": "is none of",
    "before": "is before",
    "after": "is after",
    "on_or_before": "is on or before",
    "on_or_after": "is on or after",
    "contains": "contains",
    "empty": "is empty",
    "not_empty": "is filled in",
    "is_empty": "is empty",
    "is_not_empty": "is filled in",
    "is_true": "is yes",
    "is_false": "is no",
}


def _label(doc: Doc, key: Any) -> str:
    field = (doc.get("fields") or {}).get(key) or {}
    return str(field.get("label") or key)


def who(doc: Doc, performer: Any) -> str:
    """Who does a step."""
    p = performer if isinstance(performer, Mapping) else {}
    if p.get("initiator"):
        return "whoever started the case"
    if key := p.get("from_field") or p.get("people_from_field"):
        named = f"whoever '{_label(doc, key)}' names"
        other = p.get("fallback")
        return f"{named}, or {who(doc, other)} when it is empty" if other else named
    org = doc.get("org") or {}
    if key := p.get("role"):
        return next((r["name"] for r in org.get("roles") or [] if r.get("key") == key), str(key))
    dept = next((d for d in org.get("departments") or [] if d["key"] == p.get("department")), {})
    level = p.get("level", 1)
    found = next((v for v in dept.get("levels") or [] if v.get("n") == level), {})
    name = f"{dept.get('name') or p.get('department')} {found.get('name') or f'L{level}'}"
    return f"{name} or above" if p.get("or_above") else name


def rule(doc: Doc, when: Any) -> str:
    """A rule on fields; one with no plain words for it is named as a rule."""
    if not isinstance(when, Mapping):
        return "a rule holds"
    for key, word in (("all", " and "), ("any", " or ")):
        if isinstance(parts := when.get(key), list) and parts:
            said = [rule(doc, x) for x in parts]
            # a group inside another keeps its brackets: what it means depends on them
            grouped = [isinstance(x, Mapping) and bool(x.get("all") or x.get("any")) for x in parts]
            both = zip(said, grouped, strict=True)
            return word.join(f"({x})" if g and len(parts) > 1 else x for x, g in both)
    op, field = when.get("op"), when.get("field")
    if not isinstance(field, str) or op not in _OPS:
        return "a rule holds"
    value = when.get("value")
    if isinstance(value, Mapping) and (key := value.get("limit")):  # issue 494
        limit = (doc.get("limits") or {}).get(key) or {}
        value = f"'{limit.get('label') or key}' (now {limit.get('value')})"
    elif isinstance(value, Mapping):
        value = f"'{_label(doc, value.get('field'))}'"
    options = ((doc.get("fields") or {}).get(field) or {}).get("options") or []
    named = {o.get("id"): o.get("label") for o in options if isinstance(o, Mapping)}
    said = [str(named.get(v, v)) for v in (value if isinstance(value, list) else [value])]
    words = f"'{_label(doc, field)}' {_OPS[op]}"
    return words if value is None else f"{words} {', '.join(said)}"


def asks(doc: Doc, form: str | None) -> tuple[list[str], list[str]]:
    """What a form has people fill in, and what they upload there."""
    found = (doc.get("forms") or {}).get(form) or {} if form else {}
    fills, uploads = [], []
    for section in found.get("sections") or []:
        for row in section.get("rows") or []:
            for cell in row:
                field = (doc.get("fields") or {}).get(cell.get("field")) or {}
                if field.get("hidden") or field.get("type") in ("info", "computed"):
                    continue
                of = uploads if field.get("type") == "document" else fills
                of.append(_label(doc, cell.get("field")))
    return fills, uploads


def _approver(doc: Doc, link: Mapping[str, Any]) -> str:
    """Who decides, and not what the step is called in their inbox; its own name comes after."""
    plain = {k: v for k, v in link.items() if k != "name"}
    try:
        who_ = step_name(doc, "", plain).removeprefix(": ").replace(" approval", "", 1)
        who_ = who_.removeprefix("approval by ").removeprefix("approval ")
    except (KeyError, StopIteration, TypeError):
        who_ = "someone"
    who_ += " or above" if approver(link).get("or_above") else ""
    return f"{who_} (called '{link['name']}')" if link.get("name") else who_


def approvers_ask(doc: Doc, approval: Any) -> list[str]:
    """What each approver fills in or uploads, on a form of their own."""
    chain = approval.get("chain") if isinstance(approval, Mapping) else None
    said = []
    for link in chain or []:
        fills, uploads = asks(doc, link.get("form"))
        if fills or uploads:
            said.append(f"{_approver(doc, link)}: {', '.join([*fills, *uploads])}")
    return said


def approvals(doc: Doc, approval: Any) -> str:
    """Who approves it, in order, and from when."""
    chain = approval.get("chain") if isinstance(approval, Mapping) else None
    said = []
    for link in chain or []:
        one = _approver(doc, link)
        said.append(f"{one} when {rule(doc, link['when'])}" if link.get("when") else one)
    return ", then ".join(said) or "nobody"
