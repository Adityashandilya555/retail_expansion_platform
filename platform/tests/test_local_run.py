"""Local run for testers (#187): .env.example sources in a shell, the scripts parse, and
reset_local.py clears the engine before the vault and never touches another host."""

import importlib.util
import os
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


def local_env() -> ModuleType:
    spec = importlib.util.spec_from_file_location("local_env", ROOT / "scripts/local_env.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LOCAL = {
    "ENVIRONMENT": "local",
    "PLATFORM_DATABASE_URL": "postgresql+asyncpg://postgres:postgres@localhost:5433/postgres",
    "OPERATON_URL": "http://127.0.0.1:8080/engine-rest",
}


def test_setup_runs_only_against_this_machine() -> None:
    mod = local_env()
    assert mod.refusal(LOCAL) is None
    assert mod.refusal({**LOCAL, "PLATFORM_DATABASE_URL": "postgresql://u:p@[::1]:5433/x"}) is None
    for changed in (
        {"ENVIRONMENT": "test"},
        {"ENVIRONMENT": ""},
        {"PLATFORM_DATABASE_URL": "postgresql://postgres:pw@db.abc.supabase.co:5432/postgres"},
        {"PLATFORM_DATABASE_URL": "postgresql://postgres:pw@localhost.evil.example:5432/x"},
        {"PLATFORM_DATABASE_URL": ""},
        {"OPERATON_URL": "https://operaton-pilot.up.railway.app/engine-rest"},
    ):
        assert mod.refusal({**LOCAL, **changed}), changed
    assert mod.refusal({k: v for k, v in LOCAL.items() if k != "ENVIRONMENT"})


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ("export SECRETS_ENCRYPTION_KEY=abc", True),  # set: a new key would orphan every secret
        ('SECRETS_ENCRYPTION_KEY="abc"', True),
        ("SECRETS_ENCRYPTION_KEY=abc   # local", True),
        ('SECRETS_ENCRYPTION_KEY=""', False),
        ("SECRETS_ENCRYPTION_KEY=''", False),
        ("export SECRETS_ENCRYPTION_KEY=", False),
        ("SECRETS_ENCRYPTION_KEY=   # fill me", False),
    ],
)
def test_the_secret_filler_reads_values_as_the_shell_does(line: str, kept: bool) -> None:
    mod = local_env()
    text, done = mod.fill(f"A=1\n{line}\nB=2\n", {"SECRETS_ENCRYPTION_KEY": lambda: "NEW"})
    assert text.count("SECRETS_ENCRYPTION_KEY") == 1  # replaced in place, never appended twice
    assert ("NEW" in text) is not kept and (done == []) is kept
    assert text.startswith("A=1\n") and text.endswith("B=2\n")
    if not kept:
        assert f"{line.split('SECRETS')[0]}SECRETS_ENCRYPTION_KEY=NEW\n" in text  # export kept


def test_the_secret_filler_appends_a_missing_one_and_fills_the_last_of_two() -> None:
    mod = local_env()
    text, done = mod.fill("A=1", {"JWT_SECRET": lambda: "J"})
    assert (text, done) == ("A=1\nJWT_SECRET=J\n", ["JWT_SECRET"])
    text, _ = mod.fill("JWT_SECRET=old\nJWT_SECRET=\n", {"JWT_SECRET": lambda: "J"})
    assert text == "JWT_SECRET=old\nJWT_SECRET=J\n"  # the shell keeps the last one


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_local_run_stops_before_setup_on_a_remote_database(tmp_path: Path) -> None:
    """The whole script, with a .env for another platform: it stops at the check."""
    (tmp_path / "scripts").mkdir()
    for name in ("local-run.sh", "local_env.py"):
        shutil.copy(ROOT / "scripts" / name, tmp_path / "scripts" / name)
    remote = LOCAL | {"PLATFORM_DATABASE_URL": "postgresql://p:p@db.abc.supabase.co:5432/postgres"}
    env_lines = [f"{k}={v}" for k, v in remote.items()]
    (tmp_path / ".env").write_text(
        "\n".join([*env_lines, "JWT_SECRET=x", "SECRETS_ENCRYPTION_KEY=y"])
    )
    bin_ = tmp_path / "bin"  # a docker that fails the test if the script gets as far as using it
    bin_.mkdir()
    (bin_ / "docker").write_text("#!/bin/sh\necho docker was called >&2; exit 99\n")
    (bin_ / "docker").chmod(0o755)
    run = subprocess.run(
        ["bash", str(tmp_path / "scripts/local-run.sh")],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "UV_PROJECT": str(ROOT), "PATH": f"{bin_}:{os.environ['PATH']}"},
    )
    assert run.returncode != 0
    assert "PLATFORM_DATABASE_URL isn't on this machine" in run.stderr, run.stderr


def test_fill_writes_the_env_file_in_the_current_folder_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    mod = local_env()
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ENVIRONMENT=local\nJWT_SECRET=\n")
    assert mod.main(["fill"]) == 0
    text = (tmp_path / ".env").read_text()
    assert "JWT_SECRET=\n" not in text and "SECRETS_ENCRYPTION_KEY=" in text
    assert "set JWT_SECRET" in capsys.readouterr().out
    assert mod.main(["fill", "../elsewhere/.env"]) == 2  # no path argument


def test_check_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = local_env()
    for k, v in LOCAL.items():
        monkeypatch.setenv(k, v)
    assert mod.main(["check"]) == 0
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert mod.main(["check"]) == 1


def test_reset_reports_what_was_deleted_when_the_engine_goes_away_midway(
    capsys: pytest.MonkeyPatch,
) -> None:
    deleted = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deleted
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "a"}, {"id": "b"}])
        if deleted == 1:
            raise httpx.ConnectError("gone", request=request)
        deleted += 1
        return httpx.Response(204)

    http = httpx.Client(
        base_url="http://localhost:8080/engine-rest", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(SystemExit):
        script().clear_engine(http)
    err = capsys.readouterr().err  # type: ignore[attr-defined]
    assert "deleted 1 running and 0 finished" in err and "scripts/dev-up.sh" in err
    assert "nothing was deleted" not in err
