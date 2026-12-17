"""#422 on the local stack: `pytest -m integration` after scripts/dev-up.sh.

A site stays on v1 while v2 moves BD's people (a merge into PE, or a swap of BD's levels). The
step it was waiting at moves at publish (#332); the step it reaches afterwards is created from
v1's BPMN under v1's group names, and the worker's pass (`org_moves.follow`, then `finish`)
moves it once. A site moved to v2 before the pass gets the same, once, when the move is recorded.
"""

import asyncio
import json
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import migration, org_moves

from .conftest import eventually
from .test_cases_integration import fill
from .test_publish import engine_client, vault_sql
from .test_publish_flow import V2_LABEL, Site, draft, env, site  # noqa: F401 (fixtures)
from .test_tasks import Stack

pytestmark = pytest.mark.integration

MERGE = [{"from": {"department": "bd", "level": None}, "to": {"department": "pe", "level": None}}]
SWAP = [
    {"from": {"department": "bd", "level": 1}, "to": {"department": "bd", "level": 2}},
    {"from": {"department": "bd", "level": 2}, "to": {"department": "bd", "level": 1}},
]


@pytest.fixture
def moving(site: Site) -> Iterator[Site]:  # noqa: F811 (the fixture it wraps)
    yield site
    # before `site` clears the releases these refer to
    vault_sql("pilot", "delete from app.task_group_moves")
    vault_sql("pilot", "delete from app.membership_moves")
    vault_sql("pilot", "delete from app.case_migrations")


def publish_v2(s: Site, moves: list[dict[str, Any]]) -> None:
    doc = json.loads(draft(V2_LABEL))  # a real change too
    doc["org"]["moves"] = moves
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    assert s.publish()["version"] == 2


def do(s: Site, user: str, form: str, code: str, **body: Any) -> None:
    task = s.task(user, form, code)
    detail = s.http.get(f"/app/tasks/{task['id']}", headers=s.as_user(user))
    assert detail.status_code == 200, detail.text
    values = fill(detail.json()["form"]["schema"])
    headers = s.as_user(user, **{"Idempotency-Key": str(uuid.uuid4())})
    response = s.http.post(
        f"/app/tasks/{task['id']}/submit", json={"values": values, **body}, headers=headers
    )
    assert response.status_code == 200, response.text


def open_step(code: str, key: str) -> str:
    """The id of case `code`'s open task `key`, from the engine."""

    def read() -> list[dict[str, Any]]:
        with engine_client("pilot") as op:
            found = op.get(
                "task", params={"processInstanceBusinessKey": code, "taskDefinitionKey": key}
            )
            return found.json()

    (task,) = eventually(read)
    return task["id"]


def groups_of(task_id: str) -> list[str]:
    with engine_client("pilot") as op:
        links = op.get(f"task/{task_id}/identity-links", params={"type": "candidate"}).json()
    return sorted(x["groupId"] for x in links if x.get("groupId"))


def plans_of(task_id: str) -> list[tuple[int, list[str], list[str], bool]]:
    rows = vault_sql(
        "pilot",
        "select release_version, add_groups, remove_groups, done_at is not null"
        " from app.task_group_moves where task_id = %s order by release_version",
        task_id,
    )
    return [(v, list(a), list(r), d) for v, a, r, d in rows]


def worker_pass(s: Site) -> Counter[str]:
    """The reconciler's org-move steps: `follow`, then `finish`."""

    async def go() -> Counter[str]:
        async with Stack() as stack:
            ctx = await stack.ctx(s.slug)
            return await org_moves.follow(ctx) + await org_moves.finish(ctx)

    return asyncio.run(go())


def to_approval(s: Site, code: str, reviewer: str) -> str:
    """Drive site `code` from its review to its details' approval; the approval's task id."""
    do(s, reviewer, "bd_review_draft", code, outcome="shortlist")
    do(s, "bd1", "bd_site_details", code)
    return open_step(code, "bd_approve_details")


