"""Answers given while a site moves to a new release (issue 844), on the real engine: the rules of
the new release read them, and nobody's step is refused because the move writes to its stage."""

import asyncio
import copy
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from sqlalchemy import text

from zm_api import migration, one_value, reassign, tasks
from zm_api.context import ClientContext
from zm_api.operaton import OperatonClient, OperatonError
from zm_schema.groups import did_var

from .conftest import eventually
from .test_migration import moving, publish_with, worker_pass  # noqa: F401
from .test_missing_approvals_flow_integration import (
    checked,
    do,
    draft,
    flow_doc,
    form,
    launch,  # noqa: F401
    mine,
    release,
    stage,
    started,
    submit,
)
from .test_missing_approvals_gaps_integration import builds, corrected
from .test_missing_approvals_integration import as_app
from .test_publish import VAULTS, engine_client, vault_sql
from .test_publish_flow import Site, env, site  # noqa: F401

pytestmark = pytest.mark.integration

ROWS = [{"label": x, "amount": 1} for x in "ab"]
DEAR = {"field": "rent", "op": "gt", "value": 10}


def old_doc() -> dict[str, Any]:
    """The drawing asks for an area and fees, which no rule reads."""
    doc = flow_doc()
    doc["fields"] |= {
        "area": {"type": "number", "label": "Area"},
        "fees": {"type": "line_items", "label": "Fees"},
    }
    doc["forms"]["draw"] = form("area", "fees")
    stage(doc, "design")["tasks"][0]["form"] = "draw"
    return doc


def moved_by_the_engine(s: Site, doc: dict[str, Any], rule: dict[str, Any]) -> None:
    """Publishes `doc` with Fit-out only by `rule`. The engine has the sites there; that isn't
    recorded yet."""
    new = copy.deepcopy(doc)
    stage(new, "fitout")["run_if"] = rule
    draft(new)
    publish_with(s, {"move_running": True})
    assert worker_pass(s)["release_change_moving"] == 1
    with engine_client("pilot") as op:
        assert eventually(lambda: op.get("batch").json() == [])


def recorded(s: Site) -> None:
    assert eventually(lambda: not worker_pass(s)["move_running"])


@contextmanager
def at_work_on(code: str) -> Iterator[None]:
    """Someone is changing the site: a submission, a correction."""
    dsn = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    with psycopg.connect(dsn, autocommit=True) as conn:
        key = "hashtext('zm_reassign:' || (select id from app.cases where code = %s))"
        conn.execute(f"select pg_advisory_lock({key})", (code,))
        yield


@pytest.mark.parametrize(
    ("values", "rule"),
    [
        ({"area": 50}, {"field": "area", "op": "gt", "value": 10}),
        ({"fees": ROWS}, {"count": "fees", "op": "gt", "value": 1}),
        ({}, DEAR),
    ],
    ids=["its own answer", "its own list", "a correction before it"],
)
def test_a_step_that_ends_its_stage_while_the_site_moves_brings_what_the_new_rule_reads(
    launch: Site,  # noqa: F811
    values: dict[str, Any],
    rule: dict[str, Any],
) -> None:
    """The engine works the rule out as the step ends: nothing sent later could mend it."""
    s, doc = launch, old_doc()
    draft(doc)
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, doc, rule)
    if not values:
        corrected(s, code, "rent", 50)
    do(s, "paul", "draw", code, values=values)
    builds(s, code)
    recorded(s)


def once_before(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, first: Callable[[], Any]
) -> None:
    """Calls `first` right before the next call of `module.name`."""
    real, todo = getattr(module, name), [first]

    async def run() -> None:
        if todo:
            await asyncio.to_thread(todo.pop())

    if name == "moving":

        @asynccontextmanager
        async def wrapped(*a: Any, **more: Any) -> Any:
            await run()
            async with real(*a, **more) as held:
                yield held

        monkeypatch.setattr(module, name, wrapped)
        return

    async def called(*a: Any) -> Any:
        await run()
        return await real(*a)

    monkeypatch.setattr(module, name, called)


