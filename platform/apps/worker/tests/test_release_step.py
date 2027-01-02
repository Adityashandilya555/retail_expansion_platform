"""The `release` step (issue 363) on a real engine and vault (`-m integration`).

The purge removes everything on its engine, so this runs on the sandbox engine
(`SANDBOX_OPERATON_*`, compose's `operaton-sandbox`, emptied with its container) and on a vault
database of its own, migrated in the pg-iso cluster and dropped afterwards: never the pilot's.
20 sites on v1 and v2, each with a called stage instance, a decision made and an open external
task (one of them an incident), test users with a grant, and the vault's case rows.
"""

import asyncio
import os
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import httpx
import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg.types.json import Jsonb

from zm_api import context, releases
from zm_api import secrets as sealed
from zm_api.operaton import OperatonClient
from zm_api.registry import Client
from zm_worker import vault_migrate
from zm_worker.provision import release
from zm_worker.provision.runner import Context, Settings
from zm_worker.schedules import _schedule_done

pytestmark = pytest.mark.integration

REST = os.environ.get("SANDBOX_OPERATON_URL", "")
AUTH = (
    os.environ.get("SANDBOX_OPERATON_USER", "zm-sandbox"),
    os.environ.get("SANDBOX_OPERATON_PASSWORD", "zm-sandbox-local-only"),
)
PG_ISO = int(os.environ.get("PG_ISO_PORT", 5434))
ROLES = {  # pg-iso's own role passwords (#31): applying others would reset them
    "zm_engine": os.environ.get("ZM_ISO_ENGINE_DB_PASSWORD", "zm-engine-iso-local"),
    "zm_api": os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local"),
}
SITES_PER_VERSION = 10
ENGINE_COUNTS = (
    "process-instance",
    "history/process-instance",
    "external-task",
    "incident",
    "history/decision-instance",
)

BPMN = """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL"
  xmlns:operaton="http://operaton.org/schema/1.0/bpmn" id="d_{key}" targetNamespace="zm">
  {body}
</bpmn:definitions>"""
PARENT = """<bpmn:process id="zmrel_site" name="Site v{v}" isExecutable="true">
    <bpmn:startEvent id="start" />
    <bpmn:sequenceFlow id="f1" sourceRef="start" targetRef="legal" />
    <bpmn:callActivity id="legal" calledElement="zmrel_stage" />
    <bpmn:sequenceFlow id="f2" sourceRef="legal" targetRef="end" />
    <bpmn:endEvent id="end" />
  </bpmn:process>"""
STAGE = """<bpmn:process id="zmrel_stage" isExecutable="true">
    <bpmn:startEvent id="start" />
    <bpmn:sequenceFlow id="f1" sourceRef="start" targetRef="rule" />
    <bpmn:businessRuleTask id="rule" operaton:decisionRef="zmrel_route"
      operaton:decisionRefBinding="deployment" operaton:mapDecisionResult="singleResult" />
    <bpmn:sequenceFlow id="f2" sourceRef="rule" targetRef="send" />
    <bpmn:serviceTask id="send" operaton:type="external" operaton:topic="zmrel" />
    <bpmn:sequenceFlow id="f3" sourceRef="send" targetRef="end" />
    <bpmn:endEvent id="end" />
  </bpmn:process>"""
DMN = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="https://www.omg.org/spec/DMN/20191111/MODEL/" id="d_route" name="Route"
  namespace="zm">
  <decision id="zmrel_route" name="Route">
    <decisionTable id="t">
      <input id="i">
        <inputExpression id="ie" typeRef="string"><text>"x"</text></inputExpression>
      </input>
      <output id="o" name="ok" typeRef="string" />
      <rule id="r"><inputEntry id="ri"><text>-</text></inputEntry>
        <outputEntry id="ro"><text>"yes"</text></outputEntry></rule>
    </decisionTable>
  </decision>
