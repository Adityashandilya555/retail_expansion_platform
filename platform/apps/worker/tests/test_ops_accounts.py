"""`zm-worker ops-account` (#87): ops-<person> on each ready client's engine, in operaton-admin,
signed in as the service account and never changing it. Operaton is a respx fake; the real engine
and registry are in infra/ops-console/tests/test_console.py."""

import json
import logging
from typing import Any

import httpx
import pytest
import respx
from cryptography.fernet import Fernet

from zm_api import secrets as sealed
from zm_worker import ops_accounts

PILOT = "http://operaton-pilot.railway.internal:8080/engine-rest"
QSR = "http://operaton-qsr.railway.internal:8080/engine-rest"
SERVICE = "service-password-0123456789"
PASSWORD = "ops-password-0123456789"


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())


class FakeEngine:
    """Users and operaton-admin's members on one Operaton; only zm-service may change them."""

    def __init__(self, base: str) -> None:
        self.base, self.users, self.admins = base, {}, set()
        self.calls: list[str] = []

    def _service(self, r: httpx.Request) -> bool:
        return r.headers["authorization"] == httpx.BasicAuth("zm-service", SERVICE)._auth_header

    def handler(self, r: httpx.Request) -> httpx.Response:
        if not self._service(r):
            return httpx.Response(401)
        path = r.url.path.removeprefix("/engine-rest")
        self.calls.append(f"{r.method} {path}")
        parts = path.strip("/").split("/")
        if r.method == "GET" and parts[0] == "user":
            return httpx.Response(200 if parts[1] in self.users else 404, json={"id": parts[1]})
        if r.method == "POST" and path == "/user/create":
            body = json.loads(r.content)
            self.users[body["profile"]["id"]] = body["credentials"]["password"]
            return httpx.Response(204)
        if r.method == "PUT" and parts[-1] == "credentials":
            body = json.loads(r.content)
            if body["authenticatedUserPassword"] != SERVICE:
                return httpx.Response(400)
            self.users[parts[1]] = body["password"]
            return httpx.Response(204)
        if r.method == "GET" and path == "/group":
            member = r.url.params["member"]
            return httpx.Response(
                200, json=[{"id": "operaton-admin"}] if member in self.admins else []
            )
        if r.method == "PUT" and parts[0] == "group":
            if parts[-1] in self.admins:
                return httpx.Response(500, json={"message": "already a member"})
            self.admins.add(parts[-1])
            return httpx.Response(204)
        if r.method == "DELETE" and parts[0] == "user":
            if self.users.pop(parts[1], None) is None:
                return httpx.Response(404)
            self.admins.discard(parts[1])
            return httpx.Response(204)
        return httpx.Response(418)

    def mock(self) -> None:
        respx.route(url__startswith=self.base).mock(side_effect=self.handler)


class Registry:
    """platform.clients as `clients()` reads it: (slug, operaton_url, secrets)."""

    def __init__(self, rows: list[tuple[str, str | None, Any]]) -> None:
        self.rows = rows

    def execute(self, _sql: str, params: dict[str, Any]) -> "Registry":
        self.found = [r for r in self.rows if params["all"] or r[0] in params["slugs"]]
        return self

    def fetchall(self) -> list[tuple[str, str | None, Any]]:
        return self.found


def box() -> bytes:
    return sealed.seal({"service_account_password": SERVICE, "zm_api_password": "x" * 20})


@respx.mock
def test_every_ready_client_gets_the_account_once_and_a_rerun_only_resets_it() -> None:
    pilot, qsr = FakeEngine(PILOT), FakeEngine(QSR)
    pilot.mock()
    qsr.mock()
    registry = Registry([("pilot", PILOT + "/", box()), ("qsr", QSR, box())])
    with httpx.Client() as http:
        assert ops_accounts.run(registry, http, None, "asha", PASSWORD) == []  # type: ignore[arg-type]
        for engine in (pilot, qsr):
            assert engine.users == {"ops-asha": PASSWORD} and engine.admins == {"ops-asha"}
        assert ops_accounts.run(registry, http, ["pilot"], "asha", "a-new-password-42") == []  # type: ignore[arg-type]
    assert pilot.users == {"ops-asha": "a-new-password-42"} and qsr.users["ops-asha"] == PASSWORD
    assert pilot.calls.count("PUT /group/operaton-admin/members/ops-asha") == 1
    # zm-service itself is never touched
    assert not any("zm-service" in c for c in pilot.calls + qsr.calls)


@respx.mock
def test_remove_deletes_it_and_an_absent_one_is_fine() -> None:
    pilot = FakeEngine(PILOT)
    pilot.mock()
    pilot.users["ops-asha"] = PASSWORD
    pilot.admins.add("ops-asha")
    registry = Registry([("pilot", PILOT, box())])
    with httpx.Client() as http:
        assert ops_accounts.run(registry, http, ["pilot"], "asha", None) == []  # type: ignore[arg-type]
        assert pilot.users == {} and pilot.admins == set()
        assert ops_accounts.remove(http, PILOT, SERVICE, "asha") == "absent"


@respx.mock
def test_a_failing_client_doesnt_stop_the_others_and_no_password_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    qsr = FakeEngine(QSR)
    qsr.mock()
    respx.route(url__startswith=PILOT).mock(
        return_value=httpx.Response(500, text=f"echoed {PASSWORD}")
    )
    registry = Registry(
        [
            ("nourl", None, box()),
            ("nosecrets", QSR, None),
            ("pilot", PILOT, box()),
            ("qsr", QSR, box()),
        ]
    )
    with caplog.at_level(logging.INFO), httpx.Client() as http:
        failed = ops_accounts.run(
            registry, http, ["nourl", "nosecrets", "pilot", "qsr", "gone"], "asha", PASSWORD
        )  # type: ignore[arg-type]
    assert failed == ["gone", "nourl", "nosecrets", "pilot"]
    assert qsr.users == {"ops-asha": PASSWORD}
    assert PASSWORD not in caplog.text and "***" in caplog.text


@pytest.mark.parametrize("person", ["Asha", "zm service", "zm-service", "a" * 41, "-asha", ""])
def test_a_handle_that_isnt_one_is_refused(person: str) -> None:
    with pytest.raises(ValueError):
        ops_accounts.user_id(person)


def test_the_cli_needs_a_long_enough_password_and_the_registry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPS_ACCOUNT_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        ops_accounts.cli(["asha", "--all"])
    assert "OPS_ACCOUNT_PASSWORD" in capsys.readouterr().err
    monkeypatch.setenv("OPS_ACCOUNT_PASSWORD", PASSWORD)
    monkeypatch.delenv("PLATFORM_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit):
        ops_accounts.cli(["asha", "--client", "pilot"])
    assert "PLATFORM_DATABASE_URL" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        ops_accounts.cli(["Bad Name", "--all"])
