"""Comment threads (#250) without the stack: the database and Operaton are replaced by an
in-memory store and a counting engine; the rules (scope, mentions, edit window, bounds) are the
real ones."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from zm_api import cases, comments, tasks
from zm_api.errors import Conflict, Forbidden, FormInvalid, NotFound

CASE = SimpleNamespace(
    id=uuid.uuid4(), code="MX-0001", flow="f", release_version=1, archived_at=None
)
ANA, RAJ, LEE, UMA, OUT, TAL, EVE = (uuid.uuid4() for _ in range(7))
NAMES = {
    ANA: "Ana",
    RAJ: "Raj",
    LEE: "Lee",
    UMA: "Uma",
    OUT: "Olu",
    TAL: "Tal",
    EVE: "Eve",  # deactivated: not in the directory
}
SEES = {ANA, RAJ, LEE, TAL}  # who `cases.visible` admits as the caller
LEVELS = [
    {"n": 1, "scope": "own"},
    {"n": 2, "scope": "department"},
    {"n": 3, "scope": "all"},
]
WORKFLOW = {
    "org": {"departments": [{"key": "bd", "levels": LEVELS}, {"key": "ops", "levels": LEVELS}]}
}


def member(name: str, levels: dict[str, int], admin: bool = False) -> comments.Member:
    return comments.Member(name, levels, frozenset(), admin)


def directory() -> comments.Directory:
    return comments.Directory(
        {
            ANA: member("Ana", {"bd": 1}, admin=True),  # all
            RAJ: member("Raj", {"bd": 1}),  # started the case
            LEE: member("Lee", {"bd": 2}),  # bd's lead: the case reached bd
            UMA: member("Uma", {"ops": 2}),  # ops' lead: it hasn't reached ops
            OUT: member("Olu", {"bd": 1}),  # no part in it
            TAL: member("Tal", {"ops": 1}),  # an open task offers it to them
        },
        frozenset({RAJ}),
        WORKFLOW,
    )


class _Db:
    def connect(self) -> "_Db":
        return self

    async def __aenter__(self) -> "_Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class Engine:
    """Counts every call; two open tasks of the case, one offered to Tal."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def all_tasks(self, query: dict) -> list[dict]:
        self.calls.append("all_tasks")
        return [{"id": "t1", "assignee": None}, {"id": "t2", "assignee": str(RAJ)}]

    async def identity_links(self, task_id: str) -> list[dict]:
        self.calls.append("identity_links")
        return [{"userId": str(TAL), "type": "candidate"}] if task_id == "t1" else []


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

    async def edit(self, ctx, case_id, comment_id, author, body):  # type: ignore[no-untyped-def]
        if comment_id > len(self.rows):
            return None
        old = self.rows[comment_id - 1]
        if old.author != author or datetime.now(UTC) - old.at > timedelta(minutes=15):
            return None
        self.rows[comment_id - 1] = new = comments.Row(
            *{**old.__dict__, "body": body, "edited_at": datetime.now(UTC)}.values()
        )
        return new


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Store]:
    store = Store()
    engine = Engine()
    reached_calls: list[str] = []

    async def person(conn: Any, user_id: uuid.UUID) -> tasks.Person:
        return tasks.Person(user_id, {})

    async def cases_by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE}

    async def visible(ctx: Any, user_id: uuid.UUID, case: Any, levels: Any) -> bool:
        return user_id in SEES

    async def reached(ctx: Any, departments: Any, only: Any, *a: Any) -> set[str]:
        reached_calls.append(",".join(sorted(departments)))
        return {"MX-0001"} if "bd" in departments else set()

    async def directory_of(ctx: Any, case: Any) -> comments.Directory:
        return directory()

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
    monkeypatch.setattr(cases, "_reached", reached)
    monkeypatch.setattr(comments, "_directory", directory_of)
    monkeypatch.setattr(comments, "_people", people)
    monkeypatch.setattr(comments, "_files", files)
    monkeypatch.setattr(comments, "_task_def_key", task_key)
    monkeypatch.setattr(comments, "_insert", store.insert)
    monkeypatch.setattr(comments, "_rows", store.rows_of)
    monkeypatch.setattr(comments, "_get", store.get)
    monkeypatch.setattr(comments, "_edit", store.edit)
    ctx = SimpleNamespace(
        db=_Db(), operaton=engine, engine_calls=engine.calls, reached=reached_calls
    )
    return ctx, store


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


