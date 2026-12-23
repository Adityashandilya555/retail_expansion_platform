"""Client stage (#358) without a database: a rehearsal's people are test users with the client's
test password and no invite link; no invite is accepted and no client admin invited until the
client is live."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Response
from fastapi.testclient import TestClient

from zm_api import imports, people, secrets
from zm_api.auth import NOT_OPEN, _verify
from zm_api.context import Resolver
from zm_api.errors import Conflict, NotFound, ServiceUnavailable
from zm_api.main import create_app
from zm_api.registry import Client

from .conftest import bearer, token
from .test_publish_unit import FakePlatform, FakeRegistry

PASSWORD = "the-test-password"


def rehearsing(row: Client, password: str | None = PASSWORD) -> Client:
    box = secrets.unseal(row.secrets)
    if password:
        box[people.TEST_PASSWORD] = password
    return replace(row, stage="rehearsal", secrets=secrets.seal(box))


def app_for(rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def get_client(_conn: Any, by: str, value: Any) -> Client | None:
        return next((r for r in rows.values() if (by, value) == ("id", r.id)), None)

    monkeypatch.setattr(people, "get_client", get_client)
    app = create_app(resolver=Resolver(FakeRegistry(rows)))
    app.state.platform = FakePlatform()
    return TestClient(app)


def test_a_rehearsal_takes_no_client_admin_invite(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = rehearsing(rows["pilot-local"])
    api = app_for({**rows, "pilot-local": pilot}, monkeypatch)
    response = api.post(
        f"/owner/clients/{pilot.id}/client-admin",
        json={"email": "ana@pilot.test", "name": "Ana"},
        headers=bearer(token("owner", client=None)),
    )
    assert (response.status_code, response.json()["detail"]) == (409, "Release the client first")


@pytest.mark.parametrize("stage", ["rehearsal", "releasing"])
def test_no_invite_is_accepted_before_the_client_is_live(
    stage: str, rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = replace(rows["pilot-local"], stage=stage)
    api = app_for({**rows, "pilot-local": pilot}, monkeypatch)
    body = {"token": "pilot-local.made-before", "password": "a-long-enough-password"}
    response = api.post("/auth/invite/accept", json=body)
    assert (response.status_code, response.json()["detail"]) == (403, NOT_OPEN)


def test_the_owner_reads_the_test_password_with_no_store(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = rehearsing(rows["pilot-local"])
    unset = rehearsing(rows["qsr-local"], password=None)
    api = app_for({"pilot-local": pilot, "qsr-local": unset}, monkeypatch)
    owner = bearer(token("owner", client=None))
    read = api.get(f"/owner/clients/{pilot.id}/rehearsal/password", headers=owner)
    assert (read.status_code, read.json()) == (200, {"password": PASSWORD})
    assert read.headers["cache-control"] == "no-store"
    none = api.get(f"/owner/clients/{unset.id}/rehearsal/password", headers=owner)
    assert none.json() == {"password": None}
    live = replace(pilot, stage="live")  # released: the password is no longer shown
    api = app_for({"pilot-local": live, "qsr-local": unset}, monkeypatch)
    gone = api.get(f"/owner/clients/{live.id}/rehearsal/password", headers=owner)
    assert gone.json() == {"password": None}
    as_user = bearer(token("client"))  # only the owner
    assert (
        api.get(f"/owner/clients/{pilot.id}/rehearsal/password", headers=as_user).status_code == 403
    )


def test_inviting_in_a_rehearsal_needs_a_test_password(rows: dict[str, Client]) -> None:
    ctx = SimpleNamespace(client=rehearsing(rows["pilot-local"], password=None))
    with pytest.raises(Conflict, match="test password"):
        asyncio.run(people.invite(ctx, people.UserIn(email="a@pilot.test", name="A")))


class _Db:
    """The client vault's engine: records each statement; the insert answers a new id."""

    def __init__(self, taken: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.taken = taken
        self.id = uuid.uuid4()

    @asynccontextmanager
    async def begin(self):  # noqa: ANN201
        yield self

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((str(statement), params or {}))
        found = None if self.taken else self.id
        return SimpleNamespace(scalar_one_or_none=lambda: found)


@pytest.mark.parametrize("via", ["form", "admin", "import"])
def test_a_rehearsal_user_is_active_with_the_test_password_and_gets_no_link(
    via: str, rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client admin's form and the people importer both come through `invite`."""
    db = _Db()
    ctx = SimpleNamespace(client=rehearsing(rows["pilot-local"]), db=db)
    synced: list[uuid.UUID] = []

    async def sync_user(_ctx: Any, user_id: uuid.UUID, _conn: Any) -> None:
        synced.append(user_id)

    async def users(_conn: Any, _where: str, **params: Any) -> list[people.UserOut]:
        return [
            people.UserOut(
                id=params["id"],
                email="a@pilot.test",
                name="A",
                status="active",
                is_client_admin=False,
                memberships=[],
                roles=[],
                rehearsal=True,
                created_at=datetime.now(UTC),
            )
        ]

    async def memberships(_conn: Any, _user_id: uuid.UUID, _ms: Any) -> None:
        pass  # the importer always sends a list (maybe empty); its checks need a real vault

    monkeypatch.setattr(people, "sync_user", sync_user)
    monkeypatch.setattr(people, "_users", users)
    monkeypatch.setattr(people, "_set_memberships", memberships)
    if via == "import":
        row = SimpleNamespace(values={"email": "a@pilot.test", "name": "A"})
        assert asyncio.run(imports._invite(ctx, row, uuid.uuid4())) == db.id  # type: ignore[arg-type]
    else:
        out = asyncio.run(
            people.invite(ctx, people.UserIn(email="a@pilot.test", name="A"), admin=via == "admin")
        )
        assert (out.status, out.rehearsal, out.invite_path, out.invite_expires_at) == (
            "active",
            True,
            None,
            None,
        )
    assert synced == [db.id]  # in Operaton at once, like an accepted invite
    sql = " ".join(s for s, _ in db.calls)
    assert "app.invites" not in sql  # no sealed invite: the worker has nothing to email
    insert = db.calls[0]
    assert "'active', true" in insert[0]
    assert _verify(insert[1]["p"], PASSWORD)
    assert not _verify(insert[1]["p"], "any-other-password")


def test_no_one_is_added_while_the_client_is_being_released(rows: dict[str, Client]) -> None:
    """The purge may already have passed the users table: someone added now would stay behind."""
    ctx = SimpleNamespace(client=replace(rehearsing(rows["pilot-local"]), stage="releasing"))
    with pytest.raises(Conflict, match="being released"):
        asyncio.run(people.invite(ctx, people.UserIn(email="a@pilot.test", name="A")))


def test_a_rehearsal_user_whose_email_is_taken_is_a_409(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = SimpleNamespace(client=rehearsing(rows["pilot-local"]), db=_Db(taken=True))
    with pytest.raises(Conflict, match="Email taken"):
        asyncio.run(people.invite(ctx, people.UserIn(email="a@pilot.test", name="A")))


def test_a_live_client_invites_as_before(rows: dict[str, Client]) -> None:
    """Every existing client is live after the migration; the dataclass default says the same."""
    assert rows["pilot-local"].stage == "live"


class _Registry:
    """The platform engine for the new-password route: the locked select answers `box`."""

    def __init__(self, box: Any) -> None:
        self.box = box
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def engine(self) -> "_Registry":
        return self

    @asynccontextmanager
    async def begin(self):  # noqa: ANN201
        yield self

    async def execute(self, statement: Any, params: dict[str, Any]) -> Any:
        self.calls.append((str(statement), params))
        return SimpleNamespace(one_or_none=lambda: self.box)


class _Vault(_Db):
    def __init__(self, down: bool = False) -> None:
        super().__init__()
        self.down = down

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        if self.down:
            raise OSError("vault down")
        return await super().execute(statement, params)


def _new_password(row: Client | None, box: Any, vault: _Vault, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
    async def get_client(_conn: Any, _by: str, _value: Any) -> Client | None:
        return row

    async def context(_row: Client) -> Any:
        return SimpleNamespace(db=vault)

    monkeypatch.setattr(people, "get_client", get_client)
    platform = _Registry(box)
    resolver = SimpleNamespace(forget=lambda _slug: None, context=context)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(platform=platform, resolver=resolver))
    )
    response = Response()
    call = people.new_rehearsal_password(uuid.uuid4(), request, response)  # type: ignore[arg-type]
    return platform, response, call


def test_a_new_test_password_is_sealed_then_given_to_every_rehearsal_user(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = rehearsing(rows["pilot-local"])
    vault = _Vault()
    platform, response, call = _new_password(pilot, (pilot.secrets,), vault, monkeypatch)
    out = asyncio.run(call)
    assert out.password and out.password != PASSWORD
    assert response.headers["cache-control"] == "no-store"
    sealed = platform.calls[1][1]["s"]
    assert secrets.unseal(sealed)[people.TEST_PASSWORD] == out.password
    ((sql, params),) = vault.calls
    assert "where rehearsal" in sql
    assert _verify(params["p"], out.password)


def test_a_new_test_password_needs_a_client_in_rehearsal(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    live = rows["pilot-local"]
    *_, call = _new_password(live, None, _Vault(), monkeypatch)
    with pytest.raises(Conflict, match="in rehearsal"):
        asyncio.run(call)
    *_, call = _new_password(None, None, _Vault(), monkeypatch)
    with pytest.raises(NotFound):
        asyncio.run(call)


def test_a_vault_that_is_down_says_press_again(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = rehearsing(rows["pilot-local"])
    *_, call = _new_password(pilot, (pilot.secrets,), _Vault(down=True), monkeypatch)
    with pytest.raises(ServiceUnavailable, match="Press New password again"):
        asyncio.run(call)


def test_the_test_password_of_an_unknown_client_is_404(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = app_for(rows, monkeypatch)
    response = api.get(
        f"/owner/clients/{uuid.uuid4()}/rehearsal/password",
        headers=bearer(token("owner", client=None)),
    )
    assert response.status_code == 404
