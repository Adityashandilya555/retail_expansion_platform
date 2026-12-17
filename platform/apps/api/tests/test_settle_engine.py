"""#367 "Reopen the stage" on a real engine (`-m integration`): the repair `plan` of a move to a
running stage, applied as the API applies it, takes that stage back to its first step, leaves the
other running stage alone, and the case keeps exactly one active child process per stage.

Engine only, no vault (the two database reads of `plan` are stubbed): any Operaton of our image
(`OPERATON_PILOT_PORT`, the service account of docker-compose.yml), so it runs on ports other than
the local stack's.
"""

import asyncio
import copy
import os
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import repair, tasks
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import migrate

pytestmark = pytest.mark.integration

REST = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)
LEGAL1 = {"department": "legal", "level": 1}

# BD, then Legal (two steps) and Design at once
FLOW: dict[str, Any] = {
    "schema_version": 1,
    "org": {
        "departments": [
            {"key": k, "name": k.title(), "levels": [{"n": 1, "name": "Exec"}]}
            for k in ("bd", "legal", "design")
        ]
    },
    "flows": [
        {
            "key": "store_launch",
            "name": "Store launch",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
            "stages": [
                {
                    "key": "bd",
                    "name": "BD",
                    "department": "bd",
                    "tasks": [{"id": "bd_task", "name": "BD", "performer": {"initiator": True}}],
                },
                {
                    "key": "legal",
                    "name": "Legal",
                    "department": "legal",
                    "after": ["bd"],
                    "tasks": [
                        {"id": "legal_dd", "name": "Due diligence", "performer": LEGAL1},
                        {"id": "legal_agreement", "name": "Agreement", "performer": LEGAL1},
                    ],
                },
                {
                    "key": "design",
                    "name": "Design",
                    "department": "design",
                    "after": ["bd"],
                    "tasks": [
                        {
                            "id": "design_recce",
                            "name": "Recce",
                            "performer": {"department": "design", "level": 1},
                        }
                    ],
                },
            ],
        }
    ],
    "fields": {"site_name": {"type": "text", "label": "Site name", "required": True}},
    "forms": {
        "start": {"sections": [{"key": "s", "title": "Site", "rows": [[{"field": "site_name"}]]}]}
    },
}


@pytest.fixture
def rest() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as client:
        yield client


def eventually(read: Callable[[], Any], timeout: float = 30) -> Any:
    end = time.monotonic() + timeout
    while not (found := read()) and time.monotonic() < end:
        time.sleep(0.3)
    return found


def test_reopening_a_running_stage_starts_it_again_and_keeps_one_process_per_stage(
    rest: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = f"t{uuid.uuid4().hex[:8]}"
    release = compile(migrate(copy.deepcopy(FLOW)), slug)
    files = {n: (n, xml, "application/xml") for n, xml in release.bpmn.items()}
    created = rest.post("/deployment/create", data={"deployment-name": slug}, files=files)
    assert created.status_code == 200, created.text
    try:
        main_key = release.process_keys["store_launch"]
        code = f"T-{uuid.uuid4().hex[:6]}"
        started = rest.post(
            f"/process-definition/key/{main_key}/start",
            json={
                "businessKey": code,
                "variables": {"initiator": {"value": "u1", "type": "String"}},
            },
        )
        assert started.status_code == 200, started.text
        main = started.json()["id"]

        def open_tasks() -> list[str]:
            found = rest.get("/task", params={"processInstanceBusinessKey": code}).json()
            return sorted(t["taskDefinitionKey"] for t in found)

        def complete(key: str) -> None:
            params = {"processInstanceBusinessKey": code, "taskDefinitionKey": key}
            (task,) = eventually(lambda: rest.get("/task", params=params).json())
            done = rest.post(f"/task/{task['id']}/complete", json={"variables": {}})
            assert done.status_code == 204, done.text

        def children() -> list[str]:
            found = rest.post("/process-instance", json={"superProcessInstance": main}).json()
            return sorted(str(c["definitionKey"]).removeprefix(main_key) for c in found)

        complete("bd_task")
        complete("legal_dd")
        assert eventually(lambda: open_tasks() == ["design_recce", "legal_agreement"])
        assert children() == ["__design", "__legal"]

        workflow = release_workflow()

        async def stored(conn: Any, versions: list[int]) -> dict[int, Any]:
            return {v: workflow for v in versions}

        async def none_repaired(conn: Any, case_id: Any) -> set[str]:
            return set()

        monkeypatch.setattr(tasks, "_workflows", stored)
        monkeypatch.setattr(repair, "_repaired_ids", none_repaired)
        case = tasks.Case(uuid.uuid4(), code, "store_launch", 1, main, datetime.now(UTC))

        class NoDb:
            def connect(self) -> Any:
                return Conn()

        class Conn:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_: Any) -> None:
                return None

        async def reopen() -> list[str]:
            operaton = OperatonClient(REST, auth=AUTH, client=slug)
            try:
                ctx: Any = SimpleNamespace(
                    db=NoDb(), operaton=operaton, client=SimpleNamespace(slug=slug)
                )
                found = await repair.plan(ctx, case, "move", "legal", restart_running=True)
                await operaton.modify(found.instance_id, found.instructions, "test #367")
                return found.notes
            finally:
                await operaton.aclose()

        notes = asyncio.run(reopen())
        assert notes == ["The other running stages keep running"]
        # Legal is back at its first step, Design wasn't touched
        assert eventually(lambda: open_tasks() == ["design_recce", "legal_dd"])
        # one child per stage: Legal restarted inside its own process, not a second one beside it
        assert children() == ["__design", "__legal"]
    finally:
        rest.delete(f"/deployment/{created.json()['id']}", params={"cascade": "true"})


def release_workflow() -> dict[str, Any]:
    """The workflow as a release stores it (publish.py)."""
    wf = migrate(copy.deepcopy(FLOW))
    return wf.model_dump(mode="json", by_alias=True, exclude_unset=True)
