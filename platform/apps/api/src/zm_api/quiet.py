"""What may be written of an error (issue 703): never what a person typed, nor the name of a file.

Some errors quote the values they failed on: a database's (SQLAlchemy adds the parameters, Postgres
its DETAIL, "Key (email)=(…) already exists"), a validator's, and httpx's, whose address names a
stored file. Of those only what helps to find the fault is written: the type, SQLSTATE, constraint
and table, or where in the input it was. Any other error keeps its own text. The log formatter
(`zm_api.logs`, the worker's too) and Sentry (`zm_api.sentry`) both write errors through here.
"""

import logging
import traceback
from collections.abc import Iterator, Mapping
from typing import Any

SHOWN = 5  # the places of an input that are named
QUOTE = ("sqlalchemy", "asyncpg", "psycopg", "pydantic_core", "jsonschema", "httpx", "httpx2")
"""The packages whose errors may quote a value: of one we can't look at, no text is written."""
LEFT_OUT = "its text is left out"


def _from(exc: BaseException, *packages: str) -> bool:
    """Whether a class of `exc`'s is one of these packages'."""
    return any(c.__module__.partition(".")[0] in packages for c in type(exc).__mro__)


def _database(exc: BaseException) -> str:
    """The driver's error is SQLAlchemy's `orig`, or the cause of its adapter's."""
    driver = [e for e in (exc, getattr(exc, "orig", None)) if e is not None]
    driver += [e.__cause__ for e in driver if e.__cause__ is not None]

    def of(name: str) -> str | None:
        places = (x for e in driver for x in (e, getattr(e, "diag", None)))  # psycopg's own place
        return next((v for x in places if isinstance(v := getattr(x, name, None), str) and v), None)

    said = [type(driver[-1]).__name__] if driver[-1] is not exc else []
    names = (("SQLSTATE", "sqlstate"), ("constraint", "constraint_name"), ("table", "table_name"))
    said += [f"{label} {value}" for label, name in names if (value := of(name))]
    return ", ".join(said) or LEFT_OUT


def _places(exc: Any) -> str:
    """Of a pydantic error: how many values, and where each is and what is wrong with it by kind."""
    found = exc.errors()
    said = [f"{'.'.join(map(str, e['loc']))} ({e['type']})" for e in found[:SHOWN]]
    more = [f"and {len(found) - SHOWN} more"] if len(found) > SHOWN else []
    return f"{len(found)} invalid: " + ", ".join(said + more)


def instead(exc: BaseException) -> str | None:
    """What to write in place of `exc`'s own text; None when that may be written."""
    # one that never reached a database has no row in it, and why it didn't is what we need
    if _from(exc, "psycopg") and type(exc).__name__ == "OperationalError":
        return None if getattr(exc, "sqlstate", None) is None else _database(exc)
    if _from(exc, "asyncpg", "psycopg") or hasattr(exc, "orig") or _adapted(exc):
        return _database(exc)
    if _from(exc, "pydantic_core", "fastapi") and hasattr(exc, "errors"):
        return _places(exc)
    if _from(exc, "pydantic_core"):  # of writing a model out: it has no places, only a text
        return LEFT_OUT
    if _from(exc, "jsonschema"):
        return f"{getattr(exc, 'validator', None)} at {getattr(exc, 'json_path', '$')}"
    if _from(exc, "httpx", "httpx2") and hasattr(exc, "response"):
        asked = exc.request  # type: ignore[attr-defined]
        return f"{asked.method} {asked.url.host} answered {exc.response.status_code}"
    return None


def _adapted(exc: BaseException) -> bool:
    """SQLAlchemy's own copy of a driver's error. Its other errors (a pool that is full, no row
    found) hold no value."""
    return type(exc).__module__.startswith("sqlalchemy.dialects")


def text_of(exc: BaseException) -> str:
    """`str(exc)`, or what may be written of it."""
    said = instead(exc)
    return str(exc) if said is None else said


def named(exc: BaseException) -> str:
    """The same with its type first, for a line that gives an error and no traceback."""
    said = text_of(exc)
    return f"{type(exc).__name__}: {said}" if said else type(exc).__name__


def message_of(record: logging.LogRecord) -> str:
    """A log line's message, with an error among its arguments written as `named` does: some have
    no text, and the line may come without a traceback."""
    args: Any = record.args
    if isinstance(args, Mapping):
        args = {k: _arg(v) for k, v in args.items()}
    elif args:
        args = tuple(map(_arg, args))
    said = _arg(record.msg)
    message = str(said) % args if args else str(said)
    # asyncio's own of an error nobody waited for: the lines after the first print it whole
    return message.partition("\n")[0] if record.name == "asyncio" else message


class Said(str):
    """Written the same by `%s` and `%r`."""

    __repr__ = str.__str__


def _arg(value: Any) -> Any:
    return Said(named(value)) if isinstance(value, BaseException) else value


def formatted(exc: BaseException) -> str:
    """The traceback of `exc` and of the errors it came from, as Python prints it, with each one's
    text as `text_of` has it."""
    return "".join(_lines(traceback.TracebackException.from_exception(exc, compact=True), exc))


CAUSED = "\nThe above exception was the direct cause of the following exception:\n\n"
DURING = "\nDuring handling of the above exception, another exception occurred:\n\n"


def _lines(te: traceback.TracebackException, exc: BaseException) -> Iterator[str]:
    if te.__cause__ is not None and exc.__cause__ is not None:
        yield from _lines(te.__cause__, exc.__cause__)
        yield CAUSED
    elif te.__context__ is not None and exc.__context__ is not None:
        yield from _lines(te.__context__, exc.__context__)
        yield DURING
    if te.stack:
        yield "Traceback (most recent call last):\n"
        yield from te.stack.format()
    if (said := instead(exc)) is None:
        yield from te.format_exception_only()
    else:  # nor its notes
        yield f"{type(exc).__module__}.{type(exc).__qualname__}: {said}\n"
    if isinstance(exc, BaseExceptionGroup):
        for inner, one in zip(te.exceptions or (), exc.exceptions, strict=False):
            yield from _lines(inner, one)


def chain(exc: BaseException | None) -> Iterator[BaseException]:
    """`exc`, the errors it was raised from or during, and those a group holds."""
    todo, seen = [exc], set[int]()
    while todo:
        if (e := todo.pop()) is None or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        todo += [e.__cause__, e.__context__]
        todo += e.exceptions if isinstance(e, BaseExceptionGroup) else ()
