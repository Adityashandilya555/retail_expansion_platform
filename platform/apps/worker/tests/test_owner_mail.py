"""Mail to our own people (issue 727), on a mock Resend."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from zm_api import secrets
from zm_worker import owner_mail

from .test_invites import FakeDb


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("EMAIL_FROM", "Z-Matrix <noreply@example.com>")
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example.com/")


def row(kind: str, **more: Any) -> SimpleNamespace:
    base = {"id": "m1", "kind": kind, "sealed": None, "detail": {}, "name": "Asha"}
    return SimpleNamespace(**{**base, "email": "asha@zm.demo", **more})


def sent(rows: list[SimpleNamespace], status: int = 200) -> tuple[list[dict], FakeDb, Any]:
    mails: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        mails.append(json.loads(request.content))
        return httpx.Response(status, json={})

    db = FakeDb(rows)

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as mail:
            return await owner_mail.send(db, mail)

    return mails, db, asyncio.run(go())


def test_each_mail_says_what_happened_and_what_to_do() -> None:
    link = row("password_link", sealed=secrets.seal({"token": "T0ken"}))
    mails, db, count = sent([link, row("password_changed", detail={"by": "Ben"}),
                             row("sign_in_limit"), row("second_step_set"),
                             row("second_step_off", detail={"by": "Ben"})])  # fmt: skip
    assert count == {"sent": 5}
    assert "asks for a code" in mails[3]["text"] and "Ben removed" in mails[4]["text"]
    assert "https://console.example.com/welcome#T0ken" in mails[0]["text"]
    assert "by a link Ben made for you" in mails[1]["text"]
    assert "a quarter of an hour" in mails[2]["text"]
    assert all("sealed = null, sent_at = now()" in q for q, p in db.ran if "id" in p)


def test_one_that_isnt_sent_waits_and_an_unreadable_link_doesnt() -> None:
    _, db, count = sent([row("sign_in_limit")], status=500)
    assert count == {"unsent": 1}
    [(query, params)] = [(q, p) for q, p in db.ran if "id" in p]
    assert "sent_at" not in query and "500" in params["why"]
    mails, db, count = sent(
        [row("password_link", sealed=Fernet(Fernet.generate_key()).encrypt(b"x"))]
    )
    assert mails == [] and count == {"unsent": 1}
    [(query, _)] = [(q, p) for q, p in db.ran if "id" in p]
    assert "sent_at = now()" in query


def test_every_step_of_a_deletion_is_told_in_words() -> None:
    """Issue 704. A reason may hold braces, which mean nothing."""
    said = {"client": "Example Retail", "by": "Asha", "reason": "{closed}", "due": "2027-01-10T09"}
    kinds = ("client_delete_asked", "client_delete_tomorrow", "client_delete_cancelled",
             "client_deleted", "client_delete_now")  # fmt: skip
    mails, _, count = sent([row(k, detail=said) for k in kinds])
    assert count == {"sent": 5}
    assert mails[0]["subject"] == "Example Retail is going to be deleted on 2027-01-10"
    assert "{closed}" in mails[0]["text"] and "any of you can cancel" in mails[0]["text"]
    assert "last day" in mails[1]["text"] and "goes on as it was" in mails[2]["text"]
    assert "never live" in mails[4]["text"] and "can't be cancelled" in mails[4]["text"]
