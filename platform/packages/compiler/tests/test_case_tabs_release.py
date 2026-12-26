"""A case page's tabs (issue 464) are in the release, in the client's order."""

import copy
from typing import Any

from zm_compiler import compile

from .conftest import TWO_STAGE, doc

TABS = [{"region": "tasks"}, {"region": "documents", "label": "Files"}, {"region": "activity"}]


def with_page(tabs: list[dict[str, Any]] | None) -> dict[str, Any]:
    raw = copy.deepcopy(TWO_STAGE)
    page = {
        "key": "site",
        "layout": "case",
        "flow": raw["flows"][0]["key"],
        "regions": {"tasks": [{"block": "case_tasks"}]},
    }
    home = {"key": "home", "layout": "standard"}
    nav = [{"page": "home", "label": "Home", "visible_to": ["*"]}]
    raw["apps"] = {"pages": [page if tabs is None else page | {"tabs": tabs}, home], "nav": nav}
    return raw


def as_jsonb(value: Any) -> Any:
    """`value` as Postgres gives a `jsonb` back: an object's keys by length, then bytes."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
        return {k: as_jsonb(value[k]) for k in keys}
    return [as_jsonb(v) for v in value] if isinstance(value, list) else value


def test_a_change_to_the_tabs_alone_is_a_new_release() -> None:
    plain = compile(doc(with_page(None)), "t")
    tabbed = compile(doc(with_page(TABS)), "t")
    turned = compile(doc(with_page(TABS[::-1])), "t")
    assert len({plain.digest(), tabbed.digest(), turned.digest()}) == 3
    assert tabbed.bpmn == plain.bpmn


def test_unset_tabs_leave_no_trace_in_a_release() -> None:
    """Else every client's next Publish would make a new version of an unchanged draft."""
    unset = with_page(None)
    pages = compile(doc(unset), "t").ui["pages"]
    assert [p for p in pages if "tabs" in p] == []
    unset["apps"]["pages"][0]["tabs"] = None
    assert compile(doc(unset), "t").digest() == compile(doc(with_page(None)), "t").digest()


def test_the_order_survives_storage_as_jsonb() -> None:
    stored = as_jsonb(with_page(TABS))
    ui = as_jsonb(compile(doc(stored), "t").ui)
    tabs = ui["pages"][0]["tabs"]
    assert [(t["region"], t["label"]) for t in tabs] == [
        ("tasks", None),
        ("documents", "Files"),
        ("activity", None),
    ]
