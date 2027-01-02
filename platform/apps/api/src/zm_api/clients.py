"""Owner console API (#29): create clients, follow their provisioning, retry a failed step.

Creating a client inserts it and its provisioning steps (`pending`, in `seq` order) in one
transaction; the provisioning worker (#24, #25) picks the steps up. Provisioning is queued the
moment the client exists, so the workspace code is editable only in the create form, where the
console suggests one; after that it never changes. Publishing is `POST /owner/clients/{id}/publish`
(#23, `zm_api.publish`). `GET /owner/clients/overview` is the owner dashboard (#47).

Lifecycle: `revoke` turns a ready client's access off and keeps every byte (sign-in, the client
app, its tokens and the worker's jobs all serve `ready` clients only), `resume` turns it back on,
and `delete` queues the worker's `delete` step, which removes everything the client has.
"""

import asyncio
import json
import logging
import re
import secrets
import string
import time
from collections import Counter
from collections.abc import Coroutine
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.pool import NullPool

from zm_api import (
    checks,
    client_deletion,
    client_log,
    registry,
    releases,
    second_step,
    templates,
)
from zm_api.context import ClientContext, OwnerCtx, open_context, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import (
    Conflict,
    FieldError,
    NotFound,
    ServiceUnavailable,
    UnprocessableContent,
)
from zm_api.registry import SLUG, Client, Stage
from zm_schema import validate
from zm_schema.locale import case_nouns
from zm_schema.models import Id

STEPS = (
    "supabase_project",  # S2-02a (#24)
    "vault_migrations",
    "data_api_off",
    "bucket",
    "registry",
    "operaton_service",  # S2-02b (#25)
    "operaton_health",
    "seed_draft",
)
"""Provisioning steps in `seq` order; each is idempotent, and the worker runs them in order."""
DELETE_STEP = "delete"
RELEASE_STEP = "release"
"""The worker's step that removes a client; the console's Delete queues it alone."""

SLUG_MAX = 40  # ends up in `zm-<slug>` and `operaton-<slug>.railway.internal`
Slug = Annotated[str, StringConstraints(pattern=SLUG)]
WorkspaceCode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{2,63}$")]
ClientStatus = Literal["new", "provisioning", "ready", "failed", "suspended", "revoked", "deleting"]
"""`revoked`: access off, data kept (an unpaid bill); `deleting`: queued for the worker's
`delete` step, which removes the client's Railway service, Supabase project and this row."""
StepStatus = Literal["pending", "running", "done", "failed", "needs_human"]
_log = logging.getLogger("zm_api.clients")


def slugify(name: str) -> str:
    """`Matrix Retail` → `matrix-retail`; empty when the name has no ASCII letters or digits."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:SLUG_MAX].strip("-")


def suggest_code(slug: str) -> str:
    """`<SLUG>-<4 random A-Z0-9>`, e.g. `MATRIX-RETAIL-7Q2K`."""
    alphabet = string.ascii_uppercase + string.digits
    return f"{slug.upper()}-{''.join(secrets.choice(alphabet) for _ in range(4))}"


# --- API shapes ------------------------------------------------------------------------------


class TemplateOut(BaseModel):
    key: str
    name: str
    origin: Literal["disk", "client"] = "disk"
    source_client: str | None = None
    source_version: int | None = None
    default: bool = False
    """What a new client starts from unless the owner picks another (issue 439)."""


class TemplateIn(BaseModel):
    key: Id
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    version: int | None = Field(default=None, ge=1)
    """The release to save; none = the active one."""


class ClientIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    slug: Slug | None = None
    """Defaults from the name."""
    workspace_code: WorkspaceCode | None = None
    """Defaults to `<SLUG>-<4 random A-Z0-9>`; fixed once the client exists."""
    template_key: str = Field(min_length=1)


class StepOut(BaseModel):
    step: str
    seq: int
    status: StepStatus
    attempts: int
    last_error: str | None
    """For `needs_human`, the exact click path for a person."""
    updated_at: datetime


class PassedCheck(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    step: Literal["publish", "release"]
    """What it let go on: the version's Publish, or Release to client."""
    rule: str
    title: str
    summary: str
    problems: int
    reason: str
    by_name: str
    passed_at: datetime


class ReleaseOut(BaseModel):
    version: int
    deployment_id: str
    published_at: datetime
    published_by: UUID | None
    engine_check_skipped: str | None = None
    """Issue 531: why it went out without the sandbox engine's check (the owner's reason on a live
    client); null when the check ran, or for a release older than this record."""
    checks_passed: list[PassedCheck] | None = None
    """Issue 539: the build checks a person let it through with, oldest first."""
    tried_by: str | None = None
    """Issue 748: who published it on a copy of the client first, and when."""
    tried_at: datetime | None = None
    urgent_reason: str | None = None
    """Why it went out to a live client without a try."""


class ClientOut(BaseModel):
    id: UUID
    slug: str
    name: str
    workspace_code: str
    template_key: str
    status: ClientStatus
    stage: Stage
    """#358: `rehearsal` until released: its people are test users and nobody gets an invite."""
    created_at: datetime
    last_release: int | None
    """The newest release's version; null before the first publish."""


