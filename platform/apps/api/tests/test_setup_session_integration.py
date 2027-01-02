"""The guided setup session (issue 229) on a real vault: `pytest -m integration` after dev-up.sh.
A new client gets no flow before its central object is settled, each part is one saved change, and
a session opened again goes on from the draft in the database."""

import asyncio
import json
import uuid
from collections.abc import Iterator

import pytest

from zm_api.agent import tools

from .agent.setup_session import ROUNDS, Doc, Op, answers, who
from .agent.test_tools import blank
from .test_batch_integration import OWNER, slug  # noqa: F401 (slug: qsr with its own draft)
from .test_publish import vault_sql
from .test_tasks import Stack

pytestmark = pytest.mark.integration
FLOW: Op = (
    "add_flow",
    {
        "key": "vendor", "name": "Vendors", "case_label": "Vendor", "case_label_plural": "Vendors",
        "icon": "folder", "case_code": "VN-{seq:4}", "start_performers": [who("admin")],
        "start_form": "start", "first_stage": None,
    },
)  # fmt: skip


@pytest.fixture
def new(slug: str) -> Iterator[str]:  # noqa: F811
    """The client as provisioning leaves it: the blank template, nothing published."""
    vault_sql(
        "qsr", "update app.drafts set workflow = %s::jsonb, template_key = 'blank'",
        json.dumps(blank()),
    )  # fmt: skip
    yield slug


def call(client: str, name: str, args: Doc, request: uuid.UUID | None = None) -> Doc:
    """One call of a session of its own: nothing carries over but the vault."""

    async def go() -> Doc:
        async with Stack() as stack:
            ctx = await stack.ctx(client)
            if tools.TOOLS[name].edit is not None:
                read = await tools.call(ctx, OWNER, "get_overview", {})
                args["draft_sha256"] = read["draft_sha256"]
            return await tools.call(ctx, OWNER, name, args, change_request_id=request)

    return asyncio.run(go())


def test_the_session_from_a_new_client_to_the_last_part(new: str) -> None:
    refused = call(new, FLOW[0], dict(FLOW[1]))
    assert not refused["ok"] and "what a case is about" in refused["summary"]
    assert vault_sql("qsr", "select count(*) from app.draft_changes") == [(0,)]
    for part, (tool, args) in ROUNDS:
        assert call(new, "next_steps", {})["session"]["part"] == part
        done = call(new, tool, dict(args))
        assert done["ok"], done
    steps = call(new, "next_steps", {})
    assert steps["session"]["part"] is None
    assert vault_sql("qsr", "select count(*) from app.draft_changes") == [(len(ROUNDS),)]


def test_undoing_the_central_object_asks_it_again(new: str) -> None:
    tool, args = answers(central_name="A Site", central_start="Its name", central_unique="none")
    assert call(new, tool, dict(args))["ok"]
    assert call(new, "next_steps", {})["session"]["ask"][0]["id"] == "associated_objects"
    assert call(new, "undo_change", {})["ok"]
    assert call(new, "next_steps", {})["session"]["ask"][0]["id"] == "central_name"
    assert not call(new, FLOW[0], dict(FLOW[1]))["ok"]
