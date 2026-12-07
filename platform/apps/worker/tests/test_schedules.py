"""Date rules and schedules (issue 246) against an in-memory case store and a mock engine and
start path: no docker, a frozen clock. What the start path does for real runs in apps/api."""

import asyncio
import uuid
from collections import Counter
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import zm_worker.__main__ as worker_main
from zm_api.errors import Conflict
from zm_worker import schedules as sch

SYSTEM = uuid.uuid4()


def at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(hour=3, tzinfo=UTC)


class World:
    """The store's few statements as in-memory state; `start_case` records each call and, like
    the real one, returns the case an earlier call with the same start key started."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workflow: dict[str, Any] = {"flows": [], "date_rules": []}
        self.cases: dict[str, list[sch.Source]] = {}  # flow -> its cases
        self.values: dict[tuple[uuid.UUID, str], Any] = {}  # (case, field) -> latest value
        self.status: dict[str, str] = {}  # process instance -> case_status
        self.rule_runs: dict[tuple[str, uuid.UUID, date], uuid.UUID] = {}
        self.sched_runs: dict[tuple[str, date, uuid.UUID | None], uuid.UUID] = {}
        self.starts: list[dict[str, Any]] = []
        self.children: dict[str, uuid.UUID] = {}
        self.crash_on_record = False
        self.asked: dict[str, Any] = {}  # start key -> the values it first asked for
        self.history_calls: list[int] = []
        engine = SimpleNamespace(history_variables=self.history_variables)
        self.ctx = SimpleNamespace(operaton=engine, client=SimpleNamespace(slug="pilot"))

        async def system_user(ctx: Any) -> uuid.UUID:
            return SYSTEM

        async def workflow(ctx: Any) -> dict[str, Any]:
            return self.workflow

        async def field_values(ctx: Any, flow: str, field: str) -> list[tuple[uuid.UUID, Any]]:
            return [
                (c.id, self.values[(c.id, field)])
                for c in self.cases.get(flow, [])
                if (c.id, field) in self.values
            ]

        async def cases_of(ctx: Any, flow: str) -> list[sch.Source]:
            return self.cases.get(flow, [])

        async def values(ctx: Any, case_id: uuid.UUID, fields: list[str]) -> dict[str, Any]:
            return {f: self.values[(case_id, f)] for f in fields if (case_id, f) in self.values}

        async def started_case(ctx: Any, user: uuid.UUID, key: str) -> uuid.UUID | None:
            return self.children.get(key)

        async def rule_done(ctx: Any, rule: str, source: uuid.UUID, due: date) -> bool:
            return (rule, source, due) in self.rule_runs

        async def record_rule(
            ctx: Any, rule: str, source: uuid.UUID, due: date, started: uuid.UUID
        ) -> None:
            if self.crash_on_record:
                raise OSError("database went away")
            self.rule_runs.setdefault((rule, source, due), started)

        async def schedule_done(ctx: Any, flow: str, cycle: date, source: uuid.UUID | None) -> bool:
            return (flow, cycle, source) in self.sched_runs

        async def record_schedule(
            ctx: Any, flow: str, cycle: date, source: uuid.UUID | None, started: uuid.UUID
        ) -> None:
            self.sched_runs.setdefault((flow, cycle, source), started)

        async def start_case(ctx: Any, user: uuid.UUID, flow: str, vals: Any, **kw: Any) -> Any:
            self.starts.append({"user": user, "flow": flow, "values": vals, **kw})
            if self.asked.setdefault(kw["start_key"], vals) != vals:  # the real one's 409
                raise Conflict("This Idempotency-Key already started a case with other values")
            child = self.children.setdefault(kw["start_key"], uuid.uuid4())
            return SimpleNamespace(id=child), True

        for name, fn in {
            "_system_user": system_user,
            "_workflow": workflow,
            "_field_values": field_values,
            "_cases_of": cases_of,
            "_values": values,
            "_started_case": started_case,
            "_rule_done": rule_done,
            "_record_rule": record_rule,
            "_schedule_done": schedule_done,
            "_record_schedule": record_schedule,
        }.items():
            monkeypatch.setattr(sch, name, fn)
        monkeypatch.setattr(sch.tasks, "start_case", start_case)

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[Any]:
        self.history_calls.append(len(ids))
        return [
            {"processInstanceId": i, "name": "case_status", "value": self.status[i]}
            for i in ids
            if i in self.status
        ]

    def add_case(self, flow: str, **values: Any) -> sch.Source:
        found = sch.Source(
            uuid.uuid4(),
            f"{flow[:2].upper()}-{len(self.cases.get(flow, [])) + 1}",
            f"i-{uuid.uuid4()}",
        )
        self.cases.setdefault(flow, []).append(found)
        self.values.update({(found.id, k): v for k, v in values.items()})
        return found

    def rule(self, **changes: Any) -> None:
        rule = {
            "key": "renewal",
            "flow": "contract",
            "field": "contract_end",
            "offset": "-P30D",
            "start_flow": "renewal",
            "copy_fields": ["vendor"],
            "link": True,
        }
        self.workflow["date_rules"] = [rule | changes]

    def run(self, now: str, *, rules: bool = True) -> Counter[str]:
        step = sch.date_rules if rules else sch.schedules
        return asyncio.run(step(self.ctx, at(now)))  # type: ignore[arg-type]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_renewal_starts_once_30_days_before_contract_end(world: World) -> None:
    contract = world.add_case("contract", contract_end="2026-07-30", vendor="Acme")
    world.rule()
    assert world.run("2026-06-29") == Counter()  # the day before it falls due
    assert world.starts == []
    assert world.run("2026-06-30") == Counter(started=1)
    assert world.run("2026-06-30") == Counter()  # again the same day
    assert world.run("2026-07-02") == Counter()  # and later: still the one
    [start] = world.starts
    assert start["user"] == SYSTEM and start["flow"] == "renewal"
    assert start["values"] == {"vendor": "Acme"}
    assert start["check_starter"] is False
    assert start["start_key"] == f"zm-rule:renewal:{contract.id}:2026-06-30"
    assert world.rule_runs == {
        ("renewal", contract.id, date(2026, 6, 30)): world.children[start["start_key"]]
    }


def test_a_completed_source_case_fires_too(world: World) -> None:
    done = world.add_case("contract", contract_end="2026-07-30", vendor="Acme")
    world.status[done.instance] = "completed"  # no status filter on the source
    world.rule()
    assert world.run("2026-06-30") == Counter(started=1)
    assert world.history_calls == []  # and nothing asked the engine


def test_moved_contract_end_makes_a_new_due_date(world: World) -> None:
    contract = world.add_case("contract", contract_end="2026-07-30", vendor="Acme")
    world.rule()
    assert world.run("2026-06-30") == Counter(started=1)
    world.values[(contract.id, "contract_end")] = "2026-08-30"  # a correction (260)
    assert world.run("2026-07-15") == Counter()  # the new date isn't due yet
    assert world.run("2026-07-31") == Counter(started=1)
    assert [s["start_key"].rsplit(":", 1)[1] for s in world.starts] == ["2026-06-30", "2026-07-31"]
    assert len(world.rule_runs) == 2 and len(set(world.children.values())) == 2


def test_due_dates_older_than_30_days_are_skipped(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.add_case("contract", contract_end="2026-07-30", vendor="Acme")  # due 2026-06-30
    world.add_case("contract", contract_end="2026-07-12", vendor="Beta")  # due 2026-06-12
    world.rule()
    with caplog.at_level("INFO", logger="zm_worker.schedules"):
        assert world.run("2026-07-12") == Counter(started=1, skipped_old=1)
    assert [s["values"] for s in world.starts] == [{"vendor": "Acme"}]  # 12 days: only the first
    assert any("older than 30 days" in r.getMessage() for r in caplog.records)
    # the boundary: due exactly 30 days ago is too old, 29 days is not
    world.starts.clear()
    assert world.run("2026-07-30") == Counter(skipped_old=2)  # 2026-06-30 is 30 days before
    assert world.run("2026-07-29") == Counter(skipped_old=1)  # 06-30 ran already; 06-12 is old
    assert world.starts == []


def test_a_crash_after_start_does_not_start_twice(world: World) -> None:
    contract = world.add_case("contract", contract_end="2026-07-30", vendor="Acme")
    world.rule()
    world.crash_on_record = True
    with pytest.raises(OSError):
        world.run("2026-06-30")
    assert len(world.children) == 1 and world.rule_runs == {}  # started, but no run row
    world.crash_on_record = False
    assert world.run("2026-06-30") == Counter(started=1)
    assert len(world.starts) == 2 and len(set(world.children.values())) == 1  # same start key
    assert world.starts[0]["start_key"] == world.starts[1]["start_key"]
    assert list(world.rule_runs) == [("renewal", contract.id, date(2026, 6, 30))]

    # a crash again, and the values changed before the retry: the start key is a 409, which means
    # the case exists; its run row is written, pointing at it, and nothing starts twice
    other = world.add_case("contract", contract_end="2026-07-30", vendor="Beta")
    world.crash_on_record = True
    with pytest.raises(OSError):
        world.run("2026-06-30")
    world.crash_on_record = False
    world.values[(other.id, "vendor")] = "Beta Ltd"
    assert world.run("2026-06-30") == Counter(recovered=1)
    first = world.children[f"zm-rule:renewal:{other.id}:2026-06-30"]
    assert world.rule_runs[("renewal", other.id, date(2026, 6, 30))] == first
    assert len(set(world.children.values())) == 2
    assert world.run("2026-06-30") == Counter()


def test_a_rule_with_no_date_or_a_bad_one_is_left_alone(world: World) -> None:
    world.add_case("contract", vendor="Acme")  # no date yet
    world.add_case("contract", contract_end="soon", vendor="Beta")
    world.rule()
    assert world.run("2026-07-30") == Counter()
    assert world.starts == []


def test_quarterly_audit_for_each_completed_store(world: World) -> None:
    stores = [world.add_case("store", name=f"Store {i}") for i in range(6)]
    for i, store in enumerate(stores):
        world.status[store.instance] = "completed" if i < 4 else "open"
    world.workflow["flows"] = [
        {
            "key": "audit",
            "schedule": {
                "every": "P3M",
                "starts": "2026-01-01",
                "for_each": {"flow": "store", "status": "completed"},
                "copy_fields": ["name"],
            },
        }
    ]
    assert world.run("2026-05-10", rules=False) == Counter(started=4)
    assert sorted(s["values"]["name"] for s in world.starts) == [f"Store {i}" for i in range(4)]
    assert {s["start_key"].split(":")[2] for s in world.starts} == {"2026-04-01"}
    assert all(
        s["start_key"].endswith(f":{c.id}") for s, c in zip(world.starts, stores[:4], strict=True)
    )
    assert {s["user"] for s in world.starts} == {SYSTEM}
    assert world.run("2026-06-20", rules=False) == Counter()  # the same quarter
    world.workflow["flows"][0]["schedule"]["for_each"]["status"] = "open"
    assert world.run("2026-06-21", rules=False) == Counter(started=2)  # 'open' is its own run
    world.workflow["flows"][0]["schedule"]["for_each"]["status"] = "any"
    assert world.run("2026-07-01", rules=False) == Counter(started=6)  # the next quarter
    assert world.history_calls  # statuses came from the engine's history


def test_statuses_are_read_in_chunks(world: World) -> None:
    for _ in range(1200):
        store = world.add_case("store")
        world.status[store.instance] = "completed"
    world.workflow["flows"] = [
        {"key": "audit", "schedule": {"every": "P1M", "for_each": {"flow": "store"}}}
    ]
    assert world.run("2026-05-10", rules=False) == Counter(started=1200)
    assert max(world.history_calls) <= 501 and sum(world.history_calls) == 1200


def test_monthly_schedule_runs_once_per_cycle_across_two_runs(world: World) -> None:
    world.workflow["flows"] = [{"key": "report", "schedule": {"every": "P1M"}}]
    assert world.run("2026-05-02", rules=False) == Counter(started=1)
    assert world.run("2026-05-02", rules=False) == Counter()  # a second run the same day
    assert world.run("2026-05-31", rules=False) == Counter()  # or later in the month
    [first] = world.starts
    assert first["start_key"] == "zm-sched:report:2026-05-01:-"
    assert first["values"] == {} and first["user"] == SYSTEM and first["check_starter"] is False
    assert world.run("2026-06-01", rules=False) == Counter(started=1)  # a new cycle
    assert [s["start_key"] for s in world.starts][-1] == "zm-sched:report:2026-06-01:-"
    # no backfill: after a month of downtime only the current cycle runs
    assert world.run("2026-09-15", rules=False) == Counter(started=1)
    assert len(world.starts) == 3


def test_a_future_start_runs_nothing_and_cycles_follow_the_anchor(world: World) -> None:
    world.workflow["flows"] = [
        {"key": "report", "schedule": {"every": "P2W", "starts": "2026-06-10"}}
    ]
    assert world.run("2026-06-09", rules=False) == Counter()
    assert world.run("2026-06-10", rules=False) == Counter(started=1)
    assert world.run("2026-06-23", rules=False) == Counter()
    assert world.run("2026-06-24", rules=False) == Counter(started=1)
    assert [s["start_key"] for s in world.starts] == [
        "zm-sched:report:2026-06-10:-",
        "zm-sched:report:2026-06-24:-",
    ]


def test_cycle_start() -> None:
    p = sch.calendar_period
    assert sch.cycle_start(date(2000, 1, 1), p("P1M"), date(2026, 5, 20)) == date(2026, 5, 1)
    assert sch.cycle_start(date(2026, 1, 31), p("P1M"), date(2026, 3, 1)) == date(2026, 2, 28)
    assert sch.cycle_start(date(2000, 1, 1), p("P1Y"), date(2026, 12, 31)) == date(2026, 1, 1)
    assert sch.cycle_start(date(2026, 6, 10), p("P1D"), date(2026, 6, 10)) == date(2026, 6, 10)
    assert sch.cycle_start(date(2026, 6, 10), p("P1D"), date(2026, 6, 9)) is None


def test_one_client_failing_doesnt_stop_the_others_and_the_tick_runs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zm_worker import away, reconcile, storage_cleanup

    from .test_reconciler import FakeEngine, FakeResolver

    rows = [SimpleNamespace(slug="broken"), SimpleNamespace(slug="pilot")]
    seen: list[Any] = []

    async def fake_ready(conn: object) -> list[SimpleNamespace]:
        return rows

    async def run_client(ctx: SimpleNamespace, now: datetime | None) -> Counter[str]:
        seen.append((ctx.slug, now))
        return Counter(started=1)

    monkeypatch.setattr(sch, "PlatformRegistry", lambda: SimpleNamespace(engine=FakeEngine))
    monkeypatch.setattr(sch, "Resolver", FakeResolver)
    monkeypatch.setattr(sch, "ready_clients", fake_ready)
    monkeypatch.setattr(sch, "run_client", run_client)
    frozen = at("2026-06-01")
    assert asyncio.run(sch.run_all(frozen)) == {
        "broken": Counter(error=1),
        "pilot": Counter(started=1),
    }
    assert [s for s, _ in seen] == ["pilot"] and {n for _, n in seen} == {frozen}

    # the tick runs it at most once an hour
    passes: list[str] = []
    clock = [1000.0]
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.setattr(worker_main.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker_main, "_last_reconcile", None)
    monkeypatch.setattr(reconcile, "run_once", lambda older_than=120.0: None)
    monkeypatch.setattr(storage_cleanup, "run_once", lambda only=None: {})
    monkeypatch.setattr(away, "run_once", lambda: {})
    monkeypatch.setattr(sch, "run_once", lambda now=None: passes.append("schedules") or {})
    worker_main.tick()
    clock[0] += 61  # the reconciler runs again, the schedules don't
    worker_main.tick()
    assert passes == ["schedules"]
    clock[0] += worker_main.SCHEDULE_EVERY
    worker_main.tick()
    assert passes == ["schedules", "schedules"]
