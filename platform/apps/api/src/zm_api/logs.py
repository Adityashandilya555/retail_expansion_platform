"""JSON logs (#21): one line per request with `client`, `request_id`, `route`, `status`, `ms`.

The request id comes from `X-Request-Id` when it is safe to log, else a new one; every response
echoes it. Run uvicorn with `--no-access-log` so the request line stays the only one.
"""

import json
import logging
import re
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from types import TracebackType

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zm_api import quiet
from zm_api.secrets import scrub

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
client: ContextVar[str | None] = ContextVar("client", default=None)

_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_EXTRA = ("method", "route", "status", "ms", "op", "error", "usage")
_log = logging.getLogger("zm_api.request")


class JsonFormatter(logging.Formatter):
    """One JSON object per line; `client` and `request_id` default to the current request's."""

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": quiet.message_of(record),
            "client": getattr(record, "client", client.get()),
            "request_id": getattr(record, "request_id", request_id.get()),
        }
        out.update({k: getattr(record, k) for k in _EXTRA if hasattr(record, k)})
        if record.exc_info and record.exc_info[1] is not None:
            out["exc"] = quiet.formatted(record.exc_info[1])  # nothing a person typed (issue 703)
        return json.dumps(scrub(out))  # no password, key, token or sealed box (#58)


HTTP = ("httpx", "httpx2", "httpcore", "httpcore2")
SERVER = ("uvicorn", "uvicorn.error")


def configure(level: str = "info") -> None:
    """The log of the API and of the worker: every line, a crash's too, through `JsonFormatter`."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level.upper(), handlers=[handler], force=True)
    for name in HTTP:  # they write each call's whole address, which names the file (issue 703)
        logging.getLogger(name).setLevel(logging.WARNING)
    for (
        name
    ) in SERVER:  # it has set up a handler of its own by now, which prints errors as they are
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    sys.excepthook = _stopped
    threading.excepthook = _thread_stopped


def _stopped(kind: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
    """The last line of a process, or of a worker's command, that an error ended."""
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, exc, tb)
        return
    logging.getLogger("zm_api").critical("stopped by an error", exc_info=(kind, exc, tb))


def _thread_stopped(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is None or issubclass(args.exc_type, SystemExit):
        return
    what = (args.exc_type, args.exc_value, args.exc_traceback)
    logging.getLogger("zm_api").error("a thread was stopped by an error", exc_info=what)


class RequestLogMiddleware:
    """Just inside CORS: sets the request id and writes the request's one log line, with the
    traceback of a crash that `zm_api.errors.CrashGuard` turned into a 500."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = Headers(scope=scope).get("x-request-id", "")
        rid = incoming if _SAFE_ID.fullmatch(incoming) else uuid.uuid4().hex
        reset = request_id.set(rid)
        # request.state: ClientContext records the client here, CrashGuard the error
        state = scope.setdefault("state", {})
        status, failure = 500, None
        start = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).append("X-Request-Id", rid)
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as exc:  # only if something outside CrashGuard fails
            failure = exc
            raise
        finally:
            _log.info(
                "request",
                exc_info=failure or state.get("error"),
                extra={
                    "client": state.get("client"),
                    "request_id": rid,
                    "method": scope["method"],
                    "route": getattr(scope.get("route"), "path", None),
                    "status": status,
                    "ms": round((time.perf_counter() - start) * 1000, 1),
                },
            )
            request_id.reset(reset)
