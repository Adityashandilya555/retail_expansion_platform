"""#367: a move settles the changed decisions of issue 366: keep them, or reopen the stage."""

import asyncio
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, cases_routes, migration, recheck, repair
from zm_api.errors import Conflict

from .test_auto_move_unit import FLOW, FinishingVault, LockVault, v1

CHANGED = recheck.Recheck("decision", "ca_route", "legal", "Finance L3", "Otherwise")


def with_rechecks(code: str, *found: recheck.Recheck) -> migration.Running:
    return migration.Running(code, FLOW, rechecks=list(found))


def test_a_move_with_changed_decisions_not_settled_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def idle(*_: Any) -> bool:
        return False

    async def impact(*_: Any, **__: Any) -> migration.Impact:
        cases = [with_rechecks("MX-1"), with_rechecks("MX-2", CHANGED)]
        return migration.Impact(2, [migration.FromRelease(1, cases)])

    monkeypatch.setattr(migration, "settle", idle)
    monkeypatch.setattr(migration, "impact", impact)
    ctx: Any = SimpleNamespace(db=LockVault(None), client=SimpleNamespace(slug="pilot-local"))
    with pytest.raises(Conflict, match="Settle the changed decisions first: MX-2"):
        asyncio.run(migration.start(ctx, 1, ["MX-1", "MX-2"], uuid.uuid4()))


def test_the_choice_reopens_the_earliest_stage_a_changed_rule_is_in() -> None:
    later = recheck.Recheck("skip_if", "design_recce", "design", "Runs", "Skipped")
    found = migration.settled(
        v1(),
        [with_rechecks("MX-1", later, CHANGED), with_rechecks("MX-2")],
        {"MX-1": "reopen"},
    )
    assert set(found) == {"MX-1"}  # no rechecks: nothing to settle
    assert found["MX-1"] == {
        "choice": "reopen",
        "stage": "legal",
        "stage_name": "Legal - Due diligence",
        "rechecks": [later.__dict__, CHANGED.__dict__],
        "outcome": None,
    }


def test_reopen_goes_by_the_run_order_not_the_list_order() -> None:
    """Greptile on #381: stages run by `after`, and the list needn't follow it. Design (listed
    first here) runs after Legal: reopening Legal reaches Design's changed decision too."""
    doc = v1()
    stages = next(f for f in doc["flows"] if f["key"] == FLOW)["stages"]
    design = next(s for s in stages if s["key"] == "design")
    stages.remove(design)
    stages.insert(0, design)
    later = recheck.Recheck("skip_if", "design_recce", "design", "Runs", "Skipped")
    found = migration.settled(doc, [with_rechecks("MX-1", later, CHANGED)], {"MX-1": "reopen"})
    assert found["MX-1"]["stage"] == "legal"
    # a later stage's run_if now skipping it doesn't stop reopening the earlier one
    gone = recheck.Recheck("run_if", "design", "design", "Runs", "Skipped")
    assert migration.reopen_target(doc, FLOW, [gone, CHANGED])[1] is None
    assert migration.reopen_target(doc, FLOW, [gone])[1] == "its stage's rule now skips it"


def test_changed_decisions_in_stages_side_by_side_can_only_be_kept() -> None:
    """Greptile on #381: Legal and Finance run side by side; one reopen restarts only one of
    them, so the other's changed decision would stay: only Keep then."""
    finance = recheck.Recheck("skip_if", "fin_check", "finance", "Runs", "Skipped")
    case = with_rechecks("MX-1", CHANGED, finance)
    why = migration.reopen_target(v1(), FLOW, case.rechecks)[1]
    assert why is not None and "run side by side" in why
    with pytest.raises(migration.UnprocessableContent, match="side by side.*keep it"):
        migration.settled(v1(), [case], {"MX-1": "reopen"})
    assert migration.settled(v1(), [case], {"MX-1": "keep"})["MX-1"]["choice"] == "keep"


