"""Junk and deleting for good (#556) against a real database and engine: `pytest -m integration`.

qsr runs `launch` (Checks, with a rule table, then Legal), `parent`, whose step opens a launch and
waits for it, and `audit`, whose form picks a launch. `boss` is a client admin, `gail` and `vic`
hold the role that may delete where a test says so. A deleted case carries MARKER, and `traces`
looks for it and for the code in every table of the vault, the engine's too.
"""

import argparse
import asyncio
import contextvars
import dataclasses
import json
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from zm_api import cases, endings, files, imports, junk, kpis, uniques
from zm_api.errors import Conflict
from zm_api.main import create_app
from zm_api.operaton import OperatonError
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users
from zm_worker import external_tasks, reconcile, relay

from .conftest import eventually, with_flow_pages
from .test_archive_integration import seen
from .test_close_case_integration import World, clear, flow, step
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "closing.test"  # `clear` empties it
USERS = {"asha": 1, "boss": 2, "gail": 2, "vic": 2}
MARKER = "Zanzibar-Quay"
WHY = {"reason": "Opened twice by mistake"}
GOOD: dict[str, Any] = {"delete": {"who": [{"role": "shredder"}]}}
NOT_THEM = {"who": [{"role": "other"}]}


def workflow(scope: str = "all", **controls: Any) -> dict[str, Any]:
    checks = [step("visit"), {"id": "route", "name": "Route", "rule": "size"}, step("measure")]
    launch = flow(
        "launch",
        [
            {"key": "checks", "tasks": checks},
            {"key": "legal", "after": ["checks"], "tasks": [step("sign")]},
        ],
        "JK-{seq:4}",
    )
    launch["unique"] = [
        {"key": "site", "fields": ["site_name"], "counts": ["open", "completed", "archived"]}
    ]
    launch["controls"] = {"archive": {"open": True}, **controls}
    opens = {"id": "child", "name": "Child", "start_case": {"flow": "launch", "wait": True}}
    opens["start_case"]["map"] = {"site_name": "site_name", "cost": "cost"}
    parent = flow("parent", [{"key": "wait", "tasks": [opens, step("after")]}], "PA-{seq:4}")
    audit = flow("audit", [{"key": "look", "tasks": [step("walk")]}], "AU-{seq:4}")
    audit["start"]["form"] = "audit"
    form = lambda *f: {  # noqa: E731
        "sections": [{"key": "s", "title": "Site", "rows": [[{"field": x}] for x in f]}]
    }
    site = {
        "type": "lookup",
        "label": "Site",
        "source": {"flow": "launch"},
        "show": ["site_name"],
    }
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {
                "departments": [
                    {
                        "key": "bd",
                        "name": "BD",
                        "levels": [
                            {"n": 1, "name": "Exec"},
                            {"n": 2, "name": "Head", "scope": scope},
                        ],
                    }
                ],
                "roles": [
                    {"key": "shredder", "name": "Shredder"},
                    {"key": "other", "name": "Other"},
                ],
            },
            "flows": [launch, parent, audit],
            "fields": {
                "site_name": {"type": "text", "label": "Site name", "required": True},
                "cost": {"type": "number", "label": "Cost", "required": True},
                "site": site,
            },
            "forms": {"start": form("site_name", "cost"), "audit": form("site")},
            "rules": {
                "size": {
                    "name": "Size",
                    "inputs": ["cost"],
                    "outputs": [{"key": "kind", "type": "text"}],
                    "rows": [{"when": [{"op": "any"}], "then": {"kind": "small"}}],
                }
            },
            "kpis": [
                {
                    "key": "done",
                    "label": "Signed",
                    "type": "count",
                    "to": "legal",
                    "flow": "launch",
                    "scope": "client",
                }
            ],
        }
    )


