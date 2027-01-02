"""How big an upload the client's storage takes (issue 752).

A slot's `max_mb` is only a promise until the client's Supabase project takes a file that big. The
API holds no Supabase access token, so Publish leaves the size it needs on the client's
`platform.client_storage` row and waits a moment while the worker (`zm_worker.storage_limits`) reads
the project's limit and raises it when it is lower. It is never lowered.

- the plan doesn't allow it: 422 naming the upload, the limit and the plan; nothing is changed;
- no answer in time, or Supabase is down: 503, and Publish can be pressed again;
- a client with no Supabase project (a local one) is asked nothing.

What the worker read stays on the client's registry row, so a size the plan can't take is said while
the draft is being built (`gap`)."""

import asyncio
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api.errors import FieldError, ServiceUnavailable, UnprocessableContent
from zm_api.registry import Client
from zm_schema import Gap, uploads

PLAN_FILE_MB = {"free": 50}
"""The biggest file a plan ever takes, where that is under the 100 MB a slot may ask for."""
PLAN_SPACE_GB = {"free": 1, "pro": 100, "team": 100}
"""Storage included in a plan, for all projects of our Supabase organisation together
(https://supabase.com/docs/guides/platform/manage-your-usage/storage-size, read 2026-12-31)."""
WAIT = 25.0
"""Seconds Publish waits for the worker, which looks every few seconds."""
POLL = 1.0
AGAIN = "publish again in a minute"


def biggest(doc: Mapping[str, Any]) -> uploads.Slot | None:
    """The upload of the draft that may be largest."""
    slots = [s for on_form in uploads.by_form(doc).values() for s in on_form]
    return max(slots, key=lambda s: s.max_mb, default=None)


def _refusal(slot: uploads.Slot, limit_mb: int | None, plan: str | None) -> str:
    takes = f"at most {limit_mb} MB" if limit_mb else "less"
    on = f"its Supabase plan ({plan})" if plan else "its Supabase plan"
    return (
        f"'{slot.label}' may be up to {slot.max_mb} MB, but the client's storage takes {takes} a"
        f" file and {on} doesn't allow more: make the upload smaller, or change the plan"
    )


def gap(client: Client, doc: Mapping[str, Any]) -> list[Gap]:
    """`storage_limit`: an upload bigger than the client's plan takes, as last read."""
    slot, most = biggest(doc), PLAN_FILE_MB.get(client.storage_plan or "")
    if slot is None or most is None or slot.max_mb <= most:
        return []
    said = _refusal(slot, most, client.storage_plan)
    return [Gap("storage_limit", "error", f"fields.{slot.key}", said, "update_document_slot")]


async def ensure(
    platform: AsyncEngine,
    client: Client,
    doc: Mapping[str, Any],
    wait: float | None = None,
) -> None:
    """Returns once the client's storage takes the draft's biggest upload; else 422 or 503."""
    slot = biggest(doc)
    if client.supabase_ref is None or slot is None:
        return
    if (client.upload_limit_mb or 0) >= slot.max_mb:
        return
    await _ask(platform, client.id, slot.max_mb)
    until = time.monotonic() + (WAIT if wait is None else wait)
    while True:
        row = await _answer(platform, client.id)
        if row is None or row["wanted_at"] is None:
            break
        if time.monotonic() >= until:
            raise ServiceUnavailable(
                f"How big a file the client's storage takes couldn't be checked yet: {AGAIN}"
            )
        await asyncio.sleep(POLL)
    if row is None:
        raise ServiceUnavailable(f"The client's storage couldn't be checked: {AGAIN}")
    if (row["upload_limit_mb"] or 0) >= slot.max_mb:
        return
    if row["refused_mb"] is not None:
        message = _refusal(slot, row["upload_limit_mb"], row["storage_plan"])
        path = f"fields.{slot.key}.document.max_mb"
        raise UnprocessableContent(message, errors=[FieldError(path=path, message=message)])
    raise ServiceUnavailable(f"The client's storage couldn't be checked: {AGAIN}")


async def settled(platform: AsyncEngine, client: Client, doc: Mapping[str, Any]) -> Client:
    """`client` with its storage as the registry has it now, for a Publish that holds its lock. 503
    when the draft it is about to take has a bigger upload than was asked about: it was edited
    meanwhile."""
    async with platform.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "select upload_limit_mb, storage_plan from platform.clients where id = :id"
                    ),
                    {"id": client.id},
                )
            )
            .mappings()
            .one()
        )
    client, slot = replace(client, **row), biggest(doc)
    if slot and (client.upload_limit_mb or 0) < slot.max_mb:
        raise ServiceUnavailable("An upload was made bigger while this was published: try again")
    return client


async def _ask(platform: AsyncEngine, client_id: UUID, mb: int) -> None:
    async with platform.begin() as conn:
        await conn.execute(
            text(
                "insert into platform.client_storage (client_id, wanted_mb, wanted_at)"
                " values (:id, :mb, clock_timestamp()) on conflict (client_id) do update set"
                " wanted_mb = excluded.wanted_mb, wanted_at = excluded.wanted_at,"
                " refused_mb = null, problem = null"
            ),
            {"id": client_id, "mb": mb},
        )


async def _answer(platform: AsyncEngine, client_id: UUID) -> Mapping[str, Any] | None:
    async with platform.connect() as conn:
        return (
            (
                await conn.execute(
                    text(
                        "select s.wanted_at, s.refused_mb, s.problem, c.upload_limit_mb,"
                        " c.storage_plan from platform.client_storage s"
                        " join platform.clients c on c.id = s.client_id where s.client_id = :id"
                    ),
                    {"id": client_id},
                )
            )
            .mappings()
            .one_or_none()
        )
