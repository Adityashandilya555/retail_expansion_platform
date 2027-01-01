"""Archive and restore (#555) against a real database and engine: `pytest -m integration`.

qsr runs one flow, `launch`: Checks (a visit due in 3 days, that a timer escalates after 2) then
Legal. `boss` is a client admin, who may archive by default; `asha` starts and works the sites.
"""

import argparse
import asyncio
import json
import urllib.parse
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import (
    archives,
    cases,
    comments,
    endings,
    files,
    kpis,
    missing_details,
    tasks,
    uniques,
)
from zm_api.errors import Conflict, NotFound
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users
from zm_worker import notify, reminders, schedules, working_days

from .conftest import eventually, with_flow_pages
from .test_close_case_integration import EXEC, World, clear, flow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "closing.test"  # `clear` empties it
USERS = {"asha": 1, "boss": 2, "head": 2}
WHY = {"reason": "Opened twice by mistake"}
AWAY = timedelta(days=10)
PDF = {"accept": ["pdf"], "max_mb": 5}


def workflow(**controls: Any) -> dict[str, Any]:
    unique, scope = controls.pop("unique", None), controls.pop("scope", "all")
    sla, beside = controls.pop("sla", None), controls.pop("beside", [])
    others = controls.pop("others", {})  # more flows, by key, each with its `controls`
    visit = {
        "id": "visit",
        "name": "Visit",
        "performer": EXEC,
        "sla": sla
        or {
            "due": "P3D",
            "escalate": [{"after": "P2D", "from": "created", "to": "next_level", "action": "add"}],
        },
    }
    sign = {"id": "sign", "name": "Sign", "performer": EXEC}
    launch = flow(
        "launch",
        [
            {"key": "checks", "tasks": [visit], "sla_days": 5},
            {"key": "legal", "after": ["checks"], "tasks": [sign]},
            *beside,
        ],
        "AR-{seq:4}",
    )
    if controls:
        launch["controls"] = controls
    if unique is not None:
        launch["unique"] = [{"key": "site", "fields": ["site_name"], **unique}]
    flows = [launch]
    for key, own in others.items():
        check = {"id": f"{key}_check", "name": "Check", "performer": EXEC}
        stages = [{"key": f"{key}_checks", "tasks": [check]}]
        flows.append({**flow(key, stages, f"{key.upper()}-{{seq:4}}"), "controls": own})
    levels = [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Head", "scope": scope}]
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {"departments": [{"key": "bd", "name": "BD", "levels": levels}]},
            "flows": flows,
            "fields": {
                "site_name": {"type": "text", "label": "Site name", "required": True},
                "lease_start": {"type": "date", "label": "Lease start"},
                "plan": {"type": "document", "label": "Plan", "document": PDF},
            },
            "forms": {
                "start": {
                    "sections": [
                        {
                            "key": "s",
                            "title": "Site",
                            "rows": [
                                [{"field": "site_name"}],
                                [{"field": "lease_start"}],
                                [{"field": "plan"}],
                            ],
                        }
                    ]
                }
            },
            "kpis": [
                {"key": "live", "label": "Open sites", "type": "open", "flow": "launch"},
                {"key": "late", "label": "Overdue", "type": "overdue", "flow": "launch"},
                {
                    "key": "done",
                    "label": "Signed",
                    "type": "count",
                    "to": "legal",
                    "flow": "launch",
                },
            ],
        }
    )


def clear_moves() -> None:
    vault_sql("qsr", "delete from app.case_migrations")  # they name the releases `clear` deletes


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
        clear_moves()
        clear()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register("qsr", "qsr", stage="rehearsal")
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
            clear_moves()
            clear()
            cache_clear()
            with engine_client("qsr") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


@pytest.fixture(autouse=True)
def fresh(world: World) -> Iterator[None]:
    """Each test starts with no case, and the first settings live."""
    yield
    vault_sql("qsr", "delete from app.cases")
    with engine_client("qsr") as op:
        for i in op.get("process-instance", params={"rootProcessInstances": "true"}).json():
            op.delete(f"process-instance/{i['id']}")
    live(world)


def live(world: World, **controls: Any) -> None:
    """Publish these `controls` (and `unique`)."""
    doc = json.dumps(workflow(**controls))
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", doc)
    world.call("owner", "POST", "/publish", json={})
    kpis._CACHE.clear()


OPEN: dict[str, Any] = {"archive": {"open": True}}


def archive(world: World, code: str, status: int = 200, user: str = "boss") -> Any:
    return world.call(user, "POST", f"/app/cases/{code}/archive", status, json=WHY)


