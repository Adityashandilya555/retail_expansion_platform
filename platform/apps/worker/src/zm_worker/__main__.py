import argparse
import asyncio
import logging
import os
import signal
import sys
import threading
import time

from zm_worker import logs, vault_migrate

log = logging.getLogger("zm_worker")

RECONCILE_EVERY = 60.0  # seconds between reconciler passes (#26)
RELAY_EVERY = 3600.0  # seconds between warehouse relay passes (#50)
RELAY_FULL_EVERY = 24  # every 24th pass (and the first) reads every row, not only the changed
SCHEDULE_EVERY = 3600.0  # seconds between date rule and schedule passes (issue 246)
COPY_COMMANDS = (
    "copy-key", "copy-now", "restore-files", "open-copy", "check-copy", "load-copy",
    "restore-client",
)  # fmt: skip
COPIES_EVERY = 3600.0  # seconds between looks for clients due a copy (issue 701)
OWNER_MAIL_EVERY = 60.0  # seconds between passes of mail to our own people (issue 727)
EXTERNAL_EVERY = 5.0  # seconds between external task passes (#223)
PAUSES_EVERY = 5.0  # seconds between passes over the clients being paused or resumed (issue 732)
RECONCILE_ENV = ("PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY")
# all set (and PLATFORM_DATABASE_URL, SECRETS_ENCRYPTION_KEY), or no provisioning, e.g. in compose
PROVISION_ENV = ("SUPABASE_ACCESS_TOKEN", "SUPABASE_ORG_ID", "SUPABASE_PROJECT_PREFIX")
_last_reconcile: float | None = None
_last_schedule: float | None = None
_warned = False
CLEANUP_EVERY = 24 * 3600.0  # seconds between storage cleanup passes (#178); the first at start
CLEANUP_RETRY = 3600.0  # seconds before a client whose cleanup failed is tried again, on its own
_next_cleanup: float | None = None
_retry: dict[str, float] = {}  # client slug → when its failed cleanup is tried again
HISTORY_EVERY = 3600.0  # seconds between checks for clients due an engine history reading (S3-60)


def start_provisioner(stop: threading.Event, interval: float) -> threading.Thread | None:
    """Provisioning (S2-02a, #24) in its own thread: a step can wait 10 minutes for a new project,
    which must hold up neither the reconciler nor shutdown. Without PROVISION_ENV (compose) it
    runs only the `release` step (issue 363), which needs no cloud settings. None without
    RECONCILE_ENV."""
    if not all(os.environ.get(v) for v in RECONCILE_ENV):
        return None
    try:
        # imports zm_api, like the reconciler: inside the try so a broken image logs
        from zm_worker import provision
        from zm_worker.provision import release
        from zm_worker.provision.runner import Settings

        settings = Settings.from_env() if all(os.environ.get(v) for v in PROVISION_ENV) else None
    except Exception:
        log.exception("provisioning off: it failed to start")
        return None
    steps = provision.STEPS if settings is not None else release.STEPS
    if settings is None:  # Supabase's and Railway's settings stay empty: `release` reads none
        settings = Settings.railway_from_env()
    thread = threading.Thread(
        target=provision.loop,
        args=(os.environ["PLATFORM_DATABASE_URL"], settings, stop, interval, steps),
        name="provisioner",
        daemon=True,
    )
    thread.start()
    return thread


def tick() -> None:
    """One pass of the worker loop: the submission reconciler (#26) at most every minute, once
    PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY are set. Provisioning and the warehouse relay
    (#50) have their own threads. The storage cleanup (#178) needs the same and runs after the
    reconciler, once a day. The engine history reading (S3-60) has its own thread too."""
    global _last_reconcile, _last_schedule, _warned
    log.info("tick")
    now = time.monotonic()
    missing = [v for v in RECONCILE_ENV if not os.environ.get(v)]
    if missing:
        if not _warned:  # stuck submissions then block their tasks: say why, once
            log.warning("reconciler off: set %s", " and ".join(missing))
            _warned = True
        return
    if _last_reconcile is not None and now - _last_reconcile < RECONCILE_EVERY:
        return
    _last_reconcile = now
    try:  # clients whose week is over (issue 704): a few reads, before the long pass
        from zm_worker import deletions

        deletions.run_once()
    except Exception:
        log.exception("client deletions failed")
    try:
        # imports zm_api: only once there is something to reconcile, and inside the try so a
        # broken image logs instead of crash-looping
        from zm_worker import reconcile

        reconcile.run_once()
    except Exception:  # the registry is down: try again next minute, keep the loop alive
        log.exception("reconcile pass failed")
    try:  # out-of-office windows (#232), on the same cadence
        from zm_worker import away

        away.run_once()
    except Exception:
        log.exception("away sweep failed")
    if _last_schedule is None or now - _last_schedule >= SCHEDULE_EVERY:
        _last_schedule = now  # date rules and schedules (issue 246): hourly, retried next hour
        try:
            from zm_worker import schedules

            schedules.run_once()
        except Exception:
            log.exception("schedules pass failed")
    clean_storage(now)  # after the reconciler: listing buckets must not hold up stuck submissions