class HistoryTableSize(BaseModel):
    name: str
    """An `act_hi_*` table of the client's engine."""
    bytes: int
    rows: int | None = None
    rows_30d: int | None = None
    """Rows added in the last 30 days; null when unreadable or the table has no time column."""


class EngineHistory(BaseModel):
    """The newest engine history reading (S3-60, `zm-worker history-size`): sizes and counts."""

    measured_at: datetime
    operaton_bytes: int
    """The whole `operaton` schema: tables with their indexes and TOAST."""
    history_bytes: int
    """The `act_hi_*` tables."""
    database_bytes: int
    growth_bytes_30d: int | None
    """Estimated history growth over the last 30 days, from the rows added in that window."""
    rows_30d: int | None
    disk_bytes: int | None
    """The project's disk; null when unknown (a local client, or no Management API answer)."""
    disk_used_bytes: int | None
    disk_share: float | None
    """Used disk (or, without that, the database) over the disk, 0–1; null without a disk."""
    disk_warning: bool
    """At DISK_WARN of the disk or more: the console warns."""
    largest: list[HistoryTableSize]
    """The largest `act_hi_*` tables, largest first."""


class PauseOut(BaseModel):
    """A paused client (issue 732), and how far the worker is with holding its cases, or, once
    `resume_at` is set, with letting them go on."""

    reason: str
    at: datetime
    resume_at: datetime | None
    total: int | None
    """Null until the worker has counted them."""
    done: int
    error: str | None
    """What the worker last ran into; it keeps trying."""


class ClientDetail(ClientOut):
    pause: PauseOut | None = None
    deletion: client_deletion.DeletionOut | None = None
    """It is going to be deleted (issue 704)."""
    steps: list[StepOut]
    releases: list[ReleaseOut]
    """Newest first."""
    engine_history: EngineHistory | None = None
    """Null until the worker's first reading."""


class UserCounts(BaseModel):
    active: int
    invited: int
    deactivated: int


class FlowCases(BaseModel):
    flow: str
    """The flow's key in the active release."""
    count: int
    """Its cases still running, whichever release they started on."""


class CaseNouns(BaseModel):
    """What the client calls its cases, lower case, for the console's words about them ("running
    sites"): its one flow's labels, or "case"/"cases" with several (`case_nouns`)."""

    one: str
    many: str


class LastRelease(BaseModel):
    version: int
    published_at: datetime


class Probe(BaseModel):
    up: bool
    ms: float | None
    """How long it took to answer; null when it failed or didn't answer within PROBE_TIMEOUT."""


class Health(BaseModel):
    operaton: Probe
    """Operaton Run's `GET /health` over the private network."""
    db: Probe
    """`select 1` on the client's vault."""


class ClientOverview(BaseModel):
    """Counts and status only (PRODUCT.md, owner step 8): never a person's name or email, nor a
    form value. The console names the client from `GET /owner/clients`."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: UUID
    slug: str
    status: ClientStatus
    """Its provisioning status. Only a ready client is probed; the rest is null until then."""
    users: UserCounts | None = None
    cases_in_progress: list[FlowCases] | None = None
    """Per flow of the active release; null when its vault or engine didn't answer."""
    needs_attention: int | None = None
    """Failed steps holding cases up (#245); null when its vault or engine didn't answer."""
    last_release: LastRelease | None = None
    """The active release."""
    case_nouns: CaseNouns | None = None
    """From the active release; null before one."""
    health: Health | None = None


# --- queries ---------------------------------------------------------------------------------

DISK_WARN = 0.7
"""The share of a client's disk at which the console warns (S3-60)."""


def engine_history(row: Any) -> EngineHistory:
    """A `platform.engine_history` row as the console shows it, with the disk share worked out."""
    used = row["disk_used_bytes"] if row["disk_used_bytes"] is not None else row["database_bytes"]
    share = round(used / row["disk_bytes"], 4) if row["disk_bytes"] else None
    largest = row["largest"] or []
    if isinstance(largest, str):  # asyncpg hands an untyped jsonb column over as text
        largest = json.loads(largest)
    return EngineHistory(
        **{k: row[k] for k in EngineHistory.model_fields if k in row and k != "largest"},
        disk_share=share,
        disk_warning=share is not None and share >= DISK_WARN,
        largest=[HistoryTableSize(**t) for t in largest],
    )


_CLIENTS = (
    "select id, slug, name, workspace_code, template_key, status, stage, created_at,"
    " (select max(version) from platform.releases r where r.client_id = c.id) as last_release"
    " from platform.clients c"
)