def test_a_reopen_it_cant_carry_out_is_refused_before_the_engine_moves_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile on #381: `start` checked the choices only once the engine's batches were running,
    so a 422 rolled back the record while Operaton moved the cases anyway."""

    async def idle(*_: Any) -> bool:
        return False

    gone = recheck.Recheck("run_if", "finance", "finance", "Runs", "Skipped")

    async def impact(*_: Any, **__: Any) -> migration.Impact:
        return migration.Impact(2, [migration.FromRelease(1, [with_rechecks("MX-1", gone)])])

    async def release_of(conn: Any, version: int) -> Any:
        return SimpleNamespace(workflow=v1())

    class Untouched:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the engine was called: {name}")

    class Vault(LockVault):
        connect = LockVault.begin

    monkeypatch.setattr(migration, "settle", idle)
    monkeypatch.setattr(migration, "impact", impact)
    monkeypatch.setattr(migration, "_release", release_of)
    monkeypatch.setattr(migration.missing_details, "to_open", no_missing)  # #424: none
    ctx: Any = SimpleNamespace(
        db=Vault(None), client=SimpleNamespace(slug="pilot-local"), operaton=Untouched()
    )
    with pytest.raises(migration.UnprocessableContent, match="keep it"):
        asyncio.run(migration.start(ctx, 1, ["MX-1"], uuid.uuid4(), choices={"MX-1": "reopen"}))


def entry(choice: str) -> dict[str, Any]:
    return {
        "choice": choice,
        "stage": "legal",
        "stage_name": "Legal",
        "rechecks": [CHANGED.__dict__],
        "outcome": None,
    }


def test_a_finished_move_leaves_the_reopens_to_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read that finishes a move reopens nothing (a dropped request would lose it): it marks
    the cases Operaton didn't move, and leaves the others pending for `finish_reopens`."""
    owner = uuid.uuid4()
    ids = [uuid.uuid4() for _ in range(3)]
    row = {
        "id": uuid.uuid4(),
        "from_version": 1,
        "to_version": 2,
        "case_ids": ids,
        "batches": [{"id": "b1", "process": "p", "total": 3, "completed": 3, "finished": True}],
        "status": "running",
        "moved": None,
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "started_by": owner,
        "skipped": {},
        # MX-3 stayed on v1: Operaton didn't move it, so nothing reopens for it
        "rechecks": {"MX-1": entry("reopen"), "MX-2": entry("keep"), "MX-3": entry("reopen")},
    }
    cases = [
        SimpleNamespace(
            id=i,
            code=f"MX-{n}",
            flow_key="store_launch",
            process_instance_id=f"i{n}",
            started_version=1,
        )
        for n, i in enumerate(ids, 1)
    ]

    async def release_of(conn: Any, version: int) -> Any:
        return SimpleNamespace(deployment_id="d2", workflow={}, version=version)

    async def reopen(*_: Any) -> str:
        raise AssertionError("a read must not reopen")

    class Engine:
        async def definitions_in(self, deployment: str) -> list[dict[str, Any]]:
            return [{"id": "def-v2"}]

        async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
            return [
                {"id": "i1", "definitionId": "def-v2"},
                {"id": "i2", "definitionId": "def-v2"},
                {"id": "i3", "definitionId": "def-v1"},
            ]

    followed: list[list[str]] = []

    async def follow(_ctx: Any, codes: list[str]) -> Any:
        followed.append(codes)
        raise RuntimeError("engine down")  # the move is recorded anyway

    monkeypatch.setattr(migration, "_release", release_of)
    monkeypatch.setattr(migration.missing_details, "to_open", no_missing)  # #424: none
    monkeypatch.setattr(migration, "reopen_stage", reopen)
    monkeypatch.setattr(migration.org_moves, "follow", follow)
    monkeypatch.setattr(migration, "catch_up", follow)
    done = asyncio.run(
        migration.refresh(
            SimpleNamespace(  # type: ignore[arg-type]
                db=FinishingVault(cases, row),
                operaton=Engine(),
                client=SimpleNamespace(slug="pilot"),
            ),
            migration._move(row),
        )
    )
    assert [done.rechecks[c]["outcome"] for c in ("MX-1", "MX-2", "MX-3")] == [
        None,  # the worker reopens it
        None,
        "Not moved, so not reopened",  # it would otherwise read "starts again" for ever
    ]
    out = migration._move_out(done).rechecks
    assert (out["MX-1"].choice, out["MX-1"].outcome, out["MX-2"].choice) == ("reopen", None, "keep")
    # Greptile on #381: a case it didn't move is marked, so its activity leaves the move out
    assert [done.rechecks[c].get("moved") for c in ("MX-1", "MX-2", "MX-3")] == [None, None, False]
    # #422: the steps of the cases it moved follow the org moves once, as it records the move;
    # #687: and the cases get what they lack of the release
    assert followed == [["MX-1", "MX-2"]] * 2 and done.status == "done"