class Bucket:
    """Storage as the worker uses it, in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, datetime] = {}

    async def list_objects(self, prefix: str) -> list[tuple[str, datetime]]:
        return [(k, at) for k, at in self.objects.items() if k.startswith(prefix)]

    async def delete_many(self, keys: list[str]) -> int:
        return len([self.objects.pop(k) for k in keys if k in self.objects])

    async def aclose(self) -> None:
        pass


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def bucket() -> Bucket:
    return Bucket()


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        wipe()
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
        vault_sql("qsr", "update app.users set is_client_admin = true where id = %s", users["boss"])
        for u in ("gail", "vic"):
            vault_sql(
                "qsr",
                "insert into app.role_holders (user_id, role) values (%s, 'shredder')",
                users[u],
            )
        owner = asyncio.run(
            platform_sql(
                "insert into platform.owners (email, name, password_hash)"
                " values (:e, 'Owner', 'x') returning id",
                e=f"{uuid.uuid4().hex}@{DOMAIN}",
            )
        )[0]["id"]
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, client_id, users, owner)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            asyncio.run(platform_sql("delete from platform.owners where id = :i", i=owner))
            wipe()
            clear()
            cache_clear()
            with engine_client("qsr") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def wipe() -> None:
    for table in ("cases", "case_deletions", "deleted_counts", "imports", "events_inbox"):
        vault_sql("qsr", f"delete from app.{table}")


@pytest.fixture(autouse=True)
def fresh(world: World) -> Iterator[None]:
    yield
    wipe()
    with engine_client("qsr") as op:
        for i in op.get("process-instance", params={"rootProcessInstances": "true"}).json():
            op.delete(f"process-instance/{i['id']}")
        for i in op.get("history/process-instance", params={"finished": "true"}).json():
            op.delete(f"history/process-instance/{i['id']}")


def live(world: World, **controls: Any) -> None:
    doc = json.dumps(workflow(**controls))
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", doc)
    world.call("owner", "POST", "/publish", json={})


def start(world: World, name: str, flow_key: str = "launch") -> str:
    body = {"flow": flow_key, "values": {"site_name": name, "cost": 5}}
    return world.call("asha", "POST", "/app/cases", 201, json=body)["code"]


def finish(world: World, code: str) -> None:
    for name in ("Visit", "Measure", "Sign"):
        world.submit(code, name)
    assert eventually(lambda: world.detail(code)["status"] == "completed")


def into_junk(world: World, code: str) -> None:
    world.call("boss", "POST", f"/app/cases/{code}/archive", json=WHY)
    world.call("boss", "POST", f"/app/cases/{code}/junk", json=WHY)


def junked(world: World, name: str = MARKER) -> str:
    code = start(world, name)
    into_junk(world, code)
    return code


def ask(world: World, code: str, user: str = "gail", status: int = 200, typed: str = "") -> Any:
    body = {**WHY, "code": typed or code}
    return world.call(user, "POST", f"/app/cases/{code}/junk/delete", status, json=body)


def agree(world: World, code: str, user: str = "vic", status: int = 200) -> Any:
    body = {"code": code}
    return world.call(user, "POST", f"/app/cases/{code}/junk/agree", status, json=body)


def remove(world: World, code: str) -> None:
    """Gail asks, Vic agrees."""
    assert ask(world, code) == {"code": code, "state": "asked"}
    assert agree(world, code) == {"code": code, "state": "deleting"}


async def in_vault(world: World, bucket: Any, run: Any) -> Any:
    async with Stack() as stack:
        ctx = dataclasses.replace(await stack.ctx(world.slug), storage=bucket)
        return await run(ctx)


def carry_on(world: World, bucket: Any) -> Any:
    return dict(asyncio.run(in_vault(world, bucket, junk.carry_on)))


def case_id(code: str) -> Any:
    return vault_sql("qsr", "select id from app.cases where code = %s", code)[0][0]


def traces(*needles: str) -> dict[str, int]:
    """Table → its rows that hold one of the needles, in any column, bytes included."""
    found = {}
    tables = vault_sql(
        "qsr",
        "select c.table_schema, c.table_name, array_agg(c.column_name::text)"
        " filter (where c.data_type = 'bytea') from information_schema.columns c"
        " join information_schema.tables t using (table_schema, table_name)"
        " where c.table_schema in ('app', 'operaton') and t.table_type = 'BASE TABLE'"
        " group by 1, 2",
    )
    assert len(tables) > 90
    for schema, table, binary in tables:
        cols = ["x::text"] + [f"encode(x.{b}, 'escape')" for b in binary or []]
        test = " or ".join(f"{c} like %s" for c in cols for _ in needles)
        args = [f"%{n}%" for _ in cols for n in needles]
        [[n]] = vault_sql("qsr", f"select count(*) from {schema}.{table} x where {test}", *args)
        if n:
            found[f"{schema}.{table}"] = n
    return found


def add_file(world: World, bucket: Bucket, code: str, key: str, version: int, **more: Any) -> None:
    bucket.objects[key] = datetime.now(UTC)
    vault_sql(
        "qsr",
        "insert into app.files (case_id, flow_key, task_def_key, field, key, name, size_bytes,"
        " sha256, version, status, uploaded_by, confirmed_at) values (%s, 'launch', 'visit',"
        " 'doc', %s, %s, 3, %s, %s, 'confirmed', %s, now())",
        case_id(code),
        key,
        f"{MARKER}.pdf",
        "0" * 64,
        version,
        world.users["asha"],
    )


def lived_in(world: World, bucket: Bucket) -> str:
    """A case with a bit of everything: closed and repaired (a note in the engine), corrected,
    commented, picked by another case, with files, notifications, an import row and events."""
    code = start(world, MARKER)
    who = world.users["asha"]
    world.submit(code, "Visit")
    assert eventually(lambda: world.names(code)) == ["Measure"]
    body = {"action": "move", "stage": "legal", "reason": f"{MARKER} was checked"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=body)
    assert eventually(lambda: world.names(code)) == ["Sign"]
    world.close(code)
    body = {"action": "reopen", "stage": "checks", "reason": f"{MARKER} is back"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=body)
    finish(world, code)
    said = {"body": f"See {MARKER}"}
    world.call("asha", "POST", f"/app/cases/{code}/comments", 201, json=said)
    fixed = {"value": f"{MARKER} Two", "reason": "Typo"}
    world.call("owner", "POST", f"/cases/{code}/fields/site_name/correct", json=fixed)
    add_file(world, bucket, code, f"cases/{code}/doc/1", 1)
    add_file(world, bucket, code, f"cases/{code}/doc/2", 2)
    add_file(world, bucket, code, "start/9f/plan", 3)  # one sent with the start form
    bucket.objects[f"cases/{code}/doc/lost"] = datetime.now(UTC)  # with no row
    cid = case_id(code)
    [[event_id]] = vault_sql(
        "qsr",
        "insert into app.events (kind, case_id, payload, dedupe) values ('custom', %s, %s, %s)"
        " returning id",
        cid,
        json.dumps({"name": MARKER}),
        code,
    )
    vault_sql(
        "qsr",
        "insert into app.notifications (event_id, user_id, channel, case_id, title, link)"
        " values (%s, %s, 'email', %s, %s, %s)",
        *(event_id, who, cid, f"{code} {MARKER}", f"/app/cases/{code}"),
    )
    rows = [{"ID": "S-1", "Site": "Kept"}, {"ID": "S-2", "Site": MARKER, " row": 7}]  # 744
    [[batch]] = vault_sql(
        "qsr",
        "insert into app.imports (kind, target, file_name, headers, sheet_rows, mapping, status,"
        " total, position, errors, created_by) values ('cases', 'launch', 'x.xlsx',"
        ' \'["ID", "Site"]\', %s, \'{"id_column": "ID"}\', \'done\', 2, 2, %s, %s) returning id',
        *(json.dumps(rows), json.dumps(["Row 2: no", f"Row 7: {MARKER}"]), who),
    )
    vault_sql(
        "qsr",
        "update app.cases set imported_ref = 'S-2', import_id = %s where id = %s",
        *(batch, cid),
    )
    vault_sql(
        "qsr",
        "insert into app.events_inbox (event_key, delivery_id, case_code, payload, status, reason)"
        " values ('paid', 'a', null, %s, 'unmatched', 'x')",
        json.dumps({"ref": [code], "site": MARKER}),
    )
    return code


def test_a_deleted_case_leaves_one_line_and_nothing_else(world: World, bucket: Bucket) -> None:
    live(world, **GOOD)
    code = lived_in(world, bucket)
    pick = {
        "flow": "audit",
        "values": {"site": {"source": "flow:launch", "id": code, "label": "x"}},
    }
    other = world.call("asha", "POST", "/app/cases", 201, json=pick)["code"]
    assert MARKER in json.dumps(world.detail(other))
    into_junk(world, code)
    with_it = traces(code, MARKER)
    for table in ("act_hi_procinst", "act_hi_op_log"):
        assert f"operaton.{table}" in with_it
    assert {"app.cases", "app.files", "app.comments", "app.imports"} <= set(with_it)
    copied = lambda: asyncio.run(  # noqa: E731
        platform_sql(
            "select (select count(*) from wh.cases where client_id = :c and case_id = :i)"
            " + (select count(*) from wh.tasks where client_id = :c and case_id = :i) as n",
            c=world.client_id,
            i=cid,
        )
    )[0]["n"]
    cid = case_id(code)
    asyncio.run(relay.relay_all(full=True))
    assert copied() > 1
    decided = "select count(*) from operaton.act_hi_decinst"
    assert vault_sql("qsr", decided)[0][0]

    found = world.call("gail", "GET", f"/app/cases/{code}/junk/delete")
    assert (found["files"], found["comments"]) == (3, 1) and found["steps"] >= 4
    remove(world, code)
    [row] = world.call("gail", "GET", "/app/junk/deleted")
    assert (row["code"], row["state"], row["by_name"]) == (code, "deleting", "Gail")

    assert carry_on(world, bucket) == {"deleted": 1}
    # what is left: the line, and the other case's pick, which is the code alone
    assert traces(MARKER) == {}
    left = traces(code)
    assert set(left) <= {"app.case_deletions", "app.case_values", "app.submissions"}, left
    assert left["app.case_deletions"] == 1
    assert vault_sql("qsr", decided)[0][0] == 0
    assert bucket.objects == {}
    [(rows, errors)] = vault_sql("qsr", "select sheet_rows, errors from app.imports")
    assert rows == [{"ID": "S-1", "Site": "Kept"}, {" row": 7}] and errors == ["Row 2: no"]
    [line] = vault_sql("qsr", "select to_jsonb(d) - 'id' - 'at' from app.case_deletions d")
    assert line[0] == {
        "code": code,
        "flow_key": "launch",
        "reason": WHY["reason"],
        "by_user": str(world.users["gail"]),
        "agreed_by": str(world.users["vic"]),
        "state": "done",
        **dict.fromkeys(("case_id", "instances", "error")),
    }
    [row] = world.call("boss", "GET", "/app/junk/deleted")
    assert (row["state"], row["reason"], row["agreed_by_name"]) == ("done", WHY["reason"], "Vic")
    assert world.call("asha", "GET", "/app/junk/deleted") == []
    world.call("boss", "GET", f"/app/cases/{code}", 404)
    kpis._CACHE.clear()
    [done] = world.call("boss", "GET", "/app/kpis")
    assert done["value"] == 1  # the client's own view still counts it
    [[at]] = vault_sql("qsr", "select at from app.deleted_counts where stage = 'legal'")
    assert timedelta(0) <= datetime.now(UTC) - at < timedelta(minutes=20)
    world.detail(other)  # the case that picked it still opens
    asyncio.run(relay.relay_all())
    assert copied() > 1
    asyncio.run(relay.relay_all(full=True))  # the warehouse's, at the daily full pass
    assert copied() == 0
    # its unique value is free, and no code is given twice
    assert start(world, f"{MARKER} Two") != code


def test_its_unique_value_is_free_only_once_it_is_gone(world: World, bucket: Bucket) -> None:
    live(world, **GOOD)
    code = junked(world)
    body = {"flow": "launch", "values": {"site_name": MARKER, "cost": 5}}
    world.call("asha", "POST", "/app/cases", 422, json=body)
    remove(world, code)
    world.call("asha", "POST", "/app/cases", 422, json=body)
    assert carry_on(world, bucket) == {"deleted": 1}
    world.call("asha", "POST", "/app/cases", 201, json=body)


def test_a_publish_keeps_the_unique_value_of_a_case_being_deleted(
    world: World, bucket: Bucket
) -> None:
    """A changed rule makes every reservation again: that case's too, until its row goes."""
    live(world, **GOOD)
    code = junked(world)
    remove(world, code)
    doc = workflow(**GOOD)
    doc["flows"][0]["unique"][0]["counts"] = ["open", "archived"]
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    world.call("owner", "POST", "/publish", json={})
    body = {"flow": "launch", "values": {"site_name": MARKER, "cost": 5}}
    world.call("asha", "POST", "/app/cases", 422, json=body)
    assert carry_on(world, bucket) == {"deleted": 1}
    world.call("asha", "POST", "/app/cases", 201, json=body)


