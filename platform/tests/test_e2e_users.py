"""The browser e2e suite's users (#57): scripts/e2e_users.py, in the unit run. The suite itself runs
against the local stack (scripts/e2e.sh, CI job zm-e2e)."""

import importlib.util
import json
import re
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/e2e_users.py"
SPECS = {"pilot": ROOT / "e2e/tests/pilot.spec.ts", "qsr": ROOT / "e2e/tests/qsr.spec.ts"}
TEMPLATES = {"pilot": "matrix-retail", "qsr": "qsr"}


def e2e_users() -> ModuleType:
    spec = importlib.util.spec_from_file_location("e2e_users", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("client", ["pilot", "qsr"])
def test_every_role_is_a_level_of_its_clients_template(client: str) -> None:
    template = json.loads(
        (ROOT / f"packages/templates/{TEMPLATES[client]}/workflow.json").read_text()
    )
    levels = {(d["key"], lvl["n"]) for d in template["org"]["departments"] for lvl in d["levels"]}
    roles = e2e_users().CLIENTS[client][2]
    assert {(d, n) for d, n, _ in roles.values()} <= levels


@pytest.mark.parametrize("client", ["pilot", "qsr"])
def test_every_role_a_spec_names_is_seeded(client: str) -> None:
    named = set(re.findall(r'"([a-z]+[0-9])"', SPECS[client].read_text()))
    assert named, "the spec names no role"
    assert named <= set(e2e_users().CLIENTS[client][2])


class FakeConn:
    def __init__(self, updates: list[dict[str, Any]], table: str) -> None:
        self.updates, self.table = updates, table

    async def execute(self, statement: Any, params: dict[str, Any]) -> None:
        sql = str(statement)
        assert self.table in sql, f"wrote outside {self.table}: {sql}"
        self.updates.append({"sql": sql.split(" ")[0], **params})


class FakeDb:
    """A database that takes writes to `table` only: a client's `app.users`, or the control
    plane's `platform.owners`."""

    def __init__(self, table: str = "app.users") -> None:
        self.updates: list[dict[str, Any]] = []
        self.table = table

    @asynccontextmanager
    async def begin(self):  # noqa: ANN202 - an async context manager, as AsyncEngine.begin
        yield FakeConn(self.updates, self.table)


def test_seed_writes_a_fresh_password_per_user_to_a_private_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = e2e_users()
    contexts = {
        slug: SimpleNamespace(client=SimpleNamespace(workspace_code=slug.upper()), db=FakeDb())
        for slug in ("pilot-local", "qsr-local")
    }
    seeded: dict[str, list[dict[str, Any]]] = {}

    class FakeResolver:
        def __init__(self, registry: object) -> None:
            pass

        async def resolve(self, slug: str) -> Any:
            return contexts[slug]

        async def aclose(self) -> None:
            pass

    async def fake_seed(ctx: Any, people: list[dict[str, Any]]) -> list[Any]:
        seeded[ctx.client.workspace_code] = people
        return []

    monkeypatch.setenv(
        "PLATFORM_DATABASE_URL", "postgresql+asyncpg://postgres@localhost:5433/postgres"
    )
    monkeypatch.delenv("LOCAL_CLIENT_SLUG", raising=False)
    monkeypatch.delenv("LOCAL_ISO_CLIENT_SLUG", raising=False)
    platform = FakeDb("platform.owners")
    monkeypatch.setattr(
        module, "PlatformRegistry", lambda: SimpleNamespace(engine=lambda: platform)
    )
    monkeypatch.setattr(module, "Resolver", FakeResolver)
    monkeypatch.setattr(module, "seed_users", fake_seed)
    monkeypatch.setattr(module.auth, "hash_password", lambda p: f"hashed:{p}")
    out = tmp_path / ".auth/users.json"
    monkeypatch.setattr(module, "USERS", out)

    assert module.main([]) == 0

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    written = json.loads(out.read_text())["clients"]
    assert written["qsr"]["code"] == "QSR-LOCAL"
    assert set(written["qsr"]["users"]) == set(module.CLIENTS["qsr"][2])
    # only the client admin role is one (#356's import)
    admins = {u["e"] for db in contexts.values() for u in db.db.updates if u["a"]}
    assert admins == {"pilot.cadmin1@e2e.test"}
    legal3 = written["qsr"]["users"]["legal3"]
    assert legal3["email"] == "qsr.legal3@e2e.test" and legal3["name"] == "E2E Legal L3"
    assert {
        "email": "qsr.legal3@e2e.test",
        "name": "E2E Legal L3",
        "department": "legal",
        "level": 3,
    } in seeded["QSR-LOCAL"]
    # the stored hash is of the password written out, and every user's differs
    updates = contexts["qsr-local"].db.updates
    assert {
        "sql": "update",
        "h": f"hashed:{legal3['password']}",
        "n": "E2E Legal L3",
        "a": False,
        "e": legal3["email"],
    } in updates
    # the owner: upserted into the control plane with a fresh password of its own
    owner = json.loads(out.read_text())["owner"]
    assert owner["email"] == "owner@e2e.test"
    assert platform.updates == [
        {
            "sql": "insert",
            "e": "owner@e2e.test",
            "n": "E2E Owner",
            "h": f"hashed:{owner['password']}",
        }
    ]
    passwords = [u["password"] for c in written.values() for u in c["users"].values()]
    passwords.append(owner["password"])
    assert len(set(passwords)) == len(passwords)


def test_an_unregistered_client_stops_the_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = e2e_users()

    class NoClients:
        def __init__(self, registry: object) -> None:
            pass

        async def resolve(self, slug: str) -> None:
            return None

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(module, "PlatformRegistry", lambda: None)
    monkeypatch.setattr(module, "Resolver", NoClients)
    monkeypatch.setattr(module, "USERS", tmp_path / "users.json")
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://postgres@127.0.0.1:5433/postgres")
    with pytest.raises(SystemExit, match="isn't registered"):
        module.main([])
    assert not (tmp_path / "users.json").exists()


def test_the_sign_ins_go_only_to_their_own_place() -> None:
    module = e2e_users()
    assert module.USERS == ROOT / "e2e/.auth/users.json"
    assert module.main(["/elsewhere/users.json"]) == 2  # no path from the command line


@pytest.mark.parametrize(
    "url",
    [
        "",
        "postgresql://u@db.example.supabase.co:5432/postgres",
        "postgresql://u@10.0.0.5/postgres",
        "::",
    ],
)
def test_it_refuses_any_control_plane_but_this_machines(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = e2e_users()
    monkeypatch.setenv("PLATFORM_DATABASE_URL", url)
    monkeypatch.setattr(module, "USERS", tmp_path / "users.json")
    monkeypatch.setattr(module, "seed", lambda: pytest.fail("seeded a non-local control plane"))
    assert module.main([]) == 1
    assert not (tmp_path / "users.json").exists()


def test_stage_sets_only_a_local_clients_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    module = e2e_users()
    db = FakeDb("platform.clients")

    class Registry:
        def engine(self) -> FakeDb:
            return db

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(module, "PlatformRegistry", Registry)
    monkeypatch.delenv("LOCAL_ISO_CLIENT_SLUG", raising=False)
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://postgres@127.0.0.1:5433/postgres")
    assert module.main(["stage", "qsr", "rehearsal"]) == 0
    assert db.updates == [{"sql": "update", "s": "rehearsal", "slug": "qsr-local"}]
    assert module.main(["stage", "qsr", "releasing"]) == 2  # rehearsal or live only
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://u@db.example.supabase.co/postgres")
    assert module.main(["stage", "qsr", "live"]) == 1
    assert len(db.updates) == 1
