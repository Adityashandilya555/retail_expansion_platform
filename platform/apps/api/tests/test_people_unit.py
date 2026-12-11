"""People management (S2-23) without a database: membership checks and who may call what."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import people
from zm_api.auth import Membership
from zm_api.context import Resolver
from zm_api.main import create_app
from zm_api.people import InviteOut, membership_errors
from zm_api.registry import Client
from zm_schema.models import Department

from .conftest import bearer, token
from .test_publish_unit import FakePlatform, FakeRegistry

ORG = [
    Department.model_validate(
        {
            "key": "legal",
            "name": "Legal",
            "levels": [{"n": 1, "name": "L1"}, {"n": 2, "name": "L2"}],
        }
    )
]


def m(department: str, level: int) -> Membership:
    return Membership(department=department, level=level, scope="own")


def test_memberships_must_name_a_department_and_level_of_the_release() -> None:
    assert membership_errors(ORG, [m("legal", 1)]) == []
    errors = membership_errors(ORG, [m("legal", 3), m("ops", 1), m("legal", 2), m("legal", 1)])
    assert [(e.path, e.message) for e in errors] == [
        ("/memberships/0", "legal has no level 3 in the published release"),
        ("/memberships/1", "ops isn't a department in the published release"),
        ("/memberships/3", "legal is listed twice"),
    ]
    assert membership_errors([], [m("legal", 1)])[0].path == "/memberships/0"  # nothing published


def test_admin_routes_need_a_client_users_token() -> None:
    app = create_app()
    api = TestClient(app)
    routes = [
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/app/admin/")
        for method in operations
    ]
    assert ("PATCH", "/app/admin/users/{user_id}") in routes
    for method, path in routes:
        url = path.replace("{user_id}", str(uuid.uuid4()))
        assert api.request(method, url, json={}).status_code == 401, (method, path)
        owner = bearer(token("owner", client=None))
        assert api.request(method, url, headers=owner, json={}).status_code == 403, (method, path)


async def _no_client(slug: str) -> None:
    return None


def test_an_invite_token_for_no_client_is_404() -> None:
    api = TestClient(create_app(resolver=Resolver(_no_client)))
    for value in ("no-dot", "gone-client.abc", ".abc"):
        body = {"token": value, "password": "a-long-enough-password"}
        response = api.post("/auth/invite/accept", json=body)
        assert response.status_code == 404, value
        assert response.json()["detail"] == "This invite link is invalid or has expired"


def test_only_the_two_invite_posts_answer_an_invite_link() -> None:
    """No GET (the people list included) can carry a token: only these POSTs answer InviteOut."""
    doc = create_app().openapi()
    answering = [
        (method.upper(), path)
        for path, operations in doc["paths"].items()
        for method, operation in operations.items()
        if "InviteOut" in json.dumps(operation)
    ]
    assert sorted(answering) == [
        ("POST", "/app/admin/users"),
        ("POST", "/owner/clients/{client_id}/client-admin"),
    ]
    schemas = doc["components"]["schemas"]
    embedding = [n for n, s in schemas.items() if "InviteOut" in json.dumps(s)]
    assert embedding == ["InviteOut"]  # its own title; no other shape carries it
    assert {"invite_path", "invite_expires_at"} <= set(schemas["InviteOut"]["required"])
    for _, path in answering:
        created = doc["paths"][path]["post"]["responses"]["201"]
        assert "Cache-Control" in created["headers"], path


def test_invite_responses_carry_the_link_and_no_store(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = rows["pilot-local"]
    calls: list[tuple[str, bool]] = []

    async def invite(ctx: Any, body: people.UserIn, *, admin: bool = False) -> InviteOut:
        calls.append((body.email, admin))
        return InviteOut(
            id=uuid.uuid4(),
            email=body.email,
            name=body.name,
            status="invited",
            is_client_admin=admin,
            memberships=[],
            roles=[],
            created_at=datetime.now(UTC),
            invite_path=f"/invite/{ctx.client.slug}.abc",
            invite_expires_at=datetime.now(UTC),
        )

    async def get_client(_conn: Any, by: str, value: Any) -> Client | None:
        return pilot if (by, value) == ("id", pilot.id) else None

    monkeypatch.setattr(people, "invite", invite)
    monkeypatch.setattr(people, "get_client", get_client)
    app = create_app(resolver=Resolver(FakeRegistry(rows)))
    app.state.platform = FakePlatform()
    app.dependency_overrides[people.client_admin] = uuid.uuid4
    api = TestClient(app)
    body = {"email": "ana@pilot.test", "name": "Ana"}

    owner = bearer(token("owner", client=None))
    by_owner = api.post(f"/owner/clients/{pilot.id}/client-admin", json=body, headers=owner)
    by_admin = api.post("/app/admin/users", json=body, headers=bearer(token("client")))
    for response in (by_owner, by_admin):
        assert response.status_code == 201, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["invite_path"] == "/invite/pilot-local.abc"
    assert calls == [("ana@pilot.test", True), ("ana@pilot.test", False)]


class _Conn:
    def __init__(self, held: list[str] | None = None) -> None:
        self.sql: list[str] = []
        self.held = held or []

    async def execute(self, statement: Any, _params: Any = None) -> Any:
        self.sql.append(str(statement))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.held))


def test_set_roles_refuses_a_role_not_in_the_active_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from zm_api import releases
    from zm_api.errors import UnprocessableContent

    release = SimpleNamespace(workflow={"org": {"roles": [{"key": "cfo", "name": "CFO"}]}})

    async def active(_conn: Any) -> Any:
        return release

    monkeypatch.setattr(releases, "active_release", active)
    conn = _Conn()
    asyncio.run(people._set_roles(conn, uuid.uuid4(), ["cfo"]))  # type: ignore[arg-type]
    assert len(conn.sql) == 3  # the held roles, delete, then one insert
    conn = _Conn()
    with pytest.raises(UnprocessableContent) as e:
        asyncio.run(people._set_roles(conn, uuid.uuid4(), ["cfo", "ceo"]))  # type: ignore[arg-type]
    assert [(x.path, x.message) for x in e.value.errors or []] == [
        ("/roles/1", "ceo isn't a role in the published release")
    ]
    assert len(conn.sql) == 1  # only the read: nothing written
    release.workflow = {"org": {}}  # a release from before roles: none to hold
    with pytest.raises(UnprocessableContent):
        asyncio.run(people._set_roles(_Conn(), uuid.uuid4(), ["cfo"]))  # type: ignore[arg-type]


def test_mirror_manages_role_groups_and_leaves_others() -> None:
    import asyncio

    import respx

    from zm_api.operaton import OperatonClient
    from zm_api.users import mirror

    base = "http://operaton.test:8080/engine-rest"
    uid = uuid.uuid4()
    op = OperatonClient(base, auth=("zm-service", "pw"), client="pilot-local")
    with respx.mock:
        respx.get(f"{base}/user/{uid}/profile").respond(200, json={"id": str(uid)})
        current = [{"id": "role__old"}, {"id": "role__cfo"}, {"id": "operaton-admin"}]
        respx.get(f"{base}/group", params={"member": str(uid)}).respond(200, json=current)
        respx.get(f"{base}/group/role__coo").respond(404, json={"type": "X", "message": "none"})
        create = respx.post(f"{base}/group/create").respond(204)
        add = respx.put(f"{base}/group/role__coo/members/{uid}").respond(204)
        drop_old = respx.delete(f"{base}/group/role__old/members/{uid}").respond(204)
        drop_admin = respx.delete(f"{base}/group/operaton-admin/members/{uid}").respond(204)
        asyncio.run(
            mirror(op, uid, name="Ana", email="a@pilot.demo", groups={"role__cfo", "role__coo"})
        )
        assert json.loads(create.calls[0].request.content)["name"] == "coo"
        assert add.called and drop_old.called and not drop_admin.called
    asyncio.run(op.aclose())


def test_set_roles_keeps_or_drops_a_held_role_the_release_no_longer_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from zm_api import releases
    from zm_api.errors import UnprocessableContent

    async def active(_conn: Any) -> Any:  # the release has no roles left
        return SimpleNamespace(workflow={"org": {}})

    monkeypatch.setattr(releases, "active_release", active)
    uid = uuid.uuid4()
    kept = _Conn(held=["old"])
    asyncio.run(people._set_roles(kept, uid, ["old"]))  # type: ignore[arg-type]
    assert len(kept.sql) == 3  # kept: delete and re-insert
    dropped = _Conn(held=["old"])
    asyncio.run(people._set_roles(dropped, uid, []))  # type: ignore[arg-type]
    assert len(dropped.sql) == 2  # dropped: read, delete
    with pytest.raises(UnprocessableContent):  # but never newly given
        asyncio.run(people._set_roles(_Conn(held=["old"]), uid, ["old", "new"]))  # type: ignore[arg-type]


def test_deactivate_sends_open_steps_back_to_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """#232: deactivating hands the person's open steps to their group (the default) or to a
    person; an active person's change touches none."""
    import asyncio
    from contextlib import asynccontextmanager

    from zm_api import delegation

    admin, leaver, heir = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    handed: list[tuple[uuid.UUID, uuid.UUID | None, uuid.UUID]] = []

    class Conn:
        async def execute(self, statement: Any, _params: Any = None) -> Any:
            return SimpleNamespace(
                scalars=lambda: [admin, leaver], first=lambda: (1,), scalar_one_or_none=lambda: 1
            )

    class Db:
        @asynccontextmanager
        async def begin(self) -> Any:
            yield Conn()

    async def hand_over(ctx: Any, who: uuid.UUID, to: uuid.UUID | None, by: uuid.UUID) -> int:
        handed.append((who, to, by))
        return 1

    async def sync(ctx: Any, user_id: uuid.UUID) -> None:
        return None

    async def user(ctx: Any, user_id: uuid.UUID) -> str:
        return "done"

    monkeypatch.setattr(delegation, "hand_over", hand_over)
    monkeypatch.setattr(people, "sync_user", sync)
    monkeypatch.setattr(people, "_user", user)
    ctx: Any = SimpleNamespace(db=Db())

    def patch(**body: Any) -> Any:
        return asyncio.run(people.update_user(leaver, people.UserPatch(**body), ctx, admin))

    assert patch(status="deactivated") == "done"
    assert patch(status="deactivated", open_steps=str(heir)) == "done"
    assert patch(status="active") == "done"  # no hand over
    assert handed == [(leaver, None, admin), (leaver, heir, admin)]
    assert people.UserPatch().open_steps is None  # the group