def test_a_step_a_site_on_v1_reaches_after_a_merge_goes_to_the_merged_department(
    moving: Site,
) -> None:
    s = moving
    assert s.publish()["version"] == 1
    code = s.start()["code"]
    review = open_step(code, "bd_review_draft")
    assert groups_of(review) == ["bd__L2"]

    publish_v2(s, MERGE)  # BD's people join PE: bd1 is PE L1, bd2 PE L2; the site stays on v1
    assert groups_of(review) == ["pe__L2"]  # open at publish: #332 moved it
    assert plans_of(review) == [(2, ["pe__L2"], ["bd__L2"], True)]
    # a step #332 planned gets nothing more
    assert worker_pass(s)["tasks_followed"] == 0
    assert len(plans_of(review)) == 1

    approval = to_approval(s, code, "bd2")
    assert groups_of(approval) == ["bd__L2"]  # v1's names: nobody holds BD L2 any more

    first = worker_pass(s)
    assert (first["tasks_followed"], first["tasks_moved"]) == (1, 1)
    assert groups_of(approval) == ["pe__L2"]
    assert plans_of(approval) == [(2, ["pe__L2"], ["bd__L2"], True)]
    s.task("bd2", "bd_approve_details", code)  # PE L2 sees it in My work

    again = worker_pass(s)
    assert (again["tasks_followed"], again["tasks_moved"]) == (0, 0)
    assert groups_of(approval) == ["pe__L2"] and len(plans_of(approval)) == 1


def test_a_swap_reaches_a_step_created_after_it_once(moving: Site) -> None:
    s = moving
    assert s.publish()["version"] == 1
    code = s.start()["code"]

    publish_v2(s, SWAP)  # bd1 is BD L2 now, bd2 BD L1
    approval = to_approval(s, code, "bd2")  # the review moved to BD L1 at publish
    assert groups_of(approval) == ["bd__L2"]  # v1's seniors' group: bd1, a v1 junior, has it

    assert worker_pass(s)["tasks_followed"] == 1
    assert groups_of(approval) == ["bd__L1"]  # v1's seniors, BD L1 since v2
    s.task("bd2", "bd_approve_details", code)
    # applied once: running the pass again doesn't swap it back
    assert worker_pass(s)["tasks_followed"] == 0
    assert groups_of(approval) == ["bd__L1"]
    assert plans_of(approval) == [(2, ["bd__L1"], ["bd__L2"], True)]


def test_a_step_created_on_v1_follows_once_when_its_site_moves_before_the_pass(
    moving: Site,
) -> None:
    s = moving
    assert s.publish()["version"] == 1
    code = s.start()["code"]
    publish_v2(s, MERGE)
    approval = to_approval(s, code, "bd2")
    assert groups_of(approval) == ["bd__L2"]

    # the owner moves the site to v2 before the worker's pass
    started = s.http.post(
        f"/owner/clients/{s.client_id}/migration",
        json={"from_version": 1, "codes": [code]},
        headers=s.as_owner(),
    )
    assert started.status_code == 201, started.text

    async def settle() -> bool:
        async with Stack() as stack:
            return await migration.settle(await stack.ctx(s.slug))

    deadline = time.monotonic() + 90
    while asyncio.run(settle()):
        assert time.monotonic() < deadline
        time.sleep(1)
    assert vault_sql("pilot", "select release_version from app.cases where code = %s", code) == [
        (2,)
    ]
    # recording the move planned the step once, from v1's names (its marker), not v2's
    assert plans_of(approval) == [(2, ["pe__L2"], ["bd__L2"], False)]

    # every running site is on v2 now: the pass plans nothing, `finish` applies the plan
    done = worker_pass(s)
    assert (done["tasks_followed"], done["tasks_moved"]) == (0, 1)
    assert groups_of(approval) == ["pe__L2"]

    async def follow_again() -> Counter[str]:
        async with Stack() as stack:
            return await org_moves.follow(await stack.ctx(s.slug), [code])

    assert asyncio.run(follow_again())["tasks_followed"] == 0
    assert plans_of(approval) == [(2, ["pe__L2"], ["bd__L2"], True)]
