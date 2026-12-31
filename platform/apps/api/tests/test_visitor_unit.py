"""Issue 673: whose request it is, for the limits per visitor."""

import pytest
from starlette.requests import Request

from zm_api import visitor


def seen(peer: str | None, real: str | None = None) -> str:
    headers = [(b"x-real-ip", real.encode())] if real is not None else []
    client = (peer, 1) if peer else None
    return visitor.address(Request({"type": "http", "headers": headers, "client": client}))


def test_the_address_is_railways_header_only_on_railway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    assert seen("10.0.0.1", "203.0.113.9") == "10.0.0.1"
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "e")
    assert seen("10.0.0.1", "203.0.113.9") == "203.0.113.9"


@pytest.mark.parametrize("real", [None, "", "not an address", "203.0.113.9, 10.0.0.2"])
def test_a_malformed_header_falls_back_to_the_peer(
    monkeypatch: pytest.MonkeyPatch, real: str | None
) -> None:
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "e")
    assert seen("10.0.0.1", real) == "10.0.0.1"


def test_an_ipv6_visitor_is_their_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    assert seen("2001:db8:1:2:3::4") == seen("2001:db8:1:2:9::8") == "2001:db8:1:2::/64"
    assert seen("::ffff:203.0.113.9") == "203.0.113.9"
    assert (seen("testclient"), seen(None)) == ("testclient", "-")
