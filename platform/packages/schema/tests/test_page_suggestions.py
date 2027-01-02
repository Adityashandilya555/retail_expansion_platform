"""The page the assistant suggests (issue 731): filled from a draft, and valid as it is."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import coverage, pages, validate

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
DOCS = {t: json.loads((TEMPLATES / t / "workflow.json").read_text())
        for t in ("blank", "matrix-retail", "qsr")}  # fmt: skip


def with_page(doc: dict[str, Any], page: dict[str, Any]) -> dict[str, Any]:
    changed = copy.deepcopy(doc)
    changed["apps"]["pages"].append(page)
    changed["apps"]["nav"].append({"page": page["key"], "label": "New", "visible_to": ["*"]})
    return changed


def every() -> list[tuple[str, str, str | None]]:
    found = []
    for name, doc in DOCS.items():
        for key in pages.load():
            for department in [None, *(d["key"] for d in doc["org"]["departments"])]:
                found.append((name, key, department))
    return found


@pytest.mark.parametrize(("name", "key", "department"), every())
def test_every_suggestion_is_valid_as_it_is_and_easy_to_read(
    name: str, key: str, department: str | None
) -> None:
    doc = DOCS[name]
    before = copy.deepcopy(doc)
    try:
        found = pages.suggest(doc, key, department)
    except pages.CantSuggest as e:
        assert key in ("late", "department"), e
        return
    assert doc == before
    for one in (found, *found["others"]):
        changed = with_page(doc, one["page"])
        assert validate(changed) == [], one["page"]
        read = [g for g in coverage(changed) if g.rule == "page_reads"]
        assert read == [], one["page"]
        placed = [b["block"] for blocks in one["page"]["regions"].values() for b in blocks]
        assert sorted(placed) == sorted(w["block"] for w in one["why"]) and placed
        assert all(w["why"] for w in one["why"]) and set(one["scopes"]) == {
            "mine",
            "department",
            "all",
        }
    assert len(found["others"]) <= 2
    assert found["suggestion"] not in [o["suggestion"] for o in found["others"]]


def test_legals_page_names_its_own_stages() -> None:
    doc = DOCS["matrix-retail"]
    found = pages.suggest(doc, department="legal")
    assert found["suggestion"] == "department" and found["page"]["department"] == "legal"
    stages = {s["key"] for f in doc["flows"] for s in f["stages"] if s.get("department") == "legal"}
    [table] = found["page"]["regions"]["below"]
    assert set(table["props"]["stages"]) <= stages and "holders" in table["props"]["columns"]
    hero = found["page"]["regions"]["hero"][0]["props"]["tiles"]
    assert {t["stage"] for t in hero if t["kind"] == "in_stage"} <= stages


def test_without_a_page_named_it_is_home_and_a_taken_key_gets_a_number() -> None:
    doc = with_page(DOCS["blank"], {"key": "my_day", "layout": "standard", "regions": {}})
    found = pages.suggest(doc)
    assert (found["suggestion"], found["page"]["key"]) == ("my_day", "my_day_2")


def test_what_the_draft_cant_hold_is_said_and_not_made_up() -> None:
    doc = DOCS["blank"]
    with pytest.raises(pages.CantSuggest, match="no case can be late"):
        pages.suggest(doc, "late")
    with pytest.raises(pages.CantSuggest, match="No department 'legal'"):
        pages.suggest(doc, department="legal")
    with pytest.raises(pages.CantSuggest, match="No flow 'x'"):
        pages.suggest(doc, flow="x")
    empty = copy.deepcopy(doc)
    empty["flows"][0]["stages"] = []
    found = pages.suggest(empty, "my_day")
    assert found["left_out"] == [
        {"block": "trend_chart",
         "because": "the draft has no stage whose end can be counted each month"}
    ]  # fmt: skip


def test_a_chart_takes_a_count_by_month_only_and_late_needs_days_on_a_stage() -> None:
    doc = copy.deepcopy(DOCS["qsr"])
    count = next(k for k in doc["kpis"] if k["type"] == "count")
    weekly = {**count, "key": "each_week", "label": "Each week", "per": "week"}
    doc["kpis"] = [weekly, *(k for k in doc["kpis"] if k["type"] != "count")]
    doc["apps"]["pages"] = [p for p in doc["apps"]["pages"] if p["key"] != "home"]
    doc["apps"]["nav"] = [n for n in doc["apps"]["nav"] if n["page"] != "home"]
    found = pages.suggest(doc, "overview")
    [chart] = found["page"]["regions"]["main"]
    assert (
        "stage_done" in chart["props"]["measure"] and validate(with_page(doc, found["page"])) == []
    )
    for stage in doc["flows"][0]["stages"]:
        stage.pop("sla_days", None)
    with pytest.raises(pages.CantSuggest, match="no case can be late"):
        pages.suggest(doc, "late")


def page_reads(doc: dict[str, Any], page: dict[str, Any]) -> list[str]:
    return [g.message for g in coverage(with_page(doc, page)) if g.rule == "page_reads"]


def test_a_page_that_is_hard_to_read_gets_a_warning() -> None:
    doc = DOCS["matrix-retail"]
    flow = doc["flows"][0]["key"]

    def page(**regions: list[dict[str, Any]]) -> dict[str, Any]:
        return {"key": "p", "layout": "standard", "regions": regions}

    def strip(*kinds: str) -> dict[str, Any]:
        return {
            "block": "kpi_strip",
            "props": {"flow": flow, "tiles": [{"kind": k} for k in kinds]},
        }

    stages = [s["key"] for s in doc["flows"][0]["stages"]][:5]
    five = {"block": "kpi_strip", "props": {"flow": flow, "tiles": [
        {"kind": "in_stage", "stage": s} for s in stages]}}  # fmt: skip
    assert "has 5 figures at its top" in page_reads(doc, page(hero=[five]))[0]
    assert page_reads(doc, page(main=[five])) == []  # a strip of its own may have eight

    def table(**props: Any) -> dict[str, Any]:
        return {"block": "case_table", "props": {"flow": flow, **props}}

    side = [{"block": "stage_pipeline", "props": {"flow": flow}}]
    assert "put the table in below" in page_reads(doc, page(main=[table()], aside=side))[0]
    assert page_reads(doc, page(main=[table()])) == []
    assert page_reads(doc, page(below=[table()], aside=side)) == []
    assert page_reads(doc, page(main=[table(view="cards")], aside=side)) == []
    assert page_reads(doc, page(main=[table(columns=["code", "stage"])], aside=side)) == []

    waiting = {"block": "kpi_strip", "props": {"flow": "another", "tiles": [
        {"kind": "awaiting_me"}, {"kind": "done"}]}}  # fmt: skip
    both = page(hero=[strip("open_cases", "awaiting_me")], main=[waiting])
    assert page_reads(doc, both) == []  # what waits in another flow is another figure
    twice = page(hero=[strip("open_cases", "done")], main=[strip("open_cases", "overdue")])
    assert page_reads(doc, twice) == [
        "page 'p' shows the figure 'open_cases' twice: take one of them off"
    ]


@pytest.mark.parametrize("name", DOCS)
def test_the_templates_own_pages_are_easy_to_read(name: str) -> None:
    assert [g for g in coverage(DOCS[name]) if g.rule == "page_reads"] == []
