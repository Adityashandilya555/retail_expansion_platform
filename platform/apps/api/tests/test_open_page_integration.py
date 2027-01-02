"""An open step whose case changes under it, and one whose replies get lost, on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

Design's survey is approved by Legal while Budget, working at the same time, fills the same area.
"""

import asyncio
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest

from zm_api import delegation, sending, tasks
from zm_api.operaton import OperatonClient, OperatonError

from .conftest import eventually
from .test_at_once_integration import PEOPLE, World, env, released, workflow
from .test_publish import VAULTS, vault_sql
from .test_sending_integration import event_saves
from .test_tasks import Stack

pytestmark = pytest.mark.integration
__all__ = ["env"]


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    doc = workflow()
    doc["flows"][0]["reassign"] = {"by": [{"department": "legal", "level": 3}]}
    lanes = doc["flows"][0]["stages"][0]["tasks"][0]["lanes"]
    lanes[0][0]["approval"] = {"chain": [{"approver": {"department": "legal", "level": 3}}]}
    # and Legal decides once more, on a step of its own with buttons
    buttons = [{"id": "approve", "label": "Approve"}, {"id": "redo", "label": "Redo"}]
    check = {"id": "check", "name": "Check", "show": ["area"], "outcomes": buttons}
    lanes[0].append(check | {"performer": {"department": "legal", "level": 3}})
    with released(doc, PEOPLE | {"dia": ("design", 1)}) as w:
        yield w


def send(w: World, who: str, step: Any, key: str | None = None, **body: Any) -> Any:
    return w.http.post(
        f"/app/tasks/{step['task']['id']}/submit",
        json={"values": {}, **body},
        headers={**w.auth(who), "Idempotency-Key": key or str(uuid.uuid4())},
    )


def ids(step: Any) -> dict[str, int | None]:
    """What the page sends back as `watched`."""
    return {k: v and v["id"] for k, v in step["watched"].items()}


def to_approve(w: World, area: int = 1200) -> tuple[str, Any]:
    """A case whose survey waits for Legal, and the approver's page."""
    code = w.start()
    assert w.submit("asha", w.step("asha", code), {}, area=area).status_code == 200
    page = w.step("sup", code)
    assert page["show"]["area"] == area
    return code, page


def decided(code: str) -> int:
    ((n,),) = vault_sql(
        "pilot",
        "select count(*) from app.submissions s join app.cases c on c.id = s.case_id"
        " where c.code = %s and s.outcome = 'approve' and s.status <> 'failed'",
        code,
    )
    return int(n)


def test_an_approval_over_a_value_that_changed_is_asked_again(world: World) -> None:
    code, page = to_approve(world)
    finn = world.step("finn", code)
    assert world.submit("finn", finn, finn["seen"], area=1500).status_code == 200
    late = send(world, "sup", page, outcome="approve", watched=ids(page))
    assert (late.status_code, late.json()["code"]) == (409, "shown_changed"), late.text
    assert late.json()["detail"].startswith("Area changed since")
    assert decided(code) == 0
    now = world.step("sup", code)  # Sync: the same step, with the value and who saved it
    assert (now["task"]["id"], now["show"]["area"]) == (page["task"]["id"], 1500)
    assert now["watched"]["area"]["by_name"] == "Finn"
    done = send(world, "sup", now, outcome="approve", watched=ids(now))
    assert done.status_code == 200, done.text
    assert decided(code) == 1


def test_a_step_with_buttons_is_a_decision_too(world: World) -> None:
    """Most approvals of the retail template are such steps, not approval chains."""
    code, page = to_approve(world)
    assert send(world, "sup", page, outcome="approve", watched=ids(page)).status_code == 200
    page = world.step("sup", code)
    assert (page["task"]["name"], page["show"]) == ("Check", {"area": 1200})
    finn = world.step("finn", code)
    assert world.submit("finn", finn, finn["seen"], area=1500).status_code == 200
    late = send(world, "sup", page, outcome="approve", watched=ids(page))
    assert (late.status_code, late.json()["code"]) == (409, "shown_changed"), late.text
    now = world.step("sup", code)
    assert send(world, "sup", now, outcome="approve", watched=ids(now)).status_code == 200


