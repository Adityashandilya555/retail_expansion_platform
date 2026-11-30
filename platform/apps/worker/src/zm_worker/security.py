"""Security pass (S2-18, #58): rotate a client's Operaton service account, re-check every ready
cloud client's Data API, and move the sealed registry to a new key. Runbook: docs/SECURITY.md.

    zm-worker rotate-service-account <slug> | --all
    zm-worker check-exposure
    zm-worker reseal
"""

import argparse
import logging
import os
import sys
import time
from collections.abc import Callable
from typing import Any

import httpx
import psycopg
from cryptography.fernet import InvalidToken

from zm_api import secrets as sealed
from zm_api.context import SERVICE_ACCOUNT
from zm_worker.dsn import libpq
from zm_worker.provision import railway, supabase
from zm_worker.provision.runner import Context, Settings, open_context, password, redact

log = logging.getLogger("zm_worker.security")

NEXT = "service_account_password_next"
"""The new password, sealed before the PUT: a retry after a crash finishes with it."""
LOGIN_DELAY = 3.0
"""Operaton's loginDelayBase: a refused sign-in locks the user 3 s (doubling up to 60 s), and
during a lock even the right password is refused."""
UNLOCK_TIMEOUT = 150.0  # the longest lock, twice, and the polls in between


# --- rotate-service-account -------------------------------------------------------------------


def _sign_in(ctx: Context, engine: str, secret: str) -> int:
    """A real task query (/engine-rest/engine skips auth): its status."""
    auth = (SERVICE_ACCOUNT, secret)
    return ctx.http.get(f"{engine}/task", params={"maxResults": 1}, auth=auth).status_code


def _until_signed_in(ctx: Context, engine: str, secret: str) -> None:
    """Wait out a login delay (the API still signing in with the old password causes them)."""
    deadline = ctx.clock() + UNLOCK_TIMEOUT
    while (status := _sign_in(ctx, engine, secret)) != 200:
        if status != 401 or ctx.clock() >= deadline:
            raise RuntimeError(
                f"{SERVICE_ACCOUNT} can't sign in with the new password ({status}); the new "
                "password stays sealed as pending: wait a minute and run the rotation again"
            )
        ctx.sleep(LOGIN_DELAY)


def _promote(ctx: Context, new: str) -> None:
    ctx.secrets.pop(NEXT, None)
    ctx.seal(service_account_password=new)


def rotate(ctx: Context, engine: str) -> None:
    """A new password for `zm-service` on the client's engine (`engine`: its /engine-rest URL).

    Changing ZM_ADMIN_USER_PASSWORD alone does nothing: Operaton creates the admin user only when
    it is missing (CreateAdminUserConfiguration.java:65), so the user changes its own password
    (PUT /user/{id}/credentials, checked against the caller's password: UserResourceImpl.java:
    102-119). The new password is sealed as pending before the PUT, and as the password the
    moment the PUT succeeds, so the API (which re-reads the registry within a minute) stops
    signing in with the old one as soon as possible. A cloud client's Railway variable gets it
    last, without a redeploy, so a rebuilt engine database recreates the user with it."""
    cloud = "supabase_ref" in ctx.secrets  # provision-local clients have no Railway service
    if cloud:
        railway._railway(ctx.settings)  # unset Railway settings fail before anything changes
    old = ctx.secrets["service_account_password"]
    new = ctx.secrets.get(NEXT) or password()
    ctx.seal(**{NEXT: new})
    put = ctx.http.put(
        f"{engine}/user/{SERVICE_ACCOUNT}/credentials",
        json={"password": new, "authenticatedUserPassword": old},
        auth=(SERVICE_ACCOUNT, old),
    )
    if put.status_code == 204:
        _promote(ctx, new)
    elif put.status_code != 401:  # 401: a crashed run's PUT went through, or a login delay
        raise RuntimeError(f"PUT /user/{SERVICE_ACCOUNT}/credentials answered {put.status_code}")
    _until_signed_in(ctx, engine, new)
    if NEXT in ctx.secrets:
        _promote(ctx, new)
    if (status := _sign_in(ctx, engine, old)) != 401:
        raise RuntimeError(f"the old password still answers {status}, not 401")
    _until_signed_in(ctx, engine, new)  # ends the login delay that refusal started
    if cloud:
        railway.set_variables(ctx, {"ZM_ADMIN_USER_PASSWORD": new})