@pytest.mark.parametrize(("ended", "status"), [("completed", 422), ("open", 201)])
def test_a_case_being_deleted_holds_the_values_it_held_before(
    world: World, bucket: Bucket, ended: str, status: int
) -> None:
    """Its history goes first, and without it a completed case would read as open."""

    def publish(*counts: str) -> Any:
        doc = workflow(**GOOD)
        doc["flows"][0]["unique"][0]["counts"] = counts
        vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
        return world.call("owner", "POST", "/publish", json={})

    publish(ended, "archived")
    code = start(world, MARKER)
    finish(world, code)
    into_junk(world, code)
    remove(world, code)
    cid = case_id(code)
    asyncio.run(in_vault(world, bucket, lambda ctx: junk._erase_engine(ctx, cid, code)))
    body = {"flow": "launch", "values": {"site_name": MARKER, "cost": 5}}
    world.call("asha", "POST", "/app/cases", status, json=body)
    # a changed rule finds no clash with it either: nobody could settle one
    assert "more than one case" not in json.dumps(publish("open", "completed", "archived"))
    world.call("asha", "POST", "/app/cases", 422, json=body)
    assert carry_on(world, bucket) == {"deleted": 1}


async def until_it_waits(running: "asyncio.Task[Any]") -> None:
    """Until `running` waits for a lock another transaction holds, or is over."""
    for _ in range(100):
        await asyncio.sleep(0.05)
        if running.done() or vault_sql("qsr", "select 1 from pg_locks where not granted limit 1"):
            return
    raise AssertionError("it neither waits nor ends")