def clean_storage(now: float) -> None:
    """The storage cleanup (#178) from the tick: every client right after the worker starts,
    then every CLEANUP_EVERY seconds. A client whose pass failed (its vault or Storage down) is
    tried again on its own CLEANUP_RETRY seconds later, so one broken client never re-runs the
    others' passes. A pass that couldn't start (the registry down) is tried again with the next
    reconciler pass."""
    global _next_cleanup
    due = _next_cleanup is None or now >= _next_cleanup
    retry = [] if due else [slug for slug, at in _retry.items() if now >= at]
    if not due and not retry:
        return
    try:
        from zm_worker import storage_cleanup  # imports zm_api, like the reconciler

        if due:
            out = storage_cleanup.run_once()
            _retry.clear()
        else:
            out = {}
            for slug in retry:
                out |= storage_cleanup.run_once(slug)
                del _retry[slug]  # back below if it failed again; dropped if no longer ready
    except Exception:
        log.exception("storage cleanup pass failed")
        if due:
            _next_cleanup = now + RECONCILE_EVERY
        return  # retries not yet run stay due
    if due:
        _next_cleanup = now + CLEANUP_EVERY
    _retry.update({slug: now + CLEANUP_RETRY for slug, done in out.items() if done["error"]})


def relay_pass(full: bool) -> None:
    """One warehouse relay pass (#50); a failure is logged and waits for the next one."""
    try:
        from zm_worker import relay as warehouse

        warehouse.run_once(full)
    except Exception:
        log.exception("relay pass failed")


def relay_loop(stop: threading.Event, every: float = RELAY_EVERY) -> None:
    """The relay in its own thread, so a long pass never holds up the reconciler (#26)."""
    passes = 0
    while not stop.is_set():
        relay_pass(full=passes % RELAY_FULL_EVERY == 0)
        passes += 1
        stop.wait(every)


def start_relay(stop: threading.Event) -> threading.Thread | None:
    """None until PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY are set (as the reconciler)."""
    if not all(os.environ.get(v) for v in RECONCILE_ENV):
        return None
    thread = threading.Thread(target=relay_loop, args=(stop,), name="relay", daemon=True)
    thread.start()
    return thread


def history_pass() -> None:
    """Engine history size (S3-60): measure the clients without a reading in the last day
    (history_size.DUE), so a restart doesn't add readings. A failure waits for the next check."""
    try:
        from zm_worker import history_size  # imports zm_api, like the reconciler

        history_size.run_once(due_only=True)
    except Exception:
        log.exception("history size pass failed")


def history_loop(stop: threading.Event, every: float = HISTORY_EVERY) -> None:
    """The engine history reading in its own thread, checked hourly (the first at start): a
    client's counts can take minutes, which must hold up neither the reconciler nor shutdown."""
    while not stop.is_set():
        history_pass()
        stop.wait(every)


def start_history(stop: threading.Event) -> threading.Thread | None:
    """None until PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY are set (as the reconciler)."""
    if not all(os.environ.get(v) for v in RECONCILE_ENV):
        return None
    thread = threading.Thread(target=history_loop, args=(stop,), name="history", daemon=True)
    thread.start()
    return thread


def external_pass() -> None:
    """One pass over the engines' external tasks (#223); a failure is logged and waits."""
    try:
        from zm_worker import external_tasks

        external_tasks.run_once()
    except Exception:
        log.exception("external tasks pass failed")


def copies_loop(stop: threading.Event, every: float = COPIES_EVERY) -> None:
    """The nightly copies (issue 701), in their own thread: a dump can take long. One pass at a
    time, and none of the other work waits for it."""
    while not stop.is_set():
        try:
            from zm_worker.copies import nightly

            nightly.run_once()
        except Exception:
            log.exception("copies pass failed")
        stop.wait(every)


