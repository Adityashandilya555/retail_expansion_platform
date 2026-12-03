"""Sentry (#60) for the api and the worker: errors only, started only when SENTRY_DSN_API is set.

Every event is tagged with the request's `client` and `request_id` (the logs ContextVars) or the
`client` of the log line that raised it; the worker also scopes each provisioning step (`client`,
`step`) and each reconciled client. A request's body, cookies and Authorization header never
leave, nor do stack-frame locals, and every string an event carries is scrubbed of DSN passwords,
tokens and sealed secrets: a `log.exception` sends its raw exception text.
"""

import os
import re
from typing import Any

import sentry_sdk
from sentry_sdk.types import Event, Hint

from zm_api import logs

DROPPED_HEADERS = {"authorization", "cookie"}
# ponytail: own patterns until #58's zm_api.secrets.scrub is on main; then reuse it here
SECRETS = (
    (re.compile(r"(://[^:/?#@\s]*:)[^@\s]+@"), r"\1***@"),  # postgresql://user:<password>@host
    # libpq keywords and auth headers; a pattern to mask, not a credential
    (re.compile(r"(?i)\b(password=|bearer\s+)\S+"), r"\1***"),  # NOSONAR python:S2068
    # Fernet boxes, JWTs, Supabase / Anthropic / Resend keys
    (
        re.compile(r"gAAAAA[\w-]{20,}=*|eyJ[\w-]+\.[\w-]+\.[\w-]*|\b(?:sbp_|sk-ant-|re_)[\w-]{8,}"),
        "***",
    ),
)


def scrub(value: Any) -> Any:
    """`value` with every string in it (dicts and lists walked) cleared of secrets."""
    if isinstance(value, str):
        for pattern, replacement in SECRETS:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(item) for item in value]
    return value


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
    if "headers" in request:
        request["headers"] = {
            k: v for k, v in request["headers"].items() if k.lower() not in DROPPED_HEADERS
        }
    return scrub(event)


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
        **options,
    )
    return True
