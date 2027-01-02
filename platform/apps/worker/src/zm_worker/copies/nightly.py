"""The nightly copy (issue 701): each client's files, its whole database, and the platform's own.

**Files.** What is in S3 is listed first and then `app.files` is read, so nothing is copied twice
and a file uploaded meanwhile is only copied tomorrow. Every `confirmed` row counts, a comment's
file too. A copy is kept only if what Storage gave has the row's sha256. A file whose row is gone
is deleted in S3 plainly: the bucket keeps it as an older version for 30 days.

**The brake.** When more than 5% of a client's copies, and more than 20, lost their row since last
night, nothing is deleted and every owner is told: one mistake never empties the copy too.

**The database.** One dump of `app` and `operaton`, taken of one moment (an exported snapshot), so
our data and the engine's fit together; closed with the public key before it leaves (`box`). Beside
it how many rows some tables had, for the monthly check, and the codes of the cases deleted for
good, which have to be deleted again in a database that comes back.

A client paused or going to be deleted is copied too. One that fails keeps its last copy, says why
(`platform.client_copies.error`) and is tried again each hour; the others go on."""

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import psycopg
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import registry, secrets
from zm_api.client_deletion import tell
from zm_api.context import ClientContext, PlatformRegistry, open_context
from zm_worker.copies import box
from zm_worker.copies.s3 import Bucket, CopyFailed
from zm_worker.dsn import libpq
from zm_worker.provision.supabase import _dsn

log = logging.getLogger("zm_worker.copies")

ENV = (
    "BACKUP_BUCKET",
    "BACKUP_REGION",
    "BACKUP_ACCESS_KEY_ID",
    "BACKUP_SECRET_ACCESS_KEY",
    "BACKUP_PUBLIC_KEY",
)
NIGHT = range(18, 24)
"""Hours (UTC) it runs in: half past eleven at night to half past five in India."""
DUE, LATE = "20 hours", "48 hours"
BRAKE_SHARE, BRAKE_LEAST = 0.05, 20
COUNTED = (
    "app.cases",
    "app.case_values",
    "app.files",
    "app.submissions",
    "app.users",
    "operaton.act_ru_task",
    "operaton.act_ru_execution",
    "operaton.act_hi_procinst",
)
AT_ONCE = 4  # files of one client


def missing() -> list[str]:
    return [v for v in ENV if not os.environ.get(v)]


def bucket(http: httpx.AsyncClient) -> Bucket:
    name, region, access, secret = (os.environ[v] for v in ENV[:4])
    return Bucket(name, region, access, secret, http)


def files_at(client_id: UUID) -> str:
    """By id: a slug can be given to another client one day."""
    return f"files/{client_id}/"


def deleted_at(client_id: UUID | str) -> str:
    return f"deleted-cases/{client_id}"


def dumps_at(whose: UUID | str) -> str:
    """Every dump is under `databases/`, so one rule of the bucket lets them go after 30 days."""
    return f"databases/{whose}"


class Braked(Exception):
    def __init__(self, gone: int, held: int) -> None:
        super().__init__(
            f"{gone} of {held} copied files have no record any more, so none was deleted from the"
            " copy. Look at what happened first"
        )


def braked(gone: int, held: int) -> bool:
    return gone > BRAKE_LEAST and gone > held * BRAKE_SHARE


async def copy_files(ctx: ClientContext, to: Bucket) -> tuple[int, int]:
    """(copied, deleted). `Braked` once the rest is done."""
    if ctx.storage is None:
        raise CopyFailed("The client has no file storage set up")
    storage, at = ctx.storage, files_at(ctx.client.id)
    held = {key.removeprefix(at) async for key, _ in to.keys(at)}
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(text("select key, sha256, status from app.files order by key"))
        ).all()
    gate, problems = asyncio.Semaphore(AT_ONCE), []

    async def one(key: str, sha256: str) -> int:
        async with gate:
            try:
                async with storage.read(key) as stored:
                    if stored is None:
                        raise CopyFailed("a file is missing from Storage")
                    data = b"".join([chunk async for chunk in stored.chunks])
                if hashlib.sha256(data).hexdigest() != sha256:
                    raise CopyFailed("a file isn't the one that was uploaded")
                await to.put(at + key, data)
                return 1
            except Exception as e:  # the others are copied all the same
                problems.append(str(e) if isinstance(e, CopyFailed) else type(e).__name__)
                return 0

    wanted = [(r.key, r.sha256) for r in rows if r.status == "confirmed" and r.key not in held]
    copied = sum(await asyncio.gather(*(one(*w) for w in wanted)))
    gone = held - {r.key for r in rows}
    if braked(len(gone), len(held)):
        raise Braked(len(gone), len(held))
    for key in sorted(gone):
        await to.delete(at + key)
    if problems:
        raise CopyFailed(f"{len(problems)} files weren't copied: {problems[0]}")
    return copied, len(gone)


def vault_dsn(sealed: dict[str, Any]) -> str:
    """The client's database as its owner, who may read both schemas."""
    try:
        ref, word, host = sealed["supabase_ref"], sealed["db_password"], sealed["pooler_host"]
    except KeyError:
        raise CopyFailed("The registry has no owner's password for its database") from None
    return libpq(_dsn("postgres", ref, word, host))


