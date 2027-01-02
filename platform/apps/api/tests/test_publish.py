"""Publish against the local stack (#23): `pytest -m integration` after scripts/dev-up.sh.

Two clients, each with its own vault and engine, like production:
- pilot: the Supabase CLI vault (:54322) and operaton-pilot;
- qsr: the pg-iso vault (:5434) and operaton-iso (:8081).
Registry rows get random slugs, so deployments never collide with other runs. The vaults are shared
by every test on this stack, so each test empties app.releases and app.drafts before and after.

Never send a wrong password as `zm-service` here: Operaton delays every later login (see
test_context_stack.py).
"""

import argparse
import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import jwt
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import clients as clients_mod
from zm_api import secrets
from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.errors import Conflict, ServiceUnavailable
from zm_api.main import create_app
from zm_api.operaton import OperatonError
from zm_api.publish import RELEASE_RESOURCE, publish
from zm_api.releases import cache_clear as releases_cache_clear
from zm_api.releases import release_for_task, seed_draft

pytestmark = pytest.mark.integration

PLATFORM_URL = (
    f"postgresql+asyncpg://postgres:postgres@localhost:{os.environ.get('PG_PLATFORM_PORT', 5433)}"
    "/postgres"
)
# each client has its own credentials (#31): pilot's don't work on qsr's vault or engine
ZM_API_PASSWORDS = {
    "pilot": os.environ.get("ZM_API_DB_PASSWORD", "zm-api-local"),
    "qsr": os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local"),
}
SERVICE_PASSWORDS = {
    "pilot": os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
    "qsr": os.environ.get("ZM_ISO_ADMIN_USER_PASSWORD", "zm-iso-local-only"),
}
SERVICE_PASSWORDS["down"] = SERVICE_PASSWORDS["pilot"]  # nothing listens there anyway
PG_ISO = int(os.environ.get("PG_ISO_PORT", "5434"))
VAULTS = {"pilot": int(os.environ.get("PG_PILOT_PORT", "54322")), "qsr": PG_ISO}
ENGINES = {
    "pilot": f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', 8080)}/engine-rest",
    "qsr": f"http://localhost:{os.environ.get('OPERATON_ISO_PORT', 8081)}/engine-rest",
    "down": "http://localhost:9/engine-rest",  # nothing listens on the discard port
}
JWT_SECRET = "integration-jwt-secret-0123456789abcdef0123456789abcd"
INI = Path(__file__).resolve().parents[1] / "alembic.ini"
LOOK = {"name": "Pilot", "accent": "slate", "backdrop": None}


@dataclass
class Clients:
    ids: dict[str, uuid.UUID]
    slugs: dict[str, str]
    owner: uuid.UUID


class Stack:
    """The resolver and platform pool for one test, opened and closed in that test's event loop."""

    def __init__(self, clients: Clients) -> None:
        self.clients = clients
        self.registry = PlatformRegistry()
        self.resolver = Resolver(self.registry)

    async def ctx(self, name: str) -> ClientContext:
        ctx = await self.resolver.resolve(self.clients.slugs[name])
        assert ctx is not None
        return ctx

    def platform(self):  # noqa: ANN201
        return self.registry.engine()

    async def __aenter__(self) -> "Stack":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.resolver.aclose()  # also disposes the platform pool


def vault_sql(name: str, statement: str, *params: Any) -> list[tuple]:
    """As the vault superuser (tests only): reset and inspect what zm_api wrote."""
    dsn = f"postgresql://postgres:postgres@localhost:{VAULTS[name]}/postgres"
    with psycopg.connect(dsn, autocommit=True) as conn:
        cur = conn.execute(statement, params)
        return cur.fetchall() if cur.description else []


