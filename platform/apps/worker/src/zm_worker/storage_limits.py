"""Each client's storage (issue 752): how big one upload may be, raised when a Publish needs more,
and how much its files take.

- `answer_requests`, every few seconds: a Publish left the size it needs on
  `platform.client_storage` (`zm_api.storage_limits`). The project's limit is read and, when it is
  lower, raised to that size, then the bucket's. Neither is ever lowered. A plan that doesn't allow
  it answers 402 and changes nothing: that is written down as refused.
- `measure_due`, checked hourly, a client once a day: the project's limit, our organisation's plan,
  and the bytes of the files in the client's vault, with those of the last 30 days. Sizes only.

Management API: `GET`/`PATCH /v1/projects/{ref}/config/storage` with `fileSizeLimit` in bytes and
`GET /v1/organizations/{slug}` with `plan`, read in https://api.supabase.com/api/v1-json on
2026-12-31. Without SUPABASE_ACCESS_TOKEN only the files are measured."""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta

import httpx
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import NullPool

from zm_api import secrets
from zm_api.context import PlatformRegistry, open_context
from zm_api.registry import Client, from_row, ready_clients
from zm_api.storage import BUCKET_TYPES, answer_status, auth_headers
from zm_worker.provision.supabase import API, BUCKET, _project_url

log = logging.getLogger("zm_worker.storage_limits")

MB = 1024 * 1024
DUE = timedelta(hours=23)
VAULT_TIMEOUT = 60
"""Seconds the sum over one client's files may take."""
BUCKET_TRIES = 5
"""Storage takes up the project's new limit a little after the PATCH: until then it refuses a
bucket limit above the old one (413)."""
AT_ONCE = 5
"""Clients answered side by side."""
STALE = timedelta(minutes=10)
"""A Publish waits seconds: a size asked for longer ago is nobody's any more."""


@dataclass
class Found:
    limit_mb: int
    plan: str | None
    refused: bool = False


def management() -> httpx.AsyncClient | None:
    token = os.environ.get("SUPABASE_ACCESS_TOKEN")
    if not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    return httpx.AsyncClient(base_url=API, headers=headers, timeout=20)


async def plan_of(mgmt: httpx.AsyncClient) -> str | None:
    """Our organisation's plan; None when it can't be read, which holds nothing up."""
    org = os.environ.get("SUPABASE_ORG_ID")
    if not org:
        return None
    try:
        answer = await mgmt.get(f"/v1/organizations/{org}")
        answer.raise_for_status()
        return answer.json().get("plan")
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("the plan is unknown (%s)", type(exc).__name__)
        return None


async def limit_of(mgmt: httpx.AsyncClient, ref: str) -> int:
    """The project's own limit for one file, in whole MB."""
    answer = await mgmt.get(f"/v1/projects/{ref}/config/storage")
    answer.raise_for_status()
    return int(answer.json()["fileSizeLimit"]) // MB


async def raise_to(
    mgmt: httpx.AsyncClient,
    http: httpx.AsyncClient,
    ref: str,
    service_key: str,
    mb: int,
    pause: float = 2.0,
) -> Found:
    """Makes the project, then its bucket, take files of `mb`; what took that already is left."""
    limit, plan = await limit_of(mgmt, ref), await plan_of(mgmt)
    if limit < mb:
        answer = await mgmt.patch(
            f"/v1/projects/{ref}/config/storage", json={"fileSizeLimit": mb * MB}
        )
        if answer.status_code == 402:
            return Found(limit, plan, refused=True)
        answer.raise_for_status()
        limit = await limit_of(mgmt, ref)
        if limit < mb:
            raise RuntimeError(f"the project still takes only {limit} MB after it was raised")
        log.info("the project takes files of %d MB now", limit)
    return Found(min(limit, await _raise_bucket(http, ref, service_key, mb, pause)), plan)


NONE = 1 << 31
"""MB, for a bucket with no limit of its own: the project's holds."""