def rotate_service_accounts(
    platform_dsn: str, slugs: list[str] | None, settings: Settings
) -> list[str]:
    """Rotate each client in `slugs`, or every ready one (None); the slugs that failed. One
    failing doesn't stop the others."""
    failed: list[str] = []
    with (
        psycopg.connect(libpq(platform_dsn), autocommit=True) as conn,
        httpx.Client(timeout=30) as http,
    ):
        if slugs is None:
            rows = conn.execute(
                "select id, slug, operaton_url from platform.clients"
                " where status = 'ready' order by slug"
            ).fetchall()
        else:
            rows = conn.execute(
                "select id, slug, operaton_url from platform.clients"
                " where slug = any(%s) order by slug",
                (slugs,),
            ).fetchall()
            for slug in sorted(set(slugs) - {row[1] for row in rows}):
                log.error("no such client", extra={"client": slug})
                failed.append(slug)
        for client_id, slug, engine in rows:
            secrets: dict[str, Any] = {}
            try:
                if not engine:
                    raise RuntimeError("the registry has no Operaton URL for it")
                ctx = open_context(conn, client_id, settings, http, http)
                secrets = ctx.secrets  # the same dict rotate() seals into: redacts old and new
                rotate(ctx, engine.rstrip("/"))
            except Exception as exc:
                message = redact(str(exc) or type(exc).__name__, secrets)
                log.error("rotation failed: %s", message, extra={"client": slug})
                failed.append(slug)
            else:
                log.info("service account rotated", extra={"client": slug})
    return failed


# --- check-exposure ---------------------------------------------------------------------------


def check_exposure(
    conn: psycopg.Connection,
    mgmt: httpx.Client,
    http: httpx.Client,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """`data_api_off`'s probes again for every ready cloud client; the slugs that failed. An
    exposed client's `data_api_off` step is marked failed, so the owner console shows it, and its
    Retry runs the step (switch off, probe) again. Needs no sealed secret: only the plain
    supabase_ref column and the Management API."""
    rows = conn.execute(
        "select id, slug, supabase_ref from platform.clients"
        " where status = 'ready' and supabase_ref is not null order by slug"
    ).fetchall()
    failed: list[str] = []
    for client_id, slug, ref in rows:
        try:
            problem = supabase.exposure(mgmt, http, ref, sleep)
        except Exception as exc:  # unknown isn't exposed: logged and failed, the step untouched
            log.error("exposure check couldn't run: %s", exc, extra={"client": slug})
            failed.append(slug)
            continue
        if problem is None:
            log.info("data API off", extra={"client": slug})
            continue
        error = f"{problem}. Dashboard → project {ref} → Integrations → Data API → off, then Retry"
        log.error("data API exposed: %s", error, extra={"client": slug})
        conn.execute(
            "update platform.provisioning_steps set status = 'failed', last_error = %s,"
            " updated_at = now() where client_id = %s and step = 'data_api_off'",
            (error[:1000], client_id),
        )
        failed.append(slug)
    log.info("exposure check: %d of %d client(s) failed", len(failed), len(rows))
    return failed


# --- reseal -----------------------------------------------------------------------------------


def reseal(conn: psycopg.Connection) -> list[str]:
    """Re-encrypt every client's secrets with SECRETS_ENCRYPTION_KEY, in one transaction that
    locks the rows (a provisioning step sealing meanwhile waits); the slugs whose secrets open
    with neither key, which are left as they are."""
    failed: list[str] = []
    with conn.transaction():
        rows = conn.execute(
            "select id, slug, secrets from platform.clients where secrets is not null for update"
        ).fetchall()
        for client_id, slug, box in rows:
            try:
                fresh = sealed.rotate(bytes(box))
            except InvalidToken:
                log.error("secrets open with neither key", extra={"client": slug})
                failed.append(slug)
                continue
            conn.execute(
                "update platform.clients set secrets = %s where id = %s", (fresh, client_id)
            )
    log.info("resealed %d of %d client(s)", len(rows) - len(failed), len(rows))
    return failed


# --- commands ---------------------------------------------------------------------------------


def _need(parser: argparse.ArgumentParser, *names: str) -> None:
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        parser.error(f"set {', '.join(missing)}")


def cli(command: str, argv: list[str]) -> None:
    """`zm-worker <command> …` for the three commands above; exits 1 when any client failed."""
    parser = argparse.ArgumentParser(prog=f"zm-worker {command}")
    if command == "rotate-service-account":
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("slug", nargs="?", help="the client to rotate")
        target.add_argument("--all", action="store_true", help="every ready client")
        args = parser.parse_args(argv)
        _need(parser, "PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY")
        # Railway settings come with the worker's; a local client needs none
        settings = Settings.from_env() or Settings("", "", "", "", "")
        failed = rotate_service_accounts(
            os.environ["PLATFORM_DATABASE_URL"], None if args.all else [args.slug], settings
        )
    elif command == "check-exposure":
        parser.parse_args(argv)
        _need(parser, "PLATFORM_DATABASE_URL", "SUPABASE_ACCESS_TOKEN")
        token = os.environ["SUPABASE_ACCESS_TOKEN"]
        with (
            psycopg.connect(libpq(os.environ["PLATFORM_DATABASE_URL"]), autocommit=True) as conn,
            httpx.Client(
                base_url=supabase.API, headers={"Authorization": f"Bearer {token}"}, timeout=30
            ) as mgmt,
            httpx.Client(timeout=30) as http,
        ):
            failed = check_exposure(conn, mgmt, http)
    else:  # reseal
        parser.parse_args(argv)
        _need(parser, "PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY")
        with psycopg.connect(libpq(os.environ["PLATFORM_DATABASE_URL"]), autocommit=True) as conn:
            failed = reseal(conn)
    if failed:
        sys.exit(1)
