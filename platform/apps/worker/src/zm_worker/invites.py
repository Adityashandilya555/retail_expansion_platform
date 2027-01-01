"""Invite emails (S2-23): each ready client's unsent invites, through Resend's REST API. And the
links to choose a new password (issue 711), and the word that one was chosen (`send_changes`).

The API seals each invite's one-time token into `app.invites.sealed` (`zm_api.people`). This sends
`CLIENT_APP_BASE_URL/invite/<token>` from `EMAIL_FROM`, then forgets the token (`sealed` null, so
only its hash is left), as it does an expired invite's. Until RESEND_API_KEY, EMAIL_FROM and
CLIENT_APP_BASE_URL are all set the invites wait; a failed send is tried again on the next pass.
The console says which are missing (`report`), and why each mail hasn't gone (`why`; #472).
Tokens never reach the log.
"""

import logging
import os
from collections import Counter
from typing import Any
from uuid import UUID

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import text

from zm_api import people, secrets
from zm_api.context import ClientContext
from zm_api.registry import Client

log = logging.getLogger("zm_worker.invites")

RESEND_URL = "https://api.resend.com/emails"
MAIL_ENV = ("RESEND_API_KEY", "EMAIL_FROM", "CLIENT_APP_BASE_URL")
_warned = False


def missing() -> list[str]:
    return [v for v in MAIL_ENV if not os.environ.get(v)]


async def report(ctx: ClientContext) -> None:
    """Tells the client's API which mail settings this worker lacks; writes only a change. Only a
    notice: one that can't be written is logged, and the client's pass goes on."""
    try:
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "insert into app.mail_state (missing) values (:missing) on conflict (id)"
                    " do update set missing = excluded.missing"
                    " where app.mail_state.missing <> excluded.missing"
                ),
                {"missing": missing()},
            )
    except Exception:
        log.exception("couldn't say whether email is set up", extra={"client": ctx.client.slug})


def why(e: httpx.HTTPError) -> str:
    """Why a mail wasn't sent, for the owner: Resend's own words when it gives them."""
    if not isinstance(e, httpx.HTTPStatusError):
        return f"The mail service didn't answer ({type(e).__name__})"
    try:
        said = str(e.response.json()["message"])[:200]
    except (ValueError, KeyError, TypeError):
        said = ""
    return f"The mail service answered {e.response.status_code}" + (f": {said}" if said else "")


def client() -> httpx.AsyncClient | None:
    """An HTTP client holding the Resend key; None (said once) while email isn't configured."""
    global _warned
    if unset := missing():
        if not _warned:
            log.warning("invite emails off, invites wait: set %s", " and ".join(unset))
            _warned = True
        return None
    key = os.environ["RESEND_API_KEY"]
    return httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=10)


def mails_people(client: Client) -> bool:
    """Issue 361: only a live client's people get email. A rehearsal's have made-up addresses, or
    real ones a client admin added for a try-out: every mail path to them asks this first."""
    return client.stage == "live"


async def email(
    mail: httpx.AsyncClient, to: str, subject: str, body: str, key: str | None = None
) -> None:
    """One plain-text email through Resend, from `EMAIL_FROM`; raises `httpx.HTTPError` when it
    isn't sent. The same `key` on a retry sends once (Resend, within 24 h)."""
    response = await mail.post(
        RESEND_URL,
        json={"from": os.environ["EMAIL_FROM"], "to": [to], "subject": subject, "text": body},
        headers={"Idempotency-Key": key} if key else {},
    )
    response.raise_for_status()


async def _unsent(ctx: ClientContext, invite_id: UUID, reason: str) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text("update app.invites set send_error = :why where id = :id"),
            {"id": invite_id, "why": reason},
        )


def _invited(who: Client, row: Any, site: str, token: str) -> tuple[str, str]:
    return (
        f"You're invited to {who.name} on Z-Matrix",
        f"Hello {row.name},\n\nSet your password to join {who.name} on Z-Matrix:\n"
        f"{site}/invite/{token}\n\nThe link works once and expires in 7 days. After that, sign in"
        f" with the workspace code {who.workspace_code} and this email address.\n",
    )


