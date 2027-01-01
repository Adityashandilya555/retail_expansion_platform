"""A step given to several people (issue 712), on the local stack: `pytest -m integration` after
scripts/dev-up.sh. One Legal L1 step; Sup, Legal L3, is named by the flow's policy, so may give it
to others and take it. Each test starts its own case."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from zm_api import unreachable
from zm_worker import notify, untaken

from .test_publish import vault_sql
from .test_step_holder_integration import ANSWER, PEOPLE, Stack, World, built, save, saved
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    doc = holder_workflow()
    doc["flows"][0]["reassign"] = {"by": [{"department": "legal", "level": 3}]}
    doc["flows"][0] |= {"escalate_to": [{"department": "legal", "level": 3}]}
    doc["flows"][0]["escalate_action"] = "reassign"
    with built(doc, PEOPLE) as w:
        yield w


def give(w: World, step: str, *who: str, **more: Any) -> dict[str, Any]:
    return w.ok("sup", step, "assignee", user_ids=[w.ids[p] for p in who], reason="ill", **more)


def inbox(w: World, who: str) -> set[str]:
    return {t["id"] for t in w.http.get("/app/tasks", headers=w.auth(who)).json()}


def test_two_are_given_it_one_takes_it_and_it_comes_back_to_both(world: World) -> None:
    code = world.start()
    step = world.step(code)
    world.ok("asha", step, "claim")
    saved(world, "asha", step, 0, **ANSWER)
    given = give(world, step, "bina", "chitra")
    assert (given["assignee"], given["offered_to"]) == (None, ["Bina", "Chitra"])

    # AC 1: both can take it, Dev of the same group can't, and Asha's saved answers are there
    assert step in inbox(world, "bina") & inbox(world, "chitra")
    assert step not in inbox(world, "dev") | inbox(world, "asha")
    assert world.post("dev", step, "claim").status_code == 404
    world.ok("bina", step, "claim")
    assert world.detail("bina", step)["prefill"] == ANSWER

    # AC 2: Chitra sees who took it and can't fill it
    assert step not in inbox(world, "chitra")
    taken = world.http.get("/app/tasks/taken", params={"case": code}, headers=world.auth("chitra"))
    assert [(t["task_id"], t["by_name"]) for t in taken.json()] == [(step, "Bina")]
    assert world.post("chitra", step, "claim").status_code == 409
    assert world.post("chitra", step, "submit", values=ANSWER).status_code in (403, 409)

    # AC 3: released, both can take it again
    world.ok("bina", step, "unclaim")
    assert step in inbox(world, "bina") & inbox(world, "chitra")
    assert step not in inbox(world, "dev")

    # AC 4: opened to the group, anyone of it can
    world.ok("sup", step, "assignee", to_group=True, reason="anyone")
    assert step in inbox(world, "dev")
    world.ok("dev", step, "claim")

    page = world.http.get(f"/app/cases/{code}", headers=world.auth("sup")).json()
    moves = [(e["by_name"], e["to_name"]) for e in page["events"] if e["kind"] == "reassigned"]
    assert moves == [
        ("Asha", "Asha"),
        ("Sup", "Bina or Chitra"),
        ("Bina", "Bina"),
        ("Bina", "Bina or Chitra"),
        ("Sup", "Legal & Statutory · L1"),
        ("Dev", "Dev"),
    ]


def test_someone_who_is_no_supervisor_gives_it_to_nobody(world: World) -> None:
    """AC 5: not even the step's holder."""
    step = world.step(world.start())
    world.ok("asha", step, "claim")
    ids = [world.ids["bina"], world.ids["chitra"]]
    refused = world.post("asha", step, "assignee", user_ids=ids, reason="x")
    assert refused.status_code == 403, refused.text
    assert world.detail("asha", step)["editable"] is True


def test_the_level_the_policy_names_takes_a_step_offered_to_others(world: World) -> None:
    step = world.step(world.start())
    give(world, step, "bina", "chitra")
    world.ok("sup", step, "claim")
    assert world.detail("sup", step)["editable"] is True
    world.ok("sup", step, "unclaim")
    assert step in inbox(world, "bina") and step not in inbox(world, "dev")


def test_the_picker_still_lists_only_the_steps_own_level_and_who_is_away(world: World) -> None:
    step = world.step(world.start())
    give(world, step, "bina", "chitra")
    vault_sql(
        "pilot",
        "insert into app.away (user_id, starts_on, ends_on, cover, by_user)"
        " values (%s, current_date - 1, current_date + 2, %s, %s)",
        *(world.ids[p] for p in ("dev", "asha", "sup")),
    )
    try:
        response = world.http.get(
            f"/app/tasks/{step}/assignee/candidates", headers=world.auth("sup")
        )
        found = response.json()
        names = {p["name"] for p in found["people"]}
        assert {"Asha", "Bina", "Chitra", "Dev"} <= names
        assert list(found["away"]) == [world.ids["dev"]] and found["has_group"] is True
    finally:
        vault_sql("pilot", "delete from app.away where user_id = %s", world.ids["dev"])


