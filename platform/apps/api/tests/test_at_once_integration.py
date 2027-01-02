"""A value someone else saved while a step was open (issue 477), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

Design and Budget work at once and both fill the site's area; a remark is the last one's.
The unit side: test_tasks_unit.py.
"""

import argparse
import asyncio
import json
import time
import uuid
from collections.abc import Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import corrections, delegation, reassign, tasks, users
from zm_api.context import VAULT_POOL, ClientContext
from zm_api.errors import ApiError, Conflict, ServiceUnavailable
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_worker.reconcile import reconcile_all

from .conftest import bearer, eventually, token
from .test_people import workflow as people_workflow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "at-once.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE = {"asha": ("design", 1), "finn": ("budget", 1), "sup": ("legal", 3)}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = people_workflow()
    doc["fields"] |= {
        "area": {"type": "number", "label": "Area", "unit": "sq_ft"},
        "remark": {"type": "text", "label": "Remark", "on_conflict": "last_wins"},
    }
    for dept in ("design", "budget"):
        cost = {"type": "number", "label": f"Cost of {dept}", "on_conflict": "last_wins"}
        doc["fields"][f"cost_{dept}"] = cost
        rows = [[{"field": f}] for f in ("area", "remark", f"cost_{dept}", "total")]
        doc["forms"][f"survey_{dept}"] = {
            "sections": [{"key": "survey", "title": "Survey", "rows": rows}]
        }
    # issue 480: a first guess of both at the start, then each fills one, and a big sum is explained
    start = doc["forms"][doc["flows"][0]["start"]["form"]]
    start["sections"][0]["rows"] += [[{"field": "cost_design"}], [{"field": "cost_budget"}]]
    formula = "cost_design + cost_budget"
    doc["fields"]["total"] = {"type": "computed", "label": "Total", "formula": formula}
    lanes = [
        [
            {
                "id": f"at_{dept}",
                "name": f"Survey by {dept}",
                "form": f"survey_{dept}",
                "performer": {"department": dept, "level": 1},
            }
        ]
        for dept in ("design", "budget")
    ]
    explain = {
        "id": "explain",
        "name": "Explain",
        "form": "remark",
        "performer": {"department": "legal", "level": 3},
        "skip_if": {"field": "total", "op": "lte", "value": 100},
    }
    rows = [[{"field": "remark"}]]
    doc["forms"]["remark"] = {"sections": [{"key": "remark", "title": "Remark", "rows": rows}]}
    doc["flows"][0]["stages"][0]["tasks"] = [{"key": "both", "lanes": lanes}, explain]
    return doc


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    ids: dict[str, str]

    def auth(self, who: str) -> dict[str, str]:
        return bearer(token(client=self.slug, sub=self.ids[who]))

    def get(self, who: str, path: str) -> Any:
        response = self.http.get(path, headers=self.auth(who))
        assert response.status_code == 200, response.text
        return response.json()

    def start(self) -> str:
        values = {"store_name": "Koramangala", "city": "Bengaluru"}
        values |= {"cost_design": 10, "cost_budget": 10}
        started = self.http.post(
            "/app/cases", json={"flow": "store_launch", "values": values}, headers=self.auth("sup")
        )
        assert started.status_code == 201, started.text
        return str(started.json()["code"])

    def step(self, who: str, code: str) -> Any:
        """The one open step of the case offered to `who`, as they open it."""
        (task,) = eventually(lambda: list(self.get(who, f"/app/tasks?case={code}")))
        return self.get(who, f"/app/tasks/{task['id']}")

    def submit(self, who: str, step: Any, seen: dict[str, int], **values: Any) -> Any:
        return self.http.post(
            f"/app/tasks/{step['task']['id']}/submit",
            json={"values": values, "seen": seen},
            headers={**self.auth(who), "Idempotency-Key": str(uuid.uuid4())},
        )


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with released(workflow(), PEOPLE) as w:
        yield w


