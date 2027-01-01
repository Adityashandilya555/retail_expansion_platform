"""Answers given while a site moves to a new release (issue 844), on the real engine: the rules of
the new release read them, and nobody's step is refused because the move writes to its stage."""

import asyncio
import copy
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import psycopg
import pytest

from zm_api import migration, one_value, reassign
from zm_api.operaton import OperatonError

from .conftest import eventually
from .test_migration import moving, publish_with, worker_pass  # noqa: F401
from .test_missing_approvals_flow_integration import (
    checked,
    do,
    draft,
    flow_doc,
    form,
    launch,  # noqa: F401
    release,
    stage,
)
from .test_missing_approvals_gaps_integration import builds, corrected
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
        async def wrapped(*a: Any) -> Any:
            await run()
            async with real(*a) as held:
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
    real = migration.missing_approvals.open_requests

    async def looks(*a: Any) -> None:
        seen.append(await asyncio.to_thread(vault_sql, "pilot", free))
        await real(*a)

    monkeypatch.setattr(migration.missing_approvals, "open_requests", looks)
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