def restore(world: World, code: str, status: int = 200, user: str = "boss") -> Any:
    return world.call(user, "POST", f"/app/cases/{code}/restore", status, json={})


def started(world: World, name: str = "") -> str:
    code = world.start(name=name)
    assert eventually(lambda: world.names(code)) == ["Visit"]
    return code


def ended(world: World, name: str = "") -> str:
    code = started(world, name)
    world.submit(code, "Visit")
    world.submit(code, "Sign")
    assert eventually(lambda: world.detail(code)["status"] == "completed")
    return code


def seen(world: World, code: str) -> dict[str, bool]:
    """Where a person can come across the case."""
    get = lambda path, user="boss": world.call(user, "GET", path)  # noqa: E731
    out = {
        "cases": any(c["code"] == code for c in get("/app/cases")),
        "of its starter": any(c["code"] == code for c in get("/app/cases", "asha")),
        "closed": any(c["code"] == code for c in get("/app/cases?status=completed")),
        "mine": any(t["case_code"] == code for t in get("/app/tasks?scope=mine", "asha")),
        "team": any(t["case_code"] == code for t in get("/app/tasks?scope=team")),
        "activity": code in json.dumps(get("/app/activity")),
        "bell": code in json.dumps(get("/app/notifications", "asha")),
        "archive": any(c["code"] == code for c in get("/app/archive")),
    }
    return out


def kpi(world: World) -> dict[str, float]:
    kpis._CACHE.clear()
    found = world.call("boss", "GET", "/app/kpis")
    return {k["key"]: k["value"] or 0 for k in found}


async def in_vault(world: World, run: Any) -> Any:
    async with Stack() as stack:
        return await run(await stack.ctx(world.slug))


def ten_days_pass(code: str) -> None:
    """The case began and was archived 10 days earlier than it was: every time about it, in the
    vault and in the engine, moves back."""
    ago = "interval '10 days'"
    [[case_id, main]] = vault_sql(
        "qsr", "select id, process_instance_id from app.cases where code = %s", code
    )
    vault_sql(
        "qsr",
        f"update app.cases set created_at = created_at - {ago}, archived_at = archived_at - {ago}"
        " where id = %s",
        case_id,
    )
    [[state]] = vault_sql("qsr", "select archive_state from app.cases where id = %s", case_id)
    for dues in (state["tasks"], state["jobs"]):
        for k, at in dues.items():
            earlier = datetime.strptime(at, "%Y-%m-%dT%H:%M:%S.%f%z") - AWAY
            dues[k] = earlier.strftime("%Y-%m-%dT%H:%M:%S.000%z")
    vault_sql(
        "qsr",
        "update app.cases set archive_state = %s::jsonb where id = %s",
        json.dumps(state),
        case_id,
    )
    tree = "(select id_ from operaton.act_hi_procinst where business_key_ = %s)"
    for table, columns in {
        "act_ru_task": ("create_time_", "due_date_"),
        "act_hi_taskinst": ("start_time_", "due_date_"),
        "act_hi_actinst": ("start_time_", "end_time_"),
        "act_hi_procinst": ("start_time_",),
    }.items():
        sets = ", ".join(f"{c} = {c} - {ago}" for c in columns)
        vault_sql("qsr", f"update operaton.{table} set {sets} where proc_inst_id_ in {tree}", code)
    vault_sql(
        "qsr",
        f"update operaton.act_ru_job set duedate_ = duedate_ - {ago}, create_time_ = create_time_"
        f" - {ago} where process_instance_id_ in {tree}",
        code,
    )
    assert main


def timers(code: str) -> list[datetime]:
    with engine_client("qsr") as op:
        out = []
        for i in op.get("process-instance", params={"businessKey": code}).json():
            found = op.get("job", params={"processInstanceId": i["id"], "timers": "true"}).json()
            out += [datetime.strptime(j["dueDate"], "%Y-%m-%dT%H:%M:%S.%f%z") for j in found]
    return out


def near(at: datetime, want: timedelta) -> bool:
    return abs(at - datetime.now(UTC) - want) < timedelta(minutes=5)


