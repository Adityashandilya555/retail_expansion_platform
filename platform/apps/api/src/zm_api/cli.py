"""`zm-api templates sync`: upsert the starter templates into platform.templates (#18).
`zm-api openapi [--check]`: write (or compare) packages/api-client/openapi.json (#21).
`zm-api owners create --email … --name … [--password-stdin]`: the first platform owner; asks for
the password, or reads one line from stdin (#22, #187: scripts and testers).
`zm-api owners token --email … [--name …] [--list | --revoke ID]`: a personal access token for
`/mcp` (#179), shown once; or list the owner's live tokens, or revoke one by id or id prefix.
`zm-api users seed --client <slug> <file>`: demo users, mirrored to the client's Operaton (#22).
`zm-api drafts seed --client <slug> --template <key>`: copy a starter template into a client's
draft, ready to publish (#23; provisioning does this from S2-02b on).
`zm-api drafts publish --client <slug> [--if-none] [--without-sandbox REASON]
[--pass-checks REASON]`: publish the draft as the next release, as the console's Publish does;
`--if-none` only when the client has no active release yet (#187: local setup); `--without-sandbox`
goes on if the sandbox engine can't check it; `--pass-checks`, with `--if-none` only, passes the
build checks that would stop a local stack's first release (issue 539: else a person passes them,
one by one, in the console).
"""

import argparse
import asyncio
import getpass
import sys
from pathlib import Path

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import openapi, owner_tokens, publish, releases, templates, users
from zm_api.context import PlatformRegistry, Resolver
from zm_api.errors import ApiError, NotFound


async def _sync() -> list[templates.Template]:
    found = templates.load_templates()
    engine = create_async_engine(templates.platform_database_url())
    try:
        async with engine.begin() as conn:
            await templates.sync(conn, found)
    finally:
        await engine.dispose()
    return found


def _templates() -> int:
    try:
        synced = asyncio.run(_sync())
    except templates.TemplateError as e:
        print(f"templates sync failed: {e}", file=sys.stderr)
        return 1
    for t in synced:
        print(f"synced {t.key} v{t.version}: {t.name}")
    return 0


def _create_owner(email: str, name: str, from_stdin: bool = False) -> int:
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
        if len(password) < 12:
            print("the password must be at least 12 characters", file=sys.stderr)
            return 1
    else:
        password = getpass.getpass("Password: ")
        if len(password) < 12 or password != getpass.getpass("Again: "):
            print("passwords must match and be at least 12 characters", file=sys.stderr)
            return 1

    async def go():
        platform = PlatformRegistry()
        try:
            return await users.create_owner(platform, email, name, password)
        finally:
            await platform.aclose()

    try:
        owner_id = asyncio.run(go())
    except IntegrityError:
        print(f"an owner with email {email} already exists", file=sys.stderr)
        return 1
    print(f"created owner {email} ({owner_id})")
    return 0


def _owner_token(email: str, name: str, show: bool = False, revoke: str | None = None) -> int:
    """Make a token (printed once), or `--list` an owner's live ones, or `--revoke` one."""

    try:  # the API's rule for a token's name
        name = owner_tokens.OwnerTokenIn(name=name).name
    except ValidationError:
        print("--name: 1 to 80 characters, not only spaces", file=sys.stderr)
        return 1

    async def go() -> str | list | None:
        platform = PlatformRegistry()
        try:
            async with platform.engine().begin() as conn:
                owner_id = await owner_tokens.owner_by_email(conn, email)
                if owner_id is None:
                    return None
                if show:
                    return await owner_tokens.listed(conn, owner_id)
                if revoke is not None:
                    return await owner_tokens.revoke(conn, owner_id, revoke)
                return (await owner_tokens.create(conn, owner_id, name)).token
        finally:
            await platform.aclose()

    try:
        found = asyncio.run(go())
    except ApiError as e:  # an inactive owner, or MAX_LIVE live tokens already
        print(e.detail, file=sys.stderr)
        return 1
    if found is None:  # a typo must not read as "no live tokens"
        print(f"no owner {email}", file=sys.stderr)
        return 1
    if show:
        for t in found:
            used = t.last_used_at.isoformat(timespec="minutes") if t.last_used_at else "never"
            print(f"{t.id}\t{t.name}\tcreated {t.created_at:%Y-%m-%d}\tlast used {used}")
        return 0
    if revoke is not None:
        if len(found) != 1:
            print(f"{len(found)} live tokens of {email} match {revoke!r}", file=sys.stderr)
            return 1
        print(f"revoked {found[0]}")
        return 0
    print(found)  # shown once: only its sha256 is stored
    return 0


