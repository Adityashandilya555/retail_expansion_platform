"""Sealed client secrets (S1-04): clients.secrets is Fernet-encrypted JSON.

The key is SECRETS_ENCRYPTION_KEY (`Fernet.generate_key()`); losing it loses every client's secrets.
During a key rotation (#58, docs/SECURITY.md) SECRETS_ENCRYPTION_KEY_PREVIOUS still opens what the
old key sealed, until `zm-worker reseal` has moved every row to the new one.
"""

import json
import os
import re
from typing import Any

from cryptography.fernet import Fernet, MultiFernet

# what a log line must never carry: a URL's password (postgresql://user:<pw>@host) and a sealed box
_DSN_PASSWORD = re.compile(r"(://[^:/?#@\s]*:)[^@\s]+@")
_SEALED = re.compile(r"gAAAAA[A-Za-z0-9_-]{20,}=*")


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


def scrub(text: str) -> str:
    """`text` without DSN passwords or sealed boxes: the JSON log formatters' last step."""
    return _SEALED.sub("***", _DSN_PASSWORD.sub(r"\1***@", text))