def test_an_ended_case_leaves_every_list_and_comes_back(world: World) -> None:
    code = ended(world, "One")
    before = world.call("boss", "GET", f"/app/cases/{code}")
    assert before["can_archive"] and not before["can_restore"] and before["archived"] is None
    was = seen(world, code)
    assert was["cases"] and was["closed"] and was["activity"] and not was["archive"]
    archive(world, code)
    assert seen(world, code) == dict.fromkeys(was, False) | {"archive": True}
    [row] = world.call("boss", "GET", "/app/archive")
    assert (row["code"], row["by_name"], row["reason"]) == (code, "Boss", WHY["reason"])
    assert (row["status"], row["can_restore"]) == ("completed", True)
    assert near(datetime.fromisoformat(row["archived_at"]), timedelta(0))
    # its page still opens by its link, and says so; nothing can be done on it
    shown = world.call("boss", "GET", f"/app/cases/{code}")
    assert shown["archived"]["by_name"] == "Boss" and shown["can_restore"]
    assert not any(v for k, v in shown.items() if k.startswith("can_") and k != "can_restore")
    world.call("boss", "POST", f"/app/cases/{code}/comments", 409, json={"body": "Hi"})
    archive(world, code, 409)

    restore(world, code)
    restore(world, code, 409)
    assert seen(world, code) == was
    after = world.call("boss", "GET", f"/app/cases/{code}")
    kinds = [e["kind"] for e in after["events"]]
    assert kinds.count("archived") == kinds.count("restored") == 1
    after["events"] = [e for e in after["events"] if e["kind"] not in ("archived", "restored")]
    assert after == before


def test_who_may(world: World) -> None:
    code = ended(world)
    for user in ("asha", "head"):
        assert world.call(user, "GET", f"/app/cases/{code}")["can_archive"] is False
        archive(world, code, 403, user)
        assert world.call(user, "GET", "/app/ui")["archive"] is False
    assert world.call("boss", "GET", "/app/ui")["archive"] is True
    archive(world, code)
    restore(world, code, 403, "head")
    assert world.call("head", "GET", "/app/archive") == []
    lead = [{"department": "bd", "level": 2}]
    live(world, archive={"who": lead, "admins": False}, restore={"who": lead, "admins": False})
    # reaches the case, which is on the old release
    assert world.call("head", "GET", "/app/archive")[0]["can_restore"] is True
    restore(world, code, 200, "head")
    archive(world, code, 403, "asha")


def test_a_department_wide_viewer_archives_opens_and_restores(world: World) -> None:
    lead = {"who": [{"department": "bd", "level": 2}]}
    live(world, scope="department", archive={**lead, "open": True}, restore=lead)
    for code in (ended(world), started(world)):
        archive(world, code, user="head")
        assert code in [c["code"] for c in world.call("head", "GET", "/app/archive")]
        assert world.call("head", "GET", f"/app/cases/{code}")["can_restore"]
        restore(world, code, user="head")
        assert code in [c["code"] for c in world.call("head", "GET", "/app/cases")]


def test_a_running_case_is_archived_only_where_the_flow_says_so(world: World) -> None:
    code = started(world)
    assert world.call("boss", "GET", f"/app/cases/{code}")["can_archive"] is False
    archive(world, code, 409)
    assert world.names(code) == ["Visit"]


def test_an_open_case_restored_after_ten_days_is_not_overdue(world: World) -> None:
    live(world, **OPEN)
    code = started(world)
    [task] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
    assert kpi(world)["live"] == 1
    archive(world, code)
    assert seen(world, code) == dict.fromkeys(seen(world, code), False) | {"archive": True}
    assert kpi(world)["live"] == 0
    world.call("asha", "GET", f"/app/tasks/{task['id']}", 404)
    submit = {"Idempotency-Key": str(uuid.uuid4())}
    path = f"/app/tasks/{task['id']}/submit"
    world.call("asha", "POST", path, 404, json={"values": {}}, headers=submit)
    world.call("owner", "POST", f"/cases/{code}/close", 409, json=WHY)
    ten_days_pass(code)
    # the worker's passes leave it alone
    for run in (working_days.adjust, reminders.escalate_to_managers, schedules.date_rules):
        asyncio.run(in_vault(world, run))
    restore(world, code)
    [again] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
    assert again["id"] == task["id"]
    assert near(datetime.fromisoformat(again["due"]), timedelta(days=3))
    [escalation] = timers(code)
    assert near(escalation, timedelta(days=2))
    detail = world.detail(code)
    assert detail["on_hold"] is False
    checks = next(s for s in detail["stages"] if s["key"] == "checks")
    assert abs(checks["paused_seconds"] - AWAY.total_seconds()) < 300
    assert kpi(world)["late"] == 0 and kpi(world)["live"] == 1
    world.submit(code, "Visit")
    assert eventually(lambda: world.names(code)) == ["Sign"]