@contextmanager
def released(doc: dict[str, Any], people: dict[str, tuple[str, int]]) -> Iterator[World]:
    """`doc` published on the pilot stack, with its people; all gone again at the end."""
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear_vault()
        cache_clear()
        ids: dict[str, str] = {}
        for key, (department, level) in people.items():
            ((uid,),) = vault_sql(
                "pilot",
                "insert into app.users (email, name, status) values (%s, %s, 'active')"
                " returning id",
                f"{key}@{DOMAIN}",
                key.capitalize(),
            )
            ids[key] = str(uid)
            vault_sql(
                "pilot",
                "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
                uid,
                department,
                level,
            )

        async def setup() -> tuple[uuid.UUID, str]:
            client_id, slug = await register("pilot", "pilot")
            try:
                vault_sql(
                    "pilot",
                    "insert into app.drafts (id, workflow, template_key)"
                    " values (1, %s::jsonb, 'x')",
                    json.dumps(doc),
                )
                async with Stack() as stack:
                    ctx = await stack.ctx(slug)
                    await publish(ctx, stack.registry.engine(), None)
                    for uid in ids.values():
                        await users.sync_user(ctx, uuid.UUID(uid))
            except BaseException:
                # a registry row left behind is sealed with this module's key: the reconciler
                # tests that run later read every client and couldn't open it
                await platform_sql("delete from platform.clients where id = :id", id=client_id)
                clear_vault()
                raise
            return client_id, slug

        client_id, slug = asyncio.run(setup())
        try:
            with TestClient(create_app(), base_url="https://testserver") as http:
                yield World(http, slug, ids)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
            clear_vault()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def test_the_second_step_must_confirm_a_different_value(world: World) -> None:
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert asha["seen"] == finn["seen"] == {}
    assert world.submit("asha", asha, asha["seen"], area=1200, remark="ok").status_code == 200

    refused = world.submit("finn", finn, finn["seen"], area=1500, remark="fine")
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "value_changed"
    (change,) = refused.json()["changed"]  # not the remark: the last one wins
    assert (change["label"], change["saved"], change["yours"]) == ("Area", 1200, 1500)
    assert change["by_name"] == "Asha"
    # nothing was sent: the step is still open, and opened again it knows of the 1,200
    again = world.step("finn", code)
    assert again["task"]["id"] == finn["task"]["id"]
    assert again["seen"] == {"area": change["seen"]}

    confirmed = world.submit("finn", finn, {"area": change["seen"]}, area=1500, remark="fine")
    assert confirmed.status_code == 200, confirmed.text
    assert saved(code) == [(1200,), (1500,)]


def test_the_same_value_needs_no_confirming(world: World) -> None:
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert world.submit("asha", asha, {}, area=900).status_code == 200
    assert world.submit("finn", finn, {}, area=900).status_code == 200


