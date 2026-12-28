"""Which fields an entry of a flow's `correct_by` reaches (issue 476)."""

from collections.abc import Iterator, Mapping
from typing import Any

from zm_schema.approvals import approver
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.subflows import flat_stages

Doc = Mapping[str, Any]


def _forms(doc: Doc, flow: Doc) -> Iterator[tuple[str, set[str]]]:
    """Each form a case of the flow is filled in on, with the departments that fill it: those that
    may start the case; a step's performer's, else its stage's; an approval's, when a level
    approves."""
    start = flow["start"]
    yield start["form"], {d for p in start["performers"] if (d := p.get("department"))}
    steps = [(b["step"], None) for b in flow.get("broadcasts") or []]
    for stage in flat_stages(doc, flow):
        steps += [(t, stage["department"]) for t in tasks_in(stage_steps(stage))]
    for t, department in steps:
        if t.get("form"):
            whose = (t.get("performer") or {}).get("department") or department
            yield t["form"], {whose} if whose else set()
        for link in (t.get("approval") or {}).get("chain", []):  # issue 505: its approvers fill it
            if link.get("form"):
                whose = approver(link).get("department")
                yield link["form"], {whose} if whose else set()


def reached(doc: Doc, flow: Doc, only: Doc) -> set[str]:
    """The fields `only` reaches: those it lists, those on its forms and those its departments fill
    in, as far as a form of the flow holds them."""
    fields, forms = set(only.get("fields") or ()), set(only.get("forms") or ())
    departments = set(only.get("departments") or ())
    out: set[str] = set()
    for form, whose in _forms(doc, flow):
        sections = ((doc.get("forms") or {}).get(form) or {}).get("sections", [])
        held = {cell["field"] for s in sections for row in s["rows"] for cell in row}
        out |= held if form in forms or whose & departments else held & fields
    return out
