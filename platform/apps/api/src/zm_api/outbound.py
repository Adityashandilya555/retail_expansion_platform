"""One request to a client's connection (#245): a connector step's (`zm_worker.connectors`) or the
owner's test of it (`zm_api.connections`, issue 533). Both go through here, so there is one guard.

It sends only to a URL a platform owner set in the console (`app.connections`): that list is the
client's allow-list, since nothing in a workflow or a form can name a host. The name is resolved
here, a private, loopback or link-local address is refused before any request, and the request goes
to the address that was checked (so a second lookup can't answer differently), with the certificate
still checked against the name. No redirect is followed.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import socket
import time
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from zm_api import hooks

TIMEOUT_S = 25
"""A whole request, the name's lookup included."""
MAX_ANSWER = 1_000_000
TRY_AGAIN = {408, 425, 429}


class _Unsent(Exception):
    def __init__(self, why: str, host: str = "") -> None:
        super().__init__(f"{host} {why}".strip())
        self.why = why
        """Without the host, for those who may not read where a connection leads."""


class Refused(_Unsent):
    """The request can't be made or its answer used: trying again would change nothing."""


class Busy(_Unsent):
    """The other side can't answer now: try again. Its text is shown to client admins."""


def url_problem(url: str) -> str | None:
    """Why the URL can't be a connection's: only https to a named host, no password in it. Where
    the name leads is checked at each request (`address_of`)."""
    try:
        at = urlsplit(url)
        host, _ = at.hostname, at.port
    except ValueError:
        return "That isn't a URL"
    if at.scheme != "https" or not host or "." not in host:
        return "The URL must start with https:// and name a host"
    if at.username or at.password:
        return "Put the secret in the secret field, not in the URL"
    return None


async def address_of(host: str, port: int) -> str:
    """The public IPv4 address the host's name leads to; `Refused` when any of them isn't public.
    ponytail: IPv4 only, as the platform's own network is; add IPv6 when an endpoint has nothing
    else."""
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise Busy("can't be found", host) from e
    addresses = [str(info[4][0]) for info in found]
    for a in addresses:
        ip = ipaddress.ip_address(a)
        if not ip.is_global or ip.is_multicast:
            raise Refused("isn't a public address: nothing was sent", host)
    return addresses[0]


def signed(connection: Mapping[str, Any], delivery: str, body: bytes) -> dict[str, str]:
    """The headers that prove it is us, in the form `zm_api.hooks.authentic` checks."""
    secret = str(connection["secret"])
    if connection["kind"] == "bearer":
        return {"authorization": f"Bearer {secret}", hooks.DELIVERY: delivery}
    stamp = str(int(time.time()))
    content = hooks.signed_content(stamp, delivery, body)
    return {
        hooks.TIMESTAMP: stamp,
        hooks.DELIVERY: delivery,
        hooks.SIGNATURE: "sha256=" + hmac.new(secret.encode(), content, hashlib.sha256).hexdigest(),
    }


async def send(
    method: Literal["POST", "HEAD"], connection: Mapping[str, Any], body: bytes, delivery: str
) -> tuple[int, bytes]:
    """The status and body of the endpoint's answer, read up to `MAX_ANSWER`."""
    url = httpx.URL(connection["url"])
    if problem := url_problem(str(url)):
        raise Refused(problem)
    try:
        async with asyncio.timeout(TIMEOUT_S):
            address = await address_of(url.host, url.port or 443)
            headers = {"host": url.netloc.decode(), **signed(connection, delivery, body)}
            if body:
                headers["content-type"] = "application/json"
            # the client only builds the request: its own `send` logs the whole URL (and tells
            # Sentry), whose query may hold a key
            request = httpx.AsyncClient(trust_env=False).build_request(
                method,
                url.copy_with(host=address),
                content=body,
                headers=headers,
                timeout=TIMEOUT_S,
                extensions={"sni_hostname": url.host},
            )
            async with httpx.AsyncHTTPTransport(trust_env=False) as wire:
                answer = await wire.handle_async_request(request)
                try:
                    read = bytearray()
                    async for chunk in answer.aiter_bytes():
                        read += chunk
                        if len(read) > MAX_ANSWER:
                            raise Refused("answered with more than 1 MB", url.host)
                    return answer.status_code, bytes(read)
                finally:
                    await answer.aclose()
    except (httpx.HTTPError, TimeoutError) as e:
        raise Busy(f"didn't answer ({type(e).__name__})", url.host) from e
