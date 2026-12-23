"""Issue 500 on the local stack: everyone a take, a release, a reassignment or a question touches
is told, and the case's history has it: `pytest -m integration` after scripts/dev-up.sh.

One Legal L1 step (Licence check). Levels 1 see only their own cases, as Matrix Retail's do. A list
policy lets the Business admin and Legal L3 take it over. The tests share one module world and run
in file order; each starts its own case.
"""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api.releases import cache_clear
from zm_worker import notify

from .test_publish import vault_sql
from .test_step_holder_integration import ANSWER, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "dev": [("legal", 1)],
    "sup": [("legal", 3)],
    "ravi": [],
    "omar": [],
}
ROLES = {"ravi": "business_admin"}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    doc["org"]["roles"] = [{"key": "business_admin", "name": "Business admin", "sees": "all"}]
    for d in doc["org"]["departments"]:
        for level in d["levels"]:
            level["scope"] = "own" if level["n"] == 1 else "all"
    doc["flows"][0]["reassign"] = {
        "by": [
            {"role": "business_admin"},
            {"department": "legal", "level": 3, "or_above": True},
        ]
    }
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE, ROLES) as w:
        yield w


def tell(w: World) -> None:
    """The worker's notification pass."""

    async def go() -> None:
        async with Stack() as stack:
            await notify.send(await stack.ctx(w.slug), None)

    asyncio.run(go())


def notices(w: World, code: str) -> list[tuple[str, str, str]]:
    """(who, event, link) of the case's in-app notices about steps and questions."""
    who = {v: k for k, v in w.ids.items()}
    rows = vault_sql(
        "pilot",
        "select n.user_id::text, e.kind, n.link from app.notifications n"
        " join app.events e on e.id = n.event_id join app.cases c on c.id = n.case_id"
        " where c.code = %s and n.channel = 'in_app' and (e.kind like 'step_%%' or e.kind like"
        " 'help_%%' or (e.kind = 'task_assigned' and e.actor is not null)) order by n.id",
        code,
    )
    return [(who[u], kind, link) for u, kind, link in rows]


def taken(w: World, who: str, **params: str) -> list[tuple[str, str]]:
    response = w.http.get("/app/tasks/taken", params=params, headers=w.auth(who))
    assert response.status_code == 200, response.text
    return [(t["task_id"], t["by_name"]) for t in response.json()]


def history(w: World, code: str, *kinds: str) -> list[dict[str, Any]]:
    page = w.http.get(f"/app/cases/{code}", headers=w.auth("sup"))
    assert page.status_code == 200, page.text
    return [e for e in page.json()["events"] if e["kind"] in kinds]


def test_asha_is_told_who_took_her_step_and_sees_it_until_it_ends(world: World) -> None:
    """AC 1, with the policy refusing her the step and her level losing the case with it."""
    code = world.start()
    step = world.step(code)
    world.ok("asha", step, "claim")
    world.ok("ravi", step, "assignee", user_id=world.ids["ravi"], reason="urgent")
    tell(world)
    assert notices(world, code) == [("asha", "step_taken", "/app")]  # not Ravi, who did it
    assert taken(world, "asha") == taken(world, "asha", case=code) == [(step, "Ravi")]
    # a status only: she can't submit it, and the case isn't hers any more
    assert world.post("asha", step, "submit", values=ANSWER).status_code in (403, 404, 409)
    assert world.http.get(f"/app/cases/{code}", headers=world.auth("asha")).status_code == 404
    # someone with nothing to do with it learns nothing
    assert taken(world, "omar") == taken(world, "omar", case=code) == []
    world.ok("ravi", step, "submit", values=ANSWER)
    assert taken(world, "asha") == []


def test_bina_answers_and_asha_is_told_and_history_says_who_and_when(world: World) -> None:
    """AC 2."""
    code = world.start()
    step = world.step(code)
    world.ok("asha", step, "claim")
    world.ask("asha", step, "bina")
    world.answer("bina", step)
    tell(world)
    link = f"/app/cases/{code}"
    # Bina is told once that she was asked: `help_asked`, not a task assigned to her too
    assert notices(world, code) == [("bina", "help_asked", link), ("asha", "help_answered", link)]
    asked, answered = history(world, code, "help_asked", "help_answered")
    assert (asked["by_name"], asked["to_name"]) == ("Asha", "Bina")
    assert (answered["by_name"], answered["to_name"]) == ("Bina", "Asha")
    assert asked["at"] < answered["at"]


def test_a_step_moved_while_a_question_is_open_ends_it(world: World) -> None:
    code = world.start()
    step = world.step(code)
    world.ok("asha", step, "claim")
    world.ask("asha", step, "bina")
    world.ok("sup", step, "assignee", user_id=world.ids["dev"], reason="Asha is off")
    tell(world)
    told = [(who, kind) for who, kind, _ in notices(world, code)]
    assert sorted(told) == [
        ("asha", "step_reassigned"),
        ("bina", "help_asked"),
        ("bina", "help_cancelled"),
        ("dev", "task_assigned"),
    ]
    assert [e["kind"] for e in history(world, code, "help_asked", "help_answered")] == [
        "help_asked"
    ]
    (moved,) = [e for e in history(world, code, "reassigned") if e["to_name"] == "Dev"]
    assert moved["from_name"] == "Asha"


def test_a_flow_that_switches_the_event_off_still_records_it(world: World) -> None:
    """AC 3; and with `taken_visible_to` empty nobody sees who has it."""

    def set_flow(**changes: Any) -> None:
        vault_sql(
            "pilot",
            "update app.releases set workflow = jsonb_set(workflow, '{flows,0}',"
            " (workflow #> '{flows,0}') || %s::jsonb)",
            json.dumps(changes),
        )
        cache_clear()

    set_flow(notify=[{"on": "help_asked", "to": "performer", "channel": "in_app"}])
    try:
        code = world.start()
        step = world.step(code)
        world.ok("asha", step, "claim")
        world.ok("ravi", step, "assignee", user_id=world.ids["ravi"], reason="urgent")
        tell(world)
        assert notices(world, code) == []
        (line,) = [e for e in history(world, code, "reassigned") if e["to_name"] == "Ravi"]
        assert (line["by_name"], line["from_name"]) == ("Ravi", "Asha")
        # the notice's switch is not the status's (she lost a step of another test's case too)
        assert (step, "Ravi") in taken(world, "asha")
        set_flow(taken_visible_to=[])
        assert taken(world, "asha") == []
    finally:
        set_flow(notify=None, taken_visible_to=None)
