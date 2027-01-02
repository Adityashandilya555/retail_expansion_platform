"""The submission reconciler (#26): one pass over every ready client.

For each client it finishes task submissions stuck between Operaton and the client's database
(`zm_api.tasks.reconcile`), mirrors again the people changes Operaton missed
(`zm_api.users.resync`), moves the candidate groups of open tasks an org change left behind, the
steps older releases created since included (#332, #422: `zm_api.org_moves.follow`, then `.finish`),
emails its pending invites (S2-23, `zm_worker.invites`) and due-soon reminders (#219,
`zm_worker.reminders`) after the working-day deadlines (issue 257, `zm_worker.working_days`),
notifications from the engine's history and the outbox (#231, `zm_worker.notify`), archives the
cases that ended long enough ago where their flow says so (issue 555, `zm_api.archives.sweep`) and
deletes for good those in Junk that two people agreed on (issue 556, `zm_api.junk`), reopens the
stages an owner chose to reopen on a finished move of running sites (#367,
`zm_api.migration.finish_reopens`), then records a move of running cases Operaton finished (#66,
`zm_api.migration.settle`) and, with none running, carries out the open release change: the next
move of running sites to the active release (issue 434, `zm_api.release_change.carry_out`). One
client failing (vault or engine down) is logged and doesn't stop the others. Needs
PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY, like the API.
"""

import asyncio
import logging
from collections import Counter, defaultdict

import sentry_sdk
from sqlalchemy import text

from zm_api import (
    archives,
    attention,
    barred,
    case_controls,
    client_setup,
    junk,
    migration,
    missing_approvals,
    more_time,
    org_moves,
    release_change,
    tasks,
    unreachable,
    users,
)
from zm_api.context import PlatformRegistry, Resolver
from zm_api.registry import ready_clients
from zm_worker import invites, notify, reminders, untaken, working_days

log = logging.getLogger("zm_worker.reconcile")


async def reconcile_all(older_than: float = 120.0) -> dict[str, Counter[str]]:
    """Client slug → counts of what happened (`committed`, `failed`, `skipped`, `error`, people
    `mirrored` or `mirror_failed`, and the invites `sent` or not sent)."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    mail = invites.client()
    out: dict[str, Counter[str]] = {}
    try:
        try:
            async with registry.engine().begin() as conn:
                await client_setup.expire(conn)  # issue 559: proposals nobody decided on
        except Exception:  # tidying: it must not stop the clients' own passes
            log.exception("expiring setup proposals failed")
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
        client_pauses = defaultdict(list)  # issue 732
        try:
            async with registry.engine().connect() as conn:
                over = await conn.execute(
                    text(
                        "select client_id, at, ended_at from platform.client_pauses"
                        " where ended_at is not null"
                    )
                )
                for p in over:
                    client_pauses[p.client_id].append((p.at, p.ended_at))
        except Exception:  # no table until the API's deploy makes it: not the clients' trouble
            log.exception("client pauses not read")
        for row in rows:
            # one Sentry isolation scope per client: its breadcrumbs stay out of the others' (#60)
            with sentry_sdk.isolation_scope() as scope:
                scope.set_tag("client", row.slug)
                try:
                    ctx = await resolver.context(row)
                    # issue 556: first, so that nothing below that fails can hold a deletion up
                    gone = await junk.carry_on(ctx)
                    await invites.report(ctx)  # #472: before the engine is asked for anything
                    out[row.slug] = gone + await tasks.reconcile(ctx, older_than=older_than)
                    out[row.slug] += await users.resync(ctx, older_than=older_than)
                    # #422: steps an older release's cases created since follow its org moves;
                    # #332: then every planned group move the engine missed, read before written
                    out[row.slug] += await org_moves.follow(ctx)
                    out[row.slug] += await org_moves.finish(ctx)
                    if mail is not None:
                        out[row.slug] += await invites.send(ctx, mail)
                    # issue 521: a resume cut short part-way, before anything reads its deadlines
                    out[row.slug] += await case_controls.finish_resumes(ctx)
                    # issue 514: a due date that moved with its field, then issue 257's working-day
                    # deadlines, so reminders read the real due
                    out[row.slug] += await working_days.follow_dates(ctx)
                    out[row.slug] += await working_days.adjust(ctx)
                    # issue 522: holidays added or removed since those were set
                    out[row.slug] += await working_days.follow_holidays(ctx)
                    # issue 720: and the steps with an agreed date, or a request for one
                    out[row.slug] += await more_time.follow(ctx)
                    # due_soon events are emitted every pass; the reminder email only with mail
                    out[row.slug] += await reminders.send(
                        ctx, mail, client_pauses=client_pauses[row.id]
                    )
                    # issue 256: a held task's holder's manager, when its escalation is due
                    out[row.slug] += await reminders.escalate_to_managers(ctx)
                    # issue 712: a step given to several people that none of them has taken
                    out[row.slug] += await untaken.announce(ctx)
                    # issue 503: an approval everyone is barred from goes to its fallback, before
                    # anyone is told of it
                    out[row.slug] += await barred.fall_back(ctx)
                    # #423: the client admins hear of steps no one can take, once a day a cause
                    out[row.slug] += await unreachable.announce(ctx)
                    # issue 756: and of cases a failure holds up, in the same way
                    out[row.slug] += await attention.announce(ctx)
                    # the bell fills without mail; mail rows wait until there is a sender (#231)
                    out[row.slug] += await notify.send(ctx, mail)
                    # issue 555: cases that ended long enough ago, where the flow says so
                    if away := await archives.sweep(ctx):
                        out[row.slug]["archived"] += away
                    # #367: "Reopen the stage" for the cases a finished move took
                    out[row.slug] += await migration.finish_reopens(ctx)
                    if not await migration.settle(ctx):
                        # issue 434: the open release change moves its sites here, one move per
                        # pass, once the running one is recorded
                        out[row.slug] += await release_change.carry_out(ctx)
                    # issue 844: sites at a waiting point go on once nothing they need is missing
                    out[row.slug] += await missing_approvals.sweep(ctx)
                except Exception:
                    log.exception("reconcile failed", extra={"client": row.slug})
                    out[row.slug] = Counter(error=1)
                    continue
                if out[row.slug]:
                    log.info("reconciled %s", dict(out[row.slug]), extra={"client": row.slug})
    finally:
        await resolver.aclose()  # also disposes the platform pool
        if mail is not None:
            await mail.aclose()
    return out


def run_once(older_than: float = 120.0) -> dict[str, Counter[str]]:
    return asyncio.run(reconcile_all(older_than))
