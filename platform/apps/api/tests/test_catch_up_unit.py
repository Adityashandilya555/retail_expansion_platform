"""#687: `migration.catch_up`, the cases moved before a move gave them what their release reads."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import migration, repair, tasks

from .conftest import lock_free

LACKS = "Unknown property used in expression: ${parking == 'yes'}. Cause: Cannot resolve identifier"


def job(id_: str, instance: str, message: str | None) -> dict[str, Any]:
    return {"id": id_, "processInstanceId": instance, "exceptionMessage": message}


class World:
    """Two moved cases, MX-1 running and MX-2 ended, and the engine's jobs out of retries."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, jobs: list[dict[str, Any]]) -> None:
        self.jobs, self.retried, self.seeded = jobs, [], []  # type: ignore[var-annotated]
        self.rows = [
            SimpleNamespace(id=uuid.uuid4(), code=c, release_version=2, came_from=None)
            for c in ("MX-1", "MX-2")
        ]
        lock_free(monkeypatch)
        monkeypatch.setattr(migration, "_CAUGHT_UP", set())
        monkeypatch.setattr(tasks, "_cases_by_code", self.cases)
        monkeypatch.setattr(migration, "_release", self.release)
        monkeypatch.setattr(repair, "_seed", self.seed)
        self.ctx: Any = SimpleNamespace(
            db=self, operaton=self, client=SimpleNamespace(slug="pilot-local")
        )

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    async def execute(self, *_: Any) -> Any:
        return SimpleNamespace(all=lambda: self.rows)

    async def release(self, _conn: Any, version: int) -> Any:
        return SimpleNamespace(version=version, workflow={"flows": []}, routing_vars={})

    async def cases(self, _conn: Any, codes: list[str]) -> dict[str, Any]:
        return {
            r.code: SimpleNamespace(id=r.id, code=r.code, flow="f", process_instance_id=r.code)
            for r in self.rows
        }

    async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": "MX-1"}]

    async def seed(self, _ctx: Any, case: Any, root: str, unsent: Any) -> Any:
        self.seeded.append(case.code)
        return {"parking"}, {root, "stage-1"}

    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        assert query == {"noRetriesLeft": "true"}
        return self.jobs

    async def retry_job(self, id_: str) -> None:
        self.retried.append(id_)

    def run(self) -> dict[str, int]:
        return dict(asyncio.run(migration.catch_up(self.ctx)))


def test_only_jobs_that_failed_on_what_the_case_lacked_run_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(
        monkeypatch,
        [
            job("main", "MX-1", f"{LACKS} 'parking'"),
            job("stage", "stage-1", f"{LACKS} 'parking'"),
            job("cut", "MX-1", f"Unknown property used in expression: ${{{'x' * 700}"[:666]),
            job("other variable", "MX-1", f"{LACKS} 'typo'"),
            job("other property", "MX-1", "Unknown property used in expression: ${a.b}. Cause: b"),
            job("other failure", "MX-1", "Connection refused"),
            job("no message", "MX-1", None),
            job("other case", "MX-9", f"{LACKS} 'parking'"),
        ],
    )
    assert world.run() == {"moved_case_resumed": 3}
    assert world.retried == ["main", "stage", "cut"]
    assert world.seeded == ["MX-1"]  # MX-2 ended


def test_a_case_is_done_once_and_a_failed_one_again(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(monkeypatch, [])
    asked: list[str] = []

    async def down(_ctx: Any, case: Any, *_: Any) -> Any:
        asked.append(case.code)
        raise OSError("engine down")

    with monkeypatch.context() as m:
        m.setattr(repair, "_seed", down)
        assert world.run() == {"catch_up_failed": 1}
    assert world.run() == {}
    assert world.run() == {}
    assert (asked, world.seeded) == (["MX-1"], ["MX-1"])
