"""The Sprint 2 demo (#49) against pilot-local, in the run-book's order: a site on the live
release, the invites, the change request, its release, then `--reset` and a second run. Only the
agent's edits are made here by hand."""

import asyncio
import importlib
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import psycopg
import pytest

from zm_api import auth, drafts
from zm_api.context import PlatformRegistry, Resolver

from .conftest import PILOT, PLATFORM_URL, QSR, World, vault_sql

pytestmark = pytest.mark.isolation

OWNER = "demo-s2@isolation.test"
PASSWORD = "a-long-demo-passphrase-49"


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return importlib.import_module("demo_s2")


def platform_sql(statement: str, *params: Any) -> list[tuple]:
    with psycopg.connect(PLATFORM_URL.replace("+asyncpg", ""), autocommit=True) as conn:
        cur = conn.execute(statement, params)
        return cur.fetchall() if cur.description else []


async def add_state_and_district(owner: UUID, request: UUID) -> None:
    """What the agent does for the change request."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    try:
        ctx = await resolver.resolve(PILOT.slug)
        assert ctx is not None
        patch = [
            {"op": "add", "path": f"/fields/{k}", "value": {"type": "text", "label": k.title()}}
            for k in ("state", "district")
        ] + [
            {"op": "add", "path": "/forms/start/sections/0/rows/-", "value": [{"field": k}]}
            for k in ("state", "district")
        ]
        await drafts.apply_change(
            ctx, owner, "test", patch, "Added State and District", change_request_id=request
        )
    finally:
        await resolver.aclose()


def test_the_demo_runs_and_can_be_reset_and_run_again(
    world: World, demo: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    http = world.http
    cast = [
        {"email": world.pilot.email(r), "password": world.pilot.passwords[r]}
        | {"department": d, "level": n}
        for r, (d, n) in PILOT.users.items()
    ]
    [(owner,)] = platform_sql(
        "insert into platform.owners (email, name, password_hash) values (%s, 'Demo', 'x')"
        " on conflict (email) do update set status = 'active' returning id",
        OWNER,
    )
    [(client,)] = platform_sql("select id from platform.clients where slug = %s", PILOT.slug)
    as_owner = {"Authorization": f"Bearer {auth.access_token(owner, 'owner').access_token}"}

    def ok(method: str, path: str, headers: dict[str, str], json: Any = None) -> Any:
        response = http.request(method, path, headers=headers, json=json)
        assert response.status_code < 300, f"{method} {path}: {response.text}"
        return response.json()

    def publish() -> int:
        # the owner passes what stops it (issue 539): the demo proves no path
        checks = f"/owner/clients/{client}/checks"
        for c in ok("GET", checks, as_owner)["checks"]:
            if c["stops"] and c["passable"]:
                why = {"step": "publish", "seen": c["seen"], "reason": "the demo"}
                ok("PUT", f"{checks}/{c['rule']}/pass", as_owner, why)
        body = {"without_sandbox": "no sandbox here"}
        return ok("POST", f"/owner/clients/{client}/publish", as_owner, body)["version"]

    def accept(invite: dict[str, Any]) -> dict[str, str]:
        body = {"token": invite["invite_path"].removeprefix("/invite/"), "password": PASSWORD}
        return {
            "Authorization": f"Bearer {ok('POST', '/auth/invite/accept', {}, body)['access_token']}"
        }

    # an earlier test may have left an open Indiranagar site on this release: seed reuses it
    site, first, _ = demo.seed(http, PILOT.code, cast)
    assert demo.seed(http, PILOT.code, cast) == (site, first, False)  # run again: no second site

    admin_mail, priya_mail = demo.INVITED
    path = f"/owner/clients/{client}/client-admin"
    admin = accept(ok("POST", path, as_owner, {"email": admin_mail, "name": "Client admin"}))
    membership = {"department": "legal", "level": 1, "scope": "own"}
    body = {"email": priya_mail, "name": "Priya", "memberships": [membership]}
    accept(ok("POST", "/app/admin/users", admin, body))

    fields = [{"label": x, "type": "text"} for x in ("State", "District")]
    payload = {"kind": "add_field", "form": "start", "fields": fields}
    request = ok("POST", "/app/admin/change-requests", admin, {"payload": payload})["id"]
    asyncio.run(add_state_and_district(owner, uuid.UUID(request)))
    # the agent's dock marks it in review; here that's by hand, as the edits are
    platform_sql("update platform.change_requests set status = 'in_review' where id = %s", request)
    ok("POST", f"/owner/change-requests/{request}/approve", as_owner, {})
    second = publish()
    assert second > first

    # the site started before has its city, and nothing for the fields added since
    detail = ok("GET", f"/app/cases/{site}", admin)
    shown = {f["label"]: f for s in detail["sections"] for f in s["fields"]}
    assert shown["City"]["value"] == "Bengaluru"
    for label in demo.ADDED:
        assert (shown[label]["value"], shown[label]["since"]) == (None, second)
    with pytest.raises(demo.DemoError, match="--reset"):
        demo.seed(http, PILOT.code, cast)

    args = ["--reset", "--owner", OWNER]
    assert demo.main(["--client", QSR.code, *args, "--yes"]) == 1  # not the demo's template
    assert demo.main(["--client", PILOT.code, *args], confirm=lambda _: "n") == 1
    invited = "select count(*) from app.users where email::text = any(%s)"
    assert vault_sql(PILOT, invited, list(demo.INVITED)) == [(2,)]

    assert demo.main(["--client", PILOT.code, *args, "--yes"]) == 0
    assert vault_sql(PILOT, invited, list(demo.INVITED)) == [(0,)]
    assert vault_sql(PILOT, invited, [u["email"] for u in cast]) == [(len(cast),)]
    assert platform_sql("select 1 from platform.change_requests where id = %s", request) == []
    assert vault_sql(PILOT, "select 1 from app.cases where code = %s", site) == [(1,)]
    assert demo.main(["--client", PILOT.code, *args, "--yes"]) == 0  # nothing left to remove
    assert "unchanged" in capsys.readouterr().out

    third = publish()
    again, version, started = demo.seed(http, PILOT.code, cast)
    assert (version, again != site, started) == (third, True, True)
