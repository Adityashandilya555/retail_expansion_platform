"""Unique fields (#481): what counts as the same value, and which rules bind a flow. Pure: the API
(`zm_api.uniques`) keeps the reservations in the client's database.

A rule belongs to one flow and may cover others (`across`); its id, `<flow>.<key>`, is the same
for every flow it covers, so their cases share one set of values."""

import hashlib
import json
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from zm_schema.approvals import REJECT_CASE_FROM
from zm_schema.models import UniqueRule

UNIQUE_TYPES = {
    "text",
    "textarea",
    "number",
    "currency",
    "percent",
    "date",
    "select",
    "address",
    "lookup",
    "computed",
}
"""Field types whose value is one thing two cases can share. Not people, files, lists, yes/no."""


@dataclass(frozen=True)
class Rule:
    id: str
    flow: str
    """The flow that has the rule."""
    flows: tuple[str, ...]
    """Every flow it covers, that one first."""
    label: str
    fields: tuple[str, ...]
    counts: frozenset[str]
    match: str
    on_clash: str

    @property
    def signature(self) -> tuple[Any, ...]:
        """What the stored reservations depend on: a rule that keeps it needs no rebuild."""
        return (self.flows, self.fields, self.counts, self.match)


def rules_of(workflow: Mapping[str, Any]) -> list[Rule]:
    """Every rule of a release's workflow, by id."""
    labels = workflow.get("fields", {})
    # a release is never upgraded: before v8 (issue 552) a rejected case was a closed one
    old = workflow.get("schema_version", 1) < REJECT_CASE_FROM
    out = []
    for flow in workflow.get("flows", []):
        for raw in flow.get("unique") or []:
            r = UniqueRule.model_validate(raw)
            counts = {*r.counts, "rejected"} if old and "closed" in r.counts else r.counts
            names = [str((labels.get(f) or {}).get("label") or f) for f in r.fields]
            out.append(
                Rule(
                    id=f"{flow['key']}.{r.key}",
                    flow=flow["key"],
                    flows=(flow["key"], *r.across),
                    label=r.label or " + ".join(names),
                    fields=tuple(r.fields),
                    counts=frozenset(counts),
                    match=r.match,
                    on_clash=r.on_clash,
                )
            )
    return sorted(out, key=lambda r: r.id)


def rules_for(workflow: Mapping[str, Any], flow: str) -> list[Rule]:
    """The rules that bind a case of `flow`: its own and those of flows that name it."""
    return [r for r in rules_of(workflow) if flow in r.flows]


CODE_TYPES = {"text", "number", "computed"}
"""Field types whose value can be a case's business code (issue 482): one a person can type."""


def code_field(workflow: Mapping[str, Any], flow: str) -> str | None:
    """The field that holds the business code of the flow's cases (issue 482)."""
    found = next((f for f in workflow.get("flows", []) if f["key"] == flow), {})
    return (found.get("case_code") or {}).get("field")


def code_rule(workflow: Mapping[str, Any], flow: str) -> Rule | None:
    """The unique rule that keeps the flow's business codes apart."""
    field = code_field(workflow, flow)
    if field is None:
        return None
    return next(
        (r for r in rules_for(workflow, flow) if keeps_codes(r.fields, r.on_clash, field)), None
    )


def keeps_codes(fields: Iterable[str], on_clash: str, field: str) -> bool:
    """Whether a unique rule lets no two cases share a business code: on that field alone (another
    field's value could tell two equal codes apart), refusing a clash."""
    return tuple(fields) == (field,) and on_clash == "refuse"


def code_text(value: Any) -> str | None:
    """A business code as people read it; None while its field is empty."""
    if (number := _number(value)) is not None:
        return number
    return (value.strip() or None) if isinstance(value, str) else None


def address_line(value: Mapping[str, Any]) -> str:
    """An address as the one line people read (`addressText` in @zm/forms). Its parts and its
    place on the map add nothing: an address saved before it had parts holds the line alone."""
    line, pin = (str(value.get(k) or "").strip() for k in ("text", "pin"))
    return line if pin in line else f"{line} {pin}"


def _words(value: Any) -> Iterable[str]:
    """The text of a value; an address's one line; the parts of anything else, in a fixed order."""
    if isinstance(value, Mapping):
        if "id" in value and "label" in value:  # a lookup's pick is the record, not its label
            yield str(value["id"])
            return
        if "text" in value:
            yield address_line(value)
            return
        for k in sorted(value):
            yield from _words(value[k])
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _words(v)
    elif value is not None:
        yield str(value)


def _number(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        # 5, 5.0 and 5.00 are one number; a sign or decimal point is never dropped as punctuation
        return format(Decimal(str(value)).normalize() + 0, "f")
    except InvalidOperation:
        return None


def normalise(value: Any, match: str) -> str | None:
    """`value` as it is compared; None when it is blank."""
    if (number := _number(value)) is not None:
        return number
    if isinstance(value, bool):
        return None
    words = list(_words(value))
    text = "\n".join(words)
    if not text.strip():
        return None
    if match == "exact":
        return text
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())
    # १०१ is 101: a digit counts as its value, whichever script it is typed in
    folded = "".join(str(unicodedata.decimal(c, c)) for c in folded)
    # letters, marks (vowel signs in Indian scripts are marks) and digits; what stands between two
    # numbers stays, as one space, so "Shop 1, 12 MG Road" isn't "Shop 11, 2 MG Road"
    runs = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in folded).split()
    kept = ""
    for run in runs:
        apart = kept[-1:].isdecimal() and run[0].isdecimal()
        kept += f" {run}" if apart else run
    return kept or "".join(folded.split())  # only punctuation: compared as it is


def fingerprint(rule: Rule, values: Mapping[str, Any]) -> str | None:
    """The rule's value in `values` as a hash of fixed length (an index can't hold a long
    address); None while one of its fields is blank."""
    parts = [normalise(values.get(f), rule.match) for f in rule.fields]
    if any(p is None for p in parts):
        return None
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
