"""Invite emails (S2-23): each ready client's unsent invites, through Resend's REST API.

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
from uuid import UUID

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import text

from zm_api import secrets
from zm_api.context import ClientContext
from zm_api.registry import Client

log = logging.getLogger("zm_worker.invites")

RESEND_URL = "https://api.resend.com/emails"
MAIL_ENV = ("RESEND_API_KEY", "EMAIL_FROM", "CLIENT_APP_BASE_URL")
# Issue 707: a mail is claimed (`claimed_at`) while it is sent. A claim left by a worker that died
# lapses, and the mail goes with the same key, which Resend sends once within 24 hours. So 23 hours
# after the first claim under which Resend may have taken it (`first_claimed_at`) it could go twice:
# it isn't tried again, and is the owner's to know.
LAPSED = "< now() - interval '10 minutes'"
EXPIRED = "< now() - interval '23 hours'"
GIVEN_UP = "It may not have gone: it was first tried over 23 hours ago, and isn't tried again"
# what giving a mail back sets; `untaken`: Resend certainly took nothing under this claim
GIVE_BACK = (
    "claimed_at = null, first_claimed_at = case when :untaken and first_claimed_at = claimed_at"
    " then null else first_claimed_at end"
)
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


def untaken(e: httpx.HTTPError) -> bool:
    """Whether the mail service certainly didn't take the mail: never reached, or it said no. A 409
    says that another request holds the key."""
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.is_client_error and e.response.status_code != 409
    return isinstance(e, httpx.ConnectError | httpx.ConnectTimeout)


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


async def send(ctx: ClientContext, mail: httpx.AsyncClient) -> Counter[str]:
    """Email every unsent, unexpired invite of a still-invited person: counts `sent`, `unsent`."""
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
                    "select i.id, i.sealed, u.email, u.name from app.invites i"
                    " join app.users u on u.id = i.user_id where i.sealed is not null"
                    " and i.expires_at > now() and u.status = 'invited' order by i.created_at"
                )
            )
        ).all()
    link = os.environ["CLIENT_APP_BASE_URL"].rstrip("/") + "/invite/"
    who = ctx.client
    out: Counter[str] = Counter()
    for row in rows:
        try:
            token = secrets.unseal(row.sealed)["token"]
        except InvalidToken:  # sealed under an older SECRETS_ENCRYPTION_KEY: invite them again
            log.warning("invite token can't be unsealed (%s)", row.id, extra={"client": who.slug})
            await _unsent(ctx, row.id, "The link can't be read any more: invite them again")
            out["unsent"] += 1
            continue
        try:
            # the same key on a retry: Resend sends a twice-posted invite once (within 24 h)
            await email(
                mail,
                row.email,
                f"You're invited to {who.name} on Z-Matrix",
                f"Hello {row.name},\n\nSet your password to join {who.name} on Z-Matrix:\n"
                f"{link}{token}\n\nThe link works once and expires in 7 days. After that, sign in"
                f" with the workspace code {who.workspace_code} and this email address.\n",
                str(row.id),
            )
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