async def _detail(conn: AsyncConnection, client_id: UUID) -> ClientDetail:
    row = (
        (await conn.execute(text(f"{_CLIENTS} where id = :id"), {"id": client_id}))
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise NotFound("No such client")
    steps = await conn.execute(
        text(
            "select step, seq, status, attempts, last_error, updated_at"
            " from platform.provisioning_steps where client_id = :id order by seq"
        ),
        {"id": client_id},
    )
    releases = await conn.execute(
        text(
            "select version, deployment_id, published_at, published_by, engine_check_skipped,"
            " checks_passed, tried_by, tried_at, urgent_reason from platform.releases"
            " where client_id = :id order by version desc"
        ),
        {"id": client_id},
    )
    history = (
        (
            await conn.execute(
                text(
                    "select measured_at, operaton_bytes, history_bytes, database_bytes,"
                    " growth_bytes_30d, rows_30d, disk_bytes, disk_used_bytes, largest"
                    " from platform.engine_history where client_id = :id"
                    " order by measured_at desc limit 1"
                ),
                {"id": client_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    pause = await conn.execute(
        text(
            "select reason, at, resume_at, total, done, error from platform.client_pauses"
            " where client_id = :id and ended_at is null"
        ),
        {"id": client_id},
    )
    return ClientDetail(
        **row,
        pause=next((PauseOut(**p) for p in pause.mappings()), None),
        deletion=await client_deletion.waiting(conn, client_id),
        steps=[StepOut(**s) for s in steps.mappings()],
        releases=[ReleaseOut(**r) for r in releases.mappings()],
        engine_history=engine_history(history) if history else None,
    )


def _field(path: str, message: str) -> list[FieldError]:
    return [FieldError(path=path, message=message)]


_TAKEN = {
    "clients_slug_key": ("Slug taken", "/slug", "Another client already uses this slug"),
    "clients_workspace_code_key": (
        "Workspace code taken",
        "/workspace_code",
        "This workspace code is already taken",
    ),
}
"""Unique constraints on `platform.clients` → the 409 for the field they guard."""


# --- the owner dashboard (#47) ---------------------------------------------------------------

PROBE_TIMEOUT = 3.0
"""Seconds a client's vault (`select 1`) and its engine (`/health`) each get to answer; they are
probed at once. Only these two decide its dots."""
QUERY_TIMEOUT = 3.0
"""Seconds the follow-up reads get: the vault's user counts and active release, then the engine's
running cases per flow. Too slow or failing, they show as null while the dots stay green."""
PROBE_WORST = PROBE_TIMEOUT + 2 * QUERY_TIMEOUT
"""Longest a client's probe can take: vault `select 1` then its reads (the engine's /health runs
beside them), then the engine's counts."""
CLOSE_TIMEOUT = 1.0
"""Seconds closing a client's vault engine and Operaton client gets; past it the client shows as
unreachable."""
CLIENT_LIMIT = PROBE_WORST + CLOSE_TIMEOUT
"""Hard cap on one client's whole entry, closing included: past it the client shows as
unreachable, so one that stalls can't hold the lock."""
CLEANUP_LIMIT = 300.0
"""While a client's last check is still cleaning up behind the answer, it gets no new one and shows
as unreachable, so a silent vault can't collect one more connection per refresh. After this many
seconds it is checked again: a clean-up the network never ends mustn't keep a client that is back
red for good."""
REGISTRY_TIMEOUT = 3.0
"""Seconds the platform registry gets to list the clients; past it the request fails (503)."""
OVERVIEW_TTL = 30.0
"""Seconds the dashboard's answer is reused, counted from when its probe started."""
CONSOLE_POLL = 15.0
"""The console's poll (POLL_MS in apps/console/src/ClientCards.tsx; a test keeps them equal).

Red within 60 s (#47): an engine that dies just after a probe is seen by the first probe started
after the answer expires (OVERVIEW_TTL), which the console asks for within one poll
(CONSOLE_POLL), and that answer arrives within REGISTRY_TIMEOUT + CLIENT_LIMIT:
30 + 15 + 3 + 10 = 58 s <= 60 s."""
RED_WITHIN = 60.0
clock = time.monotonic  # tests move it

_USERS = text(
    "select count(*) filter (where status = 'active') as active,"
    " count(*) filter (where status = 'invited') as invited,"
    " count(*) filter (where status = 'deactivated') as deactivated from app.users"
    " where not is_system"
)
_PAUSED = text(
    "select code, flow_key from app.cases"
    " where archived_at is not null and archive_state is not null"
)
_DOWN = Probe(up=False, ms=None)


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


_checked: ContextVar[UUID | None] = ContextVar("checked", default=None)
"""The client a check's tasks are for; a task started by one inherits it."""
_left: dict[asyncio.Task[Any], tuple[UUID | None, float]] = {}
"""Work that runs on behind the answer (`_behind`), held so it isn't garbage-collected: its client
and when it started."""


def _cleaned_up(task: asyncio.Task[Any]) -> None:
    _left.pop(task, None)
    if not task.cancelled():
        task.exception()  # read, or asyncio logs it as never retrieved


def _behind[T](work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """`work` as a task of its own, which nobody has to wait for."""
    task = asyncio.create_task(work)
    _left[task] = _checked.get(), clock()
    task.add_done_callback(_cleaned_up)
    return task


async def _within[T](seconds: float, work: Coroutine[Any, Any, T]) -> T:
    """`work`'s result, or TimeoutError after `seconds`. `asyncio.timeout` fires once and then
    waits, without a limit, for what it cancelled to clean up: closing the connection of a vault
    that went silent held the whole list up (issue 561). Here the clean-up runs on behind the
    answer."""
    task = _behind(work)
    try:
        await asyncio.wait({task}, timeout=seconds)
        if not task.done():
            raise TimeoutError
        return task.result()
    finally:
        task.cancel()  # nothing happens to one that is done


def _still_cleaning(client: UUID) -> bool:
    now = clock()
    return any(c == client and now - at < CLEANUP_LIMIT for c, at in _left.values())


@dataclass
class _Vault:
    probe: Probe = field(default_factory=lambda: _DOWN)
    users: UserCounts | None = None
    active: releases.ReleaseRow | None = None
    flows: dict[str, str] | None = None
    """Flow key → its main process key in the active release; None when they couldn't be read."""
    archived: dict[str, str] = field(default_factory=dict)
    """Case code → its flow, for the cases archived while they ran (issue 555): in no count."""


async def _vault(ctx: ClientContext) -> _Vault:
    """`select 1` within PROBE_TIMEOUT, then the user counts and the active release within
    QUERY_TIMEOUT: when only those fail, the vault is still up."""
    out, start, stack = _Vault(), time.perf_counter(), AsyncExitStack()
    between = False  # the probe is done and the reads haven't begun: neither closes `stack`

    async def probe() -> AsyncConnection:
        nonlocal between
        try:
            conn = await stack.enter_async_context(ctx.db.connect())
            await conn.execute(text("select 1"))
        except BaseException:
            await stack.aclose()
            raise
        between = True
        return conn

    async def reads(conn: AsyncConnection) -> _Vault:
        nonlocal between
        between = False
        async with stack:
            users = UserCounts(**(await conn.execute(_USERS)).mappings().one())
            active = await releases.active_release(conn)
            archived = {r.code: r.flow_key for r in await conn.execute(_PAUSED)}
        flows = active.process_keys if active else {}
        return _Vault(out.probe, users, active, flows, archived)

    try:
        conn = await _within(PROBE_TIMEOUT, probe())
        out.probe = Probe(up=True, ms=_ms(start))
        out = await _within(QUERY_TIMEOUT, reads(conn))
    except Exception:  # down, too slow, or anything else: only this client is affected
        what = "reads" if out.probe.up else "probe"
        _log.warning(
            f"dashboard: vault {what} failed", extra={"client": ctx.client.slug}, exc_info=True
        )
    finally:
        if between:  # cancelled just then
            _behind(stack.aclose())
    return out


async def _engine(ctx: ClientContext) -> Probe:
    """Operaton Run's /health within PROBE_TIMEOUT."""
    start = time.perf_counter()
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            await ctx.operaton.health()
        return Probe(up=True, ms=_ms(start))
    except Exception:  # OperatonError, NotFound with /health turned off, too slow, or anything else
        _log.warning(
            "dashboard: engine probe failed", extra={"client": ctx.client.slug}, exc_info=True
        )
        return _DOWN


async def _cases(
    ctx: ClientContext, flows: dict[str, str], archived: dict[str, str]
) -> list[FlowCases] | None:
    """The running instances of each flow's main process, all at once, within QUERY_TIMEOUT,
    without the archived cases."""
    try:
        async with asyncio.timeout(QUERY_TIMEOUT):
            counts = await asyncio.gather(
                *(ctx.operaton.count_instances(k) for k in flows.values())
            )
    except Exception:
        _log.warning(
            "dashboard: engine counts failed", extra={"client": ctx.client.slug}, exc_info=True
        )
        return None
    away = Counter(archived.values())
    return [
        FlowCases(flow=f, count=max(n - away[f], 0)) for f, n in zip(flows, counts, strict=True)
    ]


async def _attention(ctx: ClientContext, archived: dict[str, str]) -> int | None:
    """How many failed steps hold cases up (#245), within QUERY_TIMEOUT; none of an archived one."""
    try:
        async with asyncio.timeout(QUERY_TIMEOUT):
            found = await ctx.operaton.root_incidents()
            if not found or not archived:
                return len(found)
            ids = sorted({str(i["processInstanceId"]) for i in found if i.get("processInstanceId")})
            away = {
                i["id"]
                for i in await ctx.operaton.process_instances(ids)
                if i.get("businessKey") in archived
            }
            return sum(i.get("processInstanceId") not in away for i in found)
    except Exception:
        _log.warning(
            "dashboard: incidents failed", extra={"client": ctx.client.slug}, exc_info=True
        )
        return None


def _unreachable(row: Client) -> ClientOverview:
    return ClientOverview(
        id=row.id, slug=row.slug, status=row.status, health=Health(operaton=_DOWN, db=_DOWN)
    )


async def _overview(row: Client) -> ClientOverview:
    out = ClientOverview(id=row.id, slug=row.slug, status=row.status)
    if row.status != "ready":  # nothing to probe yet
        return out
    try:
        # its own vault engine and Operaton client, not the Resolver's: with more clients ready
        # than the Resolver keeps, it would close the ones other requests are using
        ctx = open_context(row, poolclass=NullPool)
    except Exception:  # no secrets or Operaton URL, or sealed with another key: unreachable
        _log.warning("dashboard: can't open the client", extra={"client": row.slug}, exc_info=True)
        return _unreachable(row)
    try:
        vault, operaton = await asyncio.gather(_vault(ctx), _engine(ctx))
        if operaton.up and vault.flows is not None:
            out.cases_in_progress, out.needs_attention = (
                await asyncio.gather(
                    _cases(ctx, vault.flows, vault.archived), _attention(ctx, vault.archived)
                )
                if vault.flows
                else ([], 0)
            )
    finally:
        try:
            await _within(CLOSE_TIMEOUT, ctx.aclose())
        except TimeoutError:  # stalled: `_bounded` shows the client as unreachable
            raise
        except Exception:  # closing is best effort; the answer stands
            _log.warning("dashboard: close failed", extra={"client": row.slug}, exc_info=True)
    out.health = Health(operaton=operaton, db=vault.probe)
    out.users = vault.users
    if vault.active:
        out.last_release = LastRelease(
            version=vault.active.version, published_at=vault.active.published_at
        )
        one, many = case_nouns(vault.active.workflow)
        out.case_nouns = CaseNouns(one=one, many=many)
    return out


async def _bounded(row: Client) -> ClientOverview:
    """`_overview` within CLIENT_LIMIT; past it, when its close stalls, or while its last check is
    still cleaning up, unreachable."""
    if row.status == "ready" and _still_cleaning(row.id):
        _log.warning(
            "dashboard: not checked, its last check is still closing", extra={"client": row.slug}
        )
        return _unreachable(row)
    _checked.set(row.id)
    try:
        return await _within(CLIENT_LIMIT, _overview(row))
    except TimeoutError:
        _log.warning("dashboard: probe exceeded its limit", extra={"client": row.slug})
        return _unreachable(row)


@dataclass
class _Overview:
    """The dashboard's cached answer on `app.state.overview`, refreshed by one request at a time."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    at: float = 0.0
    answer: list[ClientOverview] | None = None
    generation: int = 0
    """Bumped by `forget_overview`, so a probe started before it doesn't store its answer."""

    def fresh(self, now: float) -> list[ClientOverview] | None:
        return self.answer if self.answer is not None and now - self.at < OVERVIEW_TTL else None


def _cache(app: Any) -> _Overview:
    cache = getattr(app.state, "overview", None)
    if cache is None:
        cache = app.state.overview = _Overview()
    return cache


def forget_overview(request: Request) -> None:
    """Drop the dashboard's cached answer: a client was created, re-queued or published."""
    cache = _cache(request.app)
    cache.answer, cache.generation = None, cache.generation + 1


# --- routes ----------------------------------------------------------------------------------

routes = owner_router()


def _platform(request: Request) -> Any:
    return request.app.state.platform.engine()


@routes.get("/templates")
async def list_templates(request: Request) -> list[TemplateOut]:
    """Starter templates for a new client (`zm-api templates sync` fills them), as offered
    (issue 439): Blank first and marked default, then the examples, then client-saved templates;
    test-only ones (qsr) are left out but can still be created from by key."""
    async with _platform(request).connect() as conn:
        rows = await conn.execute(
            text(
                "select distinct on (key) key, name, origin, source_client, source_version"
                " from platform.templates order by key, version desc"
            )
        )
        found = [TemplateOut(**r) for r in rows.mappings()]
    return [
        t.model_copy(update={"default": t.origin == "disk" and t.key == templates.DEFAULT_TEMPLATE})
        for t in templates.offered(found)
    ]


@routes.post("/clients/{client_id}/templates", status_code=201)
async def save_template(
    client_id: UUID, body: TemplateIn, ctx: OwnedClient, owner: OwnerCtx, request: Request
) -> TemplateOut:
    """Save one of the client's published releases as a template (owner-only): 422 when it
    isn't a valid workflow, 409 when the key is taken (disk or client)."""
    async with ctx.db.connect() as conn:
        release = (
            await releases.active_release(conn)
            if body.version is None
            else await _release_row(conn, body.version)
        )
    if release is None:
        raise NotFound(
            "No release to save" if body.version is None else f"No release v{body.version}"
        )
    errors = validate(release.workflow)
    if errors:
        raise UnprocessableContent(
            "The release isn't a valid workflow",
            errors=[FieldError(path=e.path, message=e.message) for e in errors],
        )
    if body.key in {t.key for t in templates.load_templates()}:
        raise Conflict(f"Template '{body.key}' exists already")
    try:
        async with _platform(request).begin() as conn:
            await conn.execute(
                text(
                    "insert into platform.templates (key, version, name, workflow_json, origin,"
                    " source_client, source_version, created_by) values (:key, 1, :name,"
                    " cast(:wf as jsonb), 'client', :client, :v, :by)"
                ),
                {
                    "key": body.key,
                    "name": body.name,
                    "wf": json.dumps(release.workflow),
                    "client": ctx.client.slug,
                    "v": release.version,
                    "by": owner.owner_id,
                },
            )
    except IntegrityError:
        raise Conflict(f"Template '{body.key}' exists already") from None
    return TemplateOut(
        key=body.key,
        name=body.name,
        origin="client",
        source_client=ctx.client.slug,
        source_version=release.version,
    )


async def _release_row(conn: AsyncConnection, version: int) -> releases.ReleaseRow | None:
    result = await conn.execute(
        text(f"select {releases._COLUMNS} from app.releases where version = :v"), {"v": version}
    )
    mapping = result.mappings().one_or_none()
    return None if mapping is None else releases._row(mapping)


@routes.get("/clients")
async def list_clients(request: Request) -> list[ClientOut]:
    async with _platform(request).connect() as conn:
        rows = await conn.execute(text(f"{_CLIENTS} order by created_at desc"))
        return [ClientOut(**r) for r in rows.mappings()]


@routes.get("/clients/overview")  # before /clients/{client_id}, which would take it for an id
async def clients_overview(request: Request) -> list[ClientOverview]:
    """Per client: account counts, cases in progress per flow, the active release, and the health
    of its Operaton and vault. Every client is probed at once, each with PROBE_TIMEOUT, so one
    that is down never holds up or fails the rest. The answer is kept OVERVIEW_TTL seconds."""
    cache = _cache(request.app)
    if (answer := cache.fresh(clock())) is not None:
        return answer
    async with cache.lock:  # one request probes; the others wait for its answer
        now = clock()
        if (answer := cache.fresh(now)) is not None:
            return answer
        generation = cache.generation
        try:
            async with asyncio.timeout(REGISTRY_TIMEOUT), _platform(request).connect() as conn:
                rows = await conn.execute(
                    text("select * from platform.clients order by created_at desc")
                )
                found = [registry.from_row(r) for r in rows.mappings()]
        except TimeoutError:
            _log.warning("dashboard: the platform registry didn't answer")
            raise ServiceUnavailable("The client registry didn't answer; try again") from None
        # each probe opens its own vault connection: about two per client a minute per API process
        probed = await asyncio.gather(*(_bounded(row) for row in found), return_exceptions=True)
        out = []
        for row, got in zip(found, probed, strict=True):
            if isinstance(got, BaseException):  # never expected; only that client turns red
                _log.error("dashboard: probe crashed", extra={"client": row.slug}, exc_info=got)
                got = _unreachable(row)
            out.append(got)
        if cache.generation == generation:
            cache.at, cache.answer = now, out
        return out


def named(body: ClientIn) -> ClientIn:
    """`body` with the slug and workspace code it leaves out; 422 when the name gives no slug."""
    slug = body.slug or slugify(body.name)
    if not slug:
        raise UnprocessableContent(
            "Choose a slug", errors=_field("/slug", "The name has no letters or digits to use")
        )
    return body.model_copy(
        update={"slug": slug, "workspace_code": body.workspace_code or suggest_code(slug)}
    )


async def insert_client(conn: AsyncConnection, body: ClientIn, by: UUID) -> ClientDetail:
    """The client and its provisioning steps, in the caller's transaction: once it commits, the
    worker picks them up. 422 for an unknown template, 409 for a slug or code already taken."""
    body = named(body)
    found = await conn.execute(
        text("select 1 from platform.templates where key = :k limit 1"),
        {"k": body.template_key},
    )
    if found.first() is None:
        raise UnprocessableContent(
            "Unknown template", errors=_field("/template_key", "No such template")
        )
    try:
        client_id = (
            await conn.execute(
                text(
                    "insert into platform.clients (slug, name, workspace_code, template_key,"
                    " status, created_by) values (:slug, :name, :code, :template,"
                    " 'provisioning', :by) returning id"
                ),
                {
                    "slug": body.slug,
                    "name": body.name,
                    "code": body.workspace_code,
                    "template": body.template_key,
                    "by": by,
                },
            )
        ).scalar_one()
    except IntegrityError as exc:
        # asyncpg's error (the cause of SQLAlchemy's) names the constraint; anything else,
        # e.g. `created_by` pointing at a removed owner, isn't the person's input
        taken = _TAKEN.get(getattr(exc.orig.__cause__, "constraint_name", None))
        if taken is None:
            raise
        title, path, message = taken
        raise Conflict(title, errors=_field(path, message)) from None
    await conn.execute(
        text(
            "insert into platform.provisioning_steps (client_id, step, seq)"
            " select :id, step, seq from unnest(cast(:steps as text[]))"
            " with ordinality as s(step, seq)"
        ),
        {"id": client_id, "steps": list(STEPS)},
    )
    await client_log.add(conn, client_id, "created", by)
    return await _detail(conn, client_id)


@routes.post("/clients", status_code=201)
async def create_client(body: ClientIn, owner: OwnerCtx, request: Request) -> ClientDetail:
    """The client and its provisioning steps, in one transaction; the worker takes it from here."""
    async with _platform(request).begin() as conn:
        detail = await insert_client(conn, body, owner.owner_id)
    forget_overview(request)  # after the commit, so the next probe sees it
    return detail


@routes.get("/clients/{client_id}")
async def get_client_detail(client_id: UUID, request: Request) -> ClientDetail:
    """The client with its provisioning steps and releases (the console polls this)."""
    async with _platform(request).connect() as conn:
        return await _detail(conn, client_id)


@routes.post("/clients/{client_id}/provisioning/retry")
async def retry_provisioning(client_id: UUID, request: Request) -> ClientDetail:
    """Re-queue the first failed (or `needs_human`) step only; every other step is left alone.

    Should the worker carry on past a stuck step, a later stuck one waits for the next retry."""
    async with _platform(request).begin() as conn:
        exists = await conn.execute(
            text("select 1 from platform.clients where id = :id for update"), {"id": client_id}
        )
        if exists.first() is None:
            raise NotFound("No such client")
        await requeue(conn, client_id)
        detail = await _detail(conn, client_id)
    forget_overview(request)
    return detail


async def requeue(conn: AsyncConnection, client_id: UUID) -> str:
    """The client's first failed (or `needs_human`) step, pending again; 409 without one."""
    requeued = await conn.execute(
        text(
            "update platform.provisioning_steps set status = 'pending', attempts = 0,"
            " last_error = null, updated_at = now() where client_id = :id and seq = ("
            " select min(seq) from platform.provisioning_steps where client_id = :id"
            " and status in ('failed', 'needs_human')) returning step"
        ),
        {"id": client_id},
    )
    step = requeued.scalar_one_or_none()
    if step is None:
        raise Conflict("No failed step to retry")
    await conn.execute(
        text(
            "update platform.clients set status = 'provisioning', updated_at = now()"
            " where id = :id and status = 'failed'"
        ),
        {"id": client_id},
    )
    return step


# --- lifecycle: pause, resume, delete -------------------------------------------------------


class DeleteIn(BaseModel):
    confirm: str
    """The client's slug, typed by the owner: a delete removes everything and can't be undone."""
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    """Kept in the log, and in the mail to every owner; the client never sees it."""


class PauseIn(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    """Kept for us: the client never sees it."""


@routes.post("/clients/{client_id}/revoke")
async def revoke_client(
    client_id: UUID, body: PauseIn, owner: OwnerCtx, request: Request
) -> ClientDetail:
    """Pause: nobody signs in, open sessions and assistant tokens are refused, the worker's jobs
    (reminders, notifications, connectors) skip it. The worker then holds every running case
    (`zm_worker.client_pauses`, issue 732), so no deadline passes; `resume` lets them go on."""
    async with _platform(request).begin() as conn:
        paused = await conn.execute(
            text(
                "with c as (update platform.clients set status = 'revoked', updated_at = now()"
                " where id = :id and status = 'ready' returning id)"
                " insert into platform.client_pauses (client_id, reason, by_owner)"
                " select id, :reason, cast(:owner as uuid) from c"
                # one left open by a resume from before issue 732, pressed during its deploy
                " on conflict (client_id) where ended_at is null do update set"
                " reason = excluded.reason, by_owner = excluded.by_owner, at = excluded.at,"
                " resumed_by = null, resume_at = null, total = null, done = 0, error = null"
                " returning 1"
            ),
            {"id": client_id, "reason": body.reason, "owner": owner.owner_id},
        )
        detail = await _detail(conn, client_id)  # 404 for an unknown one
        if paused.first() is None:
            raise Conflict("Only a ready client can be paused")
        await client_log.add(conn, client_id, "paused", owner.owner_id, body.reason)
    # this process at once; other API processes within the resolver's row TTL (60 s)
    request.app.state.resolver.forget(detail.slug)
    forget_overview(request)
    return detail


@routes.post("/clients/{client_id}/resume", status_code=202)
async def resume_client(client_id: UUID, owner: OwnerCtx, request: Request) -> ClientDetail:
    """The worker moves every date by the length of the pause, then turns access back on."""
    async with _platform(request).begin() as conn:
        # locked as a delete locks it: one asked for at this moment is seen here, or sees this
        await conn.execute(
            text("select 1 from platform.clients where id = :id for update"), {"id": client_id}
        )
        if await client_deletion.waiting(conn, client_id) is not None:
            raise Conflict("This client is going to be deleted: cancel that, and it goes on")
        resumed = await conn.execute(
            text(
                # inserted when it was paused from before issue 732, during its deploy
                "insert into platform.client_pauses as p (client_id, reason, resumed_by, resume_at)"
                " select id, 'Paused before reasons were kept', cast(:owner as uuid), now()"
                " from platform.clients where id = :id and status = 'revoked'"
                " on conflict (client_id) where ended_at is null do update set"
                " resumed_by = excluded.resumed_by, resume_at = excluded.resume_at,"
                " total = null, done = 0, error = null where p.resume_at is null returning 1"
            ),
            {"id": client_id, "owner": owner.owner_id},
        )
        detail = await _detail(conn, client_id)  # 404 for an unknown one
        if resumed.first() is None:
            raise Conflict("This client isn't paused, or is being resumed already")
        await client_log.add(conn, client_id, "resumed", owner.owner_id)
    return detail


@routes.post("/clients/{client_id}/release", status_code=202, dependencies=[second_step.Confirmed])
async def release_client(client_id: UUID, owner: OwnerCtx, request: Request) -> ClientDetail:
    """Release to client (issue 363): stage `releasing` at once, which takes the client out of the
    worker's loops, and the worker's `release` step queued after its provisioning steps. That
    step purges the rehearsal from the engine, the vault and the bucket, then makes it live; a
    failed one is retried like any step. Asked again while releasing, it changes nothing.
    A check that stops the published release refuses it (issue 539, 422 with code `checks`)."""
    async with _platform(request).connect() as conn:
        row = await registry.get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    if row.stage != "rehearsal" or row.status != "ready" or not _has_vault(row):
        return await _release(
            request, client_id, None, owner.owner_id
        )  # refused, nothing to do, or no release
    ctx = await request.app.state.resolver.context(row)
    try:
        async with checks.release_gate(ctx) as gate:
            return await _release(request, client_id, gate, owner.owner_id)
    except (SQLAlchemyError, OSError) as e:
        raise ServiceUnavailable("Couldn't check the release; try again") from e


def _has_vault(row: Client) -> bool:
    return bool(row.operaton_url and row.secrets)


async def _release(
    request: Request, client_id: UUID, gate: checks.Gate | None, by: UUID
) -> ClientDetail:
    """`gate`: the checks that let it go on, whose lock its caller holds."""
    async with _platform(request).begin() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "select slug, status, stage, operaton_url is not null and secrets is not"
                        " null as vault from platform.clients where id = :id for update"
                    ),
                    {"id": client_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFound("No such client")
        if row["stage"] == "live":
            raise Conflict("This client is already live")
        copied = await conn.execute(
            text("select 1 from platform.client_trials where copy_id = :id"), {"id": client_id}
        )
        if copied.first() is not None:
            raise Conflict("This is a copy to try a change on: release the change on the client")
        if row["status"] != "ready":
            raise Conflict("Only a ready client can be released")
        if gate is None and row["stage"] == "rehearsal" and row["vault"]:
            raise Conflict("The client has changed; try again")  # it became ready since
        await conn.execute(
            text(
                "update platform.clients set stage = 'releasing', updated_at = now()"
                " where id = :id and stage = 'rehearsal'"
            ),
            {"id": client_id},
        )
        await conn.execute(
            text(
                "insert into platform.provisioning_steps (client_id, step, seq)"
                " select :id, :step, coalesce(max(seq), 0) + 1 from platform.provisioning_steps"
                " where client_id = :id on conflict (client_id, step) do nothing"
            ),
            {"id": client_id, "step": RELEASE_STEP},
        )
        if gate is not None and gate.version is not None:
            await checks.log(conn, client_id, gate.version, "release", gate.checks)
            await client_log.add(conn, client_id, "released", by, f"v{gate.version}")
        detail = await _detail(conn, client_id)
    request.app.state.resolver.forget(row["slug"])
    forget_overview(request)
    return detail


@routes.post("/clients/{client_id}/delete", status_code=202, dependencies=[second_step.Confirmed])
async def delete_client(
    client_id: UUID, body: DeleteIn, owner: OwnerCtx, request: Request
) -> ClientDetail:
    """Deletes the client: access off at once. One that is or was live is kept a week, in which any
    owner may cancel (`client_deletion`, issue 704). One that never was goes now: the worker's
    `delete` step removes its Railway service and Supabase project (vault, files, users) and last
    its registry row, which cascades to everything the platform keeps about it but the log."""
    async with _platform(request).begin() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "select id, slug, name, status, stage from platform.clients"
                        " where id = :id for update"
                    ),
                    {"id": client_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFound("No such client")
        if body.confirm != row["slug"]:
            raise UnprocessableContent(
                "Type the client's slug to delete it",
                errors=_field("/confirm", f"Type {row['slug']} to confirm"),
            )
        if row["status"] == "deleting":
            raise Conflict("This client is already being deleted")
        if row["stage"] == "releasing":
            raise Conflict("The client is being released; delete once that ends")
        if row["stage"] == "live":
            await client_deletion.ask(conn, row, body.reason, owner.owner_id)
        else:
            await client_deletion.at_once(conn, row, body.reason, owner.owner_id)
        detail = await _detail(conn, client_id)
    request.app.state.resolver.forget(row["slug"])
    forget_overview(request)
    return detail


@routes.post("/clients/{client_id}/delete/cancel", status_code=202)
async def cancel_delete(client_id: UUID, owner: OwnerCtx, request: Request) -> ClientDetail:
    """Keeps a client that was going to be deleted: it goes on as it was before, once the worker
    has moved its dates by the days it stood still. 409 once the removal began."""
    async with _platform(request).begin() as conn:
        await client_deletion.cancel(conn, client_id, owner.owner_id)
        detail = await _detail(conn, client_id)
    forget_overview(request)
    return detail
