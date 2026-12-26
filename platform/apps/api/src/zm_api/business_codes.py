"""A case's business code (issue 482): the value of its flow's `case_code.field`, e.g. a CA code.

The case code (`MX-0054`) names a case for good: it is the engine's business key. A business code is
a second name for people and other systems, which the case has once the field is filled. It is read
by the live release's rules, whichever release the case runs on. The field's own unique rule keeps
two cases of a flow from sharing one, and its reservations (`app.unique_values`, #481) find the
case: whatever the rule takes as the same value names the same case ("ca 101" is `CA-101`), and a
case whose state the rule doesn't count no longer has it.

A case code wins over a business code that reads the same. Two flows may use one value, each for a
case of its own: then it names neither, unless only one of them is meant (`among`).
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import releases, tasks, uniques
from zm_api.context import ClientContext
from zm_schema.uniques import code_field, code_rule, code_text, fingerprint


def shown(workflow: Mapping[str, Any], flow: str, values: Mapping[str, Any]) -> str | None:
    """A case's business code by the live `workflow`, from the `values` its viewer may see."""
    field = code_field(workflow, flow)
    return None if field is None else code_text(values.get(field))


def _typed(field: Mapping[str, Any], code: str) -> Any:
    """`code` as the field holds it: a number field's as a number."""
    if field.get("type") == "text":
        return code
    try:
        return Decimal(code)
    except InvalidOperation:
        return None


async def find(
    conn: AsyncConnection, code: str, among: Collection[str] | None = None
) -> list[tasks.Case]:
    """The cases `code` is the business code of, at most one per flow. `among`: the flows meant,
    when any of the found ones is of these."""
    live = await releases.active_release(conn)
    if live is None or not code.strip():
        return []
    held: dict[str, str] = {}  # case code -> the field that names it so
    for flow in live.workflow.get("flows", []):
        rule = code_rule(live.workflow, flow["key"])
        if rule is None:
            continue
        [field] = rule.fields
        value = fingerprint(rule, {field: _typed(live.workflow["fields"].get(field) or {}, code)})
        if value is not None:
            for found in (await uniques.holders(conn, rule, {value})).values():
                held[found] = field
    if not held:
        return []
    cases = [
        c
        for c in (await tasks._cases_by_code(conn, held)).values()
        # a rule may cover a flow whose own code is another field, or none
        if code_field(live.workflow, c.flow) == held[c.code]
    ]
    return [c for c in cases if among and c.flow in among] or cases


async def on_tasks(
    ctx: ClientContext, user_id: UUID, items: Sequence[tasks.TaskItem]
) -> list[tasks.TaskItem]:
    """The listed tasks, each with its case's business code if the user may see that field."""
    from zm_api import cases  # it reads this module

    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        fields = {i.flow: code_field(live.workflow, i.flow) for i in items} if live else {}
        coded = {i.case_code for i in items if fields.get(i.flow)}
        if live is None or not coded:
            return list(items)
        found = await tasks._cases_by_code(conn, coded)
        versions = {c.release_version for c in found.values()}
        workflows = await tasks._workflows(conn, versions)
        starts = await cases._start_forms(conn, versions)
        levels = (await tasks.person(conn, user_id)).levels
        named = {f for f in fields.values() if f}
        values = await cases._latest_values(conn, [c.id for c in found.values()], named)
    newly = tasks.hidden_fields(live.workflow, levels)
    blind = {
        (v, f): cases.unseen_fields(starts.get((v, f)), workflows[v], levels, newly)
        for v, f in {(c.release_version, c.flow) for c in found.values()}
    }
    codes = {
        c.code: shown(live.workflow, c.flow, values.get(c.id, {}))
        for c in found.values()
        if fields.get(c.flow) not in blind[c.release_version, c.flow]
    }
    return [replace(i, business_code=codes.get(i.case_code)) for i in items]
