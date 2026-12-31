"""The `release` step (issue 363): `POST /owner/clients/{id}/release` queues it after the client's
done provisioning steps and sets the stage `releasing`, which takes the client out of every worker
loop (`registry.ready_clients`). It runs `zm_api.release.run` on the client's engine, vault and
bucket, then makes the client live. A failed pass leaves it releasing, and the next one finishes
what is left (each part is safe to run again)."""

import asyncio

from zm_api import context
from zm_api import release as purge
from zm_api.people import TEST_PASSWORD
from zm_worker.provision.runner import POLL_SECONDS, STARTUP_TIMEOUT, Context


def release(ctx: Context) -> None:
    row = ctx.client()
    if row.stage != "releasing":
        return  # live: an earlier pass went live and stopped before the step was marked done
    deadline = ctx.clock() + STARTUP_TIMEOUT

    async def wait() -> None:
        if ctx.clock() >= deadline:
            raise TimeoutError("the engine's batches didn't finish in 10 minutes")
        ctx.heartbeat()
        ctx.sleep(POLL_SECONDS)  # blocks this thread's loop, which runs nothing else

    async def run() -> None:
        client = context.open_context(row)
        try:
            await purge.run(client, wait, ctx.heartbeat, ctx.delete_lists())
        finally:
            await client.aclose()

    # while it runs, no other worker claims the step: none purges alongside it or goes live under it
    with ctx.held():
        asyncio.run(run())
        ctx.persist_secrets({TEST_PASSWORD: None})  # the shared test password goes with its users
        ctx.go_live()


# `release`: the name before issue 736, for a step queued then (it names no list to delete)
STEPS = {"release_to_client": release, "release": release}