def test_an_agreement_during_a_publish_that_changes_the_rule_waits_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archiving leaves the value a rule doesn't count any more: both would remove it."""
    doc = workflow(**GOOD)
    doc["flows"][0]["unique"][0]["counts"] = ["open"]
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    world.call("owner", "POST", "/publish", json={})
    code = junked(world)
    ask(world, code)
    assert vault_sql("qsr", "select count(*) from app.unique_values") == [(1,)]
    doc["flows"][0]["unique"][0]["counts"] = ["open", "completed"]
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    lapse = junk.lapse

    async def run(ctx: Any) -> Any:
        agreeing: list[asyncio.Task[Any]] = []

        async def late(conn: Any) -> None:  # the publish has removed the values by now
            body = junk.AgreeIn(code=code)
            agree = junk.agree(ctx, world.users["vic"], code, body)
            # another person's request, so it holds none of the publish's connections
            agreeing.append(asyncio.create_task(agree, context=contextvars.Context()))
            await until_it_waits(agreeing[0])
            await lapse(conn)

        monkeypatch.setattr(junk, "lapse", late)
        async with Stack() as stack:
            await publish(ctx, stack.registry.engine(), None)
        return await agreeing[0]

    assert asyncio.run(in_vault(world, None, run)).state == "deleting"


def test_a_case_that_goes_during_a_publish_that_changes_the_rule_waits_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the publish makes a reservation for a case that is gone."""
    live(world, **GOOD)
    code = junked(world)
    remove(world, code)
    cid = case_id(code)
    old, new = workflow(**GOOD), workflow(**GOOD)
    new["flows"][0]["unique"][0]["counts"] = ["open", "archived"]
    scan = uniques.scan

    async def run(ctx: Any) -> None:
        going: list[asyncio.Task[Any]] = []

        async def erase() -> None:
            async with ctx.db.begin() as conn:
                await junk._erase_rows(conn, cid, code)

        async def then_goes(*args: Any) -> Any:
            found = await scan(*args)
            going.append(asyncio.create_task(erase()))
            await until_it_waits(going[0])
            return found

        monkeypatch.setattr(uniques, "scan", then_goes)
        async with ctx.db.begin() as conn:
            await uniques.apply(ctx, conn, old, new)
        await going[0]

    asyncio.run(in_vault(world, None, run))
    assert vault_sql("qsr", "select count(*) from app.cases") == [(0,)]


def test_a_report_read_as_a_deletion_begins_counts_the_case_once(world: World) -> None:
    live(world, **GOOD)
    code = start(world, MARKER)
    finish(world, code)
    into_junk(world, code)
    ask(world, code)

    async def read(ctx: Any) -> int:
        async with ctx.db.connect() as conn:

            async def execute(statement: Any, *args: Any) -> Any:
                found = await conn.execute(statement, *args)
                if "wh_v2_stages" in str(statement):  # Vic agrees between the two reads
                    async with ctx.db.begin() as other:
                        case = await junk._junked(other, code)
                        await junk._begin(other, case, world.users["vic"], "completed")
                return found

            facts = await kpis.load_facts(cast(Any, SimpleNamespace(execute=execute)))
        signed = [r for r in facts.runs if r.stage == "legal" and r.end_state == "completed"]
        return len(signed) + sum(d.n for d in facts.deleted if d.stage == "legal")

    vault_sql("qsr", "delete from app.deleted_counts")
    assert asyncio.run(in_vault(world, None, read)) == 1


def test_an_upload_confirmed_as_its_case_is_deleted_is_refused_once(
    world: World, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is written to the case, so it stays pending: that isn't another confirm's work."""
    live(world, **GOOD)
    code = junked(world)
    add_file(world, bucket, code, f"cases/{code}/late", 1)
    vault_sql("qsr", "update app.files set status = 'pending', version = null, confirmed_at = null")
    remove(world, code)
    [(file_id,)] = vault_sql("qsr", "select id from app.files")
    read: list[str] = []

    @asynccontextmanager
    async def stored(key: str) -> AsyncIterator[Any]:
        read.append(key)
        assert len(read) < 5, "it goes on for ever"
        yield SimpleNamespace(chunks=None, content_type="application/pdf")

    async def measure(*_: Any) -> Any:
        return SimpleNamespace(sha256="0" * 64)

    monkeypatch.setattr(files, "measure", measure)
    monkeypatch.setattr(files, "content_error", lambda *_: None)
    store = SimpleNamespace(read=stored)
    confirm = lambda ctx: files.confirm(ctx, world.users["asha"], file_id)  # noqa: E731
    with pytest.raises(Conflict, match="being deleted"):
        asyncio.run(in_vault(world, store, confirm))
    assert len(read) == 1


def test_who_may(world: World, bucket: Bucket) -> None:
    live(world)  # nothing said: client admins fill Junk, nobody deletes
    code = start(world, MARKER)
    world.call("boss", "POST", f"/app/cases/{code}/junk", 409, json=WHY)  # archived ones only
    world.call("boss", "POST", f"/app/cases/{code}/archive", json=WHY)
    [row] = world.call("boss", "GET", "/app/archive")
    assert row["can_junk"]
    world.call("asha", "POST", f"/app/cases/{code}/junk", 403, json=WHY)
    world.call("boss", "POST", f"/app/cases/{code}/junk", json=WHY)
    assert world.call("boss", "GET", "/app/archive") == []
    [row] = world.call("boss", "GET", "/app/junk")
    assert (row["can_take_out"], row["can_delete"], row["reason"]) == (True, False, WHY["reason"])
    for user in ("boss", "asha", "gail"):
        ask(world, code, user, 403)
        world.call(user, "GET", f"/app/cases/{code}/junk/delete", 403)
        world.call(user, "POST", f"/app/cases/{code}/junk/agree", 403, json={"code": code})
        ask(world, "JK-9999", user, 404)
    world.call("boss", "POST", f"/app/cases/{code}/restore", 409, json={})  # not past Junk

    live(world, **GOOD)  # the client admin still may not
    ask(world, code, "boss", 403)
    assert world.call("gail", "GET", "/app/ui")["archive"] is True
    [row] = world.call("gail", "GET", "/app/junk")
    assert (row["can_take_out"], row["can_delete"]) == (False, True)
    ask(world, code, "gail", 422, typed="JK-0000")
    # out of the person's reach: 404, not 403
    live(world, scope="own", **GOOD)
    ask(world, code, "gail", 404)
    ask(world, code, "asha", 403)  # it is hers, but the flow doesn't name her
    live(world, **GOOD)
    world.call("boss", "POST", f"/app/cases/{code}/junk/restore", json={})
    ask(world, code, "gail", 409)  # not in Junk any more
    world.call("boss", "POST", f"/app/cases/{code}/restore", json={})
    assert eventually(lambda: world.names(code)) == ["Visit"]  # as it was
    kinds = [e["kind"] for e in world.detail(code)["events"]]
    assert kinds.count("junked") == kinds.count("unjunked") == 1


