"""A client's connections (#245): which the workflow names, what the owner sees and what is kept."""

import asyncio
import json
import ssl
import threading
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from zm_api import connections, hooks, outbound, secrets
from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_schema.models import WorkflowV1

CLIENT = uuid.uuid4()
NOW = datetime(2026, 12, 22, tzinfo=UTC)


def flow(*steps: tuple[str, str]) -> dict[str, Any]:
    tasks = [
        {"id": n.lower(), "name": n, "integration": {"connector": "http_post", "connection": c}}
        for n, c in steps
    ]
    return {"flows": [{"key": "f", "stages": [{"key": "s", "tasks": tasks}]}]}


class Db:
    """The draft and the live release, and `app.connections`: key -> its columns."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.open = 0

    @asynccontextmanager
    async def connect(self) -> Any:
        async def execute(stmt: Any, params: Any = None) -> Any:
            sql = str(stmt)
            if "app.drafts" in sql:  # the draft, then the live release
                both = [flow(("Vendor", "erp")), flow(("Vendor", "erp"), ("Invoice", "books"))]
                return SimpleNamespace(scalars=lambda: iter(both))
            if "insert into" in sql:
                assert "tested_at = null, test_ok = null, test_said = null" in sql
                self.set(params["k"], params["s"])
                return None
            if "update app.connections" in sql:
                row = self.rows.get(params["k"])
                if row is None or row["updated_at"] != params["at"]:
                    return SimpleNamespace(scalar_one_or_none=lambda: None)
                row |= {"tested_at": NOW, "test_ok": params["ok"], "test_said": params["said"]}
                return SimpleNamespace(scalar_one_or_none=lambda: NOW)
            return [SimpleNamespace(key=k, **row) for k, row in self.rows.items()]

        self.open += 1
        yield SimpleNamespace(execute=execute)
        self.open -= 1

    begin = connect

    def set(self, key: str, sealed: bytes) -> None:
        self.puts = getattr(self, "puts", 0) + 1
        never = {"tested_at": None, "test_ok": None, "test_said": None}
        self.rows[key] = {"sealed": sealed, "updated_at": NOW + timedelta(self.puts), **never}


def listed(ctx: Any) -> list[tuple[Any, ...]]:
    out = asyncio.run(connections.list_connections(CLIENT, ctx))
    return [(c.key, c.used_by, c.host, c.secret_kind) for c in out]


def put(ctx: Any, key: str, url: str) -> None:
    body = connections.ConnectionIn(url=url, kind="hmac", secret="a-long-shared-secret")
    asyncio.run(connections.put_connection(CLIENT, key, body, ctx))


def test_the_owner_sets_the_url_and_secret_of_a_name_the_workflow_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = SimpleNamespace(db=Db())
    assert listed(ctx) == [("books", ["Invoice"], None, None), ("erp", ["Vendor"], None, None)]
    put(ctx, "erp", "https://erp.example.com/vendors")
    assert listed(ctx)[1] == ("erp", ["Vendor"], "erp.example.com", "hmac")
    assert b"example" not in ctx.db.rows["erp"]["sealed"]  # sealed, URL and all
    assert secrets.unseal(ctx.db.rows["erp"]["sealed"])["secret"] == "a-long-shared-secret"
    with pytest.raises(NotFound):
        put(ctx, "other", "https://erp.example.com/")
    with pytest.raises(UnprocessableContent):
        put(ctx, "books", "http://erp.example.com/")
    # a lost encryption key reads as not set up, not as an error
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    assert listed(ctx)[1] == ("erp", ["Vendor"], None, None)


def test_only_a_connector_step_names_a_connection() -> None:
    """Should anything else ever name one, `connectors.connections` has to find it there too."""
    defs = WorkflowV1.model_json_schema()["$defs"]
    names = {k for k, d in defs.items() if "connection" in d.get("properties", {})}
    users = {k for k, d in defs.items() if '$defs/Integration"' in json.dumps(d)}
    steps = {k for k, d in defs.items() if '$defs/IntegrationStep"' in json.dumps(d)}
    assert (names, users) == ({"Integration"}, {"IntegrationStep"})
    assert steps == {"Stage", "Parallel", "Branch", "Decision", "ForEachBlock"}


# --- the owner's test (issue 533) ----------------------------------------------------------------


class Erp:
    """A server on this machine, with its own certificate for erp.example.com."""

    def __init__(self, folder: Path) -> None:
        self.status, self.headers = 405, {"X-Leak": "answer-secret"}
        self.asked: list[tuple[str, str, dict[str, str], bytes]] = []
        erp = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                sent = self.rfile.read(int(self.headers.get("content-length") or 0))
                heads = {k.lower(): v for k, v in self.headers.items()}
                erp.asked.append((self.command, self.path, heads, sent))
                self.send_response(erp.status)
                for k, v in erp.headers.items():
                    self.send_header(k, v)
                self.end_headers()

            do_HEAD = do_GET = do_POST = _answer  # noqa: N815

            def log_message(self, *_: Any) -> None: ...

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "erp.example.com")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("erp.example.com")]), False)
            .sign(key, hashes.SHA256())
        )
        self.cert, both = folder / "cert.pem", folder / "both.pem"
        self.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        both.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            + self.cert.read_bytes()
        )
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(both)
        self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"https://erp.example.com:{self.server.server_port}/vendors?token=url-secret"


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Erp]:
    server = Erp(tmp_path)

    async def here(_host: str, _port: int) -> str:
        return "127.0.0.1"

    monkeypatch.setattr(outbound, "address_of", here)
    monkeypatch.setattr("certifi.where", lambda: str(server.cert))
    yield server
    server.server.shutdown()
    server.server.server_close()


def try_(ctx: Any, key: str = "erp") -> connections.TestOut:
    return asyncio.run(connections.try_connection(CLIENT, key, ctx))


def last(ctx: Any) -> connections.TestOut | None:
    [_, found] = asyncio.run(connections.list_connections(CLIENT, ctx))
    return found.test


def test_a_test_is_one_signed_head_with_no_data_and_its_result_is_kept(
    erp: Erp, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    ctx: Any = SimpleNamespace(db=Db())
    with pytest.raises(NotFound):
        try_(ctx)
    put(ctx, "erp", erp.url)
    assert last(ctx) is None
    done = try_(ctx)
    assert (done.ok, done.said) == (True, "answered 405")  # it takes only POST: it did answer
    assert last(ctx) == done
    [(method, path, headers, body)] = erp.asked
    assert (method, path, body) == ("HEAD", "/vendors?token=url-secret", b"")
    assert headers["host"].startswith("erp.example.com:")
    sealed = {"kind": "hmac", "secret": "a-long-shared-secret"}
    assert hooks.authentic(sealed, b"", headers)
    # what is kept and shown says nothing of the answer, the address or the secret
    kept = {k: v for k, v in ctx.db.rows["erp"].items() if k != "sealed"}
    for text in (repr(kept), done.model_dump_json(), caplog.text):
        for hidden in ("answer-secret", "url-secret", "example.com", "a-long-shared"):
            assert hidden not in text
    # set again, even to the same: not tested
    put(ctx, "erp", erp.url)
    assert last(ctx) is None


def test_a_test_doesnt_follow_a_redirect(erp: Erp) -> None:
    ctx: Any = SimpleNamespace(db=Db())
    put(ctx, "erp", erp.url)
    erp.status, erp.headers = 302, {"Location": "http://169.254.169.254/latest"}
    done = try_(ctx)
    assert not done.ok and "redirects aren't followed" in done.said
    assert len(erp.asked) == 1 and "169.254" not in done.said


def test_a_server_that_isnt_who_it_says_fails_the_test(
    erp: Erp, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx: Any = SimpleNamespace(db=Db())
    put(ctx, "erp", erp.url.replace("erp.example.com", "other.example.com"))
    assert try_(ctx).said == "didn't answer (ConnectError)"
    assert erp.asked == []


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.8", "169.254.169.254", "100.64.0.1"])
def test_a_test_never_reaches_an_internal_address(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx: Any = SimpleNamespace(db=Db())
    put(ctx, "erp", "https://erp.example.com/")

    async def go() -> connections.TestOut:
        async def resolve(host: str, port: int, **_: Any) -> Any:
            return [(0, 0, 0, "", (address, port))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        monkeypatch.setattr("httpx.AsyncClient", None)  # no request is made
        return await connections.try_connection(CLIENT, "erp", ctx)

    done = asyncio.run(go())
    assert (done.ok, done.said) == (False, "isn't a public address: nothing was sent")


def test_a_result_of_what_was_set_before_isnt_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx: Any = SimpleNamespace(db=Db())
    put(ctx, "erp", "https://erp.example.com/")

    async def send(*_: Any) -> tuple[int, bytes]:
        assert ctx.db.open == 0  # a slow endpoint holds no database connection
        sealed = secrets.seal({"url": "https://new.example.com/", "kind": "hmac", "secret": "n"})
        ctx.db.set("erp", sealed)
        return 200, b""

    monkeypatch.setattr(outbound, "send", send)
    with pytest.raises(Conflict):
        try_(ctx)
    assert last(ctx) is None


@pytest.mark.parametrize(
    ("status", "ok"),
    [(200, True), (204, True), (400, True), (405, True), (501, True),
     (301, False), (401, False), (403, False), (404, False), (408, False), (410, False),
     (429, False), (500, False), (503, False)],
)  # fmt: skip
def test_what_an_answer_says_of_the_connection(status: int, ok: bool) -> None:
    said = connections.judged(status)
    assert said[0] is ok and str(status) in said[1]


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        ("https://erp.example.com/\x7f", "a-long-shared-secret"),
        ("https://e.example.com/", "é" * 16),
    ],
)
def test_what_cant_be_sent_is_said_without_quoting_it(
    url: str, secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def public(_host: str, _port: int) -> str:
        return "93.184.216.34"

    monkeypatch.setattr(outbound, "address_of", public)
    ok, said = asyncio.run(connections.call({"url": url, "kind": "bearer", "secret": secret}))
    assert not ok and said == "has characters in its URL or secret that can't be sent"


# --- rehearsal answers (#364) -------------------------------------------------------------------


class Answers:
    """The draft and live release (one connector step each), and `app.rehearsal_answers`."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], str] = {}

    @asynccontextmanager
    async def connect(self) -> Any:
        async def execute(stmt: Any, params: Any = None) -> Any:
            sql = str(stmt)
            if "app.drafts" in sql:
                assert "select release_version from app.cases" in sql  # running cases' releases
                old = flow(("Vendor", "erp"), ("Gone", "erp"))  # only a running case has `gone`
                live = flow(("Vendor", "erp"))
                live["flows"][0]["stages"][0]["cleanup"] = [  # a cleanup's step can be answered
                    {"id": "undo", "name": "Undo", "integration": {"connector": "pdf_letter"}}
                ]
                draft = flow(("Vendor", "erp"), ("Invoice", "books"))
                draft["flows"][0]["stages"][0]["tasks"][1]["integration"]["on_error"] = {"to": "x"}
                return SimpleNamespace(scalars=lambda: iter([old, live, draft]))
            if "insert into" in sql:
                self.rows[(params["f"], params["s"])] = params["a"]
                return None
            if "app.submissions" in sql:
                assert params == {"p": "Rehearsal: %"}
                return [
                    SimpleNamespace(
                        code="MX-1",
                        task_def_key="vendor",
                        form_key="integration:http_post",
                        outcome="done",
                        comment="Rehearsal: nothing sent to 'erp', sample answer",
                        created_at=connections.datetime(2026, 12, 16),
                    )
                ]
            return [
                SimpleNamespace(flow_key=f, step_id=s, answer=a) for (f, s), a in self.rows.items()
            ]

        yield SimpleNamespace(execute=execute)

    begin = connect


