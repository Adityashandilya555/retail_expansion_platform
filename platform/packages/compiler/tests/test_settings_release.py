"""Issue 573: the platform reads settings straight from the stored workflow, so the digest counts
the whole document. A setting the BPMN doesn't hold still makes a new release when it changes."""

import copy
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from zm_compiler import compile
from zm_compiler.release import document
from zm_schema import migrate

from .conftest import TEMPLATES, TWO_STAGE

LEGAL = {"department": "legal", "level": 1}


def flow(d: dict[str, Any]) -> dict[str, Any]:
    return d["flows"][0]


def task(d: dict[str, Any]) -> dict[str, Any]:
    return flow(d)["stages"][0]["tasks"][0]


def base() -> dict[str, Any]:
    """TWO_STAGE as schema v9, with a role, a deadline and an approval to change."""
    d = migrate(copy.deepcopy(TWO_STAGE)).model_dump(mode="json", by_alias=True, exclude_unset=True)
    d["org"]["roles"] = [{"key": "auditor", "name": "Auditor"}]
    flow(d)["controls"] = {"withdraw": {"who": [LEGAL]}, "hold": {"who": [LEGAL]}}
    task(d)["sla"] = {"due": "P3D"}
    task(d)["approval"] = {"chain": [{"approver": LEGAL}]}
    return d


SETTINGS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "org.calendar": lambda d: d["org"].update(calendar={"weekly_off": ["sat", "sun"]}),
    "org.locale": lambda d: d["org"].update(locale={"currency": "USD"}),
    "a role's department": lambda d: d["org"]["roles"][0].update(department="legal"),
    "who may withdraw": lambda d: flow(d)["controls"]["withdraw"].update(who=[{"initiator": True}]),
    "who may hold": lambda d: flow(d)["controls"]["hold"].update(who=[{"initiator": True}]),
    "who may close": lambda d: flow(d)["controls"].update(close={"who": [{"initiator": True}]}),
    "archiving": lambda d: flow(d)["controls"].update(archive={"after_days": 90}),
    "who may delete": lambda d: flow(d)["controls"].update(junk={"admins": True}),
    "correct_by": lambda d: flow(d).update(correct_by=[LEGAL]),
    "repair_by": lambda d: flow(d).update(repair_by=[LEGAL]),
    "reassign": lambda d: flow(d).update(reassign={"by": "same_or_above"}),
    "unique": lambda d: flow(d).update(unique=[{"key": "site", "fields": ["site_name"]}]),
    "notify": lambda d: flow(d).update(
        notify=[{"on": "overdue", "to": LEGAL, "channel": "in_app"}]
    ),
    "a stage's sla_days": lambda d: flow(d)["stages"][0].update(sla_days=5),
    "a reminder": lambda d: task(d)["sla"].update(remind=["P1D"]),
    "if_all_barred": lambda d: task(d)["approval"].update(if_all_barred="allow_with_reason"),
    "not_done_by": lambda d: flow(d)["stages"][1]["tasks"][0].update(not_done_by=[task(d)["id"]]),
}


@pytest.mark.parametrize("name", SETTINGS)
def test_changing_only_this_setting_is_a_new_release(name: str) -> None:
    raw = base()
    before = compile(migrate(raw), "t")
    SETTINGS[name](raw)
    after = compile(migrate(raw), "t")
    assert after.bpmn == before.bpmn and after.forms == before.forms  # only the document differs
    assert after.digest() != before.digest()


def test_changing_only_the_business_code_is_a_new_release() -> None:
    """Issue 482; apart from the others, since the field needs its unique rule first."""
    raw = base()
    SETTINGS["unique"](raw)
    before = compile(migrate(raw), "t")
    flow(raw)["case_code"]["field"] = "site_name"
    after = compile(migrate(raw), "t")
    assert after.bpmn == before.bpmn and after.digest() != before.digest()


def test_what_publish_writes_and_the_brief_are_no_change() -> None:
    raw = base()
    before = compile(migrate(raw), "t").digest()
    raw["fields"]["site_name"].update(since=2, required_from_version=3)
    raw["org"]["moves"] = [{"from": {"department": "bd"}, "to": {"department": "legal"}}]
    raw["brief"] = {"items": [{"id": "a", "part": "approvals", "ask": "Who?", "state": "open"}]}
    assert compile(migrate(raw), "t").digest() == before
    # a setting turned on and off again is written out at its default
    raw["fields"]["site_name"]["hidden"] = False
    flow(raw).update(unique=[], reassign=None)
    assert compile(migrate(raw), "t").digest() == before


LEFT_OUT = {
    ("Brief", "items"),  # inside a part left out as a whole
    ("WorkflowV1", "schema_version"),
    ("WorkflowV1", "brief"),
    ("Org", "moves"),
    ("FieldDef", "since"),
    ("FieldDef", "required_from_version"),
}


def _models(value: Any) -> Iterator[BaseModel]:
    if isinstance(value, BaseModel):
        yield value
        value = [getattr(value, name) for name in type(value).model_fields]
    elif isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for v in value:
            yield from _models(v)


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
def test_every_setting_of_the_schema_counts() -> None:
    """Each field of each part of the documents, set or not: one added to the schema later is
    walked too, and fails here if changing it alone leaves the digest as it was."""
    fixture = Path(__file__).parent / "fixtures" / "every_construct.json"
    ignored = set()
    for path in [fixture, TEMPLATES / "matrix-retail" / "workflow.json"]:
        raw = json.loads(path.read_text())
        raw.pop("brief", None)
        wf = migrate(raw)
        before, seen = document(wf), set()
        for part in _models(wf):
            for name in type(part).model_fields:
                at = (type(part).__name__, name)
                if at in seen:
                    continue
                seen.add(at)
                was, part.__dict__[name] = part.__dict__[name], "changed"
                if document(wf) == before:
                    ignored.add(at)
                part.__dict__[name] = was
        assert document(wf) == before
    assert ignored == LEFT_OUT
