"""Submits are saved first and sent in their turn (issue 747), on the local stack:
`pytest -m integration` after scripts/dev-up.sh. What the page does with it: case_tasks'
Block.test.tsx.
"""

import asyncio
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from zm_api import case_controls, delegation, handovers, reassign, rework, sending, tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_worker.reconcile import reconcile_all

from .test_at_once_integration import PEOPLE, World, corrected, released, workflow
from .test_publish import engine_client, vault_sql
from .test_tasks import env_vars

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sending, "ANSWER_IN", 1.0)
    monkeypatch.setattr(sending, "AGAIN", 0.2)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with released(workflow(), PEOPLE) as w:
        yield w


@asynccontextmanager
async def api(world: World) -> AsyncIterator[tuple[httpx.AsyncClient, ClientContext]]:
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="https://testserver", timeout=60
        ) as http,
    ):
        yield http, await app.state.resolver.resolve(world.slug)


def submit(http: httpx.AsyncClient, world: World, step: Any, key: str = "", **values: Any) -> Any:
    return http.post(
        f"/app/tasks/{step['task']['id']}/submit",
        json={"values": values or {"area": 1200}, "seen": step["seen"]},
        headers={**world.auth("asha"), "Idempotency-Key": key or str(uuid.uuid4())},
    )


def sent(steps: list[Any]) -> dict[str, tuple[str, str | None]]:
    """Each step's submission: its status and its error."""
    rows = vault_sql(
        "pilot",
        "select operaton_task_id, status, last_error from app.submissions"
        " where operaton_task_id = any(%s)",
        [s["task"]["id"] for s in steps],
    )
    assert len({r[0] for r in rows}) == len(rows), rows  # never saved twice
    return {task: (status, error) for task, status, error in rows}


async def drained(ctx: ClientContext) -> None:
    line = sending._line(ctx)
    async with asyncio.timeout(60):
        while line.saved or any(not s.done() for s in line.senders):  # noqa: ASYNC110
            await asyncio.sleep(0.05)


def counted(monkeypatch: pytest.MonkeyPatch, before: Callable[[], Awaitable[Any]]) -> Counter[str]:
    """The completions the engine is sent of each step, each after `before`."""
    complete, done = OperatonClient.complete, Counter[str]()

    async def noted(op: OperatonClient, task_id: str, values: dict[str, Any]) -> None:
        done[task_id] += 1
        await before()
        await complete(op, task_id, values)

    monkeypatch.setattr(OperatonClient, "complete", noted)
    return done


@pytest.mark.parametrize("engine", ["healthy", "slow", "frozen"])
def test_forty_people_submit_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    steps = [world.step("asha", world.start()) for _ in range(40)]

    async def run() -> tuple[list[Any], list[float], list[float]]:
        thawed = asyncio.Event()
        if engine != "frozen":
            thawed.set()

        async def takes() -> None:
            await asyncio.wait_for(thawed.wait(), 30)
            await asyncio.sleep(0.3 if engine == "slow" else 0)

        done = counted(monkeypatch, takes)
        async with api(world) as (http, ctx):
            took: list[float] = []

            async def one(step: Any) -> Any:
                began = time.perf_counter()
                answer = await submit(http, world, step)
                took.append(time.perf_counter() - began)
                return answer

            submits = [asyncio.create_task(one(s)) for s in steps]
            others = []
            for _ in range(5):  # someone else opens the app meanwhile
                await asyncio.sleep(0.2)
                began = time.perf_counter()
                assert (await http.get("/app/me", headers=world.auth("sup"))).status_code == 200
                others.append(time.perf_counter() - began)
            answers = await asyncio.gather(*submits)
            thawed.set()
            await drained(ctx)
            assert done == Counter(s["task"]["id"] for s in steps)  # each completed once
            return answers, took, others

    answers, took, others = asyncio.run(run())
    codes = Counter(a.status_code for a in answers)
    assert codes.keys() <= {200, 202}, [a.text for a in answers]
    if engine == "frozen":
        assert codes == {202: 40}
        assert {a.json()["message"] for a in answers} == {tasks.SENDING}
    assert max(took) < 6, took
    assert max(others) < 1, others
    assert {s for s, _ in sent(steps).values()} == {"committed"} and len(sent(steps)) == 40


