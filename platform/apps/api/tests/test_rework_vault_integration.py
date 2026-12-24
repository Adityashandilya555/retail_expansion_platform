"""Issue 550 over HTTP on the local stack: `pytest -m integration` after scripts/dev-up.sh.

Legal's step A1 (approved by Legal L2) runs beside A3 and A4. Three stages start once A1 is
approved, one for each `if_reopened`: B1 keeps going, P1 pauses, R1 restarts. What the engine does
is `test_rework_integration`; here are the submits, the notices, the timeline and who may.
"""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from zm_worker import notify

from .conftest import eventually
from .test_publish import engine_client, vault_sql
from .test_step_holder_integration import ANSWER, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "dev": [("legal", 1)],
    "lena": [("legal", 2)],
    "sup": [("legal", 3)],
}
REASON = "The rent was wrong"
OTHER = {"fssai_no": "20029022000002"}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    flow = doc["flows"][0]
    (one,) = flow["stages"][0]["tasks"]

    def step(key: str, **more: Any) -> dict[str, Any]:
        return {**one, "id": key, "name": key.upper(), **more}

    def after_a1(key: str, how: str) -> dict[str, Any]:
        trigger = {"stage": "statutory", "step": "a1", "if_reopened": how}
        more = {"after": [trigger], "tasks": [step(f"{key}1")]}
        return {"key": key, "name": key.upper(), "department": "legal", **more}

    approval = {"chain": [{"approver": {"department": "legal", "level": 2}}], "allow_reject": False}
    lanes = [[step("a1", approval=approval)], [step("a3")], [step("a4")]]
    flow["stages"][0]["tasks"] = [{"key": "at_once", "lanes": lanes}]
    flow["stages"] += [
        after_a1("b", "keep_going"),
        after_a1("p", "pause"),
        after_a1("r", "restart"),
    ]
    flow["repair_by"] = [{"department": "legal", "level": 3}]
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE) as w:
        yield w


def steps(w: World, code: str, who: str = "dev") -> dict[str, str]:
    found = w.http.get("/app/tasks", params={"case": code}, headers=w.auth(who))
    assert found.status_code == 200, found.text
    return {t["form_key"].removeprefix("zm:"): t["id"] for t in found.json()}


def opens(w: World, code: str, *keys: str) -> dict[str, str]:
    """Every open step of the case, whoever has it, once they are `keys` and no other."""

    def now() -> list[tuple[str, str]]:
        with engine_client("pilot") as op:
            found = op.get("task", params={"processInstanceBusinessKey": code}).json()
        return sorted((t["taskDefinitionKey"], t["id"]) for t in found)

    want = sorted(keys)
    found = eventually(now, lambda ts: [k for k, _ in ts] == want)
    assert [k for k, _ in found] == want  # one of each: no second B1
    return dict(found)


def approve(w: World, code: str) -> None:
    """A1 done and approved."""
    w.ok("asha", steps(w, code, "asha")["a1"], "submit", values=ANSWER)
    (step,) = eventually(
        lambda: [i for k, i in steps(w, code, "lena").items() if k.startswith("a1__")]
    )
    w.ok("lena", step, "submit", outcome="approve", values={})


def repair(w: World, code: str, who: str = "sup", step: str = "a1") -> Any:
    body = {"action": "step", "stage": "statutory", "step": step, "reason": REASON}
    return w.http.post(f"/app/cases/{code}/repair", json=body, headers=w.auth(who))


def running(w: World) -> tuple[str, dict[str, str]]:
    """A case with A1 approved, and the step ids of the three stages started on it."""
    code = w.start()
    opens(w, code, "a1", "a3", "a4")
    approve(w, code)
    return code, opens(w, code, "a3", "a4", "b1", "p1", "r1")


def tell(w: World) -> None:
    async def go() -> None:
        async with Stack() as stack:
            await notify.send(await stack.ctx(w.slug), None)

    asyncio.run(go())


def notices(w: World, code: str) -> set[tuple[str, str]]:
    who = {v: k for k, v in w.ids.items()}
    rows = vault_sql(
        "pilot",
        "select n.user_id::text, n.title from app.notifications n join app.events e"
        " on e.id = n.event_id join app.cases c on c.id = n.case_id"
        " where c.code = %s and n.channel = 'in_app' and e.kind = 'step_reopened'",
        code,
    )
    return {(who[u], title) for u, title in rows}