def test_nothing_is_read_once_the_comment_is_saved(
    world: tuple[Any, Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#749: a full pool then would answer "Busy, try again", and trying again posts it twice."""
    ctx, store = world

    def until_saved(read: Any) -> Any:
        async def reading(*args: Any) -> Any:
            if store.rows:
                raise PoolTimeout("QueuePool limit of size 5")
            return await read(*args)

        return reading

    for name in ("_people", "_files"):
        monkeypatch.setattr(comments, name, until_saved(getattr(comments, name)))
    out = run(comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="Hi", mentions=[RAJ])))
    assert (out.author_name, out.mentions[0].name, len(store.rows)) == ("Ana", "Raj", 1)


def test_a_task_of_another_case_is_404(world: tuple[Any, Store]) -> None:
    ctx, store = world
    with pytest.raises(NotFound):
        run(comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="x", task_id="t9")))
    assert store.rows == []


def test_task_comments_follow_case_visibility(world: tuple[Any, Store]) -> None:
    """Whoever can see the case sees all of its comments, task ones too; anyone else, 404. (The
    task form's sections hidden at a level don't hide its comments: the rule is the case's.)"""
    ctx, _ = world
    run(comments.post(ctx, RAJ, "MX-0001", comments.CommentIn(body="On a task", task_id="t1")))
    for reader in (ANA, LEE, TAL):
        assert [c.body for c in run(comments.list_comments(ctx, reader, "MX-0001"))] == [
            "On a task"
        ]
    with pytest.raises(NotFound):
        run(comments.list_comments(ctx, OUT, "MX-0001"))
    with pytest.raises(NotFound):
        run(comments.list_comments(ctx, OUT, "MX-0001", "t1"))


def test_out_of_scope_user_gets_404(world: tuple[Any, Store]) -> None:
    ctx, _ = world
    for call in (
        comments.list_comments(ctx, OUT, "MX-0001"),
        comments.post(ctx, OUT, "MX-0001", comments.CommentIn(body="hi")),
        comments.edit(ctx, OUT, "MX-0001", 1, "hi"),
        comments.mentionable(ctx, OUT, "MX-0001"),
    ):
        with pytest.raises(NotFound):
            run(call)


def test_mention_of_someone_who_cannot_see_the_case_is_422(world: tuple[Any, Store]) -> None:
    ctx, store = world
    body = comments.CommentIn(body="hi", mentions=[RAJ, OUT, EVE, UMA, LEE, TAL])
    with pytest.raises(FormInvalid) as e:
        run(comments.post(ctx, ANA, "MX-0001", body))
    got = {x.path: x.message for x in e.value.errors}
    assert got == {
        "mentions.1": "Olu can't see this case",
        "mentions.2": "Eve can't see this case",  # deactivated
        "mentions.3": "Uma can't see this case",  # a lead of a department it hasn't reached
    }
    assert store.rows == []


