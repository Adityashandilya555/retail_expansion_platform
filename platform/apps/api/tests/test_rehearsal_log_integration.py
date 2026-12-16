"""The rehearsal log (#362) against real vault and platform schemas: `pytest -m integration`.

Only the databases: v1 and v2, a sample batch and a move are written to qsr's vault (pg-iso) and
the purge step to the platform, and the log reads them back newest first. Moving for real is
test_migration.py's.
"""

import argparse
import asyncio
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from alembic import command
from alembic.config import Config

from zm_api import rehearsal_log

from .test_publish import (
    INI,
    JWT_SECRET,
    PLATFORM_URL,
    Clients,
    Stack,
    platform_sql,
    register,
    vault_sql,
)

pytestmark = pytest.mark.integration

RELEASE = (
    "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
    " process_keys, sha256, published_at) values (%s, %s, '{}', '{}', '{}', '{}', '{}', 'x',"
    " now() - %s * interval '1 hour')"
)


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clients]:
    """qsr's vault only: no engine and not pilot's vault, so it runs on pg-platform and pg-iso."""
    monkeypatch.setenv("PLATFORM_DATABASE_URL", PLATFORM_URL)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    for table in ("app.case_migrations", "app.imports", "app.cases", "app.releases"):
        vault_sql("qsr", f"delete from {table}")
    client_id, slug = asyncio.run(register("qsr", "qsr"))
    clients = Clients({"qsr": client_id}, {"qsr": slug}, uuid.uuid4())
    vault_sql("qsr", RELEASE, 1, "rehearsal-log-v1", 4)
    vault_sql("qsr", RELEASE, 2, "rehearsal-log-v2", 2)
    vault_sql(
        "qsr",
        "insert into app.imports (kind, target, file_name, status, total, imported, created_by,"
        " created_at) values ('cases', 'store_launch', 'Sample sites', 'undone', 20, 20,"
        " gen_random_uuid(), now() - interval '3 hours')",
    )
    vault_sql(
        "qsr",
        "insert into app.case_migrations (from_version, to_version, case_ids, batches, status,"
        " moved, started_at) values (1, 2, array[gen_random_uuid(), gen_random_uuid()], '[]',"
        " 'done', 2, now() - interval '1 hour')",
    )
    asyncio.run(
        platform_sql(
            "insert into platform.provisioning_steps (client_id, step, seq) values (:id, 'release',"
            " 99)",
            id=clients.ids["qsr"],
        )
    )
    yield clients
    for table in ("app.case_migrations", "app.imports", "app.releases"):
        vault_sql("qsr", f"delete from {table}")
    asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))


def test_the_log_reads_releases_imports_moves_and_the_purge(written: Clients) -> None:
    async def go() -> list[Any]:
        async with Stack(written) as stack:
            ctx = await stack.ctx("qsr")
            request = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(platform=stack.registry))
            )
            return await rehearsal_log.get_log(written.ids["qsr"], ctx, request)  # type: ignore[arg-type]

    log = asyncio.run(go())
    assert [(e.kind, e.text, e.status) for e in log] == [
        ("purge", "Rehearsal purged", "pending"),
        ("move", "Moved 2 of 2 sites from v1 to v2", "done"),
        ("release", "Published v2", None),
        ("import", "Imported 20 of 20 store_launch from Sample sites", "undone"),
        ("release", "Published v1", None),
    ]
    assert log[1].changed_decisions == []