def _password_link(who: Client, row: Any, site: str, token: str) -> tuple[str, str]:
    asked = row.made_by is None
    opening = (
        f"You asked for a new password for {who.name} on Z-Matrix. Choose it here:"
        if asked
        else f"{row.maker or people.US} made a link for you to choose a new password for"
        f" {who.name} on Z-Matrix:"
    )
    unasked = (
        "If you didn't ask for it, ignore this email: your password stays as it is."
        if asked
        else "If you didn't expect it, tell your administrator: your password stays as it is"
        " until someone uses the link."
    )
    return (
        f"Choose a new password for {who.name}",
        f"Hello {row.name},\n\n{opening}\n{site}/password/{token}\n\nThe link works once and"
        f" expires in {'1 hour' if asked else '24 hours'}. {unasked}\n",
    )


async def send(ctx: ClientContext, mail: httpx.AsyncClient) -> Counter[str]:
    """Email every unsent, unexpired invite of a still-invited person, and password link of an
    active one: counts `sent`, `unsent`."""
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.invites set sealed = null"
                " where sealed is not null and expires_at <= now()"
            )
        )
        rows = (
            await conn.execute(
                text(
                    "select i.id, i.sealed, u.email, u.name, u.status, i.made_by,"
                    " b.name as maker from app.invites i join app.users u on u.id = i.user_id"
                    " left join app.users b on b.id = i.made_by where i.sealed is not null"
                    " and i.expires_at > now() and u.status in ('invited', 'active')"
                    " order by i.created_at"
                )
            )
        ).all()
    site = os.environ["CLIENT_APP_BASE_URL"].rstrip("/")
    who = ctx.client
    out: Counter[str] = Counter()
    for row in rows:
        try:
            token = secrets.unseal(row.sealed)["token"]
        except InvalidToken:  # sealed under an older SECRETS_ENCRYPTION_KEY
            log.warning("invite token can't be unsealed (%s)", row.id, extra={"client": who.slug})
            again = "invite them again" if row.status == "invited" else "make a new one"
            await _unsent(ctx, row.id, f"The link can't be read any more: {again}")
            out["unsent"] += 1
            continue
        try:
            # the same key on a retry: Resend sends a twice-posted invite once (within 24 h)
            words = _invited if row.status == "invited" else _password_link
            await email(mail, row.email, *words(who, row, site, token), str(row.id))
        except httpx.HTTPError as e:
            status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            log.warning(
                "invite email not sent (%s)",
                status or type(e).__name__,
                extra={"client": who.slug},
            )
            await _unsent(ctx, row.id, why(e))
            out["unsent"] += 1
            continue
        async with ctx.db.begin() as conn:
            await conn.execute(
                text("update app.invites set sealed = null, sent_at = now() where id = :id"),
                {"id": row.id},
            )
        out["sent"] += 1
    return out


async def send_changes(ctx: ClientContext, mail: httpx.AsyncClient) -> Counter[str]:
    """Tell each person whose password changed through a link (issue 711), also with notification
    mail off: it may not have been them. Tried for a day: later it is no news, and People shows
    it."""
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select c.id, c.link_by, u.email, u.name, b.name as maker"
                    " from app.password_changes c join app.users u on u.id = c.user_id"
                    " left join app.users b on b.id = c.link_by where c.mailed_at is null"
                    " and c.at > now() - interval '1 day' order by c.at"
                )
            )
        ).all()
    who = ctx.client
    out: Counter[str] = Counter()
    for row in rows:
        through = f", through a link from {row.maker or people.US}" if row.link_by else ""
        error = None
        try:
            await email(
                mail,
                row.email,
                f"Your password for {who.name} was changed",
                f"Hello {row.name},\n\nA new password was set for your account at {who.name} on"
                f" Z-Matrix{through}. Your other sessions were signed out.\n\nIf it wasn't you,"
                " tell your administrator at once.\n",
                str(row.id),
            )
        except httpx.HTTPError as e:
            error = why(e)
            log.warning("password email not sent", extra={"client": who.slug})
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "update app.password_changes set send_error = :why,"
                    " mailed_at = case when cast(:why as text) is null then now() end"
                    " where id = :id"
                ),
                {"id": row.id, "why": error},
            )
        out["unsent" if error else "sent"] += 1
    return out
