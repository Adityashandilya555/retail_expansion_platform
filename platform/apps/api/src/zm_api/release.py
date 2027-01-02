"""Release to client (issue 363): what a rehearsal made goes, before the client goes live.

The worker's `release` step runs `run`, the console's confirmation shows `preview`. In order, each
part safe to run again (a retry after a crash finds the earlier work done):
1. the engine: wait for its batches, delete the root instances (their called stage instances,
   tasks, external tasks, jobs and incidents go with them), then the process and decision
   history, then the test users and what was granted to them (the service account stays);
2. the vault, in one transaction: every case table, imports, the imported list rows, and the test
   users (`PURGE`); releases, the draft, its checks and the deployments stay;
3. the bucket: everything under `cases/` and `start/`;
4. the check: nothing of it is left (`leftovers`), or the step fails and runs again.

Operaton at v2.2.2: deleting a child instance cancels its parent's call activity
(AbstractDeleteProcessInstanceCmd.java:103-113), so roots only
(ProcessInstanceQueryDto.java:356-359), with `skipSubprocesses: false`, which otherwise orphans the
children (PvmAtomicOperationDeleteCascade.java:60-66). Runtime deletion keeps history
(AbstractDeleteProcessInstanceCmd.java:94), and history deletion leaves decisions
(HistoricProcessInstanceManager.java:85-104), so each gets its own call.
"""

from collections.abc import Awaitable, Callable

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_api.operaton import OperatonClient
from zm_api.storage import Storage

REASON = "Released to the client: the rehearsal is removed"
# Every client table of case data, emptied whole, in this order. Most cascade from app.cases; each
# is named so the guard test (test_release_unit) fails on a new table with a case id it lacks.
CASE_TABLES = (
    "events_inbox",
    "notifications",
    "events",
    "schedule_runs",
    "date_rule_runs",
    "case_migrations",
    "case_repairs",
    "case_instances",
    "case_links",
    "case_controls",
    "case_statuses",
    "case_pauses",
    "case_deletions",  # #556, its log lines too
    "deleted_counts",
    "case_escalations",
    "case_broadcasts",
    "case_stage_imports",
    "comments",
    "value_corrections",
    "overwrite_reviews",
    "task_delegations",
    "step_drafts",
    "task_reassignments",
    "deadline_extensions",
    "files",
    "unique_values",  # #481: before the submissions they name
    "case_values",
    "missing_details",  # #424: after the values that name them
    "missing_approvals",
    "submissions",
    "cases",
    "imports",
    "case_counters",  # a live client's first site is number 1 again
    "sla_notices",  # keyed by the rehearsal's engine tasks
    "sla_adjusted",
)
TEST_USERS = "select id from app.users where rehearsal"
COUNT_TEST_USERS = "select count(*) from app.users where rehearsal"
COUNT_IMPORTED_ROWS = "select count(*) from app.list_rows where import_id is not null"
PURGE = (
    # app.away doesn't cascade from its users; the imported rows go before their imports, whose
    # delete would keep them as the client's own (import_id set null)
    f"delete from app.away where user_id in ({TEST_USERS}) or cover in ({TEST_USERS})",
    "delete from app.list_rows where import_id is not null",
    # issue 494: a rehearsal admin's limits go too, back to the published ones
    f"delete from app.limit_changes where changed_by in ({TEST_USERS})",
    *(f"delete from app.{table}" for table in CASE_TABLES),
    "delete from app.users where rehearsal",
)
ENGINE_COUNTS = (
    "process-instance",
    "history/process-instance",
    "external-task",
    "incident",
    "history/decision-instance",
)
BUCKET_PREFIXES = ("cases/", "start/")

Wait = Callable[[], Awaitable[None]]
"""Between two looks at the engine's batches: sleeps, and raises once it has waited too long."""


class VersionCases(BaseModel):
    version: int
    cases: int


class ReleasePreview(BaseModel):
    """What Release removes, for the console's confirmation."""

    users: int
    cases: list[VersionCases]
    instances: int
    imports: int
    notifications: int
    list_rows: int
    schedule_runs: int
    date_rule_runs: int


