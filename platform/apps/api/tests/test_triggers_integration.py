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


def engine_of(w: SimpleNamespace, key: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs a call with a client context on the real engine, where `key` is the only case."""
    slug = w.old.process_keys["store_launch"].removeprefix("zm_").split("__")[0]
    case = SimpleNamespace(code=key, flow="store_launch", release_version=1, archived_at=None)

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return {key: case} if key in codes else {}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {1: w.old.workflow}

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

    return on_engine


@pytest.fixture
def waits(rest: httpx.Client) -> Iterator[SimpleNamespace]:  # noqa: F811
    """Fit-out after Design and Legal's signed LOI, waiting for someone when it isn't signed."""
    yield from releases(rest, draft(True, if_not_met="wait"), draft(True, if_not_met="wait"))


@pytest.fixture
def ruled(rest: httpx.Client) -> Iterator[SimpleNamespace]:  # noqa: F811
    """As `waits`, and Fit-out's own rule never holds once the LOI is signed (issue 483)."""
    doc = draft(True, if_not_met="wait")
    held = {"outcome": {"task": "sign_loi", "is": "hold"}}
    next(s for s in doc["flows"][0]["stages"] if s["key"] == "fitout")["run_if"] = held
    yield from releases(rest, doc, doc)


def test_a_stage_whose_rule_does_not_hold_needs_attention_and_starts_by_hand(
    ruled: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = begin(ruled, ruled.old, ("design_task", {}))
    on_engine = engine_of(ruled, key, monkeypatch)
    assert on_engine(attention.waiting_items) == []
    complete(ruled.rest, key, "sign_loi", sign_loi_outcome="signed")
    [item] = eventually(lambda: on_engine(attention.waiting_items))
    assert (item.start, item.message) == ("fitout", "The condition it runs on isn't met")
    on_engine(lambda c: attention.start_waiting(c, ruled.main, "fitout", "an admin"))
    eventually(lambda: open_keys(ruled.rest, key), lambda k: "build" in k)
    assert sorted(open_keys(ruled.rest, key)) == ["build", "register"]
    assert on_engine(attention.waiting_items) == []


def test_a_stage_whose_trigger_failed_needs_attention_and_starts_by_hand_once(
    waits: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = begin(waits, waits.old, ("design_task", {}))
    on_engine = engine_of(waits, key, monkeypatch)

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