def test_who_gave_it_is_told_once_when_nobody_takes_it(world: World) -> None:
    left, taken, released, escalated = (world.step(world.start()) for _ in range(4))
    for step in (left, taken, released, escalated):
        give(world, step, "bina", "chitra")
    for step in (taken, released):
        world.ok("bina", step, "claim")
    world.ok("bina", released, "unclaim")
    up = {"department": "legal", "level": 3}
    world.ok("bina", escalated, "escalate", target=up, reason="Too big for us")

    def told(after: timedelta) -> list[Any]:
        async def go() -> None:
            async with Stack() as stack:
                await untaken.announce(await stack.ctx(world.slug), datetime.now(UTC) + after)

        asyncio.run(go())
        return vault_sql(
            "pilot",
            "select task_id, payload ->> 'user' from app.events where kind = 'not_taken'"
            " and task_id in (%s, %s, %s, %s) order by task_id",
            left,
            taken,
            released,
            escalated,
        )

    assert told(timedelta(hours=1)) == []
    # and who took it and let it go didn't give it
    once = sorted((step, world.ids["sup"]) for step in (left, released))
    assert told(timedelta(days=6)) == once
    assert told(timedelta(days=7)) == once


def test_a_save_by_someone_not_chosen_is_refused(world: World) -> None:
    step = world.step(world.start())
    give(world, step, "bina", "chitra")
    assert save(world, "dev", step, 0, **ANSWER).status_code == 404


def test_the_lists_name_who_it_was_given_to_and_keep_its_department(world: World) -> None:
    code = world.start()
    step = world.step(code)
    give(world, step, "bina", "chitra")
    listed = world.http.get("/app/cases", params={"q": code}, headers=world.auth("sup")).json()
    [holder] = next(c for c in listed if c["code"] == code)["holders"]
    assert (holder["state"], holder["group"]) == ("not_taken", "Bina or Chitra")
    assert [d["key"] for d in holder["departments"]] == ["legal"]
    team = world.http.get("/app/team/tasks", headers=world.auth("sup")).json()
    assert [t["offered_to"] for t in team if t["id"] == step] == [["Bina", "Chitra"]]
    path = f"/app/tasks/{step}/assignee/candidates"
    assert world.http.get(path, headers=world.auth("sup")).json()["offered_to"] == [
        "Bina",
        "Chitra",
    ]
    world.ok("bina", step, "claim")
    team = world.http.get("/app/team/tasks", headers=world.auth("sup")).json()
    assert [t["offered_to"] for t in team if t["id"] == step] == [[]]


def test_once_everyone_chosen_has_left_needs_attention_lists_it_and_nothing_moves(
    world: World,
) -> None:
    step = world.step(world.start())
    give(world, step, "bina", "chitra")

    def listed() -> bool:
        async def go() -> bool:
            async with Stack() as stack:
                return step in (await unreachable._found(await stack.ctx(world.slug)))[1]

        return asyncio.run(go())

    leave = "update app.users set status = %s where id = %s"
    try:
        vault_sql("pilot", leave, "deactivated", world.ids["bina"])
        assert not listed()  # Chitra still can
        vault_sql("pilot", leave, "deactivated", world.ids["chitra"])
        assert listed()
        assert step not in inbox(world, "dev")
    finally:
        for who in ("bina", "chitra"):
            vault_sql("pilot", leave, "active", world.ids[who])


def test_giving_it_to_oneself_doesnt_open_it_to_the_group(world: World) -> None:
    """Whoever took it isn't its supervisor: nothing changes, and a retry is no error."""
    step = world.step(world.start())
    two = [world.ids["bina"], world.ids["chitra"]]
    world.ok("sup", step, "assignee", user_ids=two, reason="Asha is ill")
    world.ok("bina", step, "claim")
    for _ in range(2):
        again = world.post("bina", step, "assignee", user_id=world.ids["bina"], reason="x")
        assert again.status_code == 200, again.text
    world.ok("bina", step, "unclaim")
    assert world.post("dev", step, "claim").status_code in (403, 404)
    world.ok("chitra", step, "claim")


def test_a_notice_waits_for_nobody_who_was_told_by_hand(world: World) -> None:
    """The worker's first look at a new step: whoever it was given to by hand was told. Opened to
    its group again, or taken from there, its own notice is due."""
    code = world.start()
    step = world.step(code)
    ((case,),) = vault_sql("pilot", "select id from app.cases where code = %s", code)

    def told() -> bool:
        async def go() -> bool:
            async with Stack() as stack:
                ctx = await stack.ctx(world.slug)
                return await notify._given_by_hand(ctx, {"case_id": case, "task_id": step})

        return asyncio.run(go())

    assert not told()
    give(world, step, "bina", "chitra")
    assert told()
    world.ok("bina", step, "claim")
    assert told()
    world.ok("bina", step, "unclaim")
    assert told()
    world.ok("sup", step, "assignee", user_id=world.ids["dev"], reason="x")
    assert told()
    give(world, step, "bina", "chitra")
    world.ok("sup", step, "assignee", to_group=True, reason="anyone")
    assert not told()
    world.ok("dev", step, "claim")
    assert not told()
