"""#687 on the local stack: a case moved to a release whose rules read a question it never answered
goes on: `pytest -m integration` after scripts/dev-up.sh.

v2 reads Parking in a rule on a step (Second is skipped for "yes"), on a stage (Two doesn't run
for "no") and in a branch (Permit for "yes", else Plain)."""

import argparse
import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import migration, repair
from zm_api.context import ClientContext
from zm_api.main import create_app
from zm_api.operaton import OperatonClient
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users

from .conftest import bearer, eventually, token, with_flow_pages
from .test_close_case_integration import DOMAIN, TABLES, World, clear, flow, step
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration


def parking(op: str, value: str) -> dict[str, str]:
    return {"field": "parking", "op": op, "value": value}


def workflow(
    rules: bool, asked: str | None, required: bool = False, on_third: bool = False
) -> dict[str, Any]:
    """`asked`: the form with Parking ("start" or "first"), None: the release has no such field.
    `on_third`: Two's rule is on its first step, which the job that starts the stage reads."""
    first, second = step("first") | {"form": "first"}, step("second")
    two: dict[str, Any] = {"key": "two", "after": ["one"], "tasks": [step("third")]}
    last: list[Any] = [step("plain")]
    if rules:
        second["skip_if"] = parking("eq", "yes")
        if on_third:
            two["tasks"][0]["skip_if"] = parking("eq", "yes")
        else:
            two["run_if"] = parking("ne", "no") | {"if_empty": "match"}
        permit = {"label": "Permit", "when": parking("eq", "yes"), "steps": [step("permit")]}
        last = [
            {
                "key": "ways",
                "name": "Parking?",
                "branches": [permit],
                "otherwise": [step("plain")],
            }
        ]
    launch = flow(
        "launch",
        [
            {"key": "one", "tasks": [first, second]},
            two,
            {"key": "three", "after": ["two"], "if_not_met": "start", "tasks": last},
        ],
        "MA-{seq:4}",
    )
    fields: dict[str, Any] = {
        "site_name": {"type": "text", "label": "Site name", "required": True},
        "notes": {"type": "text", "label": "Notes"},
    }
    rows = {"start": [[{"field": "site_name"}]], "first": [[{"field": "notes"}]]}
    if asked:
        fields["parking"] = {"type": "text", "label": "Parking", "required": required}
        rows[asked].append([{"field": "parking"}])
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {
                "departments": [
                    {"key": "bd", "name": "BD", "levels": [{"n": 1, "name": "Exec"}]},
                ]
            },
            "flows": [launch],
            "fields": fields,
            "forms": {
                k: {"sections": [{"key": "s", "title": "Site", "rows": r}]} for k, r in rows.items()
            },
        }
    )


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def undeploy(slug: str) -> None:
    """The client's releases leave the engine, their cases too."""
    with engine_client("qsr") as op:
        for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
            op.delete(f"deployment/{d['id']}", params={"cascade": "true"}).raise_for_status()


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, uuid.UUID]:
            client_id, slug = await register("qsr", "qsr")
            vault_sql(
                "qsr",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow(False, None)),
            )
            async with Stack() as stack:
                people = [{"email": f"asha@{DOMAIN}", "name": "Asha", "department": "bd"}]
                [asha] = await seed_users(await stack.ctx(slug), [people[0] | {"level": 1}])
            return client_id, slug, asha.id

        client_id, slug, asha = asyncio.run(setup())
        vault_sql("qsr", "update app.users set is_client_admin = true where id = %s", asha)
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, client_id, {"asha": asha}, uuid.uuid4())
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            vault_sql("qsr", "delete from app.field_decisions")
            clear()
            cache_clear()
            undeploy(slug)


@pytest.fixture(autouse=True)
def fresh(world: World) -> None:
    """No release of an earlier test, whose fields a draft couldn't drop."""
    for table in ("app.field_decisions", *(t for t in TABLES if t != "app.drafts")):
        vault_sql("qsr", f"delete from {table}")
    cache_clear()
    undeploy(world.slug)


def within[T](w: World, do: Callable[[ClientContext, Stack], Awaitable[T]]) -> T:
    async def go() -> T:
        async with Stack() as stack:
            return await do(await stack.ctx(w.slug), stack)

    return asyncio.run(go())


