"""Whose blank document counts as taken off (issue 733); the SQL is in test_returned_integration."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from zm_api import tasks

from .test_returned_integration import workflow


@pytest.mark.parametrize(
    ("step", "asked"),
    [("ppl_l1", True), ("ppl_l1__appr_legal_L2", False), ("final", False)],
)
def test_only_a_form_that_opened_with_its_file_can_take_it_off(step: str, asked: bool) -> None:
    form = {"schema": {"properties": {"note": {"x-zm-type": "document"}}}}
    view: Any = SimpleNamespace(
        form=form,
        form_key=step,
        release=SimpleNamespace(workflow=workflow()),
        case=SimpleNamespace(id=1, flow="store_launch"),
        task={"taskDefinitionKey": step, "created": "2026-12-31T10:00:00.000+0000"},
        item=SimpleNamespace(item_key=None),
    )
    conn = AsyncMock()
    conn.execute.return_value = [SimpleNamespace(field="note")]
    assert asyncio.run(tasks.taken_off(conn, view, ["note"])) == (["note"] if asked else [])