def test_a_client_admin_cant_make_themselves_one_who_deletes(world: World) -> None:
    """Review of #587: by a role or by a level; what they hold otherwise stays theirs to change."""
    level = {"department": "bd", "level": 1}
    who = [{"role": "shredder"}, level]
    live(world, delete={"who": who})
    code = junked(world)
    me, vic = (f"/app/admin/users/{world.users[u]}" for u in ("boss", "vic"))
    world.call("boss", "PATCH", me, 403, json={"roles": ["shredder"]})
    world.call("boss", "PATCH", me, 403, json={"memberships": [{**level, "scope": "own"}]})
    ask(world, code, "boss", 403)
    world.call("boss", "PATCH", me, json={"roles": ["other"]})
    world.call("boss", "PATCH", me, json={"roles": []})
    world.call("boss", "PATCH", vic, json={"roles": []})
    ask(world, code, "vic", 403)
    world.call("boss", "PATCH", vic, json={"roles": ["shredder"]})  # someone else's: logged
    ask(world, code, "vic")


def test_a_dropped_flows_releases_each_name_their_own(world: World) -> None:
    """Holding the role one release names is no way to the role another one does."""
    for who, name in ((GOOD, "One"), ({"delete": NOT_THEM}, "Two")):
        live(world, **who)
        code = start(world, name)
        finish(world, code)
        into_junk(world, code)
    renamed = json.dumps(workflow()).replace('"launch"', '"relaunch"')
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", renamed)
    world.call("owner", "POST", "/publish", json={})
    boss = world.users["boss"]
    vault_sql("qsr", "insert into app.role_holders (user_id, role) values (%s, 'shredder')", boss)
    me, both = f"/app/admin/users/{boss}", ["shredder", "other"]
    try:
        world.call("boss", "PATCH", me, 403, json={"roles": both})
        ask(world, code, "boss", 403)
        world.call("boss", "PATCH", me, json={"roles": ["shredder"]})  # theirs already
    finally:
        vault_sql("qsr", "delete from app.role_holders where user_id = %s", boss)


def test_junk_reaches_every_case_they_may_touch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cases of a flow that doesn't name them don't use up the page (here one long)."""
    live(world, **GOOD)
    codes = [start(world, "First"), start(world, "Second")]
    for code in codes[::-1]:  # archived in another order than moved to Junk
        world.call("boss", "POST", f"/app/cases/{code}/archive", json=WHY)
    for code in codes:
        world.call("boss", "POST", f"/app/cases/{code}/junk", json=WHY)
    body: dict[str, Any] = {"flow": "audit", "values": {}}
    other = world.call("asha", "POST", "/app/cases", 201, json=body)["code"]
    world.submit(other, "Walk")
    assert eventually(lambda: world.detail(other)["status"] == "completed")
    into_junk(world, other)  # last, and nobody named deletes an audit
    monkeypatch.setattr(cases, "MAX_CASES", 1)
    found, path = [], "/app/junk"
    while rows := world.call("gail", "GET", path):
        [row] = rows
        found.append(row["code"])
        path = f"/app/junk?before={urllib.parse.quote(row['junked_at'])}"
    assert found == codes[::-1]
    assert [r["code"] for r in world.call("boss", "GET", "/app/junk")] == [other]


def test_whoever_deleted_still_reads_it_without_the_right(world: World) -> None:
    live(world, **GOOD)
    remove(world, junked(world))
    gail = f"/app/admin/users/{world.users['gail']}"
    world.call("boss", "PATCH", gail, json={"roles": []})
    try:
        shown = {u: world.call(u, "GET", "/app/ui")["archive"] for u in ("gail", "asha")}
        assert shown == {"gail": True, "asha": False}
        assert world.call("gail", "GET", "/app/junk") == []
        assert len(world.call("gail", "GET", "/app/junk/deleted")) == 1
    finally:
        world.call("boss", "PATCH", gail, json={"roles": ["shredder"]})


def test_a_newer_answer_is_never_overwritten_with_an_older_one(world: World) -> None:
    """Someone saves a form that holds a pick of the case while its name is taken out of it."""
    code, other = start(world, MARKER), start(world, "Other")
    pick = {"source": "flow:launch", "id": code, "label": MARKER}
    vault_sql(
        "qsr",
        "insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'site', %s::jsonb, release_version from app.cases where code = %s",
        *(json.dumps({"site": pick}), other),
    )

    async def late(ctx: Any) -> None:
        async def forget() -> None:
            async with ctx.db.begin() as conn:
                await junk._forget_picks(conn, code)

        async with ctx.db.begin() as conn:
            newer = (
                "update app.case_values set value = value || '{\"cost\": 7}' where field = 'site'"
            )
            await conn.execute(text(newer))
            forgetting = asyncio.create_task(forget())
            await asyncio.sleep(0.5)  # it has found the row, and waits
        await forgetting

    asyncio.run(in_vault(world, None, late))
    [(kept,)] = vault_sql("qsr", "select value from app.case_values where field = 'site'")
    assert kept == {"site": {**pick, "label": code}, "cost": 7}


def test_a_saved_draft_that_picked_the_case_forgets_its_name(world: World) -> None:
    """Issue 478: an open step's saved answers are another place that keeps a picked case."""
    code, other = start(world, MARKER), start(world, "Other")
    pick = {"source": "flow:launch", "id": code, "label": MARKER}
    vault_sql(
        "qsr",
        "insert into app.step_drafts (operaton_task_id, case_id, task_def_key, values, updated_by)"
        " select 'draft-task', id, 'step', %s::jsonb, %s from app.cases where code = %s",
        *(json.dumps({"site": pick, "cost": 5}), world.users["asha"], other),
    )

    async def forget(ctx: Any) -> None:
        async with ctx.db.begin() as conn:
            await junk._forget_picks(conn, code)

    asyncio.run(in_vault(world, None, forget))
    [(kept, version)] = vault_sql(
        "qsr", "select values, version from app.step_drafts where operaton_task_id = 'draft-task'"
    )
    # not a new version: whoever has the step open can go on saving
    assert (kept, version) == ({"site": {**pick, "label": code}, "cost": 5}, 1)


