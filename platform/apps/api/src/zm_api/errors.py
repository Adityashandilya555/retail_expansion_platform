"""RFC 9457 problem details (#21): every error is `application/problem+json`
`{type, title, status, detail, request_id}`; validation errors add `errors: [{path, message}]`
with JSON Pointer paths (the shape @zm/forms shows under fields, #28).

`Problem` is every route's `default` response in the OpenAPI document, so the generated TS
client types errors from it (and FastAPI's own 422 schema is never emitted). Unknown or other
clients' ids are 404, never 403.
"""

from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from typing import Any

import sentry_sdk
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zm_api.logs import request_id

PROBLEM = "application/problem+json"


class FieldError(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    path: str
    """JSON Pointer to the field, e.g. `/ca_amount`; a draft's are `workflow.json` paths, e.g.
    `flows[0].stages[1].after[0]`."""
    message: str


class EngineMessage(BaseModel):
    """One reason the process engine refused a release's BPMN: owner console only."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    resource: str
    """The deployed file, e.g. `zm_pilot__store_launch__legal.bpmn`."""
    message: str
    elements: list[str]
    """BPMN element ids the message is about, e.g. `ma_note_gw`."""


class ChangedValue(BaseModel):
    """A field someone saved another value of since the form was opened (issue 477)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    field: str
    label: str
    saved: Any
    """The case's value now, and `yours`, the one sent: people by name."""
    yours: Any
    by_name: str | None
    """Who saved it; null when nobody signed in did."""
    at: datetime
    seen: int
    """Sent back as the submit's `seen` of the field, it confirms replacing exactly this value."""
    needs_reason: bool = False
    """A rule reads it, so the submit also says why, in `replace_reason` (issue 644)."""


class Problem(BaseModel):
    """Problem details (RFC 9457), the body of every error response."""

    # every key is always sent, so the generated TS type has no optional fields
    model_config = ConfigDict(
        use_attribute_docstrings=True, json_schema_serialization_defaults_required=True
    )

    type: str = "about:blank"
    title: str
    status: int
    detail: str | None = None
    request_id: str | None = None
    errors: list[FieldError] | None = None
    """One entry per invalid field (422, or a 409 on a taken value); otherwise null."""
    code: str | None = None
    """Why, for a client to act on when the status alone is ambiguous (S3-11), e.g. a 403's
    `preview` or a 503's `storage_not_configured`; null when the status says it all."""
    engine: list[EngineMessage] | None = None
    """Why the process engine refused a Publish, one entry per message; otherwise null."""
    changed: list[ChangedValue] | None = None
    """What a submit would replace unseen (409 `value_changed`); otherwise null."""


RESPONSES: dict[int | str, dict[str, Any]] = {
    "default": {"model": Problem, "description": "Problem details (RFC 9457)"}
}


class ApiError(Exception):
    status = 500

    def __init__(
        self,
        detail: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        errors: list[FieldError] | None = None,
        code: str | None = None,
        engine: list[EngineMessage] | None = None,
        changed: list[ChangedValue] | None = None,
    ) -> None:
        super().__init__(detail)
        self.changed = changed
        self.engine = engine
        self.detail = detail
        self.headers = headers
        self.errors = errors  # e.g. a 409 on one field of a form
        self.code = code  # Problem.code
        self.later: BackgroundTask | None = None
        """What is done once the answer is sent, so nobody can tell from how long it took."""


class BadRequest(ApiError):
    status = 400


class NotFound(ApiError):
    status = 404


class Unauthorized(ApiError):
    status = 401

    def __init__(self, detail: str = "Sign in again") -> None:
        super().__init__(detail, headers={"WWW-Authenticate": "Bearer"})


class Forbidden(ApiError):
    """A valid sign-in for the other surface: an owner on `/app`, a client user on `/owner`."""

    status = 403


class Conflict(ApiError):
    status = 409


class UnprocessableContent(ApiError):
    """A well-formed request about something that can't be processed, e.g. an invalid draft."""

    status = 422


class FormInvalid(UnprocessableContent):
    """Submitted values that fail their form's schema: one entry per field, as @zm/forms shows."""

    def __init__(self, errors: list[FieldError]) -> None:
        super().__init__("Some values are not valid", errors=errors)


class TooManyRequests(ApiError):
    status = 429

    def __init__(self, retry_after: int) -> None:
        super().__init__(
            "Too many attempts, try again shortly", headers={"Retry-After": str(retry_after)}
        )


class ServiceUnavailable(ApiError):
    status = 503


def problem(
    status: int,
    detail: str | None = None,
    headers: dict[str, str] | None = None,
    errors: list[FieldError] | None = None,
    code: str | None = None,
    engine: list[EngineMessage] | None = None,
    changed: list[ChangedValue] | None = None,
) -> JSONResponse:
    body = Problem(
        title=HTTPStatus(status).phrase,
        status=status,
        detail=detail,
        request_id=request_id.get(),
        errors=errors,
        code=code,
        engine=engine,
        changed=changed,
    ).model_dump(mode="json")
    return JSONResponse(body, status_code=status, headers=headers, media_type=PROBLEM)


def _pointer(loc: tuple[int | str, ...]) -> str:
    parts = loc[1:] if loc and loc[0] in {"body", "query", "path", "header", "cookie"} else loc
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


async def _api_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    answer = problem(
        exc.status, exc.detail, exc.headers, exc.errors, exc.code, exc.engine, exc.changed
    )
    answer.background = exc.later
    return answer


async def _busy(request: Request, exc: Exception) -> JSONResponse:
    """No database connection came free in time (#749). SQLAlchemy raises this only while waiting
    for its pool; a database that fails or refuses is another error, and stays a 500."""
    request.state.error = exc  # for the request log line
    return problem(503, "Busy, try again", code="busy")


async def _http_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    return problem(exc.status_code, exc.detail, exc.headers)


async def _validation_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = [FieldError(path=_pointer(tuple(e["loc"])), message=e["msg"]) for e in exc.errors()]
    return problem(422, "Some values are not valid", errors=errors)


class CrashGuard:
    """Turns an unhandled exception into a 500 problem. Sits inside CORSMiddleware, so the
    browser can read the error and its request_id; the exception goes to the request log line."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def track(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, track)
        except Exception as exc:
            scope.setdefault("state", {})["error"] = exc
            sentry_sdk.capture_exception(exc)  # a no-op without SENTRY_DSN_API
            if not started:
                await problem(500, "Something went wrong")(scope, receive, send)


def _problem_media_type(app: FastAPI) -> Callable[[], dict[str, Any]]:
    """FastAPI files declared responses under the route's media type; ours is problem+json."""

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            for item in FastAPI.openapi(app).get("paths", {}).values():
                for operation in item.values():
                    content = operation.get("responses", {}).get("default", {}).get("content", {})
                    if "application/json" in content:
                        content[PROBLEM] = content.pop("application/json")
        assert app.openapi_schema is not None
        return app.openapi_schema

    return openapi


def install(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(PoolTimeout, _busy)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.openapi = _problem_media_type(app)  # type: ignore[method-assign]
