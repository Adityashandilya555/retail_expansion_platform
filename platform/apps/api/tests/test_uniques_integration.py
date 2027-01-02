"""Unique fields (#481) against a real database and engine: `pytest -m integration` after
dev-up.sh. qsr runs a small flow of its own: a site's CA code (and address with city) refuse a
second holder, its GSTIN only warns, and a vendor's agreement number arrives by event.
"""

import argparse
import asyncio
import base64
import copy
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from zm_api import corrections, hooks, locks, reassign, tasks, uniques
from zm_api.context import VAULT_POOL, ClientContext
from zm_api.errors import Conflict, UnprocessableContent
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.publish import PublishResult, publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users

from .conftest import bearer, eventually, token, with_flow_pages
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "uniques.test"
USERS = {"asha": 1, "ravi": 1, "head": 2, "admin": 2}
TABLES = (
    "app.cases",
    "app.case_counters",
    "app.imports",
    "app.import_mappings",
    "app.events_inbox",
    "app.unique_decisions",
    "app.releases",
    "app.drafts",
)
ROOTS = "history/process-instance/count?rootProcessInstances=true"
RULES: list[dict[str, Any]] = [
    {"key": "ca", "fields": ["ca_code"]},
    {"key": "place", "label": "Site address", "fields": ["address", "city"]},
    {"key": "gstin", "fields": ["gstin"], "on_clash": "warn"},
    {"key": "agreement", "fields": ["agreement_no"], "counts": ["open", "completed"]},
]


def section(*fields: str) -> dict[str, Any]:
    return {"sections": [{"key": "s", "title": "Site", "rows": [[{"field": f}] for f in fields]}]}


def workflow(rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 9,
        "org": {
            "departments": [
                {
                    "key": "bd",
                    "name": "BD",
                    "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Head"}],
                }
            ]
        },
        "flows": [
            {
                "key": "launch",
                "name": "Launch",
                "case_label": "Site",
                "case_code": {"pattern": "UQ-{seq:4}"},
                "repair_by": [{"department": "bd", "level": 2}],
                "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
                "stages": [
                    {
                        "key": "bd",
                        "name": "BD",
                        "department": "bd",
                        "tasks": [
                            {
                                "id": "codes",
                                "name": "Codes",
                                "performer": {"department": "bd", "level": 1},
                                "form": "codes",
                                "approval": {
                                    "chain": [{"approver": {"department": "bd", "level": 2}}]
                                },
                            }
                        ],
                    },
                    {
                        "key": "vendor",
                        "name": "Vendor",
                        "department": "bd",
                        "after": ["bd"],
                        "tasks": [
                            {"id": "sign", "name": "Signed", "wait": {"event": "signed"}},
                            {
                                "id": "handover",
                                "name": "Handover",
                                "performer": {"department": "bd", "level": 1},
                            },
                        ],
                    },
                ],
            }
        ],
        "events": [
            {
                "key": "signed",
                "label": "Vendor signed",
                "case_code_from": "code",
                "sets": [{"from": "no", "field": "agreement_no"}],
            }
        ],
        "fields": {
            "site_name": {"type": "text", "label": "Site name", "required": True},
            "address": {"type": "text", "label": "Address"},
            "city": {"type": "text", "label": "City"},
            "ca_code": {"type": "text", "label": "CA code"},
            "gstin": {"type": "text", "label": "GSTIN"},
            "agreement_no": {"type": "text", "label": "Agreement number"},
        },
        "forms": {
            "start": section("site_name", "ca_code", "city"),
            "codes": section("ca_code", "address", "city", "gstin"),
        },
    }
    doc["flows"][0]["unique"] = copy.deepcopy(RULES if rules is None else rules)
    return with_flow_pages(doc)


def clear() -> None:
    for table in TABLES:
        vault_sql("qsr", f"delete from {table}")
    vault_sql("qsr", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    client_id: uuid.UUID
    users: dict[str, uuid.UUID]

    def auth(self, user: str) -> dict[str, str]:
        return bearer(token(client=self.slug, sub=str(self.users[user])))

    def call(self, user: str, method: str, path: str, status: int, **kw: Any) -> Any:
        headers = {**self.auth(user), **kw.pop("headers", {})}
        response = self.http.request(method, path, headers=headers, **kw)
        assert response.status_code == status, response.text
        return response.json()

    def start(self, status: int = 201, user: str = "asha", **values: Any) -> Any:
        body = {"flow": "launch", "values": {"site_name": "Site", **values}}
        return self.call(user, "POST", "/app/cases", status, json=body)

    def task(self, user: str, code: str) -> str:
        found = eventually(
            lambda: self.call(user, "GET", f"/app/tasks?scope=mine&case={code}", 200)
        )
        assert found, (user, code)
        return found[0]["id"]

    def submit(self, user: str, task: str, status: int = 200, **body: Any) -> Any:
        body.setdefault("values", {})
        path, key = f"/app/tasks/{task}/submit", {"Idempotency-Key": str(uuid.uuid4())}
        return self.call(user, "POST", path, status, json=body, headers=key)

    def run[T](self, work: Callable[[ClientContext, Stack], Awaitable[T]]) -> T:
        async def go() -> T:
            async with Stack() as stack:
                return await work(await stack.ctx(self.slug), stack)

        return asyncio.run(go())

    def publish(self, rules: list[dict[str, Any]]) -> PublishResult:
        vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(workflow(rules)))
        return self.run(lambda ctx, stack: publish(ctx, stack.registry.engine(), None))


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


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

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register("qsr", "qsr")
            vault_sql(
                "qsr",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                people = [
                    {"email": f"{u}@{DOMAIN}", "name": u.title(), "department": "bd", "level": n}
                    for u, n in USERS.items()
                ]
                seeded = await seed_users(ctx, people)
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        admin = "update app.users set is_client_admin = true where id = %s"
        vault_sql("qsr", admin, users["admin"])
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, client_id, users)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            clear()
            cache_clear()
            with engine_client("qsr") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


