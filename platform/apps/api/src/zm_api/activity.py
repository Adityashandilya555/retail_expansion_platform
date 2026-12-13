"""`GET /app/activity` (S3-40): what happened lately across the cases a person may see, for the
`activity_feed` block. One query over the client's own database: cases started, steps submitted
and stages finished (`app.wh_v2_stages`, the facts the KPIs use), newest first. As a case's own
activity, it says what, where, who and when, never a field value."""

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


_NEWEST = """
select c.code, c.flow_key, c.release_version, x.kind, x.what, x.outcome, x.at, u.name
from (
  select id as case_id, 'created' as kind, null as what, null as outcome, created_by as by_user,
    created_at as at from app.cases
  union all
  select case_id, 'submitted', task_def_key, outcome, submitted_by, created_at
    from app.submissions where status = 'committed'
  union all
  select case_id, 'stage_done', stage, null, null, ended_at
    from app.wh_v2_stages('-infinity') where end_state = 'completed'
) x
join app.cases c on c.id = x.case_id
left join app.users u on u.id = x.by_user
where (cast(:flow as text) is null or c.flow_key = :flow)
  and (cast(:every as boolean) or c.code = any(:codes))
order by x.at desc, x.kind, c.code
limit :n
"""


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