def test_a_reopened_step_and_the_three_ways_its_followers_go(world: World) -> None:
    code, before = running(world)
    for who, key in (("asha", "b1"), ("bina", "p1"), ("dev", "r1")):
        world.ok(who, before[key], "claim")
    saved = world.http.patch(
        f"/app/tasks/{before['r1']}/draft",
        json={"values": OTHER, "version": 0},
        headers=world.auth("dev"),
    )
    assert saved.status_code in (200, 204), saved.text

    query = {"action": "step", "stage": "statutory", "step": "a1"}
    shown = world.http.get(
        f"/app/cases/{code}/repair/preview", params=query, headers=world.auth("sup")
    )
    assert shown.status_code == 200, shown.text
    assert [c["name"] for c in shown.json()["cancels"]] == ["R1"]
    assert sorted(shown.json()["told"]) == ["B1: Asha", "P1: Bina", "R1: Dev"]
    offered = world.http.get(f"/app/cases/{code}/repair/steps", headers=world.auth("sup"))
    assert [s["step"] for s in offered.json()] == ["a1"]  # the only one done

    assert repair(world, code).status_code == 200
    # criterion 1: a real task again, the others as they were, no second B1
    now = opens(world, code, "a1", "a3", "a4", "b1", "p1")
    assert {k: now[k] for k in ("a3", "a4", "b1", "p1")} == {
        k: before[k] for k in ("a3", "a4", "b1", "p1")
    }
    # criterion 2: P1 can't be submitted, and says why
    why = f"Paused until A1 in Statutory licences is done again: {REASON}"
    refused = world.post("bina", now["p1"], "submit", values=ANSWER)
    assert refused.status_code == 409 and refused.json()["detail"] == why
    paused = world.detail("bina", now["p1"])
    assert (paused["editable"], paused["read_only_reason"]) == (False, why)
    assert world.detail("asha", now["b1"])["editable"] is True
    # criterion 4: each holder is told, B1's with A1 and the reason
    tell(world)
    head = f"A1 in Statutory licences was reopened: {REASON}."
    assert notices(world, code) == {
        ("asha", f"{head} B1 ({code}) goes on: check whether this changes it"),
        ("bina", f"{head} P1 ({code}) is paused until it is done again"),
        (
            "dev",
            f"{head} R1 ({code}) starts again, with its earlier answers, once it is done again",
        ),
    }
    page = world.http.get(f"/app/cases/{code}", headers=world.auth("sup")).json()
    (line,) = [e for e in page["events"] if e["kind"] == "repaired"]
    assert (line["action"], line["label"], line["reason"]) == ("step", "A1", REASON)

    # the reopened step has its earlier answers, and is approved again
    assert world.detail("asha", now["a1"])["prefill"] == ANSWER
    approve(world, code)
    again = opens(world, code, "a3", "a4", "b1", "p1", "r1")
    assert again["b1"] == before["b1"] and again["r1"] != before["r1"]
    # criterion 3: what Dev had saved on R1 is there
    world.ok("dev", again["r1"], "claim")
    assert world.detail("dev", again["r1"])["prefill"] == OTHER
    world.ok("bina", again["p1"], "submit", values=ANSWER)


def test_a_restarted_stage_that_had_finished_a_step_opens_with_what_was_sent(world: World) -> None:
    code, before = running(world)
    world.ok("asha", before["b1"], "submit", values=OTHER)  # finished: it stays so
    assert repair(world, code).status_code == 200
    opens(world, code, "a1", "a3", "a4", "p1")
    approve(world, code)
    opens(world, code, "a3", "a4", "p1", "r1")


def test_who_may_and_when_it_is_refused(world: World) -> None:
    code, _ = running(world)
    assert repair(world, code, "asha").status_code == 403
    refused = repair(world, code, step="a3")
    assert refused.status_code == 409 and refused.json()["detail"] == "That step is open already"
    held = world.http.post(
        f"/app/cases/{code}/hold", json={"reason": "Wait"}, headers=world.auth("sup")
    )
    assert held.status_code == 200, held.text
    refused = repair(world, code)
    assert refused.status_code == 409 and "on hold" in refused.json()["detail"]
    assert world.http.post(
        f"/app/cases/{code}/resume", json={}, headers=world.auth("sup")
    ).is_success
    assert repair(world, code).status_code == 200


def test_the_database_wants_a_step_with_the_step_action_only(world: World) -> None:
    code, _ = running(world)
    insert = (
        "insert into app.case_repairs (case_id, action, stage, step, reason, by_user, by_kind)"
        " select id, %s, 'statutory', %s, 'x', id, 'owner' from app.cases where code = %s"
    )
    for action, step in (("step", None), ("move", "a1")):
        with pytest.raises(Exception, match="case_repairs_step"):
            vault_sql("pilot", insert, action, step, code)