def test_a_silent_engine_is_asked_again_and_gets_each_submit_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing was told to it yet, so the same submission goes on once it answers."""
    steps = [world.step("asha", world.start()) for _ in range(4)]
    links, silent = OperatonClient.identity_links, [True]
    done = counted(monkeypatch, lambda: asyncio.sleep(0))

    async def asked(op: OperatonClient, task_id: str) -> Any:
        if silent[0] and sent(steps).get(task_id):  # not while the step is being opened
            raise OperatonError("identity links", None, None)
        return await links(op, task_id)

    monkeypatch.setattr(OperatonClient, "identity_links", asked)

    async def run() -> list[Any]:
        async with api(world) as (http, ctx):
            answers = await asyncio.gather(*(submit(http, world, s) for s in steps))
            assert set(sent(steps).values()) == {("pending", None)}
            silent[0] = False
            await drained(ctx)
            return answers

    assert [a.status_code for a in asyncio.run(run())] == [202] * 4
    assert {s for s, _ in sent(steps).values()} == {"committed"}
    assert done == Counter(s["task"]["id"] for s in steps)


def test_what_a_stopped_api_had_saved_is_sent_by_the_worker(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = [world.step("asha", world.start()) for _ in range(30)]

    async def run() -> list[Any]:
        async with api(world) as (http, _):
            return await asyncio.gather(*(submit(http, world, s) for s in steps))

    with monkeypatch.context() as m:
        begun = counted(m, lambda: asyncio.sleep(60))
        answers = asyncio.run(run())  # the loop ends with three under way
    assert [a.status_code for a in answers] == [202] * 30
    assert Counter(sent(steps).values()) == {("pending", None): 27, ("pending", tasks.BEGUN): 3}
    assert len(begun) == reassign.AT_ONCE

    asked: list[str] = []

    async def silent(_: OperatonClient, task_id: str) -> Any:
        asked.append(task_id)
        raise OperatonError("get task", None, None)

    async def one_pass() -> None:
        async with api(world) as (_, ctx):
            await tasks.reconcile(ctx, older_than=0)

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "get_task", silent)
        asyncio.run(one_pass())
    assert len(asked) == 2  # the other clients don't wait for thirty of these

    done = counted(monkeypatch, lambda: asyncio.sleep(0))
    asyncio.run(reconcile_all(older_than=0))
    assert {s for s, _ in sent(steps).values()} == {"committed"}
    assert done == Counter(s["task"]["id"] for s in steps)


class Waiting:
    """Asha's submit is saved and answered with a 202; it is sent after what `run` does."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world, self.code = world, world.start()
        self.step, self.monkeypatch = world.step("asha", self.code), monkeypatch
        self.id, self.key = self.step["task"]["id"], str(uuid.uuid4())

    def run(self, meanwhile: Callable[[httpx.AsyncClient, ClientContext], Awaitable[Any]]) -> Any:
        real = tasks._sent

        async def go() -> Any:
            turn = self.turn = asyncio.Event()

            async def held(*args: Any) -> Any:
                await asyncio.wait_for(turn.wait(), 30)
                return await real(*args)

            with self.monkeypatch.context() as m:
                m.setattr(tasks, "_sent", held)
                async with api(self.world) as (http, ctx):
                    saved = await submit(http, self.world, self.step, self.key)
                    assert (saved.status_code, saved.json()["status"]) == (202, "pending")
                    got = await meanwhile(http, ctx)
                    turn.set()
                    await drained(ctx)
                    return got

        return asyncio.run(go())

    def told(self) -> list[str]:
        """Why, in the notices its sender got."""
        rows = vault_sql(
            "pilot",
            "select payload ->> 'user', payload ->> 'reason' from app.events where task_id = %s"
            " and kind = 'submission_failed'",
            self.id,
        )
        assert {u for u, _ in rows} <= {self.world.ids["asha"]}
        return [why for _, why in rows]


