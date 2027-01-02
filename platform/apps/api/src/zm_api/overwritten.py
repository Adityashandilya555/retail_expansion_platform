"""Where one step replaced another's answer in the client's own cases (issue 644): which field,
which steps, how often and when last, and whether a rule reads it. Setup's check
(`zm_schema.overwrite`) says where it may happen; this says where it did, in rehearsal and live.

Counted from `app.case_values`, whose rows of a field are its values one after another; each names
the submission it came with, a connector's, an event's and a rule table's too. Not counted: a
correction, missing details and handing a step over, which a person does on purpose; an imported
case's first values; and a step that changes its own answer, unless it is a for-each's, whose items
share the field. **No value ever leaves the database**: they are only compared in it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, releases, tasks
from zm_api.context import owner_router
from zm_api.drafts import OwnedClient
from zm_schema.models import WorkflowV1
from zm_schema.overwrite import rules_reading
from zm_schema.versioning import upgrade

MOST = 200
"""Rows an answer has at most, those that happened most first."""


class Overwritten(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    flow: str
    field: str
    label: str
    first: str
    """The step whose answer was replaced; `start`: the case's start form."""
    first_name: str
    then: str
    """The step that replaced it."""
    then_name: str
    times: int
    cases: int
    last_at: datetime
    rules: list[str]
    """The rules of the live release that read the field, in words; empty: none does."""


START = "start"
_FOUND = text(
    "with written as ("
    " select c.flow_key, v.case_id, v.field, v.value, v.at, v.release_version as version,"
    # the start form's answers have no submission: they are written with the case itself
    " coalesce(s.task_def_key, case when v.submission_id is null and v.at = c.created_at"
    f" and c.imported_ref is null and c.import_id is null then '{START}' end) as step,"
    " v.id from app.case_values v join app.cases c on c.id = v.case_id"
    " left join app.submissions s on s.id = v.submission_id),"
    " paired as (select *, lag(value) over w as had, lag(step) over w as before_step from written"
    " window w as (partition by case_id, field order by at, id))"
    " select flow_key as flow, field, before_step as first, step as then, version,"
    " count(*) as times, array_agg(distinct case_id) as cases, max(at) as last_at from paired"
    " where step is not null and before_step is not null"  # neither a correction nor an import
    " and value is distinct from had and had not in ('null'::jsonb, '\"\"'::jsonb, '[]'::jsonb)"
    " group by 1, 2, 3, 4, 5"
)


@dataclass
class _Sum:
    times: int
    cases: set[UUID]
    last_at: datetime


def called(workflow: Mapping[str, Any], flow: str, step: str) -> str:
    """The step's name in its own flow: another's decision may have the same key."""
    if step == START:
        return "Start form"
    own = [f for f in workflow["flows"] if f["key"] == flow]
    return cases.task_name({**workflow, "flows": own}, step)


async def listed(conn: AsyncConnection) -> list[Overwritten]:
    """The live release's names; a step or field it no longer has keeps its key. Whether a step was
    a for-each's is what the release of the time says: a fix since doesn't change what happened."""
    live = await releases.active_release(conn)
    if live is None:
        return []
    rows = (await conn.execute(_FOUND)).mappings().all()
    then = await tasks._workflows(conn, {r["version"] for r in rows})
    sums: dict[tuple[str, str, str, str], _Sum] = {}
    for r in rows:
        old = then.get(r["version"], {})
        if old.get("fields", {}).get(r["field"], {}).get("type") == "computed":
            continue
        if r["first"] == r["then"] and r["field"] not in tasks.each_filled(old, r["then"]):
            continue  # sent back and done again
        key = (r["flow"], r["field"], r["first"], r["then"])
        one = sums.setdefault(key, _Sum(0, set(), r["last_at"]))
        one.times += r["times"]
        one.cases |= set(r["cases"])
        one.last_at = max(one.last_at, r["last_at"])
    most = sorted(sums.items(), key=lambda x: (-x[1].times, -x[1].last_at.timestamp(), x[0]))
    workflow = live.workflow
    model = WorkflowV1.model_validate(upgrade(dict(workflow)), context={"draft": True})
    rules = {f.key: rules_reading(model, f) for f in model.flows}

    return [
        Overwritten(
            flow=flow,
            field=field,
            label=workflow.get("fields", {}).get(field, {}).get("label", field),
            first=first,
            first_name=called(workflow, flow, first),
            then=later,
            then_name=called(workflow, flow, later),
            times=one.times,
            cases=len(one.cases),
            last_at=one.last_at,
            rules=rules.get(flow, {}).get(field, []),
        )
        for (flow, field, first, later), one in most[:MOST]
    ]


routes = owner_router()


@routes.get("/clients/{client_id}/overwritten")
async def get_overwritten(client_id: UUID, ctx: OwnedClient) -> list[Overwritten]:
    """Where one step replaced another's answer in this client's cases, most often first. Names and
    counts only, never a value."""
    async with ctx.db.connect() as conn:
        return await listed(conn)
