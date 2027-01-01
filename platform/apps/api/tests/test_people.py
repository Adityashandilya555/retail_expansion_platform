"""People management (S2-23) on the local stack: `pytest -m integration` after scripts/dev-up.sh.

pilot runs a small legal flow whose one stage offers a Legal L1 and a Legal L2 task in parallel.
The owner invites the client admin; the admin invites Priya (Legal L1), moves and deactivates
her; the owner hands Ana the link the invite answered. Invite emails go through
the worker's sender on a mock Resend, never the real one. The tests share one module world and
run in file order.
"""

import argparse
import asyncio
import json
import logging
import re
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import auth, people, users
from zm_api.main import create_app
from zm_api.operaton import OperatonError
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import create_owner
from zm_worker import invites

from .conftest import bearer, eventually, token
from .test_publish import (
    INI,
    VAULTS,
    ZM_API_PASSWORDS,
    engine_client,
    platform_sql,
    register,
    vault_sql,
)
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

TEMPLATE = Path(__file__).resolve().parents[3] / "packages/templates/qsr/workflow.json"
BASE_URL = "https://app.people.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
ADMIN, PRIYA, DEPUTY = "admin@people.test", "priya@people.test", "deputy@people.test"
ANA = "ana@people.test"
PASSWORD = "a-long-enough-password"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    """qsr with one legal stage: an L1 and an L2 task at once, any legal level may start."""
    doc = json.loads(TEMPLATE.read_text())
    flow = doc["flows"][0]
    flow["start"]["performers"] = [{"department": "legal", "level": 1, "or_above": True}]
    legal = [
        {"id": "ppl_l1", "name": "Licence check", "performer": {"department": "legal", "level": 1}},
        {
            "id": "ppl_l2",
            "name": "Licence review",
            "performer": {"department": "legal", "level": 2},
        },
    ]
    flow["stages"] = [
        {
            "key": "statutory",
            "name": "Statutory licences",
            "department": "legal",
            "tasks": [
                {"key": "licences", "lanes": [[{**t, "form": "qsr_licences"}] for t in legal]}
            ],
        }
    ]
    # the template's KPI pack (S3-41): drop the KPIs that name stages this one-stage flow doesn't
    # have, and the page tiles, trends and department tables (S3-43) that show them
    stages = {s["key"] for s in flow["stages"]}
    doc["kpis"] = [
        k for k in doc.get("kpis", []) if {k.get("from"), k.get("to")} - {None} <= stages
    ]
    keys = {k["key"] for k in doc["kpis"]}

    def fits(t: dict[str, Any]) -> bool:  # a tile or a trend's measure
        return t.get("kpi") in {None, *keys} and t.get("stage", t.get("stage_done")) in {
            None,
            *stages,
        }

    for page in doc.get("apps", {}).get("pages", []):
        for region, blocks in page.get("regions", {}).items():
            kept = []
            for block in blocks:
                props = block.get("props", {})
                if "tiles" in props:
                    props["tiles"] = [t for t in props["tiles"] if fits(t)]
                if "stages" in props:
                    props["stages"] = [s for s in props["stages"] if s in stages]
                if not fits(props.get("measure", {})) or props.get("stages") == []:
                    continue
                kept.append(block)
            page["regions"][region] = kept
    return doc


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", "%@people.test")