@pytest.fixture(autouse=True)
def fresh(world: World) -> Iterator[None]:
    """Each test starts with the rules above and no cases."""
    yield
    vault_sql("qsr", "delete from app.cases")
    live = vault_sql("qsr", "select workflow->'flows'->0->'unique' from app.releases where active")
    if live[0][0] != RULES:
        world.publish(RULES)


def cases() -> int:
    return vault_sql("qsr", "select count(*) from app.cases")[0][0]


def holds(code: str, rule: str) -> list[bool]:
    """The case's reservations of a rule: whether each is a clash."""
    rows = vault_sql(
        "qsr",
        "select u.clash from app.unique_values u join app.cases c on c.id = u.case_id"
        " where c.code = %s and u.rule = %s order by u.id",
        code,
        f"launch.{rule}",
    )
    return [r[0] for r in rows]


# --- 1: a start with a code in use ---------------------------------------------------------------


def test_a_code_in_use_is_refused_on_its_field_and_no_case_is_made(world: World) -> None:
    first = world.start(ca_code="CA-101")["code"]
    with engine_client("qsr") as op:
        before = op.get(ROOTS).json()
    problem = world.start(422, user="ravi", ca_code="ca 101")
    assert problem["errors"] == [
        {"path": "/ca_code", "message": f"CA code is already used by {first}"}
    ]
    assert cases() == 1
    with engine_client("qsr") as op:
        assert op.get(ROOTS).json() == before


def test_the_form_asks_before_submitting(world: World) -> None:
    code = world.start(ca_code="CA-101")["code"]
    form = world.call("ravi", "GET", "/app/ui", 200)["flows"][0]["start_form"]
    assert form["schema"]["x-zm-unique"] == ["ca_code", "city"]
    ask = {"flow": "launch", "values": {"ca_code": "ca101"}}
    [found] = world.call("ravi", "POST", "/app/unique-check", 200, json=ask)
    assert (found["fields"], found["case_code"], found["refused"]) == (["ca_code"], code, True)
    ask["values"] = {"ca_code": "CA-102"}
    assert world.call("ravi", "POST", "/app/unique-check", 200, json=ask) == []
    world.call("ravi", "POST", "/app/unique-check", 400, json={"values": {}})
    world.call("ravi", "POST", "/app/unique-check", 404, json={"task_id": "nope", "values": {}})


# --- 2: at the same moment -----------------------------------------------------------------------


def together(*work: Callable[[], Any]) -> list[int]:
    with ThreadPoolExecutor(len(work)) as pool:
        return sorted(f.result() for f in [pool.submit(w) for w in work])


@pytest.mark.parametrize("keyed", [False, True])
def test_two_starts_at_once_make_one_case(world: World, keyed: bool) -> None:
    def start(user: str) -> int:
        body = {"flow": "launch", "values": {"site_name": user, "ca_code": "CA-7"}}
        headers = {**world.auth(user)}
        if keyed:
            headers["Idempotency-Key"] = str(uuid.uuid4())
        return world.http.post("/app/cases", json=body, headers=headers).status_code

    got = together(*[lambda u=u: start(u) for u in ("asha", "ravi", "asha", "ravi")])
    assert got == [201, 422, 422, 422]
    assert cases() == 1


