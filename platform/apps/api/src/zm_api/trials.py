"""A live client's change is tried by us first, then released (issue 748).

"Try it" makes a copy of the client: a client of its own in rehearsal, with its own database,
engine and files, made by the same provisioning worker. So it mails nobody and calls no outside
system (issues 361 and 364). Its last step (`begin`, run by the worker) publishes the live version
on it, adds test people and sample sites, and then gives it the live client's draft. An owner
publishes that draft on the copy as on any client, sites that are running included, and clicks a
full case through each flow that changed.

Release then publishes the live client's draft, and only if it is the one that was tried:
`refusals` says what is missing. A reason lets an urgent fix out without a try, and stays with the
release. The copy is removed once its try is over (`sweep`, run by the worker): released, given up,
failed, or a week old and not kept."""

import json
import logging
import re
import secrets as random
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from zm_api import (
    client_deletion,
    client_log,
    clients,
    drafts,
    preview,
    ready,
    rehearsal,
    releases,
    settings,
)
from zm_api import publish as publishing
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.errors import ApiError, Conflict, NotFound
from zm_api.registry import get_client
from zm_schema.versioning import upgrade

log = logging.getLogger("zm_api.trials")

Doc = Mapping[str, Any]
STEP = "trial_begin"
"""The copy's last provisioning step."""
DAYS = 7
SAMPLES = 6
"""Sample sites of each flow."""
FIRST = "try_first"
"""The refusal's `code`: the console asks for a try, or for a reason."""
PROOF = ("draft_checks", "check_settings", "check_passes")
"""What was proved and passed for the live client's draft holds for the same draft on the copy."""


class TrialOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    copy_id: UUID | None
    copy_name: str | None
    state: Literal["making", "failed", "ready"]
    steps_done: int
    steps: int
    error: str | None
    """The step that failed, in its own words."""
    tried_by: str | None
    tried_at: datetime | None
    lists: bool
    keep: bool
    ends_at: datetime | None
    """When the copy is removed; null while it is kept."""


class TryOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    needed: bool
    """A change of this client is tried before it is released."""
    trial: TrialOut | None
    missing: list[str]
    """What Release still waits for; empty when it may go out."""
    copies: int
    """How many copies there are of all clients: each costs a database project and an engine."""


class TryIn(BaseModel):
    lists: bool = False
    """Copy the rows of the client's lists as well: the only real data that can come along."""


class KeepIn(BaseModel):
    keep: bool


_OPEN = (
    "select t.*, c.name as copy_name, c.slug as copy_slug, c.status::text as copy_status,"
    " (select count(*) from platform.provisioning_steps s where s.client_id = c.id) as steps,"
    " (select count(*) from platform.provisioning_steps s where s.client_id = c.id"
    "  and s.status = 'done') as steps_done,"
    " (select s.last_error from platform.provisioning_steps s where s.client_id = c.id"
    "  and s.status in ('failed', 'needs_human') order by s.seq limit 1) as error"
    " from platform.client_trials t left join platform.clients c on c.id = t.copy_id"
)


async def _open(conn: AsyncConnection, client_id: UUID) -> Mapping[str, Any] | None:
    """The client's try that is going on."""
    found = await conn.execute(
        text(f"{_OPEN} where t.client_id = :c and t.over_at is null"), {"c": client_id}
    )
    return found.mappings().one_or_none()


async def copy_of(conn: AsyncConnection, client_id: UUID) -> UUID | None:
    """The live client this one is a copy of, if it is one."""
    found = await conn.execute(
        text("select client_id from platform.client_trials where copy_id = :c"), {"c": client_id}
    )
    return found.scalar_one_or_none()


def _out(t: Mapping[str, Any]) -> TrialOut:
    state: Literal["making", "failed", "ready"] = "making"
    if t["ready_at"] is not None:
        state = "ready"
    elif t["error"] is not None or t["copy_id"] is None:
        state = "failed"
    return TrialOut(
        copy_id=t["copy_id"], copy_name=t["copy_name"], state=state, steps_done=t["steps_done"],
        steps=t["steps"], error=t["error"], tried_by=t["tried_by"], tried_at=t["tried_at"],
        lists=t["lists"], keep=t["keep"],
        ends_at=None if t["keep"] else t["created_at"] + timedelta(days=DAYS),
    )  # fmt: skip


