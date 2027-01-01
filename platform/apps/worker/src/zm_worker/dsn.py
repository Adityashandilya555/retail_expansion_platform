"""DSNs for psycopg: settings hold SQLAlchemy URLs (postgresql+asyncpg://…); libpq wants plain."""

from sqlalchemy.engine import make_url

from zm_api.db_tls import libpq_url


def libpq(dsn: str) -> str:
    """Any Postgres URL, whatever its driver suffix, as libpq takes it; a hosted database is
    verified (issue 678). Every connection of the worker goes through here."""
    url = make_url(dsn).set(drivername="postgresql")
    return libpq_url(url).render_as_string(hide_password=False)
