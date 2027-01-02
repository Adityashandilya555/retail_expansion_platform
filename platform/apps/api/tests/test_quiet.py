"""Issue 703: neither the log nor Sentry holds what a person typed or the name of their file, and
both still say enough to find the fault."""

import asyncio
import gc
import json
import logging
import sys
import threading
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import jsonschema
import psycopg
import pytest
import respx
import sentry_sdk
from fastapi.exceptions import ResponseValidationError
from pydantic import BaseModel, field_serializer
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, NoResultFound

from zm_api import db_tls, logs, quiet, sentry
from zm_api.secrets import scrub
from zm_api.storage import Storage

from .test_publish import PLATFORM_URL
from .test_sentry import Captured, captured  # noqa: F401 (the fixture)

TYPED = "asha@example.com"
ROW = f"Failing row contains (7, {TYPED}, $argon2id$v=19$hash)."


def line_of(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    return json.loads(logs.JsonFormatter().format(caplog.records[-1]))


class Refused(Exception):
    """As asyncpg's: its text has the DETAIL, its attributes the names."""

    sqlstate, constraint_name, table_name = "23505", "users_email_key", "users"


Refused.__module__ = "asyncpg.exceptions"


def saved() -> None:
    """An error as SQLAlchemy raises it, with the driver's as its cause."""
    detail = f"duplicate key\nDETAIL:  Key (email)=({TYPED}) already exists."
    try:
        raise Refused(detail)
    except Refused as e:
        raise IntegrityError("insert into users values ($1)", {"email": TYPED}, e) from e


def checked() -> None:
    class Form(BaseModel):
        amount: int

    Form.model_validate({"amount": TYPED})


def fits() -> None:
    jsonschema.validate({"amount": TYPED}, {"properties": {"amount": {"type": "number"}}})


def fetched() -> None:
    url = f"https://x.supabase.co/storage/v1/object/files/cases/MX-1/t/lease/{TYPED}.pdf"
    httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()


def written_out() -> None:
    """Pydantic's other errors have no list of places, and may quote a value all the same."""

    class Form(BaseModel):
        amount: str

        @field_serializer("amount")
        def rounded(self, amount: str) -> str:
            raise ValueError(f"not a number: {amount}")

    Form(amount=TYPED).model_dump_json()


def answered() -> None:
    wrong = {"type": "int_parsing", "loc": ("response", "amount"), "msg": "no", "input": TYPED}
    raise ResponseValidationError([wrong])


SAID: list[tuple[Callable[[], None], str]] = [
    (saved, "IntegrityError: Refused, SQLSTATE 23505, constraint users_email_key, table users"),
    (checked, "ValidationError: 1 invalid: amount (int_parsing)"),
    (written_out, "PydanticSerializationError: its text is left out"),
    (answered, "ResponseValidationError: 1 invalid: response.amount (int_parsing)"),
    (fits, "ValidationError: type at $.amount"),
    (fetched, "HTTPStatusError: GET x.supabase.co answered 404"),
]


@pytest.mark.parametrize(("fails", "said"), SAID)
def test_an_error_that_quotes_its_values_is_named_without_them(
    fails: Callable[[], None],
    said: str,
    caplog: pytest.LogCaptureFixture,
    captured: Captured,  # noqa: F811
) -> None:
    log = logging.getLogger("zm_api.test")
    try:
        try:
            fails()
        except Exception as e:
            log.warning("couldn't save: %s", e)
            raise RuntimeError("saving the form failed") from e
    except RuntimeError:
        log.exception("a crash")
    warned, crash = (json.loads(logs.JsonFormatter().format(r)) for r in caplog.records[-2:])
    assert warned["msg"] == f"couldn't save: {said}"
    assert said in crash["exc"]
    # the fault can still be found: where it was, and what came of it
    assert f"in {fails.__name__}" in crash["exc"] and "test_quiet.py" in crash["exc"]
    assert "direct cause" in crash["exc"]
    assert crash["exc"].endswith("RuntimeError: saving the form failed\n")
    [event] = captured.events
    values = {v["type"]: v["value"] for v in event["exception"]["values"]}
    kind, _, what = said.partition(": ")
    assert values[kind] == what and values["RuntimeError"] == "saving the form failed"
    for written in (json.dumps([warned, crash]), json.dumps(event, default=str)):
        assert TYPED not in written


def test_sentry_drops_the_text_of_an_error_it_was_not_given() -> None:
    values = [
        {"type": "Adapter.IntegrityError", "module": "sqlalchemy.dialects.x", "value": TYPED},
        {"type": "KeyError", "module": None, "value": "'flow'"},
    ]
    event: Any = sentry.before_send({"exception": {"values": values}}, {})
    assert [v["value"] for v in event["exception"]["values"]] == [quiet.LEFT_OUT, "'flow'"]


def test_an_error_without_values_keeps_its_own_text() -> None:
    for e in (KeyError("flow"), NoResultFound("No row was found"), httpx.ConnectError("refused")):
        assert quiet.instead(e) is None
    # a database that was never reached: which, and why
    down = psycopg.OperationalError("connection failed: could not translate host name")
    assert quiet.named(down) == f"OperationalError: {down}"


@pytest.mark.parametrize("how", ["%s", "%r"])
def test_an_error_without_a_text_still_has_its_name(
    how: str, caplog: pytest.LogCaptureFixture
) -> None:
    logging.getLogger("zm_api.test").error("step %s failed: " + how, "charge", TimeoutError())
    assert line_of(caplog)["msg"] == "step charge failed: TimeoutError"
    logging.getLogger("zm_api.test").error("step %s failed: " + how, "charge", ValueError("x"))
    assert line_of(caplog)["msg"] == "step charge failed: ValueError: x"


def test_a_thread_and_a_task_nobody_waited_for_are_written_the_same_way(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    before = logging.getLogger().handlers[:]
    logs.configure()

    async def go() -> None:
        async def fails() -> None:
            saved()

        asyncio.create_task(fails())  # noqa: RUF006
        await asyncio.sleep(0.01)
        gc.collect()

    try:
        thread = threading.Thread(target=saved)
        thread.start()
        thread.join()
        asyncio.run(go())
    finally:
        logging.getLogger().handlers[:] = before
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [line["msg"] for line in lines] == [
        "a thread was stopped by an error",
        "Task exception was never retrieved",
    ]
    for line in lines:
        assert "constraint users_email_key" in line["exc"] and TYPED not in json.dumps(line)


def test_a_group_and_an_error_raised_while_handling_one_are_written_too() -> None:
    def text_of(fail: Callable[[], None]) -> str:
        try:
            fail()
        except BaseException as e:
            return quiet.formatted(e)
        raise AssertionError

    def handling() -> None:
        try:
            saved()
        except IntegrityError:
            raise KeyError("then this")  # noqa: B904

    def together() -> None:
        async def go() -> None:
            async with asyncio.TaskGroup() as group:
                group.create_task(asyncio.to_thread(saved))

        asyncio.run(go())

    for said in (text_of(handling), text_of(together)):
        assert "constraint users_email_key" in said and TYPED not in said
    assert "During handling" in text_of(handling) and "KeyError: 'then this'" in text_of(handling)


def test_a_log_line_is_json_whatever_was_masked_in_it(caplog: pytest.LogCaptureFixture) -> None:
    key = "sk-" + "ant-" + uuid.uuid4().hex
    logging.getLogger("zm_api.test").error(
        "host=db password=abc", extra={"error": f"Bearer {key}", "usage": {"in": 3, "k": [key]}}
    )
    line = line_of(caplog)
    assert (line["msg"], line["error"]) == ("host=db password=***", "Bearer ***")
    assert line["usage"] == {"in": 3, "k": ["***"]}


@pytest.mark.parametrize(
    ("said", "written"),
    [
        ("password=abc host=db", "password=*** host=db"),
        ("password='a b\\'c' host=db", "password=*** host=db"),
        ('password="a \\" b" host=db', "password=*** host=db"),
        ("password=abc\\def host=db", "password=*** host=db"),
        ("Authorization: Bearer abc.def", "Authorization: Bearer ***"),
    ],
)
def test_a_password_is_masked_however_it_is_quoted(said: str, written: str) -> None:
    assert scrub(said) == written


@respx.mock
def test_a_file_that_is_uploaded_and_opened_leaves_no_name(
    captured: Captured,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """httpx writes a line of its own for each call, with the whole address."""
    name = "lease-asha-rao.pdf"
    respx.route(host="x.supabase.co").respond(
        200, json={"url": f"/object/upload/sign/files/{name}?token=t", "signedURL": f"/s/{name}"}
    )
    before = logging.getLogger().handlers[:]
    logs.configure("debug")
    try:

        async def go() -> None:
            storage = Storage("https://x.supabase.co", "key", "files", client="pilot")
            await storage.signed_upload(name)
            await storage.signed_download(name, name)
            await storage.aclose()

        asyncio.run(go())
        sentry_sdk.capture_message("later")
    finally:
        logging.getLogger().handlers[:] = before
    written = capsys.readouterr().err
    assert '"op"' in written  # our own line for each call stays
    assert "asha" not in written and "asha" not in json.dumps(captured.events, default=str)
    assert captured.events[-1]["breadcrumbs"]["values"]


def test_a_process_that_an_error_ends_says_so_the_same_way(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    server = logging.getLogger("uvicorn.error")
    server.addHandler(logging.StreamHandler())
    before = logging.getLogger().handlers[:]
    logs.configure()
    try:
        assert server.handlers == [] and server.propagate  # its own would print the error whole
        try:
            saved()
        except IntegrityError:
            sys.excepthook(*sys.exc_info())  # type: ignore[arg-type]
    finally:
        logging.getLogger().handlers[:] = before
    [line] = capsys.readouterr().err.splitlines()
    assert "constraint users_email_key" in json.loads(line)["exc"] and TYPED not in line


@pytest.mark.integration
@pytest.mark.parametrize("breaks", ["unique", "check"])
def test_a_real_postgres_error_holds_no_value(
    breaks: str,
    caplog: pytest.LogCaptureFixture,
    captured: Captured,  # noqa: F811
) -> None:
    """In a table of this connection's own: Postgres's DETAIL has the key, or the whole row."""
    # made here, since a traceback shows the source line it was at
    secret, amount = f"$argon2id${uuid.uuid4().hex}", -uuid.uuid4().int % 10**6 - 10**7

    async def go() -> None:
        engine = db_tls.engine(PLATFORM_URL)
        try:
            async with engine.connect() as conn:
                await conn.execute(
                    text(
                        "create temp table people (email text constraint one_email unique,"
                        " hash text, amount int constraint some_amount check (amount > 0))"
                    )
                )
                insert = text("insert into people values (:e, :h, :a)")
                row = {"e": TYPED, "h": secret, "a": 1}
                if breaks == "unique":
                    await conn.execute(insert, row)
                await conn.execute(insert, row | {"a": 1 if breaks == "unique" else amount})
        finally:
            await engine.dispose()

    try:
        asyncio.run(go())
    except IntegrityError as e:
        cause = e.orig.__cause__ if e.orig else None
        assert TYPED in str(cause)  # it is there to leak
        logging.getLogger("zm_api.test").exception("a save failed")
    [event] = captured.events
    line = line_of(caplog)
    want = ("23505", "one_email") if breaks == "unique" else ("23514", "some_amount")
    for written in (line["exc"], json.dumps(event, default=str)):
        assert all(w in written for w in (*want, "IntegrityError"))
        for value in (TYPED, secret, str(amount)):
            assert value not in written
