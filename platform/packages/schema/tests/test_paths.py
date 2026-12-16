"""The paths a draft's cases can take (#354): enumerated, proved by a run, and `paths_proved`."""

import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import coverage
from zm_schema.approvals import step_ids
from zm_schema.paths import Run, paths, taken

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
ME = {"department": "ops", "level": 1}
AMOUNT = {"field": "amount", "op": "gt", "value": 100}


def task(tid: str, **more: Any) -> dict[str, Any]:
    return {"id": tid, "name": tid, "performer": ME, **more}


def draft() -> dict[str, Any]:
    """One flow with every kind of path: a decision with an otherwise, a parallel block, a wait,
    connectors with and without `on_error`, an approval with a conditional step."""
    chain = [{"approver": ME}, {"approver": {"department": "ops", "level": 2}, "when": AMOUNT}]
    return {
        "flows": [
            {
                "key": "buy",
                "start": {"form": "start"},
                "stages": [
                    {
                        "key": "s1",
                        "department": "ops",
                        "tasks": [
                            task("ask", approval={"chain": chain, "on_reject": "end_stage"}),
                            {
                                "key": "pick",
                                "name": "Pick",
                                "branches": [
                                    {"label": "Big", "when": AMOUNT, "steps": [task("big")]},
                                    {"label": "Odd", "when": AMOUNT, "steps": [task("odd")]},
                                ],
                                "otherwise": [task("small")],
                            },
                            {"key": "both", "lanes": [[task("left")], [task("right")]]},
                            {"id": "pause", "name": "Pause", "wait": {"after": "P2D"}},
                            {"id": "erp", "name": "ERP", "integration": {"connector": "http_post"}},
                            {
                                "id": "mail",
                                "name": "Mail",
                                "integration": {"connector": "email", "on_error": {"to": "ask"}},
                            },
                        ],
                    }
                ],
            }
        ],
        "forms": {"start": {"sections": [{"rows": [[{"field": "amount"}], [{"field": "who"}]]}]}},
    }


def ids(doc: dict[str, Any]) -> list[str]:
    return [p.id for p in paths(doc)]


def test_every_kind_of_path_is_listed_once() -> None:
    assert ids(draft()) == [
        "flow:buy:normal",
        "reject:ask:end_stage",
        "approval:ask:1:above",
        "approval:ask:1:below",
        "decision:pick:0",
        "decision:pick:1",
        "decision:pick:otherwise",
        "lane:both:0",
        "lane:both:1",
        "wait:pause",
        "connector:erp:done",
        "connector:mail:done",
        "connector:mail:refused",
    ]


def test_a_connector_without_on_error_never_asks_for_refused() -> None:
    assert "connector:erp:refused" not in ids(draft())


def test_an_approval_that_cant_reject_has_no_reject_path() -> None:
    doc = draft()
    doc["flows"][0]["stages"][0]["tasks"][0]["approval"]["allow_reject"] = False
    assert not [i for i in ids(doc) if i.startswith("reject:")]


def test_the_templates_paths() -> None:
    def of(key: str) -> list[str]:
        return ids(json.loads((TEMPLATES / key / "workflow.json").read_text()))

    assert of("blank") == ["flow:main:normal"]
    assert of("qsr") == ["flow:store_launch:normal", "reject:qsr_licences:close_case"]
    assert of("matrix-retail") == [
        "flow:store_launch:normal",
        "lane:nso_signoff_lanes:0",
        "lane:nso_signoff_lanes:1",
    ]


def test_a_run_proves_what_it_passed() -> None:
    doc = draft()
    chain = doc["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"]
    first, second = step_ids("ask", chain)
    run = Run(
        flow="buy",
        activities={"ask", first, f"{second}_when", "small", "left", "right", "pause", "erp"},
        outcomes=[("ask", None), (first, "approve"), ("erp", None), ("mail", "refused")],
        case_status="completed",
    )
    assert taken(doc, run) == [
        "flow:buy:normal",
        "approval:ask:1:below",  # its gateway ran and the step didn't
        "decision:pick:otherwise",
        "lane:both:0",
        "lane:both:1",
        "wait:pause",
        "connector:erp:done",
        "connector:mail:refused",
    ]
    rejected = Run(flow="buy", activities={second}, outcomes=[(second, "reject")])
    assert taken(doc, rejected) == ["reject:ask:end_stage", "approval:ask:1:above"]
    assert "flow:buy:normal" not in taken(
        doc, Run(flow="other", activities=(), case_status="completed")
    )