async def platform_sql(statement: str, **params: Any) -> list[dict]:
    engine = create_async_engine(PLATFORM_URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return [dict(r) for r in result.mappings()] if result.returns_rows else []
    finally:
        await engine.dispose()


async def register(name: str, vault: str, stage: str = "live") -> tuple[uuid.UUID, str]:
    """A ready client; `live` by default, as every test before issue 358 assumed."""
    slug = f"{name}-{uuid.uuid4().hex[:8]}"
    dsn = f"postgresql://zm_api:{ZM_API_PASSWORDS[vault]}@localhost:{VAULTS[vault]}/postgres"
    sealed = secrets.seal({"zm_api_dsn": dsn, "service_account_password": SERVICE_PASSWORDS[name]})
    rows = await platform_sql(
        "insert into platform.clients (slug, name, workspace_code, template_key, status,"
        " operaton_url, bucket, secrets, stage) values (:slug, :name, :code, 'matrix-retail',"
        " 'ready', :url, 'files', :sealed, cast(:stage as platform.client_stage)) returning id",
        slug=slug,
        name=name.title(),
        code=slug.upper(),
        url=ENGINES[name],
        sealed=sealed,
        stage=stage,
    )
    return rows[0]["id"], slug


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clients]:
    monkeypatch.setenv("PLATFORM_DATABASE_URL", PLATFORM_URL)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    for vault in VAULTS:
        vault_sql(vault, "delete from app.cases")  # cases (#26) point at their release
        vault_sql(vault, "delete from app.releases")
        vault_sql(vault, "delete from app.drafts")

    async def setup() -> Clients:
        ids, slugs = {}, {}
        for name, vault in (("pilot", "pilot"), ("qsr", "qsr"), ("down", "pilot")):
            ids[name], slugs[name] = await register(name, vault)
        owner = (
            await platform_sql(
                "insert into platform.owners (email, name, password_hash) values"
                " (:e, 'Owner', 'not-a-hash') returning id",
                e=f"owner-{uuid.uuid4().hex[:8]}@example.com",
            )
        )[0]["id"]
        return Clients(ids, slugs, owner)

    c = asyncio.run(setup())
    yield c

    asyncio.run(  # platform.releases rows go with their clients (on delete cascade)
        platform_sql("delete from platform.clients where id = any(:ids)", ids=list(c.ids.values()))
    )
    asyncio.run(platform_sql("delete from platform.owners where id = :o", o=c.owner))
    releases_cache_clear()
    for vault in VAULTS:  # other tests on this stack expect no release (e.g. the sign-in look)
        vault_sql(vault, "delete from app.cases")  # cases (#26) point at their release
        vault_sql(vault, "delete from app.releases")
        vault_sql(vault, "delete from app.drafts")
    for name in ("pilot", "qsr"):
        with engine_client(name) as op:
            found = op.get("deployment", params={"name": f"{c.slugs[name]}-release"}).json()
            for d in found:
                op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def engine_client(engine: str) -> httpx.Client:
    """`engine`'s REST API as its own service account."""
    return httpx.Client(base_url=ENGINES[engine], auth=("zm-service", SERVICE_PASSWORDS[engine]))


def deployments(engine: str, name: str) -> list[dict]:
    with engine_client(engine) as op:
        return op.get("deployment", params={"name": name}).json()


def deployment_count(engine: str) -> int:
    with engine_client(engine) as op:
        return op.get("deployment/count").json()["count"]


def definitions(engine: str, deployment_id: str) -> list[str]:
    with engine_client(engine) as op:
        found = op.get("process-definition", params={"deploymentId": deployment_id}).json()
    return sorted(d["key"] for d in found)


def test_first_publish_goes_to_the_clients_own_engine_and_vault(clients: Clients) -> None:
    async def go() -> Any:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("pilot")
            await seed_draft(ctx, "matrix-retail")
            return await publish(ctx, stack.platform(), clients.owner)

    qsr_before = deployment_count("qsr")
    result = asyncio.run(go())
    assert (result.version, result.created) == (1, True)
    assert deployment_count("qsr") == qsr_before  # nothing at all reached qsr's engine
    name = f"{clients.slugs['pilot']}-release"

    # pilot's engine has the deployment with every process; qsr's engine has nothing of it
    assert [d["id"] for d in deployments("pilot", name)] == [result.deployment_id]
    assert deployments("qsr", name) == []
    keys = definitions("pilot", result.deployment_id)
    assert len(keys) == 11  # main process + 10 stages
    assert "zm_" + clients.slugs["pilot"].replace("-", "_") + "__store_launch" in keys

    # the level groups exist in pilot's engine
    with engine_client("pilot") as op:
        assert op.get("group/legal__L1").status_code == 200
        assert op.get("group/management__L1").status_code == 200

    # the release is in pilot's vault, with forms and ui, and indexed in the control plane
    rows = vault_sql(
        "pilot",
        "select version, active, forms ? 'start:store_launch', ui->>'theme', deployment_id"
        " from app.releases",
    )
    assert rows == [(1, True, True, "quartz", result.deployment_id)]
    assert vault_sql("qsr", "select count(*) from app.releases") == [(0,)]
    index = asyncio.run(
        platform_sql(
            "select version, deployment_id, published_by from platform.releases"
            " where client_id = :c",
            c=clients.ids["pilot"],
        )
    )
    assert index == [
        {"version": 1, "deployment_id": result.deployment_id, "published_by": clients.owner}
    ]


