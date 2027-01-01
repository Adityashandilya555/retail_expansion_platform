"""Issue 552 through the API: one of three teams at work ends the stage, and what the case's people
then see. The engine's side: `packages/compiler/tests/test_stage_end_engine.py`."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from zm_schema import validate

from .conftest import eventually
from .test_close_case_integration import World, clear, env, flow, fresh, step, vault_sql, world
from .test_close_case_integration import workflow as closing

pytestmark = pytest.mark.integration
__all__ = ["clear", "env", "fresh", "world"]  # fixtures

LOW = "Score below 30"


def workflow(others: str) -> dict[str, Any]:
    no = {"id": "no", "label": "No", "to": "@reject_stage", "others": others}
    reasons = [{"id": "title", "label": "Title not clear"}]
    decides = {"outcomes": [{"id": "yes", "label": "Yes"}, no | {"reject_reasons": reasons}]}
    low = {"when": {"field": "token", "op": "lt", "value": 30}, "to": "@reject_stage"}
    route = {"form": "pay", "route": [low | {"label": LOW, "others": others}]}
    lanes = [[step("title") | decides], [step("money") | route, step("order")], [step("draw")]]
    launch = flow(
        "launch",
        [
            {"key": "check", "tasks": [{"key": "teams", "lanes": lanes}]},
            {
                "key": "next",
                "after": [{"stage": "check", "needs": "ended"}],
                "tasks": [step("hand_over")],
            },
        ],
        "SE-{seq:4}",
    )
    doc = closing(old=False)
    doc["flows"][0] = launch
    assert validate(doc) == []
    return doc


def begin(world: World, says: str | dict[str, Any]) -> str:
    doc = json.dumps(workflow(says) if isinstance(says, str) else says)
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", doc)
    world.call("owner", "POST", "/publish", json={})
    code = world.start()
    assert eventually(lambda: world.names(code) == ["Draw", "Money", "Title"]), world.names(code)
    return code


def no(world: World, code: str, name: str, **body: Any) -> dict[str, Any]:
    [task] = [
        t["id"]
        for t in world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
        if t["name"] == name
    ]
    key = {"Idempotency-Key": str(uuid.uuid4())}
    return world.call("asha", "POST", f"/app/tasks/{task}/submit", json=body, headers=key)


TITLE = {"outcome": "no", "reason": "title", "comment": "Two owners"}


def rejections(world: World, code: str) -> dict[str, tuple[str | None, str | None]]:
    events = world.detail(code)["events"]
    return {e["task_name"]: (e["label"], e["reason"]) for e in events if e["kind"] == "rejected"}


def state(world: World, code: str) -> str:
    return next(s["state"] for s in world.detail(code)["stages"] if s["key"] == "check")


def test_the_others_finish_and_both_reasons_stay(world: World) -> None:
    code = begin(world, "finish")
    no(world, code, "Title", **TITLE)
    assert world.names(code) == ["Draw", "Money"]
    assert state(world, code) == "open"
    assert rejections(world, code) == {"Title": ("Title not clear", "Two owners")}
    no(world, code, "Money", values={"token": 10})
    assert world.names(code) == ["Draw"]  # no order: nothing new opens
    no(world, code, "Draw")
    assert eventually(lambda: world.names(code) == ["Hand Over"]), world.names(code)
    assert state(world, code) == "rejected"
    assert world.detail(code)["status"] == "open"
    assert rejections(world, code) == {
        "Title": ("Title not clear", "Two owners"),
        "Money": (None, LOW),
    }
    # every answer sent is kept
    kept = vault_sql(
        "qsr",
        "select s.task_def_key from app.submissions s join app.cases c on c.id = s.case_id"
        " where c.code = %s and s.task_def_key <> 'start'",
        code,
    )
    assert {k for (k,) in kept} >= {"title", "money", "draw"}


def test_the_others_stop(world: World) -> None:
    code = begin(world, "stop")
    no(world, code, "Title", **TITLE)
    assert eventually(lambda: world.names(code) == ["Hand Over"]), world.names(code)
    assert state(world, code) == "rejected"
    assert rejections(world, code) == {"Title": ("Title not clear", "Two owners")}


def test_a_release_that_doesnt_say_what_the_others_do_keeps_its_history(world: World) -> None:
    """As every release before issue 552: the decision is there, without a `rejected` line."""
    doc = workflow("stop")
    [draw] = doc["flows"][0]["stages"][0]["tasks"][0]["lanes"][2]
    chain = [{"approver": {"department": "bd", "level": 1}}]
    draw["approval"] = {"chain": chain, "allow_self": True, "on_reject": "end_stage"}
    assert validate(doc) == []
    code = begin(world, doc)
    no(world, code, "Draw")
    [approve] = [n for n in world.names(code) if "Draw" in n]
    no(world, code, approve, outcome="reject", comment="Too small")
    assert eventually(lambda: world.names(code) == ["Hand Over"]), world.names(code)
    assert state(world, code) == "rejected" and rejections(world, code) == {}
    said = [(d["outcome"], d["comment"]) for d in world.detail(code)["history"]]
    assert ("reject", "Too small") in said


def test_a_step_reopened_after_its_no_may_pass(world: World) -> None:
    """Its "no" is gone, and nobody is told of a second rejection."""

    def told() -> int:
        sql = (
            "select count(*) from app.events e join app.cases c on c.id = e.case_id"
            " where c.code = %s and e.kind = 'rejected'"
        )
        return vault_sql("qsr", sql, code)[0][0]

    code = begin(world, "finish")
    no(world, code, "Money", values={"token": 10})
    assert world.names(code) == ["Draw", "Title"] and told() == 1
    again = {"action": "step", "stage": "check", "step": "money", "reason": "Wrong amount"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=again)
    assert eventually(lambda: world.names(code) == ["Draw", "Money", "Title"]), world.names(code)
    no(world, code, "Money", values={"token": 80})
    assert eventually(lambda: world.names(code) == ["Draw", "Order", "Title"]), world.names(code)
    assert told() == 1
    no(world, code, "Title", outcome="yes")
    no(world, code, "Draw")
    no(world, code, "Order")
    assert eventually(lambda: world.names(code) == ["Hand Over"]), world.names(code)
    assert state(world, code) == "done"


def test_a_rejection_needs_its_reason(world: World) -> None:
    code = begin(world, "finish")
    [task] = [
        t["id"]
        for t in world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
        if t["name"] == "Title"
    ]
    key = {"Idempotency-Key": str(uuid.uuid4())}
    body = {"outcome": "no", "comment": "Two owners"}
    world.call("asha", "POST", f"/app/tasks/{task}/submit", 422, json=body, headers=key)


def test_everyone_sends_at_the_same_moment(world: World) -> None:
    code = begin(world, "finish")
    with ThreadPoolExecutor(3) as pool:
        sent = [
            pool.submit(no, world, code, "Title", **TITLE),
            pool.submit(no, world, code, "Money", values={"token": 10}),
            pool.submit(no, world, code, "Draw"),
        ]
        assert {s.result()["status"] for s in sent} <= {"committed", "completed"}
    assert eventually(lambda: world.names(code) == ["Hand Over"]), world.names(code)
    assert state(world, code) == "rejected"
    assert set(rejections(world, code)) == {"Title", "Money"}
