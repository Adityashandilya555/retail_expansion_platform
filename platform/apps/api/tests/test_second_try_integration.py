"""A submission whose first send was cut goes out again as the first would have (issue 739), on the
local stack: `pytest -m integration` after scripts/dev-up.sh. The unit side: test_tasks_unit.py.
"""

import asyncio
import copy
import uuid
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import sending, tasks
from zm_api.operaton import OperatonClient, OperatonError

from . import test_at_once_integration as _once
from .conftest import eventually
from .test_at_once_integration import World, env, world  # noqa: F401
from .test_people import workflow as people_workflow
from .test_publish import engine_client, vault_sql
from .test_tasks import Stack

pytestmark = pytest.mark.integration

DESIGN = {"department": "design", "level": 1}
PEOPLE = {
    "sam": ("design", 1),
    **dict.fromkeys(("priya", "asha", "dev", "ravi"), ("budget", 1)),
    **dict.fromkeys(("lena", "lou", "liv"), ("legal", 1)),
}
MANAGERS = {"priya": "asha", "dev": "ravi"}


def workflow() -> dict[str, Any]:
    """Sam names the owner, whose manager approves; two of three in Legal then decide. `unnamed`:
    the same, its start doesn't ask for an owner."""
    doc = people_workflow()
    doc["fields"]["owner"] = {"type": "user", "label": "Owner", "required": True}
    row = [{"field": "owner"}]
    doc["forms"]["owner"] = {"sections": [{"key": "o", "title": "O", "rows": [row]}]}
    launch = doc["flows"][0]
    launch["start"]["performers"] = [DESIGN]
    form = launch["start"]["form"]
    doc["forms"]["unnamed"] = copy.deepcopy(doc["forms"][form])
    doc["forms"][form]["sections"][0]["rows"].append(row)
    chain = [
        {"approver": {"manager_of": "owner"}},
        {"approver": {"department": "legal", "level": 1}, "mode": "at_least", "of": 3, "k": 2},
    ]
    step = {"name": "Confirm", "form": "owner", "performer": DESIGN, "approval": {"chain": chain}}
    launch["stages"][0]["tasks"] = [{"id": "confirm", **step}]
    unnamed = {
        **launch,
        "key": "unnamed",
        "name": "Unnamed",
        "start": {**launch["start"], "form": "unnamed"},
        "stages": [
            {**launch["stages"][0], "key": "u_stage", "tasks": [{"id": "u_confirm", **step}]}
        ],
    }
    doc["flows"].append(unnamed)
    return doc


@pytest.fixture(scope="module", autouse=True)
def people() -> Iterator[None]:
    """`world` publishes these."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_once, "workflow", workflow)
        mp.setattr(_once, "PEOPLE", PEOPLE)
        yield


@pytest.fixture(autouse=True)
def managers(people: None, world: World) -> None:  # noqa: F811
    for who, boss in MANAGERS.items():
        reports_to(world, who, boss)


def reports_to(world: World, who: str, boss: str | None) -> None:  # noqa: F811
    to = world.ids[boss] if boss else None
    vault_sql("pilot", "update app.users set reports_to = %s where id = %s", to, world.ids[who])


def start(world: World, owner: str | None) -> str:  # noqa: F811
    values = {"store_name": "Koramangala", "city": "Bengaluru"}
    if owner:
        values["owner"] = world.ids[owner]
    body = {"flow": "store_launch" if owner else "unnamed", "values": values}
    started = world.http.post("/app/cases", json=body, headers=world.auth("sam"))
    assert started.status_code == 201, started.text
    return str(started.json()["code"])


async def silent(*_: Any) -> None:
    raise OperatonError("cut", None, None)


def send(world: World, who: str, step: Any, **body: Any) -> int:  # noqa: F811
    response = world.http.post(
        f"/app/tasks/{step['task']['id']}/submit",
        json={"values": {}, "seen": step["seen"], **body},
        headers={**world.auth(who), "Idempotency-Key": str(uuid.uuid4())},
    )
    return int(response.status_code)


def second_try(world: World) -> Counter[str]:  # noqa: F811
    async def run() -> Counter[str]:
        async with Stack() as stack:
            return await tasks.reconcile(await stack.ctx(world.slug), older_than=0)

    return asyncio.run(run())


NO_MANAGER = "Dev has no manager set; ask your client admin"


def whys(world: World, code: str) -> list[Any]:  # noqa: F811
    """Who was told that a submit of the case failed, and why."""
    return vault_sql(
        "pilot",
        "select e.payload ->> 'user', e.payload ->> 'reason' from app.events e"
        " join app.cases c on c.id = e.case_id where c.code = %s and e.kind = 'submission_failed'",
        code,
    )


def open_for(world: World, code: str) -> set[str]:  # noqa: F811
    """Who has a step of the case in their inbox."""
    return {p for p in PEOPLE if world.get(p, f"/app/tasks?case={code}")}


@pytest.mark.parametrize("before", ["priya", None])
def test_the_approval_goes_to_the_manager_of_the_person_in_these_answers(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    before: str | None,
) -> None:
    code = start(world, before)
    step = world.step("sam", code)
    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "set_variables", silent)
        assert send(world, "sam", step, values={"owner": world.ids["dev"]}) == 202
    assert second_try(world) == Counter(committed=1)
    assert eventually(lambda: open_for(world, code) == {"ravi"}), open_for(world, code)


@pytest.mark.parametrize("boss", ["asha", None])
def test_a_manager_who_changed_while_it_waited_is_the_one_asked(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    boss: str | None,
) -> None:
    """Issue 747: it was saved while Ravi was Dev's manager."""
    code, sent = start(world, "priya"), tasks._sent
    step = world.step("sam", code)

    async def later(*args: Any) -> Any:
        reports_to(world, "dev", boss)
        return await sent(*args)

    with monkeypatch.context() as mp:
        mp.setattr(tasks, "_sent", later)
        status = send(world, "sam", step, values={"owner": world.ids["dev"]})
    assert status == (200 if boss else 422)
    asked = {boss or "sam"}
    assert eventually(lambda: open_for(world, code) == asked), open_for(world, code)


