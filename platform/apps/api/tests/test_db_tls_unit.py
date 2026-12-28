"""Issue 678: hosted databases are reached over TLS, their certificate and name checked."""

import asyncio
import re
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import make_url

from zm_api import db_tls

SRC = Path(db_tls.__file__).parent
HOSTED = "postgresql+asyncpg://u.ref:p%40w@aws-1.pooler.supabase.com:5432/postgres"


@pytest.mark.parametrize(
    ("host", "found"),
    [
        ("aws-1-ap-southeast-1.pooler.supabase.com", True),
        ("db.ref.supabase.co.", True),
        ("203.0.113.9", True),
        ("10.0.0.5", True),
        ("localhost.example.com", True),
        ("localhost", False),
        ("LOCALHOST.", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("host.docker.internal", False),
        ("pg-platform", False),
        (None, False),
    ],
)
def test_which_hosts_are_hosted(host: str | None, found: bool) -> None:
    assert db_tls.hosted(host) is found


@pytest.mark.parametrize(
    "asked", ["", "?sslmode=disable", "?ssl=prefer&sslrootcert=/tmp/x", "?sslmode=require"]
)
def test_a_hosted_url_is_verified_whatever_it_asks(asked: str) -> None:
    url, args = db_tls.asyncpg_args(make_url(HOSTED + asked))
    assert url == make_url(HOSTED)
    assert args["ssl"].verify_mode == ssl.CERT_REQUIRED and args["ssl"].check_hostname
    libpq = db_tls.libpq_url(make_url(HOSTED + asked))
    assert dict(libpq.query) == {"sslmode": "verify-full", "sslrootcert": str(db_tls.CA_FILE)}
    assert (libpq.host, libpq.password) == (url.host, "p@w")


def test_other_settings_of_an_address_stay() -> None:
    url, _ = db_tls.asyncpg_args(make_url(HOSTED + "?sslmode=require&application_name=zm"))
    assert dict(url.query) == {"application_name": "zm"}


def test_a_local_url_is_as_it_was() -> None:
    url = make_url("postgresql+asyncpg://u:p@localhost:5433/postgres?ssl=disable")
    assert db_tls.asyncpg_args(url) == (url, {}) and db_tls.libpq_url(url) == url


def test_an_engine_connects_with_those_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict[str, Any]] = []

    async def connect(*_: Any, **settings: Any) -> None:
        asked.append(settings)
        raise OSError("not in this test")

    monkeypatch.setattr(asyncpg, "connect", connect)

    async def go(url: str) -> None:
        engine = db_tls.engine(url, pool_size=2)
        with pytest.raises(OSError, match="not in this test"):
            await engine.connect().__aenter__()
        await engine.dispose()

    asyncio.run(go(HOSTED + "?sslmode=disable"))
    asyncio.run(go("postgresql+asyncpg://u:p@localhost/postgres"))
    hosted, local = asked
    assert hosted["ssl"].check_hostname and "sslmode" not in hosted
    assert "ssl" not in local


def test_the_ca_file_holds_valid_authorities() -> None:
    """Fails a year before one runs out, to leave time for the next (docs/SECURITY.md)."""
    found = x509.load_pem_x509_certificates(db_tls.CA_FILE.read_bytes())
    assert len(found) == 2
    for ca in found:
        assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        assert ca.not_valid_after_utc > datetime.now(UTC) + timedelta(days=365)
        ca.verify_directly_issued_by(ca)
        fingerprint = ca.fingerprint(hashes.SHA256()).hex(":").upper()
        assert fingerprint in (SRC.parents[3] / "docs/SECURITY.md").read_text()
    assert x509.load_pem_x509_certificate(db_tls.first_ca().encode()) == found[0]


def other_server(tmp_path: Path) -> ssl.SSLContext:
    """A certificate for 127.0.0.1's name that some other authority signed: itself."""
    key, name = (
        ec.generate_private_key(ec.SECP256R1()),
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]),
    )
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + made.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context


@pytest.mark.parametrize("offers", [b"N", b"S"], ids=["no TLS", "another authority"])
def test_a_server_that_cant_be_verified_gets_no_password(tmp_path: Path, offers: bytes) -> None:
    """A real socket: the server answers Postgres's request for TLS, and hears nothing more."""
    heard: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readexactly(8)  # SSLRequest
        writer.write(offers)
        try:
            if offers == b"S":
                await writer.start_tls(other_server(tmp_path))
            heard.append(await reader.read(100))
        except (ssl.SSLError, OSError):
            pass
        finally:
            writer.close()

    async def go() -> None:
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        _, args = db_tls.asyncpg_args(make_url(HOSTED))
        with pytest.raises((ConnectionError, ssl.SSLCertVerificationError)) as refused:
            await asyncpg.connect(
                host="localhost", port=port, user="u", password="p", timeout=5, **args
            )
        if offers == b"S":
            assert isinstance(refused.value, ssl.SSLCertVerificationError)
        server.close()

    asyncio.run(go())
    assert b"".join(heard) == b""


def test_every_engine_goes_through_db_tls() -> None:
    """`agent_eval` makes a throwaway local database, so it may."""
    platform = SRC.parents[3]
    files = [*SRC.rglob("*.py"), *(platform / "apps/api/alembic").rglob("*.py")]
    made = {f.name for f in files if re.search(r"\bcreate_async_engine\(", f.read_text())}
    assert made == {"db_tls.py", "agent_eval.py"}
    worker = [*(platform / "apps/worker/src").rglob("*.py")]
    for f in worker:
        for call in re.findall(r"psycopg\.connect\(\s*(\w+)", f.read_text()):
            assert call == "libpq", f
