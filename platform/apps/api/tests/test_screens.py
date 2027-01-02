"""Issue 740: the screens of a draft, and the role each is opened as."""

import asyncio
import copy
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import preview, screens
from zm_api.context import Preview, parse_persona
from zm_api.errors import NotFound
from zm_api.templates import load_templates
from zm_schema.coverage import RULES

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
            {"step:legal_dd_checklist", "step:legal_dd_verdict", "case:store_launch"},
        ),
        # the look of every screen, for its first page to show
        (lambda d: d["apps"].update(theme="warm"), {"page:home"}),
        (lambda d: d["apps"].update(accent="teal"), {"page:home"}),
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

    steps = {"step:legal_dd_checklist", "step:legal_dd_verdict"}  # filled in, then decided on
    assert shows(None) == shows(["_steps"]) == steps | {"case:store_launch"}
    assert shows(["_other"]) == steps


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
        release = SimpleNamespace(workflow=doc, forms={}, process_keys={})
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
    assert again == {"step:legal_dd_checklist", "step:legal_dd_verdict", "case:store_launch"}


def test_a_page_is_looked_at_once_for_each_group_that_sees_the_same() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    everyone = {preview.key(p) for p in preview.people_of(preview.build("t", doc).workflow)}
    # the same for all but the New Site button, which only those who start one have
    starts, rest = sorted(
        (set(x.members) for x in looked(doc) if x.screen.key == "page:home"), key=len
    )
    assert starts == {"bd:1", "bd:2"} and starts | rest == everyone and not starts & rest
    flow["start"]["performers"] = [{"department": "legal", "level": 1}]
    kpi = next(
        n["kpi"]
        for refs in doc["apps"]["pages"][0]["regions"].values()
        for ref in refs
        for n in (ref.get("props") or {}).get("tiles", [])
        if n["kind"] == "kpi"
    )
    next(k for k in doc["kpis"] if k["key"] == kpi)["visible_to"] = ["legal"]
    found = [x for x in looked(doc) if x.screen.key == "page:home"]
    assert sorted(len(x.members) for x in found) == [1, 1, len(everyone) - 2]
    assert {"legal:1"} in [set(x.members) for x in found]  # has the button and the number
    assert all(x.as_ in x.members for x in found)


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


def with_forms(doc: dict[str, Any]) -> dict[str, Any]:
    """An approver's own form (issue 505) and a broadcast's, each a copy of a form there is."""
    flow = doc["flows"][0]
    task = next(t for s in flow["stages"] for t in s["tasks"] if t["id"] == "legal_dd_checklist")
    doc["fields"] |= {k: {"type": "text", "label": k} for k in ("their_note", "recheck_note")}
    for form, field in (("their_form", "their_note"), ("recheck_form", "recheck_note")):
        section = {"key": "main", "title": "Main", "rows": [[{"field": field}]]}
        doc["forms"][form] = {"sections": [section]}
    by = {"department": "management", "level": 1}
    chain = [{"approver": by, "form": "their_form"}]
    task["approval"] = {"chain": chain}
    flow["broadcasts"] = [
        {
            "key": "recheck",
            "label": "Check again",
            "stages": ["legal"],
            "step": {
                "id": "recheck_step",
                "name": "Check again",
                "performer": {"department": "design", "level": 1},
                "form": "recheck_form",
            },
        }
    ]
    return doc


def test_an_approvers_form_and_a_broadcasts_are_screens_that_open() -> None:
    doc = with_forms(matrix_retail())
    release = preview.build("t", doc)
    found = {x.screen.key: x for x in screens.looks(release)}
    [approver] = [k for k in release.forms if "__appr_" in k]
    theirs, sent = found[f"step:{approver}"], found["step:recheck_step"]
    assert (theirs.members, sent.members) == (("management:1",), ("design:1",))
    for look in (theirs, sent):
        step = look.screen.key.partition(":")[2]
        view = preview.view_of("t", release, replace(persona_of(doc, look.as_), step=step))
        mine = {t.id.partition("~")[0]: t.id for t in preview.list_tasks(view, "mine", None, None)}
        assert preview.open_task(view, mine[step])[0].item.id == mine[step]

    def no_reject(d: dict[str, Any]) -> None:
        tasks = [t for s in d["flows"][0]["stages"] for t in s["tasks"]]
        next(t for t in tasks if "approval" in t)["approval"]["allow_reject"] = False

    changed = copy.deepcopy(doc)
    no_reject(changed)  # one button fewer on the approver's form, and nothing else
    before = {x.key for x in looked(doc)}
    assert {x.screen.key for x in looked(changed) if x.key not in before} == {theirs.screen.key}