def start_copies(stop: threading.Event) -> threading.Thread | None:
    """None until the bucket, its user and the public key are all set."""
    from zm_worker.copies import nightly

    if any(not os.environ.get(v) for v in RECONCILE_ENV):
        return None
    if unset := nightly.missing():
        if len(unset) < len(nightly.ENV):  # half set up: nobody should think there are copies
            log.error("no copies are made: set %s", " and ".join(unset))
        else:
            log.warning("no copies of clients' files and databases are made (docs/SECURITY.md)")
        return None
    thread = threading.Thread(target=copies_loop, args=(stop,), name="copies", daemon=True)
    thread.start()
    return thread


def owner_mail_loop(stop: threading.Event, every: float = OWNER_MAIL_EVERY) -> None:
    """Mail to our own people (issue 727), a pass a minute."""
    while not stop.is_set():
        try:
            from zm_worker import owner_mail  # imports zm_api, like the reconciler

            owner_mail.run_once()
        except Exception:
            log.exception("owner mail failed")
        stop.wait(every)


def start_owner_mail(stop: threading.Event) -> threading.Thread | None:
    if any(not os.environ.get(v) for v in RECONCILE_ENV):
        return None  # the tick says which is missing
    thread = threading.Thread(target=owner_mail_loop, args=(stop,), name="owner-mail", daemon=True)
    thread.start()
    return thread


def external_loop(stop: threading.Event, every: float = EXTERNAL_EVERY) -> None:
    """The external tasks in their own thread, so a slow client never holds up the reconciler."""
    while not stop.is_set():
        external_pass()
        stop.wait(every)


def start_external(stop: threading.Event) -> threading.Thread | None:
    """None until PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY are set (as the reconciler)."""
    if not all(os.environ.get(v) for v in RECONCILE_ENV):
        return None
    thread = threading.Thread(target=external_loop, args=(stop,), name="external", daemon=True)
    thread.start()
    return thread


def pauses_loop(stop: threading.Event, every: float = PAUSES_EVERY) -> None:
    """Clients being paused or resumed (issue 732), in their own thread: 500 cases take a while."""
    while not stop.is_set():
        try:
            from zm_worker import client_pauses

            asyncio.run(client_pauses.watch(stop, every))
        except Exception:
            log.exception("client pauses failed")
            stop.wait(every)


def start_pauses(stop: threading.Event) -> threading.Thread | None:
    """None until PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY are set (as the reconciler)."""
    if not all(os.environ.get(v) for v in RECONCILE_ENV):
        return None
    thread = threading.Thread(target=pauses_loop, args=(stop,), name="pauses", daemon=True)
    thread.start()
    return thread


def run(stop: threading.Event, interval: float) -> None:
    log.info("worker started")
    provisioner = start_provisioner(stop, interval)
    relay = start_relay(stop)
    external = start_external(stop)
    history = start_history(stop)
    owner_mail = start_owner_mail(stop)
    pauses = start_pauses(stop)
    copies = start_copies(stop)
    while not stop.is_set():
        tick()
        stop.wait(interval)
    # each hands itself back at its next wait or call
    for thread in (provisioner, relay, external, history, owner_mail, pauses, copies):
        if thread is not None:
            thread.join(timeout=30)
    log.info("worker stopped")


def migrate(argv: list[str]) -> None:
    """`zm-worker vault-migrate --dsn …`: apply the client vault migrations by hand (local dev).
    `--ready`: every ready cloud client's vault, from the registry (the API's pre-deploy)."""
    parser = argparse.ArgumentParser(prog="zm-worker vault-migrate")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--dsn", help="client database URL")
    target.add_argument("--ready", action="store_true", help="every ready cloud client")
    args = parser.parse_args(argv)
    if args.ready:
        missing = [v for v in RECONCILE_ENV if not os.environ.get(v)]
        if missing:
            parser.error(f"set {', '.join(missing)}")
        clients = vault_migrate.ready_clients(os.environ["PLATFORM_DATABASE_URL"])
        done = vault_migrate.apply_ready(clients)
        log.info("vaults migrated: %s", {s: a or "up to date" for s, a in done.items()} or "none")
        return
    env = {role: f"{role.upper()}_DB_PASSWORD" for role in vault_migrate.ROLES}
    missing = [var for var in env.values() if not os.environ.get(var)]
    if missing:
        parser.error(f"set {', '.join(missing)}")
    applied = vault_migrate.apply(args.dsn, {role: os.environ[var] for role, var in env.items()})
    log.info("vault migrated: %s", ", ".join(applied) or "already up to date")


