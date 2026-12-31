"""Sealed client secrets (S1-04): clients.secrets is Fernet-encrypted JSON.

The key is SECRETS_ENCRYPTION_KEY (`Fernet.generate_key()`); losing it loses every client's secrets.
During a key rotation (#58, docs/SECURITY.md) SECRETS_ENCRYPTION_KEY_PREVIOUS still opens what the
old key sealed, until `zm-worker reseal` has moved every row to the new one.
"""

import json
import os
import re
from collections.abc import Iterator, Mapping
from typing import Any
from urllib.parse import unquote, urlsplit

from cryptography.fernet import Fernet, MultiFernet

# what a log line must never carry: a URL's password (postgresql://user:<pw>@host) and a sealed box
_DSN_PASSWORD = re.compile(r"(://[^:/?#@\s]*:)[^@\s]+@")
_SEALED = re.compile(r"gAAAAA[A-Za-z0-9_-]{20,}=*")
# libpq keywords and auth headers; a pattern to mask, not a credential
_AFTER = re.compile(  # a quoted value with what is escaped in it, else up to a space or quote
    r"(?i)\b(password=|bearer\s+)"  # NOSONAR python:S2068
    r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|[^\s"']+)"""
)
# JWTs, Supabase / Anthropic / Resend keys
_KEYS = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]*|\b(?:sbp_|sk-ant-|re_)[\w-]{8,}")


def _fernet() -> MultiFernet:
    """Seals with SECRETS_ENCRYPTION_KEY; opens with it or SECRETS_ENCRYPTION_KEY_PREVIOUS."""
    key = os.environ.get("SECRETS_ENCRYPTION_KEY")
    if not key:
        raise RuntimeError("set SECRETS_ENCRYPTION_KEY")
    previous = os.environ.get("SECRETS_ENCRYPTION_KEY_PREVIOUS")
    return MultiFernet([Fernet(k) for k in (key, previous) if k])


def seal(data: dict[str, Any]) -> bytes:
    return _fernet().encrypt(json.dumps(data).encode())


def unseal(token: bytes) -> dict[str, Any]:
    """Raises cryptography.fernet.InvalidToken for a wrong key or tampered bytes."""
    return json.loads(_fernet().decrypt(token))


def rotate(token: bytes) -> bytes:
    """The same secrets sealed with SECRETS_ENCRYPTION_KEY (`zm-worker reseal`); InvalidToken if
    neither key opens it."""
    return _fernet().rotate(token)


def scrub(value: Any) -> Any:
    """`value` with every string in it, however deep, without passwords, keys, tokens or sealed
    boxes: the last step of the JSON log and of Sentry. Anything that isn't plain data is written
    as text first."""
    if isinstance(value, dict):
        return {str(k): scrub(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [scrub(v) for v in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    text = _SEALED.sub("***", _DSN_PASSWORD.sub(r"\1***@", str(value)))
    return _KEYS.sub("***", _AFTER.sub(r"\1***", text))


# what `cleaned` also takes out: an error text may quote a vendor's answer or a driver's settings
_URL_WITH_LOGIN = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/@'\"]*@\S*", re.I)
_DATABASE_URL = re.compile(r"\b(?:postgres(?:ql)?(?:\+\w+)?|jdbc:\w+)://\S+", re.I)
_BEARER = re.compile(r"\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.I)
_NAMED = re.compile(
    r"([\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|service_role|authorization)"
    r"[\w-]*[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)",
    re.I,
)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_PREFIXED = re.compile(
    r"\b(?:sbp|sb_secret|sb_publishable|sk|rk|pk|re|zmpat|zmcat|ghp)_\w[\w-]{7,}"
)
_LONG = re.compile(r"[A-Za-z0-9+=]{21,}")  # no hyphens: a uuid or a client's service name stays
_READABLE = {"supabase_ref", "pooler_host", "project_name"}
"""Sealed beside the secrets, and useful in an error (as `zm_worker.provision.runner`)."""


def _sealed_values(box: Mapping[str, Any]) -> Iterator[str]:
    for key, value in box.items():
        if key in _READABLE or not isinstance(value, str) or len(value) < 8:
            continue
        yield value
        if "://" in value and (found := urlsplit(value).password):  # a DSN's password alone
            yield from (found, unquote(found))


def _opaque(match: re.Match[str]) -> str:
    """A long run mixing letters and digits reads as a key; a plain name stays."""
    run = match[0]
    return "***" if re.search(r"\d", run) and re.search(r"[A-Za-z]", run) else run


def cleaned(text: str, box: Mapping[str, Any] | None = None) -> str:
    """`text` for a reader outside the console (an assistant, issue 559): no password, key, token
    or connection string. Takes out the values of `box` (the client's opened secrets) first, then
    whatever looks like one: better a missing word than a leaked one."""
    for value in sorted(_sealed_values(box or {}), key=len, reverse=True):
        text = text.replace(value, "***")
    text = _SEALED.sub("***", text)
    for whole in (_DATABASE_URL, _URL_WITH_LOGIN):
        text = whole.sub("(connection string removed)", text)
    text = _NAMED.sub(r"\1***", _BEARER.sub(r"\1 ***", text))
    return _LONG.sub(_opaque, _PREFIXED.sub("***", _JWT.sub("***", text)))