def test_two_submits_at_the_same_moment(world: World) -> None:
    """The case is held as each is recorded, so one of them always learns of the other's."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    with ThreadPoolExecutor(2) as pool:
        both = [
            pool.submit(world.submit, "asha", asha, {}, area=1),
            pool.submit(world.submit, "finn", finn, {}, area=2),
        ]
    assert sorted(x.result().status_code for x in both) == [200, 409]


def test_answers_saved_before_the_change_dont_hide_it(world: World) -> None:
    """A draft (#478) opens over the case's newer value: `seen` leaves it out, so it is asked."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    path = f"/app/tasks/{finn['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("finn")).status_code == 200
    draft = {"values": {"area": 700}, "version": 0}
    kept = world.http.patch(f"{path}/draft", json=draft, headers=world.auth("finn"))
    assert kept.status_code == 200, kept.text
    assert world.submit("asha", asha, {}, area=800).status_code == 200
    reopened = world.step("finn", code)
    assert (reopened["prefill"], reopened["seen"]) == ({"area": 700}, {})
    assert world.submit("finn", reopened, reopened["seen"], area=700).status_code == 409


def test_an_autosave_after_the_change_doesnt_hide_it(world: World) -> None:
    """Both forms are open; the other's value is saved before this one's draft."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    path = f"/app/tasks/{finn['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("finn")).status_code == 200
    assert world.submit("asha", asha, {}, area=800).status_code == 200
    draft = {"values": {"area": 700}, "version": 0, "seen": finn["seen"]}
    kept = world.http.patch(f"{path}/draft", json=draft, headers=world.auth("finn"))
    assert kept.status_code == 200, kept.text
    reopened = world.step("finn", code)
    assert (reopened["prefill"], reopened["seen"]) == ({"area": 700}, {})
    assert world.submit("finn", reopened, reopened["seen"], area=700).status_code == 409


def saved(code: str) -> list[tuple[Any]]:
    """The values the case's area had, the oldest first."""
    return vault_sql(
        "pilot",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'area' order by v.at, v.id",
        code,
    )


def corrected(ctx: ClientContext, code: str, area: int) -> Coroutine[Any, Any, Any]:
    body = corrections.CorrectionIn(value=area, reason="Measured again")
    return corrections.correct(ctx, uuid.uuid4(), "owner", code, "area", body)


def sent(ctx: ClientContext, world: World, who: str, step: Any, **values: Any) -> Any:
    return tasks.submit(
        ctx,
        uuid.UUID(world.ids[who]),
        step["task"]["id"],
        values,
        idempotency_key=str(uuid.uuid4()),
        seen=step["seen"],
    )


class Slowly:
    """The engine completes a step only once someone else waits for the case's lock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sending, waits = asyncio.Event(), asyncio.Event()
        complete, moving = OperatonClient.complete, reassign.moving

        async def slowly(op: OperatonClient, task_id: str, values: dict[str, Any]) -> None:
            self.sending.set()
            await asyncio.wait_for(waits.wait(), 20)
            await complete(op, task_id, values)

        def locks(ctx: ClientContext, case_id: uuid.UUID, **how: Any) -> Any:
            if self.sending.is_set():
                waits.set()
            return moving(ctx, case_id, **how)

        monkeypatch.setattr(OperatonClient, "complete", slowly)
        monkeypatch.setattr(reassign, "moving", locks)


def test_submits_an_engine_is_slow_to_answer_hold_up_nobody_else(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 747: more submits than the vault has connections, each waiting for the engine, while
    someone else opens the app."""
    steps = [world.step("asha", world.start()) for _ in range(VAULT_POOL + 2)]
    complete = OperatonClient.complete
    full, answers = asyncio.Event(), asyncio.Event()
    sending: list[str] = []

    async def slowly(op: OperatonClient, task_id: str, values: dict[str, Any]) -> None:
        sending.append(task_id)
        if len(sending) == reassign.AT_ONCE:
            full.set()
        await asyncio.wait_for(answers.wait(), 20)
        await complete(op, task_id, values)

    async def race() -> tuple[list[float], int, list[Any]]:
        monkeypatch.setattr(OperatonClient, "complete", slowly)
        app = create_app()
        transport = httpx.ASGITransport(app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="https://testserver") as http,
        ):
            submits = [
                asyncio.create_task(
                    http.post(
                        f"/app/tasks/{step['task']['id']}/submit",
                        json={"values": {"area": 1200}, "seen": step["seen"]},
                        headers={**world.auth("asha"), "Idempotency-Key": str(uuid.uuid4())},
                        timeout=60,
                    )
                )
                for step in steps
            ]
            await asyncio.wait_for(full.wait(), 20)
            await asyncio.sleep(1)  # whoever may hold a connection has one by now
            took = []
            for _ in range(5):
                began = time.perf_counter()
                me = await http.get("/app/me", headers=world.auth("sup"))
                took.append(time.perf_counter() - began)
                assert me.status_code == 200, me.text
            under_way = len(sending)
            answers.set()
            return took, under_way, await asyncio.gather(*submits)

    took, under_way, done = asyncio.run(asyncio.wait_for(race(), 60))
    assert max(took) < 1, took
    assert under_way == reassign.AT_ONCE
    assert [r.status_code for r in done] == [200] * len(steps), [r.text for r in done]
    assert sorted(sending) == sorted(step["task"]["id"] for step in steps)  # each sent once