@pytest.mark.parametrize("record", [False, True], ids=["moved", "moved and recorded"])
def test_a_step_opened_before_the_site_moved_goes_by_the_new_release(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    record: bool,
) -> None:
    s, doc = launch, old_doc()
    draft(doc)
    s.publish()
    code = checked(s)

    def meanwhile() -> None:
        moved_by_the_engine(s, doc, {"field": "area", "op": "gt", "value": 10})
        if record:
            recorded(s)

    once_before(monkeypatch, reassign, "moving", meanwhile)
    do(s, "paul", "draw", code, values={"area": 50})
    builds(s, code)


def test_a_detail_filled_in_as_the_move_is_recorded_reaches_the_new_rules(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    asks = flow_doc()
    asks["forms"]["check"] = form("clean", "permit")
    release(s, asks)
    [[detail]] = vault_sql("pilot", "select id from app.missing_details")
    moved_by_the_engine(s, asks, {"field": "permit", "op": "is_set"})
    once_before(monkeypatch, reassign, "moving", lambda: recorded(s))
    body = {"values": {"permit": "P-1"}}
    filled = s.http.post(f"/app/missing-details/{detail}", json=body, headers=s.as_user("lena"))
    assert filled.status_code == 204, filled.text
    do(s, "paul", "draw", code)
    builds(s, code)


def test_an_answer_that_comes_last_waits_for_the_engine_to_have_it(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrected once the sites had their turn, and the engine is away as it is sent: the move
    isn't recorded, and the next pass sends it."""
    s = launch
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    once_before(monkeypatch, reassign, "hold", lambda: corrected(s, code, "rent", 50))
    real, away = one_value.tell_others, [True]

    async def told(engine: Any, case: str, values: Any) -> None:
        if values and away:
            away.pop()
            raise OperatonError("set_variables", None, None)
        await real(engine, case, values)

    monkeypatch.setattr(one_value, "tell_others", told)
    with pytest.raises(OperatonError):
        worker_pass(s)
    assert vault_sql("pilot", "select status from app.case_migrations") == [("running",)]
    recorded(s)
    do(s, "paul", "draw", code)
    builds(s, code)


def test_a_move_takes_its_turn_at_a_site_someone_is_changing(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written to meanwhile, the engine would refuse that person's step."""
    s = launch
    s.publish()
    code = checked(s)
    new = flow_doc()
    stage(new, "fitout")["run_if"] = DEAR
    draft(new)
    publish_with(s, {"move_running": True})
    monkeypatch.setattr(reassign, "LOCK_WAIT", 0.3)
    with at_work_on(code):
        assert worker_pass(s) == {"release_change_waiting": 1}
    assert worker_pass(s)["release_change_moving"] == 1
    with engine_client("pilot") as op:
        assert eventually(lambda: op.get("batch").json() == [])
    with at_work_on(code):
        assert worker_pass(s) == {"move_running": 1}
    assert not worker_pass(s)["move_running"]


def test_nobody_gets_in_between_the_last_answers_and_the_record_of_the_move(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    free = "select pg_try_advisory_lock(hashtext('zm_reassign:' || id)) from app.cases"
    seen: list[Any] = []
    real = migration._came

    async def looks(*a: Any) -> Any:
        seen.append(await asyncio.to_thread(vault_sql, "pilot", free))
        return await real(*a)

    monkeypatch.setattr(migration, "_came", looks)
    recorded(s)
    assert seen == [[(False,)]]
    assert vault_sql("pilot", free) == [(True,)]
    assert code


def test_a_moved_site_keeps_the_limit_it_started_with(launch: Site) -> None:  # noqa: F811
    """Nothing of v1 read it, and a client admin changed it before the site moved."""
    s, doc = launch, flow_doc()
    doc["limits"] = {"dear": {"label": "Dear above", "value": 10, "min": 1, "max": 1000}}
    draft(doc)
    s.publish()
    code = checked(s)
    corrected(s, code, "rent", 50)
    put = {"value": 500, "seen": 10, "reason": "Policy"}
    changed = s.http.put("/app/admin/limits/dear", json=put, headers=s.as_user("boss"))
    try:
        assert changed.status_code == 204, changed.text
        new = copy.deepcopy(doc)
        stage(new, "fitout")["run_if"] = {**DEAR, "value": {"limit": "dear"}}
        release(s, new)
        do(s, "paul", "draw", code)
        builds(s, code)
    finally:
        vault_sql("pilot", "delete from app.limit_changes")


# --- what is sent between the engine's move and its record ---


def engine_has(code: str, name: str) -> set[Any]:
    """What the site's running instances have for the variable."""
    with engine_client("pilot") as op:
        found = op.get("process-instance", params={"businessKey": code}).json()
        each = [op.get(f"process-instance/{i['id']}/variables").json() for i in found]
    return {v[name]["value"] if name in v else "no such variable" for v in each}


def dearer(s: Site, **also: Any) -> None:
    """A release whose Fit-out reads the rent, to move the running sites to."""
    new = {**flow_doc(), **also}
    stage(new, "fitout")["run_if"] = DEAR
    draft(new)
    publish_with(s, {"move_running": True})


def test_what_is_sent_as_the_engine_has_just_moved_the_site_goes_by_the_new_release(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine may be done before we have noted that a move runs: whoever changes the site waits
    for that, or the step would end its stage with the old rent."""
    s = launch
    s.publish()
    code = checked(s)
    dearer(s)
    real, calls = OperatonClient.migrate_async, []

    def correct_and_draw() -> None:
        corrected(s, code, "rent", 50)
        do(s, "paul", "draw", code)

    sending = threading.Thread(target=correct_and_draw)

    async def moved_at_once(self: Any, *a: Any) -> Any:
        batch = await real(self, *a)
        calls.append(batch)
        if len(calls) == 2:  # the stage's, then the site's own
            with engine_client("pilot") as op:
                assert eventually(lambda: op.get("batch").json() == [])
            sending.start()
            await asyncio.to_thread(sending.join, 3)
        return batch

    monkeypatch.setattr(OperatonClient, "migrate_async", moved_at_once)
    assert worker_pass(s)["release_change_moving"] == 1
    sending.join()
    builds(s, code)
    recorded(s)


def test_an_answer_saved_after_the_sites_turn_goes_along_with_the_move(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    dearer(s)
    once_before(monkeypatch, reassign, "hold", lambda: corrected(s, code, "rent", 50))
    assert worker_pass(s)["release_change_moving"] == 1
    assert engine_has(code, "rent") == {50}
    recorded(s)


def test_a_correction_reaches_the_new_rules_while_the_move_still_runs(
    launch: Site,  # noqa: F811
) -> None:
    """A deadline or a rule table may read it before anyone sends a step."""
    s = launch
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    corrected(s, code, "rent", 50)
    assert engine_has(code, "rent") == {50}
    recorded(s)


def test_a_move_leaves_alone_what_the_site_has_already(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written again, a watch on it would open its step once more. Design was open as Legal filled
    the fees in, so it has none yet: it gets them."""
    s, doc = launch, old_doc()
    stage(doc, "fitout")["run_if"] = {"count": "fees", "op": "gt", "value": 1}
    doc["forms"]["check"] = form("clean", "fees")
    doc["forms"]["draw"] = form("area")
    draft(doc)
    s.publish()
    code = started(s)
    do(s, "lena", "check", code, values={"clean": True, "fees": ROWS})
    assert 2 in engine_has(code, "fees_count")
    new = copy.deepcopy(doc)
    new["fields"]["area"]["label"] = "Floor area"
    draft(new)
    publish_with(s, {"move_running": True})
    real, again = OperatonClient.set_variables, set()

    async def writes(self: Any, instance: str, values: Any) -> None:
        has = await self.values(instance)
        again.update(k for k, v in values.items() if k in has and has[k] == v)
        await real(self, instance, values)

    monkeypatch.setattr(OperatonClient, "set_variables", writes)
    assert worker_pass(s)["release_change_moving"] == 1
    assert "fees_count" not in again
    assert engine_has(code, "fees_count") == {2}
    recorded(s)


def test_a_step_whose_answer_was_unclear_reaches_the_new_rules_once_it_is_settled(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opened before the site moved, and the engine took it, but we never heard."""
    s, doc = launch, old_doc()
    doc["forms"]["check"] = form("clean", "area")
    doc["forms"]["draw"] = form("fees")
    draft(doc)
    s.publish()
    code = started(s)
    real, unheard = tasks._complete, [True]

    async def complete(*a: Any) -> None:
        await real(*a)
        if unheard:
            unheard.pop()
            raise OperatonError("complete", None, None)

    monkeypatch.setattr(tasks, "_complete", complete)
    rule = {"field": "area", "op": "gt", "value": 10}
    once_before(monkeypatch, reassign, "moving", lambda: moved_by_the_engine(s, doc, rule))
    [task] = eventually(lambda: [v for k, v in mine(s, "lena", code).items() if k == "check"])
    submit(s, "lena", task, values={"clean": True, "area": 50})
    assert vault_sql("pilot", "select count(*) from app.case_values where field = 'area'") == [(0,)]
    recorded(s)
    assert as_app(s, lambda ctx: tasks.reconcile(ctx, older_than=0))["committed"] == 1
    assert engine_has(code, "area") == {50}  # Design's stage beside it too
    do(s, "paul", "draw", code)
    builds(s, code)


def test_a_step_the_engine_never_took_leaves_nothing_of_it_for_the_new_rules(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, doc = launch, old_doc()
    draft(doc)
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, doc, {"field": "area", "op": "gt", "value": 10})

    async def lost(*_: Any) -> None:
        raise OperatonError("complete", None, None)

    monkeypatch.setattr(tasks, "_complete", lost)
    [task] = eventually(lambda: [v for k, v in mine(s, "paul", code).items() if k == "draw"])
    submit(s, "paul", task, values={"area": 50})
    assert 50 in engine_has(code, "area")  # the site's own process was told before the step

    async def never_taken(ctx: ClientContext) -> None:
        async with ctx.db.connect() as conn:
            sub = await tasks._submission(conn, "status = :v", "pending")
        assert sub is not None
        await one_value.as_saved(ctx, sub)

    as_app(s, never_taken)
    assert engine_has(code, "area") == {None}


def test_what_a_connector_read_before_the_move_was_recorded_still_reaches_the_new_rules(
    launch: Site,  # noqa: F811
) -> None:
    """It asks the other system for a while, with the site as it was before."""
    s, doc = launch, old_doc()
    draft(doc)
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, doc, {"field": "area", "op": "gt", "value": 10})

    async def case_of(ctx: ClientContext) -> tasks.Case:
        async with ctx.db.connect() as conn:
            return (await tasks._cases_by_code(conn, [code]))[code]

    before = as_app(s, case_of)
    recorded(s)

    async def answers(ctx: ClientContext) -> dict[str, Any]:
        async with ctx.db.begin() as conn:
            by = s.users["boss"]
            sets = {"key": "erp", "source": uuid.uuid4().hex, "form_key": "integration:erp"}
            await tasks.save_step(conn, before, values={"area": 50}, by=by, **sets)
        own = [before.process_instance_id]
        async with one_value.everywhere(ctx, before, own, {}) as told:
            return told.values

    assert as_app(s, answers) == {"area": 50}


def test_who_did_a_step_before_the_move_isnt_sent_again(launch: Site) -> None:  # noqa: F811
    """Nobody is who did a step that was skipped since; the engine knows, the submissions don't."""
    s = launch
    s.publish()
    code = checked(s)
    rule = {"person": {"did": "check"}, "is": {"department": "legal"}}
    doc = flow_doc()
    stage(doc, "fitout")["run_if"] = rule
    new = SimpleNamespace(workflow=doc)

    async def since(ctx: ClientContext) -> list[dict[str, Any]]:
        async with ctx.db.connect() as conn:
            [case] = (await tasks._cases_by_code(conn, [code])).values()
            now = (await conn.execute(text("select clock_timestamp()"))).scalar_one()
            names = {did_var("check")}
            at = (now - timedelta(hours=1), now)
            return [await migration._since(conn, new, case.id, names, t) for t in at]  # type: ignore[arg-type]

    just, before = as_app(s, since)
    assert just.keys() == {did_var("check")}
    assert before == {}


# --- recording it ---


@pytest.mark.parametrize("passing", [True, False], ids=["a job was at work", "for good"])
def test_an_answer_the_engine_refuses_doesnt_leave_the_new_gates_closed(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    passing: bool,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    corrected(s, code, "rent", 50)
    opened: list[str] = []
    gates, tell = migration.open_gates, one_value.tell_others
    refused = OperatonError("set_variables", 500, "ProcessEngineException")
    refused.upstream_code = 1 if passing else 0
    left = [refused]

    async def told(*a: Any) -> None:
        if left and a[2]:
            raise left.pop() if passing else left[0]
        await tell(*a)

    async def open_gates(*a: Any) -> Any:
        opened.append(a[4])
        return await gates(*a)

    monkeypatch.setattr(one_value, "tell_others", told)
    monkeypatch.setattr(migration, "open_gates", open_gates)
    if passing:  # not recorded: the next pass sends it
        assert worker_pass(s) == {"move_running": 1}
    recorded(s)
    assert opened == [code]


def test_who_reads_a_move_while_it_is_recorded_doesnt_wait(launch: Site) -> None:  # noqa: F811
    """Each would keep a connection, and the one recording it needs two."""
    s = launch
    s.publish()
    checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    dsn = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    with psycopg.connect(dsn, autocommit=True) as conn:
        key = "hashtext('zm_move_done:' || (select id from app.case_migrations))"
        conn.execute(f"select pg_advisory_lock({key})")
        done = threading.Timer(4, lambda: conn.execute(f"select pg_advisory_unlock({key})"))
        done.start()
        began = time.monotonic()
        assert worker_pass(s) == {"move_running": 1}
        assert time.monotonic() - began < 3
        done.join()
    recorded(s)


def test_a_correction_as_a_move_asks_for_details_doesnt_wait_for_it(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The move waits for the correction: neither would go on."""
    s = launch
    s.publish()
    code = checked(s)
    asks = flow_doc()
    asks["forms"]["check"] = form("clean", "permit")
    moved_by_the_engine(s, asks, DEAR)
    correcting = threading.Thread(target=corrected, args=(s, code, "rent", 50))
    waited: list[bool] = []

    def meanwhile() -> None:
        correcting.start()
        correcting.join(3)
        waited.append(correcting.is_alive())

    once_before(monkeypatch, reassign, "hold", meanwhile)
    recorded(s)
    correcting.join()
    assert waited == [False]
    assert vault_sql("pilot", "select count(*) from app.missing_details") == [(1,)]
    assert engine_has(code, "rent") == {50}


def test_an_answer_wins_over_the_blank_an_earlier_try_of_the_move_left(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, doc = launch, old_doc()
    draft(doc)
    s.publish()
    code = checked(s)
    new = copy.deepcopy(doc)
    stage(new, "fitout")["run_if"] = {"field": "area", "op": "gt", "value": 10}
    draft(new)
    publish_with(s, {"move_running": True})
    with monkeypatch.context() as busy:

        async def hold(*_: Any) -> None:
            raise reassign.Busy

        busy.setattr(reassign, "hold", hold)
        assert worker_pass(s) == {"release_change_waiting": 1}
    assert engine_has(code, "area") == {None}
    once_before(monkeypatch, reassign, "hold", lambda: corrected(s, code, "area", 50))
    assert worker_pass(s)["release_change_moving"] == 1
    assert engine_has(code, "area") == {50}
    recorded(s)


def test_what_only_the_new_release_reads_is_put_back_as_it_is(launch: Site) -> None:  # noqa: F811
    """Who did a step is in no field: the step's last submission says it."""
    s = launch
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, flow_doc(), {"person": {"did": "check"}, "is": {"department": "legal"}})
    name = did_var("check")

    async def back(ctx: ClientContext) -> Any:
        async with ctx.db.connect() as conn:
            [case] = (await tasks._cases_by_code(conn, [code])).values()
        return await migration.as_it_is(ctx, case.id, 1, {name})

    found = as_app(s, back)
    assert found[name] is not None
    assert engine_has(code, name) == {found[name]}
    recorded(s)


def test_an_answer_that_isnt_saved_yet_isnt_replaced_by_the_one_before(
    launch: Site,  # noqa: F811
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    corrected(s, code, "rent", 50)

    async def late(ctx: ClientContext) -> dict[str, Any]:
        async with ctx.db.connect() as conn:
            [case] = (await tasks._cases_by_code(conn, [code])).values()
        return await migration.on_the_way(ctx, case.id, 1, {})

    assert as_app(s, late) == {"rent": 50}
    vault_sql(
        "pilot",
        "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
        " release_version, values, status, submitted_by, idempotency_key) select id, 'hunt', 'x',"
        " 'hunt', 1, '{\"rent\": 70}', 'completed', %s, 'x' from app.cases",
        s.users["bd1"],
    )
    assert as_app(s, late) == {}


def test_a_slow_read_of_a_move_doesnt_set_its_sites_back(launch: Site) -> None:  # noqa: F811
    """Another read recorded it, and the sites have moved on since."""
    s = launch
    s.publish()
    checked(s)
    moved_by_the_engine(s, flow_doc(), DEAR)
    [[move]] = vault_sql("pilot", "select id from app.case_migrations")
    slow = as_app(s, lambda ctx: migration._get(ctx, move))
    recorded(s)
    vault_sql("pilot", "update app.cases set release_version = 1")  # as if on a later one
    assert as_app(s, lambda ctx: migration.refresh(ctx, slow)).status == "done"
    assert vault_sql("pilot", "select release_version from app.cases") == [(1,)]


UNSAVED = (
    "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
    " release_version, values, status, submitted_by, idempotency_key) select id, 'check', 'x',"
    " 'check', 1, '{}', %s, %s, 'x' from app.cases where code = %s"
)


def test_a_site_with_a_step_that_isnt_saved_moves_later_and_the_others_now(
    launch: Site,  # noqa: F811
) -> None:
    """The engine has newer values than we do: nobody could say which count."""
    s = launch
    s.publish()
    busy, free = checked(s), checked(s)
    vault_sql("pilot", UNSAVED, "completed", s.users["lena"], busy)
    dearer(s)
    assert worker_pass(s)["release_change_moving"] == 1
    recorded(s)
    on = "select code, release_version from app.cases"
    assert dict(vault_sql("pilot", on)) == {busy: 1, free: 2}
    vault_sql("pilot", "update app.submissions set status = 'committed' where idempotency_key='x'")
    vault_sql("pilot", "update app.release_changes set next_check_at = now()")
    assert worker_pass(s)["release_change_moving"] == 1
    recorded(s)
    assert dict(vault_sql("pilot", on)) == {busy: 2, free: 2}


@pytest.mark.parametrize("when", ["moving", "hold"])
def test_a_step_cut_off_as_the_move_starts_holds_it_back(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    dearer(s)
    cut_off = lambda: vault_sql("pilot", UNSAVED, "pending", s.users["lena"], code)  # noqa: E731
    once_before(monkeypatch, reassign, when, cut_off)
    assert worker_pass(s) == {"release_change_waiting": 1}
    assert vault_sql("pilot", "select count(*) from app.case_migrations") == [(0,)]


def test_details_asked_for_before_can_be_filled_in_while_another_move_is_recorded(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    asks = flow_doc()
    asks["forms"]["check"] = form("clean", "permit")
    release(s, asks)
    [[detail]] = vault_sql("pilot", "select id from app.missing_details")
    moved_by_the_engine(s, asks, DEAR)
    filled: list[int] = []

    def fill() -> None:
        body = {"values": {"permit": "P-1"}}
        path = f"/app/missing-details/{detail}"
        filled.append(s.http.post(path, json=body, headers=s.as_user("lena")).status_code)

    filling = threading.Thread(target=fill)

    def meanwhile() -> None:
        filling.start()
        filling.join(3)
        filled.append(0)

    once_before(monkeypatch, reassign, "hold", meanwhile)
    recorded(s)
    filling.join()
    assert filled == [204, 0]
    assert code


def test_who_did_a_step_isnt_the_one_before_while_it_is_being_saved(
    launch: Site,  # noqa: F811
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    doc = flow_doc()
    stage(doc, "fitout")["run_if"] = {"person": {"did": "check"}, "is": {"department": "legal"}}
    vault_sql("pilot", UNSAVED, "completed", s.users["lena"], code)

    async def since(ctx: ClientContext) -> dict[str, Any]:
        async with ctx.db.connect() as conn:
            [case] = (await tasks._cases_by_code(conn, [code])).values()
            now = (await conn.execute(text("select clock_timestamp()"))).scalar_one()
            new = SimpleNamespace(workflow=doc)
            at = now - timedelta(hours=1)
            return await migration._since(conn, new, case.id, {did_var("check")}, at)  # type: ignore[arg-type]

    assert as_app(s, since) == {}
