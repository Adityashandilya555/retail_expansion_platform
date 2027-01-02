"""Setting a client up from `/mcp` (#559) on a real platform database, vault and engine:
`pytest -m integration`. Nothing here runs the provisioning worker or reaches a vendor: a setup
step's outcome is written to the platform database as the worker would.
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import client_setup, people, secrets
from zm_api.errors import ServiceUnavailable
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear

from .test_owner_clients import RUN, owner  # noqa: F401 (the migrated platform + an owner)
from .test_publish import platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars
from .test_uniques_integration import clear, workflow

pytestmark = pytest.mark.integration
CONSOLE = "https://console.example.test"
DOMAIN = "setup.test"


def sql(statement: str, **params: Any) -> list[dict[str, Any]]:
    return asyncio.run(platform_sql(statement, **params))


class Session:
    """An owner's console, and an assistant holding one of their tokens."""

    def __init__(self, http: TestClient) -> None:
        self.http = http
        made = http.post("/owner/tokens", json={"name": "Claude"}).json()
        self.token_id, self.token = made["id"], made["token"]

    def call(self, tool: str, **args: Any) -> dict[str, Any]:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
        }
        answer = self.http.post("/mcp", json=body, headers=headers)
        assert answer.status_code == 200, answer.text
        result = answer.json()["result"]
        found = json.loads(result["content"][0]["text"])
        assert result.get("isError", False) is not found["ok"]
        return found

    def may_create(self, may: bool) -> None:
        url = f"/owner/tokens/{self.token_id}"
        assert self.http.patch(url, json={"may_create_clients": may}).status_code == 204