def test_republishing_an_unchanged_draft_makes_no_new_version(clients: Clients) -> None:
    async def go() -> tuple[Any, Any]:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("pilot")
            await seed_draft(ctx, "matrix-retail")
            first = await publish(ctx, stack.platform(), clients.owner)
            return first, await publish(ctx, stack.platform(), clients.owner)

    first, again = asyncio.run(go())
    assert again.created is False
    assert (again.version, again.deployment_id) == (first.version, first.deployment_id)
    assert len(deployments("pilot", f"{clients.slugs['pilot']}-release")) == 1
    assert vault_sql("pilot", "select count(*) from app.releases") == [(1,)]


def test_a_changed_setting_alone_is_a_new_release_and_its_stamps_are_no_change(
    clients: Clients,
) -> None:
    """Issue 573: the engine never sees `correct_by`, but its duplicate filter takes the release
    for a new one; what Publish itself then writes on a release doesn't make another."""

    def change(at: str, value: Any) -> None:
        vault_sql(
            "pilot",
            "update app.drafts set workflow = jsonb_set(workflow, %s::text[], %s::jsonb)",
            *(at, json.dumps(value)),
        )

    async def go() -> list[Any]:
        async with Stack(clients) as stack:
            ctx, out = await stack.ctx("pilot"), []
            await seed_draft(ctx, "matrix-retail")
            for at, value in (
                (None, None),
                ("{flows,0,correct_by}", [{"department": "bd", "level": 1}]),
                (None, None),
                ("{fields,site_nickname}", {"type": "text", "label": "Nickname"}),
                (None, None),
            ):
                if at:
                    change(at, value)
                out.append(await publish(ctx, stack.platform(), clients.owner))
            return out

    done = asyncio.run(go())
    assert [(r.version, r.created) for r in done] == [
        (1, True),
        (2, True),
        (2, False),
        (3, True),
        (3, False),
    ]
    assert len({r.deployment_id for r in done}) == 3
    # the live release, which the platform reads, has the setting; Publish stamped its new field
    assert vault_sql(
        "pilot",
        "select workflow #> '{flows,0,correct_by}', workflow #> '{fields,site_nickname,since}'"
        " from app.releases where active",
    ) == [([{"department": "bd", "level": 1}], 3)]


def test_a_draft_whose_only_change_is_its_brief_is_refused(clients: Clients) -> None:
    """#373 review: the compiler ignores the brief, so a brief-only change would give back v1's
    deployment; Publish says so (409) instead of reporting no change, and makes no version."""
    from zm_api.errors import Conflict

    async def go() -> None:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("pilot")
            await seed_draft(ctx, "matrix-retail")
            await publish(ctx, stack.platform(), clients.owner)
            item = {"id": "capex", "part": "approvals", "ask": "Who?", "state": "answered"}
            vault_sql(
                "pilot",
                "update app.drafts set workflow = jsonb_set(workflow, '{brief}', %s::jsonb)"
                " where id = 1",
                json.dumps({"items": [item]}),
            )
            await publish(ctx, stack.platform(), clients.owner)

    with pytest.raises(Conflict, match="Only the brief changed"):
        asyncio.run(go())
    assert vault_sql("pilot", "select count(*) from app.releases") == [(1,)]


