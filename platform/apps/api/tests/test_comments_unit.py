"""Comment threads (#250) without the stack: the database and Operaton are replaced by an
in-memory store; the rules (scope, mentions, edit window) are the real ones."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, comments, tasks
from zm_api.errors import Conflict, FormInvalid, NotFound

CASE = SimpleNamespace(id=uuid.uuid4(), code="MX-0001", flow="f", release_version=1)
ANA, RAJ, EVE, OUT = (uuid.uuid4() for _ in range(4))
NAMES = {ANA: "Ana", RAJ: "Raj", EVE: "Eve", OUT: "Olu"}
SEES = {ANA, RAJ, EVE}


class _Db:
    def connect(self) -> "_Db":
        return self

    async def __aenter__(self) -> "_Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class Store:
    def __init__(self) -> None:
        self.rows: list[comments.Row] = []

    async def insert(self, ctx, case, author, body, task, mentions, file_ids):  # type: ignore[no-untyped-def]
        row = comments.Row(
            len(self.rows) + 1,
            case.id,
            task[0] if task else None,
            task[1] if task else None,
            author,
            body,
            mentions,
            file_ids,
            datetime.now(UTC),
            None,
        )
        self.rows.append(row)
        return row

    async def rows_of(self, ctx, case_id, task_id):  # type: ignore[no-untyped-def]
        return [r for r in self.rows if task_id in (None, r.operaton_task_id)]

    async def get(self, ctx, case_id, comment_id):  # type: ignore[no-untyped-def]
        return next((r for r in self.rows if r.id == comment_id), None)

    async def update(self, ctx, comment_id, body, at):  # type: ignore[no-untyped-def]
        old = self.rows[comment_id - 1]
        self.rows[comment_id - 1] = new = comments.Row(
            *{**old.__dict__, "body": body, "edited_at": at}.values()
        )
        return new


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Store]:
    store = Store()

    async def person(conn: Any, user_id: uuid.UUID) -> tasks.Person:
        return tasks.Person(user_id, {})

    async def cases_by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE}

    async def visible(ctx: Any, user_id: uuid.UUID, case: Any, levels: Any) -> bool:
        return user_id in SEES

    async def people(ctx: Any, ids: list[uuid.UUID]) -> dict:
        return {i: (NAMES[i], i != EVE) for i in ids}

    async def files(ctx: Any, ids: Any) -> dict:
        return {}

    async def task_key(ctx: Any, case: Any, task_id: str) -> str:
        if task_id != "t1":
            raise NotFound("No such task")
        return "bd_check"

    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "_cases_by_code", cases_by_code)
    monkeypatch.setattr(cases, "visible", visible)
    monkeypatch.setattr(comments, "_people", people)
    monkeypatch.setattr(comments, "_files", files)
    monkeypatch.setattr(comments, "_task_def_key", task_key)
    monkeypatch.setattr(comments, "_insert", store.insert)
    monkeypatch.setattr(comments, "_rows", store.rows_of)
    monkeypatch.setattr(comments, "_get", store.get)
    monkeypatch.setattr(comments, "_update", store.update)
    return SimpleNamespace(db=_Db()), store


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_comment_with_a_mention_shows_on_the_case(world: tuple[Any, Store]) -> None:
    """AC4, minus the notification (#231): the comment lists on the case with the mention."""
    ctx, _ = world
    out = run(
        comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="Please look", mentions=[RAJ]))
    )
    assert out.author_name == "Ana" and [m.name for m in out.mentions] == ["Raj"]
    run(comments.post(ctx, RAJ, "MX-0001", comments.CommentIn(body="On a task", task_id="t1")))
    everything = run(comments.list_comments(ctx, RAJ, "MX-0001"))
    assert [c.body for c in everything] == ["Please look", "On a task"]
    assert everything[1].task_def_key == "bd_check"
    only = run(comments.list_comments(ctx, RAJ, "MX-0001", "t1"))
    assert [c.body for c in only] == ["On a task"]
    with pytest.raises(NotFound):  # a task of another case
        run(comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="x", task_id="t9")))


def test_out_of_scope_user_gets_404(world: tuple[Any, Store]) -> None:
    ctx, _ = world
    for call in (
        comments.list_comments(ctx, OUT, "MX-0001"),
        comments.post(ctx, OUT, "MX-0001", comments.CommentIn(body="hi")),
        comments.edit(ctx, OUT, "MX-0001", 1, "hi"),
    ):
        with pytest.raises(NotFound):
            run(call)


def test_mention_of_someone_who_cannot_see_the_case_is_422(world: tuple[Any, Store]) -> None:
    ctx, store = world
    body = comments.CommentIn(body="hi", mentions=[RAJ, OUT, EVE])
    with pytest.raises(FormInvalid) as e:
        run(comments.post(ctx, ANA, "MX-0001", body))
    got = {x.path: x.message for x in e.value.errors}
    assert got == {
        "mentions.1": "Olu can't see this case",
        "mentions.2": "Eve can't see this case",  # deactivated
    }
    assert store.rows == []


def test_edit_after_15_minutes_is_409(world: tuple[Any, Store]) -> None:
    ctx, store = world
    run(comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="first")))
    out = run(comments.edit(ctx, ANA, "MX-0001", 1, "better"))
    assert out.body == "better" and out.edited_at is not None
    with pytest.raises(Exception, match="author"):
        run(comments.edit(ctx, RAJ, "MX-0001", 1, "mine now"))
    old = store.rows[0]
    store.rows[0] = comments.Row(
        *{**old.__dict__, "at": datetime.now(UTC) - timedelta(minutes=16)}.values()
    )
    with pytest.raises(Conflict, match="Comments can't be edited after 15 minutes"):
        run(comments.edit(ctx, ANA, "MX-0001", 1, "too late"))
    assert store.rows[0].body == "better"