@pytest.mark.parametrize("same", [False, True])
def test_a_start_holds_one_connection_and_one_that_waits_none(
    world: World, monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    """#749: the client's five are everyone's. Five starts at once all get to Operaton; while one is
    there and five more wait for its CA code (`same`), whoever opens a page gets a connection."""
    real, going = OperatonClient.start, 1 if same else VAULT_POOL

    async def work(ctx: ClientContext, _: Stack) -> list[Any]:
        arrived, answer = asyncio.Semaphore(0), asyncio.Event()

        async def slow(self: OperatonClient, *args: Any, **kw: Any) -> Any:
            arrived.release()
            await answer.wait()
            return await real(self, *args, **kw)

        monkeypatch.setattr(OperatonClient, "start", slow)

        def start(n: int) -> Any:
            values = {"site_name": f"Site {n}", "ca_code": "one" if same else f"ca-{n}"}
            return tasks.start_case(ctx, world.users["asha"], "launch", values, f"start-{n}")

        async with asyncio.TaskGroup() as group:
            starts = [group.create_task(_caught(start(n))) for n in range(going)]
            async with asyncio.timeout(4):  # less than the pool's own wait
                for _n in range(going):
                    await arrived.acquire()
                if same:
                    starts += [group.create_task(_caught(start(n))) for n in range(1, 6)]
                    await asyncio.sleep(0.5)
                    async with ctx.db.connect() as conn:
                        await conn.execute(text("select 1"))
            answer.set()
        return [t.result() for t in starts]

    done = world.run(work)
    started = [d for d in done if isinstance(d, tuple)]
    assert len(started) == cases() == going, done
    assert all(isinstance(d, uniques.UniqueRefused) for d in done if d not in started), done


async def _caught(start: Awaitable[Any]) -> Any:
    try:
        return await start
    except UnprocessableContent as e:
        return e


def test_a_lock_that_cant_be_given_back_goes_with_its_connection(world: World) -> None:
    """Back in the pool, the connection would keep everyone else out for good."""

    class Stuck(locks.Lock):
        def sql(self, function: str) -> str:
            return "select 1 / 0" if "unlock" in function else super().sql(function)

    async def work(ctx: ClientContext, _: Stack) -> bool:
        async with locks.holding(ctx, Stuck("zm_test")):
            pass
        async with ctx.db.connect() as mine, ctx.db.connect() as other:
            free = [await locks.take(c, locks.Lock("zm_test")) for c in (mine, other)]
            await locks.give_back(mine, locks.Lock("zm_test"))
            return free == [True, False]

    assert world.run(work)


def test_two_steps_at_once_only_one_moves(world: World) -> None:
    codes = [world.start()["code"], world.start()["code"]]
    ids = [world.task("asha", c) for c in codes]

    def submit(task: str) -> int:
        headers = {**world.auth("asha"), "Idempotency-Key": str(uuid.uuid4())}
        body = {"values": {"ca_code": "CA-8"}}
        return world.http.post(f"/app/tasks/{task}/submit", json=body, headers=headers).status_code

    assert together(*[lambda t=t: submit(t) for t in ids]) == [200, 422]
    held = [holds(c, "ca") for c in codes]
    assert sorted(held) == [[], [False]]
    # the one refused still has its step, and may send another code
    loser = ids[held.index([])]
    world.submit("asha", loser, values={"ca_code": "CA-9"})


# --- steps, corrections, reopening ---------------------------------------------------------------


def test_two_fields_are_one_value_across_steps(world: World) -> None:
    one, two = world.start(city="Pune")["code"], world.start(city="Pune")["code"]
    world.submit("asha", world.task("asha", one), values={"address": "12, Main Rd", "city": "Pune"})
    problem = world.submit(
        "asha", world.task("asha", two), 422, values={"address": "12 main rd", "city": "PUNE"}
    )
    assert {e["path"] for e in problem["errors"]} == {"/address", "/city"}
    assert f"Site address is already used by {one}" in problem["detail"]
    world.submit("asha", world.task("asha", two), values={"address": "12 main rd", "city": "Goa"})


def test_a_correction_is_checked_and_frees_the_old_value(world: World) -> None:
    one, two = world.start(ca_code="A1")["code"], world.start(ca_code="A2")["code"]
    path = f"/app/cases/{two}/fields/ca_code/correct"
    problem = world.call("admin", "POST", path, 422, json={"value": "a-1", "reason": "typo"})
    assert problem["errors"] == [{"path": "/value", "message": f"CA code is already used by {one}"}]
    world.call("admin", "POST", path, 200, json={"value": "A3", "reason": "typo"})
    world.start(ca_code="A2")  # free again
    world.start(422, ca_code="A3")


def test_a_failed_submission_gives_the_value_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = world.start()["code"]
    task = world.task("asha", code)

    async def refuse(*_: Any, **__: Any) -> None:
        raise OperatonError(500, "no", "ProcessEngineException")

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "complete", refuse)
        headers = {**world.auth("asha"), "Idempotency-Key": str(uuid.uuid4())}
        body = {"values": {"ca_code": "B1"}}
        response = world.http.post(f"/app/tasks/{task}/submit", json=body, headers=headers)
        assert response.status_code >= 400
    if holds(code, "ca") == []:
        world.start(ca_code="B1")
    else:  # no clear answer: kept until the reconciler settles the submission
        assert holds(code, "ca") == [False]