def test_mentionable_is_bounded_and_filtered(
    world: tuple[Any, Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One task query and one identity-links call per open task, one `_reached` per department:
    however many people the client has."""
    ctx, _ = world
    found = run(comments.mentionable(ctx, ANA, "MX-0001"))
    assert [p.name for p in found] == ["Ana", "Lee", "Raj", "Tal"]  # by name
    assert ctx.engine_calls == ["all_tasks", "identity_links", "identity_links"]
    assert ctx.reached == ["bd", "ops"]
    assert [p.name for p in run(comments.mentionable(ctx, ANA, "MX-0001", "  AN"))] == ["Ana"]
    # 400 more people in scope: the same calls, and at most 200 listed
    many = {uuid.uuid4(): member(f"P{n:03}", {"bd": 3}) for n in range(400)}
    many[ANA] = member("Ana", {"bd": 1}, admin=True)

    async def big(ctx: Any, case: Any) -> comments.Directory:
        return comments.Directory(many, frozenset(), WORKFLOW)

    monkeypatch.setattr(comments, "_directory", big)
    ctx.engine_calls.clear()
    assert len(run(comments.mentionable(ctx, ANA, "MX-0001"))) == comments.MAX_PEOPLE
    assert ctx.engine_calls == ["all_tasks", "identity_links", "identity_links"]


def test_mentions_and_files_are_capped_at_20() -> None:
    comments.CommentIn(body="x", mentions=[uuid.uuid4() for _ in range(20)])
    with pytest.raises(ValidationError):
        comments.CommentIn(body="x", mentions=[uuid.uuid4() for _ in range(21)])
    with pytest.raises(ValidationError):
        comments.CommentIn(body="x", file_ids=[uuid.uuid4() for _ in range(21)])


def test_another_users_upload_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    """The files query only finds the author's confirmed uploads: a file id it doesn't return
    (someone else's, unconfirmed, another case's) is 422 at `file_ids.<i>`, and nothing is
    stored."""
    asked: list[tuple[str, Any]] = []

    class Conn:
        async def execute(self, statement: Any, params: Any = None) -> list:
            asked.append((str(statement), params))
            return []  # none of the ids is the author's

    class Db:
        def begin(self) -> "Db":
            return self

        async def __aenter__(self) -> Conn:
            return Conn()

        async def __aexit__(self, *_: object) -> None:
            return None

    theirs = uuid.uuid4()
    with pytest.raises(FormInvalid) as e:
        run(comments._insert(SimpleNamespace(db=Db()), CASE, ANA, "hi", None, [], [theirs]))  # type: ignore[arg-type]
    assert [(x.path, x.message) for x in e.value.errors] == [
        ("file_ids.0", comments.NOT_FOR_COMMENT)
    ]
    # issue 676: only what was uploaded for a comment on this case is looked for
    ((sql, params),) = asked
    for part in (
        "uploaded_by = :u",
        "status = 'confirmed'",
        "case_id = :c",
        "task_def_key = :k",
        "field = :k",
        "version is null",
    ):
        assert f" and {part}" in sql
    assert " or " not in sql
    assert params == {"ids": [theirs], "u": ANA, "c": CASE.id, "k": "comment"}


def test_a_comments_file_is_held_and_never_claimed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 676: it stays a comment's file, in no document field and with no version."""
    mine, statements, held = uuid.uuid4(), [], []

    class Stop(Exception):
        pass

    class Conn:
        async def execute(self, statement: Any, params: Any = None) -> list:
            statements.append(str(statement))
            if "insert into app.comments" in statements[-1]:
                assert params["f"] == [mine]
                raise Stop
            return [SimpleNamespace(id=mine, key="cases/MX-0001/comment/comment/x.pdf")]

    @asynccontextmanager
    async def begin() -> Any:
        yield Conn()

    async def hold(_conn: Any, keys: list[str]) -> None:
        held.extend(keys)

    async def open_case(*_: Any) -> None:
        return None

    monkeypatch.setattr(comments.tasks, "_hold", hold)
    monkeypatch.setattr(comments.tasks, "hold_unarchived", open_case)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(begin=begin))
    with pytest.raises(Stop):
        run(comments._insert(ctx, CASE, ANA, "hi", None, [], [mine]))
    assert held == ["cases/MX-0001/comment/comment/x.pdf"]
    assert not any("update app.files" in s for s in statements)


def test_edit_after_15_minutes_is_409(world: tuple[Any, Store]) -> None:
    ctx, store = world
    run(comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="first")))
    out = run(comments.edit(ctx, ANA, "MX-0001", 1, "better"))
    assert out.body == "better" and out.edited_at is not None
    old = store.rows[0]
    store.rows[0] = comments.Row(
        *{**old.__dict__, "at": datetime.now(UTC) - timedelta(minutes=16)}.values()
    )
    with pytest.raises(Conflict, match="Comments can't be edited after 15 minutes"):
        run(comments.edit(ctx, ANA, "MX-0001", 1, "too late"))
    assert store.rows[0].body == "better"


def test_a_non_author_edit_is_403_and_an_unknown_comment_404(world: tuple[Any, Store]) -> None:
    ctx, store = world
    run(comments.post(ctx, ANA, "MX-0001", comments.CommentIn(body="first")))
    with pytest.raises(Forbidden, match="author"):
        run(comments.edit(ctx, RAJ, "MX-0001", 1, "mine now"))
    with pytest.raises(NotFound):
        run(comments.edit(ctx, ANA, "MX-0001", 99, "x"))
    assert store.rows[0].body == "first"
