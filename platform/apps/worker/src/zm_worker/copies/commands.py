"""The commands of the copies (issue 701). Those that open a dump run on a person's computer, with
the private key from the password manager in a file: it never goes to the worker.

- `copy-key`: a new pair of keys.
- `copy-now <slug>`: this client's copy, now and whole.
- `restore-files <slug> [--key KEY …] [--check]`: puts back what Storage lost.
- `open-copy <slug | --platform> --day YYYY-MM-DD --private-key FILE --out FILE`: a dump, opened.
- `load-copy FILE --dsn URL`: an opened dump into a new Supabase project.
- `restore-client <slug> --ref REF`: a paused client goes on with that project; on the worker.
- `check-copy FILE --counts FILE --dsn URL`: restores it into an empty database and counts."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import psycopg
from sqlalchemy import text

from zm_api.context import PlatformRegistry, open_context
from zm_api.registry import get_client
from zm_worker.copies import box, nightly
from zm_worker.copies.s3 import Bucket, CopyFailed, NotThere
from zm_worker.dsn import libpq


def _need(parser: argparse.ArgumentParser, *names: str) -> None:
    if missing := [n for n in names if not os.environ.get(n)]:
        parser.error(f"set {', '.join(missing)}")


async def _copied(bucket: Bucket, at: str) -> bytes:
    """A file of the copy. One that left it, as its record was gone for a while, is still there as
    an older version for 30 days."""
    try:
        async with bucket.read(at) as chunks:
            return b"".join([c async for c in chunks])
    except NotThere:
        if (version := await bucket.older(at)) is None:
            raise
    async with bucket.read(at, version) as chunks:
        return b"".join([c async for c in chunks])


async def restore_files(slug: str, keys: list[str], check: bool) -> tuple[int, list[str]]:
    """(put back, what couldn't be). No `keys`: every file with a record that isn't in Storage."""
    registry, problems, back = PlatformRegistry(), [], 0
    try:
        async with registry.engine().connect() as conn:
            row = await get_client(conn, "slug", slug)
        if row is None:
            sys.exit(f"no client {slug!r}")
        ctx = open_context(row)
        try:
            if ctx.storage is None:
                sys.exit(f"{slug} has no file storage")
            async with ctx.db.connect() as conn:
                found = await conn.execute(
                    text("select key, sha256 from app.files where status = 'confirmed'")
                )
                known = {r.key: r.sha256 for r in found}
            if unknown := [k for k in keys if k not in known]:
                sys.exit(f"{len(unknown)} of these keys have no record in the client's database")
            if keys:
                wanted = keys
            else:
                there = {
                    key
                    for prefix in {k.partition("/")[0] + "/" for k in known}
                    for key, _ in await ctx.storage.list_objects(prefix)
                }
                wanted = sorted(set(known) - there)
            if check:
                return 0, wanted
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=300)) as http:
                bucket = nightly.bucket(http)
                for key in wanted:
                    try:
                        data = await _copied(bucket, nightly.files_at(row.id) + key)
                        if hashlib.sha256(data).hexdigest() != known[key]:
                            raise CopyFailed("the copy isn't the file that was uploaded")
                        await ctx.storage.put(key, data)
                        back += 1
                    except Exception as e:
                        problems.append(f"{key}: {e or type(e).__name__}")
        finally:
            await ctx.aclose()
    finally:
        await registry.aclose()
    return back, problems


async def _folder(slug: str | None) -> str:
    if slug is None:
        return nightly.dumps_at("platform")
    registry = PlatformRegistry()
    try:
        async with registry.engine().connect() as conn:
            row = await get_client(conn, "slug", slug)
    finally:
        await registry.aclose()
    if row is None:  # gone from the registry: its folder is named by the id, in the log
        sys.exit(f"no client {slug!r}: give its id from What was done to clients, with --id")
    return nightly.dumps_at(row.id)


async def open_copy(at: str, day: str, private: str, out: Path, *, dump: bool = True) -> None:
    """`dump`: with its counts beside it; else the list of cases deleted for good."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=300)) as http:
        bucket = nightly.bucket(http)
        part = out.with_suffix(out.suffix + ".part")
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
            async with bucket.read(f"{at}/{day}.dump" if dump else f"{at}/{day}") as chunks:
                async for piece in box.open_(chunks, private):
                    file.write(piece)
        part.rename(out)  # whole, or not there
        if not dump:
            return
        async with bucket.read(f"{at}/{day}.json") as chunks:
            out.with_suffix(".json").write_bytes(b"".join([c async for c in chunks]))


def check_copy(dump: Path, counts: Path, dsn: str) -> list[str]:
    """What is wrong with the restored database, each in a line."""
    dsn = libpq(dsn)  # a hosted one must prove who it is before it gets what is in the dump
    with psycopg.connect(dsn) as conn:
        found = conn.execute(
            "select count(*) from information_schema.tables"
            " where table_schema in ('app', 'operaton', 'platform')"
        ).fetchone()
        if found and found[0]:
            sys.exit("that database isn't empty: give a new one, which is thrown away after")
        # what the schemas in a dump use from outside them, as Supabase has it
        conn.execute("create schema if not exists extensions")
        conn.execute("create extension if not exists citext with schema extensions")
    env = {"PATH": os.environ.get("PATH", ""), **nightly.pg_env(dsn)}
    args = ["pg_restore", "--no-owner", "--no-privileges", "--dbname", env["PGDATABASE"]]
    with dump.open("rb") as file:
        done = subprocess.run(args, stdin=file, env=env, check=False)  # noqa: S603
    wrong = [] if done.returncode == 0 else [f"pg_restore ended with {done.returncode}"]
    with psycopg.connect(dsn) as conn:
        for table, n in json.loads(counts.read_text())["rows"].items():
            if table not in (*nightly.COUNTED, "platform.clients", "platform.owners"):
                continue  # only names of ours go into a statement
            try:
                row = conn.execute(f"select count(*) from {table}").fetchone()
            except psycopg.Error as e:
                conn.rollback()
                wrong.append(f"{table}: {type(e).__name__}")
                continue
            if row is None or row[0] != n:
                wrong.append(f"{table}: {row[0] if row else 0} rows, and the copy was made of {n}")
    return wrong


def load_copy(dump: Path, dsn: str, passwords: dict[str, str] | None = None) -> None:
    """A client's opened dump into a new, empty Supabase project. Our migrations first, for what a
    dump of two schemas lacks (the roles and extensions); then the two schemas as they were in the
    dump; then the migrations made since. `restore-client` gives the roles their real passwords."""
    from zm_worker import vault_migrate
    from zm_worker.dsn import libpq
    from zm_worker.provision.runner import password

    given = passwords or {role: password() for role in vault_migrate.ROLES}
    with psycopg.connect(libpq(dsn), autocommit=True) as conn:
        found = conn.execute("select to_regclass('app.releases') is not null").fetchone()
        if found and found[0]:
            # what somebody made, published or not; a load that failed left only our empty tables
            row = conn.execute(
                "select exists (select from app.releases) or exists (select from app.drafts)"
                " or exists (select from app.cases)"
                " or exists (select from app.users where not is_system)"
            ).fetchone()
            if row and row[0]:
                sys.exit("there is a client in that database already: give a new project")
    vault_migrate.apply(dsn, given)
    with psycopg.connect(libpq(dsn), autocommit=True) as conn:
        conn.execute("drop schema app, operaton cascade")
    env = {"PATH": os.environ.get("PATH", ""), **nightly.pg_env(libpq(dsn))}
    args = ["pg_restore", "--exit-on-error", "--single-transaction", "--dbname", env["PGDATABASE"]]
    with dump.open("rb") as file:
        done = subprocess.run(args, stdin=file, env=env, check=False)  # noqa: S603
    if done.returncode:
        sys.exit("pg_restore stopped, and changed nothing: run this again once that is solved")
    vault_migrate.apply(dsn, given)


def restore_client(slug: str, ref: str) -> None:
    from zm_worker import provision
    from zm_worker.dsn import libpq
    from zm_worker.provision.restore import CantRestore, restore
    from zm_worker.provision.runner import Settings

    settings = Settings.from_env()
    if settings is None:
        sys.exit("set SUPABASE_ACCESS_TOKEN, SUPABASE_ORG_ID and SUPABASE_PROJECT_PREFIX")
    with (
        psycopg.connect(libpq(os.environ["PLATFORM_DATABASE_URL"]), autocommit=True) as conn,
        provision._mgmt(settings) as mgmt,
        httpx.Client(timeout=30) as http,
    ):
        try:
            done = restore(conn, settings, mgmt, http, slug, ref)
        except CantRestore as e:
            sys.exit(str(e))
    print(f"{slug} is on project {ref}, and still paused. {done.cases} open cases.")
    if done.missing:
        print(f"ATTENTION: {done.missing} of them have no process in the engine: don't resume.")
    print(f"{done.mails} waiting mails won't be sent, {done.calls} connector calls wait for a try.")
    if nightly.missing():
        print("No copies are set up here: the files have to come from elsewhere.")
        return
    back, left = asyncio.run(restore_files(slug, [], False))
    print(f"{back} files are back from the copy.")
    if left:
        print("These are not:", *left, sep="\n")
    print("Next: docs/SECURITY.md, A client on a restored project, from step 5.")


def main(command: str, argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog=f"zm-worker {command}")
    if command == "copy-key":
        parser.add_argument(
            "--out", type=Path, required=True, help="a new file for the private key"
        )
        args = parser.parse_args(argv)
        public, private = box.new_pair()
        # never over a key that is there: what it closed would be lost
        with os.fdopen(os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(private)
        print(public)
        print(f"The private key is in {args.out}: put it in the password manager, then delete it.")
        print("The public key above is BACKUP_PUBLIC_KEY of the worker.")
        return
    registry_env = ("PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY")
    if command == "check-copy":
        parser.add_argument("dump", type=Path)
        parser.add_argument("--counts", type=Path, required=True, help="the .json beside it")
        parser.add_argument("--dsn", required=True, help="an empty database, thrown away after")
        args = parser.parse_args(argv)
        if wrong := check_copy(args.dump, args.counts, args.dsn):
            sys.exit("\n".join(wrong))
        print("The copy restores, and has every row it was made of.")
        return
    if command == "open-copy":
        which = parser.add_mutually_exclusive_group(required=True)
        which.add_argument("slug", nargs="?")
        which.add_argument("--id", help="of a client that is gone (What was done to clients)")
        which.add_argument("--platform", action="store_true")
        parser.add_argument(
            "--deleted-cases", action="store_true", help="the cases deleted for good up to that day"
        )
        parser.add_argument("--day", required=True, help="YYYY-MM-DD")
        parser.add_argument("--private-key", type=Path, required=True)
        parser.add_argument("--out", type=Path, required=True)
        args = parser.parse_args(argv)
        _need(parser, *nightly.ENV[:4], *(registry_env if args.slug else ()))
        at = nightly.dumps_at(args.id) if args.id else asyncio.run(_folder(args.slug))
        dump = not args.deleted_cases
        if not dump:
            at = nightly.deleted_at(at.removeprefix(nightly.dumps_at("")))
        try:
            key = args.private_key.read_text()
            asyncio.run(open_copy(at, args.day, key, args.out, dump=dump))
        except (CopyFailed, box.CantOpen) as e:
            sys.exit(str(e))
        both = f" and {args.out.with_suffix('.json')}" if dump else ""
        print(f"{args.out}{both}: delete them once you are done.")
        return
    if command == "load-copy":
        parser.add_argument("dump", type=Path, help="opened with open-copy")
        parser.add_argument("--dsn", required=True, help="the new project's, as postgres")
        args = parser.parse_args(argv)
        load_copy(args.dump, args.dsn)
        print("Loaded. Next: restore-client, on the worker.")
        return
    parser.add_argument("slug")
    if command == "restore-client":
        parser.add_argument("--ref", required=True, help="the restored project's reference")
        args = parser.parse_args(argv)
        _need(parser, *registry_env)
        restore_client(args.slug, args.ref)
        return
    if command == "restore-files":
        parser.add_argument("--key", action="append", default=[], help="only this file, repeatable")
        parser.add_argument("--check", action="store_true", help="say what is missing, do nothing")
    args = parser.parse_args(argv)
    _need(parser, *registry_env, *nightly.ENV)
    if command == "copy-now":
        asyncio.run(nightly.run(only=args.slug))
        return
    back, left = asyncio.run(restore_files(args.slug, args.key, args.check))
    if args.check:
        print("\n".join(left) or "Every file is there.")
        return
    print(f"{back} files are back.")
    if left:
        sys.exit("\n".join(left))
