"""Sentry (#60) for the api and the worker: errors only, started only when SENTRY_DSN_API is set.

Every event is tagged with the request's `client` and `request_id` (the logs ContextVars), or with
the `client` and `step` of the log line that raised it (a failed provisioning step). A request's
body, cookies and Authorization header never leave, and neither do stack-frame locals.
"""

import os
from typing import Any

import sentry_sdk
from sentry_sdk.types import Event, Hint

from zm_api import logs

DROPPED_HEADERS = {"authorization", "cookie"}


def before_send(event: Event, hint: Hint) -> Event:
    record = hint.get("log_record")
    tags = {
        "client": getattr(record, "client", None) or logs.client.get(),
        "request_id": logs.request_id.get(),
        "step": getattr(record, "step", None),
    }
    event.setdefault("tags", {}).update({name: value for name, value in tags.items() if value})
    request = event.get("request", {})
    request.pop("data", None)
    request.pop("cookies", None)
    if "headers" in request:
        request["headers"] = {
            k: v for k, v in request["headers"].items() if k.lower() not in DROPPED_HEADERS
        }
    return event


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
        before_send=before_send,
        **options,
    )
    return True