</definitions>"""


@dataclass
class Rehearsal:
    row: Client
    api_dsn: str
    admin_dsn: str
    users: list[str]
    kept_user: str
    cycle: date


def engine() -> httpx.Client:
    return httpx.Client(base_url=f"{REST}/", auth=AUTH, timeout=30)


def counts() -> dict[str, int]:
    with engine() as op:
        return {r: op.get(f"{r}/count").raise_for_status().json()["count"] for r in ENGINE_COUNTS}


def deploy(op: httpx.Client, name: str, files: dict[str, str]) -> str:
    parts = [(f, (f, body.encode())) for f, body in files.items()]
    answer = op.post("deployment/create", data={"deployment-name": name}, files=parts)
    return answer.raise_for_status().json()["id"]


def seed_engine(users: list[str]) -> list[list[str]]:
    """Sites (root instance ids) per version, their stages waiting at an external task."""
    with engine() as op:
        deploy(
            op,
            "zmrel-v1",
            {
                "site.bpmn": BPMN.format(key="site", body=PARENT.format(v=1)),
                "stage.bpmn": BPMN.format(key="stage", body=STAGE),
                "route.dmn": DMN,
            },
        )
        deploy(op, "zmrel-v2", {"site.bpmn": BPMN.format(key="site", body=PARENT.format(v=2))})
        sites: list[list[str]] = []
        for version in (1, 2):
            (definition,) = op.get(
                "process-definition", params={"key": "zmrel_site", "version": version}
            ).json()
            sites.append(
                [
                    op.post(f"process-definition/{definition['id']}/start", json={})
                    .raise_for_status()
                    .json()["id"]
                    for _ in range(SITES_PER_VERSION)
                ]
            )
        locked = op.post(
            "external-task/fetchAndLock",
            json={
                "workerId": "zmrel",
                "maxTasks": 1,
                "topics": [{"topicName": "zmrel", "lockDuration": 60000}],
            },
        ).json()
        op.post(  # an incident
            f"external-task/{locked[0]['id']}/failure",
            json={"workerId": "zmrel", "errorMessage": "down", "retries": 0, "retryTimeout": 0},
        ).raise_for_status()
        for user in users:
            profile = {"id": user, "firstName": "Test", "lastName": "User", "email": "t@x.test"}
            op.post(
                "user/create", json={"profile": profile, "credentials": {"password": "pw-12345"}}
            ).raise_for_status()
        op.post(
            "authorization/create",
            json={
                "type": 1,
                "permissions": ["READ"],
                "userId": users[0],
                "resourceType": 6,
                "resourceId": "*",
            },
        ).raise_for_status()
    return sites


def seed_vault(dsn: str, sites: list[list[str]], users: list[str], kept: str, cycle: date) -> None:
    with psycopg.connect(dsn, autocommit=True) as db, db.transaction():
        for version in (1, 2):
            db.execute(
                "insert into app.releases (version, deployment_id, workflow, forms, ui,"
                " routing_vars, process_keys, sha256)"
                " values (%s, %s, '{}', '{}', '{}', '{}', '{}', 'x')",
                (version, f"dep{version}"),
            )
        db.execute("insert into app.drafts (id, workflow) values (1, %s)", (Jsonb({"v": 3}),))
        for user, rehearsal in ((users[0], True), (users[1], True), (kept, False)):
            db.execute(
                "insert into app.users (id, email, name, status, rehearsal)"
                " values (%s, %s, 'U', 'active', %s)",
                (user, f"{user}@x.test", rehearsal),
            )
        cases = []
        for version, ids in zip((1, 2), sites, strict=True):
            for n, instance in enumerate(ids):
                cases.append(
                    db.execute(
                        "insert into app.cases (flow_key, code, release_version,"
                        " process_instance_id, created_by) values ('f', %s, %s, %s, %s)"
                        " returning id",
                        (f"S-{version}{n:02}", version, instance, users[0]),
                    ).fetchone()[0]
                )
        first = cases[0]
        # a whole-flow schedule's run has no source case: it outlives its cases unless purged
        db.execute(
            "insert into app.schedule_runs (flow, cycle_start, started_case_id)"
            " values ('f', %s, %s)",
            (cycle, first),
        )
        db.execute(
            "insert into app.date_rule_runs (rule, source_case_id, due_date, started_case_id)"
            " values ('r', %s, %s, %s)",
            (first, cycle, cases[1]),
        )
        event = db.execute(
            "insert into app.events (kind, case_id, dedupe) values ('started', %s, %s)"
            " returning id",
            (first, str(uuid.uuid4())),
        ).fetchone()[0]
        db.execute(
            "insert into app.notifications (event_id, user_id, channel, case_id, title, link)"
            " values (%s, %s, 'email', %s, 't', '/')",
            (event, users[1], first),
        )
        imported = db.execute(
            "insert into app.imports (kind, target, file_name, created_by)"
            " values ('list', 'vendors', 'v.xlsx', %s) returning id",
            (users[0],),
        ).fetchone()[0]
        sample = db.execute(
            "insert into app.imports (kind, target, file_name, created_by)"
            " values ('cases', 'f', 'Sample 20 F', %s) returning id",
            (users[0],),
        ).fetchone()[0]
        db.execute(
            "insert into app.list_rows (list_key, label, import_id) values ('vendors', 'a', %s),"
            " ('vendors', 'sample', %s), ('vendors', 'own', null)",
            (imported, sample),
        )
        db.execute(
            "insert into app.case_migrations (from_version, to_version, case_ids, batches)"
            " values (1, 2, %s, '[]')",
            ([cases[0]],),
        )
        db.execute(
            "insert into app.case_repairs (case_id, action, stage, reason, by_user, by_kind)"
            " values (%s, 'move', 'legal', 'r', %s, 'owner')",
            (first, users[0]),
        )
        db.execute(
            "insert into app.away (user_id, starts_on, ends_on, cover, by_user)"
            " values (%s, %s, %s, %s, %s)",
            (users[0], cycle, cycle, users[1], users[0]),
        )
        db.execute(
            "insert into app.comments (case_id, author, body) values (%s, %s, 'hi')",
            (first, users[1]),
        )


@pytest.fixture
def rehearsal(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rehearsal]:
    if not REST:
        pytest.skip("SANDBOX_OPERATON_URL isn't set: the purge needs an engine of its own")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(context, "SERVICE_ACCOUNT", AUTH[0])  # the sandbox's own account
    name = f"zm_release_{uuid.uuid4().hex[:8]}"
    server = f"postgresql://postgres:postgres@localhost:{PG_ISO}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f'create database "{name}"')
    admin = f"{server}/{name}"
    api = f"postgresql://zm_api:{ROLES['zm_api']}@localhost:{PG_ISO}/{name}"
    try:
        vault_migrate.apply(admin, ROLES)
        users = [str(uuid.uuid4()) for _ in range(2)]
        kept, cycle = str(uuid.uuid4()), datetime.now(UTC).date()
        sites = seed_engine(users)
        seed_vault(admin, sites, users, kept, cycle)
        now = datetime.now(UTC)
        row = Client(
            id=uuid.uuid4(),
            slug="zmrel",
            name="Release",
            workspace_code="ZMREL",
            template_key="qsr",
            status="ready",
            supabase_ref=None,
            operaton_url=REST,
            railway_service_id=None,
            bucket=None,
            secrets=sealed.seal({"zm_api_dsn": api, "service_account_password": AUTH[1]}),
            created_by=None,
            created_at=now,
            updated_at=now,
            stage="releasing",
        )
        yield Rehearsal(row, api, admin, users, kept, cycle)
    finally:
        with engine() as op:
            for found in op.get("deployment", params={"nameLike": "zmrel-%"}).json():
                op.delete(f"deployment/{found['id']}", params={"cascade": "true"})
        with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
            pg.execute(f'drop database if exists "{name}" with (force)')


def step_context(r: Rehearsal, went_live: list[bool], delete: tuple[str, ...] = ()) -> Context:
    with httpx.Client() as http:
        return Context(
            client_id=r.row.id,
            slug=r.row.slug,
            settings=Settings("", "", "", "", ""),
            secrets={},
            mgmt=http,
            http=http,
            persist_secrets=lambda changes: None,
            persist_columns=lambda columns: None,
            heartbeat=lambda: None,
            sleep=lambda _seconds: time.sleep(0.5),
            client=lambda: r.row,
            go_live=lambda: went_live.append(True),
            delete_lists=lambda: list(delete),
        )


def vault(r: Rehearsal, sql: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(r.admin_dsn) as db:
        return db.execute(sql).fetchall()


def schedule_done(r: Rehearsal) -> bool:
    async def check() -> bool:
        ctx = context.open_context(r.row)
        try:
            return await _schedule_done(ctx, "f", r.cycle, None)
        finally:
            await ctx.aclose()

    return asyncio.run(check())


def test_release_empties_the_engine_and_the_vault_and_keeps_the_releases(
    rehearsal: Rehearsal,
) -> None:
    r = rehearsal
    before = counts()
    assert before["process-instance"] >= 2 * 2 * SITES_PER_VERSION  # each site and its stage
    assert before["external-task"] >= 2 * SITES_PER_VERSION and before["incident"] >= 1
    assert before["history/decision-instance"] >= 2 * SITES_PER_VERSION
    assert schedule_done(r)  # the rehearsal's cycle: the first real one would be skipped
    draft = vault(r, "select workflow from app.drafts")

    went_live: list[bool] = []
    release.release(step_context(r, went_live))

    assert counts() == dict.fromkeys(ENGINE_COUNTS, 0)
    for table in ("cases", "schedule_runs", "date_rule_runs", "events", "notifications"):
        assert vault(r, f"select count(*) from app.{table}") == [(0,)], table
    # issue 736: the client's sheet stays, as the row typed by hand; the sample goes
    assert vault(r, "select label from app.list_rows order by 1") == [("a",), ("own",)]
    # the client's own: a person, and the system user that starts scheduled cases (0027)
    assert vault(r, "select id::text from app.users where not is_system") == [(r.kept_user,)]
    assert vault(r, "select count(*) from app.users where is_system") == [(1,)]
    assert vault(r, "select version from app.releases order by 1") == [(1,), (2,)]
    assert vault(r, "select workflow from app.drafts") == draft
    assert asyncio.run(next_version(r)) == 3  # D4: the next Publish is v3
    assert not schedule_done(r)  # the first real cycle starts a case
    assert went_live == [True]
    with engine() as op:  # the test users and their grant are gone; the service account stays
        for user in r.users:
            assert op.get(f"user/{user}/profile").status_code == 404
        assert op.get("authorization", params={"userIdIn": ",".join(r.users)}).json() == []
        assert op.get(f"user/{AUTH[0]}/profile").status_code == 200


def test_a_release_that_died_after_deleting_the_sites_finishes_on_the_next_pass(
    rehearsal: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = rehearsal
    real = OperatonClient.delete_async

    async def killed(self: OperatonClient, resource: str, body: Any) -> Any:
        if resource.startswith("history/"):
            raise RuntimeError("worker killed")
        return await real(self, resource, body)

    monkeypatch.setattr(OperatonClient, "delete_async", killed)
    went_live: list[bool] = []
    with pytest.raises(RuntimeError, match="worker killed"):
        release.release(step_context(r, went_live, ("vendors",)))
    died = counts()
    assert died["process-instance"] == 0 and died["history/process-instance"] > 0
    assert vault(r, "select count(*) from app.cases") == [(2 * SITES_PER_VERSION,)]

    monkeypatch.setattr(OperatonClient, "delete_async", real)
    release.release(step_context(r, went_live, ("vendors",)))
    assert counts() == dict.fromkeys(ENGINE_COUNTS, 0)
    assert vault(r, "select count(*) from app.cases") == [(0,)]
    assert vault(r, "select label from app.list_rows") == [("own",)]
    assert went_live == [True]


async def next_version(r: Rehearsal) -> int:
    ctx = context.open_context(r.row)
    try:
        async with ctx.db.connect() as conn:
            return await releases.next_version(conn)
    finally:
        await ctx.aclose()
