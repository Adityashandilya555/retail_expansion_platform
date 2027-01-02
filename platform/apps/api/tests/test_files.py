"""Files (#51, S2-10) without the stack: keys, slot rules, magic bytes, the Storage wrapper
(faked with `httpx.MockTransport`), the document-key check of submit and start, confirm's
reject path, and the routes' guards. The real signed upload, confirm and download run in
test_files_integration.py (`-m integration`)."""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from zm_api import cases, files, handovers, missing_details, people, secrets, tasks
from zm_api import storage as storage_module
from zm_api.context import Resolver, open_context
from zm_api.errors import Conflict, FormInvalid, NotFound, UnprocessableContent
from zm_api.main import create_app
from zm_api.registry import Client
from zm_api.storage import Storage, StorageError

from .conftest import bearer, lock_free, token
from .test_tasks_unit import FakeRegistry, form, matrix_retail

PDF = b"%PDF-1.7\n" + b"x" * 100
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 100
JPG = b"\xff\xd8\xff\xe0" + b"x" * 100
EXE = b"MZ\x90\x00" + b"x" * 100  # a Windows program renamed .pdf
NOC = {"accept": ["pdf"], "max_mb": 25, "keep_versions": True}  # Fire NOC (qsr)


# --- keys and rules --------------------------------------------------------------------------


def test_a_file_name_becomes_a_safe_key_part_that_keeps_its_extension() -> None:
    assert files.safe_name("Fire NOC (final).pdf") == "Fire-NOC-final-.pdf"
    assert files.safe_name("résumé.PDF") == "r-sum-.PDF"
    assert files.safe_name("../../etc/passwd") == "etc-passwd"
    assert files.safe_name("...") == "file"
    long = files.safe_name("a" * 300 + ".pdf")
    assert len(long) == 100 and long.endswith(".pdf")


def test_the_rule_takes_accepted_extensions_within_max_mb() -> None:
    assert files.rule_error(NOC, "noc.pdf", 2 * files.MB) is None
    assert files.rule_error(NOC, "NOC.PDF", 25 * files.MB) is None  # case doesn't matter
    assert files.rule_error(NOC, "noc.pdf", 30 * files.MB) == "The file is larger than 25 MB"
    assert files.rule_error(NOC, "noc.exe", 1) == "Only PDF files go here"
    assert files.rule_error(NOC, "noc", 1) == "Only PDF files go here"
    both = {"accept": ["pdf", "png"], "max_mb": 5}
    assert files.rule_error(both, "plan.jpg", 1) == "Only PDF, PNG files go here"


async def chunks(*parts: bytes):
    for p in parts:
        yield p


def measured(*parts: bytes, limit: int = 10_000) -> files.Measured | None:
    return asyncio.run(files.measure(chunks(*parts), limit))


def test_measuring_a_stream_hashes_it_and_stops_past_the_limit() -> None:
    found = measured(PDF[:3], PDF[3:])
    assert found == files.Measured(len(PDF), hashlib.sha256(PDF).hexdigest(), PDF[:8])
    assert measured(b"x" * 10, b"x", limit=10) is None


def test_magic_bytes_refuse_a_renamed_exe_and_pass_real_files() -> None:
    def error(name: str, data: bytes, kept: str) -> str | None:
        return files.content_error(name, len(data), measured(data), kept)

    assert error("noc.pdf", EXE, "application/pdf") == "This isn't a real PDF file"
    assert error("noc.pdf", PDF, "application/pdf") is None
    assert error("plan.png", PNG, "image/png") is None
    assert error("plan.png", JPG, "image/png") == "This isn't a real PNG file"
    assert error("photo.jpg", JPG, "image/jpeg") is None
    assert error("photo.JPEG", JPG, "image/jpeg") is None
    # other types by name only (S3-D2): they are never served inline
    assert error("sheet.xlsx", EXE, "application/octet-stream") is None
    # the size announced at upload, which passed max_mb, is the size stored
    assert files.content_error("noc.pdf", 10, measured(PDF), "application/pdf") is not None
    assert files.content_error("noc.pdf", len(PDF), None, "application/pdf") is not None


def test_a_real_pdf_kept_as_another_type_is_refused() -> None:
    """Storage serves an object as the type its PUT said: a PDF sent as text/html would render as
    a page on the inline (preview) URL, so it is refused, whatever its first bytes."""
    for kept in ("text/html", "image/svg+xml", "application/octet-stream", ""):
        assert (
            files.content_error("noc.pdf", len(PDF), measured(PDF), kept)
            == "The file wasn't sent as a PDF file; upload it again"
        )
    assert files.content_error("p.png", len(PNG), measured(PNG), "image/jpeg") is not None


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_another_type_is_kept_only_as_octet_stream_or_its_own_type() -> None:
    """A .docx is never served inline by our URLs, but its `download` parameter sits outside the
    signed token: one PUT as text/html or SVG would render on Storage's origin once stripped."""

    def error(name: str, kept: str) -> str | None:
        return files.content_error(name, len(EXE), measured(EXE), kept)

    assert error("sheet.docx", "application/octet-stream") is None
    assert error("sheet.docx", DOCX) is None
    assert error("SHEET.XLSX", files.STORED_TYPES["xlsx"]) is None
    assert error("notes.csv", "application/octet-stream") is None  # unknown: octet-stream only
    for kept in (
        "text/html",
        "image/svg+xml",
        "text/plain",
        "text/csv",
        "application/xhtml+xml",
        "application/xml",
        "text/javascript",
        "application/javascript",
        "application/pdf",  # another extension's own type
        "image/png",
        "",
    ):
        assert error("sheet.docx", kept) == "The file wasn't sent as a DOCX file; upload it again"
        assert error("notes.csv", kept) is not None
    assert error("README", "text/plain") == "The file wasn't sent as a plain file; upload it again"


def test_runnable_types_are_text_html_svg_javascript_and_xml() -> None:
    for kind in ("text/plain", "text/html", "image/svg+xml", "application/javascript"):
        assert files.runnable(kind)
    for kind in ("application/xml", "application/rss+xml", "application/ecmascript"):
        assert files.runnable(kind)
    for kind in ("application/pdf", "image/png", DOCX, files.STORED_TYPES["pptx"], ""):
        assert not files.runnable(kind)
    assert not [t for t in files.STORED_TYPES.values() if files.runnable(t)]


# --- Storage ---------------------------------------------------------------------------------


