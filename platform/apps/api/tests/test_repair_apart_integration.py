"""A repair move never strands a case (audit of issue 410), on the local pilot engine:
`pytest -m integration` after scripts/dev-up.sh.

A stage apart from the move's target (beside it, or gated on a step, issue 409) is reached by no
stage, so cancelling it for good would leave the end join waiting for ever. The plan of a move,
applied as the API applies it, keeps such a stage running, or starts it again at its entry when
the owner cancels it by name; either way, finishing every open step completes the case.

Engine only, no vault: the database reads of `plan` are stubbed, as in test_settle_engine.py."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import cases, repair, tasks
from zm_api.operaton import OperatonClient

from .test_milestone_moves_integration import (  # noqa: F401  (fixtures)
    AUTH,
    REST,
    complete,
    eventually,
    open_keys,
    rest,
    world,
)

pytestmark = pytest.mark.integration


def begin(w: SimpleNamespace, row: SimpleNamespace, *done: tuple[str, dict[str, str]]) -> str:
    """A case of `row`'s release with BD done, then `done` completed in order."""
    key = f"T-{uuid.uuid4().hex[:6]}"
    params = {"deploymentId": row.deployment_id, "key": row.process_keys["store_launch"]}
    (found,) = w.rest.get("/process-definition", params=params).json()
    started = w.rest.post(
        f"/process-definition/{found['id']}/start",
        json={
            "businessKey": key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "initiator": {"value": "asha", "type": "String"},
            },
        },
    )
    assert started.status_code == 200, started.text
    complete(w.rest, key, "bd_task")
    eventually(lambda: open_keys(w.rest, key), lambda k: {"sign_loi", "design_task"} <= set(k))
    for task, values in done:
        complete(w.rest, key, task, **values)
    w.main = started.json()["id"]
    return key


def repair_move(
    w: SimpleNamespace,
    row: SimpleNamespace,
    key: str,
    branches: list[str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> repair.Plan:
    async def stored(conn: Any, versions: list[int]) -> dict[int, Any]:
        return {v: row.workflow for v in versions}

    async def none_repaired(conn: Any, case_id: Any) -> set[str]:
        return set()

    async def the_one(conn: Any, case: Any) -> list[str]:
        return [w.main]

    monkeypatch.setattr(tasks, "_workflows", stored)
    monkeypatch.setattr(repair, "_repaired_ids", none_repaired)
    monkeypatch.setattr(cases, "instances", the_one)

    class NoDb:
        def connect(self) -> Any:
            return Conn()

    class Conn:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_: Any) -> None:
            return None

    case = tasks.Case(uuid.uuid4(), key, "store_launch", row.version, w.main, datetime.now(UTC))

    async def run() -> repair.Plan:
        operaton = OperatonClient(REST, auth=AUTH, client="test", timeout=30)
        try:
            ctx: Any = SimpleNamespace(
                db=NoDb(), operaton=operaton, client=SimpleNamespace(slug="test")
            )
            found = await repair.plan(ctx, case, "move", "legal", branches)
            await repair._take_back(ctx, case, found.redo.marks, {})  # as `repair` does, first
            await operaton.modify(found.instance_id, found.instructions, "test issue 410")
            return found
        finally:
            await operaton.aclose()

    return asyncio.run(run())


def finish(client: httpx.Client, key: str, main: str) -> list[str]:
    """Complete every open step (Sign LOI signed) until none opens; the steps, in order."""
    done: list[str] = []
    while keys := eventually(lambda: open_keys(client, key), wait=3):
        assert len(done) < 12, done
        complete(client, key, keys[0], sign_loi_outcome="signed")
        done.append(keys[0])
    ended = eventually(
        lambda: client.get(f"/history/process-instance/{main}").json(),
        lambda h: h.get("state") == "COMPLETED",
    )
    assert ended["state"] == "COMPLETED", (done, ended)
    return done


def test_a_move_keeps_a_stage_beside_the_target_running(
    world: SimpleNamespace,  # noqa: F811 (the imported fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v1: Legal and Design run beside each other. Cancelling Design on a move to Legal left
    Fit-out's join waiting for it for ever; now Design keeps running."""
    key = begin(world, world.old)
    found = repair_move(world, world.old, key, None, monkeypatch)
    assert [c["stage"] for c in found.cancelled] == ["legal"]
    two = eventually(lambda: open_keys(world.rest, key), lambda k: len(k) == 2)  # #261: async
    assert two == ["design_task", "sign_loi"]
    assert finish(world.rest, key, world.main)[-1] == "build"


def test_a_move_back_to_a_milestones_stage_keeps_the_gated_stage_running(
    world: SimpleNamespace,  # noqa: F811 (the imported fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v2: Fit-out started on Legal's Sign LOI and runs beside Legal's Register; a move back to
    Legal keeps it, and says so."""
    key = begin(world, world.new, ("design_task", {}), ("sign_loi", {"sign_loi_outcome": "signed"}))
    eventually(lambda: open_keys(world.rest, key), lambda k: k == ["build", "register"])
    found = repair_move(world, world.new, key, None, monkeypatch)
    assert [c["stage"] for c in found.cancelled] == ["legal"]
    assert "Fit-out has already started and keeps going" in found.notes
    two = eventually(lambda: open_keys(world.rest, key), lambda k: len(k) == 2)  # #261: async
    assert two == ["build", "sign_loi"]
    finish(world.rest, key, world.main)


def test_a_gated_stage_cancelled_by_name_starts_again_at_its_gate(
    world: SimpleNamespace,  # noqa: F811 (the imported fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = begin(world, world.new, ("design_task", {}), ("sign_loi", {"sign_loi_outcome": "signed"}))
    eventually(lambda: open_keys(world.rest, key), lambda k: k == ["build", "register"])
    found = repair_move(world, world.new, key, ["legal", "fitout"], monkeypatch)
    assert found.starts == ["legal", "fitout"]
    assert {"type": "startBeforeActivity", "activityId": "after_fitout"} in found.instructions
    assert "Fit-out starts again from its beginning" in found.notes
    # Sign LOI's mark is taken back (issue 550), so Fit-out waits for it to be signed again
    one = eventually(lambda: open_keys(world.rest, key), lambda k: k == ["sign_loi"])
    assert one == ["sign_loi"]
    finish(world.rest, key, world.main)
