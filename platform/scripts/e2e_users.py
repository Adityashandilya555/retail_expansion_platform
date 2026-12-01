"""The browser e2e suite's people (#57): one user per role it drives, in each local client.

    uv run python scripts/e2e_users.py e2e/.auth/users.json

scripts/e2e.sh runs it after both clients are registered and published. The users are the
suite's own (`<client>.<role>@e2e.test`), so nobody else's sign-in changes: they are created when
missing, their levels set, and each gets a fresh random password every run, written with the
workspace codes to the file given (gitignored, mode 600) for the specs to read. So does the
suite's platform owner (`owner@e2e.test`), who opens the owner console's agent dock and preview
in the design pass (#59). Needs
PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY, as the API does.
"""

import asyncio
import json
import os
import secrets
import sys
from pathlib import Path

from sqlalchemy import text

from zm_api import auth
from zm_api.context import PlatformRegistry, Resolver
from zm_api.users import seed_users

DOMAIN = "e2e.test"
OWNER = (f"owner@{DOMAIN}", "E2E Owner")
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


async def seed(out: Path) -> None:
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
                            "update app.users set password_hash = :h, name = :n, status = 'active'"
                            " where email = :e"
                        ),
                        {"h": auth.hash_password(password), "n": display, "e": email(name, role)},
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
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"clients": found, "owner": owner}, f, indent=2)
    os.chmod(out, 0o600)
    roles = sum(len(c["users"]) for c in found.values())
    print(f"e2e_users: {roles} users in {len(found)} clients, sign-ins in {out}")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    asyncio.run(seed(Path(argv[0])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
