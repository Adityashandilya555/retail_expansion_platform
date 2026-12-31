"""Setting a client up from `/mcp` (issue 559): what a session may see, start and propose.

Tools (`TOOLS`, owner tokens only; a client admin's `/app/mcp` has none of them):
- `get_client_setup` reads a client at any point of its setup, its database there or not.
- `propose_client` leaves a proposal, which the worker never sees: only an owner signed in to the
  console makes the client from it. A token with the owner's right (`may_create_clients`, off until
  the console turns it on) creates it at once, `MAX_CLIENTS_A_DAY` at most: the next is proposed.
- `retry_provisioning` queues a failed setup step again, and nothing else.
- `propose_people` leaves people for an owner to confirm, one by one; until then there is no
  account and no email.

No tool takes or answers a secret: a connection is set or not set, with the console page where a
person enters it, and an error text goes through `secrets.cleaned`.

The console's side is `/owner/client-proposals` and `/owner/clients/{id}/people-proposals`. A
decided proposal can't be decided again, and its payload is emptied; so is one nobody decides on
for `KEPT_DAYS` (`expire`, run by the worker). A client made at once leaves a confirmed proposal
that nobody decided: whose token or assistant made it, and when.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from cryptography.fernet import InvalidToken
from fastapi import Request, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import clients, connections, drafts, outbox, people, secrets, settings, templates
from zm_api.agent import tools
from zm_api.auth import Membership
from zm_api.clients import ClientDetail, ClientIn, StepOut
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    NotFound,
    UnprocessableContent,
)
from zm_api.owner_tokens import TokenOwner
from zm_api.people import Email, InviteOut, Name, UserIn
from zm_api.registry import Client, get_client

log = logging.getLogger("zm_api.client_setup")

READ_TIMEOUT = 5.0
"""Seconds each part of `get_client_setup` gets from the client's database."""
EMAIL_WAIT_MIN = 10
"""An email unsent this many minutes counts as stuck: the worker sends every few seconds."""
MAX_CLIENTS_WAITING = 20
MAX_PEOPLE_WAITING = 200
"""Proposals waiting at once, in all and per client, so a looping assistant can't bury the owner."""
MAX_CLIENTS_A_DAY = 5
"""Clients made without asking in 24 hours, by every token together: each one costs money."""
KEPT_DAYS = 30
"""How long a proposal waits: it holds a person's name and email."""

STEP_WORDS = {
    "supabase_project": "creating its database project",
    "vault_migrations": "setting up its database",
    "data_api_off": "closing its database's public API",
    "bucket": "creating its file storage",
    "registry": "registering it",
    "operaton_service": "starting its workflow engine",
    "operaton_health": "waiting for its workflow engine",
    "seed_draft": "writing its first draft",
    clients.RELEASE_STEP: "releasing it to the client",
    clients.DELETE_STEP: "deleting it",
}


# --- arguments -----------------------------------------------------------------------------------


class ClientRef(tools._Args):
    pass


class NewClient(tools._Args):
    name: Name
    """The client's name, as people read it."""
    template_key: str = templates.DEFAULT_TEMPLATE
    """What its draft starts from: `blank`, or an example's key."""
    workspace_code: clients.WorkspaceCode | None = None
    """What its people type on the sign-in page: letters, digits and hyphens. It never changes.
    Left out: one is made from the name."""
    slug: clients.Slug | None = None
    """Names its database project and engine: lowercase letters, digits and hyphens. Left out: made
    from the name."""


class Place(tools._Args):
    department: str
    """A department key of the draft."""
    level: int
    """A level number of that department."""
    region: str | None = None
    """A region key of the draft, when the client has regions."""
    scope: Literal["own", "department", "all"] = "own"
    """Which cases they see: their own, their department's, or all."""


class NewPerson(tools._Args):
    name: Name
    email: Email
    levels: Annotated[list[Place], Field(min_length=1, max_length=20)]
    """One entry per department."""
    roles: Annotated[list[str], Field(max_length=50)] = []
    """Role keys of the draft."""


class NewPeople(tools._Args):
    people: Annotated[list[NewPerson], Field(min_length=1, max_length=50)]


# --- shared --------------------------------------------------------------------------------------


def console_page(path: str) -> str | None:
    """The console page at `path`; None while CONSOLE_BASE_URL isn't set (never a localhost link
    in a deployed environment)."""
    base = settings.console_base_url()
    return f"{base.rstrip('/')}{path}" if base else None


