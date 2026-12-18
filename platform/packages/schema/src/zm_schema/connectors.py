"""The connectors an integration step may run (#245), as validation, the agent's `list_connectors`
and the worker read them. Each is built once in the worker (`zm_worker.connectors`); what is the
client's own (an endpoint's URL and secret) is a *connection*, set in the owner console by the name
the step gives. The workflow names it and never holds it.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
"""`{{field}}` in an input's text: the field's value, as people read it."""

NO_TEXT = ("checklist", "line_items")
"""The field types with no one-line text: only an `http_post` can send them, as JSON."""


@dataclass(frozen=True)
class Connector:
    description: str
    inputs: Mapping[str, str] = field(default_factory=dict)
    """Param -> what it is; every one is required. Empty: any names (`free`)."""
    outputs: Mapping[str, str] = field(default_factory=dict)
    """Result -> the type of field it fills; every one is required."""
    free: bool = False
    """The inputs and outputs are the endpoint's own: any names, at least one input."""
    connection: bool = False
    """It needs a `connection`."""


CONNECTORS: dict[str, Connector] = {
    "http_post": Connector(
        "Sends values of the case to one of the client's own systems (their ERP, accounting, a"
        " verification service) as signed JSON, and saves values from its JSON answer. `inputs`"
        " are the names that system expects; `outputs` are dot paths into its answer, e.g."
        " `vendor.code`. If it refuses the data (it answers 400, 409 or 422) the case goes to"
        " `on_error`.",
        free=True,
        connection=True,
    ),
    "email": Connector(
        "Sends one plain-text e-mail, e.g. to a vendor.",
        inputs={
            "to": "The address: a text field, or a user field (that person's own address)",
            "subject": "Text",
            "body": "Text; a blank line starts a paragraph",
        },
    ),
    "pdf_letter": Connector(
        "Writes a letter as a PDF and puts it in a document field, e.g. the LOI.",
        inputs={"title": "Text; also the file's name", "body": "Text, as in `email`"},
        outputs={"file": "document"},
    ),
    "gstin_verify": Connector(
        "Checks a GSTIN with the client's verification service (the `connection`). A GSTIN that"
        " is malformed, or that the service says isn't valid, takes the case to `on_error`.",
        inputs={"gstin": "The GSTIN: a text field"},
        connection=True,
    ),
    "pan_verify": Connector(
        "Checks a PAN with the client's verification service, as `gstin_verify`.",
        inputs={"pan": "The PAN: a text field"},
        connection=True,
    ),
    "penny_drop": Connector(
        "Checks a bank account by a penny drop through the client's verification service: the"
        " account must exist and be in `name`. If not, the case goes to `on_error`.",
        inputs={
            "account_number": "The account number: a text field",
            "ifsc": "The branch's IFSC: a text field",
            "name": "The name the account must be in, e.g. the vendor's",
        },
        connection=True,
    ),
}
VERIFIERS = ("gstin_verify", "pan_verify", "penny_drop")
"""One interface for every verification (#245): the worker sends the check to the connection,
which answers `{"valid": true|false, "reason": ...}`, so the provider is the client's choice."""


def placeholders(text: str) -> list[str]:
    """The fields a text's `{{field}}`s read."""
    return PLACEHOLDER.findall(text)


def input_fields(value: Any) -> list[str]:
    """The fields one input reads: its `{field}`, or its text's `{{field}}`s."""
    if isinstance(value, dict):
        return [value["field"]]
    return placeholders(value) if isinstance(value, str) else []


def connections(workflow: Mapping[str, Any]) -> dict[str, list[str]]:
    """Each connection the workflow's integration steps name, with those steps' names."""
    from zm_schema.blocks import steps_in

    out: dict[str, list[str]] = {}
    units = [*(workflow.get("flows") or []), *(workflow.get("subflows") or {}).values()]
    for unit in units:
        for stage in unit.get("stages") or []:
            for step in steps_in(stage.get("tasks")):
                key = (step.get("integration") or {}).get("connection")
                if key:
                    out.setdefault(key, []).append(str(step.get("name") or step.get("id")))
    return out
