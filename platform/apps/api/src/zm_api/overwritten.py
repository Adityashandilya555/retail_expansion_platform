"""Where one step replaced another's answer in the client's own cases (issue 644): which field,
which steps, how often and when last, and whether a rule reads it. Setup's check
(`zm_schema.overwrite`) says where it may happen; this says where it did, in rehearsal and live.

Counted from `app.case_values`, whose rows of a field are its values one after another; each names
the submission it came with, a connector's, an event's and a rule table's too. Not counted: a
correction, missing details and handing a step over, which a person does on purpose; an imported
case's first values; and a step that changes its own answer, unless it is a for-each's, whose items
share the field. **No value ever leaves the database**: they are only compared in it."""

from collections.abc import Mapping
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


_FOUND = text(
    "with written as ("
    " select c.flow_key, v.case_id, v.field, v.value, v.at, s.task_def_key as step,"
    " lag(v.value) over w as had, lag(s.task_def_key) over w as before_step"
    " from app.case_values v join app.cases c on c.id = v.case_id"
    " left join app.submissions s on s.id = v.submission_id"
    " window w as (partition by v.case_id, v.field order by v.at, v.id))"
    " select flow_key as flow, field, before_step as first, step as then, count(*) as times,"
    " count(distinct case_id) as cases, max(at) as last_at from written"
    " where step is not null and before_step is not null"  # neither a correction nor an import
    " and value is distinct from had and had not in ('null'::jsonb, '\"\"'::jsonb, '[]'::jsonb)"
    " group by 1, 2, 3, 4 order by times desc, last_at desc, 1, 2, 3, 4"
)


def _names(workflow: Mapping[str, Any], flow: str) -> dict[str, str]:
    """Each step's name by id, approval steps' too."""
    out = {"start": "Start form"}
    found = tasks._flow(workflow, flow)
    for t in tasks._flow_tasks(found) if found else ():
        out |= {t["id"]: t["name"]} | cases.approver_forms(workflow, t)
    return out


async def listed(conn: AsyncConnection) -> list[Overwritten]:
    """Newest names: the live release's; a step or field it no longer has keeps its key."""
    live = await releases.active_release(conn)
    if live is None:
        return []
    workflow, fields = live.workflow, live.workflow.get("fields", {})
    model = WorkflowV1.model_validate(upgrade(dict(workflow)), context={"draft": True})
    rules = {f.key: rules_reading(model, f) for f in model.flows}
    names = {f.key: _names(workflow, f.key) for f in model.flows}
    out = []
    for r in (await conn.execute(_FOUND)).mappings():
        if fields.get(r["field"], {}).get("type") == "computed":
            continue
        if r["first"] == r["then"] and r["field"] not in tasks.each_filled(workflow, r["then"]):
            continue  # sent back and done again
        called = names.get(r["flow"], {})
        out.append(
            Overwritten(
                **r,
                label=fields.get(r["field"], {}).get("label", r["field"]),
                first_name=called.get(r["first"], r["first"]),
                then_name=called.get(r["then"], r["then"]),
                rules=rules.get(r["flow"], {}).get(r["field"], []),
            )
        )
        if len(out) == MOST:
            break
    return out


routes = owner_router()


@routes.get("/clients/{client_id}/overwritten")
async def get_overwritten(client_id: UUID, ctx: OwnedClient) -> list[Overwritten]:
    """Where one step replaced another's answer in this client's cases, most often first. Names and
    counts only, never a value."""
    async with ctx.db.connect() as conn:
        return await listed(conn)