async def _bucket_limit(http: httpx.AsyncClient, ref: str, service_key: str) -> int:
    """The bucket's own limit for one file, in whole MB."""
    url = f"{_project_url(ref)}/storage/v1/bucket/{BUCKET}"
    found = await http.get(url, headers=auth_headers(service_key))
    found.raise_for_status()
    own = found.json().get("file_size_limit")
    return NONE if own is None else int(own) // MB


async def _raise_bucket(
    http: httpx.AsyncClient, ref: str, service_key: str, mb: int, pause: float
) -> int:
    """The bucket's limit in MB, once it takes files of `mb`."""
    if (own := await _bucket_limit(http, ref, service_key)) >= mb:
        return own
    url, headers = f"{_project_url(ref)}/storage/v1/bucket/{BUCKET}", auth_headers(service_key)
    body = {"public": False, "allowed_mime_types": BUCKET_TYPES, "file_size_limit": mb * MB}
    for left in reversed(range(BUCKET_TRIES)):
        saved = await http.put(url, json=body, headers=headers)
        if answer_status(saved) != 413 or not left:
            break
        await asyncio.sleep(pause)
    saved.raise_for_status()
    return mb


# --- the registry --------------------------------------------------------------------------------


async def _keep(
    conn: AsyncConnection, client: Client, limit_mb: int, plan: str | None, *, read: bool = False
) -> None:
    """`read`: a daily reading, which may have begun before a Publish raised the limit. It is kept
    only while the registry still has the limit `client` was read with."""
    same = " and upload_limit_mb is not distinct from :was" if read else ""
    await conn.execute(
        text(
            "update platform.clients set upload_limit_mb = :mb,"
            f" storage_plan = coalesce(:plan, storage_plan) where id = :id{same}"
        ),
        {"id": client.id, "mb": limit_mb, "plan": plan}
        | ({"was": client.upload_limit_mb} if read else {}),
    )


async def _side_by_side(work: Sequence[Awaitable[None]]) -> None:
    """A slow project mustn't use up the time another client's Publish waits. A client has one row,
    so its own raises stay in order. All of them end before an error of one is raised."""
    room = asyncio.Semaphore(AT_ONCE)

    async def one(todo: Awaitable[None]) -> None:
        async with room:
            await todo

    for done in await asyncio.gather(*map(one, work), return_exceptions=True):
        if isinstance(done, BaseException):
            raise done


async def answer_requests(registry: PlatformRegistry, mgmt: httpx.AsyncClient | None) -> int:
    """Answers every size a Publish waits for; how many there were."""
    engine = registry.engine()
    async with engine.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(
                        "select c.*, s.wanted_mb, s.wanted_at from platform.client_storage s"
                        " join platform.clients c on c.id = s.client_id"
                        " where s.wanted_mb is not null"
                        " and s.wanted_at > now() - cast(:stale as interval) order by s.wanted_at"
                    ),
                    {"stale": STALE},
                )
            )
            .mappings()
            .all()
        )
    await _side_by_side([_answer(engine, mgmt, row) for row in rows])
    return len(rows)


async def _answer(engine: AsyncEngine, mgmt: httpx.AsyncClient | None, row: RowMapping) -> None:
    client, found, problem = from_row(row), None, None
    try:
        if mgmt is None:
            raise RuntimeError("SUPABASE_ACCESS_TOKEN isn't set")
        key = secrets.unseal(client.secrets or b"")["service_role_key"]
        async with httpx.AsyncClient(timeout=20) as http:
            found = await raise_to(mgmt, http, str(client.supabase_ref), key, row["wanted_mb"])
    except Exception as exc:  # said to whoever publishes, who may try again
        problem = type(exc).__name__
        log.error("storage limit not checked (%s)", problem, extra={"client": client.slug})
    async with engine.begin() as conn:
        if found is not None:
            await _keep(conn, client, found.limit_mb, found.plan)
        await conn.execute(  # only this asking: another Publish may have asked meanwhile
            text(
                "update platform.client_storage set wanted_mb = null, wanted_at = null,"
                " refused_mb = :refused, problem = :problem"
                " where client_id = :id and wanted_at = :at"
            ),
            {
                "id": client.id,
                "at": row["wanted_at"],
                "refused": row["wanted_mb"] if found and found.refused else None,
                "problem": problem,
            },
        )


