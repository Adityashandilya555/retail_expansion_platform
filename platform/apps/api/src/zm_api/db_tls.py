"""TLS to the databases (issue 678): a connection to a hosted one is encrypted and the server is
checked, its certificate and its name, whatever the address says. It is applied as we connect, so
the addresses sealed in the registry and `PLATFORM_DATABASE_URL` stay as they are.

Hosted is every host but this machine (`localhost`, a loopback address, `host.docker.internal`) and
a name without a dot (a compose service). There is no switch: a database that can't be verified
isn't used. Supabase signs with its own authority, whose public certificates are `CA_FILE`: the one
of 2021 first, then its successor of 2025. The worker and Alembic use this too.
"""

import ssl
from functools import cache
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from sqlalchemy import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

CA_FILE = Path(__file__).parent / "certs" / "supabase-prod-ca.pem"
_TLS = ("ssl", "sslmode", "sslrootcert")
"""An address' own TLS settings, which these replace."""


def hosted(host: str | None) -> bool:
    name = (host or "").lower().rstrip(".")
    if name in ("", "localhost", "host.docker.internal"):
        return False
    try:
        return not ip_address(name).is_loopback
    except ValueError:
        return "." in name


@cache
def _context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # checks the certificate and the name
    context.load_verify_locations(CA_FILE)
    return context


def asyncpg_args(url: URL) -> tuple[URL, dict[str, Any]]:
    """The URL and `connect_args` for asyncpg; a local URL as it is."""
    if not hosted(url.host):
        return url, {}
    return url.difference_update_query(_TLS), {"ssl": _context()}


def engine(url: URL | str, **options: Any) -> AsyncEngine:
    """`create_async_engine`, verified, whose errors don't quote what was being saved (issue 703).
    Every engine of the API, the worker and Alembic is made here."""
    plain, args = asyncpg_args(make_url(url))
    return create_async_engine(plain, connect_args=args, hide_parameters=True, **options)


def libpq_url(url: URL) -> URL:
    """The same for psycopg, which reads its settings from the URL."""
    if not hosted(url.host):
        return url
    return url.difference_update_query(_TLS).update_query_dict(
        {"sslmode": "verify-full", "sslrootcert": str(CA_FILE)}
    )


def first_ca() -> str:
    """The first certificate of `CA_FILE`, for the engines: their driver takes one."""
    end = "-----END CERTIFICATE-----\n"
    return CA_FILE.read_text().split(end)[0] + end