def provision_local(argv: list[str]) -> None:
    """`zm-worker provision-local <slug> --dsn … --operaton-url …`: register a client on local
    resources (#31). Passwords come from ZM_API_DB_PASSWORD, ZM_ENGINE_DB_PASSWORD and
    ZM_ADMIN_USER_PASSWORD, or the ZM_ISO_* ones for the isolation client (LOCAL_ISO_CLIENT_SLUG,
    default qsr-local); needs PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY. Files (#51): with
    LOCAL_STORAGE_URL and LOCAL_STORAGE_SERVICE_KEY (and LOCAL_STORAGE_CONTAINER_URL when the API
    runs in its container), any client but the isolation one gets the Supabase CLI's Storage."""
    from zm_api.registry import is_slug
    from zm_worker.provision import local

    parser = argparse.ArgumentParser(prog="zm-worker provision-local")
    parser.add_argument("slug")
    parser.add_argument("--dsn", required=True, help="the client's vault as its superuser")
    parser.add_argument("--operaton-url", required=True, help="the client's /engine-rest URL")
    parser.add_argument("--template", help="template key (default by slug, e.g. qsr-local → qsr)")
    parser.add_argument("--name", help="display name (default from the slug)")
    parser.add_argument("--workspace-code", help="sign-in code (default: the slug, upper case)")
    args = parser.parse_args(argv)
    if not is_slug(args.slug):  # the API answers any other name as no client's (issue 677)
        parser.error("the slug takes small letters, digits and inner hyphens, 40 at most")
    template = args.template or local.DEFAULT_TEMPLATES.get(args.slug)
    if template is None:
        parser.error("--template is needed for this slug")
    # the isolation client has credentials of its own (ZM_ISO_*): never set pilot's on its vault
    prefix = (
        "ZM_ISO_" if args.slug == os.environ.get("LOCAL_ISO_CLIENT_SLUG", "qsr-local") else "ZM_"
    )
    env = {
        role: f"{prefix}{role.removeprefix('zm_').upper()}_DB_PASSWORD"
        for role in vault_migrate.ROLES
    }
    service_var = f"{prefix}ADMIN_USER_PASSWORD"
    needed = [*env.values(), service_var, "PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY"]
    storage = None
    if prefix == "ZM_" and os.environ.get("LOCAL_STORAGE_URL"):  # qsr-local has no Storage (D11)
        needed.append("LOCAL_STORAGE_SERVICE_KEY")
        storage = local.LocalStorage(
            os.environ["LOCAL_STORAGE_URL"],
            os.environ.get("LOCAL_STORAGE_SERVICE_KEY", ""),
            os.environ.get("LOCAL_STORAGE_CONTAINER_URL") or None,
        )
    missing = [var for var in needed if not os.environ.get(var)]
    if missing:
        parser.error(f"set {', '.join(missing)}")
    client = local.LocalClient(
        slug=args.slug,
        dsn=args.dsn,
        operaton_url=args.operaton_url,
        template=template,
        name=args.name or args.slug.replace("-", " ").title(),
        workspace_code=args.workspace_code or args.slug.upper(),
        passwords={role: os.environ[var] for role, var in env.items()},
        service_password=os.environ[service_var],
        storage=storage,
    )
    applied = local.provision(os.environ["PLATFORM_DATABASE_URL"], client)
    log.info(
        "provisioned %s locally (template %s, code %s); migrations: %s",
        client.slug,
        client.template,
        client.workspace_code,
        ", ".join(applied) or "already up to date",
    )


