"""Issue 740: the screens of a draft, and the role each is opened as."""

import copy
import json
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import preview, screens
from zm_api.errors import NotFound
from zm_api.templates import load_templates

from .test_publish_unit import matrix_retail


def test_the_screens_are_the_menu_and_each_flows_page_start_and_forms() -> None:
    doc = matrix_retail()
    found = {s.key: s for s in screens.screens(doc)}
    assert [k for k in found if k.startswith("page:")] == [
        f"page:{n['page']}" for n in doc["apps"]["nav"]
    ]
    assert found["case:store_launch"].name == "Site page"
    assert found["start:store_launch"].name == "New Site form"
    assert found["step:legal_dd_checklist"].department == "legal"
    assert "step:bd_review_draft" not in found  # a decision without a form
    doc["apps"]["nav"] = [n for n in doc["apps"]["nav"] if n["page"] != "legal"]
    assert "page:legal" not in {s.key for s in screens.screens(doc)}  # in nobody's menu


@pytest.mark.parametrize("template", load_templates(), ids=lambda t: t.key)
def test_every_screen_of_a_template_opens_as_someone_the_draft_has(template: Any) -> None:
    doc = preview.build("t", copy.deepcopy(template.workflow)).workflow
    people = {p.key for p in preview.personas(doc)}
    for screen in screens.screens(doc):
        assert screens.persona_for(doc, screen) in people, screen


def test_a_page_opens_as_someone_who_sees_it() -> None:
    doc = matrix_retail()
    page = next(p for p in doc["apps"]["pages"] if p["key"] == "legal")
    screen = screens.find(doc, "legal")
    assert screens.persona_for(doc, screen) == "legal:1"
    page["visible_to"] = ["legal:2"]  # not its first level any more
    assert screens.persona_for(doc, screen) == "legal:2"
    menu = next(n for n in doc["apps"]["nav"] if n["page"] == "legal")
    page["visible_to"] = menu["visible_to"] = ["design"]
    assert screens.persona_for(doc, screen).startswith("design:")


def test_a_site_page_opens_as_someone_who_has_a_case_of_it() -> None:
    doc = matrix_retail()
    doc["flows"].append(second := copy.deepcopy(doc["flows"][0]))
    second.update(key="upkeep", stages=[])
    second["start"]["performers"] = [{"department": "design", "level": 1}]
    assert screens.persona_for(doc, screens.find(doc, "case:upkeep")) == "design:1"
    assert screens.persona_for(doc, screens.find(doc, "case:store_launch")) == "bd:1"
    second["start"]["performers"] = [{"initiator": True}]  # nobody by name: anyone
    assert screens.persona_for(doc, screens.find(doc, "case:upkeep"))


def test_an_unknown_screen_is_refused_with_what_there_is() -> None:
    with pytest.raises(NotFound, match="Did you mean 'step:legal_dd_checklist'"):
        screens.find(matrix_retail(), "step:legal_dd_checklst")
    with pytest.raises(NotFound, match="page:sites"):
        screens.find(matrix_retail(), "wat:sites")


# --- the screen check: what a look is of ----------------------------------------------------------


def looked(doc: dict[str, Any]) -> list[screens.Look]:
    return screens.looks(preview.build("t", doc))


def asked_again(change: Any) -> set[str]:
    """The screens a look no longer covers once `change` is made to matrix-retail."""
    before, doc = {x.key for x in looked(matrix_retail())}, matrix_retail()
    change(doc)
    return {x.screen.key for x in looked(doc) if x.key not in before}


def _add_field(doc: dict[str, Any]) -> None:
    doc["fields"]["extra"] = {"type": "text", "label": "Extra check"}
    doc["forms"]["legal_dd_checklist"]["sections"][0]["rows"].append([{"field": "extra"}])


def test_a_new_field_asks_again_only_for_the_screens_that_show_it() -> None:
    assert asked_again(_add_field) == {"step:legal_dd_checklist", "case:store_launch"}


@pytest.mark.parametrize(
    ("change", "again"),
    [
        (lambda d: d["kpis"][0].update(label="Opened"), {"page:home"}),
        (lambda d: d["apps"]["nav"][1].update(label="All sites"), {"page:sites"}),
        (
            lambda d: d["fields"]["dd_oc_cc"].update(label="OC"),
            {"step:legal_dd_checklist", "case:store_launch"},
        ),
        # nothing a person sees on a screen
        (lambda d: d["flows"][0]["stages"][0]["tasks"][1].update(sla={"due": "P9D"}), set()),
        (lambda d: d["org"].setdefault("roles", []).append({"key": "cfo", "name": "CFO"}), set()),
        (lambda d: d["brief"]["items"].clear(), set()),
    ],
)
def test_a_change_elsewhere_undoes_no_look(change: Any, again: set[str]) -> None:
    assert asked_again(change) == again