def test_a_deadline_on_a_real_date_stays_where_it_is(world: World) -> None:
    """Issue 514's date field: a lease that starts on the 30th still does, archived or not."""
    soon = {"after": "P1D", "from": "due", "to": "next_level"}
    aged = {"after": "P2D", "from": "created", "to": "next_level"}
    live(world, sla={"due": {"field": "lease_start"}, "escalate": [soon, aged]}, **OPEN)
    day = f"{datetime.now(UTC) + timedelta(days=30):%Y-%m-%d}"
    values = {"site_name": uuid.uuid4().hex, "lease_start": day}
    body = {"flow": "launch", "values": values}
    code = world.call("asha", "POST", "/app/cases", 201, json=body)["code"]
    assert eventually(lambda: world.names(code)) == ["Visit"]
    mine = f"/app/tasks?scope=mine&case={code}"
    archive(world, code)
    ten_days_pass(code)
    aged_at, soon_at = sorted(timers(code))
    assert near(aged_at, timedelta(days=-8))
    restore(world, code)
    [task] = world.call("asha", "GET", mine)
    assert datetime.fromisoformat(task["due"]) == soon_at - timedelta(days=1)
    now_aged, now_soon = sorted(timers(code))
    assert now_soon == soon_at and near(now_aged, timedelta(days=2))


def test_a_restore_needs_one_connection(world: World) -> None:
    """Else five at once take the client's whole pool, and each waits for a sixth."""
    live(world, **OPEN)
    code = started(world)
    archive(world, code)

    async def run(ctx: Any) -> None:
        one = create_async_engine(ctx.db.url, pool_size=1, max_overflow=0, pool_timeout=3)
        try:
            await archives.restore_case(replace(ctx, db=one), code, None, by=None)
        finally:
            await one.dispose()

    asyncio.run(in_vault(world, run))
    assert world.names(code) == ["Visit"]


def test_files_stay_with_the_case_and_none_is_added_while_it_is_away(world: World) -> None:
    code = ended(world)
    [[case_id]] = vault_sql("qsr", "select id from app.cases where code = %s", code)
    vault_sql(
        "qsr",
        "insert into app.files (case_id, flow_key, task_def_key, field, key, name, size_bytes,"
        " sha256, version, status, uploaded_by, confirmed_at) values (%s, 'launch', 'visit',"
        " 'lease', %s, 'lease.pdf', 10, 'x', 1, 'confirmed', %s, now())",
        *(case_id, f"cases/{code}/lease.pdf", world.users["asha"]),
    )
    boss = world.users["boss"]

    def listed() -> list[str]:
        found = asyncio.run(in_vault(world, lambda ctx: cases.case_files(ctx, boss, code)))
        return [f.name for f in found]

    archive(world, code)
    assert listed() == ["lease.pdf"]
    with pytest.raises(Conflict, match="archived"):
        asyncio.run(in_vault(world, lambda ctx: files.comment_slot(ctx, boss, code)))
    restore(world, code)
    assert listed() == ["lease.pdf"]


def test_a_close_that_waited_for_an_archive_is_refused(world: World) -> None:
    """Review of #586: it was checked before the lock only. An owner who drops its flow may."""
    live(world, **OPEN)
    code = started(world)
    archive(world, code)
    end: dict[str, Any] = {"by": world.owner, "by_kind": "owner"}
    with pytest.raises(Conflict, match="archived"):
        asyncio.run(in_vault(world, lambda ctx: endings.end_case(ctx, code, "Late", **end)))
    end["archived"] = True
    asyncio.run(in_vault(world, lambda ctx: endings.end_case(ctx, code, "Flow dropped", **end)))
    [[still, state, pauses]] = vault_sql(
        "qsr",
        "select archived_at is not null, archive_state, (select count(*) from app.case_pauses p"
        " where p.case_id = c.id) from app.cases c where code = %s",
        code,
    )
    assert (still, state, pauses) == (True, None, 1)  # its pause ended with it


def test_a_held_case_comes_back_on_hold_with_its_dates(world: World) -> None:
    live(world, **OPEN, hold={"who": [{"department": "bd", "level": 2}]})
    code = started(world)
    world.call("head", "POST", f"/app/cases/{code}/hold", json=WHY)
    archive(world, code)
    ten_days_pass(code)
    restore(world, code)
    assert world.detail(code)["on_hold"] is True
    [task] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
    assert near(datetime.fromisoformat(task["due"]), timedelta(days=3))
    assert near(timers(code)[0], timedelta(days=2))
    with engine_client("qsr") as op:
        found = op.get("process-instance", params={"businessKey": code}).json()
    assert found and all(i["suspended"] for i in found)


