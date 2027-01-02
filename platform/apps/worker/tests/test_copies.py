"""The nightly copy of a client's files and database (issue 701), on a pretend S3, Storage and
pg_dump: what is copied, what is deleted, and when nothing is."""

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_worker.copies import box, commands, nightly
from zm_worker.copies.s3 import CopyFailed

ID = uuid.uuid4()
AT = f"files/{ID}/"


class S3:
    def __init__(self, held: dict[str, bytes] | None = None) -> None:
        self.held = dict(held or {})

    async def keys(self, prefix: str) -> AsyncIterator[tuple[str, int]]:
        for key, data in list(self.held.items()):
            if key.startswith(prefix):
                yield key, len(data)

    async def put(self, key: str, data: bytes) -> None:
        self.held[key] = data

    async def delete(self, key: str) -> None:
        del self.held[key]

    async def upload(self, key: str, chunks: AsyncIterator[bytes]) -> int:
        data = b"".join([c async for c in chunks])
        self.held[key] = data
        return len(data)


class Storage:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    @asynccontextmanager
    async def read(self, key: str) -> AsyncIterator[Any]:
        async def chunks() -> AsyncIterator[bytes]:
            yield self.files[key]

        yield SimpleNamespace(chunks=chunks()) if key in self.files else None


def row(key: str, data: bytes, status: str = "confirmed") -> SimpleNamespace:
    return SimpleNamespace(key=key, sha256=hashlib.sha256(data).hexdigest(), status=status)


def client(rows: list[SimpleNamespace], files: dict[str, bytes]) -> Any:
    class Db:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[Any]:
            async def execute(_sql: Any) -> Any:
                return SimpleNamespace(all=lambda: rows)

            yield SimpleNamespace(execute=execute)

    return SimpleNamespace(client=SimpleNamespace(id=ID), db=Db(), storage=Storage(files))


def copy(ctx: Any, to: S3) -> tuple[int, int]:
    return asyncio.run(nightly.copy_files(ctx, to))  # type: ignore[arg-type]


def test_new_files_are_copied_once_and_one_whose_record_is_gone_is_deleted() -> None:
    files = {"cases/1/a": b"a", "cases/1/b": b"b", "start/c": b"c"}
    rows = [row(k, v) for k, v in files.items()] + [row("cases/1/half", b"", "pending")]
    to = S3({AT + "cases/1/a": b"a", AT + "cases/0/old": b"old", "files/other/x": b"x"})
    assert copy(client(rows, files), to) == (2, 1)
    assert {k: v for k, v in to.held.items() if k.startswith(AT)} == {
        AT + k: v for k, v in files.items()
    }
    assert "files/other/x" in to.held
    assert copy(client(rows, files), to) == (0, 0)


def test_a_file_that_isnt_the_one_uploaded_is_not_kept_and_the_others_are() -> None:
    files = {"cases/1/a": b"changed", "cases/1/b": b"b"}
    rows = [row("cases/1/a", b"a"), row("cases/1/b", b"b"), row("cases/1/lost", b"l")]
    to = S3()
    with pytest.raises(CopyFailed, match="2 files weren't copied"):
        copy(client(rows, files), to)
    assert list(to.held) == [AT + "cases/1/b"]


@pytest.mark.parametrize(
    ("held", "gone", "stops"),
    [(100, 20, False), (100, 21, True), (1000, 50, False), (1000, 51, True), (30, 30, True)],
)
def test_the_brake(held: int, gone: int, stops: bool) -> None:
    to = S3({f"{AT}cases/{n}": b"x" for n in range(held)})
    rows = [row(f"cases/{n}", b"x") for n in range(gone, held)]
    new = {"cases/new": b"n"}
    rows.append(row("cases/new", b"n"))
    if not stops:
        assert copy(client(rows, new), to) == (1, gone)
        return
    with pytest.raises(nightly.Braked, match=f"{gone} of {held}"):
        copy(client(rows, new), to)
    assert len(to.held) == held + 1  # nothing deleted, and what is new was copied


