"""Storage cleanup (#178): once a day, remove the file objects (#51) nothing will ever reference.

For each ready client with Storage (qsr-local has none, D11), in its vault and its bucket:
1. every upload no submission or start has committed (`version is null`) created more than
   GRACE ago, with its object: `pending` ones (never confirmed), `rejected` ones (in case their
   delete failed or a PUT came after it) and `confirmed` ones no case claimed or no submission
   took (`unclaimed`: a start upload whose case never started, a task upload replaced or never
   submitted). Pending and rejected rows aren't kept for audit: nothing reads them once their
   upload URL has expired. An upload a live (`pending`/`completed`) submission holds stays:
   its commit, maybe the reconciler's, versions it.
2. objects under `cases/` and `start/` older than GRACE that match no `app.files.key`
   (`orphans`): a deleted case's (its rows go with it, `on delete cascade`), an object whose
   delete above failed, anything written outside the API.
A row with a version is committed and never touched (S3-D1). Rows go first, in the one statement
that skips versioned ones, so a start claiming an upload at that moment either keeps it or
fails, and never versions a deleted object; an object whose delete then fails is an orphan the
next pass removes. Safe to run again. Logs counts per client and op, never keys or URLs.
"""

import argparse
import asyncio
import logging
import os
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from zm_api.context import ClientContext, PlatformRegistry, open_context
from zm_api.registry import Client, ready_clients

log = logging.getLogger("zm_worker.storage_cleanup")

GRACE = timedelta(days=1)
"""Covers uploads still in flight: a signed upload URL works at most 2 h (hosted Storage)."""
PREFIXES = ("cases/", "start/")
OPS = {"pending": "pending", "rejected": "rejected", "confirmed": "unclaimed"}
"""A deleted row's status → the op it counts under."""


async def clean(ctx: ClientContext, now: datetime) -> Counter[str]:
    """One client's pass: how many rows of each kind, their `objects` and `orphans` it deleted."""
    assert ctx.storage is not None
    cutoff = now - GRACE
    async with ctx.db.begin() as conn:
        dropped = (
            await conn.execute(
                text(
                    "delete from app.files f where f.version is null and f.created_at < :cutoff"
                    " and not exists (select 1 from app.submissions s"
                    " where s.status in ('pending', 'completed')"
                    " and s.values -> f.field ->> 'key' = f.key)"
                    " returning f.key, f.status"
                ),
                {"cutoff": cutoff},
            )
        ).all()
    done = Counter(dict.fromkeys([*OPS.values(), "objects", "orphans"], 0))  # every op logs
    done.update(OPS[r.status] for r in dropped)
    done["objects"] = await ctx.storage.delete_many([r.key for r in dropped])
    async with ctx.db.connect() as conn:
        known = set((await conn.execute(text("select key from app.files"))).scalars())
    stray = [
        key
        for prefix in PREFIXES
        for key, created in await ctx.storage.list_objects(prefix)
        if created < cutoff and key not in known
    ]
    done["orphans"] = await ctx.storage.delete_many(stray)
    return done


async def _client(row: Client, now: datetime) -> Counter[str] | None:
    ctx = open_context(row)
    try:
        return None if ctx.storage is None else await clean(ctx, now)
    finally:
        await ctx.aclose()


async def clean_all(only: str | None = None, now: datetime | None = None) -> dict[str, Counter]:
    """Client slug → what its pass deleted: every ready client, or only the one with slug
    `only`. A client without Storage is skipped (nothing deleted); one that fails (vault or
    Storage down) is logged as `error` and doesn't stop the others."""
    registry = PlatformRegistry()
    out: dict[str, Counter] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = [r for r in await ready_clients(conn) if only is None or r.slug == only]
        for row in rows:
            try:
                done = await _client(row, now or datetime.now(UTC))
            except Exception:
                log.exception("storage cleanup failed", extra={"client": row.slug})
                out[row.slug] = Counter(error=1)
                continue
            if done is None:
                log.info("storage cleanup skipped: no Storage", extra={"client": row.slug})
                out[row.slug] = Counter()
                continue
            out[row.slug] = done
            for op, n in done.items():
                log.info(
                    "storage cleanup %s: %d deleted",
                    op,
                    n,
                    extra={"client": row.slug, "op": op, "deleted": n},
                )
    finally:
        await registry.aclose()
    return out


def run_once(only: str | None = None) -> dict[str, Counter]:
    return asyncio.run(clean_all(only))


def main(argv: list[str]) -> None:
    """`zm-worker cleanup-storage [--client SLUG]`: one pass now, over every ready client or one;
    exits 1 when a client's pass failed."""
    parser = argparse.ArgumentParser(prog="zm-worker cleanup-storage")
    parser.add_argument("--client", help="only the client with this slug")
    args = parser.parse_args(argv)
    missing = [v for v in ("PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY") if not os.getenv(v)]
    if missing:
        parser.error(f"set {', '.join(missing)}")
    out = run_once(args.client)
    if args.client and not out:
        sys.exit(f"no ready client {args.client!r}")
    if any(done["error"] for done in out.values()):
        sys.exit(1)