def release(w: World, doc: dict[str, Any]) -> int:
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    within(w, lambda ctx, stack: publish(ctx, stack.registry.engine(), None))
    [[version]] = vault_sql("qsr", "select version from app.releases where active")
    return version


def move(w: World, old: int, code: str, during: Callable[[], None] = lambda: None) -> None:
    """The move, with `during` once the engine has moved the case and before that is recorded."""
    started = within(w, lambda ctx, _: migration.start(ctx, old, [code], None))

    async def ran(ctx: ClientContext, _: Stack) -> bool:
        return all([(await migration._poll(ctx.operaton, b)).finished for b in started.batches])

    until = time.monotonic() + 90  # an idle engine looks for due jobs once a minute
    while not within(w, ran):
        assert time.monotonic() < until, "Operaton didn't run the move"
        time.sleep(0.5)
    during()
    assert not within(w, lambda ctx, _: migration.settle(ctx))
    [[version]] = vault_sql("qsr", "select release_version from app.cases where code = %s", code)
    assert version > old


def opens(w: World, code: str, *names: str) -> None:
    assert eventually(lambda: w.names(code) == list(names), wait=60), (names, w.names(code))


def to_the_end(w: World, code: str) -> None:
    """From First, unanswered: past the rule on a step, on a stage and in a branch."""
    w.submit(code, "First")
    opens(w, code, "Second")
    w.submit(code, "Second")
    opens(w, code, "Third")
    w.submit(code, "Third")
    opens(w, code, "Plain")


def auth(w: World) -> dict[str, str]:
    return bearer(token(client=w.slug, sub=str(w.users["asha"])))


def before_the_engine(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], None]) -> None:
    """`answer` once the move gave the cases what they lack, before the engine moves them."""
    batch, answered = OperatonClient.migrate_async, []

    async def after_the_answer(self: OperatonClient, *args: Any) -> Any:
        if not answered:
            answered.append(await asyncio.to_thread(answer))
        return await batch(self, *args)

    monkeypatch.setattr(OperatonClient, "migrate_async", after_the_answer)


def test_an_optional_question_nobody_answered(world: World) -> None:
    old = release(world, workflow(False, None))
    code = world.start()
    release(world, workflow(True, "start"))
    move(world, old, code)
    to_the_end(world, code)


def test_a_needed_detail_that_was_waived(world: World) -> None:
    old = release(world, workflow(False, None))
    code = world.start()
    doc = workflow(True, "start", required=True)
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    vault_sql(
        "qsr",
        "insert into app.field_decisions (field, kind, choice, decided_by)"
        " values ('parking', 'required', 'running_cases', %s)",
        uuid.uuid4(),
    )
    release(world, doc)
    move(world, old, code)
    [[asked]] = vault_sql("qsr", "select id from app.missing_details where status = 'open'")
    path = f"/app/missing-details/{asked}/waive"
    body = {"reason": "The mall has none"}
    waived = world.http.post(path, json=body, headers=auth(world))
    assert waived.status_code == 204, waived.text
    to_the_end(world, code)


def test_the_answer_the_case_has_already(world: World) -> None:
    """v1 asked it too, and no rule of v1 read it: the engine never had the answer."""
    old = release(world, workflow(False, "first"))
    code = world.start()
    world.submit(code, "First", parking="no")
    release(world, workflow(True, "first"))
    move(world, old, code)
    world.submit(code, "Second")
    opens(world, code, "Plain")  # Two didn't run


@pytest.mark.parametrize("engine_moved", [False, True])
def test_the_answer_submitted_during_the_move(
    world: World, monkeypatch: pytest.MonkeyPatch, engine_moved: bool
) -> None:
    """Before the engine moves the case, its step is still v1's, which doesn't send the answer."""
    old = release(world, workflow(False, "first"))
    code = world.start()
    release(world, workflow(True, "first"))

    def answer() -> None:
        world.submit(code, "First", parking="no")

    if engine_moved:
        move(world, old, code, answer)
    else:
        before_the_engine(monkeypatch, answer)
        move(world, old, code)
    world.submit(code, "Second")
    opens(world, code, "Plain")  # Two didn't run