class _SeedUser(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    name: str = Field(min_length=1)
    department: str = Field(min_length=1)
    level: int = Field(ge=1)


class _SeedFile(BaseModel):
    users: list[_SeedUser]


def _inside_cwd(name: str) -> Path | None:
    """Resolve a user-supplied path; only files under the current directory are read
    (as `zm-schema validate` does)."""
    base = Path.cwd().resolve()
    path = (base / name).resolve()
    return path if path.is_relative_to(base) and path.is_file() else None


def _seed(slug: str, name: str) -> int:
    path = _inside_cwd(name)
    if path is None:
        print(f"{name}: not a file inside {Path.cwd()}", file=sys.stderr)
        return 2
    try:
        people = [u.model_dump() for u in _SeedFile.model_validate_json(path.read_text()).users]
    except (OSError, ValidationError) as e:
        print(f"{name}: {e}", file=sys.stderr)
        return 2

    async def go() -> list[users.Seeded] | None:
        resolver = Resolver(PlatformRegistry())
        try:
            ctx = await resolver.resolve(slug)
            return None if ctx is None else await users.seed_users(ctx, people)
        finally:
            await resolver.aclose()

    seeded = asyncio.run(go())
    if seeded is None:
        print(f"no client {slug}", file=sys.stderr)
        return 1
    # passwords of new users are shown once, here; existing users keep theirs
    for s in seeded:
        print(f"{s.email}\t{s.password or '(unchanged)'}")
    return 0


def _seed_draft(slug: str, template_key: str) -> int:
    async def go() -> bool:
        resolver = Resolver(PlatformRegistry())
        try:
            ctx = await resolver.resolve(slug)
            if ctx is None:
                return False
            await releases.seed_draft(ctx, template_key)
            return True
        finally:
            await resolver.aclose()

    try:
        found = asyncio.run(go())
    except NotFound as e:
        print(f"drafts seed failed: {e.detail}", file=sys.stderr)
        return 1
    if not found:
        print(f"no client {slug}", file=sys.stderr)
        return 1
    print(f"{slug}: draft is now template {template_key}")
    return 0


def reason(text: str) -> str:
    """`--without-sandbox` as the API takes it: trimmed, 1 to 500 characters."""
    return TypeAdapter(publish.Reason).validate_python(text)


def _publish(slug: str, if_none: bool, without_sandbox: str | None, pass_reason: str | None) -> int:
    async def go() -> str:
        registry = PlatformRegistry()
        resolver = Resolver(registry)
        try:
            ctx = await resolver.resolve(slug)
            if ctx is None:
                return f"no client {slug}"
            if if_none:
                async with ctx.db.connect() as conn:
                    active = await releases.active_release(conn)
                if active is not None:
                    return f"{slug}: v{active.version} is active; nothing published"
            result = await publish.publish(
                ctx,
                registry.engine(),
                None,
                without_sandbox=without_sandbox,
                pass_reason=pass_reason,
            )
            return f"{slug}: published v{result.version}"
        finally:
            await resolver.aclose()

    try:
        said = asyncio.run(go())
    except ApiError as e:
        print(f"drafts publish failed: {e.detail}", file=sys.stderr)
        return 1
    if said.startswith("no client"):
        print(said, file=sys.stderr)
        return 1
    print(said)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zm-api", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    tpl = sub.add_parser("templates", help="starter templates").add_subparsers(
        dest="action", required=True
    )
    tpl.add_parser("sync", help="validate and upsert packages/templates into platform.templates")
    spec = sub.add_parser("openapi", help="write packages/api-client/openapi.json from the app")
    spec.add_argument("--check", action="store_true", help="fail if the committed file is stale")
    owners = sub.add_parser("owners", help="platform owners").add_subparsers(
        dest="action", required=True
    )
    create = owners.add_parser("create", help="create an owner (asks for the password)")
    create.add_argument("--email", required=True)
    create.add_argument("--name", default="Owner")
    create.add_argument(
        "--password-stdin", action="store_true", help="read the password from stdin's first line"
    )
    pat = owners.add_parser("token", help="a personal access token for /mcp (shown once)")
    pat.add_argument("--email", required=True)
    pat.add_argument("--name", default="MCP", help="what the token is for, e.g. Claude Code")
    what = pat.add_mutually_exclusive_group()
    what.add_argument("--list", action="store_true", help="list the owner's live tokens instead")
    what.add_argument(
        "--revoke", metavar="ID", help="revoke a token by its id (or 8+ characters of it)"
    )
    people = sub.add_parser("users", help="client users").add_subparsers(
        dest="action", required=True
    )
    seed = people.add_parser("seed", help="load demo users (until invites exist, S2-23)")
    seed.add_argument("--client", required=True, help="client slug")
    seed.add_argument("file", help='JSON {"users": [{email, name, department, level}]}')
    drafts = sub.add_parser("drafts", help="client drafts").add_subparsers(
        dest="action", required=True
    )
    draft_seed = drafts.add_parser("seed", help="copy a starter template into a client's draft")
    draft_seed.add_argument("--client", required=True, help="client slug")
    draft_seed.add_argument("--template", required=True, help="template key, e.g. matrix-retail")
    draft_publish = drafts.add_parser("publish", help="publish a client's draft (as Publish does)")
    draft_publish.add_argument("--client", required=True, help="client slug")
    draft_publish.add_argument(
        "--if-none", action="store_true", help="only if the client has no active release"
    )
    draft_publish.add_argument(
        "--without-sandbox",
        type=reason,
        metavar="REASON",
        help="go on if the sandbox engine can't check it",
    )
    draft_publish.add_argument(
        "--pass-checks", metavar="REASON", help="pass the build checks (with --if-none only)"
    )
    args = parser.parse_args(argv)
    if args.cmd == "openapi":
        return openapi.export(args.check)
    if args.cmd == "owners" and args.action == "token":
        return _owner_token(args.email, args.name, args.list, args.revoke)
    if args.cmd == "owners":
        return _create_owner(args.email, args.name, args.password_stdin)
    if args.cmd == "users":
        return _seed(args.client, args.file)
    if args.cmd == "drafts" and args.action == "publish":
        if args.pass_checks and not args.if_none:
            parser.error("--pass-checks goes with --if-none: after that, use the console")
        return _publish(args.client, args.if_none, args.without_sandbox, args.pass_checks)
    if args.cmd == "drafts":
        return _seed_draft(args.client, args.template)
    return _templates()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
