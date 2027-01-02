"""Storage cleanup (#178): once a day, remove the file objects (#51) nothing will ever reference.

For each ready client with Storage (qsr-local has none, D11), in its vault and its bucket:
1. every upload no submission or start has committed (`version is null`) created more than
   GRACE ago, with its object: `pending` ones (never confirmed), `rejected` ones (in case their
   delete failed or a PUT came after it) and `confirmed` ones no case claimed or no submission
   took (`unclaimed`: a start upload whose case never started, a task upload replaced or never
   submitted). Pending and rejected rows aren't kept for audit: nothing reads them once their
   upload URL has expired. An upload a live (`pending`/`completed`) submission holds stays:
   its commit, maybe the reconciler's, versions it. So does one a comment attaches (#250,
   `app.comments.file_ids`): comment files never get a version. And so does one in a colleague's
   answer (`app.task_delegations.values`) while the step is open, for its owner to submit; once
   the step has gone without it (the case withdrawn, its stage closed) nobody can. And so does
   one in an open step's saved answers (`app.step_drafts.files`, issue 478) until the step ends:
   first the drafts whose step the engine has no more are ended (`step_drafts.end_closed`); while
   the engine doesn't answer they all stay.
2. objects under `cases/` and `start/` older than GRACE that match no `app.files.key`
   (`orphans`): a deleted case's (its rows go with it, `on delete cascade`), an object whose
   delete above failed, anything written outside the API. Skipped while another ready client
   uses the same bucket (local clients share the Supabase CLI's): its objects have no row here.
A client whose database was restored to an earlier moment is left alone until a person allows it
(`zm_worker.copies.marks`, issue 701): every file uploaded since would be an orphan.
A row with a version is committed and never touched (S3-D1). Rows go first, in the one statement
that skips versioned ones, so a start claiming an upload at that moment either keeps it or
fails, and never versions a deleted object. That statement runs under `tasks.FILES_LOCK`, so a
submit recording its submission, or a colleague's answer, either finishes first (and the
statement sees it) or finds its upload gone (409). An object whose delete then fails is an orphan
the next pass removes. Safe to run again. Logs counts per client and op, never keys or URLs.
"""

import argparse
import asyncio
import logging
import os
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from zm_api import step_drafts
from zm_api.context import ClientContext, PlatformRegistry, open_context
from zm_api.registry import ready_clients
from zm_api.storage import Storage
from zm_api.tasks import FILES_LOCK, file_in
from zm_worker.copies import marks

log = logging.getLogger("zm_worker.storage_cleanup")

GRACE = timedelta(days=1)
"""Covers uploads still in flight: a signed upload URL works at most 2 h (hosted Storage)."""
PREFIXES = ("cases/", "start/")
OPS = {"pending": "pending", "rejected": "rejected", "confirmed": "unclaimed"}
"""A deleted row's status → the op it counts under."""


async def clean(ctx: ClientContext, now: datetime, sweep: bool = True) -> Counter[str]:
    """One client's pass: how many rows of each kind, their `objects` and `orphans` it deleted;
    without `sweep`, no orphans."""
    assert ctx.storage is not None
    cutoff = now - GRACE
    try:
        await step_drafts.end_closed(ctx)
    except Exception:  # the engine is down: every draft keeps its files until the next pass
        log.exception("couldn't look for ended steps", extra={"client": ctx.client.slug})
    async with ctx.db.begin() as conn:
        # waits for submits recording their submission; the delete below then sees them
        await conn.execute(text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": FILES_LOCK})
        dropped = (
            await conn.execute(
                text(
                    "delete from app.files f where f.version is null and f.created_at < :cutoff"
                    " and not exists (select 1 from app.submissions s"
                    " where s.status in ('pending', 'completed')"
                    f" and {file_in('s.values', 'f')})"
                    " and not exists (select 1 from app.comments c where f.id = any(c.file_ids))"
                    " and not exists (select 1 from app.task_delegations d"
                    " join operaton.act_ru_task t on t.id_ = d.operaton_task_id"
                    f" where d.case_id = f.case_id and {file_in('d.values', 'f')})"
                    " and not exists (select 1 from app.step_drafts d"
                    " where d.ended_at is null and f.key = any(d.files))"
                    " returning f.key, f.status"
                ),
                {"cutoff": cutoff},
            )
        ).all()
    done = Counter(dict.fromkeys([*OPS.values(), "objects", "orphans"], 0))  # every op logs
    done.update(OPS[r.status] for r in dropped)
    done["objects"] = await ctx.storage.delete_many([r.key for r in dropped])
    if not sweep:
        return done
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


def _places(storage: Storage) -> list[tuple[str, str]]:
    """The bucket by URL and by service key: the same Storage can have two URLs (the CLI's from
    the host and from a container), but a service key belongs to one project."""
    http = storage.http
    return [(str(http.base_url), storage.bucket), (http.headers["apikey"], storage.bucket)]


async def _went_back(ctx: ClientContext, registry: PlatformRegistry) -> bool:
    """A client whose mark can't be read is left alone too: nothing is deleted on a guess."""
    try:
        return await marks.watch(ctx, registry.engine())
    except Exception:
        log.exception("couldn't see whether it was restored", extra={"client": ctx.client.slug})
        return True


async def clean_all(only: str | None = None, now: datetime | None = None) -> dict[str, Counter]:
    """Client slug → what its pass deleted: every ready client, or only the one with slug
    `only`. A client without Storage is skipped (nothing deleted); one that fails (vault or
    Storage down) is logged as `error` and doesn't stop the others. Every ready client is
    opened, even with `only`, to find a bucket two of them share. Opening makes no calls: one
    whose vault or Storage is down still counts; one that can't be opened has no Storage
    credentials (no secrets or Operaton URL yet), so nothing of ours wrote files for it."""
    registry = PlatformRegistry()
    out: dict[str, Counter] = {}
    opened: dict[str, ClientContext] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
        for row in rows:
            try:
                opened[row.slug] = open_context(row)
            except Exception:
                if only in (None, row.slug):
                    log.exception("storage cleanup failed", extra={"client": row.slug})
                    out[row.slug] = Counter(error=1)
        waits = await marks.held(registry.engine())
        users = Counter(p for c in opened.values() if c.storage for p in _places(c.storage))
        for slug, ctx in opened.items():
            if only not in (None, slug):
                continue
            if ctx.storage is None:
                log.info("storage cleanup skipped: no Storage", extra={"client": slug})
                out[slug] = Counter()
                continue
            # asked once more, now: it may have been restored since the last pass noticed anything
            if slug in waits or await _went_back(ctx, registry):
                log.warning(
                    "storage cleanup held: restored, or nobody can say", extra={"client": slug}
                )
                out[slug] = Counter(held=1)
                continue
            sweep = all(users[p] == 1 for p in _places(ctx.storage))
            if not sweep:
                log.info(
                    "storage cleanup: orphan sweep skipped, another client may use this bucket",
                    extra={"client": slug},
                )
            try:
                done = await clean(ctx, now or datetime.now(UTC), sweep)
            except Exception:
                log.exception("storage cleanup failed", extra={"client": slug})
                out[slug] = Counter(error=1)
                continue
            out[slug] = done
            for op, n in done.items():
                log.info(
                    "storage cleanup %s: %d deleted",
                    op,
                    n,
                    extra={"client": slug, "op": op, "deleted": n},
                )
    finally:
        for ctx in opened.values():
            await ctx.aclose()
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
