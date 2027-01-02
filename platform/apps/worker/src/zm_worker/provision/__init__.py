"""Provisioning worker (S2-02a/b): builds each client's vault from platform.provisioning_steps.

The API inserts a new client's steps (S2-01); the worker runs those it knows, in seq order, in its
own thread, so a step that waits minutes (a new project, a deploy) never holds up the reconciler.
"""

import logging
import threading

import httpx
import psycopg

from zm_worker.dsn import libpq
from zm_worker.provision import railway, release, supabase, trial
from zm_worker.provision.runner import Settings, Step, open_context, run_pending

log = logging.getLogger("zm_worker.provision")

STEPS = {**supabase.STEPS, **railway.STEPS, **release.STEPS, **trial.STEPS}


def _mgmt(settings: Settings) -> httpx.Client:
    return httpx.Client(
        base_url=supabase.API,
        headers={"Authorization": f"Bearer {settings.access_token}"},
        timeout=30,
    )


def loop(
    platform_dsn: str,
    settings: Settings,
    stop: threading.Event,
    interval: float,
    steps: dict[str, Step] = STEPS,
) -> None:
    """Run the queue every `interval` until `stop`, on one connection kept across passes
    (reopened after an error) instead of a new pooler session per tick. Without the cloud
    settings, `steps` is only `release` (issue 363), which needs none of them."""
    conn: psycopg.Connection | None = None
    with _mgmt(settings) as mgmt, httpx.Client(timeout=30) as http:
        while not stop.is_set():
            try:
                if conn is None or conn.closed:
                    conn = psycopg.connect(libpq(platform_dsn), autocommit=True)
                run_pending(conn, steps, settings, mgmt, http, stop)
            except Exception:  # e.g. the registry is down: try again next pass
                log.exception("provisioning pass failed")
                if conn is not None:
                    conn.close()
                    conn = None
            stop.wait(interval)
    if conn is not None:
        conn.close()


def named(platform_dsn: str, slug: str) -> tuple[str, str]:
    """The client's full name, and when each half of it was last copied (issue 701)."""
    with psycopg.connect(libpq(platform_dsn), autocommit=True) as conn:
        row = conn.execute(
            "select c.name, to_char(k.files_at, 'YYYY-MM-DD HH24:MI TZ'),"
            " to_char(k.dump_at, 'YYYY-MM-DD HH24:MI TZ')"
            " from platform.clients c left join platform.client_copies k on k.client_id = c.id"
            " where c.slug = %s",
            (slug,),
        ).fetchone()
    if row is None:
        raise LookupError(f"no client {slug!r}")
    return row[0], f"files {row[1] or 'NEVER'}, database {row[2] or 'NEVER'}"


def deprovision(platform_dsn: str, settings: Settings, slug: str) -> list[str]:
    """`zm-worker deprovision <slug>` (test clients): what was deleted."""
    with (
        psycopg.connect(libpq(platform_dsn), autocommit=True) as conn,
        _mgmt(settings) as mgmt,
        httpx.Client(timeout=30) as http,
    ):
        row = conn.execute("select id from platform.clients where slug = %s", (slug,)).fetchone()
        if row is None:
            raise LookupError(f"no client {slug!r}")
        deleted = railway.deprovision(open_context(conn, row[0], settings, mgmt, http))
        # out of the queue for good; a console Retry re-queues one, but CLAIM skips suspended
        conn.execute(
            "update platform.provisioning_steps set status = 'failed',"
            " last_error = 'deprovisioned', updated_at = now()"
            " where client_id = %s and status <> 'done'",
            (row[0],),
        )
        return deleted
