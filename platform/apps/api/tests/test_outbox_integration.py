"""Rehearsal outbox (#361) on the local stack: `pytest -m integration` after scripts/dev-up.sh.

A client on the qsr vault (pg-iso + operaton-iso: needs no Supabase CLI) in rehearsal: a test
user is added (no invite is sealed, so the invite sender has nothing to send), a notification mail
is due, and the worker's pass calls Resend for none of it but settles the row as suppressed; the
owner reads it in the outbox. Back to live, the same pass mails it.

A live client's unsent mail (#472): listed with its reason, until it goes out."""

import argparse
import asyncio
import json
import uuid
from collections import Counter
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import people, secrets
from zm_api.main import create_app
from zm_api.users import create_owner
from zm_worker import invites, notify

from .conftest import bearer, token
from .test_publish import INI, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

EMAIL = "tester@outbox.test"
VAULT = "qsr"
VERSION = 9361  # a release row only for the case the notification points at


def clear() -> None:
    vault_sql(VAULT, "delete from app.cases where code like %s", "OUTBOX-%")
    vault_sql(VAULT, "delete from app.releases where version = %s", VERSION)
    vault_sql(VAULT, "delete from app.users where email like %s", "%@outbox.test")


@pytest.fixture
def pilot(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[uuid.UUID, str]]:
    for k, v in {
        **env_vars(),
        "EMAIL_FROM": "Z-Matrix <noreply@outbox.test>",
        "CLIENT_APP_BASE_URL": "https://app.outbox.test",
    }.items():
        monkeypatch.setenv(k, v)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    clear()
    client_id, slug = asyncio.run(register(VAULT, VAULT))
    box = asyncio.run(
        platform_sql("select secrets from platform.clients where id = :id", id=client_id)
    )
    sealed = secrets.seal({**secrets.unseal(box[0]["secrets"]), people.TEST_PASSWORD: "x" * 16})
    asyncio.run(
        platform_sql(
            "update platform.clients set stage = 'rehearsal', secrets = :s where id = :id",
            s=sealed,
            id=client_id,
        )
    )
    try:
        yield client_id, slug
    finally:
        asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
        clear()


def mail_pass(
    slug: str, sent: list[dict[str, Any]], refusal: str | None = None
) -> tuple[Counter[str], Counter[str]]:
    """One worker pass of invite mail and notification mail for pilot, on a mock Resend, which
    answers 403 with `refusal` if given."""

    def resend(request: httpx.Request) -> httpx.Response:
        if refusal:
            return httpx.Response(403, json={"message": refusal})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": str(uuid.uuid4())})

    async def go() -> tuple[Counter[str], Counter[str]]:
        async with (
            Stack() as stack,
            httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail,
        ):
            ctx = await stack.ctx(slug)
            out: Counter[str] = Counter()
            await notify.mail_out(ctx, mail, out)
            return await invites.send(ctx, mail), out

    return asyncio.run(go())


def due_mail(user_id: uuid.UUID, code: str = "OUTBOX-1") -> uuid.UUID:
    """A case with one event the person is told of by email and in the app; its id."""
    vault_sql(
        VAULT,
        "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
        " process_keys, sha256) values (%s, %s, '{}', '{}', '{}', '{}', '{}', 'x')"
        " on conflict (version) do nothing",
        VERSION,
        f"outbox-{uuid.uuid4()}",
    )
    case = vault_sql(
        VAULT,
        "insert into app.cases (flow_key, code, release_version, process_instance_id, created_by)"
        " values ('f', %s, %s, %s, %s) returning id",
        code,
        VERSION,
        f"outbox-{uuid.uuid4()}",
        user_id,
    )[0][0]
    event = vault_sql(
        VAULT,
        "insert into app.events (kind, case_id, dedupe) values ('approved', %s, %s) returning id",
        case,
        f"outbox:{uuid.uuid4()}",
    )[0][0]
    vault_sql(
        VAULT,
        "insert into app.notifications (event_id, user_id, channel, case_id, title, link)"
        " select %s, %s, channel, %s, %s, %s from unnest(array['email', 'in_app']) channel",
        event,
        user_id,
        case,
        f"{code} approved",
        f"/app/cases/{code}",
    )
    return case


