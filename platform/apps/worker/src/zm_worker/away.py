"""The out-of-office sweep (#232): one pass over every ready client, on the reconcile cadence.

While a person's window (`app.away`) is active their open tasks go to their cover; once it ends,
what the cover still holds goes back (`zm_api.delegation.sweep_away`). One client failing is
logged and doesn't stop the others. Needs PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY.
"""

import asyncio
import logging
from collections import Counter

import sentry_sdk

from zm_api import delegation
from zm_api.context import PlatformRegistry, Resolver
from zm_api.registry import ready_clients

log = logging.getLogger("zm_worker.away")


async def sweep_all() -> dict[str, Counter[str]]:
    """Client slug → counts (`delegated`, `returned`, `failed`, or `error`)."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    out: dict[str, Counter[str]] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
        for row in rows:
            with sentry_sdk.isolation_scope() as scope:
                scope.set_tag("client", row.slug)
                try:
                    out[row.slug] = await delegation.sweep_away(await resolver.context(row))
                except Exception:
                    log.exception("away sweep failed", extra={"client": row.slug})
                    out[row.slug] = Counter(error=1)
                    continue
                if out[row.slug]:
                    log.info("away %s", dict(out[row.slug]), extra={"client": row.slug})
    finally:
        await resolver.aclose()
    return out


def run_once() -> dict[str, Counter[str]]:
    return asyncio.run(sweep_all())