def test_paths_proved_lists_what_no_run_took_as_warnings() -> None:
    doc = json.loads((TEMPLATES / "qsr" / "workflow.json").read_text())
    assert not [g for g in coverage(doc) if g.rule == "paths_proved"]  # no record asked for
    found = [g for g in coverage(doc, set()) if g.rule == "paths_proved"]
    assert [(g.severity, g.tool) for g in found] == [("warning", "simulate_case")] * 2
    assert "flow:store_launch:normal" in found[0].message and found[0].path == "flows[0]"
    left = [g for g in coverage(doc, {"flow:store_launch:normal"}) if g.rule == "paths_proved"]
    assert [g.message for g in left] == [
        "path reject:qsr_licences:close_case isn't simulated on this draft"
    ]


def test_each_path_has_a_skeleton_script_the_tool_takes() -> None:
    for p in paths(draft()):
        assert set(p.script) == {"start", "initiator_groups", "steps"}
        assert p.script["start"] == {"amount": None, "who": None}
        for step in p.script["steps"]:
            assert set(step) == {"task", "values", "outcome", "auto", "advance"}
        assert p.hint
    by_id = {p.id: p for p in paths(draft())}
    assert by_id["wait:pause"].script["steps"][1]["advance"] == "P2D"
    assert by_id["connector:mail:refused"].script["steps"] == [
        {"task": "mail", "values": {}, "outcome": "refused", "auto": False, "advance": None}
    ]


@pytest.mark.parametrize(
    "doc",
    [
        {},
        {"flows": "x"},
        {"flows": [{"key": []}]},
        {"flows": [{"key": "f", "stages": "x"}]},
        {
            "flows": [
                {"key": "f", "stages": [{"tasks": [{"id": "t", "performer": 1, "approval": 3}]}]}
            ]
        },
        {"flows": [{"key": "f", "stages": [{"use": "nope"}]}]},
        {"flows": [{"key": "f", "stages": [{"tasks": [{"key": "d", "branches": "x"}]}]}]},
    ],
)
def test_a_malformed_draft_never_raises(doc: dict[str, Any]) -> None:
    paths(doc)
    coverage(doc, set())


# --- #372 review ---------------------------------------------------------------------------------


@pytest.mark.parametrize("ran", ["wait__event", "wait__timeout"])
def test_a_wait_with_a_timeout_is_proved_by_its_event_or_its_timer(ran: str) -> None:
    """The compiler names the event gateway (or the `remind` sub-process) after the step, and the
    sandbox collects only its message catch `<id>__event` and timer `<id>__timeout`."""
    doc = draft()
    stage = doc["flows"][0]["stages"][0]
    stage["tasks"] = [
        {"id": "wait", "name": "Wait", "wait": {"event": "signed", "timeout": "P3D"}},
    ]
    assert "wait:wait" in ids(doc)
    run = Run(flow="buy", activities=[ran], outcomes=[], case_status="active")
    assert "wait:wait" in taken(doc, run)
    assert "wait:wait" not in taken(doc, Run("buy", ["other"], [], "active"))


def test_a_run_on_an_older_draft_proves_the_paths_its_upgrade_lists() -> None:
    """`next_steps` and Publish list the upgraded draft's paths: a v3 `parallel` group is `lanes`
    there, so a run on the stored v3 draft must prove them by the same ids."""
    tpl = json.loads((TEMPLATES / "blank" / "workflow.json").read_text())
    stage = tpl["flows"][0]["stages"][0]
    stage["tasks"] = [{"parallel": [task("left"), task("right")]}]
    v3 = {**tpl, "schema_version": 3}
    from zm_schema.versioning import upgrade

    listed = [p.id for p in paths(upgrade(dict(v3))) if p.id.startswith("lane:")]
    assert listed == ["lane:left_lanes:0", "lane:left_lanes:1"]
    run = Run(flow=tpl["flows"][0]["key"], activities=["left"], outcomes=[], case_status="active")
    assert "lane:left_lanes:0" in taken(v3, run)
