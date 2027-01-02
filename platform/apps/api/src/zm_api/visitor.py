"""Whose request it is, for the limits per visitor (issue 673)."""

import os
from ipaddress import IPv6Address, ip_address, ip_network

from starlette.requests import Request


def address(request: Request) -> str:
    """The visitor's address. On Railway `X-Real-IP`, which its docs name as the client's address
    (docs.railway.com, "Specs & Limits", read 2026-12-28); elsewhere anyone could send that
    header, so the peer's. An IPv6 visitor is their /64: a network hands out no smaller block."""
    found = request.client.host if request.client else "-"
    if os.environ.get("RAILWAY_ENVIRONMENT_ID"):  # Railway sets it in every deployment
        found = request.headers.get("x-real-ip", "").strip() or found
        try:
            ip_address(found)
        except ValueError:
            found = request.client.host if request.client else "-"
    try:
        ip = ip_address(found)
    except ValueError:
        return found
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ip_network((int(ip), 64), strict=False))
    return str(ip)
