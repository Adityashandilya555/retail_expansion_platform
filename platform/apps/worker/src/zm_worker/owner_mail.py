"""Mail to our own people (issue 727): a link to set a new password, that a password was changed,
and that an account's sign-ins are used up. The API writes them to `platform.owner_mail`; they wait
there while email isn't set up, and one that can't be sent is tried again each pass for a day. A
link's token is forgotten once it is sent or too old, and never reaches the log."""

import asyncio
import logging
from collections import Counter
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import text

from zm_api import secrets, settings
from zm_api.context import PlatformRegistry
from zm_worker import invites

log = logging.getLogger("zm_worker.owner_mail")


_KEPT = (
    " Until then nothing of theirs is lost, and any of you can cancel it on the client's page: it"
    " then goes on as it was.\n"
)
CLIENT = {
    # issue 701: the nightly copies, and a database that was restored
    "copy_braked": (
        "Many files of {client} are gone",
        "{why}.\n\nThe copies we hold are untouched. See docs/SECURITY.md, Copies, for the way"
        " back.\n",
    ),
    "copy_late": (
        "{client} has had no good copy for two days",
        "The nightly copy of {client}'s files or database hasn't worked for two days. The console"
        " says why, on the page Clients. It is tried again every hour.\n",
    ),
    "own_copy_late": (
        "{client} has had no good copy for two days",
        "Our own database, with every client's entry in it, hasn't been copied for two days:"
        " {why}. It is tried again every hour.\n",
    ),
    "client_went_back": (
        "{client}'s database was restored to an earlier moment",
        "So the daily cleanup of its files is stopped: every file uploaded since then would look"
        " like rubbish. Bring back what is missing first (docs/SECURITY.md, Copies), then allow the"
        " cleanup on the page Clients.\n\nIf none of us restored it, find out who did.\n",
    ),
    # issue 704: every owner hears of each step
    "client_delete_asked": (
        "{client} is going to be deleted on {due}",
        "{by} asked to delete {client}, with the reason: {reason}\n\nNobody there can sign in now,"
        " and their cases stand still. On {due} its engine, database and files are removed."
        + _KEPT,
    ),
    "client_delete_now": (
        "{client} is being deleted",
        "{by} asked to delete {client}, with the reason: {reason}\n\nIt was never live, so its"
        " engine, database and files are removed now. This can't be cancelled.\n",
    ),
    "client_delete_tomorrow": (
        "{client} is deleted tomorrow",
        "{client} is removed for good on {due}. {by} asked for it, with the reason: {reason}\n\n"
        "This is the last day to cancel it." + _KEPT,
    ),
    "client_delete_cancelled": (
        "{client} stays",
        "{by} cancelled the deletion of {client}. It goes on as it was before.\n",
    ),
    "client_deleted": (
        "{client} was deleted",
        "{client} is gone: its engine, its database and its files. Who asked for it, when and why"
        " stays in the console, under Our team.\n",
    ),
}


def words(row: Any) -> tuple[str, str] | None:
    """Subject and text; None for one that can't be written (any more)."""
    hello = f"Hello {row.name},\n\n"
    if row.kind == "password_link":
        base = settings.console_base_url()
        try:
            token = secrets.unseal(row.sealed)["token"] if row.sealed and base else None
        except InvalidToken:
            token = None
        if token is None or base is None:
            return None
        return "Set a new password for the Z-Matrix console", (
            f"{hello}Set a new password here:\n{base.rstrip('/')}/welcome#{token}\n\nThe link"
            " works once, for an hour. If you didn't ask for it, do nothing: your password stays"
            " as it is.\n"
        )
    if row.kind == "password_changed":
        by = (row.detail or {}).get("by")
        how = f", by a link {by} made for you" if by else ""
        return "Your Z-Matrix console password was changed", (
            f"{hello}The password of your account was set just now{how}. Every other browser was"
            " signed out.\n\nIf this wasn't you, ask a colleague to switch your account off at once"
            " on the page Our team.\n"
        )
    if row.kind == "second_step_set":
        return "An authenticator app was set up for your Z-Matrix console account", (
            f"{hello}Your sign-in now asks for a code from an authenticator app, which was set up"
            " just now. Every other browser was signed out.\n\nIf this wasn't you, ask a colleague"
            " to switch your account off at once on the page Our team.\n"
        )
    if row.kind == "second_step_off":
        by = (row.detail or {}).get("by") or "A colleague"
        return "Your Z-Matrix console account needs a new authenticator app", (
            f"{hello}{by} removed the authenticator app and the recovery codes of your account."
            " You set up a new one at your next sign-in.\n\nIf you didn't ask for this, tell them"
            " now.\n"
        )
    if row.kind in CLIENT:
        said = {"by": "Someone", "reason": "", "client": "A client", **(row.detail or {})}
        due = str(said.get("due") or "")[:10]  # the day, as the console says it
        subject, body = CLIENT[row.kind]
        said |= {"due": due}
        return subject.format(**said), hello + body.format(**said)
    if row.kind == "sign_in_limit":
        return "Too many sign-ins to your Z-Matrix console account", (
            f"{hello}Someone tried to sign in to your account so often that it is closed for new"
            " browsers for a quarter of an hour. Browsers you are signed in with go on.\n\nIf this"
            " wasn't you, nothing was opened. Choose a new password if you use this one anywhere"
            " else.\n"
        )
    return None


async def send(engine: Any, mail: httpx.AsyncClient) -> Counter[str]:
    out: Counter[str] = Counter()
    async with engine.begin() as conn:
        await conn.execute(  # a link lives an hour; the rest says nothing after a day
            text(
                "update platform.owner_mail set sealed = null, sent_at = now(),"
                " send_error = coalesce(send_error, 'Too old to send') where sent_at is null"
                " and created_at < now() - case when kind = 'password_link'"
                " then interval '1 hour' else interval '1 day' end"
            )
        )
        rows = (
            await conn.execute(
                text(
                    "select m.id, m.kind, m.sealed, m.detail, o.email::text as email, o.name"
                    " from platform.owner_mail m join platform.owners o on o.id = m.owner_id"
                    " where m.sent_at is null and o.status = 'active' order by m.created_at"
                    " limit 100"
                )
            )
        ).all()
    for row in rows:
        said, error = words(row), None
        if said is None:
            error = "It can't be written any more"
        else:
            try:
                await invites.email(mail, row.email, *said, str(row.id))
            except httpx.HTTPError as e:
                error = invites.why(e)
        if error:
            log.warning("owner mail not sent (%s)", row.kind)
        gone = error is None or said is None
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "update platform.owner_mail set send_error = :why"
                    + (", sealed = null, sent_at = now()" if gone else "")
                    + " where id = :id"
                ),
                {"why": error, "id": row.id},
            )
        out["sent" if error is None else "unsent"] += 1
    return out


async def _pass() -> Counter[str]:
    mail = invites.client()
    if mail is None:
        return Counter()
    registry = PlatformRegistry()
    try:
        return await send(registry.engine(), mail)
    finally:
        await mail.aclose()
        await registry.engine().dispose()


def run_once() -> None:
    """One pass, on a thread of its own: a slow mail service holds up no client's work."""
    if out := asyncio.run(_pass()):
        log.info("owner mail %s", dict(out))
