"""Invite emails (S2-23): sent through Resend only once it is configured; until then the invites
wait, and the worker says why once. Sending from a real vault (on a mock Resend) runs in
apps/api/tests/test_people.py (`-m integration`)."""

import asyncio
import json
import logging
import uuid
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet

from zm_api import secrets
from zm_worker import invites


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    monkeypatch.setenv("EMAIL_FROM", "Z-Matrix <noreply@example.com>")
    monkeypatch.setenv("CLIENT_APP_BASE_URL", "https://app.example.com")


def test_without_resend_settings_nothing_is_sent_and_the_worker_says_so_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for var in invites.MAIL_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("EMAIL_FROM", "Z-Matrix <noreply@example.com>")
    monkeypatch.setattr(invites, "_warned", False)
    with caplog.at_level(logging.WARNING, logger="zm_worker"):
        assert invites.client() is None
        assert invites.client() is None
    assert [r.getMessage() for r in caplog.records] == [
        "invite emails off, invites wait: set RESEND_API_KEY and CLIENT_APP_BASE_URL"
    ]


def test_the_resend_client_sends_the_key_as_a_bearer_token(configured: None) -> None:
    mail = invites.client()
    assert mail is not None
    assert mail.headers["authorization"] == "Bearer re_test_key"
    asyncio.run(mail.aclose())


class FakeDb:
    """`ctx.db` for send(): every query answers `rows`."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.ran: list[tuple[str, dict]] = []

    def connect(self) -> "FakeDb":
        return self

    begin = connect

    async def __aenter__(self) -> "FakeDb":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: object, params: dict | None = None) -> SimpleNamespace:
        self.ran.append((str(sql), params or {}))
        return SimpleNamespace(all=lambda: self.rows)

    def errors(self) -> dict[object, str]:
        """Invite id -> why it wasn't sent, as recorded (#472)."""
        return {p["id"]: p["why"] for sql, p in self.ran if "set send_error" in sql}


def test_the_worker_records_which_mail_settings_are_missing(
    configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = FakeDb([])
    asyncio.run(invites.report(SimpleNamespace(db=db)))
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.setenv("EMAIL_FROM", "")
    asyncio.run(invites.report(SimpleNamespace(db=db)))
    assert [p for sql, p in db.ran if "app.mail_state" in sql] == [
        {"missing": []},
        {"missing": ["RESEND_API_KEY", "EMAIL_FROM"]},
    ]


def test_a_vault_that_cant_be_told_doesnt_stop_the_pass(caplog: pytest.LogCaptureFixture) -> None:
    """Review of #588: it is a notice, and a client's whole pass ran after it."""

    def begin() -> None:
        raise OSError("no such table")

    ctx = SimpleNamespace(db=SimpleNamespace(begin=begin), client=SimpleNamespace(slug="pilot"))
    asyncio.run(invites.report(ctx))
    assert [r.getMessage() for r in caplog.records] == ["couldn't say whether email is set up"]


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (httpx.Response(401, json={"message": "API key is invalid"}), "401: API key is invalid"),
        (httpx.Response(502, text="<html>"), "502"),
        (httpx.Response(422, json=["odd"]), "422"),
    ],
)
def test_why_a_mail_was_not_sent(answer: httpx.Response, why: str) -> None:
    refused = httpx.HTTPStatusError(
        "x", request=httpx.Request("POST", "https://r"), response=answer
    )
    assert invites.why(refused) == f"The mail service answered {why}"
    assert invites.why(httpx.ReadTimeout("x")) == "The mail service didn't answer (ReadTimeout)"


def test_an_invite_sealed_under_another_key_is_unsent_and_the_others_still_go(
    configured: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    old_key = Fernet(Fernet.generate_key())  # e.g. before SECRETS_ENCRYPTION_KEY was rotated
    rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            sealed=old_key.encrypt(json.dumps({"token": "pilot.old-secret"}).encode()),
            email="ana@pilot.test",
            name="Ana",
            status="invited",
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            sealed=secrets.seal({"token": "pilot.new-secret"}),
            email="ben@pilot.test",
            name="Ben",
            status="invited",
        ),
    ]
    who = SimpleNamespace(name="Pilot", slug="pilot", workspace_code="PILOT")
    sent: list[dict] = []

    def resend(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "e1"})

    db = FakeDb(rows)

    async def go() -> Counter[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail:
            return await invites.send(SimpleNamespace(db=db, client=who), mail)

    with caplog.at_level(logging.WARNING, logger="zm_worker"):
        assert asyncio.run(go()) == Counter(unsent=1, sent=1)
    assert [m["to"] for m in sent] == [["ben@pilot.test"]]
    assert "pilot.new-secret" in sent[0]["text"]
    assert db.errors() == {rows[0].id: "The link can't be read any more: invite them again"}
    assert "invite token can't be unsealed" in caplog.text and "secret" not in caplog.text


def mailed(send: object, rows: list[SimpleNamespace], status: int = 200) -> tuple[list, FakeDb]:
    """What `send` posts to Resend for `rows`."""
    sent: list[dict] = []
    db = FakeDb(rows)
    who = SimpleNamespace(name="Pilot", slug="pilot", workspace_code="PILOT")

    def resend(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(status, json={"message": "no"})

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail:
            await send(SimpleNamespace(db=db, client=who), mail)  # type: ignore[operator]

    asyncio.run(go())
    return sent, db


def test_a_password_link_says_who_made_it(
    configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 711: the person's own request, a client admin's link, and a platform owner's."""
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())

    def row(made_by: uuid.UUID | None, maker: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            id=uuid.uuid4(),
            sealed=secrets.seal({"token": "pilot.abc"}),
            email="priya@pilot.test",
            name="Priya",
            status="active",
            made_by=made_by,
            maker=maker,
        )

    rows = [row(None, None), row(uuid.uuid4(), "Asha"), row(uuid.uuid4(), None)]
    own, asha, ours = mailed(invites.send, rows)[0]
    for mail in (own, asha, ours):
        assert mail["subject"] == "Choose a new password for Pilot"
        assert "\nhttps://app.example.com/password/pilot.abc\n" in mail["text"]
        assert "invited" not in mail["text"]
    assert "You asked for a new password" in own["text"] and "in 1 hour" in own["text"]
    assert "Asha made a link for you to choose a new password" in asha["text"]
    assert "in 24 hours" in asha["text"]
    assert "Z-Matrix made a link for you" in ours["text"]


def test_a_changed_password_is_told_with_whose_link_it_was(configured: None) -> None:
    def row(link_by: uuid.UUID | None, maker: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            id=uuid.uuid4(), link_by=link_by, email="p@pilot.test", name="Priya", maker=maker
        )

    rows = [row(None, None), row(uuid.uuid4(), "Asha")]
    (own, asha), db = mailed(invites.send_changes, rows)
    assert own["subject"] == "Your password for Pilot was changed"
    assert "through a link" not in own["text"]
    assert "through a link from Asha" in asha["text"]
    assert list(db.errors().values()) == [None, None]
    _, db = mailed(invites.send_changes, rows[:1], status=403)
    assert db.errors() == {rows[0].id: "The mail service answered 403: no"}
