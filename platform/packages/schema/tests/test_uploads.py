"""Issue 752: the uploads of a draft, whether the owner confirmed their sizes, and the space."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import coverage, uploads
from zm_schema.session import QUESTIONS, session

BLANK = Path(__file__).resolve().parents[2] / "templates" / "blank" / "workflow.json"


def slot(label: str, **rule: Any) -> dict[str, Any]:
    return {"type": "document", "label": label, "document": {"accept": ["pdf"], **rule}}


def doc(*items: dict[str, Any]) -> dict[str, Any]:
    """A step with two uploads on its form, every other question of the setup answered."""
    out = json.loads(BLANK.read_text())
    out["fields"] |= {
        "loi": slot("Signed LOI", max_mb=25, keep_versions=True),
        "photos": slot("Site photos", max_mb=10, min_files=3, max_files=10)
        | {"document": {"accept": ["jpg", "png"], "max_mb": 10, "min_files": 3, "max_files": 10}},
    }
    rows = [[{"field": "loi"}], [{"field": "photos"}]]
    out["forms"]["visit"] = {"sections": [{"key": "files", "title": "Files", "rows": rows}]}
    out["flows"][0]["stages"][0]["tasks"][0] |= {"form": "visit", "name": "Site visit"}
    step = out["flows"][0]["stages"][0]["tasks"][0]["id"]
    asked = [(q.id, q.part) for q in QUESTIONS]
    asked += [("tasks_admin", "tasks"), (f"step_{step}", "tasks")]
    done = [item(i, part) for i, part in asked]
    out["brief"] = {"items": [*done, *items]}
    return out


def item(i: str, part: str = "tasks", **more: Any) -> dict[str, Any]:
    return {"id": i, "part": part, "ask": f"{i}?", "state": "answered", "answer": "yes", **more}


def files(*keys: str, **more: Any) -> dict[str, Any]:
    return item("files_visit", refs=[f"fields.{k}" for k in keys], **more)


def unsaid(d: dict[str, Any]) -> list[str]:
    return [g.path for g in coverage(d) if g.rule == "slot_size"]


def test_one_question_asks_for_every_upload_of_a_form_with_what_the_draft_suggests() -> None:
    found = session(doc())
    assert found.part == "tasks"
    [sizes, cases] = found.ask
    assert (sizes.id, cases.id) == ("files_visit", "sites_per_month")
    assert "uploaded in 'Site visit' (Signed LOI, Site photos)" in sizes.ask
    assert sizes.default == (
        "Signed LOI: 1 file, PDF, at most 25 MB, every version kept."
        " Site photos: 3 to 10 files, JPG or PNG, at most 10 MB each, only the last version kept."
    )


def test_a_size_is_confirmed_by_an_answer_that_names_the_upload() -> None:
    cases = item("sites_per_month", answer="100")
    assert unsaid(doc()) == ["fields.loi", "fields.photos"]
    assert session(doc(files("loi", "photos"), cases)).part is None
    assert unsaid(doc(files("loi", "photos"), cases)) == []
    # added later, or left out of the answer: asked about, that one alone
    later = doc(files("loi"), cases)
    assert unsaid(later) == ["fields.photos"]
    [again] = session(later).ask
    assert again.id == "files_visit_2" and "(Site photos)" in again.ask
    # its answer has an item of its own, so the first one's stands
    both = doc(files("loi"), files("photos") | {"id": "files_visit_2"}, cases)
    assert unsaid(both) == [] and session(both).part is None


def test_two_forms_never_share_a_question() -> None:
    """A follow-up for `visit` beside a form that is named `visit_2`."""
    d = doc(files("loi"))
    d["fields"]["noc"] = slot("NOC", max_mb=5)
    rows = [[{"field": "noc"}]]
    d["forms"]["visit_2"] = {"sections": [{"key": "files", "title": "Files", "rows": rows}]}
    by = {"approver": {"department": "admin", "level": 1}, "form": "visit_2"}
    d["flows"][0]["stages"][0]["tasks"][0]["approval"] = {"chain": [by]}
    ids = [q.id for q in session(d).ask]
    assert ids == ["files_visit_3", "files_visit_2", "sites_per_month"]


def test_a_live_client_isnt_asked_about_the_uploads_it_lives_with() -> None:
    assert session(doc(), live=True).part is None


def test_a_question_asked_and_not_answered_keeps_its_item() -> None:
    sizes, _ = session(doc(files("loi", "photos", state="open"))).ask
    assert sizes.id == "files_visit"


@pytest.mark.parametrize("state", ["open", "later", "not_needed", "example"])
def test_an_answer_that_isnt_one_confirms_nothing(state: str) -> None:
    assert unsaid(doc(files("loi", "photos", state=state))) == ["fields.loi", "fields.photos"]


def test_a_draft_without_uploads_is_asked_nothing_about_them() -> None:
    d = doc()
    del d["forms"]["visit"], d["flows"][0]["stages"][0]["tasks"][0]["form"]
    assert session(d).part is None and unsaid(d) == [] and uploads.space(d) is None


def test_the_space_is_what_every_file_at_its_largest_takes() -> None:
    found = uploads.space(doc()) or {}
    assert found["mb_per_case"] == 125
    assert found["counts"] == (
        "Every file at its largest, one version of each. Each new version of Signed LOI adds to it."
    )
    said = doc(item("sites_per_month", answer="About 1,200, more in winter"))
    found = uploads.space(said) or {}
    assert (found["cases_per_month"], found["gb_per_month"], found["gb_per_year"]) == (
        1200, 150.0, 1800.0,
    )  # fmt: skip


def test_a_slot_with_no_most_says_the_total_can_be_more() -> None:
    d = doc()
    del d["fields"]["photos"]["document"]["max_files"]
    found = uploads.space(d) or {}
    assert found["mb_per_case"] == 55
    assert "No most is set for Site photos, so it can be more." in found["counts"]


@pytest.mark.parametrize(
    ("answer", "cases"),
    [("100", 100), ("About 100.", 100), ("1,200 sites", 1200), ("1,00,000", 100000),
     ("Not known yet.", None), ("1.5k", None), ("50 to 100", None), ("50-100", None),
     ("2k", None), (None, None)],
)  # fmt: skip
def test_only_one_plain_number_is_a_number_of_cases(answer: str | None, cases: int | None) -> None:
    assert uploads.cases_per_month(doc(item("sites_per_month", answer=answer))) == cases


@pytest.mark.parametrize(
    ("rule", "words"),
    [
        ({"max_mb": 5, "max_files": 1}, "1 file, PDF, at most 5 MB,"),
        ({"max_mb": 5, "min_files": 2}, "2 files or more, PDF, at most 5 MB each,"),
        ({"max_mb": 5, "max_files": 4}, "up to 4 files, PDF, at most 5 MB each,"),
        ({"max_mb": 5, "min_files": 4, "max_files": 4}, "4 files, PDF, at most 5 MB each,"),
        ({}, "1 file, PDF, at most 25 MB,"),
    ],
)
def test_a_slot_in_words(rule: dict[str, Any], words: str) -> None:
    d = copy.deepcopy(doc())
    d["fields"]["loi"] = slot("LOI", **rule)
    assert words in uploads.by_form(d)["visit"][0].said()


@pytest.mark.parametrize(
    "broken",
    [
        {"forms": 3},
        {"forms": {"visit": {"sections": [None, {"rows": [None, [None, {"field": 7}]]}]}}},
        {"fields": {"loi": {"type": "document", "document": {"accept": 3, "max_mb": "x"}}}},
        {"brief": {"items": [None, {"id": "x", "state": "answered", "refs": [3]}]}},
        {"flows": [{"stages": 4}, None]},
    ],
)
def test_a_draft_half_made_never_raises(broken: dict[str, Any]) -> None:
    d = doc() | broken
    coverage(d), session(d), uploads.space(d)


def test_a_removed_upload_and_a_form_nobody_fills_in_are_asked_nothing_about() -> None:
    """Greptile on issue 752's PR: a removed field stays in the draft as `hidden`."""
    d = doc()
    assert unsaid(d) == ["fields.loi", "fields.photos"]
    d["fields"]["photos"]["hidden"] = True
    assert unsaid(d) == ["fields.loi"]
    space = uploads.space(d)
    assert space is not None and space["mb_per_case"] == 25
    del d["flows"][0]["stages"][0]["tasks"][0]["form"]  # the step went, its form is left behind
    assert unsaid(d) == [] and uploads.space(d) is None
    d["subflows"] = {"s": {"stages": [{"tasks": [{"key": "b", "lanes": [[{"form": "visit"}]]}]}]}}
    assert uploads.by_form(d)["visit"][0].key == "loi"  # wherever a step is
