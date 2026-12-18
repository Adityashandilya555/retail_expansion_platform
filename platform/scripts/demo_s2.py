"""Sprint 2 demo (#49): the one site the demo starts before its change request, and the reset.

    API_BASE_URL=https://<api> uv run python scripts/demo_s2.py --client <workspace code>
    railway run uv run python scripts/demo_s2.py --client <workspace code> --reset --owner <email>

The first starts a site on the live release, through the public API as BD L1 (the users file is
demo_s1.py's). Run again, it starts none while an open Indiranagar site runs on that release
(`unchanged`). It refuses when that release already asks for State or District: the demo shows
them being added, so reset and publish first.

`--reset` gets a client ready for another run. It needs PLATFORM_DATABASE_URL and
SECRETS_ENCRYPTION_KEY, as `zm-api` does, and a client made from the matrix-retail template. It
- puts the draft back to the template, as the owner's change (the console can undo it);
- removes the two people the demo invites (INVITED) and the change requests they sent.
Releases, cases and every other person stay; a second reset says `unchanged`. The run-book is
platform/docs/demo-sprint-2.md.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from typing import Any

import httpx
from demo_s1 import FLOW, DemoError, Session, api_url, sign_in, start, users_file
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from zm_api.agent.tools import ResetDraft, ResetSource, reset_draft
from zm_api.context import PlatformRegistry, Resolver
from zm_api.errors import ApiError
from zm_api.registry import get_client

TEMPLATE = "matrix-retail"
SITE = "Indiranagar"
ADDED = {"State", "District"}
"""What the change request adds. By label: a published key is never reused, so later runs differ."""
INVITED = ("client.admin@matrix-retail.demo", "priya@matrix-retail.demo")
"""The people the run-book invites. The seeded cast (demo-users.json) is never removed."""


def seed(http: httpx.Client, code: str, people: list[dict[str, Any]]) -> tuple[str, int, bool]:
    """Start the demo's site, unless an open one already runs on the live release; returns its
    code, that release, and whether it was started now."""
    s: Session = sign_in(http, code, people)
    ui = s.ok("bd1", "GET", "/app/ui")
    flow = next((f for f in ui["flows"] if f["key"] == FLOW), None)
    labels = {f["label"] for f in flow["start_fields"]} if flow else set()
    version = ui["release"]["version"]
    if "City" not in labels or labels & ADDED:
        raise DemoError(
            f"v{version}'s site form must ask for City and not yet for State or District:"
            " run --reset, then publish the draft"
        )
    sites = s.ok("bd1", "GET", "/app/cases", params={"flow": FLOW, "status": "open"})
    for site in sites:
        if site["title"] == SITE and site["release_version"] == version:
            return site["code"], version, False
    return start(s, SITE), version, True


async def reset(code: str, owner: str, confirm: Callable[[str], str] | None) -> str:
    """Draft, requests, people, in that order: each can be run again after a failure."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    try:
        async with registry.engine().connect() as conn:
            client = await get_client(conn, "workspace_code", code)
            found = text("select id from platform.owners where email = :e and status = 'active'")
            by = (await conn.execute(found, {"e": owner})).scalar_one_or_none()
        if client is None:
            raise DemoError(f"no client with workspace code {code}")
        if client.template_key != TEMPLATE:  # never a client that isn't the demo's
            raise DemoError(f"{client.name} isn't a {TEMPLATE} client: nothing changed")
        if by is None:
            raise DemoError(f"no active owner {owner}: nothing changed")
        asked = f"Replace {client.name}'s draft and remove {' and '.join(INVITED)}? [y/N] "
        if confirm is not None and confirm(asked).strip().lower() not in {"y", "yes"}:
            raise DemoError("nothing changed")
        ctx = await resolver.context(client)
        source = ResetSource(template=TEMPLATE, client=None, version=None)
        done = await reset_draft(
            ctx, by, ResetDraft(source=source, confirmed=True, draft_sha256=None)
        )
        async with ctx.db.connect() as conn:
            ids = await conn.execute(
                text("select id from app.users where email = any(:e)"), {"e": list(INVITED)}
            )
            invited = list(ids.scalars())
        async with registry.engine().begin() as conn:
            sent = await conn.execute(
                text(
                    "delete from platform.change_requests"
                    " where client_id = :c and submitted_by = any(:ids)"
                ),
                {"c": client.id, "ids": invited},
            )
        async with ctx.db.begin() as conn:
            # their user stays in the engine, unused: a laptop can't reach the engine
            await conn.execute(text("delete from app.users where id = any(:ids)"), {"ids": invited})
    except IntegrityError as e:
        raise DemoError("someone the demo invited wrote a comment or covers for someone") from e
    finally:
        await resolver.aclose()
    return said(client.slug, done["summary"] != "Nothing changed", len(invited), sent.rowcount)


def said(slug: str, drafted: bool, people: int, requests: int) -> str:
    """What the reset did; `unchanged` when a run before it already did everything."""
    if not (drafted or people or requests):
        return f"{slug}: unchanged: the draft is template {TEMPLATE} and nobody invited is left"
    return (
        f"{slug}: the draft is template {TEMPLATE}; removed {people} invited people"
        f" and {requests} change requests. Publish the draft before the next run."
    )


def main(
    argv: list[str] | None = None,
    transport: httpx.BaseTransport | None = None,
    confirm: Callable[[str], str] = input,
) -> int:
    parser = argparse.ArgumentParser(prog="demo_s2", description=__doc__.split("\n")[0])
    parser.add_argument("--client", required=True, help="the client's workspace code")
    parser.add_argument("--reset", action="store_true", help="get the client ready for another run")
    parser.add_argument("--owner", help="with --reset: the owner the draft change is logged as")
    parser.add_argument("--yes", action="store_true", help="with --reset: don't ask first")
    args = parser.parse_args(argv)
    if args.reset != bool(args.owner):
        parser.error("--reset and --owner go together")
    try:
        if args.reset:
            print(asyncio.run(reset(args.client, args.owner, None if args.yes else confirm)))
            return 0
        people = json.loads(users_file().read_text())["users"]
        with httpx.Client(base_url=api_url(), timeout=60, transport=transport) as http:
            case, version, started = seed(http, args.client, people)
    except (DemoError, ApiError) as e:
        print(f"demo_s2: {getattr(e, 'detail', None) or e}", file=sys.stderr)
        return 1
    print(f"{'' if started else 'unchanged: '}{case} ({SITE}) runs on v{version}, with City only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