def test_a_look_holds_when_the_same_draft_is_built_again() -> None:
    first, again = looked(matrix_retail()), looked(matrix_retail())
    assert [x.key for x in first] == [x.key for x in again]


def test_a_site_page_is_asked_again_for_what_its_steps_filled_in_only_where_it_shows_them() -> None:
    def shows(only: list[str] | None) -> set[str]:
        """The screens a new label on a step's field asks again for."""
        doc = matrix_retail()
        page = next(p for p in doc["apps"]["pages"] if p["layout"] == "case")
        for refs in page["regions"].values():
            for ref in refs:
                if ref["block"] == "case_fields":
                    ref["props"] = {} if only is None else {"sections": only}
        before = {x.key for x in looked(doc)}
        doc["fields"]["dd_oc_cc"]["label"] = "OC"
        return {x.screen.key for x in looked(doc) if x.key not in before}

    both = {"step:legal_dd_checklist", "case:store_launch"}
    assert shows(None) == shows(["_steps"]) == both
    assert shows(["_other"]) == {"step:legal_dd_checklist"}


@pytest.mark.parametrize(
    ("block", "props", "shows"),
    [
        ("welcome_hero", {}, False),
        ("welcome_hero", {"find": True}, True),
        ("case_table", {}, True),
        ("kpi_strip", {"tiles": [{"kind": "open_cases"}, {"kind": "awaiting_me"}]}, False),
    ],
)
def test_a_new_stage_name_asks_again_only_for_pages_that_show_it(
    block: str, props: dict[str, Any], shows: bool
) -> None:
    doc = matrix_retail()
    home = doc["apps"]["pages"][0]
    home["regions"] = {k: [] for k in home["regions"]}
    home["regions"][next(iter(home["regions"]))] = [{"block": block, "props": props}]

    def drawn() -> str:
        release = SimpleNamespace(workflow=doc, forms={})
        who = next(iter(preview.people_of(doc)))
        return json.dumps(screens._page(doc, release, home, who, set()))  # type: ignore[arg-type]

    before = drawn()
    doc["flows"][0]["stages"][2]["name"] = "Zed"
    assert (drawn() != before) == shows


def test_a_flow_without_a_site_page_is_looked_at_as_the_built_in_one() -> None:
    doc = matrix_retail()
    doc["apps"]["pages"] = [p for p in doc["apps"]["pages"] if p["layout"] != "case"]
    before = {x.key for x in looked(doc)}
    doc["fields"]["dd_oc_cc"]["label"] = "OC"
    again = {x.screen.key for x in looked(doc) if x.key not in before}
    assert again == {"step:legal_dd_checklist", "case:store_launch"}


def test_a_page_is_looked_at_once_for_each_group_that_sees_the_same() -> None:
    doc = matrix_retail()
    [home] = [x for x in looked(doc) if x.screen.key == "page:home"]
    assert len(home.roles) == len(preview.people_of(preview.build("t", doc).workflow))
    kpi = next(
        n["kpi"]
        for refs in doc["apps"]["pages"][0]["regions"].values()
        for ref in refs
        for n in (ref.get("props") or {}).get("tiles", [])
        if n["kind"] == "kpi"
    )
    next(k for k in doc["kpis"] if k["key"] == kpi)["visible_to"] = ["legal"]
    two = [x for x in looked(doc) if x.screen.key == "page:home"]
    assert len(two) == 2 and {"legal:1", "legal:2"} in [set(x.members) for x in two]
    assert all(x.as_ in x.members for x in two)


def test_a_role_that_cant_see_a_page_isnt_in_its_group() -> None:
    found = {x.screen.key: x for x in looked(matrix_retail())}
    assert not any(m.startswith("design") for m in found["page:legal"].members)
    assert found["step:legal_dd_checklist"].members == ("legal:1",)  # who fills it in


@pytest.mark.parametrize("template", load_templates(), ids=lambda t: t.key)
def test_every_screen_of_a_template_is_looked_at_by_somebody(template: Any) -> None:
    release = preview.build("t", copy.deepcopy(template.workflow))
    assert {x.screen.key for x in screens.looks(release)} == {
        s.key for s in screens.screens(release.workflow)
    }


def test_the_assistant_gets_one_departments_screens_at_a_time() -> None:
    doc = preview.build("t", matrix_retail()).workflow
    seen = [
        screens.Seen(x, "looked at" if x.screen.department is None else "not yet", "d")
        for x in looked(matrix_retail())
    ]
    found = screens.to_ask(doc, seen, "the-client", "https://console.example/")
    assert found["department"] == "Business development" and found["left"] < found["of"]
    assert found["ask"][0]["link"].startswith(
        "https://console.example/clients/the-client/preview?open=page%3Abd&as=bd%3A1"
    )
    assert not any("Legal" in x["name"] for x in found["ask"])
    done = [screens.Seen(x.look, "looked at", "d") for x in seen]
    assert screens.to_ask(doc, done, "the-client", None) is None  # the last one, passed just now
