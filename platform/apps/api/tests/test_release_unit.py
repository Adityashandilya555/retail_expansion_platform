"""Release to client (issue 363) without the stack: the purge names every client table that holds a
case id (the guard), runs in an order the foreign keys allow, and only a rehearsal has a preview."""

import asyncio
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from zm_api import drafts, release
from zm_api.registry import Client

from .conftest import bearer, token
from .test_rehearsal_unit import app_for

MIGRATIONS = Path(__file__).resolve().parents[3] / "infra/supabase/client/migrations"
CASE_COLUMN = re.compile(r"^\s*\w*case_ids?\s+uuid", re.MULTILINE)


def case_tables(sql: str) -> set[str]:
    """Tables with a column holding case ids (`case_id`, `source_case_id`, `case_ids`, …)."""
    found = {
        m.group(1)
        for m in re.finditer(r"create table app\.(\w+) \((.*?)\n\);", sql, re.DOTALL)
        if CASE_COLUMN.search(m.group(2))
    }
    added = r"alter table app\.(\w+)\s+add column (?:if not exists )?\w*case_ids?\s+uuid"
    return found | set(re.findall(added, sql))


def migrations() -> str:
    return "\n".join(p.read_text() for p in sorted(MIGRATIONS.glob("*.sql")))


def test_the_purge_names_every_table_that_holds_a_case_id() -> None:
    found = case_tables(migrations())
    assert {"submissions", "schedule_runs", "case_migrations", "case_links"} <= found  # it parses
    assert found - set(release.CASE_TABLES) == set()


def test_the_guard_fails_on_a_new_table_with_a_case_id() -> None:
    new = "create table app.site_photos (\n  id uuid primary key,\n  case_id uuid not null\n);"
    assert case_tables(migrations() + "\n" + new) - set(release.CASE_TABLES) == {"site_photos"}
    added = "alter table app.holidays add column source_case_id uuid;"
    assert "holidays" in case_tables(added)


def test_the_purge_runs_in_an_order_the_foreign_keys_allow() -> None:
    order = [s.split(" where ")[0].removeprefix("delete from app.") for s in release.PURGE]
    # app.away doesn't cascade from users, imported list rows lose their import with it
    assert order.index("away") < order.index("users") == len(order) - 1
    assert order.index("limit_changes") < order.index("users")  # issue 494: nor does this one
    assert order.index("list_rows") < order.index("imports")
    assert order.index("cases") < order.index("imports")
    # what it keeps: the releases, the draft and its checks, and the client's own data
    kept = {"releases", "drafts", "draft_checks", "draft_changes", "holidays", "role_holders"}
    assert kept.isdisjoint(order)


@pytest.mark.parametrize("stage", ["live", "releasing"])
def test_only_a_rehearsal_has_a_release_preview(
    stage: str, rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    pilot = replace(rows["pilot-local"], stage=stage)
    api = app_for({**rows, "pilot-local": pilot}, monkeypatch)

    async def get_client(_conn: Any, by: str, value: Any) -> Client | None:
        return pilot if (by, value) == ("id", pilot.id) else None

    monkeypatch.setattr(drafts, "get_client", get_client)
    url = f"/owner/clients/{pilot.id}/release/preview"
    assert api.get(url, headers=bearer(token("owner", client=None))).status_code == 409
    assert api.get(url, headers=bearer(token("client"))).status_code == 403


class _Bucket:
    def __init__(self, keys: list[str]) -> None:
        self.keys, self.deleted = keys, list[str]()

    async def list_objects(self, prefix: str) -> list[tuple[str, None]]:
        return [(k, None) for k in self.keys if k.startswith(prefix)]

    async def delete_many(self, keys: list[str]) -> int:
        self.deleted += keys
        return len(keys)


def test_the_bucket_loses_the_case_and_start_files_and_nothing_else() -> None:
    bucket = _Bucket(["cases/S-001/legal/deed/1-a.pdf", "start/f/u/plan/2-b.pdf", "brand/logo.png"])
    assert asyncio.run(release.purge_bucket(bucket)) == 2  # type: ignore[arg-type]
    assert bucket.deleted == ["cases/S-001/legal/deed/1-a.pdf", "start/f/u/plan/2-b.pdf"]
    assert asyncio.run(release.purge_bucket(None)) == 0  # qsr-local has no bucket
