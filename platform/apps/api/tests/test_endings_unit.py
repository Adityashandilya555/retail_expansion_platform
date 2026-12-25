"""Closing and deleting cases (#526) without a database or engine."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import ValidationError

from zm_api import case_controls, cases, dropped, endings, sandbox
from zm_api.context import ClientContext
from zm_api.errors import Conflict
from zm_worker import notify


def flows(close: dict[str, Any] | None, key: str = "launch") -> dict[str, Any]:
    return {"flows": [{"key": key, "controls": {"close": close} if close else None}]}


def test_the_live_release_says_who_may_close_while_it_has_the_flow() -> None:
    own, live = flows(None), flows({"who": [{"initiator": True}]})
    assert endings.rules_from(live, own, "launch") is live
    assert endings.rules_from(flows(None, "other"), own, "launch") is own
    assert endings.rules_from(None, own, "launch") is own


def test_without_the_setting_nobody_of_the_client_may_close() -> None:
    me = uuid4()
    who: dict[str, Any] = {"user_id": me, "initiator": me, "memberships": [], "roles": set()}
    assert not case_controls.may(flows(None), "launch", "close", **who)
    assert case_controls.may(flows({"who": [{"initiator": True}]}), "launch", "close", **who)


def test_a_live_clients_case_is_refused_before_anything_is_read() -> None:
    ctx = cast(ClientContext, SimpleNamespace(client=SimpleNamespace(stage="live")))
    with pytest.raises(Conflict, match="Only a client in rehearsal"):
        asyncio.run(endings.delete_case(ctx, "MX-0001"))


@pytest.mark.parametrize(
    "body",
    [
        {"action": "close", "instances": ["a"]},
        {"action": "move", "instances": ["a"], "reason": "x"},
        {"action": "delete", "instances": []},
        {"action": "delete", "instances": [str(i) for i in range(21)]},
    ],
)
def test_an_incomplete_or_too_large_request_is_refused(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        dropped.DroppedCasesIn.model_validate(body)


@pytest.mark.parametrize(
    ("status", "cleaning"),
    [("closing:legal", True), ("rejecting:legal", True), ("closing", True), ("open", False),
     ("rejected:legal", False), ("closed", False)],
)  # fmt: skip
def test_a_rejects_cleanup_is_a_cleanup(status: str, cleaning: bool) -> None:
    """Issue 552: a case that is rejecting is closed again only by skipping its clean-up."""
    assert endings._closing(status) is cleaning


def test_a_closed_case_reads_closing_while_its_cleanup_is_open() -> None:
    step = {"activityId": "cleanup-bd", "endTime": None}
    assert cases._cleaning("closed", [step]) == "closing"
    assert cases._cleaning("closed", [{**step, "endTime": "2026-12-22"}]) == "closed"
    assert cases._cleaning("open", [step]) == "open"


def test_people_are_told_it_was_closed_not_withdrawn() -> None:
    event = {"kind": "case_withdrawn", "task_key": None, "stage": None, "payload": {"closed": True}}
    case = {"code": "MX-0001", "flow_key": "launch"}
    assert notify.title(flows(None), case, event) == "MX-0001 was closed"
    assert notify.title(flows(None), case, {**event, "payload": None}) == "MX-0001 was withdrawn"


def test_explain_says_who_may_close() -> None:
    from .test_tasks_unit import matrix_retail

    doc = matrix_retail()
    doc["flows"][0]["controls"] = {"close": {"who": [{"initiator": True}]}}
    said = sandbox.explain(doc, doc["flows"][0]["key"])
    assert "A case may be closed by" in said and "with a reason." in said
