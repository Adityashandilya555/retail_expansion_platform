"""Release to client (issue 363): what a rehearsal made goes, before the client goes live.

The worker's `release` step runs `run`, the console's confirmation shows `preview`. In order, each
part safe to run again (a retry after a crash finds the earlier work done):
1. the engine: wait for its batches, delete the root instances (their called stage instances,
   tasks, external tasks, jobs and incidents go with them), then the process and decision
   history, then the test users and what was granted to them (the service account stays);
2. the vault, in one transaction: every case table, imports, the sample list rows, and the test
   users (`PURGE`); releases, the draft, its checks and the deployments stay. So do the data lists'
   rows the client typed or imported from a sheet (issue 736), but for the imported rows of the
   lists the owner chose to delete (`delete_lists`, kept on the worker's step for a retry);
3. the bucket: everything under `cases/` and `start/`;
4. the check: nothing of it is left (`leftovers`), or the step fails and runs again.

Operaton at v2.2.2: deleting a child instance cancels its parent's call activity
(AbstractDeleteProcessInstanceCmd.java:103-113), so roots only
(ProcessInstanceQueryDto.java:356-359), with `skipSubprocesses: false`, which otherwise orphans the
children (PvmAtomicOperationDeleteCascade.java:60-66). Runtime deletion keeps history
(AbstractDeleteProcessInstanceCmd.java:94), and history deletion leaves decisions
(HistoricProcessInstanceManager.java:85-104), so each gets its own call.
"""

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from zm_api import lookups, releases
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
TEST_USERS_TEXT = "select id::text from app.users where rehearsal"
COUNT_TEST_USERS = "select count(*) from app.users where rehearsal"
SAMPLE = "Sample "
"""A sample batch's `app.imports.file_name` starts with it (#360): "Sample 20 Store launch"."""
TYPED_SHOWN = 10
"""The most rows typed by hand the confirmation names in each list, newest first."""
IS_SAMPLE = f"i.kind = 'cases' and starts_with(i.file_name, '{SAMPLE}')"
# issue 736: a sample batch's rows, and those an undone sheet import left switched off (one a person
# brought back since is theirs again)
ALWAYS_GOES = f"(({IS_SAMPLE}) or (i.kind = 'list' and i.status = 'undone' and not active))"
# a row whose every value names a test person would be left blank; one blank before has no value to
# go by, and stays
ONLY_TEST_USERS = (
    f"coalesce((select bool_and(lower(e.v) in ({TEST_USERS_TEXT}))"
    ' from jsonb_each_text("values") e(k, v)), false)'
)
# and the sheets' rows of the lists chosen to go (:lists); any other row stays, one whose origin
# isn't clear too
ROWS_THAT_GO = (
    f"app.list_rows where {ONLY_TEST_USERS} or import_id in (select i.id from app.imports i"
    f" where {ALWAYS_GOES} or (i.kind = 'list' and list_key = any(cast(:lists as text[]))))"
)
# a kept row's `user` column may name a test person: that value goes, and its id from the label
FORGET_TEST_USERS = f"""
update app.list_rows r set
  "values" = (
    select coalesce(jsonb_object_agg(e.k, e.v), '{{}}') from jsonb_each(r."values") e(k, v)
    where lower(e.v #>> '{{}}') not in ({TEST_USERS_TEXT})
  ),
  label = btrim(regexp_replace(r.label, t.ids, '', 'gi'))
from (
  select '\\m(' || string_agg(u.id::text, '|') || ')\\M ?' as ids from ({TEST_USERS}) u
) t
where exists (
  select 1 from jsonb_each_text(r."values") e(k, v)
  where lower(e.v) in ({TEST_USERS_TEXT})
)
"""
DELETE_IMPORTS = "delete from app.imports"
PURGE = (
    # app.away doesn't cascade from its users; the list rows that go do so before their imports,
    # whose delete keeps the rest as the client's own (import_id set null)
    f"delete from app.away where user_id in ({TEST_USERS}) or cover in ({TEST_USERS})",
    f"delete from {ROWS_THAT_GO}",
    f"update app.list_rows set updated_by = null where updated_by in ({TEST_USERS})",
    # issue 494: a rehearsal admin's limits go too, back to the published ones
    f"delete from app.limit_changes where changed_by in ({TEST_USERS})",
    *(f"delete from app.{table}" for table in CASE_TABLES),
    FORGET_TEST_USERS,  # after the count before the imports go, which reads who a row names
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


class ListPreview(BaseModel):
    """A data list's rows that Release keeps (issue 736), or that a compulsory field needs."""

    key: str
    label: str
    imported: int
    """Rows from the client's own sheets: kept, unless the owner chooses to delete them."""
    imported_active: int
    files: list[str]
    """Their names, an import that stopped part-way marked as not finished."""
    typed: int
    """Rows typed by hand, always kept."""
    typed_active: int
    typed_rows: list[str]
    """The newest ones' first column only: the others may hold a bank account."""
    compulsory: bool
    """A compulsory field picks from it: with no active row left its form can't be sent."""


class ReleasePreview(BaseModel):
    """What Release removes, and the data lists it keeps, for the console's confirmation."""

    users: int
    cases: list[VersionCases]
    instances: int
    imports: int
    notifications: int
    list_rows: int
    """Those of the sample batches, of undone imports, and naming only test people."""
    lists: list[ListPreview]
    schedule_runs: int
    date_rule_runs: int


def _compulsory(workflow: dict[str, Any], forms: dict[str, Any]) -> set[str]:
    """The data lists a form's compulsory fields pick from, those a rule makes compulsory too."""
    fields: set[str] = set()
    for form in forms.values():
        schema = form.get("schema", {})
        fields |= set(schema.get("required", []))
        fields |= {k for k, p in schema.get("properties", {}).items() if "x-zm-required-if" in p}
        for section in schema.get("x-zm-layout", []):
            if "required_if" in section:
                fields |= {cell["field"] for row in section["rows"] for cell in row}
    sources = (lookups.source_of(workflow, f) for f in fields)
    return {s.key for s in sources if s is not None and s.kind == "list"}


async def _lists(conn: AsyncConnection) -> list[ListPreview]:
    active = await releases.active_release(conn)
    workflow, forms = (active.workflow, active.forms) if active else ({}, {})
    # a person's id names nothing
    columns = {x["key"]: x["columns"][0] for x in workflow.get("lists", [])}
    first = {k: c["key"] for k, c in columns.items() if c.get("type") != "user"}
    rows = await conn.execute(
        text(
            "select list_key, count(*) filter (where sheet) as imported,"
            " count(*) filter (where sheet and active) as imported_active,"
            " coalesce(array_agg(distinct file) filter (where sheet), '{}') as files,"
            " count(*) filter (where not sheet) as typed,"
            " count(*) filter (where not sheet and active) as typed_active,"
            " to_jsonb((array_agg(name order by updated_at desc, id)"
            "  filter (where not sheet and name is not null))[1:cast(:shown as int)]) as typed_rows"
            ' from (select r.*, r."values" -> (cast(:first as jsonb) ->> r.list_key) as name,'
            "  i.file_name || case when i.status = 'running' then ' (import not finished: '"
            "  || i.position || ' of ' || i.total || ')' else '' end as file,"
            "  coalesce(i.kind = 'list', false) as sheet"
            "  from app.list_rows r left join app.imports i on i.id = r.import_id"
            f"  where not {ONLY_TEST_USERS} and (i.id is null or not {ALWAYS_GOES})) kept"
            " group by list_key"
        ),
        {"shown": TYPED_SHOWN, "first": json.dumps(first)},
    )
    kept = {
        r["list_key"]: {**r, "typed_rows": [lookups._text(v) for v in r["typed_rows"] or []]}
        for r in rows.mappings()
    }
    labels = {x["key"]: x["label"] for x in workflow.get("lists", [])}
    needed = _compulsory(workflow, forms)
    none = {"imported": 0, "imported_active": 0, "files": [], "typed": 0, "typed_active": 0}
    return [
        ListPreview(
            **{**none, "typed_rows": [], **kept.get(key, {})},
            key=key,
            label=labels.get(key, key),
            compulsory=key in needed,
        )
        for key in dict.fromkeys([*labels, *sorted(kept)])
        if key in kept or key in needed
    ]


async def unknown_lists(db: AsyncEngine, keys: Sequence[str]) -> list[str]:
    """Those of `keys` that are no list of the release and hold no row."""
    async with db.connect() as conn:
        active = await releases.active_release(conn)
        held = await conn.execute(text("select distinct list_key from app.list_rows"))
        known = set(held.scalars())
    if active:
        known |= {x["key"] for x in active.workflow.get("lists", [])}
    return sorted(set(keys) - known)


async def preview(ctx: ClientContext) -> ReleasePreview:
    async with ctx.db.connect() as conn:

        async def count(sql: str, **params: Any) -> int:
            return (await conn.execute(text(sql), params)).scalar_one()

        versions = await conn.execute(
            text("select release_version, count(*) from app.cases group by 1 order by 1")
        )
        return ReleasePreview(
            users=await count(COUNT_TEST_USERS),
            cases=[VersionCases(version=v, cases=n) for v, n in versions],
            instances=await ctx.operaton.count("process-instance", rootProcessInstances="true"),
            imports=await count("select count(*) from app.imports"),
            notifications=await count("select count(*) from app.notifications"),
            list_rows=await count(f"select count(*) from {ROWS_THAT_GO}", lists=[]),
            lists=await _lists(conn),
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


async def purge_vault(db: AsyncEngine, delete_lists: Sequence[str] = ()) -> None:
    async with db.begin() as conn:
        for statement in PURGE:
            if statement == DELETE_IMPORTS:  # after it, nothing says where a row came from
                left = await conn.execute(
                    text(f"select count(*) from {ROWS_THAT_GO}"), {"lists": list(delete_lists)}
                )
                if n := left.scalar_one():
                    raise RuntimeError(f"Still there before the imports go: list rows {n}")
            params = {"lists": list(delete_lists)} if ":lists" in statement else {}
            await conn.execute(text(statement), params)


async def purge_bucket(storage: Storage | None) -> int:
    """How many files went; none without a bucket (qsr-local)."""
    if storage is None:
        return 0
    keys = [key for prefix in BUCKET_PREFIXES for key, _ in await storage.list_objects(prefix)]
    return await storage.delete_many(keys) if keys else 0


async def leftovers(op: OperatonClient, db: AsyncEngine) -> dict[str, int]:
    """What is still there, by where; empty once the purge is complete. The list rows that go are
    counted inside `purge_vault`."""
    found = {resource: await op.count(resource) for resource in ENGINE_COUNTS}
    async with db.connect() as conn:
        for name, sql in (
            *((f"app.{t}", f"select count(*) from app.{t}") for t in CASE_TABLES),
            ("test users", COUNT_TEST_USERS),
        ):
            found[name] = (await conn.execute(text(sql))).scalar_one()
    return {name: n for name, n in found.items() if n}


async def run(
    ctx: ClientContext, wait: Wait, beat: Callable[[], None], delete_lists: Sequence[str] = ()
) -> None:
    """Purge, then check; raises while anything is left. The test users are read before the vault
    loses them, so a retry after the vault's purge has none left to remove from the engine, as the
    engine's purge ran first. `beat` runs between the parts: the worker's claim stays its own."""
    async with ctx.db.connect() as conn:
        users = [str(u) for u in (await conn.execute(text(TEST_USERS))).scalars()]
    await purge_engine(ctx.operaton, users, wait)
    beat()
    await purge_vault(ctx.db, delete_lists)
    beat()
    await purge_bucket(ctx.storage)
    beat()
    left = await leftovers(ctx.operaton, ctx.db)
    if left:
        raise RuntimeError(
            "Still there after the purge: " + ", ".join(f"{name} {n}" for name, n in left.items())
        )