def test_who_was_told_saved_hears_that_the_manager_is_gone(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 747: the same words as the worker's, as sending it again won't help before that."""
    code, sent = start(world, "priya"), tasks._sent
    step = world.step("sam", code)

    async def later(*args: Any) -> Any:
        reports_to(world, "dev", None)
        await asyncio.sleep(1)
        return await sent(*args)

    with monkeypatch.context() as mp:
        mp.setattr(tasks, "_sent", later)
        mp.setattr(sending, "ANSWER_IN", 0.5)
        assert send(world, "sam", step, values={"owner": world.ids["dev"]}) == 202
        assert eventually(lambda: whys(world, code))
    assert whys(world, code) == [(world.ids["sam"], NO_MANAGER)]
    assert world.step("sam", code)["prefill"]["owner"] == world.ids["dev"]


def test_a_manager_gone_meanwhile_gives_the_step_back_with_its_answers(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = start(world, "priya")
    step = world.step("sam", code)
    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "set_variables", silent)
        assert send(world, "sam", step, values={"owner": world.ids["dev"]}) == 202
    reports_to(world, "dev", None)
    assert second_try(world) == Counter(failed=1)
    assert second_try(world) == Counter()  # once
    assert open_for(world, code) == {"sam"}
    again = world.step("sam", code)
    assert again["task"]["id"] == step["task"]["id"]
    assert "owner" in again["draft"]["fields"]
    assert again["prefill"]["owner"] == world.ids["dev"]
    assert whys(world, code) == [(world.ids["sam"], NO_MANAGER)]
    reports_to(world, "dev", "ravi")  # mended: they send it again
    assert send(world, "sam", again, values={"owner": world.ids["dev"]}) == 200
    assert eventually(lambda: open_for(world, code) == {"ravi"})


def test_a_step_of_several_carries_who_decided_what(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = start(world, "priya")
    assert send(world, "sam", world.step("sam", code), values={"owner": world.ids["dev"]}) == 200
    assert send(world, "ravi", world.step("ravi", code), outcome="approve") == 200
    first = eventually(lambda: list(world.get("lena", f"/app/tasks?case={code}")))[0]
    step = world.get("lena", f"/app/tasks/{first['id']}")
    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "set_task_local", silent)
        assert send(world, "lena", step, outcome="approve") == 202
    assert second_try(world) == Counter(committed=1)
    with engine_client("pilot") as op:
        params = {"taskIdIn": first["id"], "variableNameLike": "zm_%"}
        found = op.get("history/variable-instance", params=params).json()
    noted = {v["name"]: v["value"] for v in found}
    assert noted["zm_decided_by"] == world.ids["lena"] and noted["zm_outcome"] == "approve"


def test_a_first_try_that_landed_is_left_as_it_is(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its answer was lost: Operaton is told nothing more, though Dev's manager changed since."""
    code = start(world, "priya")
    step, real = world.step("sam", code), OperatonClient.complete

    async def lost(self: OperatonClient, *args: Any) -> None:
        await real(self, *args)
        raise OperatonError("complete", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "complete", lost)
        assert send(world, "sam", step, values={"owner": world.ids["dev"]}) == 202
    reports_to(world, "dev", None)
    assert second_try(world) == Counter(committed=1)
    assert eventually(lambda: open_for(world, code) == {"ravi"})


def test_a_first_try_that_lands_after_the_step_was_given_back_is_saved(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile on #840: Operaton was still at it when Dev turned out to have no manager."""
    code = start(world, "priya")
    step, real = world.step("sam", code), OperatonClient.complete
    late: list[Any] = []

    async def slow(self: OperatonClient, *args: Any) -> None:
        late.extend(args)
        raise OperatonError("complete", None, None)

    async def land() -> None:
        async with Stack() as stack:
            await real((await stack.ctx(world.slug)).operaton, *late)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "complete", slow)
        assert send(world, "sam", step, values={"owner": world.ids["dev"]}) == 202
    reports_to(world, "dev", None)
    assert second_try(world) == Counter(failed=1)
    asyncio.run(land())
    assert second_try(world) == Counter(committed=1)
    assert eventually(lambda: open_for(world, code) == {"ravi"})
    assert world.get("sam", f"/app/cases/{code}")["fields"]["owner"]["name"] == "Dev"