# --- 3: a sheet ----------------------------------------------------------------------------------


def test_a_sheet_refuses_a_code_used_twice_or_already_in_use(world: World) -> None:
    taken = world.start(ca_code="CA-1")["code"]
    sheet = "ID,Site name,CA code,State\n" + "".join(
        f"R-{n},Site {n},{ca},New\n" for n, ca in enumerate(["ca1", "CA-2", "CA 2", "CA-3"], 1)
    )
    body = {
        "kind": "cases",
        "target": "launch",
        "file_name": "sites.csv",
        "content": base64.b64encode(sheet.encode()).decode(),
    }
    found = world.call("admin", "POST", "/app/admin/imports", 201, json=body)
    mapping = {
        "columns": {"Site name": "site_name", "CA code": "ca_code"},
        "id_column": "ID",
        "status_column": "State",
        "statuses": {"New": {"stages": ["bd"]}},
    }
    at = f"/app/admin/imports/{found['id']}"
    dry = world.call("admin", "POST", f"{at}/dry-run", 200, json=mapping)
    assert (dry["ready"], dry["refused"]) == (1, 3)
    said = [r["errors"] for r in dry["rows"]]
    assert said[0] == [f"CA code is already used by {taken}"]
    assert "CA code is also on row" in said[1][0] and "CA code is also on row" in said[2][0]
    assert said[3] == []
    done = world.call("admin", "POST", f"{at}/run", 200)
    assert (done["imported"], done["failed"]) == (1, 3)
    world.start(422, ca_code="CA 3")  # an imported site holds its code too


# --- 4: what frees a value -----------------------------------------------------------------------


def test_only_the_states_a_rule_counts_hold_a_value(world: World) -> None:
    code = world.start(ca_code="D1")["code"]
    vault_sql("qsr", "delete from app.cases where code = %s", code)  # deleted for good
    second = world.start(ca_code="D1")["code"]
    # rejected (issue 552): the default rule still counts it
    world.submit("asha", world.task("asha", second), values={"ca_code": "D1"})
    world.submit("head", world.task("head", second), outcome="reject", comment="No")
    rejected = eventually(
        lambda: world.call("admin", "GET", f"/app/cases/{second}", 200)["status"] == "rejected"
    )
    assert rejected
    world.start(422, ca_code="D1")
    # a rule that counts open and completed cases only lets it go
    world.publish([{"key": "ca", "fields": ["ca_code"], "counts": ["open", "completed"]}])
    world.start(ca_code="D1")


# --- 5: a rule that warns ------------------------------------------------------------------------


def test_a_warning_goes_on_and_the_approver_accepts_it_with_a_reason(world: World) -> None:
    one, two = world.start()["code"], world.start()["code"]
    world.submit("asha", world.task("asha", one), values={"gstin": "29ABC"})
    task = world.task("asha", two)
    ask = {"task_id": task, "values": {"gstin": "29abc"}}
    [found] = world.call("asha", "POST", "/app/unique-check", 200, json=ask)
    assert found["refused"] is False
    world.submit("asha", task, values={"gstin": "29abc"})
    assert holds(two, "gstin") == [True]

    approval = world.task("head", two)
    [clash] = world.call("head", "GET", f"/app/tasks/{approval}", 200)["clashes"]
    assert clash["message"] == f"GSTIN is already used by {one}"
    assert clash["accepted_at"] is None
    problem = world.submit("head", approval, 422, outcome="approve")
    assert problem["errors"][0]["path"] == "/clash_reason"
    world.submit("head", approval, 422, outcome="approve", clash_reason="   ")
    world.submit("head", approval, outcome="approve", clash_reason="Same landlord, two shops")
    row = vault_sql(
        "qsr",
        "select u.accepted_reason, a.id from app.unique_values u join app.users a"
        " on a.id = u.accepted_by where u.clash",
    )
    assert row == [("Same landlord, two shops", world.users["head"])]


# --- events --------------------------------------------------------------------------------------


def to_event(world: World) -> str:
    code = world.start()["code"]
    world.submit("asha", world.task("asha", code))
    world.submit("head", world.task("head", code), outcome="approve")
    with engine_client("qsr") as op:
        path, params = "event-subscription", {"eventName": "zm_signed"}
        pi = vault_sql("qsr", "select process_instance_id from app.cases where code = %s", code)
        eventually(
            lambda: [
                e
                for e in op.get(path, params=params).json()
                if op.get(f"process-instance/{e['processInstanceId']}").json()["businessKey"]
                == code
            ]
        )
        assert pi
    return code


