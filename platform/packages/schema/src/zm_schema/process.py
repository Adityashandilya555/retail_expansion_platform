"""The fingerprint of a workflow's process: all that decides how a case moves, who may do what, what
a form asks and when something is late (issue 735). Two drafts with the same one prove the same
paths, so a proof or a pass made on one holds for the other."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from zm_schema.models import WorkflowV1
from zm_schema.versioning import SchemaVersionError, upgrade

NOT_PROCESS = ("apps", "brief", "checks", "kpis", "kpi_scope", "schema_version")
"""The parts of a document that change nothing about how a case moves."""

LEFT_OUT: dict[str, frozenset[str]] = {
    "WorkflowV1": frozenset(NOT_PROCESS),
    # who and where
    "Department": frozenset({"name"}),
    "Level": frozenset({"name"}),
    "Region": frozenset({"name"}),
    "Role": frozenset({"name"}),
    "Org": frozenset({"moves"}),  # carried out by Publish, which then clears it
    # the flow and its steps
    "Flow": frozenset({"name", "case_label", "case_label_plural", "icon"}),
    "Subflow": frozenset({"name"}),
    "Stage": frozenset({"name", "short", "icon"}),
    "Task": frozenset({"name"}),
    "CleanupTask": frozenset({"name"}),
    "ApprovalStep": frozenset({"name"}),
    "WaitStep": frozenset({"name"}),
    "StartCaseStep": frozenset({"name"}),
    "IntegrationStep": frozenset({"name"}),
    "RuleStep": frozenset({"name"}),
    "Decision": frozenset({"name"}),
    "Branch": frozenset({"label"}),
    "Route": frozenset({"label"}),
    "Outcome": frozenset({"label"}),
    "StatusDef": frozenset({"label"}),
    "Broadcast": frozenset({"label"}),
    "StartRule": frozenset({"label"}),
    "EventDef": frozenset({"label"}),
    # fields, forms and tables
    "FieldDef": frozenset({"label", "help", "since", "required_from_version"}),  # Publish's stamps
    "FieldValidate": frozenset({"message"}),
    "ValueChecks": frozenset({"message"}),
    "Option": frozenset({"label"}),
    "Section": frozenset({"title"}),
    "DataList": frozenset({"label"}),
    "ListColumn": frozenset({"label"}),
    "RuleTable": frozenset({"name"}),
    "UniqueRule": frozenset({"label"}),
    "Limit": frozenset({"label", "help"}),
}
"""What the fingerprint leaves out, by model: words and icons people only read, and what Publish
writes itself. Anything not listed counts, so a new key does until someone adds it here. By model
and not by key alone: `OptionsFrom.label` names a column, and a field may be called `name`."""


SHAPE = {"structural_only": True}
"""Read for its parts, not judged: a draft with an error to fix keeps its fingerprint's rules."""


def _said(model: type[BaseModel], key: str, value: Any) -> bool:
    """Whether `value` says more than leaving `key` out would. The assistant's tools write defaults
    such as `required: false` beside the word they change."""
    field = model.model_fields[key]
    if field.is_required():
        return True
    default = field.get_default(call_default_factory=True, validated_data={})
    return type(value) is not type(default) or _kept(value) != _kept(default)


def _kept(value: Any) -> Any:
    if isinstance(value, BaseModel):
        model = type(value)
        keys = sorted(value.model_fields_set - LEFT_OUT.get(model.__name__, frozenset()))
        return {k: _kept(v) for k in keys if _said(model, k, v := getattr(value, k))}
    if isinstance(value, Mapping):
        return {k: _kept(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_kept(v) for v in value]
    return value


def digest(doc: Any) -> str:
    """`doc`'s fingerprint, the same for a draft and the release it was published as. One the
    models can't read has none to go by, so there every word counts."""
    try:
        kept = _kept(WorkflowV1.model_validate(upgrade(dict(doc)), context=SHAPE))
    except (SchemaVersionError, ValueError, TypeError):
        kept = doc
        if isinstance(doc, Mapping):
            kept = {k: v for k, v in doc.items() if k not in NOT_PROCESS}
    if isinstance(kept, dict):
        kept = {k: v for k, v in kept.items() if v not in ({}, [], None)}
    return hashlib.sha256(json.dumps(kept, sort_keys=True, default=str).encode()).hexdigest()