# --- what changed ---------------------------------------------------------------------------------


def _words(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for key, value in node.items():
            yield key
            yield from _words(value)
    elif isinstance(node, list):
        for value in node:
            yield from _words(value)


def _reached(doc: Doc, flow: Doc) -> str:
    """The flow with everything of the document it names, however far: its forms, their fields, its
    sub-flows and rule tables. Two that read the same run the same."""
    shared: dict[str, Mapping[str, Any]] = {
        part: doc.get(part) or {} for part in ("forms", "fields", "subflows", "rules")
    }
    shared["lists"] = {item["key"]: item for item in doc.get("lists") or []}
    found: dict[str, Any] = {}
    left = [flow]
    while left:
        for word in set(_words(left.pop())):
            for part, held in shared.items():
                if word in held and f"{part}.{word}" not in found:
                    found[f"{part}.{word}"] = held[word]
                    left.append(held[word])
    return json.dumps([flow, found], sort_keys=True)


def changed_flows(live: Doc, draft: Doc) -> dict[str, str]:
    """The flows (key and name) a case of which runs or reads differently than on the live version,
    new ones too. A change of a page, a word of the menu or the look is in none."""
    before = {f["key"]: _reached(live, f) for f in live.get("flows", [])}
    return {
        f["key"]: f["name"]
        for f in draft.get("flows", [])
        if before.get(f["key"]) != _reached(draft, f)
    }


# --- may it be released ---------------------------------------------------------------------------


async def _context(request: Request, client_id: UUID) -> ClientContext:
    async with request.app.state.platform.engine().connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    return await request.app.state.resolver.context(row)


async def refusals(
    request: Request, ctx: ClientContext, trial: Mapping[str, Any] | None, sha: str
) -> list[str]:
    """Why the draft `sha` can't be released yet; empty when it was tried whole."""
    if trial is None:
        return ["Nobody tried this change: press Try it first"]
    if trial["ready_at"] is None or trial["copy_id"] is None:
        return ["The copy isn't ready yet"]
    if trial["tried_sha256"] is None:
        return ["The change wasn't published on the copy yet"]
    if trial["tried_sha256"] != sha:
        return [
            "The draft has changed since it was tried: take it over, and publish it there again"
        ]
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        draft, _ = await drafts.read(conn)
    changed = changed_flows(upgrade(live.workflow), draft) if live else {}
    out = []
    try:
        copy = await _context(request, trial["copy_id"])
        async with copy.db.connect() as conn:
            for key, name in changed.items():
                if not await ready.full_case(conn, copy, trial["tried_version"], key):
                    out.append(f"No case of {name} was started on the copy and run to its end")
    except (ApiError, SQLAlchemyError, OSError):  # an urgent fix may go out all the same
        log.exception("couldn't read a copy", extra={"client": ctx.client.slug})
        return ["The copy didn't answer, so its cases can't be seen now"]
    return out


async def needed(ctx: ClientContext) -> bool:
    """Only for a live client, and only while its draft says something its version doesn't."""
    if ctx.client.stage != "live" or not settings.try_before_release():
        return False
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        if live is None:  # the client's first version: nobody works on anything yet
            return False
        draft = await releases.get_draft(conn)
        published = await releases.published_fields(conn)
    return bool(ready._unpublished(ctx.client.slug, live, draft, published))


class Let(BaseModel):
    """What lets a Publish go on: a draft, and how it came to be allowed."""

    sha: str | None
    """The one draft it is for; None: whatever it is, for a client nobody tries anything on."""
    tried_by: str | None = None
    tried_at: datetime | None = None
    urgent: str | None = None


async def let(request: Request, ctx: ClientContext, sha: str | None, urgent: str | None) -> Let:
    """409 `try_first` for a live client's change that wasn't tried, unless there is a reason not
    to. The Publish is then of exactly this draft."""
    engine = request.app.state.platform.engine()
    if ctx.client.stage != "live":
        async with engine.connect() as conn:
            if await copy_of(conn, ctx.client.id) is None:
                return Let(sha=sha)
    elif not settings.try_before_release():
        return Let(sha=sha)
    # read before anything is decided: an edit that comes in from here on is another draft
    async with ctx.db.connect() as conn:
        _, now = await drafts.read(conn)
    if sha is not None and sha != now:
        raise Conflict(drafts.STALE)
    if not await needed(ctx):  # nothing new; or the copy, where publishing is the try
        return Let(sha=now)
    async with engine.connect() as conn:
        trial = await _open(conn, ctx.client.id)
    missing = await refusals(request, ctx, trial, now)
    if not missing and trial is not None:
        return Let(sha=now, tried_by=trial["tried_by"], tried_at=trial["tried_at"])
    if urgent:
        return Let(sha=now, urgent=urgent)
    raise Conflict(". ".join(missing), code=FIRST)


async def after(
    platform: AsyncEngine, client_id: UUID, allowed: Let, version: int, by: UUID
) -> None:
    """A Publish went through: on a copy, that is the try; on a live client, its release, which
    has who tried it, or the reason, already (`publish`)."""
    who = "coalesce((select name from platform.owners where id = :by), 'An owner')"
    async with platform.begin() as conn:
        tried = await conn.execute(
            text(
                "update platform.client_trials set tried_sha256 = :s, tried_version = :v,"
                f" tried_by = {who}, tried_at = now() where copy_id = :c and over_at is null"
                " returning 1"
            ),
            {"s": allowed.sha, "v": version, "by": by, "c": client_id},
        )
        if tried.first() is not None:
            return
        if allowed.tried_at is None and allowed.urgent is None:
            return
        if allowed.urgent is not None:
            await client_log.add(conn, client_id, "urgent", by, f"v{version}: {allowed.urgent}")
            return  # what is being tried goes on
        await _over(conn, client_id, f"Released as v{version}")


async def _over(conn: AsyncConnection, client_id: UUID, why: str) -> bool:
    done = await conn.execute(
        text(
            "update platform.client_trials set over_at = now(), why_over = :w"
            " where client_id = :c and over_at is null returning 1"
        ),
        {"c": client_id, "w": why},
    )
    return done.first() is not None


# --- the console ----------------------------------------------------------------------------------

routes = owner_router()


async def _state(request: Request, ctx: ClientContext) -> TryOut:
    async with request.app.state.platform.engine().connect() as conn:
        trial = await _open(conn, ctx.client.id)
        copies = await conn.execute(
            text("select count(*) from platform.client_trials where copy_id is not null")
        )
        count = copies.scalar_one()
    asked = await needed(ctx)
    missing: list[str] = []
    if asked:
        async with ctx.db.connect() as conn:
            _, sha = await drafts.read(conn)
        missing = await refusals(request, ctx, trial, sha)
    return TryOut(needed=asked, trial=_out(trial) if trial else None, missing=missing, copies=count)


@routes.get("/clients/{client_id}/try")
async def get_try(client_id: UUID, ctx: drafts.OwnedClient, request: Request) -> TryOut:
    """Whether the client's change has to be tried, and how its try is going."""
    return await _state(request, ctx)


def _name(slug: str) -> str:
    """`<slug>-try-<4 letters>`: a slug, unlike a client, is never used again while the old copy
    is still being removed."""
    end = f"-try-{random.token_hex(2)}"
    return slug[: clients.SLUG_MAX - len(end)].rstrip("-") + end


@routes.post("/clients/{client_id}/try", status_code=202)
async def start_try(
    client_id: UUID, body: TryIn, ctx: drafts.OwnedClient, owner: OwnerCtx, request: Request
) -> TryOut:
    """Makes the copy. The worker does the work; real people go on with the live version."""
    if ctx.client.stage != "live":
        raise Conflict("Only a live client's change is tried on a copy")
    async with ctx.db.connect() as conn:
        if await releases.active_release(conn) is None:
            raise Conflict("Nothing is published for this client yet")
    async with request.app.state.platform.engine().begin() as conn:
        # one at a time: two presses at once make one copy
        locked = await conn.execute(
            text("select status::text from platform.clients where id = :c for update"),
            {"c": client_id},
        )
        if locked.scalar_one() != "ready":
            raise Conflict("Only a client that is running can be copied")
        if await _open(conn, client_id) is not None:
            raise Conflict("This client has a copy already")
        slug = _name(ctx.client.slug)
        made = await clients.insert_client(
            conn,
            clients.ClientIn(
                name=f"{ctx.client.name[:190]} (copy)", slug=slug, template_key="blank",
                workspace_code=clients.suggest_code(slug),
            ),
            owner.owner_id,
        )  # fmt: skip
        await conn.execute(
            text(
                "insert into platform.provisioning_steps (client_id, step, seq)"
                " select :c, :s, max(seq) + 1 from platform.provisioning_steps where client_id = :c"
            ),
            {"c": made.id, "s": STEP},
        )
        await conn.execute(
            text(
                "insert into platform.client_trials (client_id, copy_id, lists, started_by)"
                " values (:c, :k, :l, :by)"
            ),
            {"c": client_id, "k": made.id, "l": body.lists, "by": owner.owner_id},
        )
        await client_log.add(conn, client_id, "try_started", owner.owner_id)
    clients.forget_overview(request)
    return await _state(request, ctx)


@routes.post("/clients/{client_id}/try/draft")
async def take_draft(client_id: UUID, ctx: drafts.OwnedClient, request: Request) -> TryOut:
    """The live client's draft, as it is now, in place of the copy's. Publish it there next."""
    async with request.app.state.platform.engine().connect() as conn:
        trial = await _open(conn, client_id)
    if trial is None or trial["ready_at"] is None or trial["copy_id"] is None:
        raise Conflict("There is no copy that is ready")
    copy = await _context(request, trial["copy_id"])
    await _hand_over(ctx, copy)
    return await _state(request, ctx)


@routes.post("/clients/{client_id}/try/keep")
async def keep_try(
    client_id: UUID, body: KeepIn, ctx: drafts.OwnedClient, request: Request
) -> TryOut:
    """Keeps the copy after its week, or no longer."""
    async with request.app.state.platform.engine().begin() as conn:
        done = await conn.execute(
            text(
                "update platform.client_trials set keep = :k where client_id = :c"
                " and over_at is null returning 1"
            ),
            {"k": body.keep, "c": client_id},
        )
        if done.first() is None:
            raise Conflict("There is no copy to keep")
    return await _state(request, ctx)


@routes.post("/clients/{client_id}/try/end")
async def end_try(
    client_id: UUID, ctx: drafts.OwnedClient, owner: OwnerCtx, request: Request
) -> TryOut:
    """Gives the try up: the worker removes the copy. The draft stays as it is."""
    async with request.app.state.platform.engine().begin() as conn:
        if not await _over(conn, client_id, "Given up"):
            raise Conflict("There is no copy to remove")
        await client_log.add(conn, client_id, "try_given_up", owner.owner_id)
    return await _state(request, ctx)


# --- the worker -----------------------------------------------------------------------------------


async def _set_draft(ctx: ClientContext, doc: Doc) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.drafts (id, workflow, template_key) values (1, cast(:w as jsonb),"
                " 'blank') on conflict (id) do update set workflow = excluded.workflow,"
                " updated_at = now()"
            ),
            {"w": json.dumps(doc)},
        )