def test_an_event_with_a_number_in_use_is_kept_for_review(world: World) -> None:
    one, two = to_event(world), to_event(world)

    async def deliver(ctx: ClientContext, code: str, value: str, who: str | None) -> Any:
        async with ctx.db.connect() as conn:
            case = (await tasks._cases_by_code(conn, [code]))[code]
        by = world.users["admin"]
        user = world.users[who] if who else None
        values = {"agreement_no": value}
        return await hooks.deliver(ctx, case, "signed", values, by, f"t:{uuid.uuid4()}", user)

    assert world.run(lambda ctx, _: deliver(ctx, one, "AG/1", None))
    with pytest.raises(uniques.UniqueRefused, match=f"Agreement number is already used by {one}"):
        world.run(lambda ctx, _: deliver(ctx, two, "ag 1", None))
    # by hand: the same refusal, on the field
    path, body = f"/app/cases/{two}/events/signed", {"values": {"agreement_no": "AG1"}}
    problem = world.call("admin", "POST", path, 422, json=body)
    assert problem["errors"][0]["path"].endswith("agreement_no")
    # nothing waits any more on the first: its own value stays, a new one isn't kept
    assert world.run(lambda ctx, _: deliver(ctx, one, "AG/2", None)) is None
    assert holds(one, "agreement") == [False]
    assert world.run(lambda ctx, _: deliver(ctx, two, "AG/2", None))