def live(memberships: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Memberships as listed: each says whether the live release still has its place (issue 332)."""
    return [{**m, "retired": False} for m in memberships]


@dataclass
class World:
    http: TestClient
    client_id: uuid.UUID
    slug: str
    owner: dict[str, str]
    """The owner's Authorization header."""
    sent: list[dict[str, Any]] = field(default_factory=list)
    """Every email the mock Resend took."""
    ids: dict[str, str] = field(default_factory=dict)
    access: dict[str, dict[str, str]] = field(default_factory=dict)
    """Email → Authorization header from accepting the invite."""

    def send_invites(self, status: int = 200, send: Any = invites.send) -> dict[str, int]:
        """One worker pass of invite emails for pilot, on a mock Resend answering `status`."""

        def resend(request: httpx.Request) -> httpx.Response:
            assert request.url == invites.RESEND_URL
            if status == 200:
                self.sent.append(json.loads(request.content))
            return httpx.Response(status, json={"id": str(uuid.uuid4())})

        async def go() -> dict[str, int]:
            async with (
                Stack() as stack,
                httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail,
            ):
                return dict(await send(await stack.ctx(self.slug), mail))

        return asyncio.run(go())

    def token_for(self, email: str) -> str:
        """The invite token in the last email to `email`."""
        text = next(m["text"] for m in reversed(self.sent) if m["to"] == [email])
        found = re.search(rf"{re.escape(BASE_URL)}/(?:invite|password)/(\S+)", text)
        assert found, text
        return found.group(1)

    def accept(self, email: str, password: str = PASSWORD) -> httpx.Response:
        body = {"token": self.token_for(email), "password": password}
        return self.http.post("/auth/invite/accept", json=body)

    def accept_link(self, invite_path: str) -> httpx.Response:
        """Accepts the link an invite answered (#169), as the invitee opening it would."""
        body = {"token": invite_path.removeprefix("/invite/"), "password": PASSWORD}
        return self.http.post("/auth/invite/accept", json=body)

    def admin(self) -> dict[str, str]:
        return self.access[ADMIN]

    def tasks(self, email: str) -> set[str]:
        response = self.http.get("/app/tasks", headers=self.access[email])
        assert response.status_code == 200, response.text
        return {t["form_key"] for t in response.json()}

    def groups(self, email: str) -> set[str]:
        with engine_client("pilot") as op:
            found = op.get("group", params={"member": self.ids[email]}).json()
        return {g["id"] for g in found}


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in {
            **env_vars(),
            "EMAIL_FROM": "Z-Matrix <noreply@people.test>",
            "CLIENT_APP_BASE_URL": BASE_URL,
        }.items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear_vault()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, uuid.UUID]:
            client_id, slug = await register("pilot", "pilot")
            vault_sql(
                "pilot",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                await publish(await stack.ctx(slug), stack.registry.engine(), None)
                owner = await create_owner(
                    stack.registry, f"owner+{slug}@people.test", "Owner", "x" * 16
                )
            return client_id, slug, owner

        client_id, slug, owner = asyncio.run(setup())
        try:
            # https keeps the Secure refresh cookie
            with TestClient(create_app(), base_url="https://testserver") as http:
                owner_token = bearer(token("owner", client=None, sub=str(owner)))
                yield World(http, client_id, slug, owner_token)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
            asyncio.run(platform_sql("delete from platform.owners where id = :id", id=owner))
            clear_vault()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def test_the_owner_invites_the_client_admin_who_accepts_and_can_sign_in(world: World) -> None:
    body = {"email": ADMIN, "name": "Client Admin"}
    path = f"/owner/clients/{world.client_id}/client-admin"
    response = world.http.post(path, json=body, headers=world.owner)
    assert response.status_code == 201, response.text
    admin = response.json()
    assert (admin["status"], admin["is_client_admin"], admin["memberships"]) == (
        "invited",
        True,
        [],
    )
    world.ids[ADMIN] = admin["id"]
    again = world.http.post(path, json=body, headers=world.owner)  # not accepted yet: a new link
    assert (again.status_code, again.json()["id"]) == (201, admin["id"]), again.text
    assert again.json()["invite_path"] != admin["invite_path"]
    unknown = f"/owner/clients/{uuid.uuid4()}/client-admin"
    assert world.http.post(unknown, json=body, headers=world.owner).status_code == 404

    assert world.send_invites(status=500) == {"unsent": 1}  # kept for the next pass
    assert world.send_invites() == {"sent": 1}
    assert world.send_invites() == {}  # sent once: the token is gone from the database
    email = world.sent[-1]
    assert email["to"] == [ADMIN] and email["from"] == "Z-Matrix <noreply@people.test>"
    assert world.slug.upper() in email["text"]  # the workspace code for later sign-ins
    raw = world.token_for(ADMIN)
    assert again.json()["invite_path"] == f"/invite/{raw}"  # the owner got the emailed link
    stored = vault_sql(
        "pilot",
        "select i.token_hash, i.sealed, i.sent_at from app.invites i join app.users u"
        " on u.id = i.user_id where u.email = %s",
        ADMIN,
    )
    # one invite: the second one replaced the first
    assert len(stored) == 1 and stored[0][1] is None and stored[0][2] is not None
    assert raw.split(".", 1)[1] not in stored[0][0]

    assert world.accept(ADMIN, "short").status_code == 422
    accepted = world.accept(ADMIN)
    assert accepted.status_code == 200, accepted.text
    world.access[ADMIN] = bearer(accepted.json()["access_token"])
    me = world.http.get("/app/me", headers=world.admin()).json()
    assert (me["email"], me["is_client_admin"]) == (ADMIN, True)
    assert world.accept(ADMIN).status_code == 404  # one-time

    login = {"workspace_code": world.slug.upper(), "email": ADMIN, "password": PASSWORD}
    assert world.http.post("/auth/login", json=login).status_code == 200
    assert world.http.post(path, json=body, headers=world.owner).status_code == 409  # active now


def test_the_admin_invites_priya_legal_l1_who_then_sees_legal_tasks(world: World) -> None:
    body = {
        "email": PRIYA,
        "name": "Priya",
        "memberships": [{"department": "legal", "level": 1, "scope": "own"}],
    }
    response = world.http.post("/app/admin/users", json=body, headers=world.admin())
    assert response.status_code == 201, response.text
    world.ids[PRIYA] = response.json()["id"]
    assert world.send_invites() == {"sent": 1}
    accepted = world.accept(PRIYA)
    assert accepted.status_code == 200, accepted.text
    world.access[PRIYA] = bearer(accepted.json()["access_token"])
    assert world.groups(PRIYA) == {"legal__L1"}

    start = {"flow": "store_launch", "values": {"store_name": "Koramangala", "city": "Bengaluru"}}
    started = world.http.post("/app/cases", json=start, headers=world.access[PRIYA])
    assert started.status_code == 201, started.text
    assert eventually(lambda: world.tasks(PRIYA)) == {"zm:ppl_l1"}


def test_listing_filters_by_status_and_never_shows_an_invite_token(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    listings: list[str] = []

    def emails(status: str | None) -> set[str]:
        params = {"status": status} if status else {}
        response = world.http.get("/app/admin/users", params=params, headers=world.admin())
        assert response.status_code == 200, response.text
        listings.append(response.text)
        return {u["email"] for u in response.json()}

    pending = {"email": "pending@people.test", "name": "Pending Person"}
    created = world.http.post("/app/admin/users", json=pending, headers=world.admin())
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"
    secret = created.json()["invite_path"].rsplit(".", 1)[1]  # the token's random part
    assert {ADMIN, PRIYA, "pending@people.test"} <= emails(None)
    assert "pending@people.test" in emails("invited") and PRIYA not in emails("invited")
    assert {ADMIN, PRIYA} <= emails("active")
    listed = world.http.get("/app/admin/users", headers=world.admin()).json()
    priya = next(u for u in listed if u["email"] == PRIYA)
    assert priya["memberships"] == live([{"department": "legal", "level": 1, "scope": "own"}])
    assert all("invite" not in key for key in priya)
    assert not [text for text in listings if secret in text]
    assert caplog.records and not [r for r in caplog.records if secret in str(vars(r))]


def test_an_invite_that_fails_before_answering_leaves_the_old_link_working(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = {"email": "retry@people.test", "name": "Retry Person"}
    first = world.http.post("/app/admin/users", json=person, headers=world.admin())
    assert first.status_code == 201, first.text

    async def read_fails(*_: object, **__: object) -> None:
        raise RuntimeError("the vault stopped answering")

    with monkeypatch.context() as mp:
        mp.setattr(people, "_users", read_fails)  # the read that builds the answer
        again = world.http.post("/app/admin/users", json=person, headers=world.admin())
    assert again.status_code == 500
    accepted = world.accept_link(first.json()["invite_path"])  # nothing was committed
    assert accepted.status_code == 200, accepted.text


def test_deactivated_priya_cant_refresh_and_leaves_legal_l1(world: World) -> None:
    world.http.cookies.clear()
    session = world.http.post(
        "/auth/login",
        json={"workspace_code": world.slug.upper(), "email": PRIYA, "password": PASSWORD},
    )
    assert session.status_code == 200
    path = f"/app/admin/users/{world.ids[PRIYA]}"
    off = world.http.patch(path, json={"status": "deactivated"}, headers=world.admin())
    assert off.status_code == 200, off.text
    assert off.json()["status"] == "deactivated"
    assert world.http.post("/auth/refresh").status_code == 401
    assert world.groups(PRIYA) == set()
    assert world.http.get("/app/tasks", headers=world.access[PRIYA]).status_code == 401

    on = world.http.patch(path, json={"status": "active"}, headers=world.admin())
    assert on.status_code == 200 and on.json()["status"] == "active"
    assert world.groups(PRIYA) == {"legal__L1"}


def test_priya_moved_to_l2_sees_l2_tasks_on_her_next_request(world: World) -> None:
    body = {"memberships": [{"department": "legal", "level": 2, "scope": "own"}]}
    path = f"/app/admin/users/{world.ids[PRIYA]}"
    moved = world.http.patch(path, json=body, headers=world.admin())
    assert moved.status_code == 200, moved.text
    assert world.tasks(PRIYA) == {"zm:ppl_l2"}  # the same access token: no new sign-in
    assert world.groups(PRIYA) == {"legal__L2"}


def test_non_admins_get_403_and_levels_outside_the_release_422(world: World) -> None:
    priya, path = world.access[PRIYA], f"/app/admin/users/{world.ids[PRIYA]}"
    assert world.http.get("/app/admin/users", headers=priya).status_code == 403
    assert world.http.get("/app/admin/departments", headers=priya).status_code == 403
    # #423: steps no one can take, and both actions on them
    assert world.http.get("/app/admin/attention/unreachable", headers=priya).status_code == 403
    for action, body in (
        ("give", {"task_ids": ["t"], "user_id": str(uuid.uuid4()), "reason": "x"}),
        ("offer", {"task_ids": ["t"], "department": "legal", "level": 1}),
    ):
        act = f"/app/admin/attention/unreachable/{action}"
        assert world.http.post(act, json=body, headers=priya).status_code == 403
    # #424: missing details, and the client admin's actions on them
    assert world.http.get("/app/admin/attention/missing-details", headers=priya).status_code == 403
    request = uuid.uuid4()
    for action, body in (("waive", {"reason": "x"}), ("give", {"user_id": str(uuid.uuid4())})):
        act = f"/app/missing-details/{request}/{action}"
        assert world.http.post(act, json=body, headers=priya).status_code == 403
    # a request that isn't asked of them (here: none at all) is 404, never 403
    assert world.http.get(f"/app/missing-details/{request}", headers=priya).status_code == 404
    invite = {"email": "x@people.test", "name": "X"}
    assert world.http.post("/app/admin/users", json=invite, headers=priya).status_code == 403
    assert world.http.patch(path, json={"status": "active"}, headers=priya).status_code == 403

    departments = world.http.get("/app/admin/departments", headers=world.admin()).json()
    legal = next(d for d in departments if d["key"] == "legal")
    assert [lv["n"] for lv in legal["levels"]] == [1, 2, 3]

    l9 = [{"department": "legal", "level": 9, "scope": "own"}]
    ops = [{"department": "ops", "level": 1, "scope": "own"}]
    for memberships in (l9, ops):
        response = world.http.patch(path, json={"memberships": memberships}, headers=world.admin())
        assert response.status_code == 422, response.text
        assert [e["path"] for e in response.json()["errors"]] == ["/memberships/0"]
        created = world.http.post(
            "/app/admin/users", json={**invite, "memberships": memberships}, headers=world.admin()
        )
        assert created.status_code == 422
    assert world.groups(PRIYA) == {"legal__L2"}  # nothing changed

    me = f"/app/admin/users/{world.ids[ADMIN]}"
    assert (
        world.http.patch(me, json={"status": "deactivated"}, headers=world.admin()).status_code
        == 409
    )


def test_an_expired_invite_is_404_until_the_admin_invites_the_person_again(world: World) -> None:
    late = {"email": "late@people.test", "name": "Late Person"}
    first = world.http.post("/app/admin/users", json=late, headers=world.admin())
    assert first.status_code == 201
    world.send_invites()
    old = world.token_for(late["email"])
    never_sent = {"email": "never-sent@people.test", "name": "Never Sent"}
    created = world.http.post("/app/admin/users", json=never_sent, headers=world.admin())
    assert created.status_code == 201
    of_people = " where user_id in (select id from app.users where email in (%s, %s))"
    emails = late["email"], never_sent["email"]
    vault_sql(
        "pilot",
        "update app.invites set expires_at = now() - interval '1 minute'" + of_people,
        *emails,
    )
    assert world.accept(late["email"]).status_code == 404
    bad = {"token": f"{world.slug}.nope", "password": PASSWORD}
    assert world.http.post("/auth/invite/accept", json=bad).status_code == 404
    assert world.send_invites() == {}  # the worker skips expired invites
    sealed = vault_sql("pilot", "select sealed from app.invites" + of_people, *emails)
    assert sealed == [(None,), (None,)]  # and forgets their tokens, even the one never sent

    legal = [{"department": "legal", "level": 1, "scope": "own"}]
    again = {**late, "name": "Late, Again", "memberships": legal}
    reissued = world.http.post("/app/admin/users", json=again, headers=world.admin())
    assert reissued.status_code == 201, reissued.text
    person = reissued.json()
    assert (person["id"], person["name"], person["memberships"]) == (
        first.json()["id"],
        "Late, Again",
        live(legal),
    )
    assert world.send_invites() == {"sent": 1}
    assert world.token_for(late["email"]) != old
    accepted = world.accept(late["email"])
    assert accepted.status_code == 200, accepted.text

    for taken in (late, {"email": PRIYA, "name": "Priya"}):  # active people keep the 409
        response = world.http.post("/app/admin/users", json=taken, headers=world.admin())
        assert response.status_code == 409, response.text

    deputy = {"email": DEPUTY, "name": "Deputy"}
    owner_path = f"/owner/clients/{world.client_id}/client-admin"
    by_owner = world.http.post(owner_path, json=deputy, headers=world.owner)
    assert by_owner.status_code == 201, by_owner.text
    world.ids[DEPUTY] = by_owner.json()["id"]


def test_the_owner_inviting_a_pending_admin_again_keeps_the_memberships_set_for_them(
    world: World,
) -> None:
    legal = [{"department": "legal", "level": 1, "scope": "own"}]
    path = f"/app/admin/users/{world.ids[DEPUTY]}"
    set_legal = world.http.patch(path, json={"memberships": legal}, headers=world.admin())
    assert set_legal.status_code == 200, set_legal.text
    owner_path = f"/owner/clients/{world.client_id}/client-admin"
    again = world.http.post(
        owner_path, json={"email": DEPUTY, "name": "Deputy"}, headers=world.owner
    )
    assert again.status_code == 201, again.text
    assert (again.json()["memberships"], again.json()["is_client_admin"]) == (live(legal), True)


def test_a_client_admin_cant_renew_another_admins_invite_to_take_it_over(world: World) -> None:
    """Renewing an invite kills the old link and answers the new one, so only the owner renews a
    client admin's: otherwise one admin could accept as a pending other."""
    owner_path = f"/owner/clients/{world.client_id}/client-admin"
    renewed = world.http.post(
        owner_path, json={"email": DEPUTY, "name": "Deputy"}, headers=world.owner
    )
    assert renewed.status_code == 201, renewed.text
    for email in (DEPUTY, ADMIN):  # pending or active
        taken = world.http.post(
            "/app/admin/users", json={"email": email, "name": "Mine now"}, headers=world.admin()
        )
        assert taken.status_code == 403, taken.text
        message = "Only the platform owner can invite or re-invite a client admin"
        assert taken.json()["detail"] == message
    accepted = world.accept_link(renewed.json()["invite_path"])  # the owner's link still works
    assert accepted.status_code == 200, accepted.text
    world.access[DEPUTY] = bearer(accepted.json()["access_token"])
    me = world.http.get("/app/me", headers=world.access[DEPUTY]).json()
    assert (me["email"], me["name"], me["is_client_admin"]) == (DEPUTY, "Deputy", True)


def test_a_failed_operaton_mirror_is_retried_by_the_reconciler(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def engine_down(*_: object, **__: object) -> None:
        raise OperatonError("user", None, None)

    path = f"/app/admin/users/{world.ids[PRIYA]}"
    l1 = {"memberships": [{"department": "legal", "level": 1, "scope": "own"}]}
    with monkeypatch.context() as mp:
        mp.setattr(users, "mirror", engine_down)
        assert world.http.patch(path, json=l1, headers=world.admin()).status_code == 502
    assert world.groups(PRIYA) == {"legal__L2"}  # the change is kept; Operaton is behind
    behind = "select unsynced_since is not null from app.users where email = %s"
    assert vault_sql("pilot", behind, PRIYA) == [(True,)]

    async def reconcile() -> Counter[str]:
        async with Stack() as stack:
            return await users.resync(await stack.ctx(world.slug), older_than=0)

    assert asyncio.run(reconcile()) == Counter(mirrored=1)
    assert world.groups(PRIYA) == {"legal__L1"}
    assert vault_sql("pilot", behind, PRIYA) == [(False,)]
    assert asyncio.run(reconcile()) == Counter()  # caught up


def test_two_admins_deactivating_each_other_at_once_leave_one_admin(world: World) -> None:
    pairs = [(ADMIN, DEPUTY), (DEPUTY, ADMIN)]
    pilot = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    # both rows held, so both requests get past the admin check before either changes anything
    with ThreadPoolExecutor(2) as pool, psycopg.connect(pilot) as hold:
        hold.execute("select 1 from app.users where email in (%s, %s) for update", (ADMIN, DEPUTY))
        calls = [
            pool.submit(
                world.http.patch,
                f"/app/admin/users/{world.ids[other]}",
                json={"status": "deactivated"},
                headers=world.access[me],
            )
            for me, other in pairs
        ]
        waiting = "select count(*) from pg_stat_activity where wait_event_type = 'Lock'"
        for _ in range(200):
            if vault_sql("pilot", waiting)[0][0] >= 2:
                break
            time.sleep(0.05)
        hold.rollback()
        statuses = sorted(c.result().status_code for c in calls)
    assert statuses == [200, 409]
    active = vault_sql(
        "pilot",
        "select email from app.users where is_client_admin and status = 'active'"
        " and email in (%s, %s)",
        ADMIN,
        DEPUTY,
    )
    assert len(active) == 1
    # which of the two lost is a race: the survivor reactivates the other, as later tests sign in
    # as ADMIN (`world.admin()`)
    left, gone = (ADMIN, DEPUTY) if active[0][0] == ADMIN else (DEPUTY, ADMIN)
    back = world.http.patch(
        f"/app/admin/users/{world.ids[gone]}", json={"status": "active"}, headers=world.access[left]
    )
    assert back.status_code == 200, back.text


def test_moving_a_role_moves_the_next_lookup(world: World) -> None:
    """AC1: a role is held through `PATCH /users/{id}`; the holder's groups (and so their task
    lookup) gain `role__cfo` on the next request, and re-assigning it moves it, without a
    publish. A role the release doesn't have is 422."""

    async def publish_roles() -> None:
        doc = workflow()
        doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
        doc["flows"][0]["stages"][0]["tasks"][0]["lanes"].append(  # open from the start
            [{"id": "ppl_cfo", "name": "CFO sign-off", "performer": {"role": "cfo"}}]
        )
        vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
        async with Stack() as stack:
            await publish(await stack.ctx(world.slug), stack.registry.engine(), None)

    asyncio.run(publish_roles())
    cache_clear()
    admin = world.admin()
    assert world.http.get("/app/admin/roles", headers=admin).json() == [
        {
            "key": "cfo",
            "name": "CFO",
            "department": None,
            "sees": None,
            "may": [],
            "read_only": False,
        }
    ]
    priya, boss = f"/app/admin/users/{world.ids[PRIYA]}", f"/app/admin/users/{world.ids[ADMIN]}"
    nope = world.http.patch(priya, json={"roles": ["ceo"]}, headers=admin)
    assert nope.status_code == 422
    held = world.http.patch(priya, json={"roles": ["cfo"]}, headers=admin)
    assert held.status_code == 200 and held.json()["roles"] == ["cfo"]
    assert "role__cfo" in world.groups(PRIYA)

    # a case started now: the role's step is in the holder's list and absent for a non-holder
    start = {"flow": "store_launch", "values": {"store_name": "Indiranagar", "city": "Bengaluru"}}
    assert world.http.post("/app/cases", json=start, headers=world.access[PRIYA]).status_code == 201
    # the stage starts as a job: wait for the role's step itself, not just any task of hers
    assert "zm:ppl_cfo" in eventually(lambda: world.tasks(PRIYA), lambda ts: "zm:ppl_cfo" in ts)
    assert "zm:ppl_cfo" not in world.tasks(ADMIN)

    # moved: the next lookups follow, for the open case and for one started after the move
    moved = world.http.patch(boss, json={"roles": ["cfo"]}, headers=admin)
    assert moved.status_code == 200
    assert world.http.patch(priya, json={"roles": []}, headers=admin).json()["roles"] == []
    assert "role__cfo" not in world.groups(PRIYA) and "role__cfo" in world.groups(ADMIN)
    assert "zm:ppl_cfo" in world.tasks(ADMIN)
    assert "zm:ppl_cfo" not in world.tasks(PRIYA)
    again = {**start, "values": {**start["values"], "store_name": "Jayanagar"}}
    assert world.http.post("/app/cases", json=again, headers=world.access[PRIYA]).status_code == 201
    cfo_tasks = eventually(
        lambda: world.http.get("/app/tasks", headers=world.access[ADMIN]).json(),
        lambda ts: [t["form_key"] for t in ts].count("zm:ppl_cfo") == 2,
    )
    assert [t["form_key"] for t in cfo_tasks].count("zm:ppl_cfo") == 2


def test_managers_and_regions_on_people_and_at_case_start(world: World) -> None:
    """Issue 256: with no regions and no manager_of, People shows neither; a published
    `manager_of` flow refuses a start by someone with no manager (422, no case), and starts
    with the manager's id once the admin sets one. With `org.regions`, publish creates the
    `__r_` groups and a membership's region mirrors into its own."""
    admin = world.admin()
    plain = world.http.get("/app/admin/people-settings", headers=admin).json()
    assert plain == {"regions": [], "uses_managers": False, "without_manager": 0}
    assert not any("__r_" in g for g in world.groups(ADMIN))

    async def publish_managers() -> None:
        doc = workflow()
        doc["org"]["regions"] = [{"key": "west", "name": "West"}]
        lane = doc["flows"][0]["stages"][0]["tasks"][0]["lanes"][0][0]
        lane["approval"] = {"chain": [{"approver": {"manager_of": "initiator"}}]}
        vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
        async with Stack() as stack:
            await publish(await stack.ctx(world.slug), stack.registry.engine(), None)

    asyncio.run(publish_managers())
    cache_clear()
    settings = world.http.get("/app/admin/people-settings", headers=admin).json()
    assert settings["regions"] == [{"key": "west", "name": "West"}]
    assert settings["uses_managers"] and settings["without_manager"] >= 1
    with engine_client("pilot") as op:
        assert op.get("group/legal__L2__r_west").status_code == 200

    priya = f"/app/admin/users/{world.ids[PRIYA]}"
    assert (
        world.http.patch(priya, json={"reports_to": world.ids[PRIYA]}, headers=admin).status_code
        == 422
    )
    start = {"flow": "store_launch", "values": {"store_name": "Kothrud", "city": "Pune"}}
    before = vault_sql("pilot", "select count(*) from app.cases")[0][0]
    refused = world.http.post("/app/cases", json=start, headers=world.access[PRIYA])
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"].endswith("has no manager set; ask your client admin")
    assert vault_sql("pilot", "select count(*) from app.cases")[0][0] == before

    set_boss = world.http.patch(priya, json={"reports_to": world.ids[ADMIN]}, headers=admin)
    assert set_boss.status_code == 200 and set_boss.json()["reports_to"] == world.ids[ADMIN]
    loop = world.http.patch(
        f"/app/admin/users/{world.ids[ADMIN]}", json={"reports_to": world.ids[PRIYA]}, headers=admin
    )
    assert loop.status_code == 422
    started = world.http.post("/app/cases", json=start, headers=world.access[PRIYA])
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    with engine_client("pilot") as op:
        (instance,) = op.get(
            "process-instance", params={"businessKey": code, "rootProcessInstances": "true"}
        ).json()
        var = op.get(f"process-instance/{instance['id']}/variables/initiator_manager_1").json()
    assert var["value"] == world.ids[ADMIN]

    member = {"department": "legal", "level": 2, "scope": "own", "region": "west"}
    moved = world.http.patch(priya, json={"memberships": [member]}, headers=admin)
    assert moved.status_code == 200, moved.text
    assert moved.json()["memberships"][0]["region"] == "west"
    assert {"legal__L2", "legal__L2__r_west"} <= world.groups(PRIYA)
    bad = {**member, "region": "north"}
    assert world.http.patch(priya, json={"memberships": [bad]}, headers=admin).status_code == 422


def test_the_owner_hands_ana_the_link_the_invite_answered_and_it_works_once(world: World) -> None:
    """No worker runs here: the link needs no email. Runs last, because Ana becomes one more
    active client admin, which would let both deactivations in the test above pass."""
    path = f"/owner/clients/{world.client_id}/client-admin"
    body = {"email": ANA, "name": "Ana"}
    first, second = (world.http.post(path, json=body, headers=world.owner) for _ in range(2))
    for response in (first, second):
        assert response.status_code == 201, response.text
        assert response.headers["cache-control"] == "no-store"
    link = second.json()
    assert re.fullmatch(rf"/invite/{re.escape(world.slug)}\.[\w-]{{43}}", link["invite_path"])
    left = datetime.fromisoformat(link["invite_expires_at"]) - datetime.now(UTC)
    assert timedelta(days=6, hours=23) < left <= timedelta(days=7)

    killed = world.accept_link(first.json()["invite_path"])
    assert killed.status_code == 404  # the second invite killed it
    accepted = world.accept_link(link["invite_path"])
    assert accepted.status_code == 200, accepted.text
    me = world.http.get("/app/me", headers=bearer(accepted.json()["access_token"])).json()
    assert (me["email"], me["is_client_admin"]) == (ANA, True)
    assert world.accept_link(link["invite_path"]).status_code == 404  # once


# --- a forgotten password (issue 711) -------------------------------------------------------------

NEW = "another-long-password"


def sign_in(world: World, email: str, password: str) -> httpx.Response:
    """From a new browser, with the sign-in limits as new."""
    fresh_limits(world)
    world.http.cookies.clear()
    body = {"workspace_code": world.slug.upper(), "email": email, "password": password}
    return world.http.post("/auth/login", json=body)


def fresh_limits(world: World) -> None:
    state = world.http.app.state  # type: ignore[attr-defined]
    state.sign_in_limit = auth.RateLimit(*auth.SIGN_IN_ACCOUNT)
    state.sign_in_address_limit = auth.RateLimit(*auth.SIGN_IN_ADDRESS)


def forgot(world: World, email: str) -> dict[str, Any]:
    fresh_limits(world)
    body = {"client": world.slug.upper(), "email": email}
    answer = world.http.post("/auth/password/forgot", json=body)
    assert answer.status_code == 202, answer.text
    return answer.json()


def links(email: str) -> list[tuple[Any, ...]]:
    return vault_sql(
        "pilot",
        "select i.token_hash, i.made_by, i.expires_at - i.created_at from app.invites i"
        " join app.users u on u.id = i.user_id where u.email = %s",
        email,
    )


def take(world: World, token_: str, password: str) -> httpx.Response:
    body = {"token": token_, "password": password}
    return world.http.post("/auth/invite/accept", json=body)


def person(world: World, email: str) -> dict[str, Any]:
    listed = world.http.get("/app/admin/users", headers=world.admin()).json()
    return next(p for p in listed if p["email"] == email)


def test_priya_forgot_her_password_and_sets_a_new_one_through_the_link(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    assert sign_in(world, PRIYA, PASSWORD).status_code == 200
    elsewhere = world.http.cookies["zm_refresh"]

    said = forgot(world, PRIYA)
    [(hashed, made_by, valid)] = links(PRIYA)
    assert (made_by, valid) == (None, timedelta(hours=1))
    assert forgot(world, PRIYA.upper()) == said and links(PRIYA)[0][0] == hashed  # within 5 min
    vault_sql(
        "pilot",
        "update app.invites set created_at = now() - interval '6 minutes' where token_hash = %s",
        hashed,
    )
    assert world.send_invites() == {"sent": 1}
    replaced = world.token_for(PRIYA)
    assert replaced.split(".", 1)[1] not in hashed
    forgot(world, PRIYA)
    assert [h for h, *_ in links(PRIYA)] != [hashed]  # one link: the later one
    assert world.send_invites() == {"sent": 1}
    link = world.token_for(PRIYA)

    assert take(world, replaced, NEW).status_code == 404
    assert take(world, link, "short").status_code == 422
    assert sign_in(world, PRIYA, PASSWORD).status_code == 200  # nothing changed yet
    world.http.cookies.clear()
    done = take(world, link, NEW)
    assert done.status_code == 200, done.text
    me = world.http.get("/app/me", headers=bearer(done.json()["access_token"])).json()
    assert me["email"] == PRIYA
    assert world.http.post("/auth/refresh").status_code == 200  # her new session
    world.http.cookies.clear()
    cookie = {"cookie": f"zm_refresh={elsewhere}"}
    assert world.http.post("/auth/refresh", headers=cookie).status_code == 401
    assert sign_in(world, PRIYA, PASSWORD).status_code == 401
    assert sign_in(world, PRIYA, NEW).status_code == 200
    assert take(world, link, PASSWORD).status_code == 404  # once
    assert sign_in(world, PRIYA, NEW).status_code == 200

    shown = person(world, PRIYA)["password_set"]
    assert shown["link_from"] is None
    assert datetime.now(UTC) - datetime.fromisoformat(shown["at"]) < timedelta(minutes=5)
    assert world.send_invites(status=500, send=invites.send_changes) == {"unsent": 1}
    assert world.send_invites(send=invites.send_changes) == {"sent": 1}
    assert world.send_invites(send=invites.send_changes) == {}
    assert "was changed" in world.sent[-1]["subject"] and world.sent[-1]["to"] == [PRIYA]
    logged = " ".join(str(vars(r)) for r in caplog.records)
    for secret in (link, link.split(".", 1)[1], NEW, PASSWORD):
        assert secret not in logged
    world.access[PRIYA] = bearer(done.json()["access_token"])


def test_who_gets_no_link_hears_the_same(world: World) -> None:
    said = forgot(world, "nobody@people.test")
    for email, state in (
        ("gone@people.test", "'deactivated', false"),
        ("tester@people.test", "'active', true"),
        ("new@people.test", "'invited', false"),
    ):
        vault_sql(
            "pilot",
            f"insert into app.users (email, name, status, rehearsal) values (%s, 'X', {state})",
            email,
        )
        assert forgot(world, email) == said
        assert links(email) == []
    [(robot,)] = vault_sql("pilot", "select email from app.users where is_system")
    assert forgot(world, robot) == said and links(robot) == []
    fresh_limits(world)
    body = {"client": "NO-SUCH-CODE", "email": PRIYA}
    assert world.http.post("/auth/password/forgot", json=body).json() == said
    assert links(PRIYA) == []
    assert world.send_invites() == {}


def test_an_expired_link_changes_nothing_and_two_uses_at_once_are_one(world: World) -> None:
    forgot(world, PRIYA)
    world.send_invites()
    link = world.token_for(PRIYA)
    expire = "update app.invites set expires_at = now() + %s::interval where token_hash = %s"
    [(hashed, *_)] = links(PRIYA)
    vault_sql("pilot", expire, "-1 minute", hashed)
    assert take(world, link, PASSWORD).status_code == 404
    assert sign_in(world, PRIYA, NEW).status_code == 200
    vault_sql("pilot", expire, "1 hour", hashed)

    pilot = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    choices = ["first-long-password", "second-long-password"]
    # her row held, so both are past the first look at the link before either takes it
    with ThreadPoolExecutor(2) as pool, psycopg.connect(pilot) as hold:
        hold.execute("select 1 from app.users where email = %s for update", (PRIYA,))
        calls = [pool.submit(take, world, link, c) for c in choices]
        waiting = "select count(*) from pg_stat_activity where wait_event_type = 'Lock'"
        for _ in range(200):
            if vault_sql("pilot", waiting)[0][0] >= 2:
                break
            time.sleep(0.05)
        else:
            pytest.fail("both never waited at once")
        hold.rollback()
        statuses = [c.result().status_code for c in calls]
    assert sorted(statuses) == [200, 404]
    for choice, status in zip(choices, statuses, strict=True):
        assert sign_in(world, PRIYA, choice).status_code == (200 if status == 200 else 401)


def test_a_refresh_under_way_doesnt_outlive_a_new_password(world: World) -> None:
    forgot(world, PRIYA)
    world.send_invites()
    link = world.token_for(PRIYA)
    uid = world.ids[PRIYA]
    add = (
        "insert into app.refresh_tokens (user_id, token_hash, family, expires_at)"
        " values (%s, %s, %s, now() + interval '1 day')"
    )
    family, old, new = str(uuid.uuid4()), uuid.uuid4().hex, uuid.uuid4().hex
    vault_sql("pilot", add, uid, old, family)
    pilot = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    with ThreadPoolExecutor(1) as pool, psycopg.connect(pilot) as refresh:  # as `auth._rotate`
        refresh.execute("select 1 from app.refresh_tokens where token_hash = %s for update", (old,))
        call = pool.submit(take, world, link, NEW)
        waiting = "select count(*) from pg_stat_activity where wait_event_type = 'Lock'"
        for _ in range(200):
            if vault_sql("pilot", waiting)[0][0] >= 1:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the new password never waited for the refresh")
        refresh.execute(
            "update app.refresh_tokens set revoked_at = now() where token_hash = %s", (old,)
        )
        refresh.execute(add, (uid, new, family))
        refresh.commit()
        assert call.result().status_code == 200
    left = "select count(*) from app.refresh_tokens where family = %s and revoked_at is null"
    assert vault_sql("pilot", left, family) == [(0,)]


def test_a_link_an_admin_made_is_the_persons_to_use_and_people_shows_whose_it_was(
    world: World,
) -> None:
    path = f"/app/admin/users/{world.ids[PRIYA]}"
    made = world.http.post(f"{path}/password-link", headers=world.admin())
    assert made.status_code == 201, made.text
    assert made.headers["cache-control"] == "no-store"
    first = made.json()["invite_path"]
    assert first.startswith(f"/password/{world.slug}.")
    [(_, made_by, valid)] = links(PRIYA)
    assert (str(made_by), valid) == (world.ids[ADMIN], timedelta(hours=24))
    assert world.send_invites() == {"sent": 1}
    assert "Client Admin made a link for you" in world.sent[-1]["text"]

    # deactivated: the link is gone, also once they are active again
    for status in ("deactivated", "active"):
        changed = world.http.patch(path, json={"status": status}, headers=world.admin())
        assert changed.status_code == 200, changed.text
        assert take(world, first.removeprefix("/password/"), PASSWORD).status_code == 404
        if status == "deactivated":
            refused = world.http.post(f"{path}/password-link", headers=world.admin())
            assert refused.status_code == 409

    again = world.http.post(f"{path}/password-link", headers=world.admin()).json()
    assert "password_set" in again and again["status"] == "active"
    done = take(world, again["invite_path"].removeprefix("/password/"), PASSWORD)
    assert done.status_code == 200, done.text
    assert person(world, PRIYA)["password_set"]["link_from"] == "Client Admin"
    assert world.send_invites(send=invites.send_changes)["sent"] >= 1
    assert "through a link from Client Admin" in world.sent[-1]["text"]
    world.access[PRIYA] = bearer(done.json()["access_token"])


def test_only_the_owner_makes_a_client_admins_link(world: World) -> None:
    def ask(path: str, headers: dict[str, str]) -> httpx.Response:
        return world.http.post(f"{path}/password-link", headers=headers)

    for admin in (DEPUTY, ADMIN):
        refused = ask(f"/app/admin/users/{world.ids[admin]}", world.admin())
        assert refused.status_code == 403, refused.text
        assert links(admin) == []
    assert ask(f"/app/admin/users/{world.ids[ADMIN]}", world.access[PRIYA]).status_code == 403
    assert ask(f"/app/admin/users/{uuid.uuid4()}", world.admin()).status_code == 404

    client = f"/owner/clients/{world.client_id}"
    assert ask(f"{client}/users/{world.ids[PRIYA]}", world.owner).status_code == 403
    assert ask(f"{client}/users/{uuid.uuid4()}", world.owner).status_code == 404
    other = f"/owner/clients/{uuid.uuid4()}"
    assert ask(f"{other}/users/{world.ids[DEPUTY]}", world.owner).status_code == 404
    assert world.http.get(f"{other}/client-admins", headers=world.owner).status_code == 404
    listed = world.http.get(f"{client}/client-admins", headers=world.owner).json()
    emails = {p["email"] for p in listed}
    assert {ADMIN, DEPUTY} <= emails and PRIYA not in emails

    made = ask(f"{client}/users/{world.ids[DEPUTY]}", world.owner)
    assert made.status_code == 201, made.text
    assert made.headers["cache-control"] == "no-store"
    world.send_invites()
    assert "Z-Matrix made a link for you" in world.sent[-1]["text"]
    fresh_limits(world)
    done = take(world, made.json()["invite_path"].removeprefix("/password/"), NEW)
    assert done.status_code == 200, done.text
    assert person(world, DEPUTY)["password_set"]["link_from"] == "Z-Matrix"


def test_the_history_of_passwords_cant_be_rewritten(world: World) -> None:
    api = f"postgresql://zm_api:{ZM_API_PASSWORDS['pilot']}@localhost:{VAULTS['pilot']}/postgres"
    for statement in (
        "update app.password_changes set link_by = null",
        "update app.password_changes set at = now()",
        "delete from app.password_changes",
    ):
        with psycopg.connect(api) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement)


def test_seed_still_returns_every_password_when_mirroring_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#187: the users are committed before Operaton is asked; an engine that is down only marks
    them unsynced, and the generated passwords still come back (a second run would say
    "unchanged"). Fake database and engine: no stack needed."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    statements: list[str] = []
    commits: list[int] = []

    class Result:
        def __init__(self, found: object) -> None:
            self.found = found

        def first(self) -> object:  # the lookup by email: no one has it yet
            return None if self.found == "new" else self.found

        def scalar_one_or_none(self) -> object:  # the insert's `returning id`
            return uuid.uuid4()

        def scalar_one(self) -> object:
            return uuid.uuid4()

    class Conn:
        async def execute(self, sql: object, params: object = None) -> Result:
            statements.append(str(sql))
            return Result("new")

    @asynccontextmanager
    async def begin() -> Any:
        yield Conn()
        commits.append(len(statements))  # the transaction ended: committed

    async def engine_down(*_: object, **__: object) -> None:
        raise OperatonError("user", None, None)

    monkeypatch.setattr(users, "sync_user", engine_down)
    ctx = SimpleNamespace(db=SimpleNamespace(begin=begin), client=SimpleNamespace(slug="pilot"))
    people_ = [
        {"email": "a@x.test", "name": "A", "department": "legal", "level": 1},
        {"email": "b@x.test", "name": "B", "department": "legal", "level": 2},
    ]
    seeded = asyncio.run(users.seed_users(ctx, people_))  # type: ignore[arg-type]
    assert [s.email for s in seeded] == ["a@x.test", "b@x.test"]
    assert all(s.password for s in seeded)  # every new user's password comes back
    assert commits[0] == 6  # both users and their memberships were written before any mirror call
    marked = [s for s in statements if "unsynced_since" in s]
    assert len(marked) == 2  # and each is left to the reconciler


def test_a_held_retired_membership_saves_unchanged_and_keeps_its_tasks(world: World) -> None:
    """Issue 333: Asha holds a department the live release dropped (`ops`). The client admin adds
    Legal L1 and saves her row with ops unchanged: it saves, ops is listed as retired, and she
    still gets a task waiting on `ops__L1` (one of a site left on an older release). A changed
    ops membership is still refused, and dropping it takes its group away."""
    (uid,) = vault_sql(
        "pilot",
        "insert into app.users (email, name, status) values (%s, 'Asha', 'active') returning id",
        "asha@people.test",
    )[0]
    vault_sql(
        "pilot",
        "insert into app.memberships (user_id, department, level, scope) values (%s, 'ops', 1,"
        " 'own')",
        uid,
    )
    ops = {"department": "ops", "level": 1, "scope": "own", "region": None}
    legal = {"department": "legal", "level": 1, "scope": "own", "region": None}
    path = f"/app/admin/users/{uid}"
    task_id = f"zmretired{uuid.uuid4().hex[:12]}"
    with engine_client("pilot") as op:
        op.post("task/create", json={"id": task_id, "name": "v1 step"}).raise_for_status()
        link = {"groupId": "ops__L1", "type": "candidate"}
        op.post(f"task/{task_id}/identity-links", json=link).raise_for_status()
    try:
        saved = world.http.patch(path, json={"memberships": [ops, legal]}, headers=world.admin())
        assert saved.status_code == 200, saved.text

        listed = world.http.get("/app/admin/users", headers=world.admin()).json()
        asha = next(p for p in listed if p["id"] == str(uid))
        kept = {m["department"]: m["retired"] for m in asha["memberships"]}
        assert kept == {"ops": True, "legal": False} and not asha["unassigned"]

        with engine_client("pilot") as op:
            found = op.get("group", params={"member": str(uid)}).json()
            waiting = op.get("task", params={"candidateUser": str(uid), "taskId": task_id}).json()
        assert {g["id"] for g in found} >= {"ops__L1", "legal__L1"}
        assert [t["id"] for t in waiting] == [task_id]  # still hers through the retired group

        changed = world.http.patch(
            path, json={"memberships": [{**ops, "level": 2}, legal]}, headers=world.admin()
        )
        assert changed.status_code == 422, changed.text

        dropped = world.http.patch(path, json={"memberships": [legal]}, headers=world.admin())
        assert dropped.status_code == 200, dropped.text
        with engine_client("pilot") as op:
            found = op.get("group", params={"member": str(uid)}).json()
        assert "ops__L1" not in {g["id"] for g in found}
    finally:
        with engine_client("pilot") as op:
            op.delete(f"task/{task_id}")
        vault_sql("pilot", "delete from app.users where id = %s", uid)