async def _rows(source: ClientContext, copy: ClientContext, table: str) -> None:
    """Every row of a table of `app` into the copy's own, in place of what is there."""
    assert re.fullmatch(r"[a-z_]+", table)
    async with source.db.connect() as conn:
        found = await conn.execute(text(f"select to_jsonb(t)::text from app.{table} t"))
        rows = [{"r": row} for row in found.scalars()]
    if table == "list_rows":  # the import a row came with isn't on the copy
        rows = [{"r": json.dumps({**json.loads(r["r"]), "import_id": None})} for r in rows]
    async with copy.db.begin() as conn:
        await conn.execute(text(f"delete from app.{table}"))
        if rows:
            await conn.execute(
                text(
                    f"insert into app.{table} select * from"
                    f" jsonb_populate_record(null::app.{table}, cast(:r as jsonb))"
                ),
                rows,
            )


async def _hand_over(live: ClientContext, copy: ClientContext) -> None:
    async with live.db.connect() as conn:
        draft, _ = await drafts.read(conn)
    await _set_draft(copy, draft)
    for table in PROOF:
        try:
            await _rows(live, copy, table)
        except Exception:  # then a person looks, or proves it, once more on the copy
            log.exception("the copy has no %s", table, extra={"client": copy.client.slug})


async def begin(platform: AsyncEngine, live: ClientContext, copy: ClientContext) -> None:
    """The copy's first day: the live version, test people, sample sites, then the draft. Each part
    is left out when an earlier pass did it."""
    async with live.db.connect() as conn:
        now = await releases.active_release(conn)
    if now is None:
        raise Conflict("The client has no live version any more")
    async with copy.db.connect() as conn:
        published = await releases.active_release(conn)
        sampled = (await conn.execute(text("select count(*) from app.imports"))).scalar_one()
    async with platform.connect() as conn:
        found = await conn.execute(
            text("select lists from platform.client_trials where copy_id = :c"),
            {"c": copy.client.id},
        )
        lists = bool(found.scalar_one())
    if published is None:
        await _set_draft(copy, upgrade(now.workflow))
        if lists:
            await _rows(live, copy, "list_rows")
        why = "The live version, on a copy"
        await publishing.publish(copy, platform, None, without_sandbox=why, pass_reason=why)
    await rehearsal.create_cast(copy.client.id, copy)
    if not sampled:
        release = (await preview.draft_release(copy)).workflow
        for flow in release["flows"]:
            try:
                sites = rehearsal.SitesIn(flow=flow["key"], count=SAMPLES)
                await rehearsal.add_samples(copy.client.id, sites, copy)
            except ApiError as e:  # a flow only another case opens, say: the rest is tried
                log.warning("no sample sites: %s", e.detail, extra={"client": copy.client.slug})
    await _hand_over(live, copy)
    async with platform.begin() as conn:
        await conn.execute(
            text("update platform.client_trials set ready_at = now() where copy_id = :c"),
            {"c": copy.client.id},
        )


