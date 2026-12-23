"""The warehouse relay (S2-27, #50): every ready client's facts into `wh` on the platform project.

For each client and fact function (`app.wh_v1_cases`, `app.wh_v1_tasks`, migration 0016) it reads
the rows changed since the client's watermark, read-only as zm_api, upserts them into `wh.cases`
or `wh.tasks`, and moves the watermark, in one platform transaction: a pass that fails part-way
copies nothing for that function and the next pass reads the same rows again. The worker runs it
in its own thread (`zm_worker.__main__`), hourly, and once a day as a full pass. A row is written
only when a value differs, so what a pass reports as copied is what changed; the full pass also
removes the rows of cases that are gone from the vault. One client failing
is logged and doesn't stop the others. Needs PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY.
"""

import asyncio
import json
import logging
from collections import Counter
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.registry import ready_clients

log = logging.getLogger("zm_worker.relay")

OVERLAP = timedelta(minutes=10)
"""Rows changed this long before the watermark are read again: a transaction that commits late
can't be skipped. The upsert writes nothing for rows that didn't change."""
VAULT_TIMEOUT = 120
"""Seconds one fact read may take in a client's vault, so a slow one can't hold the pass."""

# fact function → (wh table, key column, its columns and their SQL types); the column allowlist
FACTS: dict[str, tuple[str, str, dict[str, str]]] = {
    "wh_v1_cases": (
        "wh.cases",
        "case_id",
        {
            "case_id": "uuid",
            "flow_key": "text",
            "release_version": "int",
            "started_at": "timestamptz",
            "ended_at": "timestamptz",
            "end_state": "text",
            "current_stage": "text",
            "changed_at": "timestamptz",
        },
    ),
    "wh_v1_tasks": (
        "wh.tasks",
        "task_id",
        {
            "task_id": "text",
            "case_id": "uuid",
            "task_def_key": "text",
            "stage": "text",
            "department": "text",
            "level": "int",
            "created_at": "timestamptz",
            "ended_at": "timestamptz",
            "duration_ms": "bigint",
            "outcome": "text",
            "send_back_count": "int",
            "changed_at": "timestamptz",
        },
    ),
}


def _upsert(table: str, key: str, columns: dict[str, str]) -> str:
    names = ", ".join(columns)
    record = ", ".join(f"{c} {t}" for c, t in columns.items())
    changing = [c for c in columns if c != key]
    return (
        f"insert into {table} (client_id, {names}) select :client, {names}"
        f" from jsonb_to_recordset(cast(:rows as jsonb)) as r({record})"
        f" on conflict (client_id, {key}) do update set "
        + ", ".join(f"{c} = excluded.{c}" for c in changing)
        + f" where ({', '.join(f'{table}.{c}' for c in changing)})"
        f" is distinct from ({', '.join(f'excluded.{c}' for c in changing)})"
        " returning 1"
    )


async def relay_client(
    platform: AsyncEngine, ctx: ClientContext, full: bool = False
) -> Counter[str]:
    """One client: `{<fact function>: rows copied}`. `full` reads every row, not only those
    changed since the watermark: it catches a row whose `changed_at` came from a clock that lags
    the other (Operaton's JVM vs the database), and costs little since unchanged rows aren't
    written."""
    copied: Counter[str] = Counter()
    for fn, (table, key, columns) in FACTS.items():
        async with platform.connect() as pconn:
            last = (
                await pconn.execute(
                    text("select last_at from wh.watermarks where client_id = :c and view = :v"),
                    {"c": ctx.client.id, "v": fn},
                )
            ).scalar_one_or_none()
        async with ctx.db.connect() as vconn:
            await vconn.execute(text("set transaction read only"))
            await vconn.execute(text(f"set local statement_timeout = '{VAULT_TIMEOUT}s'"))
            found = await vconn.execute(
                text(
                    f"select {', '.join(columns)} from app.{fn}("
                    "coalesce(cast(:since as timestamptz), '-infinity'))"
                ),
                {"since": None if full or last is None else last - OVERLAP},
            )
            rows = [dict(r) for r in found.mappings()]
            have = await vconn.execute(text("select id from app.cases")) if full else None
            kept = None if have is None else [str(i) for i in have.scalars()]
            await vconn.rollback()
        if not rows and kept is None:
            continue
        # the copy and the watermark in one short transaction; `greatest` keeps the watermark
        # from moving back if another pass wrote meanwhile
        async with platform.begin() as pconn:
            # a release (issue 363) changed the stage since the client was listed: these rows may be
            # the rehearsal's, read before its purge. `for share` waits for its `go_live`.
            stage = (
                await pconn.execute(
                    text("select stage from platform.clients where id = :c for share"),
                    {"c": ctx.client.id},
                )
            ).scalar_one_or_none()
            if stage != ctx.client.stage:
                log.info("stage changed, copy dropped", extra={"client": ctx.client.slug})
                return copied
            # shortcut: one statement per pass and function; batch it once a client has 100k+ rows
            written = await pconn.execute(
                text(_upsert(table, key, columns)),
                {"client": ctx.client.id, "rows": json.dumps(rows, default=str)},
            )
            if n := len(written.all()):
                copied[fn] = n
            if kept is not None:  # a case deleted for good (issue 556) leaves no row here either
                await pconn.execute(
                    text(
                        f"delete from {table} where client_id = :client"
                        " and not (case_id = any(cast(:cases as uuid[])))"
                    ),
                    {"client": ctx.client.id, "cases": kept},
                )
            if not rows:
                continue
            await pconn.execute(
                text(
                    "insert into wh.watermarks (client_id, view, last_at) values (:client, :view,"
                    " :at) on conflict (client_id, view) do update set last_at ="
                    " greatest(wh.watermarks.last_at, excluded.last_at)"
                ),
                {"client": ctx.client.id, "view": fn, "at": max(r["changed_at"] for r in rows)},
            )
    return copied


async def relay_all(full: bool = False) -> dict[str, Counter[str]]:
    """Client slug → rows copied per fact function (`error` when that client failed)."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    out: dict[str, Counter[str]] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
        for row in rows:
            try:
                ctx = await resolver.context(row)
                out[row.slug] = await relay_client(registry.engine(), ctx, full)
            except Exception:
                log.exception("relay failed", extra={"client": row.slug})
                out[row.slug] = Counter(error=1)
                continue
            log.info("relayed %s", dict(out[row.slug]) or "nothing new", extra={"client": row.slug})
    finally:
        await resolver.aclose()  # also disposes the platform pool
    return out


def run_once(full: bool = False) -> dict[str, Counter[str]]:
    return asyncio.run(relay_all(full))
