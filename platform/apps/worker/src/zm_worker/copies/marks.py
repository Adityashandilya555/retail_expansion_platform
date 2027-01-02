"""A client's database that went back in time (issue 701): restored in Supabase to an earlier
moment, which nobody tells us. The worker counts up in both places each pass; an older number in the
client's database says it was restored since. Then the storage cleanup stops for that client, for it
would delete every file uploaded after that moment, and every owner hears of it. A person allows it
again in the console, once what has to come back is back (`zm-worker restore-files`)."""

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api.client_deletion import tell
from zm_api.context import ClientContext

log = logging.getLogger("zm_worker.copies")


async def watch(ctx: ClientContext, platform: AsyncEngine) -> bool:
    """Whether the client is held: now, or from before."""
    client = ctx.client
    async with platform.begin() as conn:
        # one at a time: the reconciler and a cleanup that overlap would compare an old number
        await conn.execute(
            text("select pg_advisory_xact_lock(hashtext('time_mark:' || :c))"),
            {"c": str(client.id)},
        )
        async with ctx.db.connect() as own:
            mine = (await own.execute(text("select mark from app.time_mark"))).scalar_one()
        found = await conn.execute(
            text(
                "insert into platform.client_copies as k (client_id, mark) values (:c, :m)"
                " on conflict (client_id) do update set mark = k.mark"
                " returning mark, held_since is not null as held"
            ),
            {"c": client.id, "m": mine},
        )
        ours, held = found.one()
        if held:
            return True
        if mine < ours:
            await conn.execute(
                text("update platform.client_copies set held_since = now() where client_id = :c"),
                {"c": client.id},
            )
            await tell(conn, "client_went_back", client=client.name)
            log.warning("its database went back: cleanup held", extra={"client": client.slug})
            return True
        # the client's own first: cut short here, its number is the newer one, which means nothing
        async with ctx.db.begin() as own:
            await own.execute(text("update app.time_mark set mark = :m"), {"m": mine + 1})
        await conn.execute(
            text("update platform.client_copies set mark = :m where client_id = :c"),
            {"c": client.id, "m": mine + 1},
        )
    return False


async def look(ctx: ClientContext, platform: AsyncEngine) -> None:
    """`watch` in the reconciler's pass, which goes on whatever becomes of it: the cleanup asks
    again itself, and deletes nothing while there is no answer."""
    try:
        await watch(ctx, platform)
    except Exception:
        log.exception("couldn't see whether a client was restored")


async def held(platform: AsyncEngine) -> set[str]:
    """The slugs of the clients whose cleanup waits for a person."""
    async with platform.connect() as conn:
        rows = await conn.execute(
            text(
                "select c.slug from platform.client_copies k"
                " join platform.clients c on c.id = k.client_id where k.held_since is not null"
            )
        )
        return set(rows.scalars())
