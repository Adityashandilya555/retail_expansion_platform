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
from zm_schema.session import ROUNDS as TITLES

from .setup_session import (
    CENTRAL,
    PEOPLE,
    ROUNDS,
    Doc,
    Op,
    answers,
    batch,
    field,
    form,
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
    assert found["part"] == "people" and found["guided"]
    first = found["ask"][:3]
    assert [q["id"] for q in first] == ["central_name", "central_start", "central_unique"]
    assert all(q["default"] and q["compulsory"] for q in first)
    assert [p["state"] for p in found["parts"]] == ["open", *["waiting"] * 4]
    assert steps["summary"].startswith("Setup is at round 1 of 5, The thing and the people: ask")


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
    assert part(new)["ask"][0]["id"] == "central_name"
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
    assert part(held)["ask"][0]["id"] == "central_name"


def test_each_batch_opens_what_comes_next(new: SimpleNamespace) -> None:
    for key, op in ROUNDS:
        assert part(new)["part"] == key, part(new)["ask"]
        over = do(new, op).get("round_over")
        assert (over == TITLES[key]) is (part(new)["part"] != key), (key, over)  # issue 689
    found = part(new)
    assert found["part"] is None and found["ask"] == []
    assert len(new.log) == len(ROUNDS)  # what the eval records as saved changes
    # what a draft can't hold yet, and what waits for a later release, is kept and stops nothing
    assert [i["id"] for i in found["later"]] == ["associated_objects", "survey_waits"]
    assert not [g for g in coverage(new.doc) if g.severity == "error"]
    # issue 742: nothing nobody was asked about, and next the owner hears one case
    missing = {g.rule for g in coverage(new.doc)}
    assert "case_told" in missing and missing <= {"case_told", "home_hero"}, missing


def test_the_yes_to_the_told_case_is_kept_with_its_process(new: SimpleNamespace) -> None:
    """Issue 742: asked again when how a case moves changes, not for a label."""

    def told() -> bool:
        return not [g for g in coverage(new.doc) if g.rule == "case_told"]

    for _, op in ROUNDS:
        do(new, op)
    yes = {"id": "told_case", "part": "pages", "ask": "Is this how it goes?", "state": "answered",
           "answer": "Yes", "people": None}  # fmt: skip
    assert not told()
    do(new, ("set_brief", {"items": [yes]}))
    assert told()
    label = next(i for i in new.doc["apps"]["nav"])
    label["label"] = "Start here"
    assert told()
    do(new, ("set_sla", {"task_id": "a1", "on": "task", "sla": {"due": "P5D"}}))
    assert not told()


def test_an_approval_by_a_position_is_saved_as_soon_as_it_is_named(new: SimpleNamespace) -> None:
    """Issue 742: "role 'cfo' is not in org.roles", since positions were asked about later."""
    do(new, CENTRAL)
    assert "roles_named" in [q["id"] for q in part(new)["ask"]]  # with the departments
    for _, op in ROUNDS[1:3]:
        do(new, op)
    do(new, ("add_role", {"key": "cfo", "name": "CFO", "department": "legal",
                          "sees": None, "may": [], "read_only": False}))  # fmt: skip
    assert part(new)["part"] == "steps"
    over = {"field": "rent", "op": "gt", "value": 1000000}
    link = {"department": None, "level": None, "mode": "one", "of": 1, "k": 1,
            "approver": {"role": "cfo"}, "when": over}  # fmt: skip
    chain = {"task_id": "a2", "chain": [link], "send_back_to": [], "allow_reject": True,
             "reject_reasons": [], "on_reject": "close_case"}  # fmt: skip
    do(new, batch("Rent", field("rent", "number", "Rent"), form("title_check", "title_result",
       "rent"), ("set_approval_chain", chain)))  # fmt: skip
    [legal] = [q for q in part(new)["ask"] if q["id"] == "tasks_legal"]
    assert legal["rows"][1]["approval"] == "CFO when 'Rent' is above 1000000"


def test_a_refresh_goes_on_from_the_first_unsettled_part(new: SimpleNamespace) -> None:
    do(new, CENTRAL)
    # nothing but the saved draft carries over
    again = SimpleNamespace(ctx=new.ctx, doc=None)
    new.doc = json.loads(json.dumps(new.doc))
    found = part(again)
    assert found["part"] == "people"
    assert [q["id"] for q in found["ask"]] == [
        "associated_objects", "org_departments", "org_starters", "org_people", "roles_named"
    ]  # fmt: skip


def test_going_back_reopens_the_part_and_keeps_the_later_ones(new: SimpleNamespace) -> None:
    for _, op in ROUNDS[:3]:
        do(new, op)
    back = do(new, answers(associated_objects=("open", "")))
    assert "round_over" not in back  # the steps are still open
    found = part(new)
    assert found["part"] == "people" and [q["id"] for q in found["ask"]] == ["associated_objects"]
    assert [p["state"] for p in found["parts"][:3]] == ["open", "settled", "waiting"]
    do(new, answers(associated_objects=("not_needed", "none")))
    assert part(new)["part"] == "steps"


def test_the_4_and_5_example_asks_about_b1_when_a1_fails(new: SimpleNamespace) -> None:
    """Issue 229's own example, saved without a word on what happens when a step is skipped."""
    for op in (CENTRAL, PEOPLE):
        do(new, op)
    four = [step(f"a{n}", f"A{n}", who("legal")) for n in range(1, 5)]
    skip = {"field": "city", "op": "eq", "value": "Pune"}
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
            answers(way_normal="A1 to A4 at once, then B1 to B5", pages_home="The usual"),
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
    # once A1 may be skipped, nothing is saved before it is said what B1 does then
    asks = refused(new, "set_skip_if", {"task_id": "a1", "condition": skip})
    assert "invalid" in asks
    wait = {"flow": "main", "stage": "b1", "after": five["b1"], "if_not_met": "start"}
    do(
        new,
        batch(
            "What if", ("set_skip_if", {"task_id": "a1", "condition": skip}), ("set_after", wait)
        ),
    )
    found = part(new)
    assert [q["id"] for q in found["ask"]] == ["tasks_legal"]  # one yes for its four rows
    assert [r["step"] for r in found["ask"][0]["rows"]] == ["A1", "A2", "A3", "A4"]
    do(new, answers(tasks_legal=("default", "Yes")))
    found = part(new)
    assert [q["id"] for q in found["ask"]][0] == "tasks_projects"
    assert [q["id"] for q in found["ask"]] == ["tasks_projects"]
    b1 = found["ask"][0]["rows"][0]
    assert b1["waits_for"] == "'A1' is done and 'A2' is done"
    # each has a default to accept, all in one message and one batch
    do(new, answers(**{q["id"]: ("default", q["default"]) for q in found["ask"]}))
    assert [q["id"] for q in part(new)["ask"]] == ["approvals_who", "approvals_when"]


def test_an_added_department_is_asked_about(new: SimpleNamespace) -> None:
    for _, op in ROUNDS:
        do(new, op)
    do(new, ("add_department", {"key": "finance", "name": "Finance", "levels": ["Executive"]}))
    found = part(new)
    assert found["part"] == "steps" and [q["id"] for q in found["ask"]] == ["tasks_finance"]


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
    ("name", "done", "left"), [("half-way", 1, "people"), ("organised", 2, "way")]
)
def test_the_eval_fixtures_are_the_draft_after_those_parts(
    new: SimpleNamespace, name: str, done: int, left: str
) -> None:
    """ZM_WRITE_FIXTURES=1 writes them again after a change to the parts before."""
    for _, op in ROUNDS[:done]:
        do(new, op)
    path = CASES / "fixtures" / f"setup-{name}.json"
    if os.environ.get("ZM_WRITE_FIXTURES"):
        path.write_text(json.dumps(new.doc, indent=2, ensure_ascii=False) + "\n")
    assert json.loads(path.read_text()) == new.doc and part(new)["part"] == left
