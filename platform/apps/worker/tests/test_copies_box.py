"""The copies' S3 signatures and their encryption (issue 701)."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from zm_worker.copies import box, commands, s3

SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
AT = "20130524T000000Z"


def test_the_signatures_are_those_of_the_aws_guide() -> None:
    """ "Signature Calculations for the Authorization Header", its GET examples."""
    host = {
        "host": "examplebucket.s3.amazonaws.com", "x-amz-content-sha256": s3.EMPTY,
        "x-amz-date": AT,
    }  # fmt: skip
    got = s3.signature(
        SECRET, "us-east-1", "GET", "/test.txt", {}, {**host, "range": "bytes=0-9"}, s3.EMPTY, AT
    )
    assert got[1] == "host;range;x-amz-content-sha256;x-amz-date"
    assert got[2] == "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    listed = s3.signature(
        SECRET, "us-east-1", "GET", "/", {"max-keys": "2", "prefix": "J"}, host, s3.EMPTY, AT
    )
    assert listed[2] == "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"


async def each(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def whole(chunks: AsyncIterator[bytes]) -> bytes:
    return b"".join([c async for c in chunks])


@pytest.fixture(scope="module")
def pair() -> tuple[str, str]:
    return box.new_pair()


@pytest.mark.parametrize(
    "data", [b"", b"short", b"x" * box.PIECE, b"ab" * box.PIECE], ids=["0", "5", "1M", "2M"]
)
def test_what_is_closed_opens_with_the_private_key_alone(
    pair: tuple[str, str], data: bytes
) -> None:
    public, private = pair
    closed = asyncio.run(whole(box.close(each(data[:7], data[7:]), public.replace("\n", "\\n"))))
    assert data == b"" or data[:64] not in closed
    assert asyncio.run(whole(box.open_(each(closed[:3], closed[3:]), private))) == data


def test_one_that_was_changed_cut_or_closed_for_another_doesnt_open(pair: tuple[str, str]) -> None:
    public, private = pair
    data = b"ab" * box.PIECE
    closed = asyncio.run(whole(box.close(each(data), public)))
    piece = box.PIECE + 16 + 4
    head = len(closed) - 2 * piece
    changed = bytearray(closed)
    changed[-5] ^= 1
    swapped = closed[:head] + closed[head + piece :] + closed[head : head + piece]
    for bad in (bytes(changed), closed[:-1], closed[: head + piece], swapped, b"PK" + closed):
        with pytest.raises(box.CantOpen):
            asyncio.run(whole(box.open_(each(bad), private)))
    with pytest.raises(box.CantOpen, match="another key"):
        asyncio.run(whole(box.open_(each(closed), box.new_pair()[1])))


def bucket(answer: object) -> s3.Bucket:
    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))  # type: ignore[arg-type]
    return s3.Bucket("zm-copies", "ap-southeast-1", "AKIA", SECRET, http)


def test_a_long_upload_goes_in_parts_and_a_failed_one_is_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(s3, "PART", 10)
    seen: list[tuple[str, str, bytes]] = []
    fail = False

    def answer(r: httpx.Request) -> httpx.Response:
        seen.append((r.method, r.url.query.decode(), r.content))
        # a transport that isn't pretend refuses a body of another length than it was told
        assert int(r.headers.get("content-length", 0)) == len(r.content)
        assert len(r.headers.get_list("content-length")) <= 1
        assert r.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA/")
        if r.url.query == b"uploads=":
            ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
            return httpx.Response(200, text=f"<R {ns}><UploadId>u1</UploadId></R>")
        if fail and b"partNumber=2" in r.url.query:
            return httpx.Response(503)
        return httpx.Response(200, headers={"etag": '"e"'})

    size = asyncio.run(bucket(answer).upload("a/b c.dump", each(b"0123456", b"789abcdefghijkl")))
    assert size == 22
    parts = [body for m, q, body in seen if "partNumber" in q]
    assert parts == [b"0123456789", b"abcdefghij", b"kl"]
    assert seen[-1][0] == "POST" and seen[-1][2].count(b"<Part>") == 3
    seen.clear()
    fail = True
    with pytest.raises(s3.CopyFailed, match="part: answered 503"):
        asyncio.run(bucket(answer).upload("a", each(b"x" * 30)))
    assert seen[-1][:2] == ("DELETE", "uploadId=u1")
    seen.clear()
    asyncio.run(bucket(answer).upload("small", each(b"tiny")))
    assert [(m, body) for m, _, body in seen] == [("PUT", b"tiny")]


def test_a_list_goes_on_page_by_page() -> None:
    ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'

    def answer(r: httpx.Request) -> httpx.Response:
        more = "continuation-token" not in r.url.params
        key = "a/1" if more else "a/2 & co"
        item = f"<Contents><Key>{key.replace('&', '&amp;')}</Key><Size>3</Size></Contents>"
        rest = "<IsTruncated>true</IsTruncated><NextContinuationToken>t/=</NextContinuationToken>"
        return httpx.Response(200, text=f"<R {ns}>{item}{rest if more else ''}</R>")

    async def go() -> list[tuple[str, int]]:
        return [x async for x in bucket(answer).keys("a/")]

    assert asyncio.run(go()) == [("a/1", 3), ("a/2 & co", 3)]


def test_a_file_that_left_the_copy_comes_from_its_older_version() -> None:
    ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
    there = True

    def version(key: str, id_: str) -> str:
        return f"<Version><Key>{key}</Key><VersionId>{id_}</VersionId></Version>"

    def answer(r: httpx.Request) -> httpx.Response:
        if "versions" in r.url.params:
            assert r.url.params["prefix"] == "files/a"
            gone = "<DeleteMarker><Key>files/a</Key><VersionId>m</VersionId></DeleteMarker>"
            found = version("files/a", "v2") + version("files/a", "v1") if there else ""
            return httpx.Response(200, text=f"<R {ns}>{gone}{found}{version('files/ab', 'x')}</R>")
        if r.url.params.get("versionId") == "v2":
            return httpx.Response(200, content=b"the file")
        return httpx.Response(404)

    assert asyncio.run(commands._copied(bucket(answer), "files/a")) == b"the file"
    there = False
    with pytest.raises(s3.NotThere):
        asyncio.run(commands._copied(bucket(answer), "files/a"))


def test_the_list_of_deleted_cases_opens_with_the_private_key(
    pair: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    public, private = pair

    async def closed() -> bytes:
        return b"".join([c async for c in box.close(each(b'[{"code": "ST-0001"}]'), public)])

    kept = asyncio.run(closed())
    asked: list[str] = []

    def answer(r: httpx.Request) -> httpx.Response:
        asked.append(r.url.path)
        return httpx.Response(200, content=kept)

    monkeypatch.setattr(commands.nightly, "bucket", lambda _http: bucket(answer))
    for name in commands.nightly.ENV[:4]:
        monkeypatch.setenv(name, "x")
    (key := tmp_path / "private.pem").write_text(private)
    out = tmp_path / "gone.json"
    commands.main("open-copy", ["--id", "7", "--day", "2027-01-02", "--deleted-cases",
                                "--private-key", str(key), "--out", str(out)])  # fmt: skip
    assert out.read_text() == '[{"code": "ST-0001"}]' and asked == ["/deleted-cases/7/2027-01-02"]