def test_edit_takes_a_waiting_submit_back(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Waiting(world, monkeypatch)

    async def edit(http: httpx.AsyncClient, _: ClientContext) -> tuple[Any, ...]:
        mine = world.auth("asha")
        opened = (await http.get(f"/app/tasks/{w.id}", headers=mine)).json()
        (listed,) = (await http.get(f"/app/tasks?case={w.code}", headers=mine)).json()
        rows = {
            who: (await http.get(f"/app/cases/{w.code}", headers=world.auth(who))).json()["tasks"]
            for who in ("asha", "sup")
        }
        shown = {who: [t["sending"] for t in r if t["id"] == w.id] for who, r in rows.items()}
        assert shown["asha"] == ["waiting"] and "waiting" not in shown["sup"]
        other = await http.post(f"/app/tasks/{w.id}/take-back", headers=world.auth("finn"))
        taken = await http.post(f"/app/tasks/{w.id}/take-back", headers=mine)
        again = await http.post(f"/app/tasks/{w.id}/take-back", headers=mine)
        return opened, listed, other, taken, again

    opened, listed, other, taken, again = w.run(edit)
    assert opened["task"]["sending"] == listed["sending"] == "waiting"
    assert (opened["editable"], opened["read_only_reason"]) == (False, tasks.SENDING)
    assert [r.status_code for r in (other, taken, again)] == [409, 204, 409]
    step = world.step("asha", w.code)
    assert step["editable"] and step["task"]["sending"] is None
    assert step["prefill"] == {"area": 1200}
    assert w.told() == []  # they did it themselves
    assert world.submit("asha", step, step["seen"], area=1300).status_code == 200


def test_edit_is_too_late_once_the_engine_hears_of_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = world.step("asha", world.start())

    async def run() -> tuple[Any, Any]:
        told, go = asyncio.Event(), asyncio.Event()

        async def slowly() -> None:
            told.set()
            await asyncio.wait_for(go.wait(), 30)

        counted(monkeypatch, slowly)
        async with api(world) as (http, ctx):
            monkeypatch.setattr(reassign, "LOCK_WAIT", 0.3)
            submitted = asyncio.create_task(submit(http, world, step))
            await asyncio.wait_for(told.wait(), 20)
            path = f"/app/tasks/{step['task']['id']}"
            opened = await http.get(path, headers=world.auth("asha"))
            late = await http.post(f"{path}/take-back", headers=world.auth("asha"))
            go.set()
            await submitted
            await drained(ctx)
            return opened.json(), late

    opened, late = asyncio.run(run())
    assert opened["task"]["sending"] == "begun" and late.status_code == 409
    assert [s for s, _ in sent([step]).values()] == ["committed"]


def test_a_case_put_on_hold_meanwhile_gives_the_answers_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Waiting(world, monkeypatch)

    async def hold(_: httpx.AsyncClient, ctx: ClientContext) -> None:
        view = await tasks.open_task(ctx, uuid.UUID(world.ids["asha"]), w.id)
        await case_controls.hold_case(ctx, view.case, None, None)

    w.run(hold)
    assert sent([w.step])[w.id] == ("failed", tasks.SUSPENDED)
    (why,) = w.told()
    assert "on hold" in why
    assert world.get("asha", f"/app/tasks/{w.id}")["prefill"] == {"area": 1200}


def test_a_step_handed_on_meanwhile_is_not_submitted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Waiting(world, monkeypatch)

    async def hand_on(*_: Any) -> None:  # by one of the engine's own timers, which ask nobody
        with engine_client("pilot") as op:
            op.post(f"task/{w.id}/assignee", json={"userId": world.ids["finn"]}).raise_for_status()

    w.run(hand_on)
    assert sent([w.step])[w.id][0] == "failed"
    assert w.told() == ["Someone else has taken this task"]


def test_a_case_withdrawn_meanwhile_says_the_step_is_closed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Waiting(world, monkeypatch)

    async def ends(*_: Any) -> None:
        with engine_client("pilot") as op:
            ((running,),) = vault_sql(
                "pilot", "select process_instance_id from app.cases where code = %s", w.code
            )
            op.delete(f"process-instance/{running}").raise_for_status()

    w.run(ends)
    assert sent([w.step])[w.id] == ("failed", tasks.GONE)
    assert w.told() == ["The step was closed before your answers were sent"]
    # for the step a repair starts in its place, until the worker ends it (`step_drafts.unsent`)
    assert vault_sql(
        "pilot", "select values from app.step_drafts where operaton_task_id = %s", w.id
    ) == [({"area": 1200},)]


def test_a_submit_the_engine_refuses_later_comes_back_with_a_notice(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Waiting(world, monkeypatch)

    async def refuses(*_: Any) -> None:
        e = OperatonError("complete", 500, "ProcessEngineException")
        e.upstream_message = "Unknown property rent"
        raise e

    async def nothing(*_: Any) -> None: ...

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", refuses)
        w.run(nothing)
    status, why = sent([w.step])[w.id]
    assert status == "failed" and why == f"{tasks.REFUSED}Unknown property rent"  # the owner's
    assert w.told() == [tasks.CANT_GO_ON]
    step = world.step("asha", w.code)
    assert step["editable"] and step["prefill"] == {"area": 1200}
    assert world.submit("asha", step, step["seen"], area=1200).status_code == 200


def test_nothing_else_of_the_case_changes_while_a_submit_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approval decided on the old value must not go out on a corrected one; the other step's
    page sends again by itself (`case_busy`)."""
    w = Waiting(world, monkeypatch)
    finn = world.step("finn", w.code)

    async def others(http: httpx.AsyncClient, ctx: ClientContext) -> Any:
        with pytest.raises(Conflict, match="Try again in a moment"):
            await corrected(ctx, w.code, 1300)
        return await http.post(
            f"/app/tasks/{finn['task']['id']}/submit",
            json={"values": {"cost_budget": 5}, "seen": finn["seen"]},
            headers={**world.auth("finn"), "Idempotency-Key": str(uuid.uuid4())},
        )

    refused = w.run(others)
    assert (refused.status_code, refused.json()["code"]) == (409, reassign.BUSY), refused.text
    assert world.submit("finn", finn, finn["seen"], cost_budget=5).status_code == 200


def test_nobody_takes_a_step_whose_submit_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = Waiting(world, monkeypatch)

    async def take(_: httpx.AsyncClient, ctx: ClientContext) -> None:
        with pytest.raises(Conflict, match="already submitted"):
            await delegation.claim(ctx, uuid.UUID(world.ids["asha"]), w.id)

    w.run(take)
    assert sent([w.step])[w.id] == ("committed", tasks.BEGUN) and w.told() == []


def event_saves(code: str, area: int) -> None:
    """As an event or a connector does, which don't wait for a saved submit."""
    vault_sql(
        "pilot",
        "insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'area', %s::jsonb, release_version from app.cases where code = %s"
        " returning id",
        str(area),
        code,
    )


@pytest.mark.parametrize("area", [1500, 1200])
@pytest.mark.parametrize("by", ["api", "worker", "worker, as the API stopped while sending"])
def test_what_an_event_saved_meanwhile_is_not_overwritten(
    world: World, monkeypatch: pytest.MonkeyPatch, by: str, area: int
) -> None:
    w = Waiting(world, monkeypatch)

    async def event(_: httpx.AsyncClient, ctx: ClientContext) -> None:
        event_saves(w.code, area)
        if "stopped" in by:
            vault_sql(
                "pilot",
                "update app.submissions set last_error = %s where operaton_task_id = %s",
                tasks.BEGUN,
                w.id,
            )
        if by != "api":  # as after a stop: the API finds it settled
            assert sum((await tasks.reconcile(ctx, older_than=0)).values()) == 1

    w.run(event)
    if area == 1200:  # what they sent too
        assert sent([w.step])[w.id][0] == "committed" and w.told() == []
        return
    assert sent([w.step])[w.id][0] == "failed"
    assert w.told() == [tasks.OVERTAKEN]
    step = world.step("asha", w.code)
    assert step["editable"] and step["prefill"] == {"area": 1200}
    asked = world.submit("asha", step, step["seen"], area=1200)  # the page shows them both values
    assert (asked.status_code, asked.json()["code"]) == (409, tasks.CHANGED_CODE), asked.text
    seen = {**step["seen"], "area": asked.json()["changed"][0]["seen"]}
    assert world.submit("asha", step, seen, area=1200).status_code == 200


@pytest.mark.parametrize("by", ["api", "worker"])
def test_a_step_paused_by_a_repair_meanwhile_is_not_sent(
    world: World, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    w, done = Waiting(world, monkeypatch), counted(monkeypatch, lambda: asyncio.sleep(0))

    async def repair(_: httpx.AsyncClient, ctx: ClientContext) -> None:
        async def paused(*_: Any) -> str:
            return "Legal was reopened"

        monkeypatch.setattr(rework, "paused", paused)
        if by == "worker":
            await tasks.reconcile(ctx, older_than=0)

    w.run(repair)
    assert sent([w.step])[w.id][0] == "failed" and not done
    assert w.told() == ["Legal was reopened"]


def test_a_hand_over_after_the_api_stopped_tells_the_sender(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing in memory knows that they were told "Saved"."""
    step = world.step("asha", world.start())
    task, asha = step["task"]["id"], uuid.UUID(world.ids["asha"])

    async def run() -> None:
        async def never(*_: Any) -> None:
            await asyncio.sleep(60)

        monkeypatch.setattr(tasks, "_sent", never)
        async with api(world) as (http, ctx):
            assert (await submit(http, world, step)).status_code == 202
            # however lately it was saved: it may have waited in line before that
            vault_sql(
                "pilot",
                "update app.submissions set created_at = now() where operaton_task_id = %s",
                task,
            )
            async with ctx.db.begin() as conn:
                await handovers.cancel(conn, [task])

    asyncio.run(run())
    assert vault_sql(
        "pilot",
        "select payload ->> 'user', payload ->> 'reason' from app.events where task_id = %s"
        " and kind = 'submission_failed'",
        task,
    ) == [(str(asha), tasks.HANDED_ON)]


@pytest.mark.parametrize("process", ["the same", "another"])
def test_the_same_submit_sent_again_hears_what_became_of_it(
    world: World, monkeypatch: pytest.MonkeyPatch, process: str
) -> None:
    """Its first answer was lost on the way; the second comes once the engine is done."""
    w = Waiting(world, monkeypatch)

    async def again(http: httpx.AsyncClient, _: ClientContext) -> Any:
        monkeypatch.setattr(sending, "ANSWER_IN", 10.0)

        async def soon(client: httpx.AsyncClient) -> Any:
            second = asyncio.create_task(submit(client, world, w.step, w.key))
            await asyncio.sleep(0.5)
            w.turn.set()
            return await second

        if process == "the same":
            return await soon(http)
        async with api(world) as (other, _):
            return await soon(other)

    answer = w.run(again)
    assert (answer.status_code, answer.json()["status"]) == (200, "committed")


def test_a_page_waits_by_itself_only_for_what_is_over_soon(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not for an answer the engine left open: the worker asks for it after two minutes."""
    w = Waiting(world, monkeypatch)
    finn = world.step("finn", w.code)

    async def unclear(http: httpx.AsyncClient, _: ClientContext) -> Any:
        vault_sql(
            "pilot",
            "update app.submissions set last_error = 'no answer' where operaton_task_id = %s"
            " returning id",
            w.id,
        )
        return await http.post(
            f"/app/tasks/{finn['task']['id']}/submit",
            json={"values": {"cost_budget": 5}, "seen": finn["seen"]},
            headers={**world.auth("finn"), "Idempotency-Key": str(uuid.uuid4())},
        )

    refused = w.run(unclear)
    assert (refused.status_code, refused.json()["code"]) == (409, None), refused.text


def test_a_double_press_is_one_submission(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    step, key = world.step("asha", world.start()), str(uuid.uuid4())
    done = counted(monkeypatch, lambda: asyncio.sleep(0.2))

    async def run() -> list[Any]:
        async with api(world) as (http, ctx):
            both = await asyncio.gather(*(submit(http, world, step, key) for _ in range(2)))
            await drained(ctx)
            return both

    one, two = asyncio.run(run())
    assert one.status_code == two.status_code == 200, (one.text, two.text)
    assert one.json() == two.json() and done[step["task"]["id"]] == 1


def test_too_many_waiting_is_busy_and_saves_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sending, "MOST", 1)
    w, next_ = Waiting(world, monkeypatch), world.step("asha", world.start())

    async def another(http: httpx.AsyncClient, _: ClientContext) -> Any:
        return await submit(http, world, next_)

    refused = w.run(another)
    assert (refused.status_code, refused.json()["code"]) == (503, "busy")
    assert sent([next_]) == {}


def test_many_at_once_dont_pass_the_limit(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sending, "MOST", 2)
    steps = [world.step("asha", world.start()) for _ in range(6)]

    async def never(*_: Any) -> None:
        await asyncio.sleep(60)

    async def run() -> list[Any]:
        monkeypatch.setattr(tasks, "_sent", never)
        async with api(world) as (http, _):
            return await asyncio.gather(*(submit(http, world, s) for s in steps))

    assert Counter(a.status_code for a in asyncio.run(run())) == {202: 2, 503: 4}
    assert len(sent(steps)) == 2
