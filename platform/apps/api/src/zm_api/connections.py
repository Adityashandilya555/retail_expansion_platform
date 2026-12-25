"""Connector steps (#245): the client's connections, and what a step's run leaves on its case.

An `http_post` or verification step names a *connection* (`erp`); a platform owner sets its URL and
secret in the console (`app.connections`, sealed with `zm_api.secrets`). The worker runs the steps
(`zm_worker.connectors`); a client admin can do a failed one by hand (`attention`). Either way the
values are saved first, as a submission whose `operaton_task_id` is the external task's id (one
per run, so a run repeated after a crash finds it), then the engine gets the few a rule reads (D5).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import outbound, secrets, tasks, uniques
from zm_api.context import ClientContext, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_api.outbound import url_problem
from zm_schema import connectors
from zm_schema.blocks import stage_steps, steps_in

DONE, REFUSED, BY_HAND = "done", "refused", "by_hand"
"""A connector submission's outcome: it ran; the other side refused the data (its comment says
why); a person did it instead."""
SAVED = "This step's values are saved already: Retry moves the case on with them"


def integration_of(
    workflow: Mapping[str, Any], flow_key: str, step_id: str
) -> dict[str, Any] | None:
    """The `integration` of the step in the flow's stages (sub-flow stages included)."""
    flow = tasks._flow(workflow, flow_key)
    for stage in flow["stages"] if flow else []:
        for item in steps_in(stage["tasks"]):
            if item.get("id") == step_id and "integration" in item:
                return dict(item["integration"])
    return None


@dataclass(frozen=True)
class Run:
    """What a run of the step already left, by its external task."""

    values: dict[str, Any]
    outcome: str | None
    comment: str | None


async def run_of(conn: AsyncConnection, task_id: str) -> Run | None:
    row = (
        await conn.execute(
            text(
                'select "values", outcome, comment from app.submissions'
                " where operaton_task_id = :t and status = 'committed'"
            ),
            {"t": task_id},
        )
    ).one_or_none()
    return None if row is None else Run(*row)


class Away(Conflict):
    """The case isn't where it was when the run began: nothing of the run is saved."""


async def _hold(conn: AsyncConnection, case: tasks.Case) -> None:
    """`Away` once the case has moved to another flow (issue 526) or is archived (issue 555), else
    neither happens until `conn`'s transaction ends: the other service may have had the call for a
    while."""
    found = await conn.execute(
        text(
            "select process_instance_id, archived_at from app.cases where id = :c for no key update"
        ),
        {"c": case.id},
    )
    now = found.one_or_none()
    if now is None or now.process_instance_id != case.process_instance_id:
        raise Away("The case has moved to another flow meanwhile")
    if now.archived_at is not None:
        raise Away(tasks.ARCHIVED)


async def save_run(
    ctx: ClientContext,
    case: tasks.Case,
    step_id: str,
    integration: Mapping[str, Any],
    task_id: str,
    by: UUID,
    run: Run,
) -> dict[str, Any]:
    """Save the run (once per external task: an earlier one stays) and return the values the
    engine gets. A person's values take the place of a refusal that never reached the engine;
    409 when an earlier try left values, as theirs would be dropped, or the case is `Away`. Within
    `reassign.moving`, until the engine has them: one change of the case at a time (issue 477)."""
    async with uniques.said(ctx, None, run.values), ctx.db.begin() as conn:
        await _hold(conn, case)
        if run.outcome == BY_HAND:
            await conn.execute(
                text("delete from app.submissions where operaton_task_id = :t and outcome = :o"),
                {"t": task_id, "o": REFUSED},
            )
        values = await tasks.follow(conn, case, step_id, run.values)
        saved = await tasks.save_step(
            conn,
            case,
            key=step_id,
            source=task_id,
            form_key=f"integration:{integration['connector']}",
            values=values,
            by=by,
            outcome=run.outcome,
            comment=run.comment,
        )
        if saved is None:
            if run.outcome == BY_HAND:
                raise Conflict(SAVED)
            earlier = await run_of(conn, task_id)
            values = earlier.values if earlier else values
        return await tasks.step_routing(conn, case, step_id, values)


