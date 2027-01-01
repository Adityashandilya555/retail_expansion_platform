"""The browser e2e suite's people (#57): one user per role it drives, in each local client.

    uv run python scripts/e2e_users.py
    uv run python scripts/e2e_users.py stage qsr rehearsal|live
    uv run python scripts/e2e_users.py link pilot forgot1

scripts/e2e.sh runs it after both clients are registered and published. The users are the
suite's own (`<client>.<role>@e2e.test`), so nobody else's sign-in changes: they are created when
missing, their levels set, and each gets a fresh random password every run, written with the
workspace codes to e2e/.auth/users.json (gitignored, mode 600), where the specs read them. So
does the suite's platform owner (`owner@e2e.test`), who opens the owner console's agent dock and
preview in the design pass (#59). `stage` puts a local client in rehearsal for
rehearsal.spec.ts (#360) and back to live after it: the local clients are registered live. `link`
prints the one-time link the worker would email to a user, for password.spec.ts (issue 711). Needs
PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY, as the API does.
"""

import asyncio
import json
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import text

from zm_api import auth
from zm_api.context import PlatformRegistry, Resolver
from zm_api.secrets import unseal
from zm_api.users import seed_users

DOMAIN = "e2e.test"
OWNER = (f"owner@{DOMAIN}", "E2E Owner")
USERS = Path(__file__).resolve().parents[1] / "e2e/.auth/users.json"
"""Where e2e/tests/support.ts reads the sign-ins: fixed, never a path from outside."""
# client → (slug env var, default slug, role → (department, level, display name))
CLIENTS: dict[str, tuple[str, str, dict[str, tuple[str, int, str]]]] = {
    "pilot": (
        "LOCAL_CLIENT_SLUG",
        "pilot-local",
        {
            "bd1": ("bd", 1, "E2E BD L1"),
            "bd2": ("bd", 2, "E2E BD L2"),
            "legal1": ("legal", 1, "E2E Legal L1"),
            "legal2": ("legal", 2, "E2E Legal L2"),
            "design1": ("design", 1, "E2E Design L1"),
            "design2": ("design", 2, "E2E Design L2"),
            "admin1": ("management", 1, "E2E Management L1"),
            "cadmin1": ("management", 1, "E2E Client Admin"),
            # password.spec.ts gives them another password: no other spec signs in as them
            "forgot1": ("management", 1, "E2E Forgetful"),
        },
    ),
    "qsr": (
        "LOCAL_ISO_CLIENT_SLUG",
        "qsr-local",
        {
            "bd1": ("bd", 1, "E2E BD L1"),
            "bd2": ("bd", 2, "E2E BD L2"),
            "legal1": ("legal", 1, "E2E Legal L1"),
            "legal2": ("legal", 2, "E2E Legal L2"),
            "legal3": ("legal", 3, "E2E Legal L3"),
            "design1": ("design", 1, "E2E Design L1"),
            "design2": ("design", 2, "E2E Design L2"),
            "budget1": ("budget", 1, "E2E Budget L1"),
            "budget2": ("budget", 2, "E2E Budget L2"),
        },
    ),
}

CLIENT_ADMINS = {"cadmin1"}
"""The roles that are the client's admin (`app.users.is_client_admin`): the import (#356, #357)."""


def email(client: str, role: str) -> str:
    return f"{client}.{role}@{DOMAIN}"


async def seed_owner(registry: PlatformRegistry) -> dict[str, str]:
    """The suite's platform owner, created when missing, with a fresh password."""
    email_, name = OWNER
    password = secrets.token_urlsafe(18)
    async with registry.engine().begin() as conn:
        await conn.execute(
            text(
                "insert into platform.owners (email, name, password_hash) values (:e, :n, :h)"
                " on conflict (email) do update set password_hash = excluded.password_hash,"
                " name = excluded.name, status = 'active'"
            ),
            {"e": email_, "n": name, "h": auth.hash_password(password)},
        )
    return {"email": email_, "password": password, "name": name}


