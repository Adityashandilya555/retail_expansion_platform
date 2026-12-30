"""Forms → JSON Schema 2020-12 (#19). The shell (#28) renders from `title`, `x-zm-type`,
`x-zm-options` and `x-zm-layout`; the API validates submissions against the same schema.
"""

from collections.abc import Sequence
from typing import Any

from zm_compiler.release import FormSpec
from zm_schema import picks
from zm_schema.conditions import reads_today
from zm_schema.countries import INDIA, address_rules
from zm_schema.forms import percent_checks
from zm_schema.models import (
    DEFAULT_TIMEZONE,
    Calendar,
    FieldDef,
    Form,
    ListSource,
    Outcome,
    WorkflowV1,
)
from zm_schema.semantics import REJECTS, many_files

DIALECT = "https://json-schema.org/draft/2020-12/schema"
_DATE = {"type": "string", "format": "date"}
PIN = INDIA.postal_pattern
"""An Indian PIN code: six digits, the first not 0 (S3-55)."""
STATES = list(INDIA.regions)
"""India's 28 states and 8 union territories (S3-55); other countries: `zm_schema.countries`."""
ANSWERS = {"yes": "Yes", "no": "No", "na": "N/A"}
"""A yes_no's and a checklist item's answers, as the form shows them."""


def _region(country: str) -> dict[str, Any]:
    """An address's `state` part as `country` names it, with its list when it has one."""
    rules = address_rules(country)
    return {"type": "string", "title": rules.region_label} | (
        {"enum": list(rules.regions)} if rules.regions else {}
    )


def _postal(country: str) -> dict[str, Any]:
    """An address's `pin` part (its postal code) as `country` writes it."""
    rules = address_rules(country)
    s: dict[str, Any] = {"type": "string", "title": rules.postal_label}
    if rules.postal_pattern:
        s["pattern"] = rules.postal_pattern
    if rules.postal_message:
        s["x-zm-message"] = rules.postal_message
    if rules.postal_numeric:
        s["x-zm-numeric"] = True
    return s


def field_schema(
    key: str, f: FieldDef, country: str = "IN", zone: str = DEFAULT_TIMEZONE
) -> dict[str, Any] | None:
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
    elif t == "select" and f.options_from:  # a list's rows: the API checks the id (S3-56)
        s = {"type": "string"}
    elif t == "select":
        s = {"type": "string", "enum": opts}
    elif t == "multi_select" and f.options_from:
        s = {"type": "array", "items": {"type": "string"}, "uniqueItems": True}
        if f.required:
            s["minItems"] = 1
    elif t == "multi_select":
        s = {"type": "array", "items": {"enum": opts}, "uniqueItems": True}
        if f.required:  # a choice, not just the field present (S3-55)
            s["minItems"] = 1
    elif t == "yes_no":
        s = {"type": "boolean"}
    elif t == "address":
        # the composed one-line `text` stays required; the parts are optional, so a value stored
        # before them (`{text, lat, lng}`) stays valid (S2-25, S3-55)
        s = {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "lat": {"type": "number"},
                "lng": {"type": "number"},
                "line1": {"type": "string"},
                "line2": {"type": "string"},
                "city": {"type": "string"},
                "state": _region(country),
                "pin": _postal(country),
            },
            "required": ["text"],
            "additionalProperties": False,
        }
        if f.required:  # a required address says something, not just `{text: ""}` (S3-55)
            s["properties"]["text"]["minLength"] = 1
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
    elif t == "lookup":
        # the pick (S3-56): `source` is `list:<key>` or `flow:<key>`, `id` a row id or a case code;
        # the API checks it against the source and sets `label` and the fills itself
        s = {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "id": {"type": "string", "minLength": 1},
                "label": {"type": "string"},
            },
            "required": ["id"],
            "additionalProperties": False,
        }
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
    if f.help:
        s["description"] = f.help
    s["x-zm-type"] = t
    # #53: how a line_items list starts, and a computed field's formula (the API computes it)
    if f.template_rows:
        s["x-zm-template-rows"] = list(f.template_rows)
    if f.seed_from:
        s["x-zm-seed-from"] = f.seed_from
    if f.default_from:  # issue 475: the API sends the value
        s["x-zm-default-from"] = f.default_from.model_dump(mode="json")
    if f.formula:
        s["x-zm-formula"] = f.formula
    if f.options:
        s["x-zm-options"] = [o.model_dump(mode="json") for o in f.options]
    if f.options_from:
        s["x-zm-options-from"] = f.options_from.model_dump(mode="json")
    if t == "lookup" and f.source is not None:
        s["x-zm-lookup"] = {
            "source": lookup_source(f),
            "show": list(f.show),
            "fills": [x.to for x in f.fills],
        }
    # #221: checked by @zm/forms and the API (zm_schema.forms.rule_errors), not by the schema
    checks = f.validate_.model_dump(mode="json", exclude_none=True) if f.validate_ else None
    if t == "percent":
        checks = percent_checks(checks)
    if f.validate_ and f.validate_.must_be and checks and not f.validate_.message:
        checks["message"] = _must_say(f, f.validate_.must_be)
    if checks:
        s["x-zm-validate"] = checks
    if f.unit:  # issue 339: display only; unset, the spec is as before (no new keyword)
        s["x-zm-unit"] = f.unit
    for name, rule in (
        ("visible-if", f.visible_if),
        ("required-if", f.required_if),
    ):
        if rule is not None:
            s[f"x-zm-{name}"] = rule.model_dump(mode="json", by_alias=True, exclude_none=True)
            if reads_today(rule):  # issue 497: whose today; unset, the spec is as before
                s["x-zm-timezone"] = zone
    if f.pick_from is not None:  # as written: one entry, or a list (issue 508)
        found = [e.model_dump(mode="json", exclude_none=True) for e in picks.entries(f.pick_from)]
        s["x-zm-pick-from"] = found if isinstance(f.pick_from, list) else found[0]
    return s