def deprovision(argv: list[str]) -> None:
    """`zm-worker deprovision <slug> --name "<its full name>"`: delete a test client's Railway
    service and Supabase project (S2-02b). Never called automatically; the registry row stays, as
    `suspended`."""
    parser = argparse.ArgumentParser(prog="zm-worker deprovision")
    parser.add_argument("slug")
    parser.add_argument("--name", help="the client's full name, typed to really delete it")
    args = parser.parse_args(argv)
    from zm_worker import provision
    from zm_worker.provision.runner import Settings

    settings, dsn = Settings.from_env(), os.environ.get("PLATFORM_DATABASE_URL")
    if settings is None or not dsn:
        parser.error("set PLATFORM_DATABASE_URL, SUPABASE_ACCESS_TOKEN and SUPABASE_ORG_ID")
    name, copied = provision.named(dsn, args.slug)
    if args.name != name:
        parser.error(
            f"this deletes operaton-{args.slug} on Railway and its Supabase project, and with the"
            f" project every backup Supabase has of it. Our own last copy: {copied or 'none'}."
            " To go on, add --name with the client's full name"
        )
    deleted = provision.deprovision(dsn, settings, args.slug)
    log.info("deprovisioned %s: %s", args.slug, ", ".join(deleted) or "nothing left to delete")


def compat(argv: list[str]) -> None:
    """`zm-worker compat-live`: every ready client's active release against this build (#43);
    exits 1 on any problem. The API's pre-deploy runs it after the vault migrations."""
    parser = argparse.ArgumentParser(prog="zm-worker compat-live")
    parser.parse_args(argv)
    missing = [v for v in RECONCILE_ENV if not os.environ.get(v)]
    if missing:
        parser.error(f"set {', '.join(missing)}")
    from zm_worker import compat_live

    code = compat_live.main(os.environ["PLATFORM_DATABASE_URL"])
    if code:
        sys.exit(code)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    logs.configure(os.environ.get("LOG_LEVEL", "info"))
    try:  # imports zm_api: inside the try, so a broken image logs and the worker carries on
        from zm_api import sentry

        sentry.init()
    except Exception:
        log.exception("sentry off: it failed to start")
    if args[:1] == ["vault-migrate"]:
        migrate(args[1:])
        return
    if args[:1] == ["provision-local"]:
        provision_local(args[1:])
        return
    if args[:1] == ["deprovision"]:
        deprovision(args[1:])
        return
    if args[:1] == ["compat-live"]:
        compat(args[1:])
        return
    if args[:1] == ["reconcile"]:  # one pass by hand: `zm-worker reconcile`
        from zm_worker import reconcile

        reconcile.run_once()
        return
    if args[:1] == ["away"]:  # one out-of-office pass by hand (#232)
        from zm_worker import away

        away.run_once()
        return
    if args[:1] == ["schedules"]:  # one date rule and schedule pass by hand (issue 246)
        from zm_worker import schedules

        schedules.run_once()
        return
    if args[:1] == ["cleanup-storage"]:  # one pass by hand (#178)
        from zm_worker import storage_cleanup

        storage_cleanup.main(args[1:])
        return
    if args[:1] and args[0] in COPY_COMMANDS:
        from zm_worker.copies import commands  # issue 701

        commands.main(args[0], args[1:])
        return
    if args[:1] == ["history-report"]:  # the readings, summed up for the retention ADR (#259)
        from zm_worker import history_report

        history_report.main(args[1:])
        return
    if args[:1] == ["history-size"]:  # engine history size, by hand (S3-60)
        from zm_worker import history_size

        history_size.main(args[1:])
        return
    if args[:1] == ["ops-account"]:  # the ops console's per-engine accounts (#87)
        from zm_worker import ops_accounts

        ops_accounts.cli(args[1:])
        return
    if args[:1] and args[0] in (  # #58
        "rotate-service-account",
        "engine-tls",
        "check-exposure",
        "reseal",
    ):
        from zm_worker import security

        security.cli(args[0], args[1:])
        return
    if args:
        sys.exit(
            f"unknown command {args[0]!r}; usage: zm-worker"
            " [vault-migrate --dsn URL | vault-migrate --ready"
            " | provision-local SLUG --dsn URL --operaton-url URL"
            " | cleanup-storage [--client SLUG] | history-size [--client SLUG]"
            " | history-report [--days N] [--json]"
            " | reconcile | away | schedules | compat-live | deprovision SLUG --yes"
            " | rotate-service-account SLUG | rotate-service-account --all"
            " | engine-tls SLUG | engine-tls --all | check-exposure [--quiet] | reseal"
            " | ops-account PERSON (--client SLUG | --all) [--remove]]"
        )
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    run(stop, float(os.environ.get("WORKER_TICK_SECONDS", "30")))


if __name__ == "__main__":  # pragma: no cover
    main()
