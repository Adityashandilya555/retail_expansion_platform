"""Sentry (#60) for the api and the worker: errors only, started only when SENTRY_DSN_API is set.

Every event is tagged with the request's `client` and `request_id` (the logs ContextVars) or the
`client` of the log line that raised it; the worker also scopes each provisioning step (`client`,
`step`) and each reconciled client. A request's body, query, cookies and Authorization header never
leave, nor do stack-frame locals. An error that quotes what a person typed is sent as `zm_api.quiet`
writes it, and every string is scrubbed of passwords, tokens and sealed secrets, as in the logs.
"""

import os
from typing import Any

import sentry_sdk
from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint

from zm_api import logs, quiet
from zm_api.secrets import scrub

DROPPED_HEADERS = {"authorization", "cookie"}
ADDRESS = ("url", "http.query", "http.fragment")
"""What a trail's HTTP call says of its address: a stored file's names the file."""


def before_send(event: Event, hint: Hint) -> Event:
    tags = event.setdefault("tags", {})
    found = {
        "client": getattr(hint.get("log_record"), "client", None) or logs.client.get(),
        "request_id": logs.request_id.get(),
    }
    for name, value in found.items():
        if value:
            tags.setdefault(name, value)  # a scope's tag (the worker's) wins
    request = event.get("request", {})
    request.pop("data", None)
    request.pop("cookies", None)
    request.pop("query_string", None)  # what someone searched for
    if "headers" in request:
        request["headers"] = {
            k: v for k, v in request["headers"].items() if k.lower() not in DROPPED_HEADERS
        }
    record = hint.get("log_record")
    exc = (hint.get("exc_info") or (None, None, None))[1]
    said = {type(e).__qualname__: quiet.instead(e) for e in quiet.chain(exc)}  # as Sentry names it
    for value in event.get("exception", {}).get("values", []):
        kind, package = str(value.get("type")), str(value.get("module")).partition(".")[0]
        safe = (
            said.get(kind) if kind in said else quiet.LEFT_OUT if package in quiet.QUOTE else None
        )
        if safe is not None:
            value["value"] = safe
    if record is not None and "logentry" in event:
        event["logentry"] = {"message": quiet.message_of(record)}
    return scrub(event)


def before_breadcrumb(crumb: Breadcrumb, hint: BreadcrumbHint) -> Breadcrumb:
    """What happened before an error goes along with it: log lines and HTTP calls."""
    if (record := hint.get("log_record")) is not None:
        crumb["message"] = quiet.message_of(record)
    crumb["data"] = {k: v for k, v in crumb.get("data", {}).items() if k not in ADDRESS}
    return scrub(crumb)


def init(**options: Any) -> bool:
    """Start the SDK if SENTRY_DSN_API is set; False otherwise. `options` go to sentry_sdk.init
    (tests pass an in-memory transport)."""
    dsn = os.environ.get("SENTRY_DSN_API")
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=os.environ.get("ENVIRONMENT"),
        release=os.environ.get("RAILWAY_GIT_COMMIT_SHA"),
        # send_default_pii stays at its default, off: setting it is deprecated since 2.75
        max_request_body_size="never",
        include_local_variables=False,  # locals hold tokens, DSNs and a client's open secrets
        # no sentry-trace / baggage headers to Operaton, Supabase, Anthropic, Railway or Resend
        trace_propagation_targets=[],
        before_send=before_send,
        before_breadcrumb=before_breadcrumb,
        **options,
    )
    return True