def test_a_step_to_decide_on_is_a_screen_when_it_shows_something() -> None:
    found = {s.key: s.name for s in screens.screens(matrix_retail())}
    assert found["step:legal_dd_verdict"].endswith(" step")  # buttons, and the answers it is about
    assert "step:bd_review_draft" not in found  # buttons alone


def test_everyone_a_field_may_pick_is_asked_for_what_they_see() -> None:
    """Greptile on issue 740's PR: a senior's own section on a step assigned from a field."""
    doc = matrix_retail()
    design = next(d for d in doc["org"]["departments"] if d["key"] == "design")
    if len(design["levels"]) < 2:
        design["levels"].append({"n": 2, "name": "Design head"})
    form = next(
        t["form"]
        for s in doc["flows"][0]["stages"]
        for t in s["tasks"]
        if t["id"] == "design_recce"
    )
    doc["fields"]["risk"] = {"type": "text", "label": "Risk"}
    own = {
        "key": "risk",
        "title": "Risk",
        "rows": [[{"field": "risk"}]],
        "visible_to": ["design:2"],
    }
    doc["forms"][form]["sections"].append(own)
    found = {x.members: x for x in looked(doc) if x.screen.key == "step:design_recce"}
    assert ("design:2",) in found and any("design:1" in m for m in found)


def test_what_only_a_rehearsal_published_is_left_for_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = matrix_retail()

    class Conn:
        async def execute(self, *_: Any) -> list[Any]:
            return []

    async def none(_conn: Any) -> list[Any]:
        return []

    async def live(_conn: Any) -> Any:
        return SimpleNamespace(workflow=doc)

    monkeypatch.setattr(screens.releases, "published_fields", none)
    monkeypatch.setattr(screens.releases, "active_release", live)

    def rules(stage: str) -> set[str]:
        client = SimpleNamespace(slug="t", stage=stage)
        at = SimpleNamespace(ctx=SimpleNamespace(client=client), doc=doc)
        return {g.rule for g in asyncio.run(screens.gaps(Conn(), at))}  # type: ignore[arg-type]

    assert rules("rehearsal") == {"screens_rehearsed"}
    assert rules("live") == set()
    assert RULES["screens_rehearsed"].stop == "release"


def test_an_approver_who_sees_an_earlier_approvers_answers_has_a_screen() -> None:
    """Greptile on issue 740's PR: the step itself has only buttons."""
    doc = with_forms(matrix_retail())
    flow = doc["flows"][0]
    plain = next(t for s in flow["stages"] for t in s["tasks"] if t["id"] == "bd_review_draft")
    assert not plain.get("form") and not plain.get("show")
    by = {"department": "management", "level": 1}
    first, second = {"approver": by}, {"approver": {"department": "legal", "level": 2}}
    plain["approval"] = {"chain": [first, second]}

    def theirs() -> list[str]:
        return [s.key for s in screens.screens(doc) if s.key.startswith("step:bd_review_draft")]

    assert theirs() == []
    second["form"] = "recheck_form"  # the last one: nobody comes after it
    assert len(theirs()) == 1
    del second["form"]
    first["form"] = "recheck_form"
    assert len(theirs()) == 2


def test_a_senior_who_sees_another_version_of_a_form_is_asked_for() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    task = next(t for s in flow["stages"] for t in s["tasks"] if t["id"] == "legal_dd_checklist")
    task["performer"] = {"department": "legal", "level": 1, "or_above": True}

    def versions() -> list[tuple[str, tuple[str, ...]]]:
        found = [x for x in looked(doc) if x.screen.key == "step:legal_dd_checklist"]
        return [(x.as_, x.members) for x in found]

    assert versions() == [("legal:1", ("legal:1", "legal:2"))]
    section = copy.deepcopy(doc["forms"]["legal_dd_checklist"]["sections"][0])
    doc["fields"]["risk"] = {"type": "text", "label": "Risk"}
    section |= {"key": "risk", "title": "Risk", "rows": [[{"field": "risk"}]]}
    section["visible_to"] = ["legal:2"]
    doc["forms"]["legal_dd_checklist"]["sections"].append(section)
    assert versions() == [("legal:1", ("legal:1",)), ("legal:2", ("legal:2",))]


def test_who_gets_the_start_button_asks_again_for_the_pages_that_have_it() -> None:
    def legal_starts(doc: dict[str, Any]) -> None:
        doc["flows"][0]["start"]["performers"] = [{"department": "legal", "level": 1}]

    # Legal's own page has it for the first time; how the others look with it was seen before
    assert {k for k in asked_again(legal_starts) if k.startswith("page:")} == {"page:legal"}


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
    assert not any("as=legal" in x["link"] for x in found["ask"])
    done = [screens.Seen(x.look, "looked at", "d") for x in seen]
    assert screens.to_ask(doc, done, "the-client", None) is None  # the last one, passed just now
