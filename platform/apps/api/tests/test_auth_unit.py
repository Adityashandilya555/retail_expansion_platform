"""Sign-in pieces without a database (#22): the workspace-code rate limit and the Operaton mirror.

The mirror cases follow what Operaton 2.1.5 (our image) answered when probed: a missing profile or
group is 404, creating either twice is 400, and adding a membership twice is a 500 persistence
error, so `mirror` reads before it writes.
"""

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from zm_api.auth import RateLimit
from zm_api.cli import main as cli
from zm_api.operaton import OperatonClient
from zm_api.registry import Client
from zm_api.users import mirror

BASE = "http://operaton.test:8080/engine-rest"
UID = uuid.UUID("0b4c6f2e-1111-4a2b-9c3d-000000000001")
GONE = {"type": "UserNotFoundException", "message": f"User with id {UID} does not exist"}
NO_GROUP = {"type": "InvalidRequestException", "message": "Group with id legal__L1 does not exist"}


def test_users_seed_reads_only_valid_files_under_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    # refused before any database is touched (no PLATFORM_DATABASE_URL is set here)
    assert cli(["users", "seed", "--client", "pilot-local", "/etc/passwd"]) == 2
    assert cli(["users", "seed", "--client", "pilot-local", "../users.json"]) == 2
    assert "not a file inside" in capsys.readouterr().err
    (tmp_path / "bad.json").write_text(json.dumps({"users": [{"email": "x@y.z", "level": 0}]}))
    assert cli(["users", "seed", "--client", "pilot-local", "bad.json"]) == 2
    assert "level" in capsys.readouterr().err


def test_owners_create_reads_the_password_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """#187: scripts create the owner without a terminal."""
    import io

    from zm_api import cli as cli_module

    made: list[tuple[str, str, str]] = []

    async def create_owner(_platform: object, email: str, name: str, password: str) -> str:
        made.append((email, name, password))
        return "owner-id"

    class Registry:
        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cli_module.users, "create_owner", create_owner)
    monkeypatch.setattr(cli_module, "PlatformRegistry", Registry)
    monkeypatch.setattr(cli_module.getpass, "getpass", lambda *_: pytest.fail("asked a terminal"))
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli(["owners", "create", "--email", "o@x.test", "--password-stdin"]) == 1
    assert "12 characters" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("a-long-local-password\n"))
    assert cli(["owners", "create", "--email", "o@x.test", "--password-stdin"]) == 0
    assert made == [("o@x.test", "Owner", "a-long-local-password")]


def test_rate_limit_allows_ten_a_minute_per_key() -> None:
    now = [0.0]
    limit = RateLimit(10, 60.0, clock=lambda: now[0])
    assert all(limit.allow("1.2.3.4") for _ in range(10))
    assert not limit.allow("1.2.3.4")
    assert limit.allow("5.6.7.8")  # another address has its own budget
    now[0] = 59.9
    assert not limit.allow("1.2.3.4")
    now[0] = 60.1
    assert limit.allow("1.2.3.4")


@pytest.fixture
def op() -> OperatonClient:
    return OperatonClient(BASE, auth=("zm-service", "pw"), client="pilot-local")


def body(route: respx.Route) -> dict:
    return json.loads(route.calls.last.request.content)


@respx.mock
def test_a_new_user_is_created_with_an_unusable_password_and_joins_its_group(
    op: OperatonClient,
) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").respond(404, json=GONE)
    create = respx.post(f"{BASE}/user/create").respond(204)
    respx.get(f"{BASE}/group", params={"member": str(UID)}).respond(200, json=[])
    respx.get(f"{BASE}/group/legal__L1").respond(404, json=NO_GROUP)
    group = respx.post(f"{BASE}/group/create").respond(204)
    add = respx.put(f"{BASE}/group/legal__L1/members/{UID}").respond(204)

    asyncio.run(
        mirror(op, UID, name="Legal Executive", email="l1@pilot.demo", groups={"legal__L1"})
    )

    sent = body(create)
    assert sent["profile"] == {
        "id": str(UID),
        "firstName": "Legal",
        "lastName": "Executive",
        "email": "l1@pilot.demo",
    }
    assert len(sent["credentials"]["password"]) == 32
    assert body(group) == {"id": "legal__L1", "name": "legal L1", "type": "zm"}
    assert add.called


@respx.mock
def test_an_existing_user_gets_only_the_missing_memberships_and_loses_stale_ones(
    op: OperatonClient,
) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").respond(200, json={"id": str(UID)})
    create = respx.post(f"{BASE}/user/create").respond(204)
    # other groups an identity may hold; only the exact `<dept>__L<n>` shape is ours (Codex, #108)
    foreign = [
        "operaton-admin",
        "audit__Legacy",
        "legal__L0",
        "legal__L1x",
        "legal__L",
        "x__L1__extra",
    ]
    current = [{"id": "legal__L1"}, {"id": "bd__L1"}, *({"id": g} for g in foreign)]
    respx.get(f"{BASE}/group", params={"member": str(UID)}).respond(200, json=current)
    respx.get(f"{BASE}/group/legal__L2").respond(200, json={"id": "legal__L2"})
    add_l2 = respx.put(f"{BASE}/group/legal__L2/members/{UID}").respond(204)
    add_l1 = respx.put(f"{BASE}/group/legal__L1/members/{UID}").respond(500)
    drop_bd = respx.delete(f"{BASE}/group/bd__L1/members/{UID}").respond(204)
    drop_foreign = [respx.delete(f"{BASE}/group/{g}/members/{UID}").respond(204) for g in foreign]

    groups = {"legal__L1", "legal__L2"}
    asyncio.run(mirror(op, UID, name="Legal Supervisor", email="l2@pilot.demo", groups=groups))

    assert not create.called
    assert add_l2.called and not add_l1.called  # never re-adds: Operaton answers that with a 500
    assert drop_bd.called
    assert not any(d.called for d in drop_foreign)  # only `<dept>__L<n>` groups are ours


