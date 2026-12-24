"""A stage whose trigger can't be met any more waits for someone (issue 546), on the local pilot
engine: `pytest -m integration` after scripts/dev-up.sh. Engine only, no vault, as in
test_repair_apart_integration.py."""

import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import attention, tasks
from zm_api.errors import Conflict
from zm_api.operaton import OperatonClient

from .test_milestone_moves_integration import (  # noqa: F401  (fixtures)
    AUTH,
    REST,
    complete,
    draft,
    eventually,
    open_keys,
    releases,
    rest,
)
from .test_repair_apart_integration import begin

pytestmark = pytest.mark.integration


@pytest.fixture
def waits(rest: httpx.Client) -> Iterator[SimpleNamespace]:  # noqa: F811
    """Fit-out after Design and Legal's signed LOI, waiting for someone when it isn't signed."""
    yield from releases(rest, draft(True, if_not_met="wait"), draft(True, if_not_met="wait"))


def test_a_stage_whose_trigger_failed_needs_attention_and_starts_by_hand_once(
    waits: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = begin(waits, waits.old, ("design_task", {}))
    slug = waits.old.process_keys["store_launch"].removeprefix("zm_").split("__")[0]
    case = SimpleNamespace(code=key, flow="store_launch", release_version=1, archived_at=None)

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return {key: case} if key in codes else {}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {1: waits.old.workflow}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)

    class Conn:
        async def execute(self, *_: Any) -> Any:
            return SimpleNamespace(scalars=lambda: [1])

    @asynccontextmanager
    async def connect() -> Any:
        yield Conn()

    def on_engine(call: Any) -> Any:
        async def run() -> Any:
            engine = OperatonClient(REST, auth=AUTH, client="test", timeout=30)
            db = SimpleNamespace(connect=connect)
            try:
                return await call(
                    SimpleNamespace(operaton=engine, db=db, client=SimpleNamespace(slug=slug))
                )
            finally:
                await engine.aclose()

        return asyncio.run(run())

    def start(c: Any) -> Any:
        return attention.start_waiting(c, waits.main, "fitout", "an admin")

    assert on_engine(attention.waiting_items) == []  # Legal may still sign
    with pytest.raises(Conflict):
        on_engine(start)
    complete(waits.rest, key, "sign_loi", sign_loi_outcome="hold")
    complete(waits.rest, key, "register")
    [item] = eventually(lambda: on_engine(attention.waiting_items))
    assert (item.id, item.case_code, item.stage, item.start) == (
        waits.main,
        key,
        "Fit-out",
        "fitout",
    )
    assert open_keys(waits.rest, key) == []
    on_engine(start)
    assert eventually(lambda: open_keys(waits.rest, key)) == ["build"]
    assert on_engine(attention.waiting_items) == []
    with pytest.raises(Conflict):  # sent twice: one Fit-out
        on_engine(start)
    complete(waits.rest, key, "build")
    path = f"/history/process-instance/{waits.main}"
    state = eventually(lambda: waits.rest.get(path).json()["state"], lambda s: s == "COMPLETED")
    assert state == "COMPLETED"
