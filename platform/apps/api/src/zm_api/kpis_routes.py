"""`GET /app/kpis` (S3-41): the HTTP side of `zm_api.kpis`."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import Query
from pydantic import BaseModel, ConfigDict

from zm_api import kpis, preview, releases, tasks
from zm_api.context import ClientCtx, Preview, Viewer, client_router
from zm_api.errors import NotFound

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class KpiPoint(_Model):
    period: date
    """The first day of the month, or the Monday of the week."""
    value: float


class KpiStageValue(_Model):
    stage: str
    name: str
    value: float
    """Days a run of the stage took (the KPI's `stat`); 0 when none ended in the range."""


class KpiValue(_Model):
    key: str
    label: str
    type: Literal["duration", "count", "open", "overdue", "stage_duration"]
    unit: Literal["count", "days"]
    value: float
    """Over the range: cases (`count`), or days (`duration`, `stage_duration`, rounded to 0.1);
    for `open` and `overdue`, how many are now."""
    previous: float | None
    """The same over the range just before (at its end for `open` and `overdue`); null unless
    the KPI compares (`compare: previous_period`)."""
    series: list[KpiPoint]
    """One point per month or week of the range, oldest first, 0 where nothing happened; empty
    unless the KPI has `per`."""
    stages: list[KpiStageValue] = []
    """`stage_duration`: the value per stage, in flow order."""


def _now() -> datetime:
    return datetime.now(UTC)


@routes.get("/kpis")
async def get_kpis(
    ctx: ClientCtx,
    uid: Viewer,
    keys: Annotated[str | None, Query(description="Comma-separated KPI keys; none: all.")] = None,
    range_: Annotated[str, Query(alias="range", pattern=r"^[1-9][0-9]?[mw]$")] = "12m",
) -> list[KpiValue]:
    """The active release's KPIs the user may see (each KPI's `visible_to`), those named in
    `keys` only when given, over `range`: `12m` is this month and the 11 before, `8w` this week
    and the 7 before. Counts and durations only, from the client's stage history; kept for 5
    minutes per client, keys and range. Under a preview token (S2-08): the draft's KPIs over
    made-up history."""
    wanted = [k for k in keys.split(",") if k] if keys is not None else None
    if isinstance(uid, Preview):
        draft = await preview.draft_release(ctx)
        shown = kpis.visible(draft.workflow.get("kpis", []), {uid.department: uid.level}, wanted)
        now = _now()
        found = kpis.compute(draft.workflow, shown, preview.kpi_facts(draft, now), now, range_)
        return [KpiValue.model_validate(v, from_attributes=True) for v in found]
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
        release = await releases.active_release(conn)
        if release is None:
            raise NotFound("Nothing has been published yet")
        shown = kpis.visible(release.workflow.get("kpis", []), me.levels, wanted)
        key = (ctx.client.slug, release.version, tuple(k["key"] for k in shown), range_)
        found = kpis.cached(key)
        if found is None:
            facts = await kpis.load_facts(conn) if shown else kpis.Facts([], [])
            found = kpis.compute(release.workflow, shown, facts, _now(), range_)
            kpis.remember(key, found)
    return [KpiValue.model_validate(v, from_attributes=True) for v in found]