def test_an_event_waits_for_a_correction_to_end(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Greptile on #623: it came between the correction's check and its save, which then replaced
    the event's newer value unseen."""
    code = to_event(world)
    saving, moving = asyncio.Event(), reassign.moving

    async def race(ctx: ClientContext, _: Stack) -> list[Any]:
        waits = asyncio.Event()

        async def deliver() -> Any:
            async with ctx.db.connect() as conn:
                case = (await tasks._cases_by_code(conn, [code]))[code]
            by, source = world.users["admin"], f"t:{uuid.uuid4()}"
            return await hooks.deliver(ctx, case, "signed", {"city": "Event"}, by, source)

        async def slowly(*_: Any) -> None:  # the correction is with the engine
            saving.set()
            event = asyncio.create_task(waits.wait())
            await asyncio.wait({event, delivery}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
            event.cancel()

        def locks(ctx: ClientContext, case_id: uuid.UUID) -> Any:
            if saving.is_set():
                waits.set()
            return moving(ctx, case_id)

        async def after() -> Any:
            await asyncio.wait_for(saving.wait(), 20)
            return await deliver()

        monkeypatch.setattr(corrections, "_routing_names", lambda found: ["city"])
        monkeypatch.setattr(corrections, "_send", slowly)
        monkeypatch.setattr(reassign, "moving", locks)
        delivery = asyncio.create_task(after())
        body = corrections.CorrectionIn(value="Corrected", reason="Misspelt")
        correction = corrections.correct(ctx, uuid.uuid4(), "owner", code, "city", body)
        return await asyncio.gather(correction, delivery, return_exceptions=True)

    corrected, delivered = world.run(race)
    assert corrected.new == "Corrected" and isinstance(delivered, uuid.UUID), delivered
    values = vault_sql(
        "qsr",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'city' and v.value <> 'null' order by v.at, v.id",
        code,
    )
    assert values == [("Corrected",), ("Event",)]


# --- publishing a rule ---------------------------------------------------------------------------


def keep(world: World, rule: str, groups: list[list[str]]) -> Any:
    """The owner decides to publish with these clashes as they are."""

    async def go(ctx: ClientContext, _: Stack) -> Any:
        owner: Any = SimpleNamespace(owner_id=uuid.uuid4())
        body = uniques.UniqueDecisionIn(groups=groups)
        return await uniques.keep_unique_clashes(world.client_id, rule, body, ctx, owner)

    return world.run(go)


def test_publishing_over_clashes_waits_for_the_owner(world: World) -> None:
    world.publish([])
    one, two = world.start(ca_code="Z-1")["code"], world.start(ca_code="z1")["code"]
    with pytest.raises(UnprocessableContent) as e:
        world.publish([RULES[0]])
    assert e.value.errors and f"{one} and {two}" in e.value.errors[0].message

    [asked] = world.run(lambda ctx, _: uniques.listed(ctx))
    assert (asked.label, asked.groups, asked.decided) == ("CA code", [[one, two]], False)
    with pytest.raises(Conflict):
        keep(world, "launch.ca", [[one, "UQ-9999"]])
    [kept] = keep(world, "launch.ca", asked.groups)
    assert kept.decided
    # a clash nobody has seen asks again
    three = world.start(ca_code="Z 1")["code"]
    with pytest.raises(UnprocessableContent):
        world.publish([RULES[0]])
    keep(world, "launch.ca", [[one, two, three]])
    done = world.publish([RULES[0]])
    assert any("no other case can take it" in w for w in done.warnings)
    assert [holds(c, "ca") for c in (one, two, three)] == [
        [False],
        [True],
        [True],
    ]
    world.start(422, ca_code="Z1")
    # the first gives the value up: the others still hold it
    path = f"/app/cases/{one}/fields/ca_code/correct"
    world.call("admin", "POST", path, 200, json={"value": "Y1", "reason": "typo"})
    world.start(422, ca_code="Z1")


def test_a_removed_rule_binds_nothing(world: World) -> None:
    world.start(ca_code="Q1")
    world.publish([])
    assert vault_sql("qsr", "select count(*) from app.unique_values") == [(0,)]
    world.start(ca_code="Q1")


# --- writes and publishes that meet ---------------------------------------------------------------


def waiting(code: str, values: dict[str, Any]) -> uuid.UUID:
    """A submission of the case the engine hasn't answered yet, its values reserved."""
    sub = vault_sql(
        "qsr",
        "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
        ' release_version, "values", status, submitted_by, idempotency_key)'
        " select id, 'codes', gen_random_uuid()::text, 'codes', release_version, %s::jsonb,"
        " 'pending', created_by, gen_random_uuid()::text from app.cases where code = %s"
        " returning id",
        json.dumps(values),
        code,
    )[0][0]
    return uuid.UUID(str(sub))


def reserve(world: World, code: str, values: dict[str, Any]) -> uuid.UUID:
    sub = waiting(code, values)

    async def go(ctx: ClientContext, _: Stack) -> None:
        async with ctx.db.begin() as conn:
            case = (await tasks._cases_by_code(conn, [code]))[code]
            await uniques.claim(conn, case.id, values, waits=True)

    try:
        world.run(go)
    except uniques.Taken:
        vault_sql("qsr", "delete from app.submissions where id = %s", sub)
        raise
    return sub


def end(world: World, sub: uuid.UUID, how: str) -> None:
    if how == "commit":
        world.run(lambda ctx, _: tasks.commit(ctx, sub))
    else:
        world.run(lambda ctx, _: tasks._set_status(ctx, sub, "failed", "no"))


def place(world: World, address: str, city: str) -> str:
    code = world.start()["code"]
    end(world, reserve(world, code, {"address": address, "city": city}), "commit")
    return code


def test_steps_at_once_reserve_every_value_the_case_may_end_up_with(world: World) -> None:
    mine, _ = place(world, "A", "X"), place(world, "B", "X")
    city = reserve(world, mine, {"city": "Y"})
    # if the city's step then fails, the case would hold B, X: the other site's
    with pytest.raises(uniques.Taken):
        reserve(world, mine, {"address": "B"})
    end(world, city, "fail")
    assert holds(mine, "place") == [False]


@pytest.mark.parametrize("last", ["commit", "fail"])
def test_what_can_no_longer_happen_is_free_again(world: World, last: str) -> None:
    mine = place(world, "A", "X")
    city, address = reserve(world, mine, {"city": "Y"}), reserve(world, mine, {"address": "B"})
    assert holds(mine, "place") == [False] * 4  # A X, A Y, B X, B Y
    end(world, address, "commit")
    assert holds(mine, "place") == [False] * 2  # B X, B Y
    end(world, city, last)
    assert holds(mine, "place") == [False]
    other = world.start()["code"]
    now, gone = ("Y", "X") if last == "commit" else ("X", "Y")
    with pytest.raises(uniques.Taken):
        reserve(world, other, {"address": "B", "city": now})
    end(world, reserve(world, other, {"address": "B", "city": gone}), "commit")


@pytest.mark.parametrize("fails", [False, True])
def test_an_event_during_a_correction_leaves_what_it_reserved(
    world: World, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Greptile on #623: the corrected value is reserved, the engine is being told and nothing is
    saved yet. The case's other writers settle meanwhile, and another site asks for the value."""
    one, two = world.start(ca_code="C1")["code"], world.start()["code"]
    send = corrections._send

    async def meanwhile(ctx: ClientContext, *args: Any) -> None:
        async with Stack() as stack:
            other = await stack.ctx(world.slug)
            async with other.db.begin() as conn:
                case = (await tasks._cases_by_code(conn, [one]))[one]
                await uniques.settle(conn, case.id)
        assert holds(one, "ca") == [False] * 2  # C1 still, and C2
        with pytest.raises(uniques.Taken):
            await asyncio.to_thread(reserve, world, two, {"ca_code": "C2"})
        if fails:
            raise RuntimeError("engine down")
        await send(ctx, *args)

    async def correct(ctx: ClientContext, _: Stack) -> Any:
        body = corrections.CorrectionIn(value="C2", reason="typo")
        who = world.users["admin"]
        return await corrections.correct(ctx, who, "client", one, "ca_code", body)

    with monkeypatch.context() as mp:
        mp.setattr(corrections, "_send", meanwhile)
        mp.setattr(tasks, "routing_values", lambda *_, **__: {"ca_code": "C2"})
        if fails:
            with pytest.raises(RuntimeError):
                world.run(correct)
        else:
            world.run(correct)
    assert holds(one, "ca") == [False]
    world.start(201 if fails else 422, ca_code="C2")


@pytest.mark.parametrize("lands", [True, False])
def test_a_value_stays_taken_while_its_cancelled_submission_may_still_land(
    world: World, monkeypatch: pytest.MonkeyPatch, lands: bool
) -> None:
    """Greptile on #623: the engine never answered, and the step was handed on. Another case can't
    take the value until the step ends: with that submission, or without it."""
    late: list[tuple[str, dict[str, Any]]] = []

    async def queued(_self: Any, task_id: str, values: dict[str, Any]) -> None:
        late.append((task_id, values))
        raise OperatonError("complete", None, None)

    code, other = world.start()["code"], world.start()["code"]
    task, theirs = world.task("asha", code), world.task("asha", other)
    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "complete", queued)
        world.submit("asha", task, 503, values={"ca_code": "CA-900"})
    world.call("asha", "POST", f"/app/tasks/{task}/unclaim", 200)
    problem = world.submit("asha", theirs, 422, values={"ca_code": "ca 900"})
    assert problem["errors"][0]["message"] == f"CA code is already used by {code}"

    if lands:
        world.run(lambda ctx, _: ctx.operaton.complete(*late[0]))
        world.run(lambda ctx, _: tasks.reconcile(ctx, older_than=0))
        world.submit("asha", theirs, 422, values={"ca_code": "ca 900"})
        assert holds(code, "ca") == [False]
    else:  # whoever has the step now gives another
        world.submit("ravi", task, values={"ca_code": "CA-901"})
        world.submit("asha", theirs, values={"ca_code": "ca 900"})
        assert (holds(code, "ca"), holds(other, "ca")) == ([False], [False])


def test_a_step_handed_on_again_and_again_can_still_be_submitted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Greptile on #614: the fifth was refused, and only submitting ends the four before it."""

    async def lost(*_: Any) -> None:
        raise OperatonError("complete", None, None)

    code, other = world.start()["code"], world.start()["code"]
    task = world.task("asha", code)
    for n in range(5):
        with monkeypatch.context() as mp:
            mp.setattr(OperatonClient, "complete", lost)
            world.submit("asha", task, 503, values={"ca_code": f"CA-70{n}"})
        world.call("asha", "POST", f"/app/tasks/{task}/unclaim", 200)
    world.start(422, ca_code="CA-703")  # each may still land
    world.submit("asha", task, values={"ca_code": "CA-709"})
    assert holds(code, "ca") == [False]
    world.submit("asha", world.task("asha", other), values={"ca_code": "CA-703"})


def test_a_publish_keeps_what_a_waiting_step_reserved(world: World) -> None:
    code = world.start()["code"]
    sub = reserve(world, code, {"ca_code": "P1"})
    world.publish([RULES[0] | {"counts": ["open", "completed"]}])
    world.start(422, ca_code="p-1")
    end(world, sub, "commit")
    assert holds(code, "ca") == [False]


def test_a_publish_keeps_which_approval_accepted_a_clash(world: World) -> None:
    """The engine then refuses that approval: the next approver is asked for a reason again."""
    one, two = world.start()["code"], world.start()["code"]
    end(world, reserve(world, one, {"gstin": "29ABC"}), "commit")
    end(world, reserve(world, two, {"gstin": "29ABC"}), "commit")
    approval = waiting(two, {})

    async def accept(ctx: ClientContext, _: Stack) -> None:
        async with ctx.db.begin() as conn:
            ids = [r[0] for r in await conn.execute(text("select id from app.unique_values"))]
            await uniques.accept(conn, ids, world.users["head"], "Two shops", approval)

    world.run(accept)
    [rule] = [r for r in RULES if r["key"] == "gstin"]
    counts = [rule | {"counts": ["open", "completed"]}]
    with pytest.raises(UnprocessableContent):
        world.publish(counts)
    keep(world, "launch.gstin", [[one, two]])
    world.publish(counts)
    accepted = "select count(*) from app.unique_values where accepted_at is not null"
    assert vault_sql("qsr", accepted) == [(2,)]
    end(world, approval, "fail")
    assert vault_sql("qsr", accepted) == [(0,)]


def test_a_rule_published_while_a_step_is_submitted_binds_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.publish([])
    world.start(ca_code="S1")
    code = world.start()["code"]
    task = world.task("asha", code)
    real = tasks.refuse_self_approval

    async def then_publish(*a: Any, **k: Any) -> None:
        await real(*a, **k)
        await asyncio.to_thread(world.publish, [RULES[0]])

    with monkeypatch.context() as mp:
        mp.setattr(tasks, "refuse_self_approval", then_publish)
        world.submit("asha", task, 422, values={"ca_code": "s 1"})
    assert holds(code, "ca") == []


def test_a_clash_made_while_the_release_is_deployed_asks_the_owner(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zm_api import sandbox

    world.publish([])
    world.start(ca_code="T1")
    made = []

    async def then_start(*_: Any, **__: Any) -> list[Any]:
        if not made:
            made.append(await asyncio.to_thread(world.start, ca_code="T-1"))
        return []

    live = "select max(version) from app.releases where active"
    before = vault_sql("qsr", live)
    with monkeypatch.context() as mp:
        mp.setattr(sandbox, "check_release", then_start)
        with pytest.raises(UnprocessableContent) as e:
            world.publish([RULES[0]])
    assert e.value.errors and "CA code" in e.value.errors[0].message
    assert vault_sql("qsr", live) == before
    vault_sql("qsr", "delete from app.cases where code = %s", made[0]["code"])
    assert world.publish([RULES[0]]).version > before[0][0]


def test_a_closed_case_is_reopened_with_its_value_unless_another_took_it(world: World) -> None:
    world.publish([{"key": "ca", "fields": ["ca_code"], "counts": ["open", "completed"]}])

    def closed(ca: str) -> str:
        code = world.start(ca_code=ca)["code"]
        world.submit("asha", world.task("asha", code), values={"ca_code": ca})
        world.submit("head", world.task("head", code), outcome="reject", comment="No")
        assert eventually(
            lambda: world.call("admin", "GET", f"/app/cases/{code}", 200)["status"] == "rejected"
        )
        return code

    def reopen(code: str, status: int) -> Any:
        body = {"action": "reopen", "stage": "bd", "reason": "Closed by mistake"}
        return world.call("admin", "POST", f"/app/cases/{code}/repair", status, json=body)

    code = closed("R1")
    reopen(code, 200)
    assert holds(code, "ca") == [False]
    world.start(422, ca_code="R1")
    code = closed("R2")
    taker = world.start(ca_code="r2")["code"]
    assert taker in str(reopen(code, 422))


# --- issue 482: the CA code as the business code ------------------------------------------------


def test_the_business_code_finds_the_case_and_shows_beside_its_code(world: World) -> None:
    """The acceptance criteria: an event with CA code CA-101 reaches the case, and while the field
    is empty the case code is used. The setting alone makes a new release."""
    doc = workflow()
    doc["flows"][0]["case_code"]["field"] = "ca_code"
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    world.run(lambda ctx, stack: publish(ctx, stack.registry.engine(), None))
    cache_clear()
    try:
        code, other = world.start(ca_code="CA-101")["code"], world.start()["code"]

        async def named(ctx: ClientContext, given: str) -> str | None:
            async with ctx.db.connect() as conn:
                case, _ = await hooks._named(conn, given, "signed")
            return None if case is None else case.code

        for given, want in (("CA-101", code), ("ca 101", code), (other, other), ("CA-9", None)):
            assert world.run(lambda ctx, _, g=given: named(ctx, g)) == want
        assert world.call("asha", "GET", "/app/cases/CA-101", 200)["code"] == code
        world.call("asha", "GET", "/app/cases/CA-9", 404)
        listed = world.call("asha", "GET", "/app/cases", 200)
        assert {c["code"]: c["business_code"] for c in listed} == {code: "CA-101", other: None}
        world.task("asha", code)
        world.task("asha", other)
        inbox = world.call("asha", "GET", "/app/tasks", 200)
        assert {t["case_code"]: t["business_code"] for t in inbox} == {code: "CA-101", other: None}
        # filled in by a step: from then on it names the case
        world.submit("asha", world.task("asha", other), values={"ca_code": "CA-9"})
        assert world.call("asha", "GET", "/app/cases/CA-9", 200)["code"] == other
    finally:
        world.publish(RULES)
        cache_clear()


def test_a_business_code_two_cases_kept_names_neither(world: World) -> None:
    """Shrey on #648: the owner published over the clash, so the code may mean either case."""
    world.publish([])
    one, two = world.start(ca_code="CA-101")["code"], world.start(ca_code="ca 101")["code"]
    doc = workflow([RULES[0]])
    doc["flows"][0]["case_code"]["field"] = "ca_code"
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    keep(world, "launch.ca", [[one, two]])
    world.run(lambda ctx, stack: publish(ctx, stack.registry.engine(), None))
    cache_clear()
    try:

        async def named(ctx: ClientContext) -> tuple[Any, str]:
            async with ctx.db.connect() as conn:
                return await hooks._named(conn, "CA-101", "signed")

        assert world.run(lambda ctx, _: named(ctx)) == (None, hooks.SEVERAL)
        found = world.call("asha", "GET", "/app/cases/CA-101", 404)
        assert one in found["detail"] and two in found["detail"]
        found = world.call("asha", "GET", "/app/case-code?code=CA%2F101", 404)
        assert one in found["detail"]  # as the rule reads it, CA/101 is CA-101
        assert world.call("asha", "GET", f"/app/case-code?code={two}", 200) == {"code": two}
    finally:
        world.publish(RULES)
        cache_clear()
