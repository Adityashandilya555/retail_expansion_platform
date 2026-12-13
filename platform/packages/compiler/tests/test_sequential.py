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
    # and each item starts it empty: a blank answer can't stop the loop with an older value
    xml = compile(doc(in_order()), "t").bpmn[LEGAL].decode()
    start = xml.split('id="each_store__fe_start"', 1)[1].split("</bpmn:startEvent>", 1)[0]
    assert "execution.setVariable('site_ok', null)" in start
    assert "setVariable('site_ok'" not in compile(doc(in_order(None)), "t").bpmn[LEGAL].decode()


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


def test_only_a_sequential_for_each_stops_early() -> None:
    """Review of issue 262: at once, an early stop would close the other items' open tasks."""
    data = in_order()
    del data["flows"][0]["stages"][1]["tasks"][0]["order"]
    errors = [e for e in validate(data) if e.path == f"{EACH}.until"]
    assert errors and "sequential" in errors[0].message


def test_until_must_read_something_the_block_fills_or_decides() -> None:
    """Review of issue 262: a rule over what was filled before the block never changes between
    items: it stops after the first, or never."""
    data = in_order({"field": "stores", "op": "contains", "value": "s1"})
    errors = [e for e in validate(data) if e.path == f"{EACH}.until"]
    assert errors and "never changes" in errors[0].message
    mixed = in_order({"all": [{"field": "stores", "op": "contains", "value": "s1"}, SITE_OK]})
    assert [e for e in validate(mixed) if "until" in e.path] == []


def test_until_on_a_total_starts_each_item_without_the_last_ones() -> None:
    """#214: the total an item left is reset like any value `until` reads."""
    data = in_order({"sum": "quote", "op": "gt", "value": 5})
    data["fields"]["quote"] = {"type": "line_items", "label": "Quote"}
    data["forms"]["visit"]["sections"][0]["rows"].append([{"field": "quote"}])
    release = compile(doc(data), "t")
    assert "${execution.setVariable('quote_sum', null)}" in release.bpmn[LEGAL].decode()
    assert "quote_sum" in release.routing_vars["fit_out"]
