"""Issue 735: which edits undo what was proved. A word people only read doesn't; anything a rule,
a person's rights, a form or a deadline depends on does."""

import copy
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

import pytest
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from zm_schema import coverage, models
from zm_schema.paths import paths
from zm_schema.process import LEFT_OUT, SHAPE, digest

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
SHIPPED = sorted(p.parent.name for p in TEMPLATES.glob("*/workflow.json"))
VALID = sorted((Path(__file__).parent / "valid").glob("*.json"))
WORDS = {"name", "label", "title", "help", "message", "icon", "short", "case_label_plural"}
Doc = dict[str, Any]
Edit = Callable[[Doc], Any]
BIG = {"field": "monthly_rent", "op": "gt", "value": 5}


def template(key: str) -> Doc:
    return json.loads((TEMPLATES / key / "workflow.json").read_text())


def all_models() -> dict[str, type[BaseModel]]:
    found = vars(models).values()
    return {m.__name__: m for m in found if isinstance(m, type) and issubclass(m, BaseModel)}


def test_the_keys_left_out() -> None:
    """Written out: leaving one more out is a decision that no case depends on it."""
    assert {(m, k) for m, keys in LEFT_OUT.items() for k in keys} == {
        *(("WorkflowV1", k) for k in ("apps", "brief", "checks", "kpis", "kpi_scope")),
        ("WorkflowV1", "schema_version"),
        ("Org", "moves"),
        *((m, "name") for m in ("Department", "Level", "Region", "Role")),
        *(("Flow", k) for k in ("name", "case_label", "case_label_plural", "icon")),
        *(("Stage", k) for k in ("name", "short", "icon")),
        *((m, "name") for m in ("Subflow", "Task", "CleanupTask", "ApprovalStep", "WaitStep")),
        *((m, "name") for m in ("StartCaseStep", "IntegrationStep", "RuleStep", "Decision")),
        *((m, "label") for m in ("Branch", "Route", "Outcome", "StatusDef", "Broadcast")),
        *((m, "label") for m in ("StartRule", "EventDef", "Option", "DataList", "ListColumn")),
        *(("FieldDef", k) for k in ("label", "help", "since", "required_from_version")),
        *((m, "message") for m in ("FieldValidate", "ValueChecks")),
        ("Section", "title"),
        ("RuleTable", "name"),
        ("UniqueRule", "label"),
        *(("Limit", k) for k in ("label", "help")),
    }
    known = all_models()
    assert [
        (m, k) for m, ks in LEFT_OUT.items() for k in ks if k not in known[m].model_fields
    ] == []


def test_every_other_wording_key_is_known_to_count() -> None:
    """A new one shows up here: list it, or leave it out."""
    unseen = {"Apps", "Brand", "BriefPerson", "Kpi", "NavItem", "Page", "PageTab"}  # NOT_PROCESS
    counted = {
        (name, key)
        for name, model in all_models().items()
        if name not in unseen
        for key in WORDS & set(model.model_fields) - LEFT_OUT.get(name, frozenset())
    }
    # the column a list's options are read from, and the checks of a table's label column
    assert counted == {("OptionsFrom", "label"), ("ColumnChecks", "label")}


def reword(value: Any, model: Any) -> None:
    """Change every word `LEFT_OUT` names, in place, by the model each part is read as."""
    if isinstance(model, BaseModel):
        for key in model.model_fields_set:
            alias = type(model).model_fields[key].alias or key
            if isinstance(value.get(alias), str) and key in LEFT_OUT.get(type(model).__name__, ()):
                if key == "icon":
                    icons = get_args(models.StageIcon if "short" in type(model).model_fields
                                     else models.Icon)  # fmt: skip
                    value[alias] = next(i for i in icons if i != value[alias])
                elif key != "schema_version":
                    value[alias] = f"New {value[alias]}"[:12]
            else:
                reword(value[alias], getattr(model, key))
    elif isinstance(model, dict):
        for k, v in model.items():
            reword(value[k], v)
    elif isinstance(model, list):
        for a, b in zip(value, model, strict=True):
            reword(a, b)


@pytest.mark.parametrize("key", SHIPPED)
def test_new_words_everywhere_undo_no_proof_and_no_pass(key: str) -> None:
    doc = template(key)
    proved = {p.id for p in paths(doc)}
    new = copy.deepcopy(doc)
    reword(new, models.WorkflowV1.model_validate(doc, context=SHAPE))
    assert new["flows"][0]["name"] != doc["flows"][0]["name"]
    assert digest(new) == digest(doc)

    def problems(d: Doc, done: set[str]) -> set[str]:
        return {g.id for g in coverage(d, done) if g.rule == "paths_proved"}

    assert problems(new, proved) == set()
    assert problems(new, set()) == problems(doc, set()) != set() or not proved


def tasks(doc: Any) -> Iterator[Doc]:
    """Every step a person does, wherever it is."""
    if isinstance(doc, dict):
        if "performer" in doc:
            yield doc
        doc = list(doc.values())
    if isinstance(doc, list):
        for part in doc:
            yield from tasks(part)


def approved() -> Doc:
    """The template with an approval on its first step."""
    doc = template("matrix-retail")
    next(tasks(doc["flows"]))["approval"] = {
        "chain": [{"approver": {"department": "bd", "level": 2}, "when": {**BIG, "value": 9}}]
    }
    return doc


def chain(doc: Doc) -> list[Doc]:
    return next(tasks(doc["flows"]))["approval"]["chain"]