def pg_env(dsn: str) -> dict[str, str]:
    """The connection for pg_dump, which sees it in its environment: a command line is for all to
    read."""
    url = make_url(dsn)
    found = {
        "PGHOST": url.host, "PGPORT": str(url.port or 5432), "PGUSER": url.username,
        "PGPASSWORD": str(url.password or ""), "PGDATABASE": url.database,
        "PGSSLMODE": url.query.get("sslmode"), "PGSSLROOTCERT": url.query.get("sslrootcert"),
    }  # fmt: skip
    return {k: str(v) for k, v in found.items() if v}


async def _dump(dsn: str, schemas: Iterable[str], snapshot: str) -> AsyncIterator[bytes]:
    args = ["--format=custom", "--compress=6", f"--snapshot={snapshot}"]
    args += [f"--schema={s}" for s in schemas]
    process = await asyncio.create_subprocess_exec(
        "pg_dump", *args, env={"PATH": os.environ.get("PATH", ""), **pg_env(dsn)},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    assert process.stdout is not None
    try:
        while chunk := await process.stdout.read(256 * 1024):
            yield chunk
        if code := await process.wait():
            # its words may name a host or hold a value; the code and the log of the database do
            raise CopyFailed(f"pg_dump stopped with {code}")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def copy_database(
    dsn: str, schemas: Iterable[str], counted: Iterable[str], to: Bucket, at: str, public: str
) -> dict[str, Any]:
    """The dump, then what it holds: a dump without its list of counts didn't end well."""
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        await conn.set_isolation_level(psycopg.IsolationLevel.REPEATABLE_READ)
        await conn.set_read_only(True)
        found = await (await conn.execute("select pg_export_snapshot()")).fetchone()
        assert found is not None
        counts = {}
        for table in counted:  # constants
            n = await (await conn.execute(f"select count(*) from {table}")).fetchone()  # type: ignore[arg-type]
            counts[table] = n[0] if n else 0
        # the snapshot is there while this transaction is
        size = await to.upload(f"{at}/{day}.dump", box.close(_dump(dsn, schemas, found[0]), public))
    told = {"at": datetime.now(UTC).isoformat(), "bytes": size, "rows": counts}
    await to.put(f"{at}/{day}.json", json.dumps(told).encode())
    return told


async def _deleted_cases(ctx: ClientContext, to: Bucket, public: str) -> None:
    async with ctx.db.connect() as conn:
        codes = await conn.execute(
            text("select code, at from app.case_deletions where state = 'done' order by at")
        )
        listed = json.dumps([{"code": r.code, "at": r.at.isoformat()} for r in codes]).encode()

    async def whole() -> AsyncIterator[bytes]:
        yield listed

    closed = b"".join([c async for c in box.close(whole(), public)])
    # one a day: after a restore the database knows less, and the lists from before still have it
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    await to.put(f"{deleted_at(ctx.client.id)}/{day}", closed)


async def _write(platform: AsyncEngine, sql: str, **params: Any) -> None:
    async with platform.begin() as conn:
        await conn.execute(text(sql), params)


_DONE = (
    "insert into platform.client_copies as k (client_id, {at}) values (:c, now())"
    " on conflict (client_id) do update set {at} = now()"
)


async def copy_client(
    platform: AsyncEngine, row: registry.Client, to: Bucket, public: str, due: Any
) -> None:
    errors: list[str] = []
    ctx = open_context(row)
    try:
        if due.files:
            try:
                copied, deleted = await copy_files(ctx, to)
                log.info(
                    "files copied: %d, deleted: %d", copied, deleted, extra={"client": row.slug}
                )
                await _write(platform, _DONE.format(at="files_at"), c=row.id)
            except Braked as e:
                errors.append(str(e))
                async with platform.begin() as conn:  # said once, until a night goes well
                    first = await conn.execute(
                        text(
                            "insert into platform.client_copies as k (client_id, braked_at)"
                            " values (:c, now()) on conflict (client_id) do update"
                            " set braked_at = now() where k.braked_at is null returning 1"
                        ),
                        {"c": row.id},
                    )
                    if first.first() is not None:
                        await tell(conn, "copy_braked", client=row.name, why=str(e))
            except Exception as e:
                errors.append(_why("Files", e))
        if due.dump:
            try:
                sealed = secrets.unseal(row.secrets or b"")
                await copy_database(
                    vault_dsn(sealed), ("app", "operaton"), COUNTED, to,
                    dumps_at(row.id), public,
                )  # fmt: skip
                await _deleted_cases(ctx, to, public)
                await _write(platform, _DONE.format(at="dump_at"), c=row.id)
            except Exception as e:
                errors.append(_why("Database", e))
    finally:
        await ctx.aclose()
    await _write(
        platform,
        "insert into platform.client_copies as k (client_id, error) values (:c, :e)"
        " on conflict (client_id) do update set error = :e,"
        " braked_at = case when cast(:e as text) is null then null else k.braked_at end",
        c=row.id, e="; ".join(errors)[:1000] or None,
    )  # fmt: skip


def _why(what: str, e: Exception) -> str:
    """In our words: an error of a database names its host and role."""
    log.warning("copy failed: %s (%s)", what, type(e).__name__)
    return f"{what}: {e if isinstance(e, CopyFailed) else type(e).__name__}"


async def _copy_platform(platform: AsyncEngine, to: Bucket, public: str) -> None:
    async with platform.connect() as conn:
        recent = await conn.execute(
            text(f"select 1 from platform.own_copy where dump_at > now() - interval '{DUE}'")
        )
        if recent.first() is not None:
            return
    error = None
    try:
        dsn = libpq(os.environ["PLATFORM_DATABASE_URL"])
        await copy_database(
            dsn, ("platform", "wh"), ("platform.clients", "platform.owners"),
            to, dumps_at("platform"),
            public,
        )  # fmt: skip
    except Exception as e:
        error = _why("Database", e)
    await _write(
        platform,
        "update platform.own_copy set error = :e,"
        " dump_at = case when cast(:e as text) is null then now() else dump_at end",
        e=error,
    )


# Clients that are gone for good; their dumps leave by the bucket's rule
_GONE = """
select distinct l.client_id from platform.client_log l
where l.what = 'deleted' and l.at > now() - interval '60 days'
  and not exists (select 1 from platform.clients c where c.id = l.client_id)
"""


async def retire(platform: AsyncEngine, to: Bucket) -> int:
    """Nobody visits the folder of a client that was deleted any more: its files go from the copy
    here, tried again each night. As with a case's, the bucket keeps them 30 days as older
    versions, so there is that long to undo a mistake."""
    async with platform.connect() as conn:
        gone = list((await conn.execute(text(_GONE))).scalars())
    deleted = 0
    for client_id in gone:
        try:
            for folder in (files_at(client_id), deleted_at(client_id)):
                for key in [key async for key, _ in to.keys(folder)]:
                    await to.delete(key)
                    deleted += 1
        except CopyFailed as e:
            log.warning("the copy of a deleted client isn't gone yet: %s", e)
    return deleted


# Our own, with no good copy for two days: said once a day
_OWN_LATE = f"""
update platform.own_copy set told_at = now()
where error is not null and (told_at is null or told_at < now() - interval '1 day')
  and coalesce(dump_at, '-infinity') < now() - interval '{LATE}'
returning error
"""

_LATE = f"""
update platform.client_copies k set told_at = now() from platform.clients c
where c.id = k.client_id and c.stage = 'live' and c.status in ('ready', 'revoked')
  and (k.told_at is null or k.told_at < now() - interval '1 day')
  and least(coalesce(k.files_at, c.created_at), coalesce(k.dump_at, c.created_at))
    < now() - interval '{LATE}'
returning c.name
"""


async def run(now: datetime | None = None, only: str | None = None) -> None:
    """One pass: every client whose last copy is over 20 hours old, at night, or whatever the hour
    once it is over 30. `only`: this client, now."""
    hour = (now or datetime.now(UTC)).hour
    platform = PlatformRegistry()
    engine = platform.engine()
    public = os.environ["BACKUP_PUBLIC_KEY"]
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "select c.*, coalesce(k.files_at < now() - i.due, true) as files,"
                    " coalesce(k.dump_at < now() - i.due, true) as dump"
                    " from platform.clients c left join platform.client_copies k"
                    " on k.client_id = c.id cross join lateral"
                    # one that failed is tried each hour, whatever the hour, until it works
                    f" (select case when :night or k.error is not null then interval '{DUE}'"
                    " else interval '30 hours' end"
                    " as due) i where c.status in ('ready', 'revoked') and c.stage <> 'releasing'"
                    # a live client's copy holds nothing of its own (issue 748)
                    " and not exists (select 1 from platform.client_trials t"
                    "  where t.copy_id = c.id)"
                    " and c.secrets is not null and c.operaton_url is not null"
                    " and (cast(:only as text) is null or c.slug = :only) order by c.slug"
                ),
                {"night": hour in NIGHT or only is not None, "only": only},
            )
            due = list(rows.mappings())
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=300)) as http:
            to = bucket(http)
            for row in due:
                want = _Due(row["files"] or only is not None, row["dump"] or only is not None)
                if not want.files and not want.dump:
                    continue
                client = registry.from_row(row)
                try:
                    await copy_client(engine, client, to, public, want)
                except Exception:
                    log.exception("copy failed", extra={"client": client.slug})
            if only is None:
                await _copy_platform(engine, to, public)
                if hour in NIGHT:
                    await retire(engine, to)
        async with engine.begin() as conn:
            for name in (await conn.execute(text(_LATE))).scalars():
                await tell(conn, "copy_late", client=name)
            for why in (await conn.execute(text(_OWN_LATE))).scalars():
                await tell(conn, "own_copy_late", client="Our own database", why=why)
    finally:
        await platform.aclose()


class _Due:
    def __init__(self, files: bool, dump: bool) -> None:
        self.files, self.dump = files, dump


def run_once() -> None:
    asyncio.run(run())
