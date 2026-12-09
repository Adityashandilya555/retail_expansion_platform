"""A client's private bucket (#51, S2-10) through Supabase's Storage REST API: a signed upload URL,
the object streamed back, a delete, and a signed download URL.

One instance per client (`zm_api.context`), with that project's service key. Only keys go in our
database; signed URLs are made per request and never stored. Each call logs `op`, `status` and
`ms`, never a key or a URL (a signed URL carries its token). An error answer, or none, is a 502.

Routes as in supabase/storage `src/http/routes/object/` (read on GitHub, 2026-11-27):
`POST /object/upload/sign/{bucket}/{key}` → `{url}`, `GET /object/authenticated/{bucket}/{key}`,
`DELETE /object/{bucket}/{key}`, and `POST /object/sign/{bucket}/{key} {expiresIn}` →
`{signedURL}`; the API's own brand assets go up with `POST /object/{bucket}/{key}` (`x-upsert`).
Both URLs are relative to `/storage/v1`. The cleanup job (#178) lists with
`POST /object/list-v2/{bucket} {prefix, limit, cursor}` (no delimiter: every object under the
prefix, `{objects, hasNext, nextCursor}`) and deletes with `DELETE /object/{bucket} {prefixes}`
(the objects it deleted; missing ones are skipped).
"""

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from zm_api.errors import ApiError
from zm_api.logs import request_id

DOWNLOAD_TTL = 60  # seconds a signed download URL works (S2-10)
UPLOAD_TTL = 60
"""Seconds a signed upload URL surely works: Storage sets its lifetime itself
(`UPLOAD_SIGNED_URL_EXPIRATION_TIME`, 60 by default, 2 h on hosted projects); the browser PUTs
at once."""
LIST_PAGE = 1000  # objects per list-v2 call, Storage's own maximum
DELETE_BATCH = 100  # keys per batch delete; Storage takes up to 1000, or a project's lower limit
_log = logging.getLogger("zm_api.storage")

OCTET = "application/octet-stream"
STORED_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "zip": "application/zip",
}
"""The one Content-Type, besides OCTET, that an object of each extension may be stored with
(Storage serves an object as the type its PUT said, #51). An extension not here may only be
stored as OCTET; @zm/forms' FileSlot sends the same (`STORED_TYPES` there)."""
BUCKET_TYPES = sorted({OCTET, *STORED_TYPES.values()})
"""The bucket's `allowed_mime_types`: Storage itself refuses a PUT of any other type."""


class StorageError(ApiError):
    status = 502

    def __init__(self) -> None:
        super().__init__(
            "File storage could not handle the request; try again", code="storage_failed"
        )


def auth_headers(key: str) -> dict[str, str]:
    """A project's service key as Storage takes it: a legacy JWT also as the bearer token, a new
    `sb_secret_` key only in `apikey`."""
    headers = {"apikey": key}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def answer_status(response: httpx.Response) -> int:
    """The status Storage means: older versions answer some errors (a missing object, a duplicate
    bucket, a limit above the project's) with 400 and the real code as `statusCode` in the body."""
    if response.status_code == 400:
        try:
            return int(response.json()["statusCode"])
        except (ValueError, TypeError, KeyError):
            pass
    return response.status_code


@dataclass(frozen=True)
class Stored:
    chunks: AsyncIterator[bytes]
    content_type: str
    """The type Storage keeps for the object and serves it as: whatever the uploader's PUT said,
    lower case, without parameters."""


