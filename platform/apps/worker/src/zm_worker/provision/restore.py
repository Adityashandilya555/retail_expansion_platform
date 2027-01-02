"""`zm-worker restore-client`: a paused client goes on with a restored Supabase project (issue 701).

The project is there already: restored by Supabase to a moment, in place or as a new one, or a new
one a dump was loaded into (`zm-worker load-copy`). The client is paused first, and stays so: a
person looks, then presses Resume.

Everything is done to the project before the registry names it, so a run that fails leaves the
client closed and on its old project, and the next run starts over (with the old project's `--ref`,
it goes back to that one). Nothing that went out after the
restored moment goes out again by itself: mail that was waiting then is marked as sent, connector
calls stop for a person to decide, and every clock of the engine stands still until the cases are
held. Everybody signs in again, since sessions that were ended are back too."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import httpx
import psycopg

from zm_api import secrets as sealed
from zm_worker.provision import railway, supabase
from zm_worker.provision.runner import Context, Settings, open_context, password

log = logging.getLogger("zm_worker.restore")

CONNECTOR = "zm."  # `zm_compiler.compile.connector_topic`
HELD = "The client was restored to an earlier moment: this may have been sent already"
CONNECTS = 12  # a new password takes a moment to reach the pooler


class CantRestore(Exception):
    """What a person has to do first."""


@dataclass(frozen=True)
class Restored:
    cases: int
    """Open cases in the restored database."""
    missing: int
    """Of those, the ones whose process isn't in the engine's tables: the copy is torn. A case the
    engine knows nothing of counts as open, and as missing."""
    mails: int
    calls: int


QUIET = (
    # as a case deleted for good leaves them (`archives`): shown nowhere as failed, sent never
    "update app.notifications set sent_at = now(), suppressed_at = now()"
    " where channel = 'email' and sent_at is null",
    "update app.invites set sent_at = now(), sealed = null where sent_at is null",
    # one ended since the restored moment (a lost phone, somebody who left) would work again
    "delete from app.refresh_tokens",
    # its password may be an older one, and the engine makes the account only when it is missing
    f"delete from operaton.act_id_membership where user_id_ = '{railway.SERVICE_ACCOUNT}'",
    f"delete from operaton.act_id_user where id_ = '{railway.SERVICE_ACCOUNT}'",
    # no timer fires before the worker holds its case; the resume of a case starts its timers
    "update operaton.act_ru_job set suspension_state_ = 2 where process_instance_id_ is not null",
)
COUNT = """
    select count(*), count(*) filter (where e.id_ is null)
    from app.cases c left join operaton.act_hi_procinst h on h.id_ = c.process_instance_id
    left join operaton.act_ru_execution e on e.id_ = c.process_instance_id
    where c.archived_at is null and h.end_time_ is null
