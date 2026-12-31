"""Issue 740: the screens of a draft, and the role each is opened as."""

import copy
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