def test_an_import_isnt_undone_while_one_of_its_cases_is_being_deleted(
    world: World, bucket: Bucket
) -> None:
    live(world, **GOOD)
    code = junked(world)
    [[batch]] = vault_sql(
        "qsr",
        "insert into app.imports (kind, target, file_name, headers, sheet_rows, mapping, status,"
        " total, position, errors, created_by) values ('cases', 'launch', 'x.xlsx', '[\"ID\"]',"
        " '[]', '{\"id_column\": \"ID\"}', 'done', 1, 1, '[]', %s) returning id",
        world.users["asha"],
    )
    vault_sql("qsr", "update app.cases set import_id = %s where code = %s", batch, code)
    remove(world, code)

    async def undo(ctx: Any) -> int:
        async with ctx.db.connect() as conn:
            found = await imports._batch(conn, batch)
        return await imports.undo(ctx, found, world.users["boss"])

    with pytest.raises(Conflict, match="is being deleted"):
        asyncio.run(in_vault(world, bucket, undo))
    assert case_id(code)
    assert vault_sql("qsr", "select state from app.case_deletions") == [("deleting",)]
    assert carry_on(world, bucket) == {"deleted": 1}


def test_linked_cases_out_of_reach_are_only_counted(world: World, bucket: Bucket) -> None:
    """Review of #587: the preview named every linked case."""
    live(world, **GOOD)
    run = lambda: asyncio.run(in_vault(world, bucket, external_tasks.run_client))  # noqa: E731

    def opened() -> str | None:
        run()
        rows = vault_sql("qsr", "select code from app.cases where flow_key = 'launch'")
        return rows[0][0] if rows else None

    start(world, MARKER, "parent")
    child = eventually(opened)
    assert child
    world.submit(child, "Visit")
    vault_sql(  # hers to see: gail did a step of the child, none of its parent
        "qsr",
        "update app.submissions set submitted_by = %s where case_id ="
        " (select id from app.cases where code = %s)",
        *(world.users["gail"], child),
    )
    into_junk(world, child)
    live(world, scope="own", **GOOD)
    found = world.call("gail", "GET", f"/app/cases/{child}/junk/delete")
    assert found["parent"] == {"code": None, "waiting": True}
    assert (found["children"], found["hidden_children"]) == ([], 0)


def test_whoever_covers_for_someone_doesnt_delete_for_them(world: World) -> None:
    live(world, **GOOD)
    code = junked(world)
    vault_sql(
        "qsr",
        "insert into app.away (user_id, starts_on, ends_on, cover, by_user) values"
        " (%s, current_date - 1, current_date + 1, %s, %s)",
        *(world.users["gail"], world.users["boss"], world.users["gail"]),
    )
    try:
        ask(world, code, "boss", 403)
    finally:
        vault_sql("qsr", "delete from app.away")


def test_nothing_is_deleted_before_someone_else_agrees(world: World, bucket: Bucket) -> None:
    live(world, **GOOD)
    code = junked(world)
    agree(world, code, "vic", 409)  # nobody asked
    assert ask(world, code)["state"] == "asked"
    assert carry_on(world, bucket) == {}  # nothing goes yet
    agree(world, code, "gail", 403)
    agree(world, code, "boss", 403)
    ask(world, code, "vic", 409)
    [row] = world.call("vic", "GET", "/app/junk")
    assert row["can_agree"] and not row["can_delete"] and row["asked"]["by_name"] == "Gail"
    # it lapses once the case is taken out
    world.call("boss", "POST", f"/app/cases/{code}/junk/restore", json={})
    world.call("boss", "POST", f"/app/cases/{code}/junk", json=WHY)
    agree(world, code, "vic", 409)
    # and when whoever asked may not any more
    ask(world, code)
    gone = "update app.users set status = %s where id = %s"
    vault_sql("qsr", gone, "deactivated", world.users["gail"])
    try:
        agree(world, code, "vic", 409)
        assert ask(world, code, "vic")["state"] == "asked"  # the request is theirs now
    finally:
        vault_sql("qsr", gone, "active", world.users["gail"])
    assert agree(world, code, "gail")["state"] == "deleting"
    assert carry_on(world, bucket) == {"deleted": 1}
    [row] = world.call("boss", "GET", "/app/junk/deleted")
    assert (row["by_name"], row["agreed_by_name"]) == ("Vic", "Gail")


def test_a_right_given_back_revives_no_request(world: World) -> None:
    """The one who asked may not delete any more, and then may again: they have to ask again."""
    live(world, **GOOD)
    code = junked(world)
    gail = f"/app/admin/users/{world.users['gail']}"
    patch = lambda **change: world.call("boss", "PATCH", gail, json=change)  # noqa: E731
    for gone, back in (
        (lambda: patch(roles=[]), lambda: patch(roles=["shredder"])),
        (lambda: patch(status="deactivated"), lambda: patch(status="active")),
        (lambda: live(world, delete=NOT_THEM), lambda: live(world, **GOOD)),
    ):
        ask(world, code)
        gone()
        back()
        [row] = world.call("vic", "GET", "/app/junk")
        assert row["asked"] is None and row["can_delete"]
        world.call("vic", "POST", f"/app/cases/{code}/junk/agree", 409, json={"code": code})
    # a change that leaves the right alone leaves the request alone
    bd = {"department": "bd", "scope": "all"}
    ask(world, code)
    patch(memberships=[{**bd, "level": 1}])
    live(world, **GOOD, junk={"admins": True})
    patch(memberships=[{**bd, "level": 2}])
    [row] = world.call("vic", "GET", "/app/junk")
    assert row["can_agree"] and row["asked"]["by_name"] == "Gail"