@pytest.fixture
def session(owner: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:  # noqa: F811
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("CONSOLE_BASE_URL", CONSOLE)
    with TestClient(create_app(), headers={"Authorization": f"Bearer {owner}"}) as http:
        made = Session(http)
        yield made
        http.delete(f"/owner/tokens/{made.token_id}")
    sql("delete from platform.setup_proposals")
    sql("delete from platform.clients where slug like :p", p=f"%{RUN}%")


def name(what: str) -> str:
    return f"{what} {RUN}"


def clients_named(what: str) -> int:
    [row] = sql("select count(*) as n from platform.clients where name = :n", n=name(what))
    return row["n"]


# --- creating a client ---------------------------------------------------------------------------


def test_without_the_right_nothing_exists_until_an_owner_confirms(session: Session) -> None:
    steps = "select count(*) as n from platform.provisioning_steps"
    before = sql(steps)
    said = session.call("propose_client", name=name("Acme"))
    assert said["created"] is False and said["template_key"] == "blank"
    assert clients_named("Acme") == 0 and sql(steps) == before  # nothing for a worker to pick up
    assert name("Acme") in [p["name"] for p in session.call("list_clients")["proposed"]]

    [waiting] = session.http.get("/owner/client-proposals").json()
    assert said["url"] == f"{CONSOLE}/clients/new?proposal={waiting['id']}"
    assert (waiting["proposed_by"], waiting["via"]) == ("Console", "Claude")
    # the owner changes the workspace code before confirming: what they saw is what is made
    body = {k: waiting[k] for k in ("name", "slug", "template_key")}
    body["workspace_code"] = f"MINE-{RUN}"
    url = f"/owner/client-proposals/{waiting['id']}/confirm"
    made = session.http.post(url, json=body)
    assert made.status_code == 201, made.text
    assert made.json()["workspace_code"] == f"MINE-{RUN}" and len(made.json()["steps"]) == 8
    assert session.http.post(url, json=body).status_code == 409
    assert clients_named("Acme") == 1
    assert session.http.get("/owner/client-proposals").json() == []
    [row] = sql("select status, payload, client_id from platform.setup_proposals")
    assert (row["status"], row["payload"], str(row["client_id"])) == (
        "confirmed",
        {},
        made.json()["id"],
    )


def test_two_owners_confirming_at_once_make_one_client(session: Session) -> None:
    session.call("propose_client", name=name("Twice"))
    [p] = session.http.get("/owner/client-proposals").json()

    def confirm(code: str) -> int:
        body = {"name": p["name"], "slug": f"{code}-{RUN}", "template_key": "blank"}
        return session.http.post(
            f"/owner/client-proposals/{p['id']}/confirm", json=body
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(confirm, ("twice-a", "twice-b"))) == [201, 409]
    assert clients_named("Twice") == 1


def test_a_proposal_nobody_decides_on_goes_with_its_name_and_email(session: Session) -> None:
    session.call("propose_client", name=name("Old"))
    session.call("propose_client", name=name("New"))
    old = "created_at = now() - interval '31 days' where key = 'old-" + RUN.lower() + "'"
    sql(f"update platform.setup_proposals set {old}")

    async def go() -> None:
        async with Stack() as stack, stack.registry.engine().begin() as conn:
            await client_setup.expire(conn)

    asyncio.run(go())
    assert [p["name"] for p in session.http.get("/owner/client-proposals").json()] == [name("New")]


def test_with_the_right_it_creates_and_only_the_console_gives_it(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    [listed] = [t for t in session.http.get("/owner/tokens").json() if t["id"] == session.token_id]
    assert listed["may_create_clients"] is False
    asked = {"json": {"may_create_clients": True}}
    mine = {"Authorization": f"Bearer {session.token}"}
    url = f"/owner/tokens/{session.token_id}"
    assert session.http.patch(url, headers=mine, **asked).status_code == 401  # never by a token
    assert session.http.patch(f"/owner/tokens/{uuid.uuid4()}", **asked).status_code == 404

    session.may_create(True)
    said = session.call("propose_client", name=name("Direct"), template_key="matrix-retail")
    assert said["created"] is True and clients_named("Direct") == 1
    setup = session.call("get_client_setup", client_id=said["client_id"])
    assert setup["provisioning"]["now"]["step"] == "supabase_project"
    again = session.call("propose_client", name=name("Direct"))
    assert not again["ok"] and "exists already" in again["summary"]

    [row] = sql("select * from platform.setup_proposals")
    assert (row["status"], row["via"], row["decided_by"]) == ("confirmed", "Claude", None)
    assert (str(row["client_id"]), row["payload"]) == (said["client_id"], {})

    # a looping assistant can't go on making clients: past the day's few, an owner confirms again
    monkeypatch.setattr(client_setup, "MAX_CLIENTS_A_DAY", 1)
    capped = session.call("propose_client", name=name("One more"))
    assert capped["ok"] and capped["created"] is False and clients_named("One more") == 0

    session.may_create(False)
    assert session.call("propose_client", name=name("After"))["created"] is False
    assert clients_named("After") == 0


def test_a_new_proposal_replaces_the_one_the_owner_is_looking_at(session: Session) -> None:
    session.call("propose_client", name=name("Acme"))
    [first] = session.http.get("/owner/client-proposals").json()
    session.call("propose_client", name=name("Acme"), template_key="matrix-retail")
    [second] = session.http.get("/owner/client-proposals").json()
    assert second["id"] != first["id"] and second["template_key"] == "matrix-retail"
    body = {k: first[k] for k in ("name", "slug", "workspace_code", "template_key")}
    stale = session.http.post(f"/owner/client-proposals/{first['id']}/confirm", json=body)
    assert stale.status_code == 409 and clients_named("Acme") == 0
    assert session.http.delete(f"/owner/client-proposals/{second['id']}").status_code == 204
    assert session.http.get("/owner/client-proposals").json() == []


def test_a_template_we_dont_offer_and_a_name_without_letters_are_refused(session: Session) -> None:
    bad = session.call("propose_client", name=name("Acme"), template_key="qsr")
    assert not bad["ok"] and "blank" in bad["summary"]
    assert not session.call("propose_client", name="!!!")["ok"]


def slowly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each write waits a moment, so two calls at once have both counted before either writes."""
    write = client_setup._propose

    async def late(*args: Any) -> uuid.UUID:
        await asyncio.sleep(0.4)
        return await write(*args)

    monkeypatch.setattr(client_setup, "_propose", late)


def test_with_no_room_for_another_client_a_waiting_one_is_still_corrected(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_setup, "MAX_CLIENTS_WAITING", 1)
    assert session.call("propose_client", name=name("Acme"))["ok"]
    refused = session.call("propose_client", name=name("Bolt"))
    assert not refused["ok"] and "Too many" in refused["summary"]
    assert session.call("propose_client", name=name("Acme"), template_key="matrix-retail")["ok"]
    [waiting] = session.http.get("/owner/client-proposals").json()
    assert waiting["template_key"] == "matrix-retail"


def test_two_clients_proposed_at_once_keep_to_the_limit(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_setup, "MAX_CLIENTS_WAITING", 1)
    slowly(monkeypatch)
    with ThreadPoolExecutor(2) as pool:
        said = pool.map(lambda n: session.call("propose_client", name=name(n)), ("Acme", "Bolt"))
        assert sorted(s["ok"] for s in said) == [False, True]
    assert len(session.http.get("/owner/client-proposals").json()) == 1


# --- following and retrying the setup ------------------------------------------------------------


def being_set_up(session: Session) -> str:
    body = {"name": name("New"), "template_key": "blank"}
    return session.http.post("/owner/clients", json=body).json()["id"]


def step(client_id: str, key: str, status: str, error: str | None = None) -> None:
    """What the worker writes after a step."""
    sql(
        "update platform.provisioning_steps set status = cast(:s as platform.step_status),"
        " last_error = :e, attempts = 5 where client_id = :id and step = :k",
        s=status,
        e=error,
        id=client_id,
        k=key,
    )


def test_a_client_still_being_set_up_says_its_step_and_what_failed(session: Session) -> None:
    cid = being_set_up(session)
    step(cid, "supabase_project", "done")
    step(
        cid,
        "vault_migrations",
        "failed",
        "refused: postgresql://postgres:Sup3rSecret@db.x.supabase.co:5432/postgres",
    )
    sql("update platform.clients set status = 'failed' where id = :id", id=cid)
    said = session.call("get_client_setup", client_id=cid)
    now = said["provisioning"]["now"]
    assert (now["step"], now["status"], now["attempts"]) == ("vault_migrations", "failed", 5)
    assert now["error"].startswith("refused:") and "Sup3rSecret" not in json.dumps(said)
    assert "step 2 of 8, setting up its database, failed" in said["summary"]
    assert {x["part"] for x in said["not_read"]} == {
        "connections",
        "nobody_holds",
        "people",
        "email",
    }
    assert "still being set up" in said["not_read"][0]["why"]

    assert session.call("retry_provisioning", client_id=cid)["step"] == "vault_migrations"
    [row] = sql("select status::text as status from platform.clients where id = :id", id=cid)
    assert row["status"] == "provisioning"
    healthy = session.call("retry_provisioning", client_id=cid)
    assert not healthy["ok"] and "no setup step has failed" in healthy["summary"]


@pytest.mark.parametrize("status, key", [("deleting", "delete"), ("ready", "release_to_client")])
def test_a_failed_delete_or_release_is_never_retried_over_mcp(
    session: Session, status: str, key: str
) -> None:
    cid = being_set_up(session)
    sql("update platform.provisioning_steps set status = 'done' where client_id = :i", i=cid)
    sql(
        "insert into platform.provisioning_steps (client_id, step, seq, status)"
        " values (:i, :k, 9, 'failed')",
        i=cid,
        k=key,
    )
    sql(
        "update platform.clients set status = cast(:s as platform.client_status) where id = :i",
        s=status,
        i=cid,
    )
    said = session.call("retry_provisioning", client_id=cid)
    assert not said["ok"] and status in said["summary"]
    [row] = sql("select status::text as s from platform.provisioning_steps where step = :k", k=key)
    assert row["s"] == "failed"


def test_an_unknown_client_is_a_clear_refusal(session: Session) -> None:
    for tool in ("get_client_setup", "retry_provisioning"):
        assert "list_clients" in session.call(tool, client_id=str(uuid.uuid4()))["summary"]
        assert "list_clients" in session.call(tool, client_id="nope")["summary"]


# --- a client that is set up ---------------------------------------------------------------------


def draft() -> dict[str, Any]:
    """The unique tests' flow, whose Handover also calls `erp`, and a role nobody holds."""
    doc = workflow()
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    doc["flows"][0]["stages"][1]["tasks"].append(
        {
            "id": "vendor_push",
            "name": "Create vendor",
            "integration": {
                "connector": "http_post",
                "connection": "erp",
                "inputs": {"site_name": {"field": "site_name"}},
            },
        }
    )
    return doc


@pytest.fixture
def shop(session: Session) -> Iterator[dict[str, Any]]:
    """A client in rehearsal with a published release; `stage` moves it on."""
    clear()
    vault_sql("qsr", "delete from app.memberships")  # people another file left hold levels
    vault_sql("qsr", "delete from app.mail_state")
    cache_clear()

    async def make() -> tuple[uuid.UUID, str]:
        client_id, slug = await register("qsr", "qsr", "rehearsal")
        vault_sql(
            "qsr",
            "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
            json.dumps(draft()),
        )
        async with Stack() as stack:
            await publish(await stack.ctx(slug), stack.registry.engine(), None)
        return client_id, slug

    client_id, slug = asyncio.run(make())
    yield {"id": str(client_id), "slug": slug}
    vault_sql("qsr", "delete from app.users where email like %s", f"%@{DOMAIN}")
    vault_sql("qsr", "delete from app.connections")
    sql("delete from platform.clients where id = :i", i=client_id)
    clear()
    cache_clear()


def go_live(session: Session, shop: dict[str, Any]) -> None:
    sql("update platform.clients set stage = 'live' where id = :i", i=shop["id"])
    session.http.app.state.resolver.forget(shop["slug"])  # type: ignore[attr-defined]


def person(who: str, **over: Any) -> dict[str, Any]:
    levels = [{"department": "bd", "level": 1}]
    return {"name": who.title(), "email": f"{who}@{DOMAIN}", "levels": levels, **over}


def accounts() -> list[tuple]:
    return vault_sql(
        "qsr", "select email, status from app.users where email like %s", f"%@{DOMAIN}"
    )


def test_a_connection_that_isnt_set_is_named_with_the_console_link(
    session: Session, shop: dict[str, Any]
) -> None:
    page = f"{CONSOLE}/clients/{shop['id']}"
    said = session.call("get_client_setup", client_id=shop["id"])
    assert said["connections"] == [
        {"key": "erp", "used_by": ["Create vendor"], "set": False, "set_it_in": page}
    ]
    assert f"Connections not set: erp. A person sets them at {page}" in said["summary"]
    assert said["not_read"] == [] and said["client"]["stage"] == "rehearsal"
    assert {"role": "cfo", "name": "CFO"} in said["nobody_holds"]["roles"]
    assert {"department": "bd", "level": 2, "name": "BD Head"} in said["nobody_holds"]["levels"]
    assert said["email"]["works"] is None and "released" in said["email"]["why"]
    vault_sql("qsr", "insert into app.mail_state (missing) values ('{EMAIL_FROM}')")  # issue 472
    unset = session.call("get_client_setup", client_id=shop["id"])["email"]
    vault_sql("qsr", "delete from app.mail_state")
    assert unset["works"] is False and "EMAIL_FROM" in unset["why"]

    secret = "a-long-shared-secret"
    body = {"url": "https://erp.example.com/hook", "kind": "hmac", "secret": secret}
    url = f"/owner/clients/{shop['id']}/connections/erp"
    assert session.http.put(url, json=body).status_code == 204
    said = session.call("get_client_setup", client_id=shop["id"])
    assert said["connections"] == [{"key": "erp", "used_by": ["Create vendor"], "set": True}]
    assert secret not in json.dumps(said) and "erp.example.com" not in json.dumps(said)


def test_proposed_people_get_an_account_and_invite_only_when_confirmed(
    session: Session, shop: dict[str, Any]
) -> None:
    go_live(session, shop)
    said = session.call(
        "propose_people",
        client_id=shop["id"],
        people=[person("asha", roles=["cfo"]), person("ravi")],
    )
    assert said["ok"] and accounts() == []
    invites = "select count(*) from app.invites i join app.users u on u.id = i.user_id"
    assert vault_sql("qsr", f"{invites} where u.email like %s", f"%@{DOMAIN}") == [(0,)]
    url = f"/owner/clients/{shop['id']}/people-proposals"
    asha, ravi = session.http.get(url).json()
    assert asha["roles"] == ["cfo"] and asha["memberships"][0]["department"] == "bd"
    setup = session.call("get_client_setup", client_id=shop["id"])
    assert setup["people_waiting_for_the_owner"] == 2

    other = f"/owner/clients/{uuid.uuid4()}/people-proposals/{asha['id']}/confirm"
    assert session.http.post(other).status_code == 404  # another client's
    done = session.http.post(f"{url}/{asha['id']}/confirm")
    assert done.status_code == 201, done.text
    assert done.headers["cache-control"] == "no-store"
    assert done.json()["invite_path"].startswith("/invite/") and done.json()["roles"] == ["cfo"]
    assert session.http.post(f"{url}/{asha['id']}/confirm").status_code == 409
    # the client admin invited Ravi meanwhile: confirming doesn't touch what they chose
    vault_sql("qsr", "insert into app.users (email, name) values (%s, 'Ravi')", f"RAVI@{DOMAIN}")
    assert session.http.post(f"{url}/{ravi['id']}/confirm").status_code == 409
    vault_sql("qsr", "delete from app.users where name = 'Ravi'")
    assert session.http.delete(f"{url}/{ravi['id']}").status_code == 204
    assert accounts() == [(f"asha@{DOMAIN}", "invited")]
    assert session.http.get(url).json() == []
    kept = sql("select payload::text || key as t from platform.setup_proposals")
    assert all(DOMAIN not in r["t"] for r in kept)  # decided: their email isn't kept
    setup = session.call("get_client_setup", client_id=shop["id"])
    assert setup["nobody_holds"]["roles"] == [] and setup["people"]["invited"] >= 1

    again = session.call("propose_people", client_id=shop["id"], people=[person("asha")])
    assert not again["ok"] and "here already" in again["errors"][0]["message"]


def test_a_rehearsal_adds_a_test_user_and_a_failure_leaves_the_proposal(
    session: Session, shop: dict[str, Any]
) -> None:
    session.call("propose_people", client_id=shop["id"], people=[person("asha", roles=["cfo"])])
    url = f"/owner/clients/{shop['id']}/people-proposals"
    [asha] = session.http.get(url).json()
    refused = session.http.post(f"{url}/{asha['id']}/confirm")
    assert refused.status_code == 409 and "test password" in refused.json()["detail"]
    assert accounts() == [] and len(session.http.get(url).json()) == 1
    [row] = sql("select secrets from platform.clients where id = :i", i=shop["id"])
    box = {**secrets.unseal(bytes(row["secrets"])), people.TEST_PASSWORD: "a-test-password"}
    sql("update platform.clients set secrets = :s where id = :i", s=secrets.seal(box), i=shop["id"])
    done = session.http.post(f"{url}/{asha['id']}/confirm")
    assert done.status_code == 201, done.text
    assert done.json()["invite_path"] is None and done.json()["rehearsal"] is True
    assert done.json()["roles"] == ["cfo"]
    # one that Release somehow left can't use the shared password on the live client
    [client] = sql("select workspace_code from platform.clients where id = :i", i=shop["id"])
    who = {**client, "email": asha["email"], "password": box[people.TEST_PASSWORD]}

    def again(signed_in: Any) -> Any:  # the cookie is for https only, which the test client isn't
        return session.http.post(
            "/auth/refresh", headers={"Cookie": signed_in.headers["set-cookie"]}
        )

    signed_in = session.http.post("/auth/login", json=who)
    assert signed_in.status_code == 200
    renewed = again(signed_in)
    assert renewed.status_code == 200
    go_live(session, shop)
    assert again(renewed).status_code == 401
    assert session.http.post("/auth/login", json=who).status_code == 401


def test_a_release_waits_for_a_confirmation_that_began_first(
    session: Session, shop: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else its purge could miss the test user that is being added."""
    session.call("propose_people", client_id=shop["id"], people=[person("asha")])
    url = f"/owner/clients/{shop['id']}/people-proposals"
    [asha] = session.http.get(url).json()
    release = "update platform.clients set stage = 'releasing' where id = :i"

    async def invite(ctx: Any, body: people.UserIn, **kwargs: Any) -> people.InviteOut:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(platform_sql(release, i=shop["id"]), 1)
        raise ServiceUnavailable("Enough seen")

    with monkeypatch.context() as mp:
        mp.setattr(people, "invite", invite)
        assert session.http.post(f"{url}/{asha['id']}/confirm").status_code == 503
    sql(release, i=shop["id"])  # over: Release goes on, and nobody is added any more
    assert session.http.post(f"{url}/{asha['id']}/confirm").status_code in {409, 503}
    assert accounts() == []


def test_an_invite_made_while_confirming_is_left_alone(
    session: Session, shop: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    go_live(session, shop)
    session.call("propose_people", client_id=shop["id"], people=[person("asha", roles=["cfo"])])
    url = f"/owner/clients/{shop['id']}/people-proposals"
    [asha] = session.http.get(url).json()
    mine = people.UserIn(email=asha["email"], name="Asha of the client", memberships=[])
    links: list[str | None] = []

    async def invite(ctx: Any, body: people.UserIn, **kwargs: Any) -> people.InviteOut:
        if not links:  # the client admin's, once the confirmation has looked the email up
            links.append((await real(ctx, mine)).invite_path)
        return await real(ctx, body, **kwargs)

    real = people.invite
    monkeypatch.setattr(people, "invite", invite)
    assert session.http.post(f"{url}/{asha['id']}/confirm").status_code == 409
    [(kept, roles, link)] = vault_sql(
        "qsr",
        "select u.name, (select count(*) from app.role_holders h where h.user_id = u.id),"
        " i.token_hash from app.users u join app.invites i on i.user_id = u.id where u.email = %s",
        asha["email"],
    )
    assert (kept, roles) == ("Asha of the client", 0)
    assert link == people._sha(str(links[0]).partition(".")[2])  # their link still works
    assert len(session.http.get(url).json()) == 1  # still there to dismiss


@pytest.mark.parametrize("stage", ["live", "accepted", "rehearsal"])
def test_a_confirmation_that_wasnt_saved_is_finished_by_the_next(
    session: Session, shop: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """The person is in the client's database; the platform's commit then failed."""
    if stage == "rehearsal":
        [row] = sql("select secrets from platform.clients where id = :i", i=shop["id"])
        box = {**secrets.unseal(bytes(row["secrets"])), people.TEST_PASSWORD: "a-test-password"}
        sealed = secrets.seal(box)
        sql("update platform.clients set secrets = :s where id = :i", s=sealed, i=shop["id"])
    else:
        go_live(session, shop)
    session.call("propose_people", client_id=shop["id"], people=[person("asha", roles=["cfo"])])
    url = f"/owner/clients/{shop['id']}/people-proposals"
    [asha] = session.http.get(url).json()

    async def lost(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **kwargs)
        raise ServiceUnavailable("The database went away")

    real = people.invite
    with monkeypatch.context() as mp:
        mp.setattr(people, "invite", lost)
        assert session.http.post(f"{url}/{asha['id']}/confirm").status_code == 503
    assert len(accounts()) == 1 and len(session.http.get(url).json()) == 1
    if stage == "accepted":  # by the link that was emailed
        vault_sql("qsr", "update app.users set status = 'active' where email = %s", asha["email"])
    done = session.http.post(f"{url}/{asha['id']}/confirm")
    assert done.status_code == 201, done.text
    said = done.json()
    assert (said["email"], said["roles"]) == (asha["email"], ["cfo"])
    assert [m["department"] for m in said["memberships"]] == ["bd"]
    assert (said["invite_path"] is not None) == (stage == "live")
    if stage == "live":  # the link it answers is the one that works
        tokens = vault_sql("qsr", "select token_hash from app.invites")
        raw = said["invite_path"].removeprefix("/invite/").partition(".")[2]
        assert (people._sha(raw),) in tokens
    assert len(accounts()) == 1 and session.http.get(url).json() == []


def test_a_full_list_of_people_still_takes_corrections(
    session: Session, shop: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_setup, "MAX_PEOPLE_WAITING", 2)

    def propose(*asked: dict[str, Any]) -> dict[str, Any]:
        return session.call("propose_people", client_id=shop["id"], people=list(asked))

    assert propose(person("asha"), person("ravi"))["ok"]
    assert propose(person("asha", name="Asha K"), person("ravi"))["ok"]
    refused = propose(person("asha", name="Asha Z"), person("mira"))  # one of them is new
    assert not refused["ok"] and "Too many" in refused["summary"]
    waiting = session.http.get(f"/owner/clients/{shop['id']}/people-proposals").json()
    assert sorted(p["name"] for p in waiting) == ["Asha K", "Ravi"]


def test_people_proposed_at_once_keep_to_the_limit(
    session: Session, shop: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_setup, "MAX_PEOPLE_WAITING", 1)
    slowly(monkeypatch)

    def propose(who: str) -> bool:
        said = session.call("propose_people", client_id=shop["id"], people=[person(who)])
        return said["ok"]

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(propose, ("asha", "ravi"))) == [False, True]
    assert len(session.http.get(f"/owner/clients/{shop['id']}/people-proposals").json()) == 1


def test_email_is_said_to_work_or_wait(session: Session, shop: dict[str, Any]) -> None:
    go_live(session, shop)
    vault_sql(
        "qsr",
        "insert into app.users (email, name) values (%s, 'Mail')",
        f"mail@{DOMAIN}",
    )
    vault_sql(
        "qsr",
        "insert into app.invites (user_id, token_hash, sealed, expires_at, created_at)"
        " select id, 'h', 'x', now() + interval '1 day', now() - interval '1 hour'"
        " from app.users where email = %s",
        f"mail@{DOMAIN}",
    )
    said = session.call("get_client_setup", client_id=shop["id"])
    assert said["email"]["works"] is False
    vault_sql("qsr", "update app.invites set sealed = null, sent_at = now()")
    said = session.call("get_client_setup", client_id=shop["id"])
    assert said["email"]["works"] is True
