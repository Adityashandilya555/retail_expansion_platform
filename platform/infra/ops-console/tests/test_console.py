"""The ops console for real (#87): the image's own nginx running render.sh in front of compose's
`operaton-pilot`, and `zm-worker ops-account` on that engine and the registry. Only neo's page is a
stub here: building it needs npm, which the image's build does."""

import argparse
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet

from zm_api import secrets as sealed
from zm_worker import ops_accounts

pytestmark = pytest.mark.integration

HERE = Path(__file__).resolve().parents[1]
NGINX = re.findall(r"^FROM (\S+)$", (HERE / "Dockerfile").read_text(), re.M)[-1]
PLATFORM = Path(__file__).resolve().parents[3]
PORT = os.environ.get("OPERATON_PILOT_PORT", "8080")
ENGINE = f"http://localhost:{PORT}/engine-rest"
SERVICE = os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only")
REGISTRY = (
    f"postgresql://postgres:postgres@localhost:{os.environ.get('PG_PLATFORM_PORT', 5433)}/postgres"
)
ALLOWED, OTHER = {"X-Real-IP": "203.0.113.7"}, {"X-Real-IP": "198.51.100.9"}
LOCAL = "10.0.0.0/8 172.16.0.0/12 192.168.0.0/16"  # where Docker's port mapping connects from


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture(scope="module")
def console(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Callable[..., httpx.Client]]:
    """Starts a console with these settings: a client on it."""
    www = tmp_path_factory.mktemp("page") / "www"
    (www / "html").mkdir(parents=True)
    (www / "html/index.html").write_text("neo")
    pilot = docker("ps", "-q", "--filter", f"publish={PORT}")
    networks = "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{end}}"
    started, clients = [], []

    def start(**env: str) -> httpx.Client:
        settings = {"OPS_ENGINES": "pilot=http://operaton-pilot:8080", "PORT": "9000"} | env
        flags = [f for k, v in settings.items() for f in ("-e", f"{k}={v}")]
        network = docker("inspect", "-f", networks, pilot)
        box = docker("create", "--network", network, "-p", "127.0.0.1::9000", *flags, NGINX)
        started.append(box)
        docker("cp", str(HERE / "render.sh"), f"{box}:/docker-entrypoint.d/40-zm-ops-console.sh")
        docker("cp", str(www), f"{box}:/var/www")
        docker("start", box)
        address = docker("port", box, "9000").splitlines()[0]
        client = httpx.Client(base_url=f"http://{address}", timeout=30)
        clients.append(client)
        for _ in range(50):
            try:
                if client.get("/health").status_code == 200:
                    return client
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        raise AssertionError(docker("logs", box))

    yield start
    for client in clients:
        client.close()
    for box in started:
        docker("rm", "-f", box)


def test_only_the_allowlist_gets_in_by_the_address_the_edge_saw(
    console: Callable[..., httpx.Client],
) -> None:
    http = console(OPS_ALLOW="203.0.113.0/24", OPS_EDGE=LOCAL)
    for path in ("/", "/config.json", "/engines/pilot/engine-rest/engine"):
        assert http.get(path, headers=OTHER).status_code == 403
        assert http.get(path).status_code == 403  # the proxy's own address is nobody's
    assert http.get("/", headers=ALLOWED).text == "neo"
    assert http.get("/health", headers=OTHER).text == "ok\n"


def test_a_peer_that_isnt_the_edge_cant_claim_an_allowed_address(
    console: Callable[..., httpx.Client],
) -> None:
    http = console(OPS_ALLOW="203.0.113.0/24")  # OPS_EDGE is Railway's, and this machine isn't it
    assert http.get("/", headers=ALLOWED).status_code == 403


def test_a_deep_page_reloads_with_its_config(console: Callable[..., httpx.Client]) -> None:
    http = console(OPS_ALLOW="203.0.113.0/24", OPS_EDGE=LOCAL)
    http.headers.update(ALLOWED)
    assert http.get("/processes/some-id").text == "neo"
    for path in ("/config.json", "/processes/config.json"):  # neo asks beside the page it is on
        config = http.get(path)
        assert config.json()["backends"] == [{"name": "pilot", "url": "/engines/pilot"}]
        assert config.headers["cache-control"] == "no-cache"


@pytest.fixture
def client_row(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[psycopg.Connection, str]]:
    """A registered client whose engine is the pilot's: (registry, slug)."""
    monkeypatch.setenv("PLATFORM_DATABASE_URL", REGISTRY)
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    cfg = Config(str(PLATFORM / "apps/api/alembic.ini"))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    slug = f"ops-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(REGISTRY, autocommit=True) as conn:
        conn.execute(
            "insert into platform.clients (slug, name, workspace_code, template_key, status,"
            " operaton_url, bucket, secrets) values (%s, 'Ops', %s, 'matrix-retail', 'ready', %s,"
            " 'files', %s)",
            (slug, slug.upper(), ENGINE, sealed.seal({"service_account_password": SERVICE})),
        )
        yield conn, slug
        conn.execute("delete from platform.clients where slug = %s", (slug,))


def test_an_ops_person_signs_in_through_the_console_until_removed(
    console: Callable[..., httpx.Client],
    client_row: tuple[psycopg.Connection, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, slug = client_row
    person = f"it-{uuid.uuid4().hex[:8]}"
    user = f"ops-{person}"
    http = console(OPS_ALLOW="203.0.113.0/24", OPS_EDGE=LOCAL)
    http.headers.update(ALLOWED)

    def signs_in(password: str) -> bool:  # as neo's login does (auth.js, verify_credentials)
        answer = http.post(
            "/engines/pilot/engine-rest/identity/verify",
            json={"username": user, "password": password},
            auth=(user, password),
        )
        return answer.status_code == 200 and answer.json()["authenticated"]

    def account(password: str, *args: str) -> None:
        monkeypatch.setenv("OPS_ACCOUNT_PASSWORD", password)
        ops_accounts.cli([person, "--client", slug, *args])

    account("first-password-42")
    assert signs_in("first-password-42")
    account("second-password-42")  # a second run only resets the password
    assert signs_in("second-password-42")
    groups = http.get(
        "/engines/pilot/engine-rest/group",
        params={"member": user},
        auth=(user, "second-password-42"),
    )
    assert [g["id"] for g in groups.json()] == ["operaton-admin"]
    # someone who left loses the account on a suspended client's engine too
    conn.execute("update platform.clients set status = 'suspended' where slug = %s", (slug,))
    account("", "--remove")
    assert not signs_in("second-password-42")