def test_a_submit_gives_up_in_line_and_goes_through_when_sent_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page sends it again with its key (`untilAnswered.ts`): nothing of the first is left."""
    step, key = world.step("asha", world.start()), {"Idempotency-Key": str(uuid.uuid4())}
    url, body = f"/app/tasks/{step['task']['id']}/submit", {"values": {"area": 1200}}
    monkeypatch.setattr(reassign, "SUBMIT_IN_LINE", 0.3)

    async def race() -> tuple[Any, Any, int, Any]:
        app = create_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="https://testserver",
                headers=world.auth("asha"),
                timeout=60,
            ) as http,
        ):
            ctx = await app.state.resolver.resolve(world.slug)

            async def send() -> Any:
                return await http.post(url, json={**body, "seen": step["seen"]}, headers=key)

            over = asyncio.Event()

            async def change() -> None:
                async with reassign.moving(ctx, uuid.uuid4()):
                    await over.wait()

            others = [asyncio.create_task(change()) for _ in range(reassign.AT_ONCE)]
            async with asyncio.timeout(10):
                while not reassign.full(ctx):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
            refused = await send()
            ((kept,),) = vault_sql(
                "pilot",
                "select count(*) from app.submissions where idempotency_key = %s",
                key["Idempotency-Key"],
            )
            over.set()
            await asyncio.gather(*others)
            return refused, await send(), kept, await send()

    refused, sent, kept, again = asyncio.run(race())
    assert (refused.status_code, refused.json()["code"], kept) == (503, "busy", 0)
    assert sent.status_code == again.status_code == 200, sent.text
    assert sent.json()["submission_id"] == again.json()["submission_id"] is not None


def test_a_correction_during_a_submit_is_never_lost(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine is completing Budget's step, which writes 1,500, when Design's 1,200 is corrected.
    The correction comes after it, so it learns of the 1,500 instead of being written over."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert world.submit("asha", asha, {}, area=1200).status_code == 200
    finn = world.step("finn", code)

    async def race() -> list[Any]:
        slow = Slowly(monkeypatch)
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            submit = asyncio.create_task(sent(ctx, world, "finn", finn, area=1500))
            await asyncio.wait_for(slow.sending.wait(), 20)
            correct = asyncio.create_task(corrected(ctx, code, 1300))
            return await asyncio.gather(submit, correct, return_exceptions=True)

    submit, correct = asyncio.run(race())
    assert submit.status == "committed", submit
    assert isinstance(correct, Conflict) and "changed meanwhile" in str(correct), correct
    assert saved(code) == [(1200,), (1500,)]


def test_a_submit_during_a_correction_learns_of_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert world.submit("asha", asha, {}, area=1200).status_code == 200
    finn = world.step("finn", code)
    writing, waits = asyncio.Event(), asyncio.Event()
    send, moving = corrections._validated, reassign.moving

    async def slowly(*args: Any) -> Any:
        writing.set()
        await asyncio.wait_for(waits.wait(), 20)
        return await send(*args)

    def locks(ctx: ClientContext, case_id: uuid.UUID, **how: Any) -> Any:
        if writing.is_set():
            waits.set()
        return moving(ctx, case_id, **how)

    async def race() -> list[Any]:
        monkeypatch.setattr(corrections, "_validated", slowly)
        monkeypatch.setattr(reassign, "moving", locks)
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            correct = asyncio.create_task(corrected(ctx, code, 1300))
            await asyncio.wait_for(writing.wait(), 20)
            submit = asyncio.create_task(sent(ctx, world, "finn", finn, area=1500))
            return await asyncio.gather(correct, submit, return_exceptions=True)

    correct, submit = asyncio.run(race())
    assert correct.new == 1300, correct
    assert isinstance(submit, Conflict) and submit.code == "value_changed", submit
    assert submit.changed is not None and submit.changed[0].saved == 1300
    assert saved(code) == [(1200,), (1300,)]


def test_a_correction_waits_for_a_submission_with_no_clear_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine may have taken it: once settled, its value would replace the corrected one."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert world.submit("asha", asha, {}, area=1200).status_code == 200
    complete = OperatonClient.complete

    async def lost(op: OperatonClient, task_id: str, values: dict[str, Any]) -> None:
        await complete(op, task_id, values)
        raise OperatonError("complete", None, None)

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", lost)
        seen = world.step("finn", code)["seen"]
        assert world.submit("finn", finn, seen, area=1500).status_code == 503

    async def correct(area: int) -> Any:
        async with Stack() as stack:
            return await corrected(await stack.ctx(world.slug), code, area)

    with pytest.raises(Conflict, match="still being saved"):
        asyncio.run(correct(1300))
    assert saved(code) == [(1200,)]
    asyncio.run(reconcile_all(older_than=0))
    assert saved(code) == [(1200,), (1500,)]
    assert asyncio.run(correct(1300)).old == 1500
    assert saved(code) == [(1200,), (1500,), (1300,)]


def total(code: str) -> Any:
    return vault_sql(
        "pilot",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'total' order by v.at desc, v.id desc limit 1",
        code,
    )[0][0]


def told(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The total of each completion the engine is sent."""
    out: list[Any] = []
    complete = OperatonClient.complete

    async def noted(op: OperatonClient, task_id: str, values: dict[str, Any]) -> None:
        out.append(values.get("total"))
        await complete(op, task_id, values)

    monkeypatch.setattr(OperatonClient, "complete", noted)
    return out


