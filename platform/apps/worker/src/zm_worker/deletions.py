"""Clients whose week is over, and the mail of the day before (issue 704): `zm_api.client_deletion`
does the work, and this runs it. A worker that was off goes on once it is back: what is due is read
from the database, and each client is handed on once."""

import asyncio
import logging
import os

from zm_api import client_deletion, trials
from zm_api.context import PlatformRegistry

log = logging.getLogger("zm_worker.deletions")


async def _pass() -> None:
    registry = PlatformRegistry()
    try:
        copies = bool(os.environ.get("BACKUP_BUCKET"))  # the nightly copy (issue 701)
        for client_id in await client_deletion.carry_on(registry.engine(), copies):
            log.info("deletion began", extra={"client": str(client_id)})
        if n := await trials.sweep(registry.engine()):  # issue 748
            log.info("copies whose try is over: %d", n)
    finally:
        await registry.engine().dispose()


def run_once() -> None:
    asyncio.run(_pass())