async def seed() -> dict[str, dict]:
    """Each client's workspace code and its users' sign-ins, the users created or updated; and
    the owner's."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    found: dict[str, dict] = {}
    try:
        for name, (slug_var, default, roles) in CLIENTS.items():
            slug = os.environ.get(slug_var) or default
            ctx = await resolver.resolve(slug)
            if ctx is None:
                raise SystemExit(f"e2e_users: {slug} isn't registered: run scripts/e2e.sh")
            people = [
                {"email": email(name, r), "name": n, "department": d, "level": lvl}
                for r, (d, lvl, n) in roles.items()
            ]
            await seed_users(ctx, people)  # creates the missing ones, sets levels, mirrors them
            users = {}
            async with ctx.db.begin() as conn:
                for role, (_, _, display) in roles.items():
                    password = secrets.token_urlsafe(18)
                    await conn.execute(
                        text(
                            "update app.users set password_hash = :h, name = :n, status = 'active',"
                            " is_client_admin = :a where email = :e"
                        ),
                        {
                            "h": auth.hash_password(password),
                            "n": display,
                            "a": role in CLIENT_ADMINS,
                            "e": email(name, role),
                        },
                    )
                    users[role] = {
                        "email": email(name, role),
                        "password": password,
                        "name": display,
                    }
            found[name] = {"code": ctx.client.workspace_code, "users": users}
        owner = await seed_owner(registry)
    finally:
        await resolver.aclose()
    return {"clients": found, "owner": owner}


def write(seeded: dict[str, dict]) -> None:
    """The sign-ins to USERS, readable by this user only (created 0600, never wider)."""
    USERS.parent.mkdir(parents=True, exist_ok=True)
    # never through a link; an older, wider file is narrowed before a password is written
    fd = os.open(USERS, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(seeded, f, indent=2)
    os.chmod(USERS, 0o600)
    clients = seeded["clients"]
    roles = sum(len(c["users"]) for c in clients.values())
    print(f"e2e_users: {roles} users in {len(clients)} clients, sign-ins in {USERS}")


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
"""As scripts/local_env.py's: the only control planes whose people this may create or change."""


def refusal(env: dict[str, str] | os._Environ[str]) -> str | None:
    """Why this must not run here, or None: it resets passwords, so only this machine's stack."""
    url = env.get("PLATFORM_DATABASE_URL", "")
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    if host not in LOCAL_HOSTS:
        return "PLATFORM_DATABASE_URL isn't on this machine: e2e users are seeded locally only"
    return None


async def set_stage(client: str, stage: str) -> None:
    """The client's stage, as the owner console reads it. Back to live keeps its rehearsal members
    (the next run's cast reuses them) and whatever sample sites weren't undone."""
    slug_var, default, _ = CLIENTS[client]
    registry = PlatformRegistry()
    try:
        async with registry.engine().begin() as conn:
            await conn.execute(
                text("update platform.clients set stage = :s where slug = :slug"),
                {"s": stage, "slug": os.environ.get(slug_var) or default},
            )
    finally:
        await registry.aclose()


async def link(client: str, role: str) -> str:
    """The path in the email that waits for the worker."""
    slug_var, default, _ = CLIENTS[client]
    resolver = Resolver(PlatformRegistry())
    try:
        ctx = await resolver.resolve(os.environ.get(slug_var) or default)
        if ctx is None:
            raise SystemExit(f"e2e_users: {client} isn't registered: run scripts/e2e.sh")
        async with ctx.db.connect() as conn:
            sealed = await conn.execute(
                text(
                    "select i.sealed from app.invites i join app.users u on u.id = i.user_id"
                    " where u.email = :e"
                ),
                {"e": email(client, role)},
            )
            return "/password/" + unseal(sealed.scalar_one())["token"]
    finally:
        await resolver.aclose()


def main(argv: list[str]) -> int:
    linking = (
        len(argv) == 3 and argv[0] == "link" and argv[2] in CLIENTS.get(argv[1], ("", "", {}))[2]
    )
    staging = len(argv) == 3 and argv[0] == "stage" and argv[1] in CLIENTS
    if argv and not linking and not (staging and argv[2] in ("rehearsal", "live")):
        print(__doc__, file=sys.stderr)
        return 2
    why = refusal(os.environ)
    if why:
        print(f"e2e_users: {why}", file=sys.stderr)
        return 1
    if staging:
        asyncio.run(set_stage(argv[1], argv[2]))
        return 0
    if linking:
        print(asyncio.run(link(argv[1], argv[2])))
        return 0
    write(asyncio.run(seed()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
