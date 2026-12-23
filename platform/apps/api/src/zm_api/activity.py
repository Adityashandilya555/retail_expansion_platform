"""`GET /app/activity` (S3-40): what happened lately across the cases a person may see, for the
`activity_feed` block. One query over the client's own database: cases started, steps submitted
and stages finished, newest first. As a case's own activity, it says what, where, who and when,
never a field value."""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from zm_api import approvals, cases, preview, tasks
from zm_api.context import ClientCtx, Preview, Viewer, client_router
from zm_api.kpis_routes import _mine

routes = client_router()

Kind = Literal["created", "submitted", "stage_done"]


class ActivityOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    case_code: str
    flow: str
    kind: Kind
    at: datetime
    stage: str | None = None
    """`stage_done`: the stage's name."""
    task_name: str | None = None
    """`submitted`: the step's name."""
    outcome: str | None = None
    """`submitted`: the button picked, by its label ("Approved", "Send back to Due diligence")."""
    by_name: str | None = None
    """Who; null for the system."""


_SEEN = (
    "c.archived_at is null and (cast(:flow as text) is null or c.flow_key = :flow)"
    " and (:every or c.code = any(:codes))"
)
_NEWEST = f"""
select c.code, c.flow_key, c.release_version, x.kind, x.what, x.outcome, x.at, u.name
from (
  (select c.id as case_id, 'created' as kind, null as what, null as outcome,
     c.created_by as by_user, c.created_at as at
   from app.cases c where {_SEEN}
   order by c.created_at desc, c.code limit :n)
  union all
  (select s.case_id, 'submitted', s.task_def_key, s.outcome, s.submitted_by, s.created_at
   from app.submissions s join app.cases c on c.id = s.case_id
   where s.status = 'committed' and {_SEEN}
   order by s.created_at desc, c.code limit :n)
  union all
  (select i.case_id, 'stage_done', i.stage, null, null, i.ended_at
   from app.case_stage_imports i join app.cases c on c.id = i.case_id
   where i.ended_at is not null and {_SEEN}
   order by i.ended_at desc, c.code limit :n)
  union all
  (select c.id, 'stage_done', substr(a.act_id_, 6), null, null, a.end_time_ at time zone 'UTC'
   from operaton.act_hi_actinst a
   join (
     select id as case_id, process_instance_id as instance_id from app.cases
     union all
     select i.case_id, i.instance_id from app.case_instances i
     where not exists (select 1 from app.cases n where n.process_instance_id = i.instance_id)
   ) r on r.instance_id = a.root_proc_inst_id_
   join app.cases c on c.id = r.case_id
   where a.act_type_ = 'callActivity' and a.act_id_ like 'call\\_%' and a.end_time_ is not null
     and a.act_inst_state_ is distinct from 2 and not exists (
       select 1 from operaton.act_hi_varinst v
       where v.proc_inst_id_ = a.call_proc_inst_id_
         and v.name_ = substr(a.act_id_, 6) || '_result' and v.text_ = 'rejected'
     ) and {_SEEN}
   order by a.end_time_ desc, c.code limit :n)
) x
join app.cases c on c.id = x.case_id
left join app.users u on u.id = x.by_user
order by x.at desc, x.kind, c.code
limit :n
"""
"""Each kind stops at its own newest `:n`, so a home page doesn't read the client's whole history.
A finished stage is what `app.wh_v2_stages` (the KPIs' facts) calls `completed`, read straight from
the engine's history: that function builds every run of every case before anything can cut it."""


def _items(
    rows: Iterable[Mapping[str, Any]], workflows: Mapping[int, Mapping[str, Any]], limit: int
) -> list[ActivityOut]:
    """The rows in words, each by its case's own release. A sub-flow use's run is left out: the
    end of its last inner stage says the same."""
    out = []
    for r in rows:
        wf, kind, what = workflows[r["release_version"]], r["kind"], r["what"]
        stages = {s["key"]: s["name"] for f in tasks.flat_flows(wf) for s in f["stages"]}
        if kind == "stage_done" and what not in stages:
            continue
        out.append(
            ActivityOut(
                case_code=r["code"],
                flow=r["flow_key"],
                kind=kind,
                at=r["at"],
                stage=stages[what] if kind == "stage_done" else None,
                task_name=cases.task_name(wf, what) if kind == "submitted" else None,
                outcome=approvals.outcome_label(wf, what, r["outcome"]),
                by_name=r["name"],
            )
        )
    return out[:limit]


@routes.get("/activity")
async def list_activity(
    ctx: ClientCtx,
    uid: Viewer,
    flow: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> list[ActivityOut]:
    """The newest events of the cases the user may see: started, a step submitted, a stage done.
    Under a preview token: the draft's made-up cases."""
    if isinstance(uid, Preview):
        return _of_preview(await preview.open_view(ctx, uid), flow, limit)
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
    codes = await _mine(ctx, uid, me.levels)
    async with ctx.db.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(_NEWEST),
                    {
                        "flow": flow,
                        "every": codes is None,
                        "codes": sorted(codes or ()),
                        # a sub-flow use's run is dropped, and each comes with an inner stage's
                        "n": limit * 2,
                    },
                )
            )
            .mappings()
            .all()
        )
        workflows = await tasks._workflows(conn, {r["release_version"] for r in rows})
    return _items(rows, workflows, limit)


def _of_preview(view: preview.View, flow: str | None, limit: int) -> list[ActivityOut]:
    names = {s["key"]: s["name"] for f in tasks.flat_flows(view.workflow) for s in f["stages"]}
    found = [
        ActivityOut(
            case_code=s.row.code,
            flow=s.row.flow,
            kind=e.kind,
            at=e.at,
            stage=names.get(e.stage or "") if e.kind == "stage_done" else None,
            task_name=e.task_name if e.kind == "submitted" else None,
            by_name=e.by_name,
        )
        for s in preview._seen(view)
        for e in s.case.events
        if flow in (None, s.row.flow) and e.kind in ("created", "submitted", "stage_done")
    ]
    return sorted(found, key=lambda a: a.at, reverse=True)[:limit]
