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

from zm_api import attention, cases, tasks, triggers
from zm_api.errors import Conflict
from zm_api.operaton import OperatonClient

from .test_milestone_moves_integration import (  # noqa: F401  (fixtures)
    AUTH,
    LEGAL1,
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


@pytest.fixture
def checks(rest: httpx.Client) -> Iterator[SimpleNamespace]:  # noqa: F811
    """Design is a sub-flow (issue 549): its second stage is always skipped, the third waits for
    that one, the fourth for the first. Fit-out just follows it and Legal: no gate."""
    doc = draft(False)
    flow = doc["flows"][0]
    at = next(i for i, s in enumerate(flow["stages"]) if s["key"] == "design")
    flow["stages"][at] = {"use": "kyc", "key": "design", "after": ["bd"]}

    def step(key: str) -> dict[str, Any]:
        return {"id": key, "name": key, "performer": LEGAL1}

    def stage(key: str, *tasks: str, **more: Any) -> dict[str, Any]:
        steps = [step(t) for t in tasks]
        return {"key": key, "name": key.upper(), "department": "legal", "tasks": steps, **more}

    doc["subflows"] = {
        "kyc": {
            "name": "KYC",
            "stages": [
                stage("k1", "design_task", "k1b"),
                stage("k2", "k2a", after=["k1"], run_if={"stage": "k1", "is": "rejected"}),
                stage("k3", "k3a", after=["k2"], if_not_met="wait"),
                stage("k4", "k4a", after=["k1"]),
            ],
        }
    }
    yield from releases(rest, doc, doc)


def shown(on_engine: Any, w: SimpleNamespace) -> dict[str, tuple[str, list[str | None]]]:
    """Each stage of the case page: its state, and its triggers'."""
    wf = w.old.workflow
    stored = wf["flows"][0]
    flow = tasks._flow(wf, stored["key"])
    assert flow is not None

    async def read(c: Any) -> list[cases.Stage]:
        names = {f"{p}{s['key']}{x}" for s in flow["stages"] for p, x in cases.STAGE_MARKS}
        names |= triggers.marks(wf, stored)
        rows = await c.operaton.history_variables([w.main], sorted(names))
        calls = await c.operaton.history_activities(w.main)
        held = {v["name"]: v["value"] for v in rows}
        held = await cases.with_sub_flow_marks(c, held, calls, wf, stored)
        calls = await cases.with_inner_activities(c, calls, cases.uses_of(flow))
        found = cases.with_triggers(
            cases.stage_states(flow["stages"], held, calls), held, wf, stored
        )
        at = [w.main, *(a["calledProcessInstanceId"] for a in calls if not a["endTime"])]
        return await cases.with_conditions(c, found, at, wf, stored)

    return {s.key: (s.state, [t.state for t in s.triggers or []]) for s in on_engine(read)}


def test_the_case_page_reads_a_sub_flows_marks_from_its_own_instance(
    checks: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = begin(checks, checks.old, ("design_task", {}))
    on_engine = engine_of(checks, key, monkeypatch)
    assert shown(on_engine, checks)["k4"] == ("queued", ["open"])
    complete(checks.rest, key, "k1b")
    eventually(lambda: open_keys(checks.rest, key), lambda k: "k4a" in k)
    now = shown(on_engine, checks)
    assert (now["k2"], now["k3"]) == (("skipped", ["met"]), ("queued", ["failed"]))
    assert now["k4"] == ("open", ["met"])
    assert now["fitout"] == ("queued", ["open", "open"])
    # someone starts K3 after all, and the sub-flow ends
    complete(checks.rest, key, "k4a")
    [item] = eventually(lambda: on_engine(attention.waiting_items))
    on_engine(lambda c: attention.start_waiting(c, item.id, "k3", "an admin"))
    eventually(lambda: open_keys(checks.rest, key), lambda k: "k3a" in k)
    complete(checks.rest, key, "k3a")
    done = eventually(lambda: shown(on_engine, checks), lambda s: s["k3"][0] == "done")
    rows = checks.rest.get(
        "/history/variable-instance",
        params={"processInstanceId": checks.main, "variableName": "m_design"},
    ).json()
    assert rows == []  # no gate reads it, so the compiler writes none
    assert done["fitout"] == ("queued", ["met", "open"])
    assert done["k2"][0] == "skipped"


def test_a_stage_waiting_for_its_condition_says_so(
    ruled: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = begin(ruled, ruled.old, ("design_task", {}))
    on_engine = engine_of(ruled, key, monkeypatch)
    assert shown(on_engine, ruled)["fitout"] == ("queued", ["met", "open"])
    complete(ruled.rest, key, "sign_loi", sign_loi_outcome="signed")
    eventually(lambda: on_engine(attention.waiting_items))
    assert shown(on_engine, ruled)["fitout"] == ("queued", ["met", "met", "open"])