async def used(client: Client) -> tuple[int, int]:
    """The bytes of the client's files, and of those of the last 30 days."""
    ctx = open_context(client, poolclass=NullPool)
    try:
        async with ctx.db.connect() as conn:
            await conn.execute(text(f"set local statement_timeout = '{VAULT_TIMEOUT}s'"))
            row = (
                await conn.execute(
                    text(
                        "select coalesce(sum(size_bytes), 0),"
                        " coalesce(sum(size_bytes) filter"
                        " (where confirmed_at > now() - interval '30 days'), 0)"
                        " from app.files where status = 'confirmed'"
                    )
                )
            ).one()
            return int(row[0]), int(row[1])
    finally:
        await ctx.aclose()


async def measure_due(registry: PlatformRegistry, mgmt: httpx.AsyncClient | None) -> int:
    """Measures the clients without a reading in DUE; how many it kept. One that fails is logged
    and doesn't stop the others."""
    engine = registry.engine()
    async with engine.connect() as conn:
        clients = await ready_clients(conn)
        lately = set(
            (
                await conn.execute(
                    text(
                        "select client_id from platform.client_storage"
                        " where measured_at > now() - cast(:due as interval)"
                    ),
                    {"due": DUE},
                )
            ).scalars()
        )
    due = [c for c in clients if c.id not in lately]
    plan = await plan_of(mgmt) if mgmt is not None and due else None
    kept = 0
    for client in due:
        try:
            total, lately_added = await used(client)
            limit = None
            if mgmt is not None and client.supabase_ref:
                limit = await _limit_or_none(mgmt, client)
            async with engine.begin() as conn:
                if limit is not None:
                    await _keep(conn, client, limit, plan, read=True)
                await conn.execute(
                    text(
                        "insert into platform.client_storage (client_id, used_bytes,"
                        " growth_bytes_30d, measured_at) values (:id, :used, :growth, now())"
                        " on conflict (client_id) do update set used_bytes = excluded.used_bytes,"
                        " growth_bytes_30d = excluded.growth_bytes_30d,"
                        " measured_at = excluded.measured_at"
                    ),
                    {"id": client.id, "used": total, "growth": lately_added},
                )
            kept += 1
        except Exception as exc:
            log.error(
                "storage not measured (%s)", type(exc).__name__, extra={"client": client.slug}
            )
    return kept


async def _limit_or_none(mgmt: httpx.AsyncClient, client: Client) -> int | None:
    """What the project and its bucket both take."""
    try:
        ref, key = str(client.supabase_ref), secrets.unseal(client.secrets or b"")
        async with httpx.AsyncClient(timeout=20) as http:
            own = await _bucket_limit(http, ref, key["service_role_key"])
        return min(await limit_of(mgmt, ref), own)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        log.warning("upload limit unknown (%s)", type(exc).__name__, extra={"client": client.slug})
        return None


async def _run(
    work: Callable[[PlatformRegistry, httpx.AsyncClient | None], Awaitable[int]],
) -> int:
    registry, mgmt = PlatformRegistry(), management()
    try:
        return await work(registry, mgmt)
    finally:
        if mgmt is not None:
            await mgmt.aclose()
        await registry.aclose()


def answer_once() -> int:
    """One look for the sizes a Publish waits for."""
    return asyncio.run(_run(answer_requests))


def measure_once() -> int:
    """The daily readings that are due."""
    return asyncio.run(_run(measure_due))
