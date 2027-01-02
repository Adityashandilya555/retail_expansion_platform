import logging
import os
from urllib.parse import urlsplit


def cors_allowed_origins() -> list[str]:
    """`CORS_ALLOWED_ORIGINS`: comma-separated origins (client app, owner console); empty = none."""
    raw = os.environ.get("CORS_ALLOWED_ORIGINS", "")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"set {name}")
    return value


def jwt_secret() -> str:
    """`JWT_SECRET`: HS256 key for access tokens (#22 issues them, #21 checks them)."""
    return _required("JWT_SECRET")


def jwt_access_ttl_min() -> int:
    """`JWT_ACCESS_TTL_MIN`: access-token lifetime (default 15)."""
    return int(os.environ.get("JWT_ACCESS_TTL_MIN", "15"))


def jwt_refresh_ttl_days() -> int:
    """`JWT_REFRESH_TTL_DAYS`: refresh-token lifetime, renewed on each use (default 14)."""
    return int(os.environ.get("JWT_REFRESH_TTL_DAYS", "14"))


def platform_database_url() -> str:
    """`PLATFORM_DATABASE_URL`: the control-plane database holding the client registry."""
    return _required("PLATFORM_DATABASE_URL")


def owner_second_step() -> bool:
    """Whether owners sign in with a code too (issue 727). `OWNER_SECOND_STEP=off` leaves it out on
    a laptop and in tests; on Railway, which sets its own variable, it can't be left out."""
    return bool(os.environ.get("RAILWAY_ENVIRONMENT_ID")) or (
        os.environ.get("OWNER_SECOND_STEP", "on").lower() != "off"
    )


def try_before_release() -> bool:
    """Whether a live client's change is tried on a copy before it is released (issue 748). On by
    itself on Railway, where a copy can be made; `TRY_BEFORE_RELEASE` says otherwise."""
    there = "on" if os.environ.get("RAILWAY_ENVIRONMENT_ID") else "off"
    return os.environ.get("TRY_BEFORE_RELEASE", there).lower() == "on"


def console_base_url() -> str | None:
    """`CONSOLE_BASE_URL`: the owner console, where `/mcp`'s preview_link points (#179); None while
    it isn't set (no localhost default: that would be a wrong link in a deployed environment)."""
    return os.environ.get("CONSOLE_BASE_URL") or None


def mcp_oauth_issuer() -> str | None:
    """`MCP_OAUTH_ISSUER`: the API's public origin, e.g. https://api.retailexpansion.in, where
    `/mcp`'s OAuth sign-in (S3-06) lives; None while unset (sign-in off: owner tokens only). Only
    https, or http on a loopback host for local work."""
    raw = (os.environ.get("MCP_OAUTH_ISSUER") or "").rstrip("/")
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError:
        raise RuntimeError("MCP_OAUTH_ISSUER must be an https origin") from None
    # the host compared exactly: `http://localhost.evil.com` is not local
    local = parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1"}
    plain = not (parts.query or parts.fragment or parts.username or "\\" in raw)
    if not (parts.scheme == "https" and parts.hostname or local) or not plain:
        raise RuntimeError("MCP_OAUTH_ISSUER must be an https origin")
    return raw


def agent_model() -> str:
    """`AGENT_MODEL`: the admin agent's model (default claude-opus-5-5). The SDK reads
    `ANTHROPIC_API_KEY` itself."""
    return os.environ.get("AGENT_MODEL", "claude-opus-5-5")


def agent_max_tokens_per_conversation() -> int:
    """`AGENT_MAX_TOKENS_PER_CONVERSATION`: the agent's budget per conversation, in tokens read
    fresh or written (default 200000; `zm_api.agent.loop`)."""
    return int(os.environ.get("AGENT_MAX_TOKENS_PER_CONVERSATION", "200000"))


def log_level() -> str:
    return os.environ.get("LOG_LEVEL", "info")


def sandbox_operaton() -> tuple[str, tuple[str, str]] | None:
    """`SANDBOX_OPERATON_URL` (its engine-rest base), `SANDBOX_OPERATON_USER` and
    `SANDBOX_OPERATON_PASSWORD`: the shared engine drafts are tried on (#226); None while any of
    them isn't set, which `next_steps` and Publish then report (#531). Owners read that it isn't
    set up; the log names what a half-set one lacks."""
    found = {n: os.environ.get(f"SANDBOX_OPERATON_{n}") for n in ("URL", "USER", "PASSWORD")}
    url, user, password = found.values()
    if url and user and password:
        return url, (user, password)
    if any(found.values()):
        missing = ", ".join(f"SANDBOX_OPERATON_{n}" for n, v in found.items() if not v)
        logging.getLogger(__name__).warning("sandbox: not used, %s isn't set", missing)
    return None