class Reopening:
    """`finish_reopens`' reads and writes on `app.case_migrations`; `taken` are the codes another
    worker claimed first."""

    def __init__(self, row: Any, taken: frozenset[str] = frozenset()) -> None:
        self.row, self.taken = row, taken
        self.claimed: list[str] = []
        self.outcomes: dict[str, str] = {}

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(statement), params or {}
        if sql.startswith("select id, to_version, started_by, rechecks"):
            assert p["p"] == migration._PENDING
            return SimpleNamespace(all=lambda: [self.row])
        if "'claimed_at'" in sql:
            won = p["c"] not in self.taken
            if won:
                self.claimed.append(p["c"])
            return SimpleNamespace(rowcount=int(won))
        if "'outcome'" in sql:
            self.outcomes[p["c"]] = p["o"]
            return SimpleNamespace(rowcount=1)
        raise AssertionError(sql)

    @asynccontextmanager
    async def connect(self):  # noqa: ANN202
        yield self

    begin = connect


def test_the_worker_reopens_each_chosen_stage_once(monkeypatch: pytest.MonkeyPatch) -> None:
    owner, now = uuid.uuid4(), datetime.now(UTC)
    move = uuid.uuid4()
    row = SimpleNamespace(
        id=move,
        to_version=2,
        started_by=owner,
        stale=now - timedelta(minutes=10),
        rechecks={
            "MX-1": entry("reopen"),
            "MX-2": entry("keep"),
            "MX-3": {**entry("reopen"), "outcome": "Reopened"},  # done on an earlier pass
            # a worker died after claiming it: it may have restarted, so it's not done again
            "MX-4": {**entry("reopen"), "claimed_at": (now - timedelta(hours=1)).isoformat()},
            "MX-5": {**entry("reopen"), "claimed_at": now.isoformat()},  # another worker, now
            "MX-6": entry("reopen"),  # another worker claims it first
        },
    )
    reopened: list[tuple[Any, str, str, str]] = []

    async def reopen(ctx: Any, by: Any, code: str, stage: str, reason: str) -> str:
        reopened.append((by, code, stage, reason))
        return "Reopened"

    monkeypatch.setattr(migration, "reopen_stage", reopen)
    vault = Reopening(row, taken=frozenset({"MX-6"}))
    counts = asyncio.run(migration.finish_reopens(SimpleNamespace(db=vault)))  # type: ignore[arg-type]
    assert reopened == [
        (owner, "MX-1", "legal", f"Changed decision settled on the move {move} to v2: reopen")
    ]
    assert vault.claimed == ["MX-1"]  # claimed before its repair
    assert set(vault.outcomes) == {"MX-1", "MX-4"}
    assert vault.outcomes["MX-1"] == "Reopened"
    assert vault.outcomes["MX-4"].startswith("Not known: reopening was cut off")
    assert counts == Counter(reopened=1, reopen_cut_off=1)


