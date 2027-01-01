"""People management (S2-23) without a database: membership checks and who may call what."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import junk, people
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
        assert response.json()["detail"] == "This link is invalid or has expired"


def test_only_the_invite_posts_answer_an_invite_link() -> None:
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
        ("POST", "/app/admin/users/{user_id}/password-link"),  # issue 711
        ("POST", "/owner/clients/{client_id}/client-admin"),
        # #559: an owner adds someone an assistant proposed
        ("POST", "/owner/clients/{client_id}/people-proposals/{proposal_id}/confirm"),
        ("POST", "/owner/clients/{client_id}/users/{user_id}/password-link"),
    ]
    schemas = doc["components"]["schemas"]
    embedding = [n for n, s in schemas.items() if "InviteOut" in json.dumps(s)]
    assert embedding == ["InviteOut"]  # its own title; no other shape carries it
    assert {"invite_path", "invite_expires_at", "emailed"} <= set(schemas["InviteOut"]["required"])
    for _, path in answering:
        created = doc["paths"][path]["post"]["responses"]["201"]
        assert "Cache-Control" in created["headers"], path


def test_a_password_is_only_ever_typed_by_its_owner() -> None:
    """Issue 711: signing in and the one-time link are the only requests that carry a password."""
    doc = create_app().openapi()
    shapes = {
        name
        for name, s in doc["components"]["schemas"].items()
        if name.endswith("In") and any("password" in p for p in s.get("properties", {}))
    }
    assert shapes == {"LoginIn", "OwnerLoginIn", "InviteAcceptIn"}
    for path in (p for p in doc["paths"] if p.endswith("/password-link")):
        assert "requestBody" not in doc["paths"][path]["post"]


def test_invite_responses_carry_the_link_and_no_store(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = rows["pilot-local"]
    calls: list[tuple[str, bool]] = []

    async def invite(
        ctx: Any, body: people.UserIn, *, admin: bool = False, by: Any = None
    ) -> InviteOut:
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
            emailed=True,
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
        return _Rows([SimpleNamespace(role=r, region=None) for r in self.held])


class _Rows(list[Any]):
    """The held roles, as `select role, region` rows (#510)."""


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

    class Rows(list):  # type: ignore[type-arg]
        rowcount = 0  # no session left to end

        def first(self) -> Any:
            return (1,)

        def scalar_one_or_none(self) -> Any:
            return 1

    class Conn:
        async def execute(self, statement: Any, _params: Any = None) -> Any:
            return Rows([(admin, True), (leaver, False)])  # (id, active client admin)

    class Db:
        @asynccontextmanager
        async def begin(self) -> Any:
            yield Conn()

    async def hand_over(
        ctx: Any, who: uuid.UUID, to: uuid.UUID | None, by: uuid.UUID, returned: list[str]
    ) -> int:
        handed.append((who, to, by))
        if to is not None:  # kept from one of them
            returned.append("t1")
        return 1

    async def sync(ctx: Any, user_id: uuid.UUID) -> None:
        return None

    asha = people.UserOut(
        id=leaver, email="a@x.test", name="Asha", status="deactivated", is_client_admin=False,
        memberships=[], roles=[], created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )  # fmt: skip

    async def user(ctx: Any, user_id: uuid.UUID) -> people.UserOut:
        return asha

    async def lapse(*_: Any) -> None:
        return None

    monkeypatch.setattr(junk, "lapse", lapse)
    monkeypatch.setattr(junk, "rights", lapse)
    monkeypatch.setattr(junk, "granted", lapse)
    monkeypatch.setattr(delegation, "hand_over", hand_over)
    monkeypatch.setattr(people, "sync_user", sync)
    monkeypatch.setattr(people, "_user", user)
    ctx: Any = SimpleNamespace(db=Db())

    def patch(**body: Any) -> Any:
        return asyncio.run(people.update_user(leaver, people.UserPatch(**body), ctx, admin))

    assert patch(status="deactivated") == asha
    # issue 504: the admin hears that one didn't go to the person they chose
    assert patch(status="deactivated", open_steps=str(heir)).returned_steps == 1
    assert patch(status="active") == asha  # no hand over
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
    asyncio.run(tasks.people_for(ctx, {"stages": []}, form, {}))  # type: ignore[arg-type]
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


# --- issue 333: retired memberships don't block reassigning someone ----------------------------


def test_a_held_retired_membership_may_come_back_unchanged() -> None:
    """Asha holds bd L1 and the live release has no bd: her row saves with bd unchanged and Legal
    L1 added; bd at another level, or bd for someone who doesn't hold it, is still refused."""
    bd = m("bd", 1)
    assert membership_errors(ORG, [bd, m("legal", 1)], held=[bd]) == []
    assert membership_errors(ORG, [m("legal", 1)], held=[bd]) == []  # dropped
    (changed,) = membership_errors(ORG, [m("bd", 2)], held=[bd])
    assert changed.message == "bd isn't a department in the published release"
    (new,) = membership_errors(ORG, [bd])
    assert (new.path, new.message) == (
        "/memberships/0",
        "bd isn't a department in the published release",
    )
    wider = Membership(department="bd", level=1, scope="all")  # a changed scope is a change
    assert membership_errors(ORG, [wider], held=[bd])[0].path == "/memberships/0"
    gone = m("legal", 3)  # a level the release dropped, held
    assert membership_errors(ORG, [gone], held=[gone]) == []
    (twice,) = membership_errors(ORG, [bd, m("bd", 2)], held=[bd])
    assert (twice.path, twice.message) == (
        "/memberships/1",
        "bd isn't a department in the published release",
    )
    (again,) = membership_errors(ORG, [m("legal", 1), gone], held=[gone])
    assert (again.path, again.message) == ("/memberships/1", "legal is listed twice")


class _Memberships:
    """The vault as `_set_memberships` uses it: the person's memberships, then the writes."""

    def __init__(self, held: list[Membership]) -> None:
        self.held = held
        self.sql: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.sql.append(str(statement))
        rows = [x.model_dump() | {"region": x.region} for x in self.held]
        return SimpleNamespace(mappings=lambda: rows)


def test_set_memberships_keeps_or_drops_a_retired_one_and_refuses_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from zm_api import releases
    from zm_api.errors import UnprocessableContent

    workflow = {"org": {"departments": [d.model_dump() for d in ORG]}}

    async def active(_conn: Any) -> Any:  # the live release: legal only
        return SimpleNamespace(workflow=workflow)

    monkeypatch.setattr(releases, "active_release", active)
    uid, bd = uuid.uuid4(), m("bd", 1)
    kept = _Memberships([bd])
    asyncio.run(people._set_memberships(kept, uid, [bd, m("legal", 1)]))  # type: ignore[arg-type]
    assert sum(s.startswith("insert into app.memberships") for s in kept.sql) == 2
    dropped = _Memberships([bd])
    asyncio.run(people._set_memberships(dropped, uid, [m("legal", 1)]))  # type: ignore[arg-type]
    assert sum(s.startswith("insert into app.memberships") for s in dropped.sql) == 1
    newly = _Memberships([])
    with pytest.raises(UnprocessableContent) as e:
        asyncio.run(people._set_memberships(newly, uid, [bd]))  # type: ignore[arg-type]
    assert [x.path for x in e.value.errors or []] == ["/memberships/0"]
    assert not any(s.startswith(("delete", "insert")) for s in newly.sql)  # nothing written


def test_people_read_a_retired_membership_and_someone_left_with_none() -> None:
    """`retired` per membership, `unassigned` when none is in the live release (the Unassigned
    filter and "Not in the live release" read them)."""
    workflow = {"org": {"departments": [d.model_dump() for d in ORG]}}

    def person(*ms: Membership) -> people.UserOut:
        return people.UserOut(
            id=uuid.uuid4(),
            email="asha@pilot.test",
            name="Asha",
            status="active",
            is_client_admin=False,
            memberships=[people.MembershipOut(**x.model_dump()) for x in ms],
            roles=[],
            created_at=datetime.now(UTC),
        )

    asha, ravi = people.placed(
        [person(m("bd", 1), m("legal", 1)), person(m("bd", 1))], workflow, {}
    )
    assert [x.retired for x in asha.memberships] == [True, False] and not asha.unassigned
    assert ravi.unassigned and ravi.memberships[0].retired


def test_deactivating_locks_the_admins_and_the_person_in_one_id_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile on #343: publish's org moves lock the people they move in id order; deactivating
    took the admins first and the person after, so the two could wait on each other. Now one
    statement locks both, in id order; and the last active admin still can't be deactivated."""
    import asyncio
    from contextlib import asynccontextmanager

    from zm_api.errors import Conflict

    admin, leaver = uuid.uuid4(), uuid.uuid4()
    sent: list[tuple[str, Any]] = []

    class Rows(list):  # type: ignore[type-arg]
        rowcount = 0  # no session left to end

        def first(self) -> Any:
            return (1,)

    class Conn:
        def __init__(self, admins: list[uuid.UUID]) -> None:
            self.admins = admins

        async def execute(self, statement: Any, params: Any = None) -> Any:
            sent.append((str(statement), params))
            return Rows([(a, True) for a in self.admins] + [(leaver, False)])

    def db(admins: list[uuid.UUID]) -> Any:
        @asynccontextmanager
        async def begin() -> Any:
            yield Conn(admins)

        return SimpleNamespace(begin=begin)

    async def nothing(*_: Any, **__: Any) -> Any:
        return "done"

    for name in ("sync_user", "_user"):
        monkeypatch.setattr(people, name, nothing)
    monkeypatch.setattr(people.delegation, "hand_over", nothing)
    for name in ("lapse", "rights", "granted"):
        monkeypatch.setattr(junk, name, nothing)
    body = people.UserPatch(status="deactivated")
    ctx: Any = SimpleNamespace(db=db([admin]))
    assert asyncio.run(people.update_user(leaver, body, ctx, admin)) == "done"
    lock, params = sent[0]
    assert "or id = :id order by id for update" in lock and params == {"id": leaver}
    assert not any("for update" in sql for sql, _ in sent[1:])  # nothing locked after it
    # issue 674: in the same transaction, their window and those they cover end
    assert ("delete from app.away where user_id = :id or cover = :id", {"id": leaver}) in sent

    alone: Any = SimpleNamespace(db=db([leaver]))  # the leaver is the only admin left
    with pytest.raises(Conflict, match="keep an active client admin"):
        asyncio.run(people.update_user(leaver, body, alone, admin))
