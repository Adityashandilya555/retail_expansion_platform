"""Sequential for-each blocks with an early stop (issue 262)."""

import xml.etree.ElementTree as ET
from typing import Any

from zm_compiler import compile
from zm_schema import validate

from .conftest import doc
from .test_multi import EACH, LEGAL, NS, per_store

SITE_OK = {"field": "site_ok", "op": "is_true"}


def in_order(until: dict[str, Any] | None = SITE_OK) -> dict[str, Any]:
    """`per_store`, one store at a time; each review answers `site_ok`, and a yes stops."""
    data = per_store()
    data["fields"]["site_ok"] = {"type": "yes_no", "label": "Site OK"}
    data["forms"]["visit"] = {
        "sections": [{"key": "v", "title": "Visit", "rows": [[{"field": "site_ok"}]]}]
    }
    block = data["flows"][0]["stages"][1]["tasks"][0]
    block["steps"][0]["form"] = "visit"
    block["order"] = "sequential"
    if until is not None:
        block["until"] = until
    return data


def _mi(data: dict[str, Any]) -> ET.Element:
    root = ET.fromstring(compile(doc(data), "t").bpmn[LEGAL])
    mi = root.find(".//bpmn:subProcess[@id='each_store']/bpmn:multiInstanceLoopCharacteristics", NS)
    assert mi is not None
    return mi


def test_a_sequential_for_each_runs_one_item_at_a_time_until_its_rule_holds() -> None:
    assert validate(in_order()) == []
    mi = _mi(in_order())
    assert mi.get("isSequential") == "true"
    cond = mi.find("bpmn:completionCondition", NS)
    assert cond is not None and cond.text == "${(site_ok == true)}"
    # the review's form sends what the rule reads
    assert "site_ok" in compile(doc(in_order()), "t").routing_vars["fit_out"]


def test_without_until_it_runs_every_item_and_without_order_in_parallel() -> None:
    mi = _mi(in_order(until=None))
    assert mi.get("isSequential") == "true"
    assert mi.find("bpmn:completionCondition", NS) is None
    parallel = per_store()
    parallel["flows"][0]["stages"][1]["tasks"][0]["order"] = "parallel"
    assert compile(doc(parallel), "t").bpmn == compile(doc(per_store()), "t").bpmn
    assert _mi(per_store()).get("isSequential") is None


def test_until_reads_only_what_is_filled_by_the_time_an_item_is_done() -> None:
    data = in_order({"field": "later", "op": "is_true"})
    data["fields"]["later"] = {"type": "yes_no", "label": "Later"}
    assert f"{EACH}.until.field" in [e.path for e in validate(data)]
    unknown = in_order({"field": "nope", "op": "is_true"})
    assert f"{EACH}.until.field" in [e.path for e in validate(unknown)]
    # an outcome of a task inside the block is decided once its item is done
    outcome = in_order({"outcome": {"task": "fit_out", "is": "good"}})
    step = outcome["flows"][0]["stages"][1]["tasks"][0]["steps"][0]
    step["outcomes"] = [{"id": "good", "label": "Good"}, {"id": "poor", "label": "Poor"}]
    assert [e.path for e in validate(outcome) if "until" in e.path] == []