def test_reopening_goes_back_to_the_stage_or_reopens_a_closed_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The action follows the case's status, not an error's wording; any failure is an outcome,
    never an exception, so the other cases still reopen."""
    tried: list[tuple[str, bool]] = []
    status = {"MX-1": "open"}
    fail: list[BaseException] = []

    class Db:
        def connect(self) -> Any:
            class Conn:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *a: Any) -> None:
                    return None

            return Conn()

    async def by_code(conn: Any, codes: list[str]) -> dict[str, Any]:
        return {c: SimpleNamespace(code=c) for c in codes}

    async def status_of(ctx: Any, case: Any) -> str:
        return status[case.code]

    async def fake(
        ctx: Any, by: Any, kind: str, code: str, body: repair.RepairIn, **kw: Any
    ) -> Any:
        tried.append((body.action, kw.get("restart_running", False)))
        if fail:
            raise fail[0]
        return None

    monkeypatch.setattr(migration.tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(migration.cases, "status_of", status_of)
    monkeypatch.setattr(repair, "repair", fake)
    ctx = SimpleNamespace(db=Db())
    by = uuid.uuid4()
    assert asyncio.run(migration.reopen_stage(ctx, by, "MX-1", "legal", "r")) == "Reopened"  # type: ignore[arg-type]
    status["MX-1"] = "closed"
    assert asyncio.run(migration.reopen_stage(ctx, by, "MX-1", "legal", "r")) == "Reopened"  # type: ignore[arg-type]
    assert tried == [("move", True), ("reopen", True)]
    fail.append(Conflict("That stage's process isn't running; look again"))
    assert (
        asyncio.run(migration.reopen_stage(ctx, by, "MX-1", "legal", "r"))  # type: ignore[arg-type]
        == "Not reopened: That stage's process isn't running; look again"
    )
    fail[0] = TimeoutError()
    assert asyncio.run(migration.reopen_stage(ctx, by, "MX-1", "legal", "r")).startswith(  # type: ignore[arg-type]
        "Not reopened: the process engine didn't answer"
    )


def test_settle_names_only_moved_cases_and_reopen_never_runs_a_stage_its_rule_skips() -> None:
    with pytest.raises(ValueError, match="not in codes"):
        migration.MoveIn(from_version=1, codes=["MX-1"], settle={"MX-2": "keep"})
    with pytest.raises(ValueError):
        migration.MoveIn(from_version=1, codes=["MX-1"], other=1)  # type: ignore[call-arg]
    gone = recheck.Recheck("run_if", "finance", "finance", "Runs", "Skipped")
    case = migration.Running("MX-1", FLOW, rechecks=[gone])
    with pytest.raises(migration.UnprocessableContent, match="keep it"):
        migration.settled(v1(), [case], {"MX-1": "reopen"})
    assert migration.settled(v1(), [case], {"MX-1": "keep"})["MX-1"]["stage"] == "finance"


def test_a_case_activity_records_each_settle_choice() -> None:
    """Review of #381: a Keep is on the case's record as a Reopen is, with the release it moved to,
    who chose (the owner) and how a reopen went."""
    at = datetime(2026, 12, 16, 9, tzinfo=UTC)
    owner = uuid.uuid4()
    rows = [
        SimpleNamespace(
            to_version=3,
            at=at,
            started_by=owner,
            settled={"choice": "keep", "stage": "legal", "outcome": None},
        ),
        SimpleNamespace(
            to_version=4,
            at=at + timedelta(days=1),
            started_by=owner,
            settled={"choice": "reopen", "stage": "legal", "outcome": "Reopened"},
        ),
    ]
    kept, reopened = cases.settled_events(rows)
    assert (kept.kind, kept.action, kept.label, kept.by, kept.by_name) == (
        "settled",
        "keep",
        "v3",
        owner,
        "Owner",
    )
    assert (reopened.action, reopened.stage, reopened.reason) == ("reopen", "legal", "Reopened")
    # and the API sends them: a choice or an outcome its model doesn't take would be a 500
    for e in (kept, reopened):
        cases_routes.EventOut.model_validate(e, from_attributes=True)
    assert "settled" in cases.EventKind.__args__
    # issue 434: a keep in a client admin's release change is theirs; a redo is the owner's
    in_change = [
        SimpleNamespace(**{**r.__dict__, "by_change": True, "change_as": who})
        for r, who in ((rows[0], "admin"), (rows[1], "admin"))
    ]
    assert [e.by_name for e in cases.settled_events(in_change)] == ["Client admin", "Owner"]
    published = SimpleNamespace(**{**rows[0].__dict__, "by_change": True, "change_as": None})
    assert cases.settled_events([published])[0].by_name == "Release change"


async def no_missing(*_: Any) -> list[Any]:
    return []