def test_a_new_gate_reads_the_answer_submitted_during_the_move(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v2 starts Two once First is done, which it is: its gate is open as soon as the move ends."""

    def doc(rules: bool) -> dict[str, Any]:
        made = workflow(rules, "first")
        one, two, three = made["flows"][0]["stages"]
        one["tasks"] = [*(step(k) | {"form": "first"} for k in ("first", "second")), step("hold")]
        if rules:
            two["after"] = [{"stage": "one", "step": "first"}]
            three["after"] = ["one", "two"]
        return made

    old = release(world, doc(False))
    code = world.start()
    world.submit(code, "First")
    release(world, doc(True))
    before_the_engine(monkeypatch, lambda: world.submit(code, "Second", parking="no"))
    move(world, old, code)
    world.submit(code, "Hold")
    opens(world, code, "Plain")  # Two didn't run


@pytest.mark.parametrize("answer", ["no", None])
def test_an_answer_changed_on_a_release_that_doesnt_read_it(
    world: World, answer: str | None
) -> None:
    """v1 and v3 read Parking, v2 only asks for it: v3 goes by v2's answer, a cleared one too."""
    v1 = release(world, workflow(True, "start"))
    code = world.start(parking="yes")
    v2 = release(world, workflow(False, "first"))
    move(world, v1, code)
    if answer is None:  # cleared, as a computed field no form shows any more is
        world.submit(code, "First")
        vault_sql(
            "qsr",
            "insert into app.case_values (case_id, field, value, release_version)"
            " select id, 'parking', 'null', %s from app.cases where code = %s",
            v2,
            code,
        )
    else:
        world.submit(code, "First", parking=answer)
    release(world, workflow(True, "first"))
    move(world, v2, code)
    world.submit(code, "Second")
    if answer is None:  # Two runs when it's empty
        opens(world, code, "Third")
        world.submit(code, "Third")
    opens(world, code, "Plain")


def test_a_worker_down_for_hours_still_sends_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = release(world, workflow(False, "first"))
    code = world.start()
    release(world, workflow(True, "first"))
    before_the_engine(monkeypatch, lambda: world.submit(code, "First", parking="no"))

    async def down(*_: Any, **__: Any) -> Any:
        raise OSError("down")

    with monkeypatch.context() as m:
        m.setattr(migration, "catch_up", down)
        move(world, old, code)
    vault_sql(
        "qsr",
        "update app.case_migrations set finished_at = finished_at - interval '3 hours'",
    )
    within(world, lambda ctx, _: migration.catch_up(ctx))
    world.submit(code, "Second")
    opens(world, code, "Plain")


def test_a_case_already_standing_still_goes_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two cases as a move left them before #687: one whose next stage's job failed, and one whose
    step the engine refuses to end."""
    old = release(world, workflow(False, None))
    stuck, refused = world.start(), world.start()
    world.submit(stuck, "First")
    release(world, workflow(True, "start", on_third=True))

    async def nothing(*_: Any, **__: Any) -> Any:
        return set(), set()

    with monkeypatch.context() as before:
        before.setattr(repair, "_seed", nothing)
        move(world, old, stuck)
        move(world, old, refused)
    world.submit(stuck, "Second")
    with engine_client("qsr") as op:
        [[main]] = vault_sql(
            "qsr", "select process_instance_id from app.cases where code = %s", stuck
        )

        def failed() -> list[dict[str, Any]]:
            query = {"processInstanceId": main, "withException": "true"}
            return op.get("job", params=query).json()

        [job] = eventually(failed, wait=90)
        assert "Cannot resolve identifier 'parking'" in job["exceptionMessage"]
        # its last try over, as after a few minutes
        op.put(f"job/{job['id']}/retries", json={"retries": 0}).raise_for_status()
        assert world.names(stuck) == []

    [task] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={refused}")
    headers = auth(world) | {"Idempotency-Key": str(uuid.uuid4())}
    path = f"/app/tasks/{task['id']}/submit"
    assert world.http.post(path, json={"values": {}}, headers=headers).status_code == 502

    monkeypatch.setattr(migration, "_CAUGHT_UP", set())  # the worker of the new version starts
    assert within(world, lambda ctx, _: migration.catch_up(ctx)) == {"moved_case_resumed": 1}
    opens(world, stuck, "Third")
    monkeypatch.setattr(migration, "_CAUGHT_UP", set())  # and again
    assert within(world, lambda ctx, _: migration.catch_up(ctx)) == {}
    to_the_end(world, refused)
