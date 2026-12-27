"""A case's business code (issue 482): the value of its flow's `case_code.field`, e.g. a CA code.

The case code (`MX-0054`) names a case for good: it is the engine's business key. A business code is
a second name for people and other systems, which the case has once the field is filled. It is read
by the live release's rules, whichever release the case runs on. The field's own unique rule keeps
new cases of a flow from sharing one, and its reservations (`app.unique_values`, #481) find the
case: whatever the rule takes as the same value names the same case ("ca 101" is `CA-101`), and a
case whose state the rule doesn't count no longer has it.

A case code wins over a business code that reads the same. Several cases may have one value: of two
flows, each for a case of its own, or of one flow, when the owner kept a clash that was there before
the rule. Then it names none of them, unless the caller knows which is meant (`find`'s callers).
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import releases, tasks, uniques
from zm_api.context import ClientContext
from zm_schema.uniques import code_field, code_rule, code_text, fingerprint

PLAIN = re.compile(r"[+-]?[0-9]{1,30}(\.[0-9]{1,30})?")


def shown(workflow: Mapping[str, Any], flow: str, values: Mapping[str, Any]) -> str | None:
    """A case's business code by the live `workflow`, from the `values` its viewer may see."""
    field = code_field(workflow, flow)
    return None if field is None else code_text(values.get(field))


def _typed(field: Mapping[str, Any], code: str) -> Any:
    """`code` as the field holds it: a number field's as a number, written plainly (an exponent
    could name a number too large to work with)."""
    if field.get("type") == "text":
        return code
    return Decimal(code.strip()) if PLAIN.fullmatch(code.strip()) else None


def names(workflow: Mapping[str, Any], flow: str, value: Any, code: str) -> bool:
    """Whether `code` is the business code of a case of `flow` whose field holds `value`, as its
    rule compares them."""
    rule = code_rule(workflow, flow)
    if rule is None:
        return False
    [field] = rule.fields
    typed = _typed(workflow["fields"].get(field) or {}, code)
    asked = fingerprint(rule, {field: typed})
    return asked is not None and asked == fingerprint(rule, {field: value})


async def find(conn: AsyncConnection, code: str) -> list[tasks.Case]:
    """Every case `code` is the business code of, by case code."""
    live = await releases.active_release(conn)
    if live is None or not code.strip():
        return []
    held: dict[str, set[str]] = {}  # case code -> the fields it holds this in
    for flow in live.workflow.get("flows", []):
        rule = code_rule(live.workflow, flow["key"])
        if rule is None:
            continue
        [field] = rule.fields
        value = fingerprint(rule, {field: _typed(live.workflow["fields"].get(field) or {}, code)})
        if value is not None:
            for found in await uniques.every_holder(conn, rule, value):
                held.setdefault(found, set()).add(field)
    if not held:
        return []
    cases = await tasks._cases_by_code(conn, held)
    return [
        c
        for c in (cases[k] for k in sorted(cases))
        # a rule may cover a flow whose own code is another field, or none
        if code_field(live.workflow, c.flow) in held[c.code]
    ]


async def on_tasks(
    ctx: ClientContext, user_id: UUID, items: Sequence[tasks.TaskItem]
) -> list[tasks.TaskItem]:
    """The listed tasks, each with its case's business code if the user may see that field."""
    codes = await seen_by(ctx, user_id, {(i.case_code, i.flow) for i in items})
    return [replace(i, business_code=codes.get(i.case_code)) for i in items] if codes else [*items]


async def seen_by(
    ctx: ClientContext, user_id: UUID, listed: Iterable[tuple[str, str]]
) -> dict[str, str | None]:
    """Case code -> business code, of the `listed` cases (each with its flow) whose flow has one,
    as far as the user may see that field."""
    from zm_api import cases  # it reads this module

    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        of = list(listed)
        fields = {flow: code_field(live.workflow, flow) for _, flow in of} if live else {}
        coded = {code for code, flow in of if fields.get(flow)}
        if live is None or not coded:
            return {}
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
    return {
        c.code: shown(live.workflow, c.flow, values.get(c.id, {}))
        for c in found.values()
        if fields.get(c.flow) not in blind[c.release_version, c.flow]
    }
