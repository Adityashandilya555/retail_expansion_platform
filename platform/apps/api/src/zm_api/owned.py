"""`GET /app/cases/{code}/owned` (issue 728): the cases that belong to a case, by the flow they are
of, for its page. The live release's `belongs_to` says which flows, and the pick saved on each case
is the only link, so cases started before the rule count too.

Read straight from the client's database, as `cases.stage_ends` and a lookup's picker do, and not
with `cases.list_cases`, which asks the engine for what this list doesn't show."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, preview, releases, tasks
from zm_api.context import ClientContext, ClientCtx, Preview, Viewer, client_router
from zm_api.errors import NotFound
from zm_api.lookups import CASE_STATUS_SQL
from zm_schema.owned import Owned, owned_flows

# the `like` is the index's own condition: without it every value of the client is read.
# `materialized`: the picks come first, or with old statistics Postgres goes through every case
OWNED_SQL = f"""
with p as materialized (
  select v.case_id, v.field from app.case_values v
  where v.value ->> 'source' like 'flow:%' and v.value ->> 'id' = :code and v.field = any(:fields)
    and not exists (select 1 from app.case_values l where l.case_id = v.case_id
      and l.field = v.field and (l.at, l.id) > (v.at, v.id))
)
select {tasks._CASE_COLUMNS} from app.cases join p on p.case_id = cases.id
where (flow_key, p.field) in
  (select * from unnest(cast(:flows as text[]), cast(:fields as text[])))
  and archived_at is null and junked_at is null and deleting_at is null
order by created_at desc, code desc
"""
"""The cases whose latest pick is the owner: a corrected one belongs to the new owner alone.
Found by its code, unique in the client, not by the flow the pick names: it may have moved since.
shortcut: every one is read and checked before the newest `cases.MAX_CASES` are kept, as the viewer
may see only some; fix when one case owns thousands: where a stage of their department is inside a
sub-flow, `cases._reach_of` asks the engine once for each case (2,000 took 2.4 s)."""

STATE_SQL = f"""
select c.code, cs.v as status,
  exists (select 1 from operaton.act_ru_execution e where e.id_ = c.process_instance_id) as running,
  array(select substr(a.act_id_, 6) from operaton.act_hi_actinst a
    where a.root_proc_inst_id_ = c.process_instance_id and a.act_type_ = 'callActivity'
      and a.act_id_ like 'call\\_%' and a.end_time_ is null) as open
from app.cases c {CASE_STATUS_SQL} where c.id = any(:ids)
"""
"""How each case stands, and its open stages, a sub-flow's inner ones too."""


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class OwnedCase(_Model):
    code: str
    title: str
    status: cases.CaseStatus
    stages: list[str]
    """The names of the stages it is in; of a case a stage closed or rejected, that stage."""


class OwnedCases(_Model):
    flow: str
    cases: list[OwnedCase]
    """Newest first, only those the viewer may open."""
    truncated: bool
    """More than these belong to it: the newest are listed."""


@dataclass(frozen=True)
class _Found:
    case: tasks.Case
    flow: Mapping[str, Any]
    workflow: Mapping[str, Any]
    titles: frozenset[str]
    """The fields its title may come from that the viewer may see."""