def test_a_rehearsal_mails_nothing_and_the_owner_reads_the_outbox(
    pilot: tuple[uuid.UUID, str],
) -> None:
    client_id, slug = pilot

    async def setup() -> uuid.UUID:
        async with Stack() as stack:
            ctx = await stack.ctx(slug)
            assert ctx.client.stage == "rehearsal"
            user = await people.invite(ctx, people.UserIn(email=EMAIL, name="Tester"))
            assert (user.status, user.invite_path) == ("active", None)
            return await create_owner(stack.registry, f"owner+{slug}@outbox.test", "O", "x" * 16)

    owner = asyncio.run(setup())
    user_id = vault_sql(VAULT, "select id from app.users where email = %s", EMAIL)[0][0]
    case = due_mail(user_id)
    try:
        sent: list[dict[str, Any]] = []
        invited, mailed = mail_pass(slug, sent)
        assert sent == []  # no Resend call: no invite was sealed, the mail was suppressed
        assert (invited["sent"], mailed["email_suppressed"], mailed["emailed"]) == (0, 1, 0)
        rows = vault_sql(
            VAULT,
            "select channel, sent_at is not null, suppressed_at is not null"
            " from app.notifications where case_id = %s order by channel",
            case,
        )
        assert rows == [("email", True, True), ("in_app", False, False)]  # the bell still shows

        with TestClient(create_app()) as http:
            got = http.get(
                f"/owner/clients/{client_id}/rehearsal/outbox",
                headers=bearer(token("owner", client=None, sub=str(owner))),
            )
        assert got.status_code == 200, got.text
        [mail] = got.json()
        assert (mail["to"], mail["subject"]) == (EMAIL, "OUTBOX-1 approved")
        assert mail["suppressed_at"]

        # live: the next due mail goes out as before
        asyncio.run(
            platform_sql("update platform.clients set stage = 'live' where id = :id", id=client_id)
        )
        vault_sql(
            VAULT,
            "update app.notifications set sent_at = null, suppressed_at = null"
            " where case_id = %s and channel = 'email'",
            case,
        )
        _, mailed = mail_pass(slug, sent)
        assert mailed["emailed"] == 1 and [m["to"] for m in sent] == [[EMAIL]]
    finally:
        asyncio.run(platform_sql("delete from platform.owners where id = :id", id=owner))


def test_mail_that_failed_as_its_case_was_archived_never_goes(
    pilot: tuple[uuid.UUID, str],
) -> None:
    """The archive settles only what isn't being sent just then (issue 555)."""
    client_id, slug = pilot

    async def tester() -> None:
        async with Stack() as stack:
            await people.invite(await stack.ctx(slug), people.UserIn(email=EMAIL, name="Tester"))

    asyncio.run(tester())
    asyncio.run(
        platform_sql("update platform.clients set stage = 'live' where id = :id", id=client_id)
    )
    [[user_id]] = vault_sql(VAULT, "select id from app.users where email = %s", EMAIL)
    case, _live = due_mail(user_id), due_mail(user_id, "OUTBOX-2")
    sent: list[dict[str, Any]] = []
    assert mail_pass(slug, sent, "down")[1] == {"email_failed": 2}
    vault_sql(VAULT, "update app.cases set archived_at = now() where id = %s", case)
    assert mail_pass(slug, sent)[1] == {"email_suppressed": 1, "emailed": 1}
    assert mail_pass(slug, sent)[1] == {}
    assert [m["subject"] for m in sent] == ["OUTBOX-2 approved"]


def test_a_live_clients_unsent_mail_is_listed_with_its_reason(
    pilot: tuple[uuid.UUID, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id, slug = pilot
    asyncio.run(
        platform_sql("update platform.clients set stage = 'live' where id = :id", id=client_id)
    )

    async def make_owner() -> uuid.UUID:
        async with Stack() as stack:
            return await create_owner(stack.registry, f"mail+{slug}@outbox.test", "O", "x" * 16)

    async def report() -> None:
        async with Stack() as stack:
            await invites.report(await stack.ctx(slug))

    owner = asyncio.run(make_owner())
    auth = bearer(token("owner", client=None, sub=str(owner)))
    path = f"/owner/clients/{client_id}"
    body = {"email": EMAIL, "name": "Tester"}
    try:
        with TestClient(create_app()) as http:

            def mail() -> tuple[list[str], list[tuple[str, str, str]]]:
                got = http.get(f"{path}/mail", headers=auth)
                assert got.status_code == 200, got.text
                unsent = got.json()["unsent"]
                return got.json()["missing"], [(m["to"], m["subject"], m["reason"]) for m in unsent]

            vault_sql(VAULT, "delete from app.mail_state")  # as before the worker's first pass
            early = http.post(f"{path}/client-admin", headers=auth, json=body)
            assert early.json()["emailed"] is None

            monkeypatch.delenv("RESEND_API_KEY", raising=False)
            asyncio.run(report())
            invited = http.post(f"{path}/client-admin", headers=auth, json=body)
            assert invited.status_code == 201, invited.text
            assert invited.json()["emailed"] is False and invited.json()["invite_path"]
            case = due_mail(uuid.UUID(invited.json()["id"]))
            both = [(EMAIL, "OUTBOX-1 approved"), (EMAIL, "Invite")]  # newest first
            assert mail() == (["RESEND_API_KEY"], [(*m, "Email isn't set up") for m in both])

            monkeypatch.setenv("RESEND_API_KEY", "re_test")
            asyncio.run(report())
            assert mail() == ([], [])  # waiting for the next pass is no trouble
            mail_pass(slug, [], refusal="The outbox.test domain is not verified")
            why = "The mail service answered 403: The outbox.test domain is not verified"
            assert mail() == ([], [(*m, why) for m in both])

            sent: list[dict[str, Any]] = []
            mail_pass(slug, sent)
            assert sorted(m["subject"] for m in sent)[0] == "OUTBOX-1 approved" and len(sent) == 2
            assert mail() == ([], [])
            assert vault_sql(
                VAULT,
                "select sent_at is not null from app.notifications"
                " where case_id = %s and channel = 'email'",
                case,
            ) == [(True,)]
            again = http.post(f"{path}/client-admin", headers=auth, json=body)
            assert again.json()["emailed"] is True
    finally:
        asyncio.run(platform_sql("delete from platform.owners where id = :id", id=owner))
