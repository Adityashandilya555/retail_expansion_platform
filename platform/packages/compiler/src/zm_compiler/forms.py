"""Forms → JSON Schema 2020-12 (#19). The shell (#28) renders from `title`, `x-zm-type`,
`x-zm-options` and `x-zm-layout`; the API validates submissions against the same schema.
"""

from typing import Any

from zm_compiler.release import FormSpec
from zm_schema.models import FieldDef, Form, Outcome, WorkflowV1

DIALECT = "https://json-schema.org/draft/2020-12/schema"
_DATE = {"type": "string", "format": "date"}


def field_schema(key: str, f: FieldDef) -> dict[str, Any] | None:
    """JSON Schema for one field value; `None` for display-only fields (`info`)."""
    opts = [o.id for o in f.options or []]
    t = f.type
    if t == "info":
        return None
    if t == "user" and f.multiple:  # a list of user ids (#250)
        s: dict[str, Any] = {"type": "array", "items": {"type": "string"}, "uniqueItems": True}
        if f.required:
            s["minItems"] = 1
        s["x-zm-multiple"] = True
    elif t in {"text", "textarea", "user"}:
        s = {"type": "string"}
    elif t in {"number", "currency", "percent"}:
        s = {"type": "number"}
    elif t == "rating":
        s = {"type": "integer", "minimum": 1, "maximum": 5}
    elif t == "date":
        s = dict(_DATE)
    elif t == "date_range":
        s = {
            "type": "object",
            "properties": {"from": _DATE, "to": _DATE},
            "required": ["from", "to"],
            "additionalProperties": False,
        }
    elif t == "select":
        s = {"type": "string", "enum": opts}
    elif t == "multi_select":
        s = {"type": "array", "items": {"enum": opts}, "uniqueItems": True}
    elif t == "yes_no":
        s = {"type": "boolean"}
    elif t == "address":
        s = {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "lat": {"type": "number"},
                "lng": {"type": "number"},
            },
            "required": ["text"],
            "additionalProperties": False,
        }
    elif t == "checklist":
        s = {
            "type": "object",
            "properties": {o: {"enum": ["yes", "no", "na"]} for o in opts},
            "additionalProperties": False,
        }
        if f.required:  # every item answered, not just the field present (#53)
            s["required"] = list(opts)
    elif t == "line_items":
        s = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"label": {"type": "string"}, "amount": {"type": "number"}},
                "required": ["label", "amount"],
                "additionalProperties": False,
            },
        }
        if f.required:  # a required list has a row, not just the field present (#53 review)
            s["minItems"] = 1
    elif t == "document":
        s = {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "name": {"type": "string"},
            },
            "required": ["key", "sha256", "name"],
            "additionalProperties": False,
        }
        if f.document and many_files(f):  # #221: a list of files, counted by the API's rules
            s = {"type": "array", "items": s}
        if f.document:
            s["x-zm-document"] = f.document.model_dump(mode="json", exclude_none=True)
    else:  # computed
        s = {"type": "number", "readOnly": True}
    s["title"] = f.label
    s["x-zm-type"] = t
    # #53: how a line_items list starts, and a computed field's formula (the API computes it)
    if f.template_rows:
        s["x-zm-template-rows"] = list(f.template_rows)
    if f.seed_from:
        s["x-zm-seed-from"] = f.seed_from
    if f.formula:
        s["x-zm-formula"] = f.formula
    if f.options:
        s["x-zm-options"] = [o.model_dump(mode="json") for o in f.options]
    # #221: checked by @zm/forms and the API (zm_schema.forms.rule_errors), not by the schema
    for name, rule in (
        ("validate", f.validate_),
        ("visible-if", f.visible_if),
        ("required-if", f.required_if),
        ("pick-from", f.pick_from),
    ):
        if rule is not None:
            s[f"x-zm-{name}"] = rule.model_dump(mode="json", by_alias=True, exclude_none=True)
    return s


def many_files(f: FieldDef) -> bool:
    """A document field whose value is a list of files: one with a file count other than 1."""
    d = f.document
    return d is not None and (d.min_files or d.max_files) is not None and d.max_files != 1


def _layout(form: Form | None) -> list[dict[str, Any]]:
    if form is None:
        return []
    return [s.model_dump(mode="json", by_alias=True, exclude_none=True) for s in form.sections]


def build_form(
    wf: WorkflowV1,
    form: Form | None,
    *,
    outcome_var: str | None = None,
    outcomes: list[Outcome] | None = None,
    show: list[str] | None = None,
) -> FormSpec:
    props: dict[str, Any] = {}
    required: list[str] = []
    if form is not None:
        for section in form.sections:
            for row in section.rows:
                for cell in row:
                    f = wf.fields[cell.field]
                    if f.hidden or cell.field in props:
                        continue
                    s = field_schema(cell.field, f)
                    if s is None:
                        continue
                    props[cell.field] = s
                    if f.required and f.type != "computed":
                        required.append(cell.field)
    schema: dict[str, Any] = {"$schema": DIALECT, "type": "object", "properties": props}
    if outcome_var and outcomes:
        comment_var = outcome_var.removesuffix("_outcome") + "_comment"
        props[outcome_var] = {
            "type": "string",
            "enum": [o.id for o in outcomes],
            "title": "Decision",
            "x-zm-type": "outcome",
            "x-zm-options": [{"id": o.id, "label": o.label} for o in outcomes],
        }
        props[comment_var] = {"type": "string", "title": "Comment", "x-zm-type": "textarea"}
        required.append(outcome_var)
        needs_comment = [o.id for o in outcomes if o.comment_required]
        if needs_comment:
            schema["if"] = {
                "properties": {outcome_var: {"enum": needs_comment}},
                "required": [outcome_var],
            }
            schema["then"] = {
                "properties": {comment_var: {"minLength": 1}},
                "required": [comment_var],
            }
    schema["required"] = required
    schema["additionalProperties"] = False
    layout = _layout(form)
    schema["x-zm-layout"] = layout
    if show:
        schema["x-zm-show"] = list(show)
    return FormSpec(schema=schema, layout=layout)