def signed_token(seconds: int) -> str:
    now = int(time.time())
    return jwt.encode(
        {"url": "x", "iat": now, "exp": now + seconds},
        "storage-jwt-secret-0123456789abcdef0123456789",
    )


class FakeStorage:
    """Supabase Storage's object routes, from memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.types: dict[str, str] = {}
        """The Content-Type each object was PUT with (default: its own, by extension)."""
        self.requests: list[httpx.Request] = []
        self.fail = False

    def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.objects[key] = data
        kind = files.INLINE.get(files.extension(key), ("application/octet-stream", b""))[0]
        self.types[key] = content_type or kind

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            return httpx.Response(500, json={"error": "boom"})
        path = unquote(request.url.path).removeprefix("/storage/v1/object/")
        if request.method == "POST" and path == "list-v2/files":  # no delimiter: every object
            body = json.loads(request.content)
            names = sorted(k for k in self.objects if k.startswith(body["prefix"]))
            start = names.index(body["cursor"]) + 1 if "cursor" in body else 0
            page = names[start : start + body["limit"]]
            more = start + len(page) < len(names)
            entries = [{"name": n, "id": n, "created_at": "2026-11-28T09:30:00.123Z"} for n in page]
            out = {"folders": [], "objects": entries, "hasNext": more}
            return httpx.Response(200, json=out | ({"nextCursor": page[-1]} if more else {}))
        if request.method == "DELETE" and path == "files":  # many at once; missing ones skipped
            keys = json.loads(request.content)["prefixes"]
            gone = [{"name": k} for k in keys if self.objects.pop(k, None) is not None]
            return httpx.Response(200, json=gone)
        route, _, key = path.partition("files/")
        if request.method == "POST" and route == "upload/sign/":
            return httpx.Response(200, json={"url": f"/object/{path}?token={signed_token(7200)}"})
        if request.method == "POST" and route == "sign/":
            ttl = json.loads(request.content)["expiresIn"]
            return httpx.Response(
                200, json={"signedURL": f"/object/{path}?token={signed_token(ttl)}"}
            )
        if key not in self.objects:  # older Storage: 400 with the real code in the body
            return httpx.Response(400, json={"statusCode": "404", "error": "not_found"})
        if request.method == "GET" and route == "authenticated/":
            headers = {"content-type": f"{self.types[key]}; charset=utf-8"}
            return httpx.Response(200, content=self.objects[key], headers=headers)
        if request.method == "DELETE" and route == "":
            del self.objects[key]
            return httpx.Response(200, json={"message": "Successfully deleted"})
        return httpx.Response(405)

    def client(self, **kwargs: Any) -> Storage:
        return Storage(
            "http://kong:8000",
            "service-jwt",
            "files",
            client="pilot-local",
            transport=httpx.MockTransport(self.handler),
            **kwargs,
        )


def test_a_signed_upload_url_is_for_the_browser_and_says_when_it_ends() -> None:
    fake = FakeStorage()
    storage = fake.client(public_url="http://127.0.0.1:54321")
    url, expires = asyncio.run(storage.signed_upload("cases/MX-0001/t/f/1-a b.pdf"))
    assert url.startswith("http://127.0.0.1:54321/storage/v1/object/upload/sign/files/cases/")
    # Storage's default lifetime, a lower bound (hosted projects give 2 h)
    assert 55 < (expires - datetime.now(UTC)).total_seconds() <= 60
    request = fake.requests[0]
    assert str(request.url).startswith("http://kong:8000/storage/v1/object/upload/sign/files/")
    assert request.url.raw_path.endswith(b"/1-a%20b.pdf")
    assert request.headers["apikey"] == "service-jwt"
    assert request.headers["authorization"] == "Bearer service-jwt"


def test_a_signed_download_works_60_seconds_inline_or_as_an_attachment() -> None:
    fake = FakeStorage()
    storage = fake.client()
    url, expires = asyncio.run(storage.signed_download("k/noc.pdf"))
    assert json.loads(fake.requests[0].content) == {"expiresIn": 60}
    assert 55 < (expires - datetime.now(UTC)).total_seconds() <= 60
    assert url.startswith("http://kong:8000/storage/v1/object/sign/files/k/noc.pdf?token=")
    assert "download" not in parse_qs(urlsplit(url).query)
    attached, _ = asyncio.run(storage.signed_download("k/noc.pdf", "Fire NOC.pdf"))
    assert parse_qs(urlsplit(attached).query)["download"] == ["Fire NOC.pdf"]


def test_reading_streams_the_object_and_a_missing_one_is_none() -> None:
    fake = FakeStorage()
    fake.put("k/noc.pdf", PDF, "Application/PDF")
    storage = fake.client()

    async def read(key: str) -> tuple[bytes, str] | None:
        async with storage.read(key) as stored:
            if stored is None:
                return None
            return b"".join([c async for c in stored.chunks]), stored.content_type

    # the type it was stored as, lower case and without parameters
    assert asyncio.run(read("k/noc.pdf")) == (PDF, "application/pdf")
    assert asyncio.run(read("k/never.pdf")) is None
    asyncio.run(storage.delete("k/noc.pdf"))
    asyncio.run(storage.delete("k/noc.pdf"))  # already gone: fine
    assert fake.objects == {}


def test_listing_pages_through_every_object_under_a_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#178: list-v2 without a delimiter, so objects in sub-folders too, a page at a time."""
    fake = FakeStorage()
    keys = [f"cases/MX-000{n}/t/f/{n}-a.pdf" for n in range(5)]
    for key in keys:
        fake.put(key, PDF)
    fake.put("start/store_launch/u/f/1-a.pdf", PDF)
    monkeypatch.setattr(storage_module, "LIST_PAGE", 2)
    listed = asyncio.run(fake.client().list_objects("cases/"))
    assert [k for k, _ in listed] == keys
    assert {t for _, t in listed} == {datetime(2026, 11, 28, 9, 30, 0, 123000, UTC)}
    pages = [json.loads(r.content) for r in fake.requests]
    assert [p.get("cursor") for p in pages] == [None, keys[1], keys[3]]
    assert all(p["limit"] == 2 and p["prefix"] == "cases/" for p in pages)


