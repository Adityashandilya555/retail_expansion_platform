"""The guided setup session (issue 229) through the agent's tools: the open part and its questions
come from the saved draft, and a new client gets no flow before its central object is settled."""

import copy
import json
import os
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import procedure, releases, uniques
from zm_api.agent_eval import CASES
from zm_schema import coverage

from .setup_session import (
    ASSOCIATED,
    CENTRAL,
    ORGANISATION,
    PARTS,
    Doc,
    Op,
    answers,
    batch,
    stage,
    step,
    who,
)
from .test_tools import blank, call, held, refused, sent  # noqa: F401 (held: the draft in memory)

VENDOR: Op = (
    "add_flow",
    {
        "key": "vendor", "name": "Vendors", "case_label": "Vendor", "case_label_plural": "Vendors",
        "icon": "folder", "case_code": "VN-{seq:4}", "start_performers": [who("admin")],
        "start_form": "start", "first_stage": None,
    },
)  # fmt: skip


@pytest.fixture
def new(held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    async def no_cases(_ctx: Any) -> list[Any]:
        return []

    monkeypatch.setattr(uniques, "listed", no_cases)  # which would read a real vault
    held.doc = copy.deepcopy(blank())
    return held


def do(state: SimpleNamespace, op: Op) -> Doc:
    result = call(state, op[0], sent(*op))
    assert result["ok"], result
    return result


def part(state: SimpleNamespace) -> Doc:
    return call(state, "next_steps", {})["session"]


def test_a_new_clients_first_question_is_the_central_object(new: SimpleNamespace) -> None:
    steps = call(new, "next_steps", {})
    found = steps["session"]
    assert found["part"] == "central_object" and found["guided"]
    assert [q["id"] for q in found["ask"]] == ["central_name", "central_start", "central_unique"]
    assert all(q["default"] and q["compulsory"] for q in found["ask"])
    assert [p["state"] for p in found["parts"]] == ["open", *["waiting"] * 7]
    assert steps["summary"].startswith("Setup is at part 1 of 8, Central object: ask its 3")


def test_no_flow_is_added_before_the_central_object_is_settled(new: SimpleNamespace) -> None:
    assert "central_name, central_start, central_unique" in refused(new, *VENDOR)
    assert "what a case is about" in refused(new, *batch("A flow", VENDOR))
    # one of three isn't enough, nor is an answer without words, nor "doesn't apply"
    some = answers(
        central_name="A Site", central_start="Its name", central_unique=("answered", " ")
    )
    assert refused(new, *batch("A flow", VENDOR, some)).endswith("batch: central_unique")
    skip = answers(central_name=("not_needed", "x"), central_start="y", central_unique="none")
    assert refused(new, *batch("A flow", skip, VENDOR)).endswith("batch: central_name")


def test_the_blank_templates_own_flow_is_no_way_round_it(new: SimpleNamespace) -> None:
    """Review of #584: only new flow keys were looked at, so the process could go into `main`."""
    site = batch(
        "A stage", *stage("site", "Site", "admin", ["work"], step("s1", "S", who("admin")))
    )
    assert "what a case is about" in refused(new, *site)
    assert "what a case is about" in refused(new, "remove_task", {"task_id": "do_work"})
    do(new, ("add_department", {"key": "bd", "name": "BD", "levels": ["Executive"]}))  # no process
    do(new, CENTRAL)
    do(new, site)


def test_next_steps_says_when_nobody_was_asked(new: SimpleNamespace) -> None:
    assert "note" not in part(new)
    do(new, ("load_template", {"template": "matrix-retail"}))
    assert "Nobody was asked what a case is about" in part(new)["note"]


def test_a_batch_is_judged_on_its_end_result(new: SimpleNamespace) -> None:
    said = answers(central_name="A Site", central_start="Its name", central_unique="none")
    do(new, batch("Both", VENDOR, said))  # whichever comes first
    assert [f["key"] for f in new.doc["flows"]] == ["main", "vendor"]


def test_once_settled_a_flow_can_be_added_on_its_own(new: SimpleNamespace) -> None:
    do(new, CENTRAL)
    do(new, VENDOR)


def test_asking_the_central_object_again_stops_new_flows_until_it_is_answered(
    new: SimpleNamespace,
) -> None:
    do(new, CENTRAL)
    do(new, answers(central_name=("open", "")))
    assert part(new)["part"] == "central_object"
    assert refused(new, *VENDOR).endswith("batch: central_name")


@pytest.mark.parametrize("items", [None, [], "older"])
def test_a_draft_from_before_the_session_takes_a_flow_as_ever(
    new: SimpleNamespace, items: Any
) -> None:
    if items is None:
        del new.doc["brief"]
    else:
        old = {"id": "case", "part": "objects", "ask": "What is a case?", "state": "open"}
        new.doc["brief"] = {"items": [old] if items else []}
    do(new, VENDOR)


def test_a_template_a_release_and_a_change_request_take_a_flow_as_ever(
    held: SimpleNamespace,  # noqa: F811
    new: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import uuid

    from zm_api.agent import tools

    from .test_tools import OWNER, sha

    start = copy.deepcopy(new.doc)
    args = {**VENDOR[1], "draft_sha256": sha(start)}
    applied = tools.call(new.ctx, OWNER, "add_flow", args, change_request_id=uuid.uuid4())
    assert asyncio.run(applied)["ok"]
    new.doc = start

    async def live(_conn: Any) -> Any:
        return SimpleNamespace(version=1)

    with monkeypatch.context() as m:
        m.setattr(releases, "active_release", live)
        do(new, VENDOR)
    new.doc = copy.deepcopy(start)
    do(new, ("load_template", {"template": "matrix-retail"}))
    vendor = {**VENDOR[1], "start_performers": [who("legal")], "start_form": "vendor_start"}
    do(new, ("add_flow", vendor))


def test_from_a_template_back_to_blank_is_no_new_flow(held: SimpleNamespace) -> None:  # noqa: F811
    from zm_api.templates import load_templates

    held.doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "matrix-retail"))
    do(held, ("load_template", {"template": "blank"}))
    assert part(held)["part"] == "central_object"


