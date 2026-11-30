"""`zm-worker check-exposure` (S2-18, #58): `data_api_off`'s probes again, for every ready cloud
client; Management API and the projects' Data API mocked."""

import logging
from typing import Any

import httpx
import pytest
import respx

import zm_worker.__main__ as worker_main
from zm_worker import security
from zm_worker.provision import supabase

API = "https://api.supabase.com"
REF = "abcdefghijklmnopqrst"
KEYS = [
    {"name": "anon", "type": "legacy", "api_key": "anon-jwt"},
    {"name": "service_role", "type": "legacy", "api_key": "service-jwt"},
]


class FakeConn:
    """The ready cloud clients, and the step updates the check writes."""

    def __init__(self, rows: list[tuple[str, str, str]]) -> None:
        self.rows, self.marked = rows, []

    def execute(self, query: str, params: tuple = ()) -> Any:
        if query.startswith("select"):
            assert "status = 'ready'" in query and "supabase_ref is not null" in query
            rows = self.rows

            class Rows:
                def fetchall(self) -> list[tuple]:
                    return rows

            return Rows()
        assert "step = 'data_api_off'" in query and "'failed'" in query
        self.marked.append(params)
        return None


def mock_project(ref: str = REF, schema: str = supabase.NO_EXPOSED_SCHEMAS, probe: int = 404):
    respx.get(f"{API}/v1/projects/{ref}/api-keys", params={"reveal": "true"}).respond(
        200, json=KEYS
    )
    respx.get(f"{API}/v1/projects/{ref}/postgrest").respond(200, json={"db_schema": schema})
    return respx.get(url__startswith=f"https://{ref}.supabase.co/rest/v1/").respond(probe, json={})


def check(conn: FakeConn) -> list[str]:
    with httpx.Client(base_url=API) as mgmt, httpx.Client() as http:
        return security.check_exposure(conn, mgmt, http, sleep=lambda _: None)


@respx.mock
def test_a_closed_client_passes_and_nothing_is_marked() -> None:
    probes = mock_project()
    conn = FakeConn([("id-1", "pilot", REF)])
    assert check(conn) == []
    assert conn.marked == []
    assert {c.request.headers["apikey"] for c in probes.calls} == {"anon-jwt"}
    assert probes.call_count == 3  # root, a table in app and one in operaton


@respx.mock
def test_an_exposed_client_fails_naming_it_and_marks_data_api_off(caplog) -> None:
    mock_project(probe=200)
    mock_project("other0000000000000ref")
    conn = FakeConn([("id-1", "pilot", REF), ("id-2", "qsr", "other0000000000000ref")])
    with caplog.at_level(logging.INFO):
        assert check(conn) == ["pilot"]
    ((error, client_id),) = conn.marked
    assert client_id == "id-1"
    assert error.startswith(f"The Data API still answers https://{REF}.supabase.co/rest/v1/")
    assert "Integrations → Data API → off" in error and "Retry" in error
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.client == "pilot" and "anon-jwt" not in caplog.text


@respx.mock
def test_a_schema_exposed_in_the_config_fails_too() -> None:
    probes = mock_project(schema="public, graphql_public")
    conn = FakeConn([("id-1", "pilot", REF)])
    assert check(conn) == ["pilot"]
    assert "still exposes 'public, graphql_public'" in conn.marked[0][0]
    assert not probes.called


@respx.mock
def test_a_check_that_cant_run_fails_but_marks_nothing(caplog) -> None:
    respx.get(f"{API}/v1/projects/{REF}/api-keys").respond(503, text="down")
    conn = FakeConn([("id-1", "pilot", REF)])
    assert check(conn) == ["pilot"]
    assert conn.marked == []  # unknown is not exposed: the console isn't told it is
    assert any(getattr(r, "client", None) == "pilot" for r in caplog.records)


# --- the command ------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["PLATFORM_DATABASE_URL", "SUPABASE_ACCESS_TOKEN"])
def test_check_exposure_needs_the_registry_and_the_management_token(
    monkeypatch, capsys, missing: str
) -> None:
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", "sbp_test")
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit):
        worker_main.main(["check-exposure"])
    assert missing in capsys.readouterr().err


@pytest.mark.parametrize(("failed", "code"), [([], None), (["pilot"], 1)])
def test_check_exposure_exits_1_on_any_failure(monkeypatch, failed, code) -> None:
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql+asyncpg://u:p@h/postgres")
    monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", "sbp_test")
    seen: list[Any] = []

    class Conn:
        def __enter__(self) -> "Conn":
            return self

        def __exit__(self, *_: object) -> None:
            pass

    def connect(dsn: str, **kwargs: Any) -> Conn:
        seen.append(dsn)
        return Conn()

    def run(conn: Conn, mgmt: httpx.Client, http: httpx.Client) -> list[str]:
        seen.append(mgmt.headers["authorization"])
        return failed

    monkeypatch.setattr(security.psycopg, "connect", connect)
    monkeypatch.setattr(security, "check_exposure", run)
    if code is None:
        worker_main.main(["check-exposure"])
    else:
        with pytest.raises(SystemExit) as exit:
            worker_main.main(["check-exposure"])
        assert exit.value.code == code
    assert seen == ["postgresql://u:p@h/postgres", "Bearer sbp_test"]