async def preview(ctx: ClientContext) -> ReleasePreview:
    async with ctx.db.connect() as conn:

        async def count(sql: str) -> int:
            return (await conn.execute(text(sql))).scalar_one()

        versions = await conn.execute(
            text("select release_version, count(*) from app.cases group by 1 order by 1")
        )
        return ReleasePreview(
            users=await count(COUNT_TEST_USERS),
            cases=[VersionCases(version=v, cases=n) for v, n in versions],
            instances=await ctx.operaton.count("process-instance", rootProcessInstances="true"),
            imports=await count("select count(*) from app.imports"),
            notifications=await count("select count(*) from app.notifications"),
            list_rows=await count(COUNT_IMPORTED_ROWS),
            schedule_runs=await count("select count(*) from app.schedule_runs"),
            date_rule_runs=await count("select count(*) from app.date_rule_runs"),
        )


async def _settled(op: OperatonClient, wait: Wait) -> None:
    while await op.count("batch"):
        await wait()


async def purge_engine(op: OperatonClient, user_ids: list[str], wait: Wait) -> None:
    await _settled(op, wait)  # a move of sites (issue 66) finishes first
    if await op.count("process-instance", rootProcessInstances="true"):
        query = {"rootProcessInstances": True}
        await op.delete_async(
            "process-instance",
            {
                "processInstanceQuery": query,
                "skipSubprocesses": False,
                "skipCustomListeners": True,
                "skipIoMappings": True,
                "deleteReason": REASON,
            },
        )
        await _settled(op, wait)
    for resource, query in (
        ("history/process-instance", "historicProcessInstanceQuery"),
        ("history/decision-instance", "historicDecisionInstanceQuery"),
    ):
        if await op.count(resource):
            await op.delete_async(resource, {query: {}, "deleteReason": REASON})
            await _settled(op, wait)
    for user_id in user_ids:
        try:
            await op.delete_user(user_id)
        except NotFound:
            pass
        for granted in await op.authorizations_of(user_id):
            await op.delete_authorization(granted["id"])


async def purge_vault(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        for statement in PURGE:
            await conn.execute(text(statement))


async def purge_bucket(storage: Storage | None) -> int:
    """How many files went; none without a bucket (qsr-local)."""
    if storage is None:
        return 0
    keys = [key for prefix in BUCKET_PREFIXES for key, _ in await storage.list_objects(prefix)]
    return await storage.delete_many(keys) if keys else 0


async def leftovers(op: OperatonClient, db: AsyncEngine) -> dict[str, int]:
    """What is still there, by where; empty once the purge is complete."""
    found = {resource: await op.count(resource) for resource in ENGINE_COUNTS}
    async with db.connect() as conn:
        for name, sql in (
            *((f"app.{t}", f"select count(*) from app.{t}") for t in CASE_TABLES),
            ("test users", COUNT_TEST_USERS),
            ("imported list rows", COUNT_IMPORTED_ROWS),
        ):
            found[name] = (await conn.execute(text(sql))).scalar_one()
    return {name: n for name, n in found.items() if n}


async def run(ctx: ClientContext, wait: Wait, beat: Callable[[], None]) -> None:
    """Purge, then check; raises while anything is left. The test users are read before the vault
    loses them, so a retry after the vault's purge has none left to remove from the engine, as the
    engine's purge ran first. `beat` runs between the parts: the worker's claim stays its own."""
    async with ctx.db.connect() as conn:
        users = [str(u) for u in (await conn.execute(text(TEST_USERS))).scalars()]
    await purge_engine(ctx.operaton, users, wait)
    beat()
    await purge_vault(ctx.db)
    beat()
    await purge_bucket(ctx.storage)
    beat()
    left = await leftovers(ctx.operaton, ctx.db)
    if left:
        raise RuntimeError(
            "Still there after the purge: " + ", ".join(f"{name} {n}" for name, n in left.items())
        )