def test_a_form_change_is_v2_and_running_cases_keep_v1_forms(clients: Clients) -> None:
    async def go() -> tuple[Any, Any, Any, Any]:
        async with Stack(clients) as stack:
            return await body(stack)

    async def body(stack: Stack) -> tuple[Any, Any, Any, Any]:
        ctx = await stack.ctx("pilot")
        platform = stack.platform()
        await seed_draft(ctx, "matrix-retail")
        v1 = await publish(ctx, platform, clients.owner)

        # a case started on v1: its first task belongs to v1's deployment
        key = "zm_" + ctx.client.slug.replace("-", "_") + "__store_launch"
        business_key = f"MX-{uuid.uuid4().hex[:6]}"
        await ctx.operaton.start_by_key(
            key, business_key=business_key, values={"initiator_groups": ",bd__L1,"}
        )
        task = None
        for _ in range(100):  # the first stage starts as a job (#261)
            found = await ctx.operaton.list_tasks({"processInstanceBusinessKey": business_key})
            if found:
                task = found[0]
                break
            await asyncio.sleep(0.2)
        assert task is not None

        vault_sql(
            "pilot",
            "update app.drafts set workflow = jsonb_set(workflow,"
            " '{fields,site_name,label}', '\"Site name (as on the lease)\"')",
        )
        v2 = await publish(ctx, platform, clients.owner)
        old = await release_for_task(ctx, task["processDefinitionId"])
        return v1, v2, old, task

    v1, v2, old, task = asyncio.run(go())
    assert (v2.version, v2.created) == (2, True)
    assert v2.deployment_id != v1.deployment_id
    # v2 redeploys every BPMN resource (deploy-changed-only=false), not just what changed
    assert definitions("pilot", v2.deployment_id) == definitions("pilot", v1.deployment_id)
    assert old.version == 1 and old.deployment_id == v1.deployment_id
    title = old.forms["start:store_launch"]["schema"]["properties"]["site_name"]["title"]
    assert title == "Site name"
    assert vault_sql("pilot", "select version from app.releases where active") == [(2,)]
    assert vault_sql("pilot", "select base_version from app.drafts") == [(2,)]
    new_title = vault_sql(
        "pilot",
        "select forms->'start:store_launch'->'schema'->'properties'->'site_name'->>'title'"
        " from app.releases where version = 2",
    )
    assert new_title == [("Site name (as on the lease)",)]
    with engine_client("pilot") as op:
        resources = op.get(f"deployment/{v2.deployment_id}/resources").json()
    assert RELEASE_RESOURCE in {r["name"] for r in resources}
    assert task["formKey"].startswith("zm:")


def test_publishing_without_a_draft_is_409(clients: Clients) -> None:
    async def go() -> None:
        async with Stack(clients) as stack:
            with pytest.raises(Conflict, match="no draft"):
                await publish(await stack.ctx("qsr"), stack.platform(), clients.owner)

    asyncio.run(go())
    assert vault_sql("qsr", "select count(*) from app.releases") == [(0,)]


def test_operaton_down_writes_nothing(clients: Clients) -> None:
    async def go() -> None:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("down")
            await seed_draft(ctx, "matrix-retail")
            with pytest.raises(OperatonError):
                await publish(ctx, stack.platform(), clients.owner)

    asyncio.run(go())
    assert vault_sql("pilot", "select count(*) from app.releases") == [(0,)]
    index = asyncio.run(
        platform_sql(
            "select count(*) as n from platform.releases where client_id = :c",
            c=clients.ids["down"],
        )
    )
    assert index == [{"n": 0}]