class _NoRows(list):  # type: ignore[type-arg]
    def mappings(self) -> list[Any]:
        return []

    def all(self) -> list[Any]:
        return []


class _Sql:
    """Records each statement; answers no rows."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def execute(self, statement: Any, _params: Any = None) -> _NoRows:
        self.sql.append(str(statement))
        return _NoRows()


def test_the_system_user_is_not_listed_or_pickable() -> None:
    import asyncio
    from contextlib import asynccontextmanager

    from zm_api import clients, reassign, tasks

    conn = _Sql()
    asyncio.run(people._users(conn, "u.id = :id", id=uuid.uuid4()))  # type: ignore[arg-type]
    assert "not u.is_system" in conn.sql[-1]

    class Db:
        @asynccontextmanager
        async def connect(self):  # noqa: ANN201
            yield conn

    ctx = SimpleNamespace(db=Db())
    form = {"schema": {"properties": {"lead": {"x-zm-type": "user"}}}}
    asyncio.run(tasks.people_for(ctx, {"stages": []}, form))  # type: ignore[arg-type]
    assert "not u.is_system" in conn.sql[-1]
    asyncio.run(reassign.people(ctx))  # type: ignore[arg-type]
    assert "not u.is_system" in conn.sql[-1]
    assert "not is_system" in str(clients._USERS)


# --- issue 256: reporting managers and opt-in regions ---


def test_a_membership_region_must_be_one_of_the_releases_regions() -> None:
    from zm_schema.models import Region

    west = Membership(department="legal", level=2, scope="own", region="west")
    assert membership_errors(ORG, [west], [Region(key="west", name="West")]) == []
    (no_regions,) = membership_errors(ORG, [west], [])
    assert (no_regions.path, no_regions.message) == (
        "/memberships/0/region",
        "This client has no regions",
    )
    (unknown,) = membership_errors(ORG, [west], [Region(key="east", name="East")])
    assert unknown.message == "west isn't a region in the published release"


def test_mirror_adds_region_groups_and_drops_old_ones() -> None:
    import asyncio

    import respx

    from zm_api.operaton import OperatonClient
    from zm_api.users import mirror

    base = "http://operaton.test:8080/engine-rest"
    uid = uuid.uuid4()
    op = OperatonClient(base, auth=("zm-service", "pw"), client="pilot-local")
    with respx.mock:
        respx.get(f"{base}/user/{uid}/profile").respond(200, json={"id": str(uid)})
        current = [{"id": "legal__L2"}, {"id": "legal__L2__r_east"}]
        respx.get(f"{base}/group", params={"member": str(uid)}).respond(200, json=current)
        respx.get(f"{base}/group/legal__L2__r_west").respond(200, json={"id": "x"})
        add = respx.put(f"{base}/group/legal__L2__r_west/members/{uid}").respond(204)
        drop = respx.delete(f"{base}/group/legal__L2__r_east/members/{uid}").respond(204)
        asyncio.run(
            mirror(op, uid, name="Ana", email="a@x", groups={"legal__L2", "legal__L2__r_west"})
        )
        assert add.called and drop.called
    asyncio.run(op.aclose())


def test_uses_managers_reads_the_published_flows() -> None:
    wf = {
        "flows": [
            {
                "key": "f",
                "stages": [
                    {
                        "key": "s",
                        "tasks": [
                            {
                                "id": "t",
                                "performer": {"initiator": True},
                                "approval": {"chain": [{"approver": {"manager_of": "initiator"}}]},
                            }
                        ],
                    }
                ],
            }
        ]
    }
    assert people.uses_managers(wf)
    wf["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"] = [
        {"approver": {"department": "legal", "level": 2}}
    ]
    assert not people.uses_managers(wf)


def test_a_membership_without_a_region_serialises_exactly_as_before() -> None:
    """Issue 256: a client without regions sees memberships unchanged; the key shows once set."""
    from zm_api.auth import Membership

    plain = Membership(department="legal", level=1, scope="own")
    assert plain.model_dump(mode="json") == {"department": "legal", "level": 1, "scope": "own"}
    west = Membership(department="legal", level=1, scope="own", region="west")
    assert west.model_dump(mode="json")["region"] == "west"