def test_nothing_touches_a_case_that_is_being_deleted(world: World, bucket: Bucket) -> None:
    live(world, **GOOD)
    code = junked(world)
    cid = case_id(code)
    remove(world, code)
    for path in ("junk/restore", "restore", "archive", "comments", "junk", "withdraw"):
        world.call("boss", "POST", f"/app/cases/{code}/{path}", 404, json={**WHY, "body": "x"})
    world.call("boss", "GET", f"/app/cases/{code}", 404)
    world.close(code, 404)
    ask(world, code, "gail", 404)
    assert world.call("boss", "GET", "/app/junk") == world.call("boss", "GET", "/app/archive") == []
    # a write that forgot to ask is skipped
    vault_sql("qsr", "insert into app.case_controls (case_id, action) values (%s, 'hold')", cid)
    vault_sql("qsr", "update app.cases set deleting_at = null, junked_at = null where id = %s", cid)
    held = "select count(*) from app.case_controls where action = 'hold'"
    assert vault_sql("qsr", held)[0][0] == 0
    assert vault_sql("qsr", "select deleting_at is null from app.cases")[0][0] is False
    assert carry_on(world, bucket) == {"deleted": 1}


def test_an_engine_that_goes_away_half_way(
    world: World, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(world, **GOOD)
    code = junked(world)
    remove(world, code)

    async def down(*_: Any, **__: Any) -> None:
        raise OperatonError("delete_history_instance", 503)

    # before anything of it is gone, then half-way: the worker's other passes, and people, go on
    for call in ("delete_process_instance", "delete_history_instance"):
        with monkeypatch.context() as mp:
            mp.setattr(f"zm_api.operaton.OperatonClient.{call}", down)
            for _ in range(2):
                out = asyncio.run(reconcile.reconcile_all())[world.slug]
                assert out["delete_failed"] == 1 and not out["error"], out
                asyncio.run(in_vault(world, bucket, external_tasks.run_client))
            assert not any(seen(world, code).values())
            [row] = world.call("gail", "GET", "/app/junk/deleted")
            assert (row["code"], row["state"]) == (code, "deleting")
    out = asyncio.run(reconcile.reconcile_all())[world.slug]
    assert out["deleted"] == 1 and not out["error"], out
    assert traces(MARKER) == {} and set(traces(code)) == {"app.case_deletions"}


class Killed(BaseException):
    """The process dies: nothing catches it."""


def test_a_deletion_goes_on_wherever_it_was_cut(world: World, bucket: Bucket) -> None:
    """Pass n dies at its n-th call to the database, the engine or the storage, just after it was
    made; the passes start over each time, until one gets through."""
    live(world, **GOOD)
    code = lived_in(world, bucket)
    into_junk(world, code)
    remove(world, code)

    async def one(ctx: Any, stop: int) -> bool:
        made = 0

        def tick(*_: Any, **__: Any) -> None:
            nonlocal made
            made += 1
            if made == stop:
                raise Killed

        def wrap(target: Any, name: str) -> None:
            real = getattr(target, name)

            async def call(*a: Any, **k: Any) -> Any:
                out = await real(*a, **k)
                tick()
                return out

            setattr(target, name, call)

        wrap(ctx.operaton, "_call")
        for name in ("list_objects", "delete_many"):
            real = getattr(Bucket, name).__get__(bucket)
            setattr(bucket, name, real)
            wrap(bucket, name)
        event.listen(ctx.db.sync_engine, "after_cursor_execute", tick)
        try:
            await junk._delete(ctx, *vault_sql("qsr", "select id, code from app.cases")[0])
        except Killed:
            return False
        finally:
            event.remove(ctx.db.sync_engine, "after_cursor_execute", tick)
        return True

    for stop in range(1, 200):
        if asyncio.run(in_vault(world, bucket, lambda ctx, n=stop: one(ctx, n))):
            break
        # the line and the case stay together until the very end
        assert vault_sql("qsr", "select state from app.case_deletions") == [("deleting",)]
    else:
        pytest.fail("never done")
    assert stop > 25
    assert traces(MARKER) == {} and bucket.objects == {}
    assert set(traces(code)) == {"app.case_deletions"}


def test_a_waiting_parent_goes_on_and_children_stay(world: World, bucket: Bucket) -> None:
    live(world, **GOOD)
    run = lambda: asyncio.run(in_vault(world, bucket, external_tasks.run_client))  # noqa: E731

    def opened() -> str | None:
        run()
        rows = vault_sql("qsr", "select code from app.cases where flow_key = 'launch'")
        return rows[0][0] if rows else None

    parent = start(world, MARKER, "parent")
    child = eventually(opened)
    assert child
    into_junk(world, child)
    found = world.call("gail", "GET", f"/app/cases/{child}/junk/delete")
    assert found["parent"] == {"code": parent, "waiting": True}
    assert found["children"] == [] and found["hidden_children"] == 0
    remove(world, child)
    assert carry_on(world, bucket) == {"deleted": 1}

    def goes_on() -> list[str]:
        run()
        return world.names(parent)

    assert eventually(goes_on) == ["After"]
    assert world.detail(parent)["linked"] == []
    # the parent deleted, its child isn't
    second = start(world, "Other", "parent")
    assert eventually(lambda: opened())
    world.call("owner", "POST", f"/cases/{second}/close", json=WHY)
    [[kid]] = vault_sql("qsr", "select code from app.cases where flow_key = 'launch'")
    vault_sql(  # the parent's flow names nobody: as if it did
        "qsr",
        "with d as (insert into app.case_deletions (case_id, code, flow_key, reason, state)"
        " select id, code, flow_key, 'x', 'deleting' from app.cases where code = %s)"
        " update app.cases set archived_at = now(), junked_at = now(), deleting_at = now()"
        " where code = %s",
        *(second, second),
    )
    assert carry_on(world, bucket) == {"deleted": 1}
    assert world.detail(kid)["status"] == "open"


def test_a_case_that_changed_flow_leaves_the_sheet_it_came_from(
    world: World, bucket: Bucket
) -> None:
    live(world, **GOOD, archive={"open": True})
    code = junked(world)
    batches = [
        vault_sql(
            "qsr",
            "insert into app.imports (kind, target, file_name, headers, sheet_rows, mapping,"
            " status, total, position, errors, created_by) values ('cases', %s, 'x.xlsx',"
            " '[\"ID\", \"Site\"]', %s, '{\"id_column\": \"ID\"}', 'done', 1, 1, '[]', %s)"
            " returning id",
            *(target, json.dumps([{"ID": "S-2", "Site": name}]), world.users["asha"]),
        )[0][0]
        for target, name in (("audit", MARKER), ("launch", "Another's"))
    ]
    vault_sql(
        "qsr",
        "update app.cases set imported_ref = 'S-2', import_id = %s where code = %s",
        *(batches[0], code),
    )
    remove(world, code)
    assert carry_on(world, bucket) == {"deleted": 1}
    left = dict(vault_sql("qsr", "select target, sheet_rows from app.imports"))
    # nothing of the case is left but which row of the sheet it was (issue 744)
    assert left == {"audit": [{" row": 2}], "launch": [{"ID": "S-2", "Site": "Another's"}]}


def test_an_upload_begun_before_is_waited_for(world: World, bucket: Bucket) -> None:
    live(world, **GOOD)
    code = junked(world)
    add_file(world, bucket, code, f"cases/{code}/late", 1)
    vault_sql("qsr", "update app.files set status = 'pending', version = null, confirmed_at = null")
    remove(world, code)
    assert carry_on(world, bucket) == {"delete_waits": 1}
    assert case_id(code)
    vault_sql(  # the guard skips a plain update
        "qsr", "alter table app.files disable trigger skip_deleting"
    )
    vault_sql("qsr", "update app.files set created_at = now() - interval '3 hours'")
    vault_sql("qsr", "alter table app.files enable trigger skip_deleting")
    bucket.objects[f"cases/{code}/late"] = datetime.now(UTC)
    assert carry_on(world, bucket) == {"deleted": 1}
    assert bucket.objects == {}


def test_a_rehearsal_deletes_a_case_in_junk_as_any_other(world: World, bucket: Bucket) -> None:
    code = junked(world)
    world.stage("rehearsal")
    try:
        asyncio.run(in_vault(world, bucket, lambda ctx: endings.delete_case(ctx, code)))
        assert vault_sql("qsr", "select count(*) from app.cases")[0][0] == 0
    finally:
        world.stage("live")


def test_every_place_that_can_name_a_case_is_handled() -> None:
    """From the database's own catalogue: a later table with a case in it fails here until its
    rows go with the case (a cascade) or `junk` says what becomes of them."""
    cascades = {
        (t, c): how
        for t, c, how in vault_sql(
            "qsr",
            "select k.conrelid::regclass::text, a.attname::text, k.confdeltype::text"
            " from pg_constraint k join pg_attribute a on a.attrelid = k.conrelid"
            " and a.attnum = any(k.conkey) where k.contype = 'f'"
            " and k.confrelid = 'app.cases'::regclass",
        )
    }
    columns = {
        (f"app.{t}", c)
        for t, c in vault_sql(
            "qsr",
            "select c.table_name, c.column_name from information_schema.columns c"
            " join information_schema.tables t using (table_schema, table_name)"
            " where c.table_schema = 'app' and t.table_type = 'BASE TABLE'"
            " and c.table_name <> 'cases'"
            " and (c.column_name ~ '(^|_)cases?_' or c.column_name ~ '^codes?$')",
        )
    }
    by_junk = {
        ("app.notifications", "case_id"),
        ("app.events_inbox", "case_code"),
        ("app.case_deletions", "code"),  # the line that stays
        ("app.release_changes", "codes"),
        ("app.case_migrations", "case_ids"),  # an id of nothing: kept
    }
    assert columns - set(cascades) == by_junk
    assert {k for k, how in cascades.items() if how not in ("c", "n")} == set()
    assert {k for k, how in cascades.items() if how == "n"} == {
        ("app.case_links", "child_case_id"),
        ("app.date_rule_runs", "started_case_id"),
        ("app.schedule_runs", "started_case_id"),
    }
    # any JSON column may quote a case: each is with its case, or named here
    with_case = {t for (t, _), how in cascades.items() if how == "c"}
    loose = {
        f"app.{t}.{c}"
        for t, c in vault_sql(
            "qsr",
            "select c.table_name, c.column_name from information_schema.columns c"
            " join information_schema.tables t using (table_schema, table_name)"
            " where c.table_schema = 'app' and t.table_type = 'BASE TABLE'"
            " and c.data_type in ('json', 'jsonb')",
        )
        if f"app.{t}" not in with_case | {"app.cases", "app.releases", "app.drafts"}
    }
    assert loose == {
        "app.imports.sheet_rows",  # its row emptied
        "app.imports.errors",
        "app.imports.headers",
        "app.imports.mapping",
        "app.case_migrations.skipped",  # its key goes
        "app.case_migrations.rechecks",
        "app.case_migrations.batches",
        "app.release_changes.sites",
        "app.release_changes.changed",
        "app.release_changes.counts",
        # none of a case's: the owner's own, a list's, a person's
        "app.agent_conversations.change_request",
        "app.agent_messages.content",
        "app.agent_messages.usage",
        "app.draft_changes.patch",
        "app.draft_changes.inverse",
        "app.draft_checks.script",
        "app.field_decisions.detail",
        "app.import_mappings.mapping",
        "app.list_rows.values",
        "app.sla_adjusted.holidays",  # the client's holidays (#522); its row goes too
        "app.users.preferences",
    }
    # and each table of a case's rows has the guard
    guarded = {
        t
        for (t,) in vault_sql(
            "qsr",
            "select tgrelid::regclass::text from pg_trigger where tgname = 'skip_deleting'",
        )
    }
    # but its unique values are held until it is gone, also when a publish makes them again
    needed = {t for t, c in columns if c == "case_id"} - {"app.case_deletions", "app.unique_values"}
    assert guarded == needed | {"app.cases"}
