"""Local run for testers (#187): .env.example sources in a shell, the scripts parse, and
reset_local.py clears the engine before the vault and never touches another host."""

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("reset_local", ROOT / "scripts/reset_local.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_env_example_sources_in_a_shell() -> None:
    """`set -a; . ./.env` must work on a copy of the example: no bare `<placeholder>`."""
    run = subprocess.run(
        ["bash", "-c", 'set -euo pipefail; set -a; . ./.env.example; echo "$API_BASE_URL"'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "http://localhost:8000"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("name", ["local-run.sh", "reset-local.sh", "dev-up.sh"])
def test_scripts_parse(name: str) -> None:
    run = subprocess.run(["bash", "-n", str(ROOT / "scripts" / name)], capture_output=True)
    assert run.returncode == 0, run.stderr


def engine(seen: list[str], running: list[list[str]], history: list[list[str]]) -> httpx.Client:
    """Answers each list call with the next page (then an empty one) and records every call."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}?{request.url.query.decode()}")
        if request.method == "DELETE":
            return httpx.Response(204)
        pages = (
            running
            if request.url.path.endswith("/process-instance")
            and ("/history/" not in request.url.path)
            else history
        )
        ids = pages.pop(0) if pages else []
        return httpx.Response(200, json=[{"id": i} for i in ids])

    return httpx.Client(
        base_url="http://localhost:8080/engine-rest", transport=httpx.MockTransport(handler)
    )


def test_reset_clears_root_instances_then_history_then_the_vault(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    mod = script()
    seen: list[str] = []
    vault: list[str] = []
    monkeypatch.setattr(mod, "count_cases", lambda dsn: 3)
    monkeypatch.setattr(mod, "clear_vault", lambda dsn: vault.append(dsn) or 3)
    code = mod.main(
        ["pilot-local", "--yes"],
        env={},
        engine_client=lambda _t: engine(seen, [["a", "b"]], [["a", "b", "sub"]]),
    )
    assert code == 0
    deletes = [s.split("?")[0] for s in seen if s.startswith("DELETE")]
    assert deletes == [
        "DELETE /engine-rest/process-instance/a",
        "DELETE /engine-rest/process-instance/b",
        "DELETE /engine-rest/history/process-instance/a",
        "DELETE /engine-rest/history/process-instance/b",
        "DELETE /engine-rest/history/process-instance/sub",
    ]
    assert "rootProcessInstances=true" in seen[0]  # subprocesses go with their root
    assert vault == ["postgresql://postgres:postgres@localhost:54322/postgres"]
    assert "deleted 3 cases, 2 running and 3 finished" in capsys.readouterr().out


def test_reset_asks_first_and_does_nothing_on_no(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = script()
    touched: list[Any] = []
    monkeypatch.setattr(mod, "count_cases", lambda dsn: 0)
    monkeypatch.setattr(mod, "clear_vault", touched.append)
    code = mod.main(
        ["qsr-local"], env={}, confirm=lambda _q: "n", engine_client=lambda t: touched.append(t)
    )
    assert code == 1 and touched == []


def test_reset_refuses_anything_but_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = script()
    touched: list[Any] = []
    monkeypatch.setattr(mod, "clear_vault", touched.append)
    monkeypatch.setattr(
        mod,
        "targets",
        lambda _env: {
            "pilot-local": mod.Target(
                "pilot-local",
                "postgresql://postgres:pw@db.example.supabase.co:5432/postgres",
                "http://localhost:8080/engine-rest",
                "zm-service",
                "pw",
            )
        },
    )
    assert mod.main(["pilot-local", "--yes"], env={}, engine_client=touched.append) == 2
    assert touched == []
    assert mod.is_local("http://127.0.0.1:8081/engine-rest")
    assert not mod.is_local("https://operaton-pilot.up.railway.app/engine-rest")


def test_reset_finds_the_engine_as_local_run_does() -> None:
    mod = script()
    assert mod.targets({})["pilot-local"].engine == "http://localhost:8080/engine-rest"
    env = {"OPERATON_URL": "http://localhost:8090/engine-rest"}  # .env's, moved
    assert mod.targets(env)["pilot-local"].engine == "http://localhost:8090/engine-rest"
    env["OPERATON_PILOT_PORT"] = "8095"  # a port on the command line wins, as in local-run.sh
    assert mod.targets(env)["pilot-local"].engine == "http://localhost:8095/engine-rest"
    iso = {"OPERATON_ISO_URL": "http://127.0.0.1:8091/engine-rest"}
    assert mod.targets(iso)["qsr-local"].engine == "http://127.0.0.1:8091/engine-rest"


def test_reset_refuses_an_engine_url_from_env_on_another_host() -> None:
    mod = script()
    for env in (
        {"OPERATON_URL": "https://operaton-pilot.up.railway.app/engine-rest"},
        {"OPERATON_PILOT_PORT": "8080@evil.example"},
    ):
        assert mod.main(["pilot-local", "--yes"], env=env, engine_client=pytest.fail) == 2


def test_reset_touches_nothing_when_the_vault_doesnt_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    mod = script()

    def down(_dsn: str) -> int:
        raise mod.psycopg.OperationalError("connection refused")

    monkeypatch.setattr(mod, "count_cases", down)
    code = mod.main(["pilot-local", "--yes"], env={}, engine_client=pytest.fail)
    assert code == 1 and "nothing deleted" in capsys.readouterr().err
