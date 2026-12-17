"""A client's connections (#245): which the workflow names, what the owner sees and what is kept."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet

from zm_api import connections, secrets
from zm_api.errors import NotFound, UnprocessableContent

CLIENT = uuid.uuid4()


def flow(*steps: tuple[str, str]) -> dict[str, Any]:
    tasks = [
        {"id": n.lower(), "name": n, "integration": {"connector": "http_post", "connection": c}}
        for n, c in steps
    ]
    return {"flows": [{"key": "f", "stages": [{"key": "s", "tasks": tasks}]}]}


class Db:
    def __init__(self) -> None:
        self.rows: dict[str, bytes] = {}

    @asynccontextmanager
    async def connect(self) -> Any:
        async def execute(stmt: Any, params: Any = None) -> Any:
            sql = str(stmt)
            if "app.drafts" in sql:  # the draft, then the live release
                both = [flow(("Vendor", "erp")), flow(("Vendor", "erp"), ("Invoice", "books"))]
                return SimpleNamespace(scalars=lambda: iter(both))
            if "insert into" in sql:
                self.rows[params["k"]] = params["s"]
                return None
            if "where key" in sql:
                return SimpleNamespace(scalar_one_or_none=lambda: self.rows.get(params["k"]))
            return [SimpleNamespace(key=k, updated_at=None) for k in self.rows]

        yield SimpleNamespace(execute=execute)

    begin = connect


def listed(ctx: Any) -> list[tuple[Any, ...]]:
    out = asyncio.run(connections.list_connections(CLIENT, ctx))
    return [(c.key, c.used_by, c.host, c.secret_kind) for c in out]


def put(ctx: Any, key: str, url: str) -> None:
    body = connections.ConnectionIn(url=url, kind="hmac", secret="a-long-shared-secret")
    asyncio.run(connections.put_connection(CLIENT, key, body, ctx))


def test_the_owner_sets_the_url_and_secret_of_a_name_the_workflow_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = SimpleNamespace(db=Db())
    assert listed(ctx) == [("books", ["Invoice"], None, None), ("erp", ["Vendor"], None, None)]
    put(ctx, "erp", "https://erp.example.com/vendors")
    assert listed(ctx)[1] == ("erp", ["Vendor"], "erp.example.com", "hmac")
    assert b"example" not in ctx.db.rows["erp"]  # sealed, URL and all
    assert secrets.unseal(ctx.db.rows["erp"])["secret"] == "a-long-shared-secret"
    with pytest.raises(NotFound):
        put(ctx, "other", "https://erp.example.com/")
    with pytest.raises(UnprocessableContent):
        put(ctx, "books", "http://erp.example.com/")
    # a lost encryption key reads as not set up, not as an error
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    assert listed(ctx)[1] == ("erp", ["Vendor"], None, None)


# --- rehearsal answers (#364) -------------------------------------------------------------------


class Answers:
    """The draft and live release (one connector step each), and `app.rehearsal_answers`."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], str] = {}

    @asynccontextmanager
    async def connect(self) -> Any:
        async def execute(stmt: Any, params: Any = None) -> Any:
            sql = str(stmt)
            if "app.drafts" in sql:
                assert "select release_version from app.cases" in sql  # running cases' releases
                old = flow(("Vendor", "erp"), ("Gone", "erp"))  # only a running case has `gone`
                live = flow(("Vendor", "erp"))
                live["flows"][0]["stages"][0]["cleanup"] = [  # a cleanup's step can be answered
                    {"id": "undo", "name": "Undo", "integration": {"connector": "pdf_letter"}}
                ]
                draft = flow(("Vendor", "erp"), ("Invoice", "books"))
                draft["flows"][0]["stages"][0]["tasks"][1]["integration"]["on_error"] = {"to": "x"}
                return SimpleNamespace(scalars=lambda: iter([old, live, draft]))
            if "insert into" in sql:
                self.rows[(params["f"], params["s"])] = params["a"]
                return None
            if "app.submissions" in sql:
                assert params == {"p": "Rehearsal: %"}
                return [
                    SimpleNamespace(
                        code="MX-1",
                        task_def_key="vendor",
                        form_key="integration:http_post",
                        outcome="done",
                        comment="Rehearsal: nothing sent to 'erp', sample answer",
                        created_at=connections.datetime(2026, 12, 16),
                    )
                ]
            return [
                SimpleNamespace(flow_key=f, step_id=s, answer=a) for (f, s), a in self.rows.items()
            ]

        yield SimpleNamespace(execute=execute)

    begin = connect


def test_the_owner_sets_how_each_connector_step_answers_in_a_rehearsal() -> None:
    ctx = SimpleNamespace(db=Answers())

    def got() -> connections.RehearsalConnectors:
        return asyncio.run(connections.rehearsal_connectors(CLIENT, ctx))

    def answer(step: str, a: str) -> None:
        body = connections.AnswerIn(answer=a)  # type: ignore[arg-type]
        asyncio.run(connections.put_rehearsal_answer(CLIENT, "f", step, body, ctx))

    out = got()
    assert [(s.step_id, s.connector, s.on_error, s.answer) for s in out.steps] == [
        ("gone", "http_post", False, "done"),
        ("invoice", "http_post", True, "done"),
        ("undo", "pdf_letter", False, "done"),
        ("vendor", "http_post", False, "done"),
    ]
    assert [(r.case_code, r.connector) for r in out.runs] == [("MX-1", "http_post")]
    answer("vendor", "stop")
    assert [s.answer for s in got().steps] == ["done", "done", "done", "stop"]
    with pytest.raises(NotFound):
        answer("nope", "refused")
    with pytest.raises(ValueError):
        connections.AnswerIn(answer="maybe")  # type: ignore[arg-type]


def test_a_step_nobody_answered_is_done() -> None:
    async def execute(stmt: Any, params: Any = None) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    conn: Any = SimpleNamespace(execute=execute)
    assert asyncio.run(connections.rehearsal_answer(conn, "f", "vendor")) == "done"
