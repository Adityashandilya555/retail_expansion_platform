"""The engine's copies of a value follow the one the case has.

`app.case_values` has the case's values, the latest counting. The engine's rules read routing
variables, and each running stage of the case has a copy of its own, taken as it started and given
back as it ends. A field that two steps fill while both may be open (stages side by side, a step
beside its stage, issue 507) would so be left with whichever copy was given back last, not with the
value saved last. A stage's watch (#249) may read a field that only a step of another stage fills:
its own copy would never change (issue 753). So whatever saves such a field, a submission, an event,
a connector or a rule table, tells every running instance of the case, within `reassign.moving`:

- the case's main process (and the sub-flow the step is in) before the engine completes the step: a
  rule after it may run in that same call. Neither has a watch, but a stage waiting there for its
  `run_if` (#483) may start on the value: so an event nobody waits for tells it nothing;
- the other stages once the step is complete: a watch of theirs may close the case on the value
  (#392), which must not take the step away before it is saved.

A correction (`corrections`) and missing details (`missing_details`) tell every instance themselves.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import text

from zm_api import tasks
from zm_api.context import ClientContext
from zm_api.errors import ApiError
from zm_api.operaton import OperatonClient, OperatonError
from zm_compiler.conditions import fields_read
from zm_schema.models import Condition
from zm_schema.rules import person_inputs, person_var

_log = logging.getLogger(__name__)

TRIES = 3
_CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)


def _watched(workflow: Mapping[str, Any]) -> set[str]:
    """The routing names the watches of its stages read, a sub-flow's too. Not a flow's own watch:
    each stage that fills its field has it (`Watch`)."""
    flows = [*workflow.get("flows", []), *(workflow.get("subflows") or {}).values()]
    rules = [w["when"] for f in flows for st in f.get("stages", []) for w in st.get("watch") or []]
    return {name for rule in rules for name in fields_read(_CONDITION.validate_python(rule))}


def shared(routing_vars: Mapping[str, Iterable[str]], workflow: Mapping[str, Any]) -> set[str]:
    """The routing names more than one step (or event) sends, and those one sends that a stage's
    watch reads. Not counting the start form, which is over before any of them opens."""
    steps = [set(names) for key, names in routing_vars.items() if not key.startswith("start:")]
    sent = Counter(x for s in steps for x in s)
    watched = _watched(workflow)
    return {name for name, n in sent.items() if n > 1 or name in watched}


@dataclass
class Told:
    """What the case's main process was told, to put it back should the engine refuse the step."""

    before: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    """(instance, its own values before)."""
    values: dict[str, Any] = field(default_factory=dict)
    """`everywhere`: what the engine gets with the step."""
    taken: bool = True
    """False: nothing waited for the event, so the case doesn't have its values."""


async def _set(engine: OperatonClient, instance: str, values: Mapping[str, Any]) -> dict[str, Any]:
    """Set those of `values` the instance doesn't have yet (setting one it has would open a watch's
    step again); its own before. Again when it lost an optimistic lock: a job of the case may be at
    work on the instance."""
    for attempt in range(TRIES):
        has = await engine.values(instance)
        new = {k: v for k, v in values.items() if has.get(k) != v}
        if not new:
            return {}
        try:
            await engine.set_variables(instance, new)
        except OperatonError as e:
            if not e.locked or attempt == TRIES - 1:
                raise
            await asyncio.sleep(0.05 * (attempt + 1))
        else:
            return {k: has.get(k) for k in new}
    raise AssertionError("unreachable")


async def seed(
    engine: OperatonClient, instance: str, values: Mapping[str, Any], lacking: Collection[str]
) -> None:
    """Before a move: the instance gets those of `values` it doesn't have, one it has no such
    variable for too (a rule that reads it would fail). Of `lacking` only what is blank there."""
    for attempt in range(TRIES):
        has = await engine.values(instance)
        new = {
            k: v
            for k, v in values.items()
            if k not in has or (has[k] != v and (k not in lacking or has[k] is None))
        }
        try:
            if new:
                await engine.set_variables(instance, new)
            return
        except OperatonError as e:
            if not e.locked or attempt == TRIES - 1:
                raise
            await asyncio.sleep(0.05 * (attempt + 1))


