"""How far a pause and a resume are (issue 732), on a scripted platform database and a faked
engine; `test_client_pause_integration.py` runs them on the real ones."""

import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_worker import client_pauses

CLIENT = "c1"


class Killed(BaseException):
    pass


class Platform:
    """One paused client: its `client_pauses` row, and every progress the console could read."""

    def __init__(self, **pause: Any) -> None:
        start = {"id": 1, "client_id": CLIENT, "resume_at": None, "total": None, "done": 0}
        self.pause = {**start, "error": None, "ended": False, **pause}
        self.status = "revoked"
        self.seen: list[tuple[int | None, int]] = []

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    async def execute(self, stmt: Any, params: dict[str, Any]) -> None:
        sql = str(stmt)
        if "set total = :t" in sql:
            self.pause.update(total=params["t"], done=params["d"], error=params["e"])
            self.seen.append((params["t"], params["d"]))
        elif "set ended_at" in sql:
            self.pause["ended"] = True
        else:
            assert "set status = 'ready'" in sql
            self.status = "ready"


class Cases:
    """500 running cases, and a worker that can die, or an engine that can be away."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, held: bool, count: int = 500) -> None:
        self.held = {f"S-{n:03}": held for n in range(count)}
        self.dies_after: int | None = None
        self.down = False
        self.refuses = ""
        self.cut: set[str] = set()

        async def cases(ctx: Any) -> list[Any]:
            return [
                SimpleNamespace(code=c, still=h, ours=h, cut=c in self.cut)
                for c, h in self.held.items()
            ]

        async def batch(ctx: Any, codes: Any, resuming: bool) -> tuple[int, str | None]:
            if self.down:
                return 0, f"{codes[0]}: OperatonError"
            if self.dies_after is not None and self.dies_after <= 0:
                raise Killed
            self.dies_after = None if self.dies_after is None else self.dies_after - len(codes)
            fine = [c for c in codes if c != self.refuses]
            self.held.update(dict.fromkeys(fine, not resuming))
            self.cut -= set(fine)
            return len(fine), None

        async def finished(ctx: Any) -> None:
            return None

        monkeypatch.setattr(client_pauses, "_cases", cases)
        monkeypatch.setattr(client_pauses, "_batch", batch)
        monkeypatch.setattr(client_pauses.case_controls, "finish_resumes", finished)


def go(platform: Platform) -> None:
    pause = SimpleNamespace(**platform.pause)
    asyncio.run(client_pauses._go_through(platform, None, pause))  # type: ignore[arg-type]


def test_a_resume_shows_one_total_throughout_also_after_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform, cases = Platform(resume_at="now"), Cases(monkeypatch, held=True)
    cases.dies_after = 120
    with pytest.raises(Killed):
        go(platform)
    assert (platform.seen[-1], platform.status) == ((500, 120), "revoked")
    cases.dies_after = None
    go(platform)
    assert {total for total, _ in platform.seen} == {500}
    done = [d for _, d in platform.seen]
    assert done == sorted(done) and done[-1] == 500
    assert platform.pause["ended"] and platform.status == "ready"


def test_a_pause_counts_every_running_case_and_leaves_the_client_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform, cases = Platform(), Cases(monkeypatch, held=False)
    go(platform)
    assert platform.seen[0] == (500, 0) and platform.seen[-1] == (500, 500)
    cases.held["S-late"] = False  # it started while the others were held
    go(platform)
    assert platform.seen[-1] == (501, 501) and platform.status == "revoked"


def test_an_engine_that_is_away_stops_the_pass_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    platform, cases = Platform(resume_at="now"), Cases(monkeypatch, held=True)
    cases.down = True
    go(platform)
    assert platform.pause["error"] == "S-000: OperatonError" and len(platform.seen) == 2
    assert platform.status == "revoked"
    cases.down = False
    go(platform)
    assert platform.pause["error"] is None and platform.status == "ready"


@pytest.mark.parametrize("resume_at", [None, "now"])
def test_a_case_that_keeps_refusing_is_named(
    monkeypatch: pytest.MonkeyPatch, resume_at: str | None
) -> None:
    """Else the client stays locked and nothing says why."""
    platform = Platform(resume_at=resume_at)
    cases = Cases(monkeypatch, held=resume_at is not None, count=30)
    cases.refuses = "S-007"
    go(platform)
    assert platform.seen[-1] == (30, 29)
    assert platform.pause["error"] == "S-007: not done yet"
    assert platform.status == "revoked"


def test_a_stopped_case_that_cant_be_recorded_counts_as_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform, cases = Platform(resume_at="now"), Cases(monkeypatch, held=False, count=1)
    cases.cut, cases.down = {"S-000"}, True
    go(platform)
    assert set(platform.seen) == {(1, 0)} and platform.status == "revoked"
    assert platform.pause["error"] == "S-000: OperatonError"
    cases.down = False
    go(platform)
    assert platform.seen[-1] == (1, 1) and platform.status == "ready"


def test_a_resume_with_nothing_to_wake_lets_people_in(monkeypatch: pytest.MonkeyPatch) -> None:
    platform = Platform(resume_at="now")
    Cases(monkeypatch, held=True, count=0)
    go(platform)
    assert platform.status == "ready"


def test_a_slow_client_keeps_no_other_waiting_and_a_stop_ends_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop, seen = threading.Event(), []
    clients = [SimpleNamespace(id=1, slug="slow")]

    async def found(platform: Any) -> list[Any]:
        return list(clients)

    async def passes(platform: Any, client: Any) -> None:
        seen.append(client.slug)
        if client.slug == "slow":
            clients.append(SimpleNamespace(id=2, slug="paused since"))
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                seen.append("put back")
                raise
        stop.set()

    monkeypatch.setattr(client_pauses, "PlatformRegistry", Registry)
    monkeypatch.setattr(client_pauses, "paused_clients", found)
    monkeypatch.setattr(client_pauses, "run_client", passes)
    asyncio.run(client_pauses.watch(stop, every=0.01))
    assert seen[:2] == ["slow", "paused since"] and seen[-1] == "put back"
    assert seen.count("slow") == 1  # one pass at a time over a client


class Registry:
    def engine(self) -> None:
        return None

    async def aclose(self) -> None:
        return None
