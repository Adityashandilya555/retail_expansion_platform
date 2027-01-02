"""The few S3 calls the copies need (issue 701), signed by hand (AWS Signature Version 4): put, a
long upload in parts, get, a plain delete and a list. A plain delete keeps the older version, and
the copies' user may remove no version: see docs/SECURITY.md."""

import hashlib
import hmac
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

EMPTY = hashlib.sha256(b"").hexdigest()
PART = 64 * 1024 * 1024
"""Bytes of a part; S3 takes 10,000 of them, so a dump may have 640 GB."""
_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


class CopyFailed(Exception):
    """S3 refused or didn't answer: the call and the status, never a key or a name of a file."""


class NotThere(CopyFailed):
    """No such object, or only older versions of it."""


def _quote(text: str, safe: str = "") -> str:
    return quote(text, safe=f"-_.~{safe}")


def signature(
    secret: str,
    region: str,
    method: str,
    path: str,
    query: Mapping[str, str],
    headers: Mapping[str, str],
    payload: str,
    at: str,
) -> tuple[str, str, str]:
    """(scope, the signed header names, the signature). `headers`: lower case, all signed."""
    names = ";".join(sorted(headers))
    canonical = "\n".join(
        [
            method,
            _quote(path, "/"),
            "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query.items())),
            *(f"{k}:{headers[k].strip()}" for k in sorted(headers)),
            "",
            names,
            payload,
        ]
    )
    scope = f"{at[:8]}/{region}/s3/aws4_request"
    text = "\n".join(
        ["AWS4-HMAC-SHA256", at, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = f"AWS4{secret}".encode()
    for part in (at[:8], region, "s3", "aws4_request"):
        key = hmac.digest(key, part.encode(), "sha256")
    return scope, names, hmac.new(key, text.encode(), "sha256").hexdigest()


@dataclass(frozen=True)
class Bucket:
    name: str
    region: str
    access_key: str
    secret_key: str
    http: httpx.AsyncClient

    def _signed(
        self, method: str, key: str, query: Mapping[str, str], data: bytes | None
    ) -> httpx.Request:
        """`data`: None for a request with no body."""
        payload = hashlib.sha256(data).hexdigest() if data else EMPTY
        host = f"{self.name}.s3.{self.region}.amazonaws.com"
        at = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        headers = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": at}
        path = f"/{key}"
        scope, names, sign = signature(
            self.secret_key, self.region, method, path, query, headers, payload, at
        )
        auth = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope},"
            f"SignedHeaders={names},Signature={sign}"
        )
        asked = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query.items()))
        url = httpx.URL(f"https://{host}", raw_path=f"{_quote(path, '/')}?{asked}".encode())
        headers["authorization"] = auth
        return self.http.build_request(method, url, headers=headers, content=data)

    async def _send(
        self,
        op: str,
        method: str,
        key: str = "",
        query: Mapping[str, str] | None = None,
        data: bytes | None = None,
    ) -> httpx.Response:
        request = self._signed(method, key, query or {}, data)
        try:
            answer = await self.http.send(request)
        except httpx.HTTPError as e:
            raise CopyFailed(f"{op}: no answer ({type(e).__name__})") from None
        if answer.is_error:
            raise CopyFailed(f"{op}: answered {answer.status_code}")
        return answer

    async def put(self, key: str, data: bytes) -> None:
        await self._send("put", "PUT", key, data=data)

    async def upload(self, key: str, chunks: AsyncIterator[bytes]) -> int:
        """Everything `chunks` gives, as one object that is there whole or not at all; its size.
        An upload that is cut off is given up, and the bucket's rule clears what was left."""
        parts: list[str] = []
        held, size = bytearray(), 0
        upload: str | None = None

        async def send() -> None:
            nonlocal upload, size
            if upload is None:
                answer = await self._send("upload", "POST", key, {"uploads": ""})
                upload = ET.fromstring(answer.content).findtext(f"{_NS}UploadId") or ""
            number = {"partNumber": str(len(parts) + 1), "uploadId": upload}
            data = bytes(held[:PART])
            del held[:PART]
            done = await self._send("part", "PUT", key, number, data)
            parts.append(done.headers["etag"])
            size += len(data)

        try:
            async for chunk in chunks:
                held += chunk
                while len(held) >= PART:
                    await send()
            if upload is None:
                await self.put(key, bytes(held))
                return len(held)
            if held:
                await send()
            listed = "".join(
                f"<Part><PartNumber>{n}</PartNumber><ETag>{tag}</ETag></Part>"
                for n, tag in enumerate(parts, 1)
            )
            body = f"<CompleteMultipartUpload>{listed}</CompleteMultipartUpload>".encode()
            answer = await self._send("finish", "POST", key, {"uploadId": upload}, body)
            if b"<Error>" in answer.content:  # S3 may answer 200 and fail all the same
                raise CopyFailed("finish: answered 200 with an error")
        except BaseException:
            if upload:
                try:
                    await self._send("give up", "DELETE", key, {"uploadId": upload})
                except CopyFailed:
                    pass
            raise
        return size

    async def delete(self, key: str) -> None:
        await self._send("delete", "DELETE", key)

    async def keys(self, prefix: str) -> AsyncIterator[tuple[str, int]]:
        """Every object under the prefix, with its size."""
        query = {"list-type": "2", "prefix": prefix}
        while True:
            page = ET.fromstring((await self._send("list", "GET", query=query)).content)
            for item in page.iter(f"{_NS}Contents"):
                yield item.findtext(f"{_NS}Key") or "", int(item.findtext(f"{_NS}Size") or 0)
            token = page.findtext(f"{_NS}NextContinuationToken")
            if page.findtext(f"{_NS}IsTruncated") != "true" or not token:
                return
            query = {**query, "continuation-token": token}

    async def older(self, key: str) -> str | None:
        """The newest version of an object that was deleted, while the bucket still keeps it."""
        page = ET.fromstring(
            (await self._send("versions", "GET", query={"versions": "", "prefix": key})).content
        )
        for item in page.iter(f"{_NS}Version"):  # of one key the newest first
            if item.findtext(f"{_NS}Key") == key:
                return item.findtext(f"{_NS}VersionId")
        return None

    @asynccontextmanager
    async def read(
        self, key: str, version: str | None = None
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        request = self._signed("GET", key, {"versionId": version} if version else {}, None)
        try:
            answer = await self.http.send(request, stream=True)
        except httpx.HTTPError as e:
            raise CopyFailed(f"get: no answer ({type(e).__name__})") from None
        try:
            if answer.status_code == 404:
                raise NotThere("get: answered 404")
            if answer.is_error:
                raise CopyFailed(f"get: answered {answer.status_code}")
            yield answer.aiter_bytes()
        finally:
            await answer.aclose()