class Storage:
    def __init__(
        self,
        url: str,
        key: str,
        bucket: str,
        *,
        client: str,
        public_url: str | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """`url` is where the API reaches the project; `public_url`, where the browser does (the
        local stack's differ when the API runs in its container), by default the same."""
        self.bucket, self.client = bucket, client
        self.http = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/storage/v1/",
            headers=auth_headers(key),
            timeout=timeout,
            transport=transport,
        )
        self._public = f"{(public_url or url).rstrip('/')}/storage/v1"

    async def aclose(self) -> None:
        await self.http.aclose()

    def _object(self, route: str, key: str) -> str:
        return f"object/{route}{quote(self.bucket, safe='')}/{quote(key)}"

    @asynccontextmanager
    async def _logged(self, op: str) -> AsyncIterator[dict[str, Any]]:
        """One log line per call; no answer (timeout, unreachable) is a StorageError."""
        start, seen = time.perf_counter(), {}
        try:
            yield seen
        except httpx.HTTPError as exc:
            seen["error"] = type(exc).__name__
            raise StorageError() from None
        finally:
            status = seen.get("status")
            _log.log(
                logging.INFO if status and status < 400 else logging.WARNING,
                "storage",
                extra={
                    "client": self.client,
                    "request_id": request_id.get(),
                    "op": op,
                    "status": status,
                    "ms": round((time.perf_counter() - start) * 1000, 1),
                    "error": seen.get("error"),
                },
            )

    async def _call(
        self, op: str, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any
    ) -> httpx.Response:
        async with self._logged(op) as seen:
            response = await self.http.request(method, path, **kwargs)
            seen["status"] = status = answer_status(response)
            if response.is_error and not (missing_ok and status == 404):
                raise StorageError()
            return response

    async def signed_upload(self, key: str) -> tuple[str, datetime]:
        """A URL the browser PUTs the file to, and a time before which it works."""
        expires = datetime.now(UTC) + timedelta(seconds=UPLOAD_TTL)  # counted from before signing
        response = await self._call("signed_upload", "POST", self._object("upload/sign/", key))
        return self._public + response.json()["url"], expires

    async def signed_download(self, key: str, filename: str | None = None) -> tuple[str, datetime]:
        """A URL serving the object for DOWNLOAD_TTL seconds; with `filename`, as an attachment
        of that name (Storage's `download` parameter), else inline (a preview)."""
        expires = datetime.now(UTC) + timedelta(seconds=DOWNLOAD_TTL)
        response = await self._call(
            "signed_download", "POST", self._object("sign/", key), json={"expiresIn": DOWNLOAD_TTL}
        )
        url = self._public + response.json()["signedURL"]
        if filename is not None:
            url += "&" + urlencode({"download": filename})
        return url, expires

    async def put(self, key: str, data: bytes) -> None:
        """Store bytes the API made itself (S3-39: brand assets), as OCTET, replacing any object
        under the key (brand keys name their content, so a replacement is the same bytes)."""
        headers = {"content-type": OCTET, "x-upsert": "true"}
        await self._call("put", "POST", self._object("", key), content=data, headers=headers)

    async def delete(self, key: str) -> None:
        """Remove an object; one already gone is fine."""
        await self._call("delete", "DELETE", self._object("", key), missing_ok=True)

    async def list_objects(self, prefix: str) -> list[tuple[str, datetime]]:
        """Every object whose key starts with `prefix`, in sub-folders too, with its creation
        time: list-v2 without a delimiter, LIST_PAGE at a time (#178)."""
        path, body = f"object/list-v2/{quote(self.bucket, safe='')}", {"prefix": prefix}
        found: list[tuple[str, datetime]] = []
        while True:
            response = await self._call("list", "POST", path, json={**body, "limit": LIST_PAGE})
            page = response.json()
            found += [(o["name"], datetime.fromisoformat(o["created_at"])) for o in page["objects"]]
            if not page["hasNext"]:
                return found
            body["cursor"] = page["nextCursor"]

    async def delete_many(self, keys: list[str]) -> int:
        """Remove these objects, DELETE_BATCH per call; answers how many there were (#178)."""
        path, deleted = f"object/{quote(self.bucket, safe='')}", 0
        for i in range(0, len(keys), DELETE_BATCH):
            batch = {"prefixes": keys[i : i + DELETE_BATCH]}
            deleted += len((await self._call("delete_many", "DELETE", path, json=batch)).json())
        return deleted

    @asynccontextmanager
    async def read(self, key: str) -> AsyncIterator[Stored | None]:
        """The object, its bytes a chunk at a time (never the whole object in memory); None when
        there is no such object (nothing was uploaded yet)."""
        async with (
            self._logged("read") as seen,
            self.http.stream("GET", self._object("authenticated/", key)) as response,
        ):
            if response.is_error:
                await response.aread()  # an error answer is a short JSON body
            seen["status"] = status = answer_status(response)
            if status == 404:
                yield None
            elif response.is_error:
                raise StorageError()
            else:
                kept = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                yield Stored(response.aiter_bytes(), kept)