async def tell_case(
    engine: OperatonClient,
    root: str,
    own: str | None,
    values: Mapping[str, Any],
    told: Told,
    *,
    nested: bool = False,
) -> None:
    """Before the engine completes a step of instance `own`: the case's main process `root` gets
    `values`, and with `nested` (the release has sub-flows) each process between the two."""
    if not values or own == root:
        return
    above = [root]
    at = own
    while nested and at is not None:
        parents = await engine.find_instances({"subProcessInstance": at})
        at = next((str(p["id"]) for p in parents if p["id"] != root), None)
        if at is not None:
            above.append(at)
    for instance in above:
        if before := await _set(engine, instance, values):
            told.before.append((instance, before))


async def put_back(engine: OperatonClient, told: Told) -> None:
    """The engine refused the step: the case has its earlier values still."""
    for instance, before in reversed(told.before):
        try:
            await _set(engine, instance, before)
        except Exception:
            _log.exception("couldn't put back what %s was told", instance)


async def _tell(
    engine: OperatonClient, code: str, instance: str, values: Mapping[str, Any]
) -> None:
    """`_set`, but for a stop rule of a release compiled before its end was a job (issue 753): the
    engine can't end the stage on a write and takes the whole write back. The values go one at a
    time then, so only the one the rule stops on is left out and the stage goes on as it did."""
    try:
        await _set(engine, instance, values)
    except OperatonError as e:
        if e.upstream_type != "NullPointerException":
            raise
        if len(values) == 1:
            _log.warning("a stop rule of case %s couldn't fire: publish again", code)
            return
        for name, value in values.items():
            await _tell(engine, code, instance, {name: value})


async def unlike(
    engine: OperatonClient, instances: Collection[str], values: Mapping[str, Any]
) -> dict[str, Any]:
    """Those of `values` that one of `instances` doesn't have: setting one it has would open a
    watch's step again."""
    has = [await engine.values(i) for i in instances] if values else []
    return {k: v for k, v in values.items() if any(k not in h or h[k] != v for h in has)}


async def tell_others(engine: OperatonClient, code: str, values: Mapping[str, Any]) -> None:
    """Once the engine completed the step: every running instance of the case (a held one too) that
    has other values gets these. One that ended meanwhile is skipped: what an earlier one was told
    may have closed the case."""
    if not values:
        return
    query = {"businessKey": code}
    for instance in await engine.find_instances(query):
        try:
            await _tell(engine, code, instance["id"], values)
        except ApiError:
            if any(i["id"] == instance["id"] for i in await engine.find_instances(query)):
                raise


