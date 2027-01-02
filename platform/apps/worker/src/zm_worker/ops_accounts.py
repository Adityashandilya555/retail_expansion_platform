"""Per-engine ops accounts for the ops console (#87): `ops-<person>` on each ready client's
Operaton, in `operaton-admin`, so our ops team signs in to webapps-neo as themselves. Never the
service account: Operaton's login delay is per user, so an ops typo must not lock the API out.

    zm-worker ops-account <person> --client SLUG | --all    (password from OPS_ACCOUNT_PASSWORD)
    zm-worker ops-account <person> --client SLUG | --all --remove

--remove reaches every engine the registry knows, a suspended or failed client's too: someone who
left keeps no way in. The password is read from the environment for this one run: never printed,
logged or stored.
Runbook: docs/OPS_CONSOLE.md.
"""

import argparse
import logging
import os
import re
import sys
from typing import Any

import httpx
import psycopg

from zm_api import quiet
from zm_api import secrets as sealed
from zm_api.context import SERVICE_ACCOUNT
from zm_worker.dsn import libpq

log = logging.getLogger("zm_worker.ops_accounts")

ADMINS = "operaton-admin"
PERSON = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
MIN_PASSWORD = 12


def user_id(person: str) -> str:
    if not PERSON.fullmatch(person) or person == SERVICE_ACCOUNT:
        raise ValueError(f"'{person}' isn't a person's handle: lowercase letters, digits and -")
    return f"ops-{person}"


def _ok(response: httpx.Response, what: str) -> None:
    if response.status_code >= 400:  # Operaton's message names the problem; never a password
        raise RuntimeError(f"{what} answered {response.status_code}: {response.text[:200]}")


def ensure(http: httpx.Client, engine: str, service: str, person: str, password: str) -> str:
    """`ops-<person>` with `password`, in operaton-admin: "created" or "updated" (a run again
    resets the password and adds no second membership)."""
    uid, auth = user_id(person), (SERVICE_ACCOUNT, service)
    profile = http.get(f"{engine}/user/{uid}/profile", auth=auth)
    if profile.status_code == 404:
        body = {
            "profile": {"id": uid, "firstName": person, "lastName": "(ops)", "email": None},
            "credentials": {"password": password},
        }
        _ok(http.post(f"{engine}/user/create", json=body, auth=auth), "POST /user/create")
        done = "created"
    else:
        _ok(profile, f"GET /user/{uid}/profile")
        # an admin sets another user's password with its own as authenticatedUserPassword
        body = {"password": password, "authenticatedUserPassword": service}
        _ok(http.put(f"{engine}/user/{uid}/credentials", json=body, auth=auth), "PUT credentials")
        done = "updated"
    member = http.get(f"{engine}/group", params={"id": ADMINS, "member": uid}, auth=auth)
    _ok(member, "GET /group")
    if not member.json():
        _ok(http.put(f"{engine}/group/{ADMINS}/members/{uid}", auth=auth), "PUT membership")
    return done


def remove(http: httpx.Client, engine: str, service: str, person: str) -> str:
    """Deletes `ops-<person>` (its memberships go with it): "removed", or "absent"."""
    uid, auth = user_id(person), (SERVICE_ACCOUNT, service)
    gone = http.delete(f"{engine}/user/{uid}", auth=auth)
    if gone.status_code == 404:
        return "absent"
    _ok(gone, f"DELETE /user/{uid}")
    return "removed"


def clients(
    conn: psycopg.Connection, slugs: list[str] | None, removing: bool
) -> list[tuple[str, str | None, Any]]:
    """(slug, Operaton URL, sealed secrets) of each ready client in `slugs`, or all (None); to
    remove an account, of each client that has an engine, whatever its status."""
    return conn.execute(
        "select slug, operaton_url, secrets from platform.clients"
        " where (status = 'ready' or (%(removing)s and operaton_url is not null))"
        " and (%(all)s or slug = any(%(slugs)s::text[])) order by slug",
        {"all": slugs is None, "slugs": slugs or [], "removing": removing},
    ).fetchall()


def run(
    conn: psycopg.Connection,
    http: httpx.Client,
    slugs: list[str] | None,
    person: str,
    password: str | None,
) -> list[str]:
    """Ensure (or, without a password, remove) the account on each client; the slugs that
    failed. One failing doesn't stop the others."""
    rows = clients(conn, slugs, removing=password is None)
    if not rows and slugs is None:
        log.warning("no client has an engine to change")
    failed = sorted(set(slugs or []) - {r[0] for r in rows})
    for slug in failed:
        log.error("no such client with an engine to change", extra={"client": slug})
    for slug, engine, box in rows:
        try:
            if not engine:
                raise RuntimeError("the registry has no Operaton URL for it")
            service = sealed.unseal(bytes(box))["service_account_password"] if box else None
            if not service:
                raise RuntimeError("the registry holds no service account password for it")
            base = engine.rstrip("/")
            done = (
                remove(http, base, service, person)
                if password is None
                else ensure(http, base, service, person, password)
            )
        except Exception as exc:
            message = quiet.text_of(exc) or type(exc).__name__
            if password:
                message = message.replace(password, "***")
            log.error("ops account failed: %s", message, extra={"client": slug})
            failed.append(slug)
        else:
            log.info("ops account %s: %s", user_id(person), done, extra={"client": slug})
    return failed


def cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="zm-worker ops-account")
    parser.add_argument("person", help="the ops person's handle; the user is ops-<person>")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--client", action="append", help="a client slug (repeatable)")
    target.add_argument(
        "--all", action="store_true", help="every ready client (with --remove: every engine)"
    )
    parser.add_argument("--remove", action="store_true", help="delete the account instead")
    args = parser.parse_args(argv)
    try:
        user_id(args.person)
    except ValueError as exc:
        parser.error(str(exc))
    password = None
    if not args.remove:
        password = os.environ.get("OPS_ACCOUNT_PASSWORD", "")
        if len(password) < MIN_PASSWORD:
            parser.error(f"set OPS_ACCOUNT_PASSWORD ({MIN_PASSWORD}+ characters) for this run")
    missing = [
        v for v in ("PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY") if not os.environ.get(v)
    ]
    if missing:
        parser.error(f"set {', '.join(missing)}")
    with (
        psycopg.connect(libpq(os.environ["PLATFORM_DATABASE_URL"]), autocommit=True) as conn,
        httpx.Client(timeout=30) as http,
    ):
        failed = run(conn, http, None if args.all else args.client, args.person, password)
    if failed:
        sys.exit(1)