def test_each_part_is_one_batch_and_the_next_one_opens(new: SimpleNamespace) -> None:
    for key, op in PARTS.items():
        assert part(new)["part"] == key
        do(new, op)
    found = part(new)
    assert found["part"] is None and found["ask"] == []
    assert len(new.log) == len(PARTS)  # what the eval records as saved changes
    # what a draft can't hold yet, and what waits for a later release, is kept and stops nothing
    assert [i["id"] for i in found["later"]] == ["associated_objects", "survey_waits"]
    assert not [g for g in coverage(new.doc) if g.severity == "error"]


def test_the_uploads_of_a_form_are_asked_for_in_one_question_and_read_back(
    new: SimpleNamespace,
) -> None:
    """Issue 752: a size in the draft that nobody gave is a suggestion, still to be asked."""
    new.ctx.client.stage = "rehearsal"  # a live client is asked nothing
    for op in (CENTRAL, ASSOCIATED, ORGANISATION, PARTS["tasks"]):
        do(new, op)
    slot = {"task_id": "a2", "required": True, "section": None, "required_if": None}
    loi = {**slot, "key": "loi", "label": "Signed LOI", "accept": ["pdf"], "max_mb": 25,
           "keep_versions": True, "min_files": None, "max_files": None}  # fmt: skip
    photos = {**slot, "key": "photos", "label": "Site photos", "accept": ["jpg", "png"],
              "max_mb": 10, "keep_versions": False, "min_files": 3, "max_files": 10}  # fmt: skip
    do(new, batch("Uploads", ("add_document_slot", loi), ("add_document_slot", photos)))
    steps = call(new, "next_steps", {})
    assert steps["session"]["part"] == "tasks"
    [sizes, cases] = steps["session"]["ask"]
    assert (sizes["id"], cases["id"]) == ("files_a2", "sites_per_month")
    assert "(Signed LOI, Site photos)" in sizes["ask"] and "at most 10 MB each" in sizes["default"]
    assert steps["uploads"]["mb_per_case"] == 125
    new.ctx.client.stage = "live"
    assert part(new)["part"] == "approvals"
    new.ctx.client.stage = "rehearsal"
    assert {g["path"] for g in steps["gaps"] if g["rule"] == "slot_size"} == {
        "fields.loi", "fields.photos",
    }  # fmt: skip

    op = answers(files_a2=("default", "As suggested"), sites_per_month="100")
    op[1]["items"][0]["refs"] = ["fields.loi", "fields.photos"]
    do(new, op)
    steps = call(new, "next_steps", {})
    assert steps["session"]["part"] == "approvals"
    assert "slot_size" not in {g["rule"] for g in steps["gaps"]}
    assert steps["uploads"]["gb_per_month"] == 12.5 and steps["uploads"]["gb_per_year"] == 150.0


def test_a_refresh_goes_on_from_the_first_unsettled_part(new: SimpleNamespace) -> None:
    do(new, CENTRAL)
    do(new, ASSOCIATED)
    # nothing but the saved draft carries over
    again = SimpleNamespace(ctx=new.ctx, doc=None)
    new.doc = json.loads(json.dumps(new.doc))
    found = part(again)
    assert found["part"] == "organisation"
    assert [q["id"] for q in found["ask"]] == ["org_departments", "org_starters", "org_people"]


