"""The sandbox engine (#226) for real, on compose's operaton-sandbox: simulations at once never
meet, and none leaves a deployment behind."""

import asyncio
import os

import httpx
import pytest

from zm_api import sandbox
from zm_compiler import compile
from zm_schema import migrate

from .test_publish_unit import matrix_retail

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    port = os.environ.get("OPERATON_SANDBOX_PORT", "8082")
    monkeypatch.setenv("SANDBOX_OPERATON_URL", f"http://localhost:{port}/engine-rest")
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv(
        "SANDBOX_OPERATON_PASSWORD",
        os.environ.get("ZM_SANDBOX_ADMIN_USER_PASSWORD", "zm-sandbox-local-only"),
    )


def step(task: str | None = None, *, auto: bool = False) -> sandbox.ScriptStep:
    return sandbox.ScriptStep(task=task, values={}, outcome=None, auto=auto, advance=None)


async def two_at_once() -> tuple[sandbox.Trace, sandbox.Trace]:
    draft = matrix_retail()
    workflow = migrate(draft).model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(migrate(draft), "pilot")
    junior = sandbox.Script(start={}, initiator_groups=["bd__L1"], steps=[step("bd_review_draft")])
    senior = sandbox.Script(start={}, initiator_groups=["bd__L2"], steps=[])

    async def one(script: sandbox.Script) -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(
                engine, "pilot", workflow, release, "store_launch", script
            )
        finally:
            await engine.aclose()

    a, b = await asyncio.gather(one(junior), one(senior))
    return a, b


def test_simulations_at_once_stay_apart_and_leave_nothing() -> None:
    junior, senior = asyncio.run(two_at_once())
    # an L1 initiator's draft is reviewed by L2, then they fill the details
    assert [(s.task, s.groups) for s in junior.steps] == [("bd_review_draft", ["bd__L2"])]
    assert [t.task for t in junior.open_tasks] == ["bd_site_details"]
    # an L2 initiator skips the review: their case never saw the other's task
    assert senior.steps == [] and [t.task for t in senior.open_tasks] == ["bd_site_details"]
    assert "Review site draft" in junior.path and "Review site draft" not in senior.path
    found = sandbox.settings.sandbox_operaton()
    assert found is not None
    url, auth = found
    left = httpx.get(f"{url}/deployment", params={"source": sandbox.SOURCE}, auth=auth)
    assert left.json() == []


def test_check_release_takes_the_template() -> None:
    release = compile(migrate(matrix_retail()), "pilot")
    assert asyncio.run(sandbox.check_release("pilot", release)) == []