@pytest.mark.parametrize("first", ["asha", "finn"])
def test_two_steps_that_feed_one_total_at_once_route_by_both(
    world: World, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Issue 480: the second waits for the first to be saved, so the engine gets the whole total."""
    code = world.start()
    steps = {who: world.step(who, code) for who in ("asha", "finn")}
    costs = {"asha": {"cost_design": 90}, "finn": {"cost_budget": 60}}
    second = "finn" if first == "asha" else "asha"
    sums = told(monkeypatch)

    async def race() -> list[Any]:
        slow = Slowly(monkeypatch)
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            one = asyncio.create_task(sent(ctx, world, first, steps[first], **costs[first]))
            await asyncio.wait_for(slow.sending.wait(), 20)
            other = asyncio.create_task(sent(ctx, world, second, steps[second], **costs[second]))
            return await asyncio.gather(one, other)

    assert [s.status for s in asyncio.run(race())] == ["committed"] * 2
    # neither alone is above the 100 the route goes by
    assert sums == [100 if first == "asha" else 70, 150] and total(code) == 150
    assert world.step("sup", code)["task"]["name"] == "Explain"


def test_a_total_waits_for_the_step_whose_save_failed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine has the first one, the case hasn't: the second would send a total without it."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    sums = told(monkeypatch)

    async def fails(*_: Any) -> Any:
        raise RuntimeError("no database")

    with monkeypatch.context() as m:
        m.setattr(tasks, "commit", fails)
        taken = world.submit("asha", asha, {}, cost_design=90)
        assert taken.status_code == 202 and taken.json()["status"] == "completed", taken.text
        refused = world.submit("finn", finn, {}, cost_budget=60)
    assert refused.status_code == 409 and refused.json()["detail"] == tasks.UNSAVED
    asyncio.run(reconcile_all(older_than=0))
    assert world.submit("finn", finn, {}, cost_budget=60).status_code == 200
    assert sums == [100, 150] and total(code) == 150
    assert world.step("sup", code)["task"]["name"] == "Explain"


def test_many_changes_of_one_case_at_once_all_end(world: World) -> None:
    """More of them than the client has connections: whoever holds the lock needs no other one."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    path = f"/app/tasks/{finn['task']['id']}/claim"
    assert world.http.post(path, headers=world.auth("finn")).status_code == 200
    assert world.submit("asha", asha, {}, area=1200).status_code == 200
    finn = world.step("finn", code)

    async def all_of_them() -> list[Any]:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            uid, task_id = uuid.UUID(world.ids["finn"]), finn["task"]["id"]
            return await asyncio.wait_for(
                asyncio.gather(
                    *(sent(ctx, world, "finn", finn, area=1500) for _ in range(4)),
                    *(corrected(ctx, code, 1300 + n) for n in range(4)),
                    *(delegation.unclaim(ctx, uid, task_id) for _ in range(2)),
                    return_exceptions=True,
                ),
                90,
            )

    done = asyncio.run(all_of_them())
    assert all(not isinstance(x, BaseException) or isinstance(x, ApiError) for x in done), done
    assert not any(isinstance(x, ServiceUnavailable) for x in done), done
    changed = [x for x in done if not isinstance(x, BaseException)]
    assert changed
    # each value saved is one that said so, and one of each kind at most replaced what it had read
    submits = [x for x in done[:4] if not isinstance(x, BaseException)]
    fixes = [x for x in done[4:8] if not isinstance(x, BaseException)]
    assert len(submits) <= 1
    assert sorted(v for (v,) in saved(code)) == sorted(
        [1200, *(1500 for _ in submits), *(x.new for x in fixes)]
    )


def test_a_value_hidden_from_them_is_guarded_and_never_told(world: World) -> None:
    """The live release hides the area from both; a case on the one before still asks them for it.
    Last in the file: it publishes."""
    code = world.start()
    doc = workflow()
    for dept in ("design", "budget"):
        sections = doc["forms"][f"survey_{dept}"]["sections"]
        area, *others = sections[0]["rows"]
        sections[0] |= {"visible_to": ["legal:3"], "rows": [area]}
        sections.append({"key": "more", "title": "More", "rows": others})

    async def republish() -> None:
        vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
        async with Stack() as stack:
            await publish(await stack.ctx(world.slug), stack.registry.engine(), None)

    asyncio.run(republish())
    cache_clear()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert set(finn["seen"]) == {"*"}
    path = f"/app/tasks/{finn['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("finn")).status_code == 200
    draft = {"values": {"area": 1500}, "version": 0, "seen": finn["seen"]}
    kept = world.http.patch(f"{path}/draft", json=draft, headers=world.auth("finn"))
    assert kept.status_code == 200, kept.text
    assert world.submit("asha", asha, asha["seen"], area=81234).status_code == 200

    for seen in ({}, finn["seen"]):
        refused = world.submit("finn", finn, seen, area=1500)
        assert refused.status_code == 409 and refused.json()["changed"] is None, refused.text
        assert not any(x in refused.text for x in ("81234", "Asha", "Area", "area"))
    # opened again, it says nothing of it either; what they typed before it is theirs to type anew
    again = world.step("finn", code)
    ((row,),) = vault_sql(
        "pilot",
        "select v.id from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'area'",
        code,
    )
    assert set(again["seen"]) == {"*"} and row not in again["seen"].values()
    assert again["seen"] != finn["seen"] and "area" not in again["prefill"]
    assert "81234" not in json.dumps(again)
    assert world.submit("finn", again, again["seen"], area=1500).status_code == 200
