"""Issue 740: the screens of a draft, and the role each is opened as."""

import copy
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from zm_api import preview, screens
from zm_api.context import Preview, parse_persona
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


def persona_of(doc: Any, key: str) -> Preview:
    found = parse_persona(key)
    assert found is not None
    return preview.persona(doc, found)


@pytest.mark.parametrize("template", load_templates(), ids=lambda t: t.key)
def test_every_step_opens_as_the_role_its_link_names_on_any_day(template: Any) -> None:
    """The sample cases are at random points: none may have the step open. One made for it does."""
    release = preview.build("t", copy.deepcopy(template.workflow))
    doc = release.workflow
    steps = [s for s in screens.screens(doc) if s.key.startswith("step:")]
    for slug, day in (("t", 1), ("shop", 2), ("shop", 17)):
        now = datetime(2027, 1, day, tzinfo=UTC)
        for screen in steps:
            step = screen.key.partition(":")[2]
            who = persona_of(doc, screens.persona_for(doc, screen))
            view = preview.view_of(slug, release, replace(who, step=step), now)
            code = view.data.cases[0].code  # the one made for it; a parallel stage may be open too
            tasks = [t for t in preview.list_tasks(view, "mine", None, None) if t.case_code == code]
            task = next((t for t in tasks if t.id == f"{step}~{code}"), None)
            assert task is not None, (slug, day, step, who.label)
            assert preview.open_task(view, task.id)[0].item == task
            assert preview.get_case(view, task.case_code).row.status == "open"
            codes = [c.code for c in view.data.cases]
            assert len(codes) == len(set(codes))  # a number of its own


def test_a_step_link_adds_a_case_only_for_who_meets_the_step() -> None:
    release = preview.build("t", matrix_retail())
    doc, now = release.workflow, datetime(2027, 1, 1, tzinfo=UTC)

    def first(role: str, step: str | None) -> tuple[int, set[str]]:
        who = replace(persona_of(doc, role), step=step)
        view = preview.view_of("t", release, who, now)
        newest = view.data.cases[0]
        return len(view.data.cases), {t.step["id"] for t in newest.open}

    plain = first("legal:1", None)[0]
    count, open_there = first("legal:1", "legal_dd_checklist")
    assert count == plain + 1 and "legal_dd_checklist" in open_there
    assert first("legal:2", "legal_dd_checklist")[0] == plain + 1  # their team's
    assert first("design:1", "legal_dd_checklist")[0] == plain
    assert first("legal:1", "no_such_step")[0] == plain


def test_a_step_of_the_starter_opens_as_who_may_start_its_own_flow() -> None:
    """Greptile on issue 740's PR: "Initiator only" is the first flow's starter."""
    doc = matrix_retail()
    second = copy.deepcopy(doc["flows"][0])
    second |= {"key": "upkeep", "name": "Upkeep", "case_label": "Visit"}
    second["case_code"] = {"pattern": "UP-{seq:4}"}
    second["start"]["performers"] = [{"department": "design", "level": 1}]
    stage = second["stages"][0]
    stage |= {"key": "visit", "after": []}
    step = copy.deepcopy(next(t for s in second["stages"] for t in s["tasks"] if t.get("form")))
    stage["tasks"] = [{**step, "id": "visit_notes", "performer": {"initiator": True}}]
    for key in ("approval", "outcomes", "route", "show", "skip_if"):
        stage["tasks"][0].pop(key, None)
    second["stages"] = [stage]
    for key in ("statuses", "watches", "broadcasts", "start_rules", "cleanup"):
        second.pop(key, None)
    doc["flows"].append(second)
    release = preview.build("t", doc)
    screen = screens.find(release.workflow, "step:visit_notes")
    assert (role := screens.persona_for(release.workflow, screen)) == "design:1"
    who = replace(persona_of(release.workflow, role), step="visit_notes")
    view = preview.view_of("t", release, who)
    assert "visit_notes" in {
        t.id.partition("~")[0] for t in preview.list_tasks(view, "mine", None, None)
    }


def test_who_sees_a_screen() -> None:
    doc = matrix_retail()
    page = next(p for p in doc["apps"]["pages"] if p["key"] == "legal")
    page["visible_to"] = ["legal"]
    legal, start = screens.find(doc, "legal"), screens.find(doc, "start:store_launch")
    assert screens.sees(doc, legal, "legal:1") and not screens.sees(doc, legal, "design:1")
    assert not screens.sees(doc, legal, "initiator")
    assert screens.sees(doc, start, "bd:1") and screens.sees(doc, start, "initiator")
    assert not screens.sees(doc, start, "legal:1")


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