async def save_rule(
    ctx: ClientContext,
    case: tasks.Case,
    step_id: str,
    task_id: str,
    field: str,
    value: Any,
    by: UUID,
) -> dict[str, Any]:
    """Put what a rule table collected in the case's field (issue 557), once per external task, and
    return what the engine gets, with the computed fields that follow it (issue 475); `Away`, and
    within `reassign.moving`, as a connector's run."""
    async with uniques.said(ctx, None, {field: value}), ctx.db.begin() as conn:
        await _hold(conn, case)
        values = await tasks.follow(conn, case, step_id, {field: value})
        saved = await tasks.save_step(
            conn,
            case,
            key=step_id,
            source=task_id,
            form_key=f"rule:{step_id}",
            values=values,
            by=by,
        )
        if saved is None and (earlier := await run_of(conn, task_id)):
            values = earlier.values
        return await tasks.step_routing(conn, case, step_id, values)


# --- the owner console ---------------------------------------------------------------------------


class TestOut(BaseModel):
    """The connection's last test call (issue 533)."""

    at: datetime
    ok: bool
    said: str
    """What came of it, in our words: the status at most, never the answer or the address."""


class ConnectionOut(BaseModel):
    key: str
    used_by: list[str]
    """The steps that use it, of the draft, the live release or a release a case is on."""
    host: str | None
    """Where it sends; null: not set up (or it no longer opens with the encryption keys: set it
    again), so its steps wait under Needs attention."""
    secret_kind: Literal["hmac", "bearer"] | None
    set_at: datetime | None
    test: TestOut | None = None
    """Null: not tested since it was set. It doesn't expire."""


class ConnectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: Annotated[str, StringConstraints(max_length=2000)]
    kind: Literal["hmac", "bearer"]
    """`hmac`: `X-Zm-Signature: sha256=<HMAC-SHA256 of "<X-Zm-Timestamp>.<X-Zm-Delivery>.<body>",
    hex>`, as the events we receive are signed; `bearer`: `Authorization: Bearer <secret>`."""
    secret: Annotated[str, StringConstraints(min_length=16, max_length=2000)]
    """Never returned: the API keeps it sealed."""


def _opened(box: Any) -> dict[str, Any] | None:
    try:
        return None if box is None else secrets.unseal(bytes(box))
    except InvalidToken:
        return None


async def load(conn: AsyncConnection, key: str) -> dict[str, Any] | None:
    """The connection's `{url, kind, secret}`; None when it isn't set up, or no longer opens."""
    box = await conn.execute(text("select sealed from app.connections where key = :k"), {"k": key})
    return _opened(box.scalar_one_or_none())


@dataclass(frozen=True)
class SetUp:
    """A connection the owner set that still opens."""

    to: dict[str, Any] = field(repr=False)
    """Its `{url, kind, secret}`."""
    at: datetime
    test: TestOut | None


async def set_up(conn: AsyncConnection) -> dict[str, SetUp]:
    """Every connection that is set up, with its last test."""
    rows = await conn.execute(
        text("select key, sealed, updated_at, tested_at, test_ok, test_said from app.connections")
    )
    out = {}
    for r in rows:
        if to := _opened(r.sealed):
            test = TestOut(at=r.tested_at, ok=r.test_ok, said=r.test_said) if r.tested_at else None
            out[r.key] = SetUp(to, r.updated_at, test)
    return out


async def _named(conn: AsyncConnection) -> dict[str, list[str]]:
    """The connections the draft, the live release and the releases of cases name, with their
    steps: a case keeps its own release's steps.
    ponytail: of closed cases too (one may be reopened), so an old name stays listed."""
    rows = await conn.execute(
        text(
            "select workflow from app.drafts where id = 1 union all"
            " select workflow from app.releases where active"
            " or version in (select release_version from app.cases)"
        )
    )
    out: dict[str, list[str]] = {}
    for workflow in rows.scalars():
        for key, steps in connectors.connections(workflow).items():
            out[key] = sorted({*out.get(key, []), *steps})
    return out


async def listed(conn: AsyncConnection) -> list[ConnectionOut]:
    named, found = await _named(conn), await set_up(conn)
    return [
        ConnectionOut(
            key=k,
            used_by=steps,
            host=urlsplit(c.to["url"]).hostname if (c := found.get(k)) else None,
            secret_kind=c.to["kind"] if c else None,
            set_at=c.at if c else None,
            test=c.test if c else None,
        )
        for k, steps in sorted(named.items())
    ]


