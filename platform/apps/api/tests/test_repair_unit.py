"""#243 without the stack: who may repair a case, and that a refused engine call records nothing."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import repair, tasks
from zm_api.errors import Forbidden, UnprocessableContent
from zm_api.operaton import OperatonError

from .test_repair_flow_unit import FakeDb
from .test_tasks_unit import matrix_retail


def test_repair_by_default_is_the_top_level_of_management() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]["key"]
    assert repair.may_repair(doc, flow, {"management": 1})  # management has one level
    assert not repair.may_repair(doc, flow, {"bd": 2, "legal": 2})
    # another top level: only it
    for d in doc["org"]["departments"]:
        if d["key"] == "management":
            d["levels"].append({**d["levels"][0], "n": 2})
    assert not repair.may_repair(doc, flow, {"management": 1})
    assert repair.may_repair(doc, flow, {"management": 2})
    # no management department: nobody (only owners)
    doc["org"]["departments"] = [d for d in doc["org"]["departments"] if d["key"] != "management"]
    assert not repair.may_repair(doc, flow, {"management": 2, "bd": 2})


def test_a_user_not_in_repair_by_is_refused_403() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    flow["repair_by"] = [{"department": "legal", "level": 2}]
    assert repair.may_repair(doc, flow["key"], {"legal": 2})
    assert repair.may_repair(doc, flow["key"], {"legal": 3})  # at or above
    for levels in ({"legal": 1}, {"bd": 2}, {"management": 1}, {}):
        with pytest.raises(Forbidden) as refused:
            repair.require(doc, flow["key"], levels)
        assert refused.value.status == 403


class RefusingEngine:
    async def modify(self, instance_id: str, instructions: list, annotation: str) -> None:
        err = OperatonError("modify", 400, "BadUserRequestException")
        err.upstream_message = "cannot cancel activity instance x"
        raise err


def test_an_engine_failure_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    case = SimpleNamespace(id=uuid.uuid4(), code="MX-0001", process_instance_id="pi-1")
    found = repair.Plan("move", "design", "pi-1", None, [], [], [], ["design"])

    async def case_for(*_: Any) -> Any:
        return case

    async def plan(*_: Any) -> repair.Plan:
        return found

    async def record(*_: Any) -> int:
        raise AssertionError("recorded after the engine refused")

    monkeypatch.setattr(repair, "_case_for", case_for)
    monkeypatch.setattr(repair, "plan", plan)
    monkeypatch.setattr(repair, "_record", record)

    async def by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": case}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    ctx: Any = SimpleNamespace(operaton=RefusingEngine(), db=FakeDb())
    body = repair.RepairIn(action="move", stage="design", reason="wrong stage")
    with pytest.raises(UnprocessableContent) as refused:
        asyncio.run(repair.repair(ctx, uuid.uuid4(), "client", "MX-0001", body))
    assert refused.value.status == 422
    assert "cannot cancel activity instance x" in str(refused.value.detail)