async def owned_by(ctx: ClientContext, user_id: UUID, code: str) -> list[OwnedCases]:
    """What belongs to the case `code`, a list for each flow whose cases can. 404 for a case the
    user may not open, like an unknown one. A case whose owner is a value they may not see isn't
    listed: the list itself would tell it."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        owner = (await tasks._cases_by_code(conn, [code])).get(code)
        active = await releases.active_release(conn)
        if owner is None:
            raise NotFound("No such case")
        flows = owned_flows(active.workflow, owner.flow) if active is not None else []
        theirs = await _owned(conn, owner, flows)
    may_open = await cases.openable(ctx, user_id, [owner, *theirs], me.levels)
    if owner.code not in may_open:
        raise NotFound("No such case")
    theirs = [c for c in theirs if c.code in may_open]
    async with ctx.db.connect() as conn:
        newly = tasks.hidden_fields(active.workflow, me.levels) if active is not None else set()
        found = await _shown(conn, theirs, dict(flows), me.levels, newly)
        listed = {f: [x for x in found if x.case.flow == f] for f, _ in flows}
        shown = {f: each[: cases.MAX_CASES] for f, each in listed.items()}
        kept = [x for each in shown.values() for x in each]
        ids = [x.case.id for x in kept]
        wanted = frozenset[str]().union(*(x.titles for x in kept))
        values = await cases._latest_values(conn, ids, wanted) if kept else {}
        rows = await conn.execute(text(STATE_SQL), {"ids": ids}) if kept else ()
        states = {r.code: r for r in rows}
    return [
        OwnedCases(
            flow=flow,
            cases=[
                _row(x, values.get(x.case.id, {}), states[x.case.code])
                for x in each
                if x.case.code in states  # else deleted for good meanwhile
            ],
            truncated=len(listed[flow]) > len(each),
        )
        for flow, each in shown.items()
    ]


async def _owned(conn: AsyncConnection, owner: tasks.Case, flows: list[Owned]) -> list[tasks.Case]:
    if not flows:
        return []
    rows = await conn.execute(
        text(OWNED_SQL),
        {
            "code": owner.code,
            "flows": [o.flow for o in flows],
            "fields": [o.field for o in flows],
        },
    )
    return [tasks.Case(**r) for r in rows.mappings()]


async def _shown(
    conn: AsyncConnection,
    found: list[tasks.Case],
    picks: Mapping[str, str],
    levels: Mapping[str, int],
    newly: Collection[str],
) -> list[_Found]:
    """Those of `found` whose owner the viewer may see, by each case's own release and the live one
    (`newly`), with what their title may say."""
    versions = {c.release_version for c in found}
    workflows = await tasks._workflows(conn, versions) if found else {}
    starts = await cases._start_forms(conn, versions) if found else {}
    kinds: dict[tuple[int, str], tuple[Mapping[str, Any], frozenset[str]]] = {}
    for version, key in {(c.release_version, c.flow) for c in found}:
        workflow = workflows[version]
        flow = tasks._flow(workflow, key)
        unseen = cases.unseen_fields(starts.get((version, key)), workflow, levels, newly)
        if flow is not None and picks[key] not in unseen:
            defs = workflow.get("fields", {})
            texts = {
                k
                for k in cases.start_fields(workflow, flow)
                if defs.get(k, {}).get("type") == "text"
            }
            kinds[version, key] = flow, frozenset(texts - unseen)
    return [
        _Found(c, kind[0], workflows[c.release_version], kind[1])
        for c in found
        if (kind := kinds.get((c.release_version, c.flow))) is not None
    ]


def _row(x: _Found, values: Mapping[str, Any], state: Any) -> OwnedCase:
    status = cases.case_status({"case_status": state.status})
    if state.status == "closed" and state.running:  # its clean-up steps are open (#526)
        status = "closing"
    ended = str(state.status or "").partition(":")[2]
    now = {ended} if ended else set(state.open)
    seen = {k: v for k, v in values.items() if k in x.titles}
    return OwnedCase(
        code=x.case.code,
        title=cases.title(x.workflow, x.flow, seen) or x.case.code,
        status=status,
        stages=[s["name"] for s in x.flow["stages"] if s["key"] in now],
    )


routes = client_router()


@routes.get("/cases/{code}/owned")
async def get_owned(code: str, ctx: ClientCtx, uid: Viewer) -> list[OwnedCases]:
    """The cases that belong to this one (issue 728), a list for each flow whose cases can, each
    the newest 500. Under a preview token: a few mock cases of each flow."""
    if isinstance(uid, Preview):
        view = await preview.open_view(ctx, uid)
        return [
            OwnedCases(
                flow=flow,
                cases=[
                    OwnedCase(
                        code=r.code,
                        title=r.title,
                        status=r.status,
                        stages=[s.name for s in r.stages if s.state == "open" or s.ended_case],
                    )
                    for r in rows
                ],
                truncated=False,
            )
            for flow, rows in preview.owned(view, code).items()
        ]
    return await owned_by(ctx, uid, code)