def test_going_back_reopens_the_part_and_keeps_the_later_ones(new: SimpleNamespace) -> None:
    for op in (CENTRAL, ASSOCIATED, ORGANISATION):
        do(new, op)
    do(new, answers(associated_objects=("open", "")))
    found = part(new)
    assert found["part"] == "associated_objects"
    assert [p["state"] for p in found["parts"][:4]] == ["settled", "open", "settled", "waiting"]
    do(new, answers(associated_objects=("not_needed", "none")))
    assert part(new)["part"] == "tasks"


def test_the_4_and_5_example_asks_about_b1_when_a1_fails(new: SimpleNamespace) -> None:
    """Issue 229's own example, saved without a word on what happens when a step fails."""
    for op in (CENTRAL, ASSOCIATED, ORGANISATION):
        do(new, op)
    four = [step(f"a{n}", f"A{n}", who("legal")) for n in range(1, 5)]
    lanes = {"flow": "main", "stage": "legal", "before": None, "key": "at_once"}

    def after(*steps: str) -> list[Doc]:
        return [{"stage": "legal", "step": s} for s in steps]

    legal = {"flow": "main", "key": "legal", "name": "Legal", "department": "legal", "after": []}
    five = {"b1": after("a1", "a2"), "b2": after("a3"), "b3": ["b1"], "b4": ["legal"],
            "b5": ["b2", "b3", "b4"]}  # fmt: skip
    do(
        new,
        batch(
            "The 4 and 5 steps",
            answers(tasks_legal="A1 to A4 at once", tasks_projects="B1 to B5"),
            ("add_stage", {**legal, "icon": "scale", "tasks": []}),
            ("add_parallel", {**lanes, "lanes": [[s] for s in four]}),
            *(
                op
                for key, waits in five.items()
                for op in stage(
                    key,
                    key.upper(),
                    "projects",
                    waits,
                    step(f"do_{key}", key.upper(), who("projects")),
                )
            ),
            ("remove_stage", {"flow": "main", "stage": "work"}),
        ),
    )
    found = part(new)
    assert found["part"] == "tasks" and len(found["ask"]) == 9
    b1 = next(q for q in found["ask"] if q["id"] == "step_do_b1")
    assert "what happens to 'B1' if 'A1' or 'A2' is skipped or rejected?" in b1["ask"]
    assert "once 'Legal' ends 'B1' doesn't start by itself" in b1["default"]  # issue 546
    # each has a default to accept, all in one message and one batch
    do(new, answers(**{q["id"]: ("default", q["default"]) for q in found["ask"]}))
    assert part(new)["part"] == "approvals"


def test_an_added_department_is_asked_about(new: SimpleNamespace) -> None:
    for op in PARTS.values():
        do(new, op)
    do(new, ("add_department", {"key": "finance", "name": "Finance", "levels": ["Executive"]}))
    found = part(new)
    assert found["part"] == "tasks" and [q["id"] for q in found["ask"]] == ["tasks_finance"]


def test_the_session_and_procedure_are_named_and_readable(new: SimpleNamespace) -> None:
    for tool in ("get_overview", "next_steps"):
        named = call(new, tool, {})["procedure"]
        assert named["version"] == procedure.version() and named["tool"] == "get_procedure"
    read = call(new, "get_procedure", {})
    assert read["version"] == procedure.version() and read["text"] == procedure.text()


def test_the_procedure_covers_every_part_and_only_todays_tools() -> None:
    import re

    from zm_api import client_setup
    from zm_api.agent import tools
    from zm_schema.session import PARTS as TITLES

    text = procedure.text()
    at = [text.index(f"**{n}. {title}") for n, title in enumerate(TITLES.values(), 1)]
    assert at == sorted(at) and text.index("**Rehearse**") < text.index("**Release**")
    verbs = r"`((?:add|set|update|remove|get|list|propose|test|simulate|apply|next|validate)_\w+)"
    known = {*tools.TOOLS, *client_setup.TOOLS}
    assert set(re.findall(verbs, text)) <= known


def test_an_example_is_never_the_agents_to_set(new: SimpleNamespace) -> None:
    result = call(new, "set_brief", sent(*answers(central_name=("example", "x"))))
    assert not result["ok"] and "don't fit" in result["summary"]


@pytest.mark.parametrize(
    ("name", "done", "left"), [("half-way", 2, "organisation"), ("organised", 3, "tasks")]
)
def test_the_eval_fixtures_are_the_draft_after_those_parts(
    new: SimpleNamespace, name: str, done: int, left: str
) -> None:
    """ZM_WRITE_FIXTURES=1 writes them again after a change to the parts before."""
    for op in list(PARTS.values())[:done]:
        do(new, op)
    path = CASES / "fixtures" / f"setup-{name}.json"
    if os.environ.get("ZM_WRITE_FIXTURES"):
        path.write_text(json.dumps(new.doc, indent=2, ensure_ascii=False) + "\n")
    assert json.loads(path.read_text()) == new.doc and part(new)["part"] == left