@respx.mock
def test_a_deactivated_user_leaves_every_department_group(op: OperatonClient) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").respond(200, json={"id": str(UID)})
    respx.get(f"{BASE}/group", params={"member": str(UID)}).respond(200, json=[{"id": "legal__L1"}])
    drop = respx.delete(f"{BASE}/group/legal__L1/members/{UID}").respond(204)
    asyncio.run(mirror(op, UID, name="Former", email="x@pilot.demo", groups=set()))
    assert drop.called


@respx.mock
def test_operaton_failures_surface(op: OperatonClient) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").mock(side_effect=httpx.ConnectError("down"))
    from zm_api.operaton import OperatonError

    with pytest.raises(OperatonError):
        asyncio.run(mirror(op, UID, name="X", email="x@pilot.demo", groups=set()))


class _FakeConn:
    def __init__(self, user: dict[str, object]) -> None:
        self.user = user

    async def execute(self, *_: object) -> object:
        user = self.user
        return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: user))


def test_the_system_user_cannot_sign_in(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    from fastapi.testclient import TestClient

    from zm_api import auth
    from zm_api.context import Resolver
    from zm_api.main import create_app

    from .test_publish_unit import FakePlatform, FakeRegistry

    pilot = rows["pilot-local"]
    user: dict[str, object] = {"id": UID, "password_hash": None, "status": "active"}

    class Db:
        @asynccontextmanager
        async def begin(self):  # noqa: ANN201
            yield _FakeConn(user)

    async def context(self: Resolver, row: Client) -> object:
        return SimpleNamespace(db=Db())

    async def issue(*_: object) -> str:
        return "raw"

    async def find_code(self: Resolver, code: str) -> Client | None:
        return pilot

    monkeypatch.setattr(Resolver, "context", context)
    monkeypatch.setattr(Resolver, "find_code", find_code)
    monkeypatch.setattr(auth, "_issue", issue)
    app = create_app(resolver=Resolver(FakeRegistry(rows)))
    app.state.platform = FakePlatform()
    api = TestClient(app)
    body = {"workspace_code": pilot.workspace_code, "email": "system@zm.invalid", "password": "pw"}
    # a person with a password signs in; the system user doesn't, even with one set
    user.update(password_hash=auth._hasher.hash("pw"), is_system=False)
    assert api.post("/auth/login", json=body).status_code == 200
    user.update(is_system=True)
    refused = api.post("/auth/login", json=body)
    wrong = api.post("/auth/login", json={**body, "password": "other"})
    assert refused.status_code == 401
    assert refused.json() | {"request_id": 0} == wrong.json() | {"request_id": 0}  # the same 401
    user.update(password_hash=None)  # as the migration inserts it
    assert api.post("/auth/login", json=body).status_code == 401


def test_rate_limit_drops_idle_keys_past_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RateLimit, "MAX_KEYS", 3)
    now = [0.0]
    limit = RateLimit(10, 60.0, clock=lambda: now[0])
    for key in "abc":
        limit.allow(key)
    now[0] = 61.0
    assert limit.allow("d") and list(limit._hits) == ["d"]  # a, b and c had no hit in the window


def test_a_revoked_workspace_says_it_is_paused_and_lets_nobody_in(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpaid bill: the sign-in screen, sign-in itself and every request of an open session
    are refused with the same plain message; nothing reaches the client's vault."""
    import asyncio
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from zm_api.context import PAUSED, Resolver
    from zm_api.errors import Forbidden
    from zm_api.main import create_app

    from .test_publish_unit import FakePlatform, FakeRegistry

    paused = replace(rows["pilot-local"], status="revoked")

    async def find_code(self: Resolver, code: str) -> Client | None:
        return paused

    monkeypatch.setattr(Resolver, "find_code", find_code)
    resolver = Resolver(FakeRegistry({**rows, "pilot-local": paused}))
    app = create_app(resolver=resolver)
    app.state.platform = FakePlatform()
    api = TestClient(app)

    found = api.post("/auth/workspace", json={"workspace_code": paused.workspace_code})
    login = api.post(
        "/auth/login",
        json={"workspace_code": paused.workspace_code, "email": "a@zm.invalid", "password": "pw"},
    )
    assert (found.status_code, found.json()["detail"]) == (403, PAUSED)
    assert (login.status_code, login.json()["detail"]) == (403, PAUSED)
    with pytest.raises(Forbidden, match="paused"):
        asyncio.run(resolver.context(paused))
