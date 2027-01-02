"""Cases that belong to a case of another flow (issue 728): a flow's `belongs_to` names the lookup
on its start form that picks the owner. The API reads the cases themselves (`zm_api.owned`)."""

from collections.abc import Mapping
from typing import Any, NamedTuple

BLOCK = "owned_cases"
"""The block that lists them on the owner's page."""


class Owned(NamedTuple):
    flow: str
    """The flow whose cases belong to the owner's."""
    field: str
    """The lookup that picks the owner."""


def owned_flows(workflow: Mapping[str, Any], owner: str) -> list[Owned]:
    """The flows whose cases belong to a case of `owner`, in the document's order: of a release, or
    of a draft that isn't valid yet."""
    fields = workflow.get("fields") or {}
    out = []
    for flow in workflow.get("flows") or []:
        field = (flow.get("belongs_to") or {}).get("field")
        source = (fields.get(field) or {}).get("source") or {}
        if field and source.get("flow") == owner:
            out.append(Owned(flow["key"], field))
    return out