def test_the_same_value_saved_again_stops_no_approval(world: World) -> None:
    code, page = to_approve(world)
    finn = world.step("finn", code)
    assert world.submit("finn", finn, finn["seen"], area=1200).status_code == 200
    assert ids(world.step("sup", code))["area"] != ids(page)["area"]
    assert send(world, "sup", page, outcome="approve", watched=ids(page)).status_code == 200


@pytest.mark.parametrize("hidden", [True, False])
def test_the_worker_sends_an_approval_back_only_for_what_its_sender_saw(
    world: World, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Issue 747: saved, and the API stopped before it was sent. An event then changed the area."""
    with monkeypatch.context() as mp:
        if hidden:
            mp.setattr(tasks, "hidden_fields", lambda *_: {"area"})
        code = world.start()
        assert world.submit("asha", world.step("asha", code), {}, area=1200).status_code == 200
        page = world.step("sup", code)
        assert ("area" in page["show"]) is not hidden
        mp.setattr(sending, "put", lambda *_: None)
        mp.setattr(sending, "ANSWER_IN", 0.2)
        answer = send(world, "sup", page, outcome="approve", watched=ids(page))
        assert answer.status_code == 202, answer.text
        event_saves(code, 1500)

        async def worker() -> Any:
            async with Stack() as stack:
                return await tasks.reconcile(await stack.ctx(world.slug), older_than=0)

        asyncio.run(worker())
    assert decided(code) == (1 if hidden else 0)


def test_a_page_from_before_this_still_approves(world: World) -> None:
    code, page = to_approve(world)
    finn = world.step("finn", code)
    assert world.submit("finn", finn, finn["seen"], area=1500).status_code == 200
    assert send(world, "sup", page, outcome="approve").status_code == 200


def test_a_value_being_saved_at_the_moment_of_the_approval_is_waited_for(world: World) -> None:
    """The other's save holds the case, not committed yet: the approval may not miss it."""
    code, page = to_approve(world)
    dsn = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    with psycopg.connect(dsn) as other, ThreadPoolExecutor(1) as pool:
        ((case, version),) = other.execute(
            "select id, release_version from app.cases where code = %s for no key update", (code,)
        ).fetchall()
        other.execute(
            "insert into app.case_values (case_id, field, value, release_version)"
            " values (%s, 'area', '1500', %s)",
            (case, version),
        )
        sent = pool.submit(send, world, "sup", page, outcome="approve", watched=ids(page))
        time.sleep(1)
        assert not sent.done()
        other.commit()
        assert (sent.result().status_code, sent.result().json()["code"]) == (409, "shown_changed")


def test_a_submit_repeated_with_its_key_is_done_once(world: World) -> None:
    code, page = to_approve(world)
    key = str(uuid.uuid4())
    body = {"outcome": "approve", "watched": ids(page)}
    assert send(world, "sup", page, key, **body).status_code == 200
    again = send(world, "sup", page, key, **body)
    assert (again.status_code, again.json()["status"]) == (200, "committed")
    assert send(world, "sup", page, **body).status_code == 404  # a new key: today's "Not found"
    assert decided(code) == 1


def test_a_repeat_sent_while_the_first_is_on_its_way(world: World) -> None:
    code, page = to_approve(world)
    key = str(uuid.uuid4())
    body = {"outcome": "approve", "watched": ids(page)}
    with ThreadPoolExecutor(3) as pool:
        sent = [pool.submit(send, world, "sup", page, key, **body) for _ in range(3)]
    assert {s.result().status_code for s in sent} <= {200, 202}, [s.result().text for s in sent]
    assert decided(code) == 1


def test_a_repeat_after_the_engine_gave_no_answer_says_it_is_saved(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, page = to_approve(world)
    key = str(uuid.uuid4())

    async def silent(*_: Any, **__: Any) -> None:
        raise OperatonError("complete", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "complete", silent)
        assert send(world, "sup", page, key, outcome="approve").status_code == 202
        again = send(world, "sup", page, key, outcome="approve")
    assert (again.status_code, again.json()["status"]) == (202, "pending"), again.text
    assert again.json()["message"] == tasks.SENDING
    assert decided(code) == 1


def test_a_repeat_hears_what_the_engine_says_to_the_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not "Saved" while the first is still asking: this one the engine refuses, for a reason the
    person can't mend (issue 756), and that is what a lost reply would have said."""
    code, page = to_approve(world)
    key = str(uuid.uuid4())

    async def refuses(*_: Any, **__: Any) -> None:
        await asyncio.sleep(1.5)
        raise OperatonError("complete", 500, "ProcessEngineException")

    with monkeypatch.context() as mp, ThreadPoolExecutor(1) as pool:
        mp.setattr(OperatonClient, "complete", refuses)
        first = pool.submit(send, world, "sup", page, key, outcome="approve")
        eventually(lambda: decided(code) == 1)
        again = send(world, "sup", page, key, outcome="approve")
        for answer in (first.result(), again, send(world, "sup", page, key, outcome="approve")):
            assert answer.status_code in (502, 409), answer.text
            assert answer.json()["detail"] == tasks.CANT_GO_ON


def test_a_save_repeated_after_a_lost_reply(world: World) -> None:
    code = world.start()
    step = world.step("asha", code)
    path = f"/app/tasks/{step['task']['id']}"
    auth = world.auth("asha")
    assert world.http.post(f"{path}/claim", headers=auth).status_code == 200
    first = {"values": {"area": 900, "remark": None}, "version": 0, "seen": {}}
    one, two = (world.http.patch(f"{path}/draft", json=first, headers=auth) for _ in range(2))
    assert (one.status_code, two.status_code) == (200, 200), two.text
    assert one.json() == two.json() and one.json()["version"] == 1
    other = {**first, "values": {"area": 950}}
    refused = world.http.patch(f"{path}/draft", json=other, headers=auth)
    assert (refused.status_code, refused.json()["code"]) == (409, "draft_changed")
    more = {"values": {"remark": "ok"}, "version": 1, "seen": {}}
    assert world.http.patch(f"{path}/draft", json=more, headers=auth).json()["version"] == 2
    assert world.http.patch(f"{path}/draft", json=first, headers=auth).status_code == 409


def test_a_colleagues_answer_repeated_after_a_lost_reply(world: World) -> None:
    code = world.start()
    step = world.step("asha", code)
    path = f"/app/tasks/{step['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("asha")).status_code == 200
    asked = world.http.post(
        f"{path}/delegate", json={"to": world.ids["dia"]}, headers=world.auth("asha")
    )
    assert asked.status_code == 200, asked.text
    key = str(uuid.uuid4())
    first = send(world, "dia", step, key, values={"area": 640})
    assert (first.status_code, first.json()["status"]) == (200, "resolved"), first.text
    again = send(world, "dia", step, key, values={"area": 640})
    assert (again.status_code, again.json()["status"]) == (200, "resolved"), again.text
    assert send(world, "dia", step, values={"area": 640}).status_code != 200


def test_a_colleagues_answer_repeated_once_they_were_asked_again(world: World) -> None:
    """The late repeat is the first answer's: it may not answer the second question."""
    code = world.start()
    step = world.step("asha", code)
    path = f"/app/tasks/{step['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("asha")).status_code == 200
    ask = {"url": f"{path}/delegate", "json": {"to": world.ids["dia"]}}
    assert world.http.post(**ask, headers=world.auth("asha")).status_code == 200
    key = str(uuid.uuid4())
    assert send(world, "dia", step, key, values={"area": 640}).status_code == 200
    assert world.http.post(**ask, headers=world.auth("asha")).status_code == 200
    again = send(world, "dia", step, key, values={"area": 640})
    assert (again.status_code, again.json()["status"]) == (200, "resolved"), again.text
    assert world.get("dia", path)["delegation"]["resolved_at"] is None  # still asked


def asked_dia(world: World) -> tuple[Any, str]:
    step = world.step("asha", world.start())
    path = f"/app/tasks/{step['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("asha")).status_code == 200
    ask = world.http.post(
        f"{path}/delegate", json={"to": world.ids["dia"]}, headers=world.auth("asha")
    )
    assert ask.status_code == 200, ask.text
    return step, path


def test_a_colleagues_answer_the_engine_took_without_saying_so(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    step, path = asked_dia(world)
    key, real = str(uuid.uuid4()), OperatonClient.resolve

    async def silent(self: OperatonClient, task_id: str) -> None:
        await real(self, task_id)
        raise OperatonError("resolve", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "resolve", silent)
        assert send(world, "dia", step, key, values={"area": 640}).status_code == 502
    again = send(world, "dia", step, key, values={"area": 640})
    assert (again.status_code, again.json()["status"]) == (200, "resolved"), again.text
    back = world.get("asha", path)
    assert back["delegation"]["resolved_at"] is not None
    assert back["delegation"]["values"] == {"area": 640}
    told = "select count(*) from app.events where kind = 'help_answered' and task_id = %s"
    assert vault_sql("pilot", told, step["task"]["id"]) == [(1,)]


def test_a_colleagues_answer_repeated_while_the_first_is_on_its_way(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first lands just after the repeat looked for it, and the step is Asha's by then."""
    step, path = asked_dia(world)
    key, real = str(uuid.uuid4()), tasks.open_task
    first: list[Any] = []

    async def late(ctx: Any, user_id: uuid.UUID, task_id: str) -> Any:
        if not first:
            first.append(None)
            said = {"area": 640}
            first[0] = await delegation.submit_as_delegate(ctx, user_id, task_id, said, key=key)
        return await real(ctx, user_id, task_id)

    with monkeypatch.context() as mp:
        mp.setattr(tasks, "open_task", late)
        again = send(world, "dia", step, key, values={"area": 640})
    assert first[0] is not None
    assert (again.status_code, again.json()["status"]) == (200, "resolved"), again.text
    assert world.get("asha", path)["delegation"]["values"] == {"area": 640}
    assert send(world, "dia", step, values={"area": 640}).status_code != 200  # another answer


def test_a_colleagues_answer_to_a_step_a_deadline_took(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine's timer takes the step from its holder, and tells nobody until the worker sees
    it: that isn't the engine having given the answer back."""
    step, _ = asked_dia(world)
    key = str(uuid.uuid4())

    async def down(*_: Any) -> None:
        raise OperatonError("resolve", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "resolve", down)
        assert send(world, "dia", step, key, values={"area": 640}).status_code == 502
    task = step["task"]["id"]
    vault_sql("pilot", "update operaton.act_ru_task set assignee_ = null where id_ = %s", task)
    again = send(world, "dia", step, key, values={"area": 640})
    assert again.json().get("status") != "resolved", again.text
    open_still = "select resolved_at from app.task_delegations where operaton_task_id = %s"
    assert vault_sql("pilot", open_still, task) == [(None,)]  # for the worker to close, and tell


def test_a_colleagues_answer_to_a_question_taken_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It never went back to whoever asked: a repeat may not say it did."""
    step, path = asked_dia(world)
    key = str(uuid.uuid4())

    async def down(*_: Any) -> None:
        raise OperatonError("resolve", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "resolve", down)
        assert send(world, "dia", step, key, values={"area": 640}).status_code == 502
    moved = world.http.post(f"{path}/unclaim", headers=world.auth("sup"))
    assert moved.status_code == 200, moved.text
    again = send(world, "dia", step, key, values={"area": 640})
    assert again.json().get("status") != "resolved", again.text


def test_a_save_that_lands_after_the_step_changed_hands(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text typed while Asha held it stays with the step; Dia is told, and loses nothing."""
    code = world.start()
    step = world.step("asha", code)
    path = f"/app/tasks/{step['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("asha")).status_code == 200
    real, slow = tasks.open_task, [True]

    async def open_task(*args: Any) -> Any:
        view = await real(*args)
        if slow and slow.pop():
            await asyncio.sleep(1.5)  # Asha's save has read that she holds it
        return view

    monkeypatch.setattr(tasks, "open_task", open_task)
    late = {"values": {"remark": "Asha's"}, "version": 0, "seen": {}}
    with ThreadPoolExecutor(1) as pool:
        save = pool.submit(world.http.patch, f"{path}/draft", json=late, headers=world.auth("asha"))
        eventually(lambda: not slow)
        assert world.http.post(f"{path}/unclaim", headers=world.auth("asha")).status_code == 200
        assert world.http.post(f"{path}/claim", headers=world.auth("dia")).status_code == 200
        opened = world.get("dia", path)
        assert opened["draft"] is None
        assert save.result().status_code == 200
    mine = {"values": {"area": 5}, "version": 0, "seen": {}}
    told = world.http.patch(f"{path}/draft", json=mine, headers=world.auth("dia"))
    assert (told.status_code, told.json()["code"]) == (409, "draft_changed")
    now = world.get("dia", path)  # Sync
    assert (now["draft"]["version"], now["prefill"]) == (1, {"remark": "Asha's"})
    kept = world.http.patch(f"{path}/draft", json={**mine, "version": 1}, headers=world.auth("dia"))
    assert (kept.status_code, kept.json()["version"]) == (200, 2)
    assert world.get("dia", path)["prefill"] == {"remark": "Asha's", "area": 5}


def test_a_colleagues_older_page_does_not_go_over_their_newer_answer(world: World) -> None:
    """Saved on a laptop, then changed on a phone: the laptop's page says 640 still."""
    step, path = asked_dia(world)
    auth = world.auth("dia")
    for version, area in enumerate((640, 700)):
        saved = {"values": {"area": area}, "version": version, "seen": {}}
        assert world.http.patch(f"{path}/draft", json=saved, headers=auth).status_code == 200
    old = send(world, "dia", step, values={"area": 640}, draft_version=1)
    assert (old.status_code, old.json().get("code")) == (409, "draft_changed"), old.text
    assert world.get("dia", path)["prefill"]["area"] == 700
    assert send(world, "dia", step, values={"area": 700}, draft_version=2).status_code == 200
    assert world.get("asha", path)["delegation"]["values"] == {"area": 700}


def test_a_covers_refused_submit_leaves_the_step_to_go_back(world: World) -> None:
    """Their time over, the step returns to who was away, also after a submit that was refused."""
    step = world.step("asha", world.start())
    path, me = f"/app/tasks/{step['task']['id']}", world.ids["asha"]
    assert world.http.post(f"{path}/claim", headers=world.auth("asha")).status_code == 200

    async def sweep() -> None:
        async with Stack() as stack:
            await delegation.sweep_away(await stack.ctx(world.slug))

    away = (
        "insert into app.away (user_id, starts_on, ends_on, cover, by_user)"
        " values (%s, current_date - 1, current_date + 1, %s, %s)"
    )
    vault_sql("pilot", away, me, world.ids["dia"], me)
    try:
        asyncio.run(sweep())
        saved = {"values": {"area": 600}, "version": 0, "seen": {}}
        auth = world.auth("dia")
        assert world.http.patch(f"{path}/draft", json=saved, headers=auth).status_code == 200
        refused = send(world, "dia", step, values={"area": 640}, draft_version=7)
        assert (refused.status_code, refused.json()["code"]) == (409, "draft_changed")
    finally:
        vault_sql("pilot", "delete from app.away where user_id = %s", me)
    asyncio.run(sweep())
    assert world.get("asha", path)["task"]["assignee"] == me


def test_a_colleagues_answer_the_engine_refused_goes_again_as_it_was(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved with the first try, which the repeat isn't older than."""
    step, path = asked_dia(world)
    auth, key = world.auth("dia"), str(uuid.uuid4())
    saved = {"values": {"area": 600}, "version": 0, "seen": {}}
    assert world.http.patch(f"{path}/draft", json=saved, headers=auth).status_code == 200

    async def down(*_: Any) -> None:
        raise OperatonError("resolve", 503, None)

    said: dict[str, Any] = {"values": {"area": 640}, "draft_version": 1}
    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "resolve", down)
        assert send(world, "dia", step, key, **said).status_code >= 500
    again = send(world, "dia", step, key, **said)
    assert (again.status_code, again.json().get("status")) == (200, "resolved"), again.text
    assert world.get("asha", path)["delegation"]["values"] == {"area": 640}