PROCESS: dict[str, Edit] = {
    "an approval's amount": lambda d: chain(d)[0].update(when=BIG),
    "an approver": lambda d: chain(d)[0].update(approver={"department": "legal", "level": 1}),
    "a performer": lambda d: next(tasks(d["flows"])).update(performer={"initiator": True}),
    "a required field": lambda d: next(iter(d["fields"].values())).update(required=False),
    "a field's type": lambda d: next(iter(d["fields"].values())).update(type="date"),
    "a skip rule": lambda d: next(tasks(d["flows"])).update(skip_if=BIG),
    "a deadline": lambda d: next(tasks(d["flows"])).update(sla={"due": "P9D"}),
    "a step's form": lambda d: next(tasks(d["flows"])).update(form="another"),
    "a field a form shows": lambda d: next(iter(d["forms"].values()))["sections"][0]["rows"].pop(),
    "a department's levels": lambda d: d["org"]["departments"][0]["levels"].pop(),
    "a role": lambda d: d["org"].setdefault("roles", []).append({"key": "cfo", "name": "CFO"}),
    "a limit": lambda d: d.update(limits={"cap": {"label": "Cap", "type": "number", "value": 1}}),
    "the days off": lambda d: d["org"].update(calendar={"weekly_off": ["fri"]}),
}


@pytest.mark.parametrize("what", PROCESS)
def test_a_change_to_the_process_undoes_the_proof(what: str) -> None:
    doc = approved()
    new = copy.deepcopy(doc)
    PROCESS[what](new)
    # still read as a workflow, so it is the fingerprint that tells, not its fallback
    models.WorkflowV1.model_validate(new, context=SHAPE)
    assert digest(new) != digest(doc)


def test_an_undone_change_brings_the_proof_back() -> None:
    doc = template("matrix-retail")
    new = copy.deepcopy(doc)
    PROCESS["a deadline"](new)
    before = json.dumps(doc)
    assert digest(new) != digest(doc) and digest(json.loads(before)) == digest(doc)


def test_a_field_called_name_or_label_still_counts() -> None:
    """The words are left out by where they are, not by what they're called."""
    doc = template("blank")
    for key in ("name", "label", "title"):
        new = copy.deepcopy(doc)
        new["fields"][key] = {"type": "text", "label": "Name"}
        assert digest(new) != digest(doc)
        relabelled = copy.deepcopy(new)
        relabelled["fields"][key]["label"] = "Full name"
        assert digest(relabelled) == digest(new)
        relabelled["fields"][key]["type"] = "number"
        assert digest(relabelled) != digest(new)


@pytest.mark.parametrize("path", VALID, ids=lambda p: p.stem)
def test_reading_a_document_doesnt_change_its_fingerprint(path: Path) -> None:
    """A release is kept as the model writes it; the draft, as it was typed."""
    doc = json.loads(path.read_text())
    read = models.WorkflowV1.model_validate(doc, context=SHAPE)
    assert digest(read.model_dump(mode="json", by_alias=True, exclude_unset=True)) == digest(doc)


@pytest.mark.parametrize("doc", [None, [], {}, {"flows": 3}, {"schema_version": 99}])
def test_what_isnt_a_workflow_yet_still_has_one(doc: Any) -> None:
    assert len(digest(doc)) == 64
    if isinstance(doc, dict):
        assert digest({**doc, "brief": {"items": []}}) == digest(doc)


def test_a_draft_with_an_error_to_fix_keeps_its_proof_through_a_new_word() -> None:
    doc = template("matrix-retail")
    next(tasks(doc["flows"]))["form"] = "not_made_yet"
    new = copy.deepcopy(doc)
    new["flows"][0]["stages"][0]["name"] = "Another stage"
    assert digest(new) == digest(doc)


def with_defaults(value: Any, model: Any) -> None:
    """Write out every default that was left out, in place."""
    if isinstance(model, BaseModel):
        for key, field in type(model).model_fields.items():
            alias = field.alias or key
            if alias in value:
                with_defaults(value[alias], getattr(model, key))
            elif not field.is_required():
                left = getattr(model, key)
                value[alias] = json.loads(json.dumps(to_jsonable_python(left, by_alias=True)))
    elif isinstance(model, dict):
        for key, part in model.items():
            with_defaults(value[key], part)
    elif isinstance(model, list | tuple):
        for item, part in zip(value, model, strict=True):
            with_defaults(item, part)


@pytest.mark.parametrize("key", SHIPPED)
def test_a_default_written_out_is_no_change(key: str) -> None:
    """The assistant's tools write `required: false` beside the word they change."""
    doc = template(key)
    new = copy.deepcopy(doc)
    with_defaults(new, models.WorkflowV1.model_validate(doc, context=SHAPE))
    assert len(json.dumps(new)) > 2 * len(json.dumps(doc))
    assert digest(new) == digest(doc)


def test_what_names_a_kind_of_step_is_never_a_default() -> None:
    """A key with one possible value, such as `type`, tells two models apart: it has to count."""
    assert [
        (name, key)
        for name, model in all_models().items()
        for key, field in model.model_fields.items()
        if get_origin(field.annotation) is Literal
        and len(get_args(field.annotation)) == 1
        and not field.is_required()
    ] == []


def test_a_value_that_isnt_the_default_counts() -> None:
    doc = template("matrix-retail")
    button = next(o for t in tasks(doc) for o in t.get("outcomes", ()))
    button["comment_required"] = False
    was = digest(doc)
    button["comment_required"] = True
    assert digest(doc) != was
