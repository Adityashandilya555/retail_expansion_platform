"""Issue 366 on a real engine (`-m integration`): a changed rule table is re-checked from the
decision the case's stage really evaluated, and asking again writes no second history row.

Engine only, no vault: any Operaton of our image (`OPERATON_PILOT_PORT`, the service account of
docker-compose.yml), so it runs on ports other than the local stack's, as
infra/operaton/tests and packages/compiler/tests/test_deploy.py do.
"""

import asyncio
import copy
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import recheck
from zm_api.operaton import OperatonClient
from zm_compiler import Release, compile
from zm_schema import migrate

pytestmark = pytest.mark.integration

REST = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)
# a flow `capex` whose one stage looks the approver up in `approver_matrix`, then asks them
RULES = Path(__file__).parents[3] / "packages/schema/tests/valid/rule_tables.json"
VALUES = {"region": "north", "category": "it", "amount": 1_200_000}  # row 1 of the table


@pytest.fixture
def rest() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as client:
        yield client


@pytest.fixture
def deploy(rest: httpx.Client) -> Iterator[Callable[[Release, str], str]]:
    created: list[str] = []

    def _deploy(release: Release, name: str) -> str:
        files = {n: (n, xml, "application/xml") for n, xml in release.bpmn.items()}
        response = rest.post("/deployment/create", data={"deployment-name": name}, files=files)
        assert response.status_code == 200, response.text
        created.append(response.json()["id"])
        return str(response.json()["id"])

    yield _deploy
    for deployment in created:
        rest.delete(f"/deployment/{deployment}", params={"cascade": "true"})


def eventually(read: Callable[[], Any], timeout: float = 20) -> Any:
    end = time.monotonic() + timeout
    while not (found := read()) and time.monotonic() < end:
        time.sleep(0.3)
    return found


def stored(doc: dict[str, Any]) -> dict[str, Any]:
    """The workflow as a release stores it (publish.py)."""
    return migrate(copy.deepcopy(doc)).model_dump(mode="json", by_alias=True, exclude_unset=True)


def test_a_changed_rule_table_is_rechecked_from_the_engines_history(
    rest: httpx.Client, deploy: Callable[[Release, str], str]
) -> None:
    slug = f"t{uuid.uuid4().hex[:8]}"
    old = json.loads(RULES.read_text())
    new = copy.deepcopy(old)
    new["rules"]["approver_matrix"]["rows"][0]["then"]["level"] = "management__L1"
    v1, v2 = compile(migrate(copy.deepcopy(old)), slug), compile(migrate(copy.deepcopy(new)), slug)
    d1, d2 = deploy(v1, f"{slug}-v1"), deploy(v2, f"{slug}-v2")
    main = v1.process_keys["capex"]

    # a case on v1 (by its definition: the key alone would start v2), past the table
    (definition,) = rest.get("/process-definition", params={"deploymentId": d1, "key": main}).json()
    code = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/{definition['id']}/start",
        json={
            "businessKey": code,
            "variables": {
                "region": {"value": "north", "type": "String"},
                "category": {"value": "it", "type": "String"},
                "amount": {"value": 1_200_000, "type": "Long"},
                "initiator": {"value": "u1", "type": "String"},
            },
        },
    )
    assert started.status_code == 200, started.text
    decision = f"zm_{slug}__rule__approver_matrix"

    def history() -> int:
        params = {"decisionDefinitionKey": decision}
        return int(rest.get("/history/decision-instance/count", params=params).json()["count"])

    assert eventually(history) == 1  # the stage looked the approver up: finance__L3

    changed = recheck.changed_rules(stored(old), stored(new), "capex")
    assert [(r.kind, r.id) for r in changed] == [("rule_table", "pick_approver")]
    release: Any = SimpleNamespace(
        deployment_id=d2, process_keys=v2.process_keys, workflow=stored(new)
    )
    recheck._EVALUATED.clear()

    async def twice() -> list[dict[str, tuple[str, str]]]:
        operaton = OperatonClient(REST, auth=AUTH, client=slug)
        try:
            return [
                await recheck.tables(operaton, release, "capex", code, changed, VALUES)
                for _ in range(2)  # an impact read, then the worker's next pass
            ]
        finally:
            await operaton.aclose()

    first, again = asyncio.run(twice())
    assert first == {"pick_approver": ("level: finance__L3", "level: management__L1")}
    assert again == first
    # v2's table was evaluated once (that writes a history row), not on every read
    assert history() == 2