async def shared_of(
    ctx: ClientContext, version: int, values: Mapping[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Those of the engine's `values` that the case's other stages need too (`shared`), and whether
    the release has sub-flows."""
    if not values:
        return {}, False
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text("select workflow, routing_vars from app.releases where version = :v"),
            {"v": version},
        )
        row = found.one()
    both = shared(row.routing_vars, row.workflow)
    return {k: v for k, v in values.items() if k in both}, bool(row.workflow.get("subflows"))


@asynccontextmanager
async def everywhere(
    ctx: ClientContext, case: "tasks.Case", own: Collection[str], values: Mapping[str, Any]
) -> AsyncIterator[Told]:
    """Around the engine call that completes a step no person submits (a connector's, a rule
    table's, an event's), whose values are saved: it sends `Told.values`, what the case has now of
    `values`, as a retry may come after someone saved a newer one. `own`: the instances the step is
    in. When the call is refused the case's process has its own values back."""
    from zm_api import migration  # it reads this module

    told = Told(values=await current(ctx, case.id, case.release_version, values))
    both, nested = await shared_of(ctx, case.release_version, told.values)
    more = await migration.on_the_way(ctx, case.id, case.release_version, {})
    both |= more
    told.values |= await unlike(ctx.operaton, own, more)
    try:
        for instance in own:
            root = case.process_instance_id
            await tell_case(ctx.operaton, root, instance, both, told, nested=nested)
        yield told
    except ApiError as e:
        if tasks.refused(e):
            await put_back(ctx.operaton, told)
        raise
    if not told.taken:
        await put_back(ctx.operaton, told)
        return
    try:
        await tell_others(ctx.operaton, case.code, both)
    except Exception:
        # shortcut: logged, not tried again; the engine has the step, so failing here would run a
        # connector twice. A correction of the field tells every stage.
        _log.exception(
            "couldn't tell the other stages of case %s its new values",
            case.code,
            extra={"client": ctx.client.slug},
        )


async def current(
    ctx: ClientContext, case_id: UUID, version: int, names: Iterable[str]
) -> dict[str, Any]:
    """The routing variables `names` as the case's latest saved values give them."""
    if not (wanted := set(names)):
        return {}
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [version]))[version]
        counts = tasks.count_names(workflow)
        people = {k for k in person_inputs(workflow) if person_var(k) in wanted}
        fields = {n.rpartition("_")[0] if n in counts else n for n in wanted} | people
        has = await tasks.latest_values(conn, case_id, sorted(fields))
        values = await tasks.with_groups(conn, workflow, {**dict.fromkeys(fields), **has})
    return tasks.routing_values(wanted, values, encode=tasks.encodes_lists(workflow), counts=counts)


async def as_saved(ctx: ClientContext, sub: "tasks.Submission") -> None:
    """A submission the engine never took, after no clear answer: whatever the case was told of it
    goes back to the values it has."""
    from zm_api import migration  # it reads this module

    case, sent = await of_submission(ctx, sub, await tasks._engine_values(ctx, sub))
    back = await current(ctx, sub.case_id, sub.release_version, sent)
    back |= await migration.as_it_is(ctx, sub.case_id, sub.release_version, sent)
    await tell_others(ctx.operaton, case[0], back)


async def take_back(
    ctx: ClientContext, case: "tasks.Case", values: Mapping[str, Any], own: Mapping[str, Any]
) -> None:
    """`values`, of the answers `own`, are off the case again: their step was never sent, but its
    process may have been told of them, with no clear answer. It gets what the case has. Logged when
    that fails too: the next step or correction that saves the field tells it."""
    from zm_api import migration  # it reads this module

    try:
        both, _ = await shared_of(ctx, case.release_version, values)
        back = await current(ctx, case.id, case.release_version, both)
        ahead = await migration.read_ahead(ctx, case.id, case.release_version, own)
        back |= await migration.as_it_is(ctx, case.id, case.release_version, ahead)
        await tell_others(ctx.operaton, case.code, back)
    except Exception:
        _log.exception(
            "couldn't take back what case %s was told",
            case.code,
            extra={"client": ctx.client.slug},
        )


async def of_submission(
    ctx: ClientContext, sub: "tasks.Submission", values: Mapping[str, Any]
) -> tuple[tuple[str, str], dict[str, Any]]:
    """The submission's case (its code and main process), and what others must be told of it, and
    with it (`Submission.more`)."""
    both, _ = await shared_of(ctx, sub.release_version, values)
    both |= await sub.more(ctx)
    return await _case(ctx, sub.case_id) if both else ("", ""), both


async def _case(ctx: ClientContext, case_id: UUID) -> tuple[str, str]:
    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text("select code, process_instance_id from app.cases where id = :c"),
                {"c": case_id},
            )
        ).one()
    return row.code, row.process_instance_id
