"""The rehearsal cast (#359) without a database: one member per persona, managers and the test
client admin; every rehearsal route refused unless the client is in rehearsal; `seed_users` with
the test password."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import auth, drafts, rehearsal, users
from zm_api.registry import Client

from .conftest import bearer, token
from .test_rehearsal_unit import app_for

TEMPLATE = Path(__file__).resolve().parents[3] / "packages/templates/matrix-retail/workflow.json"


def matrix_retail() -> dict[str, Any]:
    return json.loads(TEMPLATE.read_text())


def test_the_cast_is_one_member_per_persona_with_managers_and_one_admin() -> None:
    cast = rehearsal.cast_of("pilot", matrix_retail())
    people = {r["email"]: r for r in cast}
    assert len(people) == len(cast) == 13  # 6 departments × 2 levels + Management L1
    assert rehearsal.cast_of("pilot", matrix_retail()) == cast  # same persona, same email
    l1, l2 = people["legal.l1@pilot.rehearsal.test"], people["legal.l2@pilot.rehearsal.test"]
    assert (l1["name"], l1["department"], l1["level"]) == ("Legal L1", "legal", 1)
    assert l1["reports_to"] == l2["email"] and l2["reports_to"] is None
    assert [r["email"] for r in cast if r["admin"]] == ["management.l1@pilot.rehearsal.test"]


def test_regions_and_roles_are_members_too() -> None:
    doc = matrix_retail()
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO", "department": "legal"}]
    cast = {r["email"]: r for r in rehearsal.cast_of("pilot", doc)}
    cfo = cast["legal.l2.cfo@pilot.rehearsal.test"]
    assert (cfo["role"], cfo["level"], cfo["admin"]) == ("cfo", 2, False)


def test_without_an_admin_level_the_first_top_level_is_the_admin() -> None:
    doc = matrix_retail()
    doc["org"]["departments"] = [d for d in doc["org"]["departments"] if d["key"] != "management"]
    admins = [r["email"] for r in rehearsal.cast_of("pilot", doc) if r["admin"]]
    assert admins == ["bd.l2@pilot.rehearsal.test"]


@pytest.mark.parametrize("stage", ["live", "releasing"])
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "cast", None),
        ("get", "members", None),
        ("post", "members", {"name": "Asha", "department": "legal", "level": 1}),
    ],
)
def test_every_rehearsal_route_is_a_409_unless_the_client_is_in_rehearsal(
    stage: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    rows: dict[str, Client],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pilot = replace(rows["pilot-local"], stage=stage)
    api = app_for({**rows, "pilot-local": pilot}, monkeypatch)

    async def get_client(_conn: Any, by: str, value: Any) -> Client | None:
        return pilot if (by, value) == ("id", pilot.id) else None

    monkeypatch.setattr(drafts, "get_client", get_client)
    url = f"/owner/clients/{pilot.id}/rehearsal/{path}"
    owner = bearer(token("owner", client=None))
    response = api.request(method, url, json=body, headers=owner)
    assert (response.status_code, response.json()["detail"]) == (409, rehearsal.NOT_REHEARSAL)
    as_user = bearer(token("client"))  # and only the owner
    assert api.request(method, url, json=body, headers=as_user).status_code == 403


def test_seeding_with_the_test_password_marks_rehearsal_users_and_links_managers_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class Conn:
        async def execute(self, sql: object, params: dict[str, Any]) -> Any:
            calls.append((str(sql), params))
            return SimpleNamespace(scalar_one_or_none=lambda: None, scalar_one=uuid.uuid4)

    @asynccontextmanager
    async def begin() -> Any:
        yield Conn()

    async def sync_user(*_: object) -> None:
        return None

    monkeypatch.setattr(users, "sync_user", sync_user)
    ctx = SimpleNamespace(db=SimpleNamespace(begin=begin), client=SimpleNamespace(slug="pilot"))
    rows = [
        {"email": "a@x.test", "name": "A", "department": "legal", "level": 1,
         "reports_to": "b@x.test", "region": "west", "role": "cfo"},
        {"email": "b@x.test", "name": "B", "department": "legal", "level": 2, "admin": True},
    ]  # fmt: skip
    seeded = asyncio.run(users.seed_users(ctx, rows, password="the-pass", rehearsal=True))  # type: ignore[arg-type]
    assert [s.password for s in seeded] == ["the-pass", "the-pass"]
    inserts = [p for s, p in calls if s.startswith("insert into app.users")]
    assert all(p["r"] is True and auth._verify(p["h"], "the-pass") for p in inserts)
    assert any(s.startswith("insert into app.role_holders") and p["r"] == "cfo" for s, p in calls)
    links = [i for i, (s, _) in enumerate(calls) if "reports_to = coalesce" in s]
    assert len(links) == 2 and links[0] > max(  # after both users: B exists when A is linked
        i for i, (s, _) in enumerate(calls) if s.startswith("insert into app.users")
    )
