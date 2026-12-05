"""Sub-flow expansion (S3-54): the one place that knows about `SubflowUse`."""

import copy
from collections.abc import Mapping
from typing import Any

from zm_schema.models import Flow, Stage, SubflowUse, WorkflowV1


def flat_stages(doc: Mapping[str, Any], flow: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The flow's stages in order, each use replaced by its sub-flow's stages (copies carrying
    `via` = the use key and `via_name` = the sub-flow's name). Own stages get `via: None`."""
    out: list[dict[str, Any]] = []
    subflows = doc.get("subflows") or {}
    for entry in flow.get("stages", []):
        if "use" not in entry:
            out.append({**entry, "via": None, "via_name": None})
            continue
        sub = subflows.get(entry["use"])
        if sub is None:
            continue
        for st in sub.get("stages", []):
            out.append({**copy.deepcopy(st), "via": entry["key"], "via_name": sub.get("name")})
    return out


def flat_stage_models(wf: WorkflowV1, flow: Flow) -> list[Stage]:
    """`flat_stages` for models: the flow's stages with each use replaced by its stages."""
    out: list[Stage] = []
    for entry in flow.stages:
        if not isinstance(entry, SubflowUse):
            out.append(entry)
        elif entry.use in wf.subflows:
            out.extend(wf.subflows[entry.use].stages)
    return out
