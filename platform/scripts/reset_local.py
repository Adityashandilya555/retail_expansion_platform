"""Clear a LOCAL client's cases so codes restart at 0001 (#187); `scripts/reset-local.sh` runs it.

    uv run python scripts/reset_local.py [pilot-local|qsr-local] [--yes]

Deletes, in this order:
1. every process instance in the client's engine, running and in history (Operaton REST, as the
   service account), so no stale instance keeps a business key a new case reuses;
2. the vault's cases with everything hanging off them (submissions, values, files: `on delete
   cascade`), every `app.files` row (start uploads nothing claimed too) and the case-code counters.

Releases, drafts, users and the registry stay, so the next case starts on the same release.
Objects in the bucket stay too (keys are unique; #178 cleans them up). Only local hosts are ever
touched: anything else is refused before a single request.
"""

import argparse
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
import psycopg

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PAGE = 200


@dataclass(frozen=True)
class Target:
    slug: str
    dsn: str
    """The vault as its superuser (libpq form)."""
    engine: str
    """`…/engine-rest`."""
    user: str
    password: str
    """The engine's service account."""


def _engine(env: dict[str, str], port_var: str, url_var: str, default_port: str) -> str:
    """As local-run.sh finds it: a moved port (`OPERATON_PILOT_PORT`) wins, then .env's URL, then
    compose's default port."""
    if env.get(port_var):
        return f"http://localhost:{env[port_var]}/engine-rest"
    return env.get(url_var) or f"http://localhost:{default_port}/engine-rest"


def targets(env: dict[str, str]) -> dict[str, Target]:
    """The two local clients, from the same variables and defaults as dev-up.sh and compose."""
    pilot_engine = _engine(env, "OPERATON_PILOT_PORT", "OPERATON_URL", "8080")
    iso_engine = _engine(env, "OPERATON_ISO_PORT", "OPERATON_ISO_URL", "8081")
    return {
        "pilot-local": Target(
            "pilot-local",
            "postgresql://postgres:postgres@localhost:54322/postgres",
            pilot_engine,
            env.get("ZM_ADMIN_USER_ID") or "zm-service",
            env.get("ZM_ADMIN_USER_PASSWORD") or "zm-local-only",
        ),
        "qsr-local": Target(
            "qsr-local",
            f"postgresql://postgres:postgres@localhost:{env.get('PG_ISO_PORT', '5434')}/postgres",
            iso_engine,
            env.get("ZM_ADMIN_USER_ID") or "zm-service",
            env.get("ZM_ISO_ADMIN_USER_PASSWORD") or "zm-iso-local-only",
        ),
    }


def is_local(url: str) -> bool:
    return (urlsplit(url).hostname or "") in LOCAL_HOSTS


def clear_engine(http: httpx.Client) -> tuple[int, int]:
    """Delete every running instance (with its subprocesses), then every history instance.
    Returns (running, history) deleted."""
    done = [0, 0]  # what was deleted so far, for the message if the engine goes away midway
    try:
        _clear_engine(http, done)
    except (httpx.ConnectError, httpx.TimeoutException):
        print(
            f"Operaton isn't reachable at {http.base_url}: deleted {done[0]} running and"
            f" {done[1]} finished process instances before it stopped answering; the vault is"
            " untouched. Start the engine with scripts/dev-up.sh and run this again.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    return done[0], done[1]


def _clear_engine(http: httpx.Client, done: list[int]) -> None:
    roots = {"maxResults": PAGE, "rootProcessInstances": "true"}
    while ids := [p["id"] for p in _ok(http.get("/process-instance", params=roots))]:
        for pid in ids:
            # a root instance takes its call activities' instances with it
            _ok(
                http.delete(
                    f"/process-instance/{pid}",
                    params={"skipCustomListeners": "true", "failIfNotExists": "false"},
                )
            )
            done[0] += 1
    while ids := [
        p["id"] for p in _ok(http.get("/history/process-instance", params={"maxResults": PAGE}))
    ]:
        for pid in ids:
            _ok(
                http.delete(f"/history/process-instance/{pid}", params={"failIfNotExists": "false"})
            )
            done[1] += 1


def _ok(r: httpx.Response) -> object:
    r.raise_for_status()
    return r.json() if r.content else None


VAULT_SQL = (
    "delete from app.files",  # start uploads no case claimed; cases' files cascade anyway
    "delete from app.cases",
    "delete from app.case_counters",
)


def count_cases(dsn: str) -> int:
    """The vault's cases; also proves the vault answers before the engine is touched."""
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        found = conn.execute("select count(*) from app.cases").fetchone()
    return int(found[0]) if found else 0


def clear_vault(dsn: str) -> int:
    """Returns how many cases were deleted."""
    with psycopg.connect(dsn) as conn:
        cases = conn.execute("select count(*) from app.cases").fetchone()
        for sql in VAULT_SQL:
            conn.execute(sql)
    return int(cases[0]) if cases else 0


def main(
    argv: list[str] | None = None,
    env: dict[str, str] | None = None,
    confirm: Callable[[str], str] = input,
    engine_client: Callable[[Target], httpx.Client] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="reset-local", description=__doc__.split("\n")[0])
    parser.add_argument(
        "slug", nargs="?", default="pilot-local", choices=["pilot-local", "qsr-local"]
    )
    parser.add_argument("--yes", action="store_true", help="don't ask first")
    args = parser.parse_args(argv)
    target = targets(dict(os.environ) if env is None else env)[args.slug]
    if not (is_local(target.dsn) and is_local(target.engine)):  # never anything but this machine
        print(f"refusing: {args.slug} isn't on this machine", file=sys.stderr)
        return 2
    try:  # the vault first: never leave cases pointing at instances already deleted
        found = count_cases(target.dsn)
    except psycopg.Error as e:
        print(
            f"{args.slug}'s vault doesn't answer ({type(e).__name__}); nothing deleted",
            file=sys.stderr,
        )
        return 1
    if not args.yes:
        answer = confirm(
            f"Delete {found} cases of {args.slug} and every process instance in the engine at"
            f" {target.engine}? Stop the API first. [y/N] "
        )
        if answer.strip().lower() not in {"y", "yes"}:
            print("nothing deleted")
            return 1
    make = engine_client or (
        lambda t: httpx.Client(base_url=t.engine, auth=(t.user, t.password), timeout=30)
    )
    with make(target) as http:
        running, history = clear_engine(http)
    cases = clear_vault(target.dsn)
    print(
        f"{args.slug}: deleted {cases} cases, {running} running and {history} finished process"
        " instances; the next case code starts at 0001"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