@pytest.mark.parametrize("again", [False, True])
def test_a_held_case_waits_on_through_a_date_that_passed(
    world: World, monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    """The date came while the case was away: it is still on hold, so its wait isn't over, not even
    in the moment the restore wakes it. The same for a restore tried `again`."""
    wait = {"id": "until", "name": "Until the lease", "wait": {"until": "lease_start"}}
    opened = {"id": "opened", "name": "Open up", "performer": EXEC}
    beside = [{"key": "lease", "department": "bd", "name": "Lease", "tasks": [wait, opened]}]
    live(world, **OPEN, hold={"who": [{"department": "bd", "level": 2}]}, beside=beside)
    day = f"{datetime.now(UTC) + timedelta(days=5):%Y-%m-%d}"
    values = {"site_name": uuid.uuid4().hex, "lease_start": day}
    body = {"flow": "launch", "values": values}
    code = world.call("asha", "POST", "/app/cases", 201, json=body)["code"]
    assert eventually(lambda: world.names(code) == ["Visit"] and len(timers(code)) == 2)
    world.call("head", "POST", f"/app/cases/{code}/hold", json=WHY)
    archive(world, code)
    ten_days_pass(code)
    passed = max(timers(code))  # the step's own deadline passed before it
    assert passed < datetime.now(UTC)
    awake: list[datetime] = []
    real = OperatonClient.set_task_due

    async def noted(self: Any, *args: Any) -> Any:
        awake.append(min(timers(code)))
        if again and len(awake) == 1:
            raise OperatonError("due", None, None)
        return await real(self, *args)

    monkeypatch.setattr(OperatonClient, "set_task_due", noted)
    if again:
        restore(world, code, 502)
    restore(world, code)
    assert awake and all(at > datetime.now(UTC) for at in awake)
    assert passed in timers(code) and len(timers(code)) == 2
    assert world.detail(code)["on_hold"] is True and world.names(code) == ["Visit"]
    [visit] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
    assert visit["on_hold"] is True


def test_a_requested_document_can_be_uploaded_unless_the_case_is_archived(world: World) -> None:
    code = started(world)
    [(asked,)] = vault_sql(
        "qsr",
        "insert into app.missing_details (case_id, flow, step, fields, release_version)"
        " select id, flow_key, %s, array['plan'], release_version from app.cases"
        " where code = %s returning id",
        missing_details.START,
        code,
    )

    def slot() -> files.Slot:
        boss = world.users["boss"]
        return asyncio.run(
            in_vault(world, lambda ctx: files.missing_slot(ctx, boss, asked, "plan"))
        )

    assert slot().prefix == f"cases/{code}/{missing_details.START}/plan"
    vault_sql("qsr", "update app.cases set archived_at = now() where code = %s", code)
    with pytest.raises(NotFound):
        slot()


def test_a_failed_archive_or_restore_leaves_the_case_as_it_was(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(world, **OPEN)
    code = started(world)

    async def down(*_: Any, **__: Any) -> Any:
        raise OperatonError("jobs", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(archives, "_timers", down)
        archive(world, code, 502)
    assert world.detail(code)["archived"] is None and world.detail(code)["on_hold"] is False
    archive(world, code)
    ten_days_pass(code)
    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "set_task_due", down)
        restore(world, code, 502)
    assert world.names(code) == [] and world.detail(code)["archived"]
    restore(world, code)  # again: nothing is moved twice
    [task] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
    assert near(datetime.fromisoformat(task["due"]), timedelta(days=3))
    assert near(timers(code)[0], timedelta(days=2))


def test_a_restore_that_isnt_saved_leaves_the_case_paused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 555: the engine was woken, then the database refused the rest."""
    live(world, **OPEN)
    code = started(world)
    archive(world, code)

    async def down(*_: Any, **__: Any) -> None:
        raise OperatonError("settle", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(uniques, "settle", down)
        restore(world, code, 502)
    with engine_client("qsr") as op:
        found = op.get("process-instance", params={"businessKey": code}).json()
    assert found and all(i["suspended"] for i in found)
    assert world.detail(code)["archived"] and vault_sql("qsr", "table app.case_pauses") == []
    restore(world, code)
    assert world.names(code) == ["Visit"] and world.detail(code)["on_hold"] is False


def test_a_date_set_while_the_case_was_away_moves_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive couldn't write it down, so a restore tried again mustn't read back the date the
    first try moved."""
    live(world, **OPEN)
    code = started(world)
    archive(world, code)
    ten_days_pass(code)
    vault_sql(
        "qsr",
        "update app.cases set archive_state = archive_state || '{\"jobs\": {}}' where code = %s",
        code,
    )

    async def down(*_: Any, **__: Any) -> Any:
        raise OperatonError("due", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(OperatonClient, "set_task_due", down)
        for _ in range(2):
            restore(world, code, 502)
            assert near(timers(code)[0], timedelta(days=2))
    restore(world, code)
    assert near(timers(code)[0], timedelta(days=2))


def test_an_open_step_makes_an_archived_case_theirs_to_restore(world: World) -> None:
    """Somebody who neither started the case nor did anything in it yet."""
    lead = {"who": [{"department": "bd", "level": 2}]}
    live(world, scope="own", archive={**lead, "open": True}, restore=lead)
    code = started(world)
    [task] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
    with engine_client("qsr") as op:
        head = {"userId": str(world.users["head"])}
        op.post(f"task/{task['id']}/assignee", json=head).raise_for_status()
    archive(world, code, user="head")
    assert [c["code"] for c in world.call("head", "GET", "/app/archive")] == [code]
    shown = world.call("head", "GET", f"/app/cases/{code}")
    assert shown["can_restore"] and shown["my_tasks"] == 0
    assert world.call("head", "GET", "/app/tasks?scope=mine") == []
    restore(world, code, user="head")
    assert [t["id"] for t in world.call("head", "GET", "/app/tasks?scope=mine")] == [task["id"]]


def test_the_archive_page_reaches_every_case_they_may_restore(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cases of a flow that doesn't name them don't use up the page (here one long)."""
    starter = {"who": [{"initiator": True}], "admins": False}
    live(world, archive={"admins": True}, restore=starter)
    codes = [ended(world), ended(world)]
    vault_sql("qsr", "update app.cases set created_by = %s", str(world.users["head"]))
    others = ended(world)  # asha's, archived last
    for code in (*codes, others):
        archive(world, code)
    monkeypatch.setattr(cases, "MAX_CASES", 1)
    [first] = world.call("head", "GET", "/app/archive")
    before = urllib.parse.quote(first["archived_at"])
    [second] = world.call("head", "GET", f"/app/archive?before={before}")
    assert [first["code"], second["code"]] == codes[::-1]
    before = urllib.parse.quote(second["archived_at"])
    assert world.call("head", "GET", f"/app/archive?before={before}") == []


def test_a_flow_no_longer_live_keeps_its_archive(world: World) -> None:
    """Only the release its cases ran on names who may restore them."""
    live(world, restore={"who": [{"department": "bd", "level": 2}]})
    code = ended(world)
    archive(world, code)
    renamed = json.dumps(workflow()).replace('"launch"', '"relaunch"')
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", renamed)
    world.call("owner", "POST", "/publish", json={})
    assert world.call("head", "GET", "/app/ui")["archive"]
    assert not world.call("asha", "GET", "/app/ui")["archive"]
    [found] = world.call("head", "GET", "/app/archive")
    assert (found["code"], found["can_restore"]) == (code, True)
    restore(world, code, user="head")
    assert world.call("head", "GET", "/app/archive") == []


@pytest.mark.parametrize("write", ["submit", "waive", "give"])
def test_missing_details_wait_for_an_archive_and_are_refused(world: World, write: str) -> None:
    """The archive lands between their own check and what they write."""
    code = started(world)
    [(asked,)] = vault_sql(
        "qsr",
        "insert into app.missing_details (case_id, flow, step, fields, release_version)"
        " select id, flow_key, %s, array['lease_start'], release_version from app.cases"
        " where code = %s returning id",
        missing_details.START,
        code,
    )
    more = {"submit": {"lease_start": "2027-01-04"}, "waive": "Not needed", "give": None}[write]

    async def late(ctx: Any) -> None:
        change = getattr(missing_details, write)
        async with ctx.db.begin() as conn:
            await conn.execute(text("update app.cases set archived_at = now()"))
            writing = asyncio.create_task(
                change(ctx, world.users["boss"], asked, more or world.users["head"])
            )
            await asyncio.sleep(0.5)  # it has read the case, and waits
        with pytest.raises(Conflict, match="archived"):
            await writing

    asyncio.run(in_vault(world, late))
    kept = vault_sql("qsr", "select status, assignee from app.missing_details")
    assert kept == [("open", None)]
    held = "select 1 from app.case_values where field = 'lease_start'"
    assert vault_sql("qsr", held) == []


def test_a_comment_waits_for_an_archive_and_is_refused(world: World) -> None:
    """The archive wins after the comment's own check: nothing is written."""
    code = ended(world)

    async def late(ctx: Any) -> None:
        async with ctx.db.connect() as conn:
            case = (await tasks._cases_by_code(conn, [code]))[code]
        said = await comments._insert(ctx, case, world.users["boss"], "Hi", None, [], [])
        await archives.archive_case(ctx, code, "x", by=None)
        for write in (
            comments._insert(ctx, case, world.users["boss"], "Hi", None, [], []),
            comments._edit(ctx, case.id, said.id, world.users["boss"], "Changed"),
        ):
            with pytest.raises(Conflict, match="archived"):
                await write

    asyncio.run(in_vault(world, late))
    assert vault_sql("qsr", "select body from app.comments") == [("Hi",)]


def test_an_archived_case_keeps_its_unique_value_unless_the_rule_says_not(world: World) -> None:
    live(world, unique={})
    code = ended(world, "Kept")
    archive(world, code)
    body = {"flow": "launch", "values": {"site_name": "Kept"}}
    world.call("asha", "POST", "/app/cases", 422, json=body)
    live(world, unique={"counts": ["open", "completed"]})
    taker = world.start(name="Kept")
    refused = restore(world, code, 422)
    assert taker in json.dumps(refused)
    assert world.detail(code)["archived"]
    world.close(taker)  # closed isn't counted: the value is free again
    restore(world, code)
    world.call("asha", "POST", "/app/cases", 422, json=body)  # and taken again


def test_an_archived_running_case_still_moves_to_a_new_release(world: World) -> None:
    live(world, **OPEN)
    code = started(world)
    archive(world, code)
    [[old]] = vault_sql("qsr", "select release_version from app.cases where code = %s", code)
    live(world, archive={"open": True, "after_days": 90})
    world.call("owner", "POST", "/migration", 201, json={"from_version": old, "codes": [code]})

    def moved() -> bool:
        world.call("owner", "GET", "/migration/moves")
        now = vault_sql("qsr", "select release_version from app.cases where code = %s", code)
        return bool(now[0][0] > old)

    assert eventually(moved)
    assert world.names(code) == [] and world.detail(code)["archived"]
    restore(world, code)
    assert world.names(code) == ["Visit"]
    world.submit(code, "Visit")
    assert eventually(lambda: world.names(code)) == ["Sign"]


def test_cases_are_archived_by_themselves_some_days_after_they_end(world: World) -> None:
    old, new, running = ended(world), ended(world), started(world)
    vault_sql(
        "qsr",
        "update operaton.act_hi_procinst set end_time_ = end_time_ - interval '31 days'"
        " where business_key_ = %s",
        old,
    )
    assert asyncio.run(in_vault(world, archives.sweep)) == 0  # off by default
    live(world, archive={"after_days": 30})
    assert asyncio.run(in_vault(world, archives.sweep)) == 1
    [row] = world.call("boss", "GET", "/app/archive")
    assert (row["code"], row["by_name"]) == (old, None)
    restore(world, old)
    assert asyncio.run(in_vault(world, archives.sweep)) == 0  # it stays a month again
    listed = {c["code"] for c in world.call("boss", "GET", "/app/cases")}
    assert {old, new, running} <= listed


def test_nobody_is_told_of_an_archived_case(world: World) -> None:
    live(world, **OPEN)
    code = started(world)
    archive(world, code)
    vault_sql("qsr", "delete from app.notifications")

    async def told(ctx: Any) -> None:
        out: Counter[str] = Counter()
        await notify.poll(ctx, datetime.now(UTC), out)
        await notify.fan_out(ctx, out)

    asyncio.run(in_vault(world, told))
    left = "select count(*) from app.notifications n join app.cases c on c.id = n.case_id"
    assert vault_sql("qsr", f"{left} where c.code = %s", code) == [(0,)]


def test_past_figures_keep_an_archived_case_unless_the_flow_says_not(world: World) -> None:
    code = ended(world)
    assert kpi(world)["done"] == 1
    archive(world, code)
    assert kpi(world)["done"] == 1
    live(world, archive={"in_kpis": False})
    assert kpi(world)["done"] == 0


def test_an_archive_goes_by_the_case_as_it_is_when_it_happens(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A correction saved after the permission was read, before the archive had the case."""
    named = {"field": "site_name", "op": "eq", "value": "Twice"}
    live(world, archive={"open": True, "when": named})
    code = started(world, "Twice")
    real = endings.locked

    async def corrected_first(conn: Any, code: str) -> Any:
        vault_sql(
            "qsr",
            "insert into app.case_values (case_id, field, value, release_version)"
            " select id, 'site_name', '\"Once\"', release_version from app.cases where code = %s",
            code,
        )
        return await real(conn, code)

    with monkeypatch.context() as mp:
        mp.setattr(endings, "locked", corrected_first)
        archive(world, code, 403)
    assert world.names(code) == ["Visit"] and not world.detail(code)["on_hold"]


def test_two_archives_at_once_do_it_once(world: World) -> None:
    code = ended(world)

    async def both(ctx: Any) -> list[Any]:
        once = lambda: archives.archive_case(ctx, code, "x", by=None)  # noqa: E731
        return await asyncio.gather(once(), once(), return_exceptions=True)

    found = asyncio.run(in_vault(world, both))
    assert {type(x) for x in found} == {type(None), Conflict}


def lease(code: str, *saved: str) -> None:
    """The case's saved lease starts, as JSON, oldest first; none: it was never filled."""
    of = "case_id = (select id from app.cases where code = %s)"
    vault_sql("qsr", f"delete from app.case_values where field = 'lease_start' and {of}", code)
    for value in saved:
        vault_sql(
            "qsr",
            "insert into app.case_values (case_id, field, value, release_version, at)"
            " select id, 'lease_start', %s::jsonb, release_version, clock_timestamp()"
            " from app.cases where code = %s",
            value,
            code,
        )


def test_each_archived_case_is_restored_by_its_own_rule_and_values(world: World) -> None:
    """Issue 801: cases of several flows and releases on one page, each answered as it is alone."""
    late = {"when": {"field": "lease_start", "op": "after", "value": "2026-06-01"}}
    unset = {"when": {"field": "lease_start", "op": "is_empty"}}
    named = {"when": {"field": "site_name", "op": "eq", "value": "Keep"}}
    audit = {**OPEN, "restore": unset}
    wanted: dict[str, bool] = {}

    def put(flow_key: str, expected: bool, *saved: str, name: str = "") -> str:
        code = world.start(flow_key, name=name or uuid.uuid4().hex)
        lease(code, *saved)
        wanted[code] = expected
        return code

    on, before, null, empty = '"2026-12-01"', '"2026-01-01"', "null", '""'
    live(world, **OPEN, restore=unset, others={"audit": audit, "old": {**OPEN, "restore": named}})
    older = put("launch", True, on)  # by the live release's rule, not the one it began with
    put("old", True, on, name="Keep")  # its flow is dropped below: by its own release's
    put("old", False, on)
    bare = put("old", False)
    for code in list(wanted)[1:]:  # a flow is dropped once none of its cases runs
        world.submit(code, "Check")
        assert eventually(lambda c=code: world.detail(c)["status"] == "completed")
    live(world, **OPEN, restore=late, others={"audit": audit})
    put("launch", True, on)
    put("launch", False, before)
    put("launch", False)
    put("launch", False, null)
    put("launch", False, empty)
    put("launch", False, on, empty)  # cleared
    put("launch", True, empty, on)
    put("audit", False, on)
    put("audit", True)
    put("audit", True, null)
    put("audit", True, empty)
    put("audit", True, on, null)
    nothing = put("audit", True)
    for code in (bare, nothing):  # no saved value at all
        of = "case_id = (select id from app.cases where code = %s)"
        vault_sql("qsr", f"delete from app.case_values where {of}", code)
    for code in wanted:
        archive(world, code)
    versions = dict(vault_sql("qsr", "select code, release_version from app.cases"))
    assert versions[older] < max(versions.values())

    async def alone(ctx: Any) -> dict[str, bool]:
        """Each case's values read by themselves, as before."""
        async with ctx.db.connect() as conn:
            who = await archives.actor(conn, world.users["boss"])
            theirs = await archives.reach(conn, None, lambda *_: True)
            return {
                code: archives.may(
                    rules,
                    c.flow_key,
                    "restore",
                    who,
                    c.created_by,
                    await uniques._current(conn, c.id),
                )
                for code, (c, rules) in theirs.items()
            }

    page = {c["code"]: c["can_restore"] for c in world.call("boss", "GET", "/app/archive")}
    assert page == wanted
    assert asyncio.run(in_vault(world, alone)) == wanted


def test_the_archive_page_asks_as_often_for_many_cases_as_for_one(world: World) -> None:
    live(world, **OPEN, restore={"when": {"field": "lease_start", "op": "is_empty"}})
    asked: list[str] = []

    def count(*args: Any) -> None:
        asked.append(args[2])

    def page(cases_: int) -> int:
        world.call("boss", "GET", "/app/archive")  # what is read once is read
        asked.clear()
        assert len(world.call("boss", "GET", "/app/archive")) == cases_
        return len(asked)

    event.listen(Engine, "before_cursor_execute", count)
    try:
        archive(world, world.start())
        one = page(1)
        for _ in range(5):
            archive(world, world.start())
        assert one > 0 and page(6) == one
    finally:
        event.remove(Engine, "before_cursor_execute", count)
