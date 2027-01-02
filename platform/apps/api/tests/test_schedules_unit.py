"""A case the worker starts by itself (issue 246) goes through the API's own start path: the
system user is its initiator and the case has a code and values like any other. The engine and
the database are mocks; the whole round trip runs in CI's integration job."""

import asyncio
import copy
import uuid
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import tasks
from zm_api.releases import ReleaseRow
from zm_api.templates import load_templates
from zm_compiler import compile
from zm_schema import migrate

SYSTEM = uuid.uuid4()
VALUES = {
    "site_name": "Indiranagar",
    "city": "Bengaluru",
    "address": "12th Main",
    "store_model": "kiosk",
}


def test_scheduled_case_has_a_code_values_and_is_created_by_the_system_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "matrix-retail"))
    spec = compile(migrate(doc), "pilot-local").forms["start:store_launch"]
    release = ReleaseRow(
        version=3,
        deployment_id="d",
        workflow=doc,
        forms={"start:store_launch": {"schema": spec.schema, "layout": spec.layout}},
        ui={},
        routing_vars={},
        process_keys={"store_launch": "p"},
        blocks_used={},
        sha256="x",
        published_by=None,
        published_at=None,  # type: ignore[arg-type]
        active=True,
    )
    inserted: list[dict[str, Any]] = []
    stored: list[tuple[uuid.UUID, dict[str, Any]]] = []
    engine_calls: list[dict[str, Any]] = []
    saved_on: list[Any] = []
    case_id = uuid.uuid4()

    class Conn:
        async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
            sql = str(statement)
            if "insert into app.cases" in sql:
                inserted.append(params or {})
                saved_on.append(self)
                row = {
                    "id": case_id,
                    "code": params["c"],  # type: ignore[index]
                    "flow": params["f"],  # type: ignore[index]
                    "release_version": params["r"],  # type: ignore[index]
                    "process_instance_id": params["p"],  # type: ignore[index]
                    "created_at": datetime(2026, 6, 1, tzinfo=UTC),
                    "started_version": None,
                }
                return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row))
            return SimpleNamespace(scalar_one=lambda: True)  # the key is free

        async def rollback(self) -> None: ...

        commit = rollback

        def begin(self) -> Any:
            return nullcontext()

    @asynccontextmanager
    async def conn() -> Any:
        yield Conn()

    async def definition_in(deployment: str, key: str) -> dict[str, Any]:
        return {"id": "def-1"}

    async def start(definition: str, business_key: str, values: dict[str, Any]) -> dict[str, Any]:
        engine_calls.append({"business_key": business_key, "values": values})
        return {"id": "pi-1"}

    async def person(c: Any, user_id: uuid.UUID) -> Any:
        assert user_id == SYSTEM  # the active system user: no groups, no levels
        return SimpleNamespace(groups=set(), levels={})

    async def active(c: Any) -> ReleaseRow:
        return release

    async def started_with(c: Any, user: uuid.UUID, key: str) -> None:
        return None

    async def next_seq(ctx: Any, pattern: str) -> int:
        return 7

    async def insert_values(c: Any, case: uuid.UUID, values: dict[str, Any], *rest: Any) -> None:
        stored.append((case, dict(values)))

    async def no_documents(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def no_claim(*_: Any) -> None:
        return None

    for name, fn in {
        "person": person,
        "_active": active,
        "_started_with": started_with,
        "_next_seq": next_seq,
        "_insert_values": insert_values,
        "_documents": no_documents,
        "_claim": no_claim,
    }.items():
        monkeypatch.setattr(tasks, name, fn)
    ctx = SimpleNamespace(
        db=SimpleNamespace(connect=conn, begin=conn),
        operaton=SimpleNamespace(definition_in=definition_in, start=start),
        client=SimpleNamespace(slug="pilot"),
    )
    key = "zm-sched:store_launch:2026-06-01:-"
    linked: list[Any] = []

    async def record(conn: Any, new: uuid.UUID) -> None:
        linked.append((conn, new))

    case, started = asyncio.run(
        tasks.start_case(  # type: ignore[arg-type]
            ctx,
            SYSTEM,
            "store_launch",
            VALUES,
            start_key=key,
            check_starter=False,
            record=record,
        )
    )
    assert started and case.code.startswith("MX-") and case.code.endswith("0007")
    assert [(p["u"], p["k"], p["c"]) for p in inserted] == [(SYSTEM, key, case.code)]
    assert linked == [(saved_on[0], case_id)]  # issue 487: in the transaction that saves the case
    assert stored[0][0] == case_id and stored[0][1]["site_name"] == "Indiranagar"
    assert engine_calls[0]["business_key"] == case.code
    assert engine_calls[0]["values"]["initiator"] == str(SYSTEM)  # the process's initiator
    assert case.release_version == 3
