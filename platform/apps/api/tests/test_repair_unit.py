"""#243 without the stack: who may repair a case, and that a refused engine call records nothing."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import repair, tasks
from zm_api.errors import Conflict, Forbidden, UnprocessableContent
from zm_api.operaton import OperatonError

from .test_repair_flow_unit import CASE, Engine, FakeDb, ctx
from .test_tasks_unit import matrix_retail


def test_repair_by_unset_is_nobody_in_the_client() -> None:
    """#511: unset, only platform owners repair; no department name is special."""
    doc = matrix_retail()
    flow = doc["flows"][0]
    assert flow["repair_by"] == [{"department": "management", "level": 1}]  # the template's own
    assert repair.may_repair(doc, flow["key"], {"management": 1})
    del flow["repair_by"]
    assert not repair.may_repair(doc, flow["key"], {"management": 1})
    for d in doc["org"]["departments"]:
        if d["key"] == "management":
            d["key"], d["name"] = "leadership", "Leadership"
    assert not repair.may_repair(doc, flow["key"], {"leadership": 1, "management": 1})


def test_a_role_in_repair_by_lets_its_holders_repair() -> None:
    """#511: a role entry, e.g. Business admin, as for the other policies."""
    doc = matrix_retail()
    doc["org"]["roles"] = [{"key": "business_admin", "name": "Business admin"}]
    flow = doc["flows"][0]
    flow["repair_by"] = [{"role": "business_admin"}]
    assert repair.may_repair(doc, flow["key"], {}, {"business_admin"})
    assert repair.may_repair(doc, flow["key"], {"bd": 1}, frozenset({"business_admin"}))
    assert not repair.may_repair(doc, flow["key"], {"management": 1}, {"other"})
    repair.require(doc, flow["key"], {}, {"business_admin"})
    with pytest.raises(Forbidden):
        repair.require(doc, flow["key"], {"management": 1})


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
    case = SimpleNamespace(
        id=uuid.uuid4(), code="MX-0001", process_instance_id="pi-1", archived_at=None
    )
    found = repair.Plan("move", "design", "pi-1", None, [], [], [], ["design"])

    async def case_for(*_: Any) -> Any:
        return case

    async def plan(*_: Any, **__: Any) -> repair.Plan:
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


def _with_subflow() -> dict[str, Any]:
    doc = matrix_retail()
    stage = doc["flows"][0]["stages"][0]
    doc["subflows"] = {"kyc": {"name": "KYC", "stages": [{**stage, "key": "aml", "after": []}]}}
    doc["flows"][0]["stages"].append({"use": "kyc", "key": "kyc_step", "after": [stage["key"]]})
    return doc


def test_repair_of_an_inner_stage_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = _with_subflow()

    async def workflows(*_: Any) -> dict[int, Any]:
        return {1: doc}

    monkeypatch.setattr(tasks, "_workflows", workflows)
    with pytest.raises(Conflict, match="Stage 'aml' is inside sub-flow 'kyc_step': move or skip"):
        asyncio.run(repair.plan(ctx(Engine()), CASE, "move", "aml"))  # type: ignore[arg-type]
    # the use itself is a stage; a stage the flow lacks is still 422
    with pytest.raises(UnprocessableContent):
        asyncio.run(repair.plan(ctx(Engine()), CASE, "move", "ghost"))  # type: ignore[arg-type]
    assert [e["key"] for e in repair._entries(doc, CASE.flow)][-1] == "kyc_step"
    assert repair._entries(doc, CASE.flow)[-1]["name"] == "KYC"


def test_a_use_key_runs_and_cancels_as_a_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = _with_subflow()

    async def workflows(*_: Any) -> dict[int, Any]:
        return {1: doc}

    monkeypatch.setattr(tasks, "_workflows", workflows)
    engine = Engine(running=("kyc_step",))
    found = asyncio.run(repair.plan(ctx(engine), CASE, "skip", "kyc_step"))  # type: ignore[arg-type]
    assert found.starts == [] and found.stage == "kyc_step"