def _platform(request: Request) -> Any:
    return request.app.state.platform.engine()


async def find_client(request: Request, client_id: Any) -> Client:
    """The client `client_id` names, whatever its status; NotFound for anything else."""
    missing = NotFound("No such client: use an `id` from list_clients")
    try:
        cid = UUID(str(client_id))
    except ValueError:
        raise missing from None
    async with _platform(request).connect() as conn:
        row = await get_client(conn, "id", cid)
    if row is None:
        raise missing
    return row


# --- get_client_setup ----------------------------------------------------------------------------


def _opened(row: Client) -> dict[str, Any]:
    try:
        return secrets.unseal(row.secrets) if row.secrets else {}
    except InvalidToken:  # sealed with another key: `cleaned` still removes what looks like one
        return {}


def provisioning(steps: list[StepOut], box: dict[str, Any]) -> dict[str, Any]:
    """The setup steps in order, the one it is on, and what that one says went wrong."""
    shown = [
        {
            "step": s.step,
            "doing": STEP_WORDS.get(s.step, s.step),
            "status": s.status,
            "attempts": s.attempts,
            "error": secrets.cleaned(s.last_error, box) if s.last_error else None,
        }
        for s in steps
    ]
    return {
        "done": sum(s.status == "done" for s in steps),
        "of": len(steps),
        "now": next((s for s in shown if s["status"] != "done"), None),
        "steps": shown,
    }


def _said(name: str, found: dict[str, Any]) -> str:
    """Where the setup stands, in one sentence."""
    now = found["now"]
    if now is None:
        return f"{name} is set up"
    at = f"{name}: step {found['done'] + 1} of {found['of']}, {now['doing']}"
    if now["status"] == "failed":
        return f"{at}, failed. retry_provisioning runs it again once the cause is fixed"
    if now["status"] == "needs_human":
        return f"{at}, needs a person: its error says what to do"
    if now["attempts"]:
        return f"{at}, went wrong {now['attempts']} times and is being tried again"
    return f"{at}, {'running' if now['status'] == 'running' else 'waiting to start'}"


async def _connections(conn: AsyncConnection, page: str | None) -> list[dict[str, Any]]:
    return [
        {
            "key": c.key,
            "used_by": c.used_by,
            "set": c.host is not None,
            **({} if c.host is not None else {"set_it_in": page}),
        }
        for c in await connections.listed(conn)
    ]


async def _nobody_holds(conn: AsyncConnection, _page: str | None) -> dict[str, Any]:
    """The draft's levels and roles without an active or invited person."""
    doc, _ = await drafts.read(conn)
    here = "u.status in ('active', 'invited') and not u.is_system"
    levels = {
        (d, n)
        for d, n in await conn.execute(
            text(
                "select distinct m.department, m.level from app.memberships m"
                f" join app.users u on u.id = m.user_id where {here}"
            )
        )
    }
    roles = set(
        (
            await conn.execute(
                text(
                    "select distinct h.role from app.role_holders h"
                    f" join app.users u on u.id = h.user_id where {here}"
                )
            )
        ).scalars()
    )
    org = doc.get("org") or {}
    return {
        "levels": [
            {
                "department": d["key"],
                "level": lv["n"],
                "name": f"{d.get('name', d['key'])} {lv.get('name') or 'L' + str(lv['n'])}",
            }
            for d in org.get("departments") or []
            for lv in d.get("levels") or []
            if (d["key"], lv["n"]) not in levels
        ],
        "roles": [
            {"role": r["key"], "name": r.get("name", r["key"])}
            for r in org.get("roles") or []
            if r["key"] not in roles
        ],
    }