def test_deleting_many_goes_in_batches_and_counts_what_was_there(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeStorage()
    keys = [f"cases/MX-0001/t/f/{n}-secret.pdf" for n in range(250)]
    for key in keys[:120]:
        fake.put(key, PDF)
    caplog.set_level(logging.DEBUG)
    storage = fake.client()
    assert asyncio.run(storage.delete_many(keys)) == 120
    assert fake.objects == {}
    batches = [json.loads(r.content)["prefixes"] for r in fake.requests]
    assert [len(b) for b in batches] == [100, 100, 50] and sum(batches, []) == keys
    assert asyncio.run(storage.delete_many([])) == 0 and len(fake.requests) == 3
    everything = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "secret" not in everything


def test_a_storage_error_or_silence_is_a_502_and_logs_no_key_or_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeStorage()
    fake.fail = True
    caplog.set_level(logging.INFO, logger="zm_api.storage")
    with pytest.raises(StorageError) as e:
        asyncio.run(fake.client().signed_upload("cases/MX-0001/secret-key.pdf"))
    assert e.value.status == 502

    def silent(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    down = Storage(
        "http://kong:8000", "k", "files", client="x", transport=httpx.MockTransport(silent)
    )
    with pytest.raises(StorageError):
        asyncio.run(down.signed_download("cases/MX-0001/secret-key.pdf"))
    ours = [r for r in caplog.records if r.name == "zm_api.storage"]
    assert [(r.__dict__["op"], r.__dict__["status"]) for r in ours] == [
        ("signed_upload", 500),
        ("signed_download", None),
    ]
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in ours)
    assert "secret-key" not in logged and "kong" not in logged
    # httpx's own request line has the path (this client's key), never the service key
    everything = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "service-jwt" not in everything and "token=" not in everything


def test_signed_urls_are_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    storage = FakeStorage().client()
    upload, _ = asyncio.run(storage.signed_upload("k/a.pdf"))
    download, _ = asyncio.run(storage.signed_download("k/a.pdf", "a.pdf"))
    everything = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    for url in (upload, download):
        assert parse_qs(urlsplit(url).query)["token"][0] not in everything


def test_a_new_style_secret_key_goes_only_in_apikey() -> None:
    fake = FakeStorage()
    storage = Storage(
        "http://kong:8000",
        "sb_secret_x",
        "files",
        client="x",
        transport=httpx.MockTransport(fake.handler),
    )
    asyncio.run(storage.signed_upload("k"))
    assert "authorization" not in fake.requests[0].headers


# --- the client's Storage ----------------------------------------------------------------------


def with_secrets(row: Client, **extra: str) -> Client:
    return replace(row, secrets=secrets.seal({**secrets.unseal(row.secrets or b""), **extra}))


def test_storage_comes_from_the_sealed_key_and_the_project_or_local_url(
    rows: dict[str, Client],
) -> None:
    async def storage_of(row: Client) -> tuple[str, str] | None:
        ctx = open_context(row)
        try:
            s = ctx.storage
            return None if s is None else (str(s.http.base_url), s._public)
        finally:
            await ctx.aclose()

    pilot = rows["pilot-local"]
    assert asyncio.run(storage_of(pilot)) is None  # no key: qsr-local's case (D11)
    cloud = with_secrets(replace(pilot, supabase_ref="abc"), service_role_key="k")
    base = "https://abc.supabase.co/storage/v1"
    assert asyncio.run(storage_of(cloud)) == (f"{base}/", base)
    local = with_secrets(
        pilot,
        service_role_key="k",
        storage_url="http://host.docker.internal:54321",
        storage_public_url="http://127.0.0.1:54321",
    )
    assert asyncio.run(storage_of(local)) == (
        "http://host.docker.internal:54321/storage/v1/",
        "http://127.0.0.1:54321/storage/v1",
    )
    assert asyncio.run(storage_of(with_secrets(pilot, storage_url="http://x"))) is None


# --- submit and start: the document-key check ------------------------------------------------


def dd_form() -> dict[str, Any]:
    return form(matrix_retail(), "legal_dd_checklist")


VALUE = {
    "key": "cases/MX-0001/legal_dd_checklist/dd_report/1-dd.pdf",
    "sha256": "a" * 64,
    "name": "dd.pdf",
}


def test_a_document_value_must_be_a_confirmed_upload_of_that_field() -> None:
    spec = dd_form()
    tasks._validate(spec, {"dd_report": VALUE}, documents={"dd_report": [VALUE]})
    tasks._validate(spec, {})  # an optional slot left empty
    refusals = [
        None,  # never confirmed, or of another case or task: the query found nothing
        {"dd_report": []},
        {"dd_notes": [VALUE]},  # another field's upload
        {"dd_report": [{**VALUE, "sha256": "b" * 64}]},  # not the file confirmed
        {"dd_report": [{**VALUE, "name": "other.pdf"}]},
    ]
    for documents in refusals:
        with pytest.raises(FormInvalid) as e:
            tasks._validate(spec, {"dd_report": VALUE}, documents=documents)
        assert [(x.path, x.message) for x in e.value.errors] == [
            ("/dd_report", "Not a file uploaded to this field")
        ]
    with pytest.raises(FormInvalid) as e:  # the schema's own error comes alone
        tasks._validate(spec, {"dd_report": {**VALUE, "sha256": "short"}}, documents={})
    assert [x.path for x in e.value.errors] == ["/dd_report/sha256"]


def test_only_document_fields_with_a_key_are_looked_up() -> None:
    spec = dd_form()
    assert tasks.document_fields(spec) == ["dd_report"]
    assert tasks._document_keys(spec, {"dd_report": VALUE, "dd_notes": "x"}) == [VALUE["key"]]
    assert tasks._document_keys(spec, {"dd_report": "nope"}) == []


class FakeResult:
    def __init__(self, value: Any = None, rowcount: int = 1) -> None:
        self.value, self.rowcount = value, rowcount

    def one_or_none(self) -> Any:
        return self.value

    def scalar_one(self) -> Any:
        return self.value


class FakeDb:
    """`connect()` / `begin()` whose statements are recorded and answered in turn."""

    def __init__(self, *answers: FakeResult) -> None:
        self.answers, self.statements = list(answers), []
        self.params: list[Any] = []

    @asynccontextmanager
    async def connect(self):
        yield self

    begin = connect

    async def execute(self, statement: Any, params: Any = None) -> FakeResult:
        self.statements.append(" ".join(str(statement).split()))
        self.params.append(params)
        return self.answers.pop(0) if self.answers else FakeResult()


def test_a_start_upload_claimed_by_another_case_first_fails_the_start() -> None:
    db = FakeDb(FakeResult(rowcount=1))
    with pytest.raises(tasks.FileTaken):
        asyncio.run(tasks._claim(db, uuid.uuid4(), ["k1", "k2"], uuid.uuid4()))  # type: ignore[arg-type]
    # claimed files are version 1 of their fields in the new case
    assert db.statements[0].startswith("update app.files set case_id = :c, version = 1")
    asyncio.run(
        tasks._claim(FakeDb(FakeResult(rowcount=2)), uuid.uuid4(), ["a", "b"], uuid.uuid4())
    )  # type: ignore[arg-type]


def test_committing_a_submission_versions_only_the_uploads_it_holds() -> None:
    """An upload gets its version when the submission holding it commits, under the case's row
    lock: one confirmed and then replaced, or never submitted, gets none (it isn't the case's)."""
    db, case_id = FakeDb(), uuid.uuid4()
    values = {"dd_report": VALUE, "dd_notes": "fine", "dd_title_doc": True, "items": [1]}
    asyncio.run(tasks._version_files(db, case_id, values))  # type: ignore[arg-type]
    lock, update = db.statements
    assert lock == "select 1 from app.cases where id = :c for no key update"
    assert update.startswith("update app.files set version = 1 + coalesce((select max(f.version)")
    assert update.endswith("and status = 'confirmed' and version is null")
    empty = FakeDb()
    asyncio.run(tasks._version_files(empty, case_id, {"dd_notes": "x"}))  # type: ignore[arg-type]
    assert empty.statements == []


def test_every_file_of_a_slots_list_gets_a_version() -> None:
    """Issue 221: a slot with file counts holds a list. Left without a version, its files would
    be only their uploader's to open, and the storage sweep would delete them."""
    db, case_id = FakeDb(), uuid.uuid4()
    photos = [{**VALUE, "key": "cases/T-001/t/photos/a.jpg"}, {**VALUE, "key": "b"}]
    asyncio.run(tasks._version_files(db, case_id, {"dd_report": VALUE, "photos": photos}))  # type: ignore[arg-type]
    _, update = db.statements
    assert "where key = any(:k)" in update  # one statement: a list's new files share a version
    assert db.params[1] == {"c": case_id, "k": [VALUE["key"], photos[0]["key"], "b"]}


def test_a_slot_that_takes_a_list_of_files_lists_every_version() -> None:
    def file(field: str, version: int) -> cases.CaseFile:
        return cases.CaseFile(
            uuid.uuid4(),
            field,
            version,
            f"{field}{version}",
            1,
            None,
            uuid.uuid4(),
            None,
            datetime.now(UTC),
        )

    found = [file("photos", 2), file("photos", 1), file("report", 2), file("report", 1)]
    defs = {
        "photos": {"document": {"accept": ["jpg"], "min_files": 2}},
        "report": {"document": {"accept": ["pdf"]}},
    }
    assert [(f.field, f.version) for f in cases.kept_versions(defs, found)] == [
        ("photos", 2),
        ("photos", 1),
        ("report", 2),
    ]
    defs["photos"]["document"]["max_files"] = 1  # one file at most: a single file, as before
    assert len(cases.kept_versions(defs, found)) == 2


# --- confirm ---------------------------------------------------------------------------------


def pending(data: bytes, name: str = "noc.pdf", **changes: Any) -> SimpleNamespace:
    row = {
        "id": uuid.uuid4(),
        "case_id": uuid.uuid4(),
        "field": "fire_noc",
        "key": f"cases/QS-0001/qsr_licences/fire_noc/1-{name}",
        "name": name,
        "size_bytes": len(data),
        "sha256": None,
        "status": "pending",
        "uploaded_by": uuid.uuid4(),
    }
    return SimpleNamespace(**{**row, **changes})


@pytest.fixture
def confirming(monkeypatch: pytest.MonkeyPatch):
    """Confirm `row` (its `_own` lookup answered from it) against a FakeStorage holding `data`,
    with `db` for the writes."""

    def run(
        row: SimpleNamespace,
        data: bytes | None,
        db: FakeDb,
        fake: FakeStorage,
        content_type: str | None = None,
    ) -> Any:
        if data is not None:
            fake.put(row.key, data, content_type)

        async def own(*_: Any) -> SimpleNamespace:
            return row

        monkeypatch.setattr(files, "_own", own)
        ctx = SimpleNamespace(db=db, storage=fake.client())
        return asyncio.run(files.confirm(ctx, row.uploaded_by, row.id))  # type: ignore[arg-type]

    return run


def test_a_renamed_exe_is_deleted_and_rejected_with_the_reason(confirming: Any) -> None:
    row, db, fake = pending(EXE), FakeDb(), FakeStorage()
    with pytest.raises(UnprocessableContent) as e:
        confirming(row, EXE, db, fake)
    assert e.value.status == 422 and e.value.detail == "This isn't a real PDF file"
    assert fake.objects == {}  # deleted
    # only a pending row is rejected: a confirm alongside may have settled it already
    assert db.statements == [REJECT]


REJECT = "update app.files set status = 'rejected' where id = :id and status = 'pending'"


def test_a_pdf_stored_as_html_is_deleted_and_rejected(confirming: Any) -> None:
    row, db, fake = pending(PDF), FakeDb(), FakeStorage()
    with pytest.raises(UnprocessableContent, match="wasn't sent as a PDF"):
        confirming(row, PDF, db, fake, "text/html")
    assert fake.objects == {} and db.statements == [REJECT]


def test_a_docx_stored_as_html_or_svg_is_deleted_and_rejected(confirming: Any) -> None:
    for kind in ("text/html", "image/svg+xml"):
        row, db, fake = pending(EXE, "deed.docx"), FakeDb(), FakeStorage()
        with pytest.raises(UnprocessableContent, match="wasn't sent as a DOCX"):
            confirming(row, EXE, db, fake, kind)
        assert fake.objects == {} and db.statements == [REJECT]
    for kind in (DOCX, "application/octet-stream"):  # its own type, or none in particular
        row, fake = pending(EXE, "deed.docx"), FakeStorage()
        done = SimpleNamespace(**{**row.__dict__, "status": "confirmed", "sha256": "a" * 64})
        value = confirming(row, EXE, FakeDb(FakeResult(done)), fake, kind)
        assert value["name"] == "deed.docx" and fake.objects == {row.key: EXE}


def test_a_file_that_isnt_the_announced_size_is_rejected(confirming: Any) -> None:
    fake, db = FakeStorage(), FakeDb()
    with pytest.raises(UnprocessableContent, match="size announced"):
        confirming(pending(PDF, size_bytes=len(PDF) - 1), PDF, db, fake)
    assert fake.objects == {} and db.statements == [REJECT]


def test_a_confirm_before_the_upload_arrived_is_409_and_stays_pending(confirming: Any) -> None:
    db = FakeDb()
    with pytest.raises(Conflict, match="hasn't arrived yet"):
        confirming(pending(PDF), None, db, FakeStorage())
    assert db.statements == []  # still pending: the same upload can be confirmed once it lands


def test_a_real_pdf_is_confirmed_with_its_stored_type_and_no_version_yet(
    confirming: Any,
) -> None:
    row, fake = pending(PDF), FakeStorage()
    sha = hashlib.sha256(PDF).hexdigest()
    done = SimpleNamespace(**{**row.__dict__, "status": "confirmed", "sha256": sha})
    db = FakeDb(FakeResult(done))
    value = confirming(row, PDF, db, fake)
    assert value == {"key": row.key, "sha256": sha, "name": "noc.pdf"}
    assert fake.objects == {row.key: PDF}  # kept
    (update,) = db.statements
    assert "content_type = :type" in update and "status = 'pending'" in update
    assert "version" not in update  # the submission that holds it gives it one


def test_confirming_again_answers_the_same_value_and_a_rejected_one_is_409(
    confirming: Any,
) -> None:
    sha = hashlib.sha256(PDF).hexdigest()
    done = pending(PDF, status="confirmed", sha256=sha)
    assert confirming(done, None, FakeDb(), FakeStorage())["sha256"] == sha
    with pytest.raises(Conflict):
        confirming(pending(PDF, status="rejected"), None, FakeDb(), FakeStorage())


# --- download --------------------------------------------------------------------------------


def stored(name: str, **changes: Any) -> SimpleNamespace:
    """A confirmed file of a case, as download reads it (with its case's release workflow)."""
    row = {
        "key": f"cases/MX-0001/legal_dd_checklist/dd_report/1-{name}",
        "name": name,
        "field": "dd_report",
        "task_def_key": "legal_dd",
        "attached": False,
        "case_id": uuid.uuid4(),
        "code": "MX-0001",
        "version": 1,
        "uploaded_by": uuid.uuid4(),
        "workflow": matrix_retail(),
        "start_form": None,
        "flow_key": "store_launch",
    }
    return SimpleNamespace(**{**row, **changes})


@pytest.fixture
def downloading(monkeypatch: pytest.MonkeyPatch):
    """`files.download` for Legal L1 on `row`, against a FakeStorage; the signed URL's query."""

    async def legal_l1(_: Any, user_id: uuid.UUID) -> tasks.Person:
        return tasks.Person(user_id, {"legal": 1})

    monkeypatch.setattr(tasks, "person", legal_l1)
    in_scope: dict[str, bool] = {"MX-0001": True}

    async def by_code(_: Any, codes: Any) -> dict[str, Any]:
        return {c: SimpleNamespace(code=c) for c in codes}

    async def visible(_ctx: Any, _user: Any, case: Any, _levels: Any) -> bool:
        return in_scope.get(case.code, False)

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(files.cases, "visible", visible)

    async def no_active(_: Any) -> None:
        return None

    monkeypatch.setattr(tasks.releases, "active_release", no_active)

    async def in_a_draft(_ctx: Any, _user: Any, key: str) -> bool:
        return "saved" in key  # issue 478: the draft of a step this user sees

    monkeypatch.setattr(files.step_drafts, "may_read_file", in_a_draft)

    def run(
        row: SimpleNamespace, user: uuid.UUID, attachment: bool = False, db: Any = None
    ) -> dict[str, list]:
        db = db or FakeDb(FakeResult(row))
        ctx = SimpleNamespace(db=db, storage=FakeStorage().client())
        url, _ = asyncio.run(files.download(ctx, user, uuid.uuid4(), attachment))  # type: ignore[arg-type]
        return parse_qs(urlsplit(url).query)

    return run


def test_a_file_of_a_case_outside_the_users_scope_is_404(downloading: Any) -> None:
    """#56: a case the user's scope doesn't reach has no files for them either."""
    with pytest.raises(NotFound):
        downloading(stored("noc.pdf", code="MX-0002"), uuid.uuid4())


def test_only_a_pdf_png_or_jpg_is_served_inline(downloading: Any) -> None:
    someone = uuid.uuid4()
    assert "download" not in downloading(stored("noc.pdf"), someone)  # the preview
    assert downloading(stored("noc.pdf"), someone, attachment=True)["download"] == ["noc.pdf"]
    assert "download" not in downloading(stored("site.JPG"), someone)
    for name in ("notes.html", "drawing.svg", "sheet.xlsx", "noextension"):
        assert downloading(stored(name), someone)["download"] == [name]


def test_an_upload_nothing_has_committed_is_only_its_uploaders(downloading: Any) -> None:
    """Confirmed but not (yet) in a submission, or a start upload no case has claimed: no version,
    so not the case's document; only the person who uploaded it can open it."""
    mine = stored("draft.pdf", version=None)
    assert "token" in downloading(mine, mine.uploaded_by)
    with pytest.raises(NotFound):
        downloading(mine, uuid.uuid4())
    unclaimed = stored("plan.pdf", version=None, case_id=None, workflow=None)
    assert "token" in downloading(unclaimed, unclaimed.uploaded_by)
    with pytest.raises(NotFound):
        downloading(unclaimed, uuid.uuid4())


def test_an_upload_saved_in_a_draft_is_also_whoevers_sees_the_draft(downloading: Any) -> None:
    """Issue 478: not the case's document yet, but whoever's the step is now can open it."""
    saved = stored("saved.pdf", version=None)
    assert "token" in downloading(saved, uuid.uuid4())
    unclaimed = stored("saved.pdf", version=None, case_id=None, workflow=None)
    with pytest.raises(NotFound):  # a start form's upload is no step's
        downloading(unclaimed, uuid.uuid4())


def test_a_comments_file_downloads_for_anyone_who_sees_the_case(downloading: Any) -> None:
    """#250: a comment's attachment has no version, yet once a comment lists it whoever can see
    the case (the scope check) may open it; a case outside their scope is still 404."""
    note = stored("note.pdf", version=None, task_def_key="comment", attached=True)
    assert "token" in downloading(note, uuid.uuid4())
    other = stored("n.pdf", version=None, task_def_key="comment", attached=True, code="MX-0002")
    with pytest.raises(NotFound):
        downloading(other, uuid.uuid4())


def test_an_unattached_comment_upload_is_only_its_uploaders(downloading: Any) -> None:
    """Uploaded for a comment nobody posted (yet): not the case's, so only the uploader opens it."""
    draft = stored("draft.pdf", version=None, task_def_key="comment", attached=False)
    assert "token" in downloading(draft, draft.uploaded_by)
    with pytest.raises(NotFound):
        downloading(draft, uuid.uuid4())


# --- who opened it (issue 804) ----------------------------------------------------------------


class NotedDb(FakeDb):
    """Answers the file's row first, and `noted` rows for the person's line of the last 5 minutes;
    writing one can fail or hang."""

    def __init__(self, row: Any, noted: int, fault: str = "") -> None:
        super().__init__()
        self.row, self.noted, self.fault = row, noted, fault

    async def execute(self, statement: Any, params: Any = None) -> FakeResult:
        await super().execute(statement, params)
        if "file_opens" not in self.statements[-1]:
            return FakeResult(self.row if len(self.statements) == 1 else None)
        if self.fault == "fails":
            raise RuntimeError("secret-name")
        if self.fault == "hangs":
            await asyncio.sleep(60)
        return FakeResult(rowcount=self.noted)


def test_an_open_is_noted_once_in_five_minutes_as_what_it_was(downloading: Any) -> None:
    someone = uuid.uuid4()
    for name, attachment, already, kind in (
        ("noc.pdf", False, 0, "preview"),
        ("noc.pdf", True, 1, "download"),
        ("sheet.xlsx", False, 0, "download"),  # never served inline
    ):
        db = NotedDb(stored(name), already)
        downloading(stored(name), someone, attachment, db)
        both = zip(db.statements, db.params, strict=True)
        noted = [(s, p) for s, p in both if "file_opens" in s]
        assert [s.split()[0] for s, _ in noted] == ["select", "update", "insert"][: 3 - already]
        assert noted[1][1]["u"] == someone and noted[1][1]["k"] == kind


def test_a_refused_open_or_a_comments_file_leaves_no_line(downloading: Any) -> None:
    refused = NotedDb(stored("noc.pdf", code="MX-0002"), 0)
    with pytest.raises(NotFound):
        downloading(refused.row, uuid.uuid4(), db=refused)
    comment = NotedDb(stored("note.pdf", version=None, task_def_key="comment", attached=True), 0)
    assert "token" in downloading(comment.row, uuid.uuid4(), db=comment)
    assert not [s for s in refused.statements + comment.statements if "file_opens" in s]


@pytest.mark.parametrize(("fault", "error"), [("fails", "RuntimeError"), ("hangs", "TimeoutError")])
def test_a_line_that_cant_be_written_never_keeps_the_file_shut(
    downloading: Any,
    fault: str,
    error: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(files, "NOTE_WITHIN", 0.05)
    with caplog.at_level(logging.WARNING, logger=files.__name__):
        db = NotedDb(stored("noc.pdf"), 0, fault)
        assert "token" in downloading(db.row, uuid.uuid4(), db=db)
    # the error's kind, never its words, which can quote a value
    assert caplog.messages == [f"couldn't note who opened a file: {error}"]


def test_only_a_client_admin_is_told_who_opened_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    who, at, one, two = uuid.uuid4(), datetime(2027, 1, 3, tzinfo=UTC), uuid.uuid4(), uuid.uuid4()
    found = [
        cases.CaseFile(i, "dd_report", v, "dd.pdf", 1, None, who, "Bina", at)
        for v, i in ((2, two), (1, one))
    ]

    async def case_files(*_: Any) -> list[cases.CaseFile]:
        return found

    async def is_client_admin(_: Any, uid: uuid.UUID) -> bool:
        return uid == who

    monkeypatch.setattr(cases, "case_files", case_files)
    monkeypatch.setattr(people, "is_client_admin", is_client_admin)

    class Opens(FakeDb):
        async def execute(self, statement: Any, params: Any = None) -> Any:
            await super().execute(statement, params)
            row = {"file_id": one, "kind": "preview", "opened_at": at}
            return [SimpleNamespace(**row, name=name) for name in ("Asha", None)]

    def listed(uid: uuid.UUID) -> tuple[list[Any], Opens]:
        ctx = SimpleNamespace(db=Opens(), storage=object())
        out = asyncio.run(files.list_case_files("MX-0001", ctx, uid))  # type: ignore[arg-type]
        return [f.opens and [o.name for o in f.opens] for f in out], ctx.db

    opens, db = listed(who)
    assert opens == [[], ["Asha", "Unknown person"]]  # nobody has opened the newest
    assert db.params == [{"ids": [two, one], "n": 50}]
    opens, db = listed(uuid.uuid4())
    assert opens == [None, None] and db.statements == []


# --- routes ----------------------------------------------------------------------------------


def with_storage(row: Client) -> Client:
    return with_secrets(row, service_role_key="k", storage_url="http://storage.test")


def test_a_workspace_without_storage_answers_503(rows: dict[str, Client]) -> None:
    """qsr-local has no Storage (D11): the slot's first calls say files aren't set up."""
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        user = bearer(token(client="qsr-local"))
        body = {"flow": "store_launch", "field": "fire_noc", "name": "a.pdf", "size_bytes": 1}
        for response in (
            http.post("/app/files/upload", json=body, headers=user),
            http.get("/app/cases/QS-0001/files", headers=user),
        ):
            assert response.status_code == 503
            assert response.json()["detail"] == "Files aren't set up for this workspace"
            assert response.json()["code"] == "storage_not_configured"


def test_an_upload_names_a_task_or_a_flow_and_fits_size_limits(rows: dict[str, Client]) -> None:
    rows = {**rows, "pilot-local": with_storage(rows["pilot-local"])}
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        user = bearer(token())
        base = {"field": "dd_report", "name": "dd.pdf", "size_bytes": 1}
        for slot in ({}, {"task_id": "t1", "flow": "store_launch"}):
            response = http.post("/app/files/upload", json={**base, **slot}, headers=user)
            assert response.status_code == 400
            assert response.json()["detail"] == "Send either task_id, flow, case or missing_details"
        empty = {**base, "task_id": "t1", "size_bytes": 0}
        assert http.post("/app/files/upload", json=empty, headers=user).status_code == 422


def test_file_routes_need_a_client_user_and_refuse_previews(rows: dict[str, Client]) -> None:
    """A preview (#42) reads the draft only: file routes aren't in PREVIEW_ROUTES, so 403 (the
    slot says uploads are off in preview)."""
    preview = bearer(
        token("preview", **{"as": {"department": "legal", "level": 1}, "label": "Legal L1"})
    )
    some = uuid.uuid4()
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        for method, path in (
            ("POST", "/app/files/upload"),
            ("POST", f"/app/files/{some}/confirm"),
            ("GET", f"/app/files/{some}/download"),
            ("GET", "/app/cases/MX-0001/files"),
        ):
            assert http.request(method, path).status_code == 401
            refused = http.request(method, path, headers=preview)
            assert refused.status_code == 403
            assert refused.json()["code"] == "preview"  # #185: the slot tells it from other 403s
            owner = bearer(token("owner", client=None))
            assert http.request(method, path, headers=owner).status_code == 403


def test_a_file_id_this_client_doesnt_have_is_404_with_or_without_storage() -> None:
    """Another client's file id (the isolation suite has the real thing): the row is looked up
    first, so it is 404 whatever the workspace's setup."""
    ctx = SimpleNamespace(db=FakeDb(FakeResult(None)), storage=None)
    with pytest.raises(NotFound):
        asyncio.run(files.confirm(ctx, uuid.uuid4(), uuid.uuid4()))  # type: ignore[arg-type]


def test_upload_checks_the_rule_before_anything_is_recorded() -> None:
    slot = files.Slot("store_launch", "qsr_licences", "fire_noc", NOC, uuid.uuid4(), "cases/x")
    db, fake = FakeDb(), FakeStorage()
    ctx = SimpleNamespace(db=db)
    with pytest.raises(UnprocessableContent, match="larger than 25 MB"):
        asyncio.run(files.upload(ctx, fake.client(), uuid.uuid4(), slot, "noc.pdf", 30 * files.MB))  # type: ignore[arg-type]
    assert db.statements == [] and fake.requests == []


def test_an_upload_records_a_pending_row_under_its_key_then_signs_it() -> None:
    case_id, user = uuid.uuid4(), uuid.uuid4()
    slot = files.Slot(
        "store_launch",
        "legal_dd_checklist",
        "dd_report",
        NOC,
        case_id,
        "cases/MX-0001/legal_dd_checklist/dd_report",
    )
    file_id = uuid.uuid4()
    db, fake = FakeDb(FakeResult(), FakeResult(0), FakeResult(file_id)), FakeStorage()
    ctx = SimpleNamespace(db=db)
    upload = files.upload(ctx, fake.client(), user, slot, "DD report.pdf", 2 * files.MB)  # type: ignore[arg-type]
    found = asyncio.run(upload)
    assert found.file_id == file_id
    prefix, _, rest = found.key.rpartition("/")
    assert prefix == "cases/MX-0001/legal_dd_checklist/dd_report"
    assert uuid.UUID(rest[:36]) and rest[36:] == "-DD-report.pdf"
    assert db.statements[2].startswith("insert into app.files")
    assert found.upload_url.startswith("http://kong:8000/storage/v1/object/upload/sign/files/")
    assert "http" not in found.key


DD_SLOT = files.Slot(
    "store_launch",
    "legal_dd_checklist",
    "dd_report",
    NOC,
    uuid.uuid4(),
    "cases/MX-0001/legal_dd_checklist/dd_report",
)


def test_a_user_with_20_unfinished_uploads_cant_start_another() -> None:
    """Each upload starts with a pending row and a signed URL: one user can't pile them up.
    Uploads are counted under a per-user lock, so two at once can't both pass."""
    db, fake = FakeDb(FakeResult(), FakeResult(files.MAX_PENDING)), FakeStorage()
    ctx = SimpleNamespace(db=db)
    with pytest.raises(Conflict) as e:
        asyncio.run(files.upload(ctx, fake.client(), uuid.uuid4(), DD_SLOT, "dd.pdf", 2048))  # type: ignore[arg-type]
    assert e.value.status == 409
    assert e.value.detail == (
        "You have 20 uploads that haven't finished; finish them or try again later"
    )
    lock, count = db.statements
    assert lock.startswith("select pg_advisory_xact_lock(")
    assert count.startswith("select count(*) from app.files where uploaded_by = :u")
    # only uploads whose signed URL may still work count: a failed PUT frees its place in 60 s
    assert files.PENDING_SECONDS == 60
    assert "status = 'pending'" in count and "make_interval(secs => :ttl)" in count
    assert fake.requests == []  # nothing recorded, nothing signed


def test_a_failed_signing_drops_its_pending_row_so_the_user_isnt_locked_out() -> None:
    """#185: no URL went out, so nothing can arrive; left pending, 20 such failures would hold
    the user to the cap."""
    file_id = uuid.uuid4()
    db, fake = FakeDb(FakeResult(), FakeResult(0), FakeResult(file_id)), FakeStorage()
    fake.fail = True
    ctx = SimpleNamespace(db=db)
    with pytest.raises(StorageError) as e:
        asyncio.run(files.upload(ctx, fake.client(), uuid.uuid4(), DD_SLOT, "dd.pdf", 2048))  # type: ignore[arg-type]
    assert e.value.code == "storage_failed"
    assert db.statements[2].startswith("insert into app.files")
    assert db.statements[3] == "delete from app.files where id = :id and status = 'pending'"


def test_a_failed_cleanup_never_hides_the_signings_own_error() -> None:
    """The delete after a failed signing is best effort: if the database fails too, the user
    still gets Storage's 502 `storage_failed`, not a 500."""

    class Flaky(FakeDb):
        async def execute(self, statement: Any, params: Any = None) -> FakeResult:
            if str(statement).startswith("delete"):
                raise OSError("connection reset")
            return await super().execute(statement, params)

    db, fake = Flaky(FakeResult(), FakeResult(0), FakeResult(uuid.uuid4())), FakeStorage()
    fake.fail = True
    with pytest.raises(StorageError) as e:
        asyncio.run(
            files.upload(
                SimpleNamespace(db=db), fake.client(), uuid.uuid4(), DD_SLOT, "dd.pdf", 2048
            )
        )  # type: ignore[arg-type]
    assert e.value.code == "storage_failed"


def test_the_cap_says_why_in_its_code() -> None:
    db = FakeDb(FakeResult(), FakeResult(files.MAX_PENDING))
    with pytest.raises(Conflict) as e:
        asyncio.run(
            files.upload(
                SimpleNamespace(db=db),
                FakeStorage().client(),
                uuid.uuid4(),
                DD_SLOT,
                "dd.pdf",
                2048,
            )
        )  # type: ignore[arg-type]
    assert e.value.code == "too_many_pending"


def test_a_user_below_the_cap_starts_an_upload() -> None:
    file_id = uuid.uuid4()
    db = FakeDb(FakeResult(), FakeResult(files.MAX_PENDING - 1), FakeResult(file_id))
    ctx = SimpleNamespace(db=db)
    upload = files.upload(ctx, FakeStorage().client(), uuid.uuid4(), DD_SLOT, "dd.pdf", 2048)  # type: ignore[arg-type]
    assert asyncio.run(upload).file_id == file_id
    assert db.statements[2].startswith("insert into app.files")


def test_submit_takes_an_uncommitted_upload_only_from_its_uploader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Someone else's upload to the same slot that no submission has committed (no version) is
    not a file the submitter may hand in; a committed version of the case is."""
    seen: dict[str, Any] = {}

    async def no_prior(*_: Any) -> None:
        return None

    async def open_task(*_: Any) -> Any:
        return SimpleNamespace(
            editable=True,
            own_work=False,
            read_only_reason=None,
            form_key="legal_dd_checklist",
            hidden=frozenset(),
            form=dd_form(),
            case=SimpleNamespace(id=uuid.uuid4(), flow="store_launch"),
            task={"id": "t1", "taskDefinitionKey": "legal_dd_checklist"},
            item=SimpleNamespace(item_key=None),
            release=SimpleNamespace(
                workflow=matrix_retail(), forms={"legal_dd_checklist": dd_form()}
            ),
        )

    async def documents(_: Any, keys: list[str], slot: str, params: dict[str, Any]) -> Any:
        seen.update(keys=keys, slot=slot, params=params)
        raise RuntimeError("stop")

    monkeypatch.setattr(tasks, "_submission", no_prior)
    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(missing_details, "refuse_if_missing", no_prior)  # #424: none open
    monkeypatch.setattr(handovers, "landed", no_prior)  # issue 506: none completed late
    monkeypatch.setattr(tasks, "refuse_if_unsaved", no_prior)  # issue 446: none unsaved
    lock_free(monkeypatch)
    monkeypatch.setattr(tasks, "_documents", documents)
    me = uuid.uuid4()
    ctx = SimpleNamespace(db=FakeDb())
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(
            tasks.submit(ctx, me, "t1", {"dd_report": VALUE}, idempotency_key="k")  # type: ignore[arg-type]
        )
    assert seen["keys"] == [VALUE["key"]]
    assert seen["slot"] == (
        "case_id = :c and task_def_key = :t and ((version is not null and (not cast(:each as"
        " boolean) or exists (select 1 from app.submissions b where b.case_id = :c"
        " and b.task_def_key = :t and b.item = :item and b.status = 'committed'"
        " and strpos(cast(b.values -> app.files.field as text), app.files.key) > 0)))"
        " or (version is null and uploaded_by = :u)"
        " or exists (select 1 from app.task_delegations d where d.operaton_task_id = :task"
        " and d.owner = :u and jsonb_path_exists(d.values -> app.files.field,"
        " '$.key ? (@ == $k)', jsonb_build_object('k', app.files.key)))"
        " or exists (select 1 from app.step_drafts s where s.operaton_task_id = :task"
        " and s.ended_at is null and app.files.key = any(s.files)))"
    )
    assert (seen["params"]["u"], seen["params"]["task"]) == (me, "t1")
    assert (seen["params"]["each"], seen["params"]["item"]) == (False, None)


def test_a_submission_holds_its_uploads_under_the_cleanups_lock() -> None:
    """#178: shared, so submits never wait for each other; the storage cleanup takes it
    exclusively. Then each upload must still be there (read in a new snapshot, after the lock)."""
    db = FakeDb(FakeResult(), FakeResult(1))
    with pytest.raises(tasks.FileTaken):
        asyncio.run(tasks._hold(db, ["k1", "k2"]))  # type: ignore[arg-type]
    assert db.statements == [
        "select pg_advisory_xact_lock_shared(hashtext(:k))",
        "select count(*) from app.files where key = any(:k) and status = 'confirmed'",
    ]
    asyncio.run(tasks._hold(FakeDb(FakeResult(), FakeResult(2)), ["a", "b", "a"]))  # type: ignore[arg-type]
    none = FakeDb()
    asyncio.run(tasks._hold(none, []))  # type: ignore[arg-type]
    assert none.statements == []


def test_a_submit_whose_upload_the_cleanup_removed_after_validation_is_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The interleaving #178's cleanup opens: validation read the upload, then the cleanup
    deleted it before the submission was recorded. The submit stops before Operaton completes
    the task (the context has no engine at all), so the case never points at a missing file."""

    async def no_prior(*_: Any) -> None:
        return None

    async def open_task(*_: Any) -> Any:
        return SimpleNamespace(
            editable=True,
            own_work=False,
            read_only_reason=None,
            form_key="legal_dd_checklist",
            hidden=frozenset(),
            form=dd_form(),
            case=SimpleNamespace(id=uuid.uuid4(), flow="store_launch"),
            task={"id": "t1", "taskDefinitionKey": "legal_dd_checklist"},
            item=SimpleNamespace(item_key=None),
            release=SimpleNamespace(
                workflow=matrix_retail(), forms={"legal_dd_checklist": dd_form()}
            ),
        )

    async def documents(*_: Any) -> dict[str, list[dict[str, str]]]:
        return {"dd_report": [VALUE]}  # there when validation looked

    async def nobody(*_: Any) -> None:
        return None

    monkeypatch.setattr(tasks, "_submission", no_prior)
    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(missing_details, "refuse_if_missing", no_prior)  # #424: none open
    monkeypatch.setattr(handovers, "landed", no_prior)  # issue 506: none completed late
    monkeypatch.setattr(tasks, "refuse_if_unsaved", no_prior)  # issue 446: none unsaved
    lock_free(monkeypatch)
    monkeypatch.setattr(tasks, "_documents", documents)
    monkeypatch.setattr(tasks, "people_for", nobody)
    db = FakeDb(FakeResult(), FakeResult(0))  # the lock; then the upload is gone
    with pytest.raises(Conflict) as e:
        asyncio.run(
            tasks.submit(
                SimpleNamespace(db=db),  # type: ignore[arg-type]
                uuid.uuid4(),
                "t1",
                {"dd_report": VALUE},
                idempotency_key="k",
            )
        )
    assert e.value.detail == tasks.FILE_GONE
    assert db.statements[0] == "select pg_advisory_xact_lock_shared(hashtext(:k))"
    assert not any(s.startswith("insert into app.submissions") for s in db.statements)