def test_a_dump_is_of_one_moment_closed_and_with_its_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    public, private = box.new_pair()
    ran: list[str] = []

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None:
            ran.append("closed")

        async def set_isolation_level(self, level: Any) -> None:
            ran.append(level.name)

        async def set_read_only(self, on: bool) -> None:
            assert on

        async def execute(self, sql: str) -> Any:
            ran.append(sql)

            async def fetchone() -> tuple[Any, ...]:
                return ("snap-1",) if "snapshot" in sql else (7,)

            return SimpleNamespace(fetchone=fetchone)

    async def connect(_dsn: str) -> Conn:
        return Conn()

    async def dump(dsn: str, schemas: Any, snapshot: str) -> AsyncIterator[bytes]:
        assert (dsn, tuple(schemas), snapshot) == ("dsn", ("app", "operaton"), "snap-1")
        assert "closed" not in ran  # the snapshot is there as long as its transaction
        yield b"PGDMP a case's words"

    monkeypatch.setattr(nightly.psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr(nightly, "_dump", dump)
    to = S3()
    told = asyncio.run(
        nightly.copy_database("dsn", ("app", "operaton"), ("app.cases",), to, "x", public)  # type: ignore[arg-type]
    )
    assert ran[0] == "REPEATABLE_READ" and told["rows"] == {"app.cases": 7}
    [dumped] = [v for k, v in to.held.items() if k.endswith(".dump")]
    assert b"a case's words" not in dumped

    async def opened() -> bytes:
        async def one() -> AsyncIterator[bytes]:
            yield dumped

        return b"".join([p async for p in box.open_(one(), private)])

    assert asyncio.run(opened()) == b"PGDMP a case's words"
    [counts] = [json.loads(v) for k, v in to.held.items() if k.endswith(".json")]
    assert counts["rows"] == {"app.cases": 7}


def test_pg_dump_gets_the_password_in_its_environment_and_its_failure_is_told(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dsn = nightly.vault_dsn(
        {"supabase_ref": "ref", "db_password": "p%40w", "pooler_host": "h.test"}
    )
    env = nightly.pg_env(dsn)
    assert env["PGUSER"] == "postgres.ref" and env["PGHOST"] == "h.test"
    with pytest.raises(CopyFailed, match="no owner's password"):
        nightly.vault_dsn({"zm_api_dsn": "x"})
    fake = tmp_path / "pg_dump"
    fake.write_text('#!/bin/sh\necho "$PGUSER $*"\nexit ${PGPORT#543}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")

    async def dumped(port: int) -> bytes:
        url = f"postgresql://u:secret@localhost:{port}/d"
        return b"".join([c async for c in nightly._dump(url, ["app"], "s1")])

    said = asyncio.run(dumped(5430)).decode()
    assert said.startswith("u --format=custom") and "--snapshot=s1 --schema=app" in said
    assert "secret" not in said
    with pytest.raises(CopyFailed, match="stopped with 2"):
        asyncio.run(dumped(5432))


def test_nothing_is_made_until_all_of_it_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    import zm_worker.__main__ as worker_main

    for name in (*worker_main.RECONCILE_ENV, *nightly.ENV):
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("BACKUP_PUBLIC_KEY")
    assert nightly.missing() == ["BACKUP_PUBLIC_KEY"]
    assert worker_main.start_copies(threading.Event()) is None
    monkeypatch.setenv("BACKUP_PUBLIC_KEY", "x")
    stop = threading.Event()
    stop.set()
    thread = worker_main.start_copies(stop)
    assert thread is not None and thread.name == "copies"


def test_a_new_key_never_takes_the_place_of_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "private.pem"
    commands.main("copy-key", ["--out", str(out)])
    assert "BEGIN PUBLIC KEY" in capsys.readouterr().out
    assert out.stat().st_mode & 0o777 == 0o600 and "PRIVATE KEY" in out.read_text()
    with pytest.raises(FileExistsError):
        commands.main("copy-key", ["--out", str(out)])


def test_the_files_of_a_client_that_was_deleted_leave_the_copy_and_nobody_elses() -> None:
    class Platform:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[Any]:
            async def execute(_sql: Any) -> Any:
                return SimpleNamespace(scalars=lambda: [ID])

            yield SimpleNamespace(execute=execute)

    to = S3({AT + "cases/1/a": b"a", f"deleted-cases/{ID}": b"l", "files/other/x": b"x",
             f"databases/{ID}/2027-01-02.dump": b"d"})  # fmt: skip
    assert asyncio.run(nightly.retire(Platform(), to)) == 2  # type: ignore[arg-type]
    assert set(to.held) == {"files/other/x", f"databases/{ID}/2027-01-02.dump"}
    assert asyncio.run(nightly.retire(Platform(), to)) == 0  # type: ignore[arg-type]