async def _people(conn: AsyncConnection, _page: str | None) -> dict[str, Any]:
    """Counts only: owners don't browse a client's people."""
    row = (
        (
            await conn.execute(
                text(
                    "select count(*) filter (where status = 'active') as active,"
                    " count(*) filter (where status = 'invited') as invited,"
                    " coalesce(bool_or(is_client_admin and status <> 'deactivated'), false)"
                    " as client_admin from app.users where not is_system"
                )
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def _mail(conn: AsyncConnection, _page: str | None) -> dict[str, Any]:
    """Whether the worker's email leaves, from what it left in the client's database: which of its
    mail settings are missing (issue 472), and what it sent."""
    row = (
        await conn.execute(
            text(
                "select greatest((select max(sent_at) from app.invites),"
                " (select max(n.sent_at) from app.notifications n join app.users u"
                " on u.id = n.user_id where n.channel = 'email' and n.suppressed_at is null"
                " and u.preferences->>'email_notifications' is distinct from 'off')) as sent,"
                " (select count(*) from app.invites i join app.users u on u.id = i.user_id"
                " where i.sealed is not null and i.expires_at > now() and u.status = 'invited'"
                " and i.created_at < now() - make_interval(mins => :m))"
                " + (select count(*) from app.notifications where channel = 'email'"
                " and sent_at is null and created_at < now() - make_interval(mins => :m)"
                # one the worker gave up on (issue 707) doesn't say that sending fails
                " and (claimed_at is null or claimed_at > now() - interval '23 hours'))"
                " as stuck"
            ),
            {"m": EMAIL_WAIT_MIN},
        )
    ).one()
    return mail_state(row.sent, row.stuck, await outbox.missing_settings(conn))


UNSET = "Email isn't set up: the worker lacks "


def mail_state(
    sent: datetime | None, stuck: int, missing: list[str] | None = None
) -> dict[str, Any]:
    if missing:
        said = UNSET + ", ".join(missing)
        return {"works": False, "why": said, "last_sent": sent}
    if stuck:
        said = f"Emails waiting unsent: {stuck}. Sending email fails, or isn't set up"
        return {"works": False, "why": said, "last_sent": sent}
    if sent:
        return {"works": True, "why": "Emails go out", "last_sent": sent}
    return {"works": None, "why": "Not known yet: nothing has been emailed", "last_sent": None}


Part = Callable[[AsyncConnection, str | None], Awaitable[Any]]
PARTS: dict[str, Part] = {
    "connections": _connections,
    "nobody_holds": _nobody_holds,
    "people": _people,
    "email": _mail,
}
"""What is read in the client's own database, each part alone: one failing leaves the others."""


async def _part(ctx: ClientContext, name: str, page: str | None) -> tuple[Any, str | None]:
    """(the part, None), or (None, why it couldn't be read)."""
    try:
        async with asyncio.timeout(READ_TIMEOUT), ctx.db.connect() as conn:
            return await PARTS[name](conn, page), None
    except ApiError as e:
        return None, e.detail or "It couldn't be read"
    except Exception:  # down, too slow, or a schema behind ours: say so, without the error's text
        log.warning("setup: %s not read", name, extra={"client": ctx.client.slug}, exc_info=True)
        return None, "The client's database didn't answer; try again"


async def _vault(request: Request, row: Client, page: str | None) -> tuple[dict, dict[str, str]]:
    """The parts in the client's database, and why each other one couldn't be read."""
    if row.status in ("new", "provisioning", "failed"):
        why = "Its database isn't ready: the client is still being set up"
        return {}, dict.fromkeys(PARTS, why)
    if row.status != "ready":
        return {}, dict.fromkeys(PARTS, f"The client is {row.status}")
    try:
        ctx = await request.app.state.resolver.context(row)
    except Exception:  # its secrets don't open, or are missing
        log.warning("setup: can't open the client", extra={"client": row.slug}, exc_info=True)
        return {}, dict.fromkeys(PARTS, "The client's database can't be opened")
    read = await asyncio.gather(*(_part(ctx, name, page) for name in PARTS))
    named = dict(zip(PARTS, read, strict=True))
    return (
        {k: v for k, (v, why) in named.items() if why is None},
        {k: why for k, (_, why) in named.items() if why is not None},
    )


async def get_client_setup(
    request: Request, _owner: TokenOwner, row: Client, _a: ClientRef
) -> dict[str, Any]:
    page = console_page(f"/clients/{row.id}")
    async with _platform(request).connect() as conn:
        detail = await clients._detail(conn, row.id)
        waiting = await _count(conn, "person", row.id)
    found = provisioning(detail.steps, _opened(row))
    parts, unread = await _vault(request, row, page)
    # the worker holds a rehearsal's mail back; that it couldn't send any is still worth saying
    if "email" in parts and detail.stage != "live" and not parts["email"]["why"].startswith(UNSET):
        why = "Nobody is emailed before the client is released"
        parts["email"] = {"works": None, "why": why, "last_sent": None}
    said = [_said(detail.name, found)]
    if missing := [c["key"] for c in parts.get("connections", []) if not c["set"]]:
        where = page or "the client's page in the owner console"
        said.append(f"Connections not set: {', '.join(missing)}. A person sets them at {where}")
    if unread:
        said.append(f"Not read: {', '.join(unread)}")
    return {
        "ok": True,
        "summary": ". ".join(said),
        "client": {
            "id": str(detail.id),
            "name": detail.name,
            "slug": detail.slug,
            "status": detail.status,
            "stage": detail.stage,
            "last_release": detail.last_release,
            "console": page,
        },
        "provisioning": found,
        **parts,
        "people_waiting_for_the_owner": waiting,
        "not_read": [{"part": k, "why": why} for k, why in unread.items()],
    }


# --- proposing -----------------------------------------------------------------------------------


async def _count(conn: AsyncConnection, kind: str, client_id: UUID | None) -> int:
    return (
        await conn.execute(
            text(
                "select count(*) from platform.setup_proposals where kind = :kind"
                " and client_id is not distinct from cast(:client as uuid)"
                " and status = 'proposed'"
            ),
            {"kind": kind, "client": client_id},
        )
    ).scalar_one()


async def _room(
    conn: AsyncConnection, kind: str, client_id: UUID | None, keys: list[str], most: int
) -> bool:
    """Whether `keys` fit beside what waits: one that waits already is replaced, so it takes no
    place. One proposing call at a time per client (or for new clients) until the transaction
    ends, so two at once can't both take the last place."""
    await conn.execute(
        text("select pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"zm_proposals:{kind}:{client_id}"},
    )
    others = await conn.execute(
        text(
            "select count(*) from platform.setup_proposals where kind = :kind"
            " and client_id is not distinct from cast(:client as uuid)"
            " and status = 'proposed' and key <> all(cast(:keys as text[]))"
        ),
        {"kind": kind, "client": client_id, "keys": keys},
    )
    return others.scalar_one() + len(keys) <= most


async def _propose(
    conn: AsyncConnection,
    kind: str,
    client_id: UUID | None,
    key: str,
    payload: dict[str, Any],
    owner: TokenOwner,
) -> UUID:
    """A waiting proposal, in place of an earlier one for the same client or person. It gets a new
    id, so an owner looking at the earlier one can't confirm what they haven't seen."""
    await conn.execute(
        text(
            "update platform.setup_proposals set status = 'replaced', payload = '{}', key = '',"
            " decided_at = now() where kind = :kind and key = :key"
            " and client_id is not distinct from cast(:client as uuid) and status = 'proposed'"
        ),
        {"kind": kind, "client": client_id, "key": key},
    )
    return (
        await conn.execute(
            text(
                "insert into platform.setup_proposals (kind, client_id, key, payload,"
                " proposed_by, via) values (:kind, :client, :key, cast(:payload as jsonb),"
                " :by, :via) returning id"
            ),
            {
                "kind": kind,
                "client": client_id,
                "key": key,
                "payload": json.dumps(payload),
                "by": owner.owner_id,
                "via": owner.name,
            },
        )
    ).scalar_one()


async def _creatable(conn: AsyncConnection, body: ClientIn) -> None:
    """Refuses now what confirming would refuse: a template we don't offer, a slug or code taken."""
    rows = await conn.execute(text("select distinct key, name, origin from platform.templates"))
    offered = [
        t.key for t in templates.offered([clients.TemplateOut(**r) for r in rows.mappings()])
    ]
    if body.template_key not in offered:
        raise UnprocessableContent(
            f"No template '{body.template_key}': use one of {', '.join(dict.fromkeys(offered))}"
        )
    taken = (
        await conn.execute(
            text(
                "select slug from platform.clients where slug = :slug or workspace_code"
                " operator(extensions.=) cast(:code as extensions.citext)"
                " order by slug = :slug desc limit 1"
            ),
            {"slug": body.slug, "code": body.workspace_code},
        )
    ).scalar_one_or_none()
    if taken is not None:
        what = "slug" if taken == body.slug else "workspace code"
        raise Conflict(f"A client with this {what} exists already: check list_clients first")


async def _made_at_once(conn: AsyncConnection) -> int:
    """How many clients were made without asking in the last day, under `_room`'s lock."""
    made = await conn.execute(
        text(
            "select count(*) from platform.setup_proposals where kind = 'client'"
            " and status = 'confirmed' and decided_by is null"
            " and created_at > now() - interval '1 day'"
        )
    )
    return made.scalar_one()


async def expire(conn: AsyncConnection) -> None:
    """Drop the proposals nobody decided on in `KEPT_DAYS`, with what they say about a person."""
    await conn.execute(
        text(
            "update platform.setup_proposals set status = 'dismissed', payload = '{}', key = '',"
            " decided_at = now() where status = 'proposed'"
            " and created_at < now() - make_interval(days => :days)"
        ),
        {"days": KEPT_DAYS},
    )


async def propose_client(request: Request, owner: TokenOwner, a: NewClient) -> dict[str, Any]:
    body = clients.named(ClientIn(**a.model_dump()))
    async with _platform(request).begin() as conn:
        await _creatable(conn, body)
        room = await _room(conn, "client", None, [str(body.slug)], MAX_CLIENTS_WAITING)
        made = None
        full = owner.may_create_clients and await _made_at_once(conn) >= MAX_CLIENTS_A_DAY
        if owner.may_create_clients and not full:
            made = await clients.insert_client(conn, body, owner.owner_id)
            pid = await _propose(conn, "client", None, str(body.slug), {}, owner)
            await _decided(conn, pid, "confirmed", None, made.id)
        elif not room:
            raise Conflict("Too many proposed clients wait: ask the owner to decide on them")
        else:
            pid = await _propose(
                conn, "client", None, str(body.slug), body.model_dump(mode="json"), owner
            )
    if made is not None:
        clients.forget_overview(request)
        log.info(
            "client created over mcp",
            extra={"client": made.slug, "owner": str(owner.owner_id), "token": str(owner.token_id)},
        )
        return {
            "ok": True,
            "summary": f"{made.name} is created and its setup has started;"
            " get_client_setup follows it",
            "created": True,
            "client_id": str(made.id),
            "slug": made.slug,
            "workspace_code": made.workspace_code,
            "url": console_page(f"/clients/{made.id}"),
        }
    page = console_page(f"/clients/new?proposal={pid}")
    why = f" ({MAX_CLIENTS_A_DAY} were created without asking in the last day)" if full else ""
    return {
        "ok": True,
        "summary": f"{body.name} is only proposed{why}: nothing is created until an owner confirms"
        f" it {f'at {page}' if page else 'on the Clients page of the owner console'}. Then"
        " list_clients has it",
        "created": False,
        "slug": body.slug,
        "workspace_code": body.workspace_code,
        "template_key": body.template_key,
        "url": page,
    }


def _misfits(org: dict[str, Any], proposed: list[NewPerson]) -> list[FieldError]:
    """Each level, role and region the draft doesn't have, and each email or department twice."""
    ladders = {d["key"]: {lv["n"] for lv in d.get("levels") or []} for d in org["departments"]}
    roles = {r["key"] for r in org.get("roles") or []}
    regions = {r["key"] for r in org.get("regions") or []}
    errors: list[FieldError] = []
    seen: set[str] = set()
    for i, p in enumerate(proposed):
        at = f"people[{i}]"
        if p.email.lower() in seen:
            errors.append(FieldError(path=f"{at}.email", message="This email is listed twice"))
        seen.add(p.email.lower())
        held: set[str] = set()
        for n, place in enumerate(p.levels):
            said = None
            if place.department not in ladders:
                said = f"The draft has no department {place.department}"
            elif place.level not in ladders[place.department]:
                said = f"{place.department} has no level {place.level} in the draft"
            elif place.region is not None and place.region not in regions:
                said = f"The draft has no region {place.region}"
            elif place.department in held:
                said = f"{place.department} is listed twice: a person holds one level in it"
            held.add(place.department)
            if said:
                errors.append(FieldError(path=f"{at}.levels[{n}]", message=said))
        errors += [
            FieldError(path=f"{at}.roles[{n}]", message=f"The draft has no role {r}")
            for n, r in enumerate(p.roles)
            if r not in roles
        ]
    return errors


async def _known(conn: AsyncConnection, emails: list[str]) -> set[str]:
    """Those of `emails`, in lower case, someone at the client has already."""
    rows = await conn.execute(
        text(
            "select lower(email::text) from app.users where lower(email::text)"
            " = any(cast(:emails as text[]))"
        ),
        {"emails": [e.lower() for e in emails]},
    )
    return set(rows.scalars())


async def propose_people(
    request: Request, owner: TokenOwner, row: Client, a: NewPeople
) -> dict[str, Any]:
    ctx = await request.app.state.resolver.context(row)  # 503 until its database is ready
    async with ctx.db.connect() as conn:
        doc, _ = await drafts.read(conn)
        known = await _known(conn, [p.email for p in a.people])
    errors = _misfits(doc["org"], a.people) + [
        FieldError(path=f"people[{i}].email", message="Someone with this email is here already")
        for i, p in enumerate(a.people)
        if p.email.lower() in known
    ]
    if errors:
        raise UnprocessableContent("Nobody was proposed: fix these first", errors=errors)
    async with _platform(request).begin() as conn:
        emails = [p.email.lower() for p in a.people]
        if not await _room(conn, "person", row.id, emails, MAX_PEOPLE_WAITING):
            raise Conflict("Too many proposed people wait: ask the owner to decide on them")
        for p in a.people:
            payload = {
                "name": p.name,
                "email": p.email,
                "memberships": [m.model_dump(exclude_none=True) for m in p.levels],
                "roles": sorted(set(p.roles)),
            }
            await _propose(conn, "person", row.id, p.email.lower(), payload, owner)
    page = console_page(f"/clients/{row.id}")
    names = ", ".join(p.name for p in a.people)
    where = f"at {page}" if page else "on the client page of the owner console"
    return {
        "ok": True,
        "summary": f"Proposed: {names}. No account and no email until an owner confirms each"
        f" {where}",
        "url": page,
    }


async def retry_provisioning(
    request: Request, owner: TokenOwner, row: Client, _a: ClientRef
) -> dict[str, Any]:
    """The console's Retry failed step, for a setup only: never a failed release or delete, which
    a person started and a person repeats."""
    async with _platform(request).begin() as conn:
        # locked, so a delete asked for meanwhile is seen here or waits for this
        status = (
            await conn.execute(
                text("select status::text from platform.clients where id = :id for update"),
                {"id": row.id},
            )
        ).scalar_one_or_none()
        if status is None:
            raise NotFound("No such client: use an `id` from list_clients")
        if status not in ("provisioning", "failed"):
            raise Conflict(f"Nothing to retry: the client is {status}, not being set up")
        steps = (await clients._detail(conn, row.id)).steps
        stuck = next((s for s in steps if s.status in ("failed", "needs_human")), None)
        if stuck is None:
            raise Conflict("Nothing to retry: no setup step has failed")
        if stuck.step not in clients.STEPS:
            raise Conflict("This isn't a setup step: a person retries it in the owner console")
        await clients.requeue(conn, row.id)
    clients.forget_overview(request)
    log.info(
        "provisioning retried over mcp", extra={"client": row.slug, "owner": str(owner.owner_id)}
    )
    return {
        "ok": True,
        "summary": f"Trying again: {STEP_WORDS[stuck.step]}. get_client_setup follows it",
        "step": stuck.step,
    }


# --- the tools -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SetupTool:
    description: str
    args: type[BaseModel]
    run: Callable[..., Awaitable[dict[str, Any]]]
    for_client: bool = True
    """It takes `client_id`, of a client at any point of its setup."""


TOOLS: dict[str, SetupTool] = {
    "get_client_setup": SetupTool(
        "Where a client's setup stands, also while it is still being created: the provisioning step"
        " it is on and what failed, its stage, each connection the workflow names and whether it is"
        " set, the draft's levels and roles nobody holds, and whether email goes out. `not_read`"
        " names what couldn't be read and why. A connection's address and secret are entered by a"
        " person at the console link it gives: never ask for a secret or password here.",
        ClientRef,
        get_client_setup,
    ),
    "propose_client": SetupTool(
        "Propose a new client: name, template and workspace code. Creating one costs money, so an"
        " owner confirms it in the console: give them the link, and don't say it exists before"
        " list_clients has it. When the answer says `created: true` the owner let this token create"
        " clients and its setup has started; past a few a day it is only proposed again."
        " Check list_clients first, and propose only what the owner asked for.",
        NewClient,
        propose_client,
        for_client=False,
    ),
    "retry_provisioning": SetupTool(
        "Run a client's failed setup step again. Only when get_client_setup shows it failed or"
        " needs a person, and once what its error says is fixed; anything else is refused.",
        ClientRef,
        retry_provisioning,
    ),
    "propose_people": SetupTool(
        "Propose a client's people, each with name, email, the draft's levels and roles. An owner"
        " confirms each one in the console; until then nobody has an account or gets an email."
        " Proposing the same email again replaces what waits. Use names and emails the owner gave,"
        " never made-up ones. No passwords.",
        NewPeople,
        propose_people,
    ),
}


async def call(
    request: Request, owner: TokenOwner, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    """One tool call; every refusal comes back as `ok: false`, as `agent.tools.call`'s do."""
    tool = TOOLS[name]
    rest = {k: v for k, v in args.items() if k != "client_id"} if tool.for_client else args
    try:
        a = tool.args.model_validate(rest)
        if not tool.for_client:
            return await tool.run(request, owner, a)
        return await tool.run(request, owner, await find_client(request, args["client_id"]), a)
    except ValidationError as e:
        errors = [
            {"path": ".".join(str(p) for p in x["loc"]), "message": x["msg"]} for x in e.errors()
        ]
        said = "The arguments don't fit the tool"
        return {"ok": False, "summary": said, "errors": errors, "shape": tools.shape(tool.args)}
    except IntegrityError:  # the same client or person proposed at the same moment
        return {"ok": False, "summary": "That was just proposed: try again"}
    except ApiError as e:
        out: dict[str, Any] = {"ok": False, "summary": e.detail or "Refused"}
        if e.errors:
            out["errors"] = [x.model_dump() for x in e.errors]
        return out


# --- the console ---------------------------------------------------------------------------------

routes = owner_router()
GONE = "This proposal was decided or replaced already: reload the page"


class ClientProposal(BaseModel):
    """A client an assistant proposed. Nothing exists until an owner confirms it."""

    id: UUID
    name: str
    slug: str
    workspace_code: str
    template_key: str
    proposed_by: str
    """The owner whose assistant it was."""
    via: str
    """The token's or assistant's name."""
    created_at: datetime


class PersonProposal(BaseModel):
    """A person an assistant proposed for a client. No account or email until confirmed."""

    id: UUID
    name: str
    email: str
    memberships: list[Membership]
    roles: list[str]
    proposed_by: str
    via: str
    created_at: datetime


async def _waiting(
    conn: AsyncConnection, kind: str, client_id: UUID | None = None
) -> list[dict[str, Any]]:
    rows = await conn.execute(
        text(
            "select p.id, p.payload, o.name as proposed_by, p.via, p.created_at"
            " from platform.setup_proposals p join platform.owners o on o.id = p.proposed_by"
            " where p.kind = :kind and p.status = 'proposed'"
            " and p.client_id is not distinct from cast(:client as uuid)"
            " order by p.created_at, p.key"
        ),
        {"kind": kind, "client": client_id},
    )
    return [{**r["payload"], **{k: r[k] for k in r if k != "payload"}} for r in rows.mappings()]


async def proposed_clients(conn: AsyncConnection) -> list[dict[str, Any]]:
    """The waiting clients as list_clients names them: a later session sees them and doesn't
    propose them again."""
    return [
        {
            "name": p["name"],
            "slug": p["slug"],
            "template_key": p["template_key"],
            "confirm_at": console_page(f"/clients/new?proposal={p['id']}"),
        }
        for p in await _waiting(conn, "client")
    ]


async def _take(
    conn: AsyncConnection, kind: str, proposal_id: UUID, client_id: UUID | None
) -> dict[str, Any]:
    """The waiting proposal's payload, its row locked until the transaction ends: of two owners
    deciding at once, the second waits and is told (409)."""
    row = (
        await conn.execute(
            text(
                "select payload, status from platform.setup_proposals where id = :id"
                " and kind = :kind and (kind = 'client' or client_id = cast(:client as uuid))"
                " for update"
            ),
            {"id": proposal_id, "kind": kind, "client": client_id},
        )
    ).one_or_none()
    if row is None:
        raise NotFound("No such proposal")
    if row.status != "proposed":
        raise Conflict(GONE)
    return row.payload


async def _decided(
    conn: AsyncConnection, proposal_id: UUID, status: str, by: UUID | None, made: UUID | None = None
) -> None:
    await conn.execute(
        text(
            "update platform.setup_proposals set status = :status, decided_by = :by,"
            " decided_at = now(), payload = '{}', key = '',"
            " client_id = coalesce(cast(:made as uuid), client_id) where id = :id"
        ),
        {"id": proposal_id, "status": status, "by": by, "made": made},
    )


@routes.get("/client-proposals")
async def list_client_proposals(request: Request) -> list[ClientProposal]:
    """The clients assistants proposed that wait for an owner, oldest first."""
    async with _platform(request).connect() as conn:
        return [ClientProposal(**p) for p in await _waiting(conn, "client")]


@routes.post("/client-proposals/{proposal_id}/confirm", status_code=201)
async def confirm_client(
    proposal_id: UUID, body: ClientIn, owner: OwnerCtx, request: Request
) -> ClientDetail:
    """Create the client from `body`, what the owner saw and may have changed; its setup starts.
    409 once the proposal is decided, so it is never created twice."""
    async with _platform(request).begin() as conn:
        await _take(conn, "client", proposal_id, None)
        detail = await clients.insert_client(conn, body, owner.owner_id)
        await _decided(conn, proposal_id, "confirmed", owner.owner_id, detail.id)
    clients.forget_overview(request)
    return detail


@routes.delete("/client-proposals/{proposal_id}", status_code=204)
async def dismiss_client(proposal_id: UUID, owner: OwnerCtx, request: Request) -> None:
    async with _platform(request).begin() as conn:
        await _take(conn, "client", proposal_id, None)
        await _decided(conn, proposal_id, "dismissed", owner.owner_id)


PEOPLE = "/clients/{client_id}/people-proposals"


@routes.get(PEOPLE)
async def list_people_proposals(client_id: UUID, request: Request) -> list[PersonProposal]:
    """The people assistants proposed for the client that wait for an owner, oldest first."""
    async with _platform(request).connect() as conn:
        return [PersonProposal(**p) for p in await _waiting(conn, "person", client_id)]


@routes.post(PEOPLE + "/{proposal_id}/confirm", status_code=201, responses=people.NO_STORE)
async def confirm_person(
    client_id: UUID, proposal_id: UUID, owner: OwnerCtx, request: Request, response: Response
) -> InviteOut:
    """Add the person as the client admin's Add person does: an invite with its one-time link on a
    live client, a test user on one in rehearsal. Their levels and roles must be in the published
    release (422). A failure leaves the proposal waiting, and confirming again finishes it: the
    account has the proposal's id, so one that an earlier try saved is known, with a new link."""
    async with _platform(request).begin() as conn:
        # Release waits until this is over, so a test user made here is one it removes; or it began
        # first, and nobody is added
        await conn.execute(
            text("select 1 from platform.clients where id = :id for share"), {"id": client_id}
        )
        payload = await _take(conn, "person", proposal_id, client_id)
        row = await get_client(conn, "id", client_id)
        if row is None:
            raise NotFound("No such client")
        ctx = await request.app.state.resolver.context(row)  # 503 until it's provisioned
        async with ctx.db.connect() as vault:
            made = await people._users(vault, "u.id = :id", id=proposal_id)
            if not made and await _known(vault, [payload["email"]]):
                raise Conflict("Someone here already uses this email: dismiss this proposal")
        body = UserIn(**{k: payload[k] for k in ("name", "email", "memberships")})
        # before the invite, whose failure takes this back: once the person is there, all that is
        # left to go wrong is this commit
        await _decided(conn, proposal_id, "confirmed", owner.owner_id)
        if made:
            added = await _made_before(ctx, made[0])
        else:
            # someone new only: an invite the client admin sends just now stays as they made it
            added = await people.invite(
                ctx, body, roles=payload["roles"], renew=False, new_id=proposal_id
            )
    response.headers["Cache-Control"] = "no-store"
    return added


async def _made_before(ctx: ClientContext, person: people.UserOut) -> InviteOut:
    """The answer for someone an earlier confirmation added, as they are now: whoever hasn't
    accepted gets a new link, the first one's was never shown."""
    if person.status != "invited":
        return InviteOut(
            **person.model_dump(), invite_path=None, invite_expires_at=None, emailed=False
        )
    same = UserIn(name=person.name, email=person.email)  # what they hold stays
    return await people.invite(ctx, same, admin=person.is_client_admin)


@routes.delete(PEOPLE + "/{proposal_id}", status_code=204)
async def dismiss_person(
    client_id: UUID, proposal_id: UUID, owner: OwnerCtx, request: Request
) -> None:
    async with _platform(request).begin() as conn:
        await _take(conn, "person", proposal_id, client_id)
        await _decided(conn, proposal_id, "dismissed", owner.owner_id)