owner_routes = owner_router()
PATH = "/clients/{client_id}/connections"


@owner_routes.get(PATH)
async def list_connections(client_id: UUID, ctx: OwnedClient) -> list[ConnectionOut]:
    """The endpoints the client's connector steps name, and whether each is set up."""
    async with ctx.db.connect() as conn:
        return await listed(conn)


@owner_routes.put(PATH + "/{key}", status_code=204)
async def put_connection(client_id: UUID, key: str, body: ConnectionIn, ctx: OwnedClient) -> None:
    """Set (or replace) where the connection sends and its secret. It has to be tested again."""
    if problem := url_problem(body.url):
        raise UnprocessableContent(problem)
    async with ctx.db.begin() as conn:
        if key not in await _named(conn):
            raise NotFound("No step of this client uses that connection")
        await conn.execute(
            text(
                "insert into app.connections (key, sealed) values (:k, :s) on conflict (key)"
                " do update set sealed = excluded.sealed, updated_at = now(),"
                " tested_at = null, test_ok = null, test_said = null"
            ),
            {"k": key, "s": secrets.seal(body.model_dump())},
        )


def judged(status: int) -> tuple[bool, str]:
    """Whether a test's answer lets the connection's steps go out, and why (not). A refusal of the
    HEAD itself (405, 501) is an answer: the endpoint may take only POST. A 404 looks the same as a
    mistyped address, so it fails; an owner who knows better passes the check with a reason."""
    said = f"answered {status}"
    if status in (401, 403):
        return False, f"{said}: check the secret"
    if 300 <= status < 400:
        return False, f"{said}: redirects aren't followed, set the final URL"
    if status in outbound.TRY_AGAIN or (status >= 500 and status != 501):
        return False, f"{said}: it can't take requests now"
    if status in (404, 410):
        return False, f"{said}: check the URL's path (some that take only POST say this too)"
    return True, said


async def call(to: Mapping[str, Any]) -> tuple[bool, str]:
    """One test call: a signed HEAD with no body, which asks the other side to change nothing."""
    try:
        status, _ = await outbound.send("HEAD", to, b"", f"test-{uuid4()}")
    except (outbound.Refused, outbound.Busy) as e:
        return False, e.why
    except (httpx.InvalidURL, UnicodeError):  # its text may quote the URL or the secret
        return False, "has characters in its URL or secret that can't be sent"
    return judged(status)


@owner_routes.post(PATH + "/{key}/test")
async def try_connection(client_id: UUID, key: str, ctx: OwnedClient) -> TestOut:
    """Send the connection a signed `HEAD` with no body and keep what came of it. Release to client
    and a live client's Publish wait for one that worked; they never call out themselves."""
    async with ctx.db.connect() as conn:
        found = (await set_up(conn)).get(key)
    if found is None:
        raise NotFound("That connection isn't set up")
    ok, said = await call(found.to)  # no database connection is held meanwhile
    async with ctx.db.begin() as conn:
        at = (
            await conn.execute(
                text(
                    "update app.connections set tested_at = now(), test_ok = :ok, test_said = :said"
                    " where key = :k and updated_at = :at returning tested_at"
                ),
                {"k": key, "at": found.at, "ok": ok, "said": said},
            )
        ).scalar_one_or_none()
    if at is None:
        raise Conflict("The connection was changed meanwhile: test it again")
    return TestOut(at=at, ok=ok, said=said)


# --- rehearsal answers (#364) --------------------------------------------------------------------

Answer = Literal["done", "refused", "stop"]
STAND_IN = "Rehearsal: "
"""How a stand-in run's comment starts, so the console finds them."""


async def rehearsal_answer(conn: AsyncConnection, flow_key: str, step_id: str) -> Answer:
    """How the worker answers for the step while the client is a rehearsal; `done` when unset."""
    found = await conn.execute(
        text("select answer from app.rehearsal_answers where flow_key = :f and step_id = :s"),
        {"f": flow_key, "s": step_id},
    )
    return found.scalar_one_or_none() or "done"


