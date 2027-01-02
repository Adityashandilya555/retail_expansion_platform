"""The last step of a live client's copy (issue 748): `zm_api.trials.begin` on the copy's own
engine, database and files. Each part is safe to run again."""

import asyncio
import secrets as random

from sqlalchemy import text

from zm_api import trials
from zm_api.context import PlatformRegistry, open_context
from zm_api.people import TEST_PASSWORD
from zm_api.registry import get_client
from zm_worker.provision.runner import Context


def trial_begin(ctx: Context) -> None:
    if not ctx.secrets.get(TEST_PASSWORD):  # its test people sign in with it
        ctx.seal(**{TEST_PASSWORD: random.token_urlsafe(12)})

    async def run() -> None:
        registry = PlatformRegistry()
        try:
            async with registry.engine().connect() as conn:
                found = await conn.execute(
                    text("select client_id from platform.client_trials where copy_id = :c"),
                    {"c": ctx.client_id},
                )
                client_id = found.scalar_one()
                row = await get_client(conn, "id", client_id) if client_id else None
            if row is None:
                raise LookupError("the client this is a copy of is gone")
            live, copy = open_context(row), open_context(ctx.client())
            try:
                await trials.begin(registry.engine(), live, copy)
            finally:
                await live.aclose()
                await copy.aclose()
        finally:
            await registry.aclose()

    with ctx.held():
        asyncio.run(run())


STEPS = {trials.STEP: trial_begin}