def _must_say(f: FieldDef, must: list[str]) -> str:
    """What an answer `must_be` doesn't take is told when the field has no message of its own."""
    own = f.type in {"select", "multi_select"}
    names = {o.id: o.label for o in f.options or []} if own else ANSWERS
    said = [names.get(m, m) for m in dict.fromkeys(must)]
    if f.type == "multi_select":
        return f"Must include {', '.join(said)}"
    return f"{'Every item must' if f.type == 'checklist' else 'Must'} be {' or '.join(said)}"


def lookup_source(f: FieldDef) -> str:
    """A lookup's source as its value names it: `list:<key>` or `flow:<key>` (S3-56)."""
    src = f.source
    return f"list:{src.list}" if isinstance(src, ListSource) else f"flow:{src.flow}"  # type: ignore[union-attr]


def _layout(form: Form | None, zone: str) -> list[dict[str, Any]]:
    if form is None:
        return []
    out = [s.model_dump(mode="json", by_alias=True, exclude_none=True) for s in form.sections]
    for made, s in zip(out, form.sections, strict=True):
        if any(r is not None and reads_today(r) for r in (s.visible_if, s.required_if)):
            made["timezone"] = zone  # issue 497, as a field's `x-zm-timezone`
    return out


def build_form(
    wf: WorkflowV1,
    form: Form | None,
    *,
    outcome_var: str | None = None,
    outcomes: list[Outcome] | None = None,
    show: list[str] | None = None,
    unfilled: Sequence[str] = (),
    asked_for: Sequence[str] = (),
) -> FormSpec:
    """`asked_for`: the outcomes the form's own fields go with (issue 505); none: every one."""
    props: dict[str, Any] = {}
    required: list[str] = []
    info: dict[str, Any] = {}  # S3-55: guidance the form shows, with no value
    country = wf.org.locale.country if wf.org.locale else "IN"
    zone = (wf.org.calendar or Calendar()).timezone
    if form is not None:
        for section in form.sections:
            for row in section.rows:
                for cell in row:
                    f = wf.fields[cell.field]
                    if f.hidden or cell.field in props:
                        continue
                    s = field_schema(cell.field, f, country, zone)
                    if s is None:
                        info[cell.field] = {"title": f.label} | (
                            {"description": f.help} if f.help else {}
                        )
                        if f.visible_if is not None:  # shown only when it holds, as a field
                            info[cell.field]["visible_if"] = f.visible_if.model_dump(
                                mode="json", by_alias=True, exclude_none=True
                            )
                            if reads_today(f.visible_if):
                                info[cell.field]["timezone"] = zone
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
            "x-zm-options": [
                {"id": o.id, "label": o.label}
                # issue 552: marks a button that rejects the case, with the reasons it offers
                | (
                    {"reasons": [r.model_dump() for r in o.reject_reasons]}
                    if o.to in REJECTS
                    else {}
                )
                for o in outcomes
            ],
        }
        props[comment_var] = {"type": "string", "title": "Comment", "x-zm-type": "textarea"}
        required.append(outcome_var)
        needs_comment = [o.id for o in outcomes if o.needs_comment]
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
    layout = _layout(form, zone)
    schema["x-zm-layout"] = layout
    if show:
        schema["x-zm-show"] = list(show)
        if late := [f for f in show if f in unfilled]:  # issue 483
            schema["x-zm-show-unfilled"] = late
    if info:
        schema["x-zm-info"] = info
    if form is not None and asked_for:
        schema["x-zm-asked-for"] = list(asked_for)
    return FormSpec(schema=schema, layout=layout)