async def rehearsal_member(conn: AsyncConnection) -> UUID | None:
    """The first active rehearsal person: who a stand-in names for a person output."""
    found = await conn.execute(
        text(
            "select id from app.users where rehearsal and status = 'active'"
            " order by created_at limit 1"
        )
    )
    return found.scalar_one_or_none()


class RehearsalStep(BaseModel):
    flow_key: str
    step_id: str
    name: str
    connector: str
    on_error: bool
    """Without it a `refused` answer is an incident, as a real refusal is."""
    answer: Answer


class StandInRun(BaseModel):
    case_code: str
    step_id: str
    connector: str
    outcome: str | None
    comment: str | None
    at: datetime


class RehearsalConnectors(BaseModel):
    steps: list[RehearsalStep]
    runs: list[StandInRun]
    """The latest 20 runs the worker answered in the other system's place."""


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: Answer


async def _connector_steps(conn: AsyncConnection) -> dict[tuple[str, str], dict[str, Any]]:
    """(flow, step) -> the step, for every connector step of the draft, the live release and the
    releases running cases sit on, watch and cleanup steps included."""
    rows = await conn.execute(
        text(
            "select workflow from (select workflow, version as n from app.releases where active"
            " or version in (select release_version from app.cases)"
            " union all select workflow, 2147483647 from app.drafts where id = 1) w order by n"
        )
    )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for workflow in rows.scalars():  # the draft last: its names win
        for f in workflow.get("flows") or []:
            for stage in (tasks._flow(workflow, f["key"]) or {}).get("stages", []):
                for step in steps_in(stage_steps(stage)):
                    if "integration" in step:
                        out[(f["key"], step["id"])] = step
    return out


REHEARSAL_PATH = "/clients/{client_id}/rehearsal/connectors"


@owner_routes.get(REHEARSAL_PATH)
async def rehearsal_connectors(client_id: UUID, ctx: OwnedClient) -> RehearsalConnectors:
    """Each connector step with the answer the worker gives in a rehearsal, and the recent
    stand-in runs."""
    async with ctx.db.connect() as conn:
        steps = await _connector_steps(conn)
        rows = await conn.execute(
            text("select flow_key, step_id, answer from app.rehearsal_answers")
        )
        answers = {(r.flow_key, r.step_id): r.answer for r in rows}
        runs = await conn.execute(
            text(
                "select c.code, s.task_def_key, s.form_key, s.outcome, s.comment, s.created_at"
                " from app.submissions s join app.cases c on c.id = s.case_id"
                " where s.form_key like 'integration:%' and s.comment like :p"
                " order by s.created_at desc limit 20"
            ),
            {"p": STAND_IN + "%"},
        )
        return RehearsalConnectors(
            steps=[
                RehearsalStep(
                    flow_key=flow,
                    step_id=sid,
                    name=str(step.get("name") or sid),
                    connector=step["integration"]["connector"],
                    on_error=step["integration"].get("on_error") is not None,
                    answer=answers.get((flow, sid), "done"),
                )
                for (flow, sid), step in sorted(steps.items())
            ],
            runs=[
                StandInRun(
                    case_code=r.code,
                    step_id=r.task_def_key,
                    connector=r.form_key.removeprefix("integration:"),
                    outcome=r.outcome,
                    comment=r.comment,
                    at=r.created_at,
                )
                for r in runs
            ],
        )


@owner_routes.put(REHEARSAL_PATH + "/{flow_key}/{step_id}", status_code=204)
async def put_rehearsal_answer(
    client_id: UUID, flow_key: str, step_id: str, body: AnswerIn, ctx: OwnedClient
) -> None:
    """How the worker answers for this step while the client is a rehearsal."""
    async with ctx.db.begin() as conn:
        if (flow_key, step_id) not in await _connector_steps(conn):
            raise NotFound("No connector step of this client has that id")
        await conn.execute(
            text(
                "insert into app.rehearsal_answers (flow_key, step_id, answer) values (:f, :s, :a)"
                " on conflict (flow_key, step_id)"
                " do update set answer = excluded.answer, updated_at = now()"
            ),
            {"f": flow_key, "s": step_id, "a": body.answer},
        )