def test_the_owner_sets_how_each_connector_step_answers_in_a_rehearsal() -> None:
    ctx = SimpleNamespace(db=Answers())

    def got() -> connections.RehearsalConnectors:
        return asyncio.run(connections.rehearsal_connectors(CLIENT, ctx))

    def answer(step: str, a: str) -> None:
        body = connections.AnswerIn(answer=a)  # type: ignore[arg-type]
        asyncio.run(connections.put_rehearsal_answer(CLIENT, "f", step, body, ctx))

    out = got()
    assert [(s.step_id, s.connector, s.on_error, s.answer) for s in out.steps] == [
        ("gone", "http_post", False, "done"),
        ("invoice", "http_post", True, "done"),
        ("undo", "pdf_letter", False, "done"),
        ("vendor", "http_post", False, "done"),
    ]
    assert [(r.case_code, r.connector) for r in out.runs] == [("MX-1", "http_post")]
    answer("vendor", "stop")
    assert [s.answer for s in got().steps] == ["done", "done", "done", "stop"]
    with pytest.raises(NotFound):
        answer("nope", "refused")
    with pytest.raises(ValueError):
        connections.AnswerIn(answer="maybe")  # type: ignore[arg-type]


def test_a_step_nobody_answered_is_done() -> None:
    async def execute(stmt: Any, params: Any = None) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    conn: Any = SimpleNamespace(execute=execute)
    assert asyncio.run(connections.rehearsal_answer(conn, "f", "vendor")) == "done"