def test_a_release_the_sandbox_refuses_creates_no_groups_and_no_deployment(
    clients: Clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sandbox (issue 226) refuses before `_ensure_groups`: the client's engine is untouched."""
    import dataclasses

    from zm_api import publish as publish_mod
    from zm_api.errors import BadRequest
    from zm_compiler.release import Group

    from .test_sandbox_integration import REFUSED

    port = os.environ.get("OPERATON_SANDBOX_PORT", "8082")
    monkeypatch.setenv("SANDBOX_OPERATON_URL", f"http://localhost:{port}/engine-rest")
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv(
        "SANDBOX_OPERATON_PASSWORD",
        os.environ.get("ZM_SANDBOX_ADMIN_USER_PASSWORD", "zm-sandbox-local-only"),
    )
    group = f"zm-refused-{uuid.uuid4().hex[:8]}"  # no other test creates it
    compile_it = publish_mod._compile

    def spoiled(*args: Any, **kwargs: Any) -> Any:
        wf, release = compile_it(*args, **kwargs)
        bpmn = {"zm_pilot__store_launch__legal.bpmn": REFUSED}
        return wf, dataclasses.replace(release, bpmn=bpmn, groups=[Group(group, "Refused")])

    monkeypatch.setattr(publish_mod, "_compile", spoiled)

    async def go() -> BadRequest:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("pilot")
            await seed_draft(ctx, "matrix-retail")
            with pytest.raises(BadRequest) as refused:
                await publish(ctx, stack.platform(), clients.owner)
            return refused.value

    refused = asyncio.run(go())
    assert ["ma_note_gw" in m.elements for m in refused.engine or []] == [True]  # and its flow
    with engine_client("pilot") as op:
        assert op.get(f"group/{group}").status_code == 404
    assert deployments("pilot", f"{clients.slugs['pilot']}-release") == []
    assert vault_sql("pilot", "select count(*) from app.releases") == [(0,)]


def test_with_the_sandbox_down_a_live_client_publishes_only_with_a_reason_the_log_keeps(
    clients: Clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 531, through the API: refused with nothing written, then listed with the reason."""
    monkeypatch.setenv("SANDBOX_OPERATON_URL", ENGINES["down"])
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv("SANDBOX_OPERATON_PASSWORD", "x")
    asyncio.run(_seed(clients, "pilot"))
    claims = {"sub": str(clients.owner), "kind": "owner", "exp": 4102444800}
    owner = {"Authorization": f"Bearer {jwt.encode(claims, JWT_SECRET, algorithm='HS256')}"}
    client = f"/owner/clients/{clients.ids['pilot']}"
    with TestClient(create_app()) as api:
        refused = api.post(f"{client}/publish", headers=owner)
        assert (refused.status_code, refused.json()["code"]) == (503, "no_engine_check")
        assert "isn't answering" in refused.json()["detail"]
        assert vault_sql("pilot", "select count(*) from app.releases") == [(0,)]
        reason = {"without_sandbox": "Launch is today"}
        done = api.post(f"{client}/publish", headers=owner, json=reason)
        assert done.status_code == 200, done.text
        assert any("engine check was skipped" in w for w in done.json()["warnings"])
        [release] = api.get(client, headers=owner).json()["releases"]
    assert (release["version"], release["engine_check_skipped"]) == (1, "Launch is today")


def test_a_release_the_log_cant_keep_isnt_live_and_the_retry_is_checked_itself(
    clients: Clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 531: published without the check, its reason must never be lost with the log row."""

    class Down:
        """Reads still answer; what Publish writes to it fails."""

        def __init__(self, engine: Any) -> None:
            self.connect = engine.connect

        def begin(self) -> None:
            raise OSError("the platform database is down")

    async def go() -> tuple[int, Any, list[dict]]:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("qsr")
            await seed_draft(ctx, "qsr")
            monkeypatch.delenv("SANDBOX_OPERATON_URL", raising=False)
            with pytest.raises(ServiceUnavailable, match="publish again"):
                down: Any = Down(stack.platform())
                await publish(ctx, down, clients.owner, without_sandbox="Launch is today")
            [(live,)] = vault_sql("qsr", "select count(*) from app.releases")
            done = await publish(ctx, stack.platform(), clients.owner, without_sandbox="Still down")
            logged = await platform_sql(
                "select version, engine_check_skipped from platform.releases where client_id = :c",
                c=clients.ids["qsr"],
            )
            return live, done, logged

    live, done, logged = asyncio.run(go())
    assert live == 0
    assert (done.version, done.created) == (1, True)
    assert logged == [{"version": 1, "engine_check_skipped": "Still down"}]


class ThenFails:
    """The control plane, keeping what Publish writes to it before the client's database fails."""

    def __init__(self, engine: Any) -> None:
        self.engine, self.connect = engine, engine.connect

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        async with self.engine.begin() as conn:
            yield conn
        raise OSError("the client's database is down")


def test_a_retry_after_the_vault_failed_keeps_its_own_check_in_the_log(
    clients: Clients, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 531: the first attempt's row (checked) is written, then its release isn't."""

    async def skipped() -> str | None:
        [row] = await platform_sql(
            "select engine_check_skipped from platform.releases where client_id = :c",
            c=clients.ids["qsr"],
        )
        return row["engine_check_skipped"]

    async def go() -> list[str | None]:
        async with Stack(clients) as stack:
            ctx, platform = await stack.ctx("qsr"), stack.platform()
            await seed_draft(ctx, "qsr")
            with pytest.raises(ServiceUnavailable, match="publish again"):
                fails: Any = ThenFails(platform)
                await publish(ctx, fails, clients.owner)
            assert vault_sql("qsr", "select count(*) from app.releases") == [(0,)]
            seen = [await skipped()]
            with monkeypatch.context() as down:
                down.delenv("SANDBOX_OPERATON_URL", raising=False)
                await publish(ctx, platform, clients.owner, without_sandbox="Launch is today")
            seen.append(await skipped())
            # live now: publishing it again doesn't rewrite how it went live
            await publish(ctx, platform, clients.owner)
            return [*seen, await skipped()]

    assert asyncio.run(go()) == [None, "Launch is today", "Launch is today"]


def test_concurrent_publishes_make_one_release(clients: Clients) -> None:
    async def go() -> list[Any]:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("qsr")
            await seed_draft(ctx, "qsr")
            platform = stack.platform()
            return list(
                await asyncio.gather(
                    publish(ctx, platform, clients.owner), publish(ctx, platform, clients.owner)
                )
            )

    results = asyncio.run(go())
    assert {r.version for r in results} == {1}
    assert {r.deployment_id for r in results} == {results[0].deployment_id}
    assert sorted(r.created for r in results) == [False, True]
    assert vault_sql("qsr", "select count(*) from app.releases") == [(1,)]


def test_owner_publishes_through_the_api(clients: Clients) -> None:
    asyncio.run(_seed(clients, "pilot"))
    owner_token = jwt.encode(
        {"sub": str(clients.owner), "kind": "owner", "exp": 4102444800},
        JWT_SECRET,
        algorithm="HS256",
    )
    auth = {"Authorization": f"Bearer {owner_token}"}
    with TestClient(create_app()) as api:
        api.app.state.overview = cache = clients_mod._Overview(at=clients_mod.clock(), answer=[])  # type: ignore[attr-defined]
        response = api.post(f"/owner/clients/{clients.ids['pilot']}/publish", headers=auth)
        draft = api.get(f"/owner/clients/{clients.ids['pilot']}/draft", headers=auth)
    assert response.status_code == 200, response.text
    assert cache.answer is None  # the owner dashboard (#47) shows the new release
    body = response.json()
    assert (body["version"], body["created"]) == (1, True)
    assert draft.json()["base_version"] == 1  # the draft records the release it was published as


def test_users_get_the_published_ui_for_their_departments(clients: Clients) -> None:
    """#27: `GET /app/ui` serves the active release; a BD-only user never receives Legal's page."""
    users = {dept: uuid.uuid4() for dept in ("legal", "bd")}
    for dept, uid in users.items():
        vault_sql(
            "pilot",
            "insert into app.users (id, email, name, status) values (%s, %s, %s, 'active')",
            uid,
            f"{dept}-{uid.hex[:8]}@pilot.test",
            dept.title(),
        )
        vault_sql("pilot", "insert into app.memberships values (%s, %s, 1, 'own')", uid, dept)

    def ui(api: TestClient, dept: str) -> httpx.Response:
        claims = {"sub": str(users[dept]), "kind": "client", "client": clients.slugs["pilot"]}
        jwt_ = jwt.encode({**claims, "exp": 4102444800}, JWT_SECRET, algorithm="HS256")
        return api.get("/app/ui", headers={"Authorization": f"Bearer {jwt_}"})

    try:
        with TestClient(create_app()) as api:
            assert ui(api, "legal").status_code == 404  # nothing published yet
            asyncio.run(_seed(clients, "pilot"))

            async def go() -> None:
                async with Stack(clients) as stack:
                    await publish(await stack.ctx("pilot"), stack.platform(), clients.owner)

            asyncio.run(go())
            legal, bd = ui(api, "legal").json(), ui(api, "bd").json()
    finally:
        vault_sql("pilot", "delete from app.users where id = any(%s)", list(users.values()))

    assert legal["release"] == {"version": 1, "digest": None}
    assert legal["client"].pop("brand")["logo_url"] is None  # S3-39
    assert legal["client"] == {**LOOK, "theme": "quartz"}
    assert [n["page"] for n in legal["nav"]] == ["home", "sites", "legal"]
    page = next(p for p in legal["pages"] if p["key"] == "legal")
    assert [b["block"] for b in page["regions"]["main"]] == ["task_inbox"]
    assert [b["block"] for b in page["regions"]["below"]] == ["case_table"]  # issue 731
    assert legal["flows"][0]["case_label"] == "Site"
    assert "legal" not in [n["page"] for n in bd["nav"]] + [p["key"] for p in bd["pages"]]


def test_a_published_warm_look_reaches_sign_in_and_every_screen(clients: Clients) -> None:
    """#34: the owner switches the draft to `warm`; once published, the sign-in look and
    `GET /app/ui` (every screen of the shell) carry it. No frontend deploy is involved."""
    uid = uuid.uuid4()
    email = f"legal-{uid.hex[:8]}@pilot.test"
    vault_sql(
        "pilot",
        "insert into app.users (id, email, name, status) values (%s, %s, 'Legal', 'active')",
        uid,
        email,
    )
    vault_sql("pilot", "insert into app.memberships values (%s, 'legal', 1, 'own')", uid)
    asyncio.run(_seed(clients, "pilot"))

    def bearer(claims: dict[str, str]) -> dict[str, str]:
        jwt_ = jwt.encode({**claims, "exp": 4102444800}, JWT_SECRET, algorithm="HS256")
        return {"Authorization": f"Bearer {jwt_}"}

    owner = bearer({"sub": str(clients.owner), "kind": "owner"})
    user = bearer({"sub": str(uid), "kind": "client", "client": clients.slugs["pilot"]})
    client = f"/owner/clients/{clients.ids['pilot']}"
    code = {"workspace_code": clients.slugs["pilot"].upper()}
    try:
        with TestClient(create_app()) as api:
            v1 = api.post(f"{client}/publish", headers=owner)
            themed = api.patch(f"{client}/draft/theme", headers=owner, json={"theme": "warm"})
            draft_only = api.post("/auth/workspace", json=code).json()
            v2 = api.post(f"{client}/publish", headers=owner)
            sign_in = api.post("/auth/workspace", json=code).json()
            ui = api.get("/app/ui", headers=user).json()
    finally:
        vault_sql("pilot", "delete from app.users where id = %s", uid)

    assert [r.status_code for r in (v1, themed, v2)] == [200, 200, 200]
    assert draft_only["theme"] == "quartz"  # the draft alone changes nothing live
    assert v2.json()["version"] == 2
    assert (sign_in["theme"], sign_in["accent"]) == ("warm", "slate")
    assert ui["release"] == {"version": 2, "digest": None}
    assert ui["client"].pop("brand")["logo_url"] is None  # S3-39
    assert ui["client"] == {**LOOK, "theme": "warm"}


def test_the_owner_sets_the_clients_kpi_scope_on_the_draft(clients: Clients) -> None:
    """S3-41: viewer (absent), client or switchable, logged as a draft change; null clears it."""
    asyncio.run(_seed(clients, "pilot"))
    jwt_ = jwt.encode(
        {"sub": str(clients.owner), "kind": "owner", "exp": 4102444800}, JWT_SECRET, "HS256"
    )
    owner = {"Authorization": f"Bearer {jwt_}"}
    at = f"/owner/clients/{clients.ids['pilot']}/draft/kpi-scope"
    with TestClient(create_app()) as api:
        on = api.patch(at, headers=owner, json={"kpi_scope": "switchable"})
        bad = api.patch(at, headers=owner, json={"kpi_scope": "everyone"})
        off = api.patch(at, headers=owner, json={"kpi_scope": None})
        log = api.get(at.replace("kpi-scope", "changes"), headers=owner).json()
    assert (on.status_code, bad.status_code, off.status_code) == (200, 422, 200)
    assert on.json()["workflow"]["kpi_scope"] == "switchable"
    assert "kpi_scope" not in off.json()["workflow"]
    assert [c["summary"] for c in log[:2]] == ["KPI scope: viewer", "KPI scope: switchable"]


async def _seed(clients: Clients, name: str) -> None:
    async with Stack(clients) as stack:
        await seed_draft(await stack.ctx(name), "matrix-retail")