_OVER = f"""
update platform.client_trials t set over_at = now(),
  why_over = case when t.client_id is null then 'The client is gone'
    when c.status = 'failed' then 'The copy couldn''t be made' else 'A week was over' end
from platform.clients c
where c.id = t.copy_id and t.over_at is null and (
  t.client_id is null or c.status = 'failed'
  or (not t.keep and t.created_at < now() - interval '{DAYS} days'))
"""


async def sweep(platform: AsyncEngine) -> int:
    """The copies whose try is over go to the worker's `delete` step: their project, engine and
    files with them. One with a step under way waits for the next pass."""
    async with platform.begin() as conn:
        await conn.execute(text(_OVER))
    async with platform.connect() as conn:
        over = await conn.execute(
            text(
                "select c.id from platform.client_trials t join platform.clients c"
                " on c.id = t.copy_id where t.over_at is not null and c.status <> 'deleting'"
            )
        )
        found = list(over.scalars())
    gone = 0
    for copy_id in found:
        try:
            async with platform.begin() as conn:
                await conn.execute(
                    text("select 1 from platform.clients where id = :c for update"), {"c": copy_id}
                )
                await client_deletion.queue(conn, copy_id)
                await client_log.add(conn, copy_id, "delete_asked", None, "Its try is over")
            gone += 1
        except Conflict as e:
            log.info("a copy waits: %s", e.detail, extra={"client": str(copy_id)})
    return gone
