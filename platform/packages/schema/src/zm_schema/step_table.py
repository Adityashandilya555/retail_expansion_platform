"""One row per step, in the client's words, for the owner to say yes to (issue 742): who does it,
what they fill in and upload, who approves it and from when, and how long it may take. What it waits
for and what a no does is `zm_schema.session`'s, which reads the flow."""

from collections.abc import Mapping
from typing import Any

from zm_schema.approvals import step_name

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
        return f"whoever '{_label(doc, key)}' names"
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
            return word.join(rule(doc, x) for x in parts)
    op, field = when.get("op"), when.get("field")
    if not isinstance(field, str) or op not in _OPS:
        return "a rule holds"
    value = when.get("value")
    if isinstance(value, Mapping):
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


def approvals(doc: Doc, approval: Any) -> str:
    """Who approves it, in order, and from when."""
    chain = approval.get("chain") if isinstance(approval, Mapping) else None
    said = []
    for link in chain or []:
        try:
            one = step_name(doc, "", link).removeprefix(": ").removesuffix(" approval")
        except (KeyError, StopIteration, TypeError):
            one = "someone"
        said.append(f"{one} when {rule(doc, link['when'])}" if link.get("when") else one)
    return ", then ".join(said) or "nobody"
