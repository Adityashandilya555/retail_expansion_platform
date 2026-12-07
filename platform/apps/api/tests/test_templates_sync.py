"""`zm-api templates sync` against local pg-platform (#18): `pytest -m integration`."""

import argparse
import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import cli

pytestmark = pytest.mark.integration

URL = (
    "postgresql+asyncpg://postgres:postgres@localhost:"
    f"{os.environ.get('PG_PLATFORM_PORT', 5433)}/postgres"
)
INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture(autouse=True)
def platform_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLATFORM_DATABASE_URL", URL)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")


async def rows() -> list[dict]:
    engine = create_async_engine(URL)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    "select key, version, name, workflow_json->'flows'->0->>'key' as flow "
                    "from platform.templates where key in ('matrix-retail', 'qsr') order by key"
                )
            )
            return [dict(r) for r in result.mappings()]
    finally:
        await engine.dispose()


def test_sync_twice_keeps_one_row_per_key_and_version() -> None:
    assert cli.main(["templates", "sync"]) == 0
    first = asyncio.run(rows())
    assert cli.main(["templates", "sync"]) == 0
    second = asyncio.run(rows())
    assert first == second
    assert [(r["key"], r["version"], r["flow"]) for r in second] == [
        ("matrix-retail", 1, "store_launch"),
        ("qsr", 1, "store_launch"),
    ]


async def run(statement: str, **params: object) -> list[dict]:
    engine = create_async_engine(URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return [dict(r) for r in result.mappings()] if result.returns_rows else []
    finally:
        await engine.dispose()


def save_client_template(key: str, version: int = 1) -> None:
    """A template an owner saved from a release (what the save-as-template route writes)."""
    asyncio.run(
        run(
            "insert into platform.templates (key, version, name, workflow_json, origin,"
            " source_client, source_version) values (:key, :v, 'Saved', '{}'::jsonb, 'client',"
            " 'shop', 2)",
            key=key,
            v=version,
        )
    )


def forget_client_templates() -> None:
    asyncio.run(run("delete from platform.templates where origin = 'client'"))


def test_sync_leaves_client_templates() -> None:
    """A template an owner saved from a release (#227) is never touched by the disk sync."""
    forget_client_templates()
    save_client_template("saved_by_an_owner")  # a key no folder in packages/templates has
    try:
        assert cli.main(["templates", "sync"]) == 0
        found = asyncio.run(
            run(
                "select name, origin, workflow_json::text as wf from platform.templates"
                " where key = 'saved_by_an_owner'"
            )
        )
        assert found == [{"name": "Saved", "origin": "client", "wf": "{}"}]
        assert len(asyncio.run(rows())) == 2  # the disk ones are synced as before
    finally:
        forget_client_templates()


def test_sync_refuses_a_disk_key_saved_as_a_client_template(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A client template under a key a folder now has would disagree with the disk one: sync
    fails naming the key, and writes nothing."""
    forget_client_templates()
    save_client_template("qsr", version=2)  # the disk row is (qsr, 1)
    try:
        assert cli.main(["templates", "sync"]) == 1
        assert "qsr" in capsys.readouterr().err
        found = asyncio.run(
            run("select version from platform.templates where key = 'qsr' order by 1")
        )
        assert [r["version"] for r in found] == [1, 2]
    finally:
        forget_client_templates()
        assert cli.main(["templates", "sync"]) == 0