"""


def _client(conn: psycopg.Connection, slug: str, ref: str) -> tuple[Any, dict[str, Any]]:
    row = conn.execute(
        "select c.id, c.status::text, c.secrets, p.resume_at is not null from platform.clients c"
        " left join platform.client_pauses p on p.client_id = c.id and p.ended_at is null"
        " where c.slug = %s",
        (slug,),
    ).fetchone()
    if row is None:
        raise CantRestore(f"no client {slug!r}")
    client_id, status, box, resuming = row
    secrets = sealed.unseal(box) if box else {}
    again = status == "suspended" and "restoring" in secrets  # an earlier run stopped half-way
    if status != "revoked" and not again:
        raise CantRestore(f"{slug} is {status}: pause it in the console first")
    if resuming:
        raise CantRestore(f"{slug} is being resumed: wait for that, then pause it")
    other = conn.execute(
        "select slug from platform.clients where supabase_ref = %s and id <> %s", (ref, client_id)
    ).fetchone()
    if other is not None:
        raise CantRestore(f"project {ref} is {other[0]}'s")
    return client_id, secrets


def _project(ctx: Context, ref: str) -> None:
    found = ctx.mgmt.get(f"/v1/projects/{ref}")
    if found.status_code == 404:
        raise CantRestore(f"there is no project {ref} that our token can see")
    found.raise_for_status()
    name, status = str(found.json().get("name", "")), found.json().get("status")
    if not name.startswith(ctx.settings.prefix):
        # deleting the client later refuses a project without it, and would leave it there
        raise CantRestore(f"project {ref} is {name!r}: its name must start {ctx.settings.prefix}")
    if status != supabase.HEALTHY:
        raise CantRestore(f"project {ref} is {status}: wait until it is {supabase.HEALTHY}")
    ctx.seal(project_name=name, supabase_ref=ref)


def _connect(ctx: Context) -> psycopg.Connection:
    """To the restored database as its admin, once the new password works."""
    ref = ctx.secrets["supabase_ref"]
    pooler = ctx.mgmt.get(f"/v1/projects/{ref}/config/database/pooler")
    pooler.raise_for_status()
    host = next(c["db_host"] for c in pooler.json() if c["database_type"] == "PRIMARY")
    dsn = supabase._dsn("postgres", ref, ctx.secrets["db_password"], host)
    for left in range(CONNECTS - 1, -1, -1):
        try:
            return psycopg.connect(supabase.vault_migrate.libpq(dsn), connect_timeout=10)
        except psycopg.OperationalError:
            if not left:
                raise
            ctx.sleep(supabase.POLL_SECONDS)
    raise AssertionError  # unreachable


def quiet(conn: psycopg.Connection) -> tuple[int, int, int]:
    """(open cases, those with no process, mails that won't be sent), in one transaction."""
    with conn.transaction():
        mails = sum(conn.execute(statement).rowcount for statement in QUIET[:2])
        for statement in QUIET[2:]:
            conn.execute(statement)
        cases, missing = conn.execute(COUNT).fetchone() or (0, 0)
    return cases, missing, mails


def _stop_calls(ctx: Context) -> int:
    """A connector's call that was open at the restored moment may have gone out after it. With no
    tries left the engine shows it as stopped, and a client's admin tries it again or settles it."""
    base, auth = (
        f"{railway._base_url(ctx)}/engine-rest/external-task",
        (railway.SERVICE_ACCOUNT, ctx.secrets["service_account_password"]),
    )
    found = ctx.http.get(base, params={"withRetriesLeft": "true"}, auth=auth)
    found.raise_for_status()
    calls = [t["id"] for t in found.json() if str(t["topicName"]).startswith(CONNECTOR)]
    for call in calls:
        ctx.http.put(f"{base}/{call}/retries", json={"retries": 0}, auth=auth).raise_for_status()
    return len(calls)


def _close(conn: psycopg.Connection, client_id: Any) -> None:
    """Out of every worker's way: the one that holds a paused client's cases would read the cases
    of one database and ask the engine of the other. Waits for a pass that is under way."""
    with conn.transaction():
        conn.execute(
            "select pg_advisory_xact_lock(hashtext('client_pause:' || %s))", (str(client_id),)
        )
        conn.execute(
            "update platform.clients set status = 'suspended', updated_at = now() where id = %s",
            (client_id,),
        )


def _switch(
    conn: psycopg.Connection, client_id: Any, secrets: dict[str, Any], columns: dict[str, Any]
) -> None:
    """The registry names the restored project, and the client is paused again, all at once."""
    with conn.transaction():
        conn.execute(
            "update platform.clients set secrets = %s, supabase_ref = %s, bucket = %s,"
            " operaton_url = %s, railway_service_id = %s, status = 'revoked', updated_at = now(),"
            " sessions_from = now()"
            " where id = %s",
            (
                sealed.seal(secrets), secrets["supabase_ref"], supabase.BUCKET,
                columns["operaton_url"], columns["railway_service_id"], client_id,
            ),
        )  # fmt: skip
        # counted anew by the worker, which holds the cases that were open at that moment
        conn.execute(
            "update platform.client_pauses set total = null, done = 0, error = null"
            " where client_id = %s and ended_at is null",
            (client_id,),
        )
        # every file uploaded since the restored moment has no record: `zm_worker.copies.marks`
        conn.execute(
            "insert into platform.client_copies (client_id, held_since) values (%s, now())"
            " on conflict (client_id) do update set held_since = now()",
            (client_id,),
        )
        conn.execute(
            "insert into platform.client_log (client_id, name, slug, what, by_name, detail)"
            " select id, name, slug, 'restored', 'The platform', %s from platform.clients"
            " where id = %s",
            (f"On project {secrets['supabase_ref']}", client_id),
        )


def restore(
    conn: psycopg.Connection,
    settings: Settings,
    mgmt: httpx.Client,
    http: httpx.Client,
    slug: str,
    ref: str,
    say: Callable[[str], None] = print,
) -> Restored:
    """`conn`: to the platform's database, in autocommit."""
    client_id, secrets = _client(conn, slug, ref)
    real = open_context(conn, client_id, settings, mgmt, http)
    columns: dict[str, Any] = {}
    # what the steps seal and register stays here until all of it works. New passwords: those in
    # the restored database are of then
    kept = {k: v for k, v in secrets.items() if k != "restoring"}
    for name in ("db_password", "zm_engine_password", "zm_api_password", "zm_api_dsn"):
        kept.pop(name, None)
    ctx = replace(
        real, secrets=kept, persist_secrets=lambda _changes: None, persist_columns=columns.update
    )
    _project(ctx, ref)

    say(f"Setting up project {ref}")
    real.seal(restoring=ref)
    _close(conn, client_id)
    ctx.seal(db_password=password())
    mgmt.patch(
        f"/v1/projects/{ref}/database/password", json={"password": ctx.secrets["db_password"]}
    ).raise_for_status()
    with _connect(ctx) as vault:
        there = vault.execute("select to_regclass('app.releases') is not null").fetchone()
        if not there or not there[0]:
            raise CantRestore(f"project {ref} holds no client yet: load a dump (load-copy) first")
    supabase.vault_migrations(ctx)
    supabase.data_api_off(ctx)
    supabase.bucket(ctx)
    with _connect(ctx) as vault:
        cases, missing, mails = quiet(vault)

    say("Starting its engine on it")
    railway.engine_moved(ctx)
    calls = _stop_calls(ctx)
    _switch(conn, client_id, ctx.secrets, columns)
    return Restored(cases, missing, mails, calls)
