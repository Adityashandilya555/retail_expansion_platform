"""Issue 244 without the stack: the webhook's signature, dedupe, typed mapping, unmatched handling
and what reaches the engine; "Mark received"; against a fake database and a fake engine."""

import asyncio
import hashlib
import hmac
import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import cases, hooks, releases, secrets, tasks
from zm_api.errors import Conflict, Forbidden, FormInvalid, NotFound
from zm_api.main import create_app

SECRET = "s" * 32
SYSTEM, ASHA = uuid.uuid4(), uuid.uuid4()
CASE = tasks.Case(
    id=uuid.uuid4(),
    code="MX-0001",
    flow="f",
    release_version=1,
    process_instance_id="pi-1",
    created_at=None,  # type: ignore[arg-type]
)
WORKFLOW: dict[str, Any] = {
    "schema_version": 4,
    "events": [
        {
            "key": "vendor_signed",
            "label": "Vendor signed",
            "case_code_from": "data.case",
            "sets": [
                {"from": "data.signed_on", "field": "vendor_signed_on"},
                {"from": "data.note", "field": "note"},
            ],
        }
    ],
    "fields": {
        "vendor_signed_on": {"type": "date", "label": "Signed on"},
        "note": {"type": "text", "label": "Note"},
    },
    "flows": [
        {
            "key": "f",
            "stages": [
                {
                    "key": "legal",
                    "department": "legal",
                    "tasks": [
                        {"id": "w", "name": "Signs", "wait": {"event": "vendor_signed"}},
                    ],
                }
            ],
        }
    ],
}
ROUTING = {"review": ["vendor_signed_on"]}
"""Only the date routes: the note stays with us (D5)."""


class Res:
    def __init__(self, value: Any = None, rows: list[Any] | None = None) -> None:
        self.value, self.rows = value, rows or []

    def scalar_one_or_none(self) -> Any:
        return self.value

    scalar_one = scalar_one_or_none

    def one(self) -> Any:
        return self.value

    def __iter__(self) -> Any:
        return iter(self.rows)


class FakeDb:
    def __init__(self, sealed: dict[str, Any] | None) -> None:
        self.box = secrets.seal(sealed) if sealed else None
        self.inbox: dict[tuple[str, str], dict[str, Any]] = {}
        self.submissions: dict[uuid.UUID, dict[str, Any]] = {}
        self.values: list[dict[str, Any]] = []
        self.admin = False

    @asynccontextmanager
    async def connect(self) -> Any:
        db = self

        class Conn:
            async def execute(self, stmt: Any, params: Any = None) -> Res:
                sql = " ".join(str(stmt).split())
                if "from app.event_secrets where" in sql:
                    return Res(db.box)
                if "insert into app.event_secrets" in sql:
                    db.box = params["s"]
                    return Res()
                if "select event_key, sealed, updated_at" in sql:
                    row = SimpleNamespace(event_key="vendor_signed", sealed=db.box, updated_at=None)
                    return Res(rows=[row] if db.box else [])
                if "from app.events_inbox" in sql:
                    return Res(rows=list(db.inbox.values()))
                if "insert into app.events_inbox" in sql:
                    key = (params["k"], params["d"])
                    if key in db.inbox:
                        return Res(None)
                    db.inbox[key] = {**params, "id": len(db.inbox) + 1, "status": "received"}
                    return Res(db.inbox[key]["id"])
                if "update app.events_inbox" in sql:
                    row = next(r for r in db.inbox.values() if r["id"] == params["id"])
                    row.update(status=params["s"], reason=params["r"], submission=params["sub"])
                    return Res()
                if "from app.users where is_system" in sql:
                    return Res(SYSTEM)
                if "is_client_admin" in sql:
                    return Res(db.admin)
                if "insert into app.submissions" in sql:
                    db.submissions[params["id"]] = params
                    return Res()
                if "insert into app.case_values" in sql:
                    db.values += params
                    return Res()
                if "delete from app.submissions" in sql:
                    db.submissions.pop(params["s"])
                    db.values = [v for v in db.values if v["s"] != params["s"]]
                    return Res()
                if "select workflow, routing_vars from app.releases" in sql:
                    return Res(SimpleNamespace(workflow=WORKFLOW, routing_vars=ROUTING))
                if "select workflow from app.releases" in sql:
                    return Res(WORKFLOW)
                raise AssertionError(sql)

        yield Conn()

    begin = connect


class Engine:
    def __init__(self, takes: int = 1) -> None:
        self.takes, self.calls = takes, []

    async def correlate_all(self, message: str, key: str, values: dict[str, Any]) -> int:
        self.calls.append((message, key, values))
        return self.takes

    async def aclose(self) -> None:
        pass


def context(sealed: dict[str, Any] | None, takes: int = 1) -> Any:
    return SimpleNamespace(
        db=FakeDb(sealed), operaton=Engine(takes), client=SimpleNamespace(slug="acme")
    )


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def active(conn: Any) -> Any:
        return SimpleNamespace(workflow=WORKFLOW)

    async def by_code(conn: Any, codes: list[str]) -> dict[str, tasks.Case]:
        return {c: CASE for c in codes if c == CASE.code}

    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)


class Resolver:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    async def resolve(self, slug: str) -> Any:
        return self.ctx if slug == "acme" else None

    async def aclose(self) -> None:
        pass


def post(ctx: Any, body: Any, *, sign: str | None = SECRET, **headers: str) -> Any:
    raw = json.dumps(body).encode()
    if sign is not None:
        mac = hmac.new(sign.encode(), raw, hashlib.sha256).hexdigest()
        headers.setdefault("X-Zm-Signature", f"sha256={mac}")
    with TestClient(create_app(Resolver(ctx))) as http:  # type: ignore[arg-type]
        return http.post(
            "/hooks/acme/vendor_signed",
            content=raw,
            headers={"Content-Type": "application/json", **headers},
        )


SIGNED = {"data": {"case": "MX-0001", "signed_on": "2026-12-01", "note": "via e-sign"}}
HMAC = {"kind": "hmac", "secret": SECRET}


def test_a_signed_delivery_saves_the_values_as_the_system_user_then_moves_the_case() -> None:
    ctx = context(HMAC)
    answer = post(ctx, SIGNED, **{"X-Zm-Delivery": "d1"})
    assert answer.status_code == 202, answer.text
    assert answer.json() == {"status": "matched"}
    (sub,) = ctx.db.submissions.values()
    assert sub["by"] == SYSTEM and sub["tdk"] == "event:vendor_signed"
    assert sub["src"] == "event:vendor_signed:d1"
    assert {v["f"]: v["v"] for v in ctx.db.values} == {
        "vendor_signed_on": "2026-12-01",
        "note": "via e-sign",
    }
    # only the routing value reaches the engine, by the case code
    assert ctx.operaton.calls == [
        ("zm_vendor_signed", "MX-0001", {"vendor_signed_on": "2026-12-01"})
    ]
    assert ctx.db.inbox["vendor_signed", "d1"]["status"] == "matched"


def test_the_same_delivery_twice_is_ignored() -> None:
    ctx = context(HMAC)
    assert post(ctx, SIGNED, **{"X-Zm-Delivery": "d1"}).status_code == 202
    again = post(ctx, SIGNED, **{"X-Zm-Delivery": "d1"})
    assert again.status_code == 200 and again.json() == {"status": "duplicate"}
    assert len(ctx.operaton.calls) == 1 and len(ctx.db.submissions) == 1
    # without a delivery id, the body's hash names it
    assert post(ctx, SIGNED).status_code == 202
    assert post(ctx, SIGNED).json() == {"status": "duplicate"}


def test_a_bad_signature_is_401_and_stores_nothing() -> None:
    ctx = context(HMAC)
    assert post(ctx, SIGNED, sign="x" * 32).status_code == 401
    assert post(ctx, SIGNED, sign=None).status_code == 401
    assert ctx.db.inbox == {} and ctx.db.submissions == {} and ctx.operaton.calls == []


def test_a_bearer_token_for_senders_that_cant_sign() -> None:
    ctx = context({"kind": "bearer", "secret": SECRET})
    ok = post(ctx, SIGNED, sign=None, Authorization=f"Bearer {SECRET}")
    assert ok.status_code == 202, ok.text
    assert post(ctx, SIGNED, sign=None, Authorization="Bearer nope").status_code == 401


def test_no_secret_no_client_or_no_event_is_404() -> None:
    assert post(context(None), SIGNED).status_code == 404
    with TestClient(create_app(Resolver(context(HMAC)))) as http:  # type: ignore[arg-type]
        assert http.post("/hooks/other/vendor_signed", json={}).status_code == 404
        assert http.post("/hooks/acme/nope", json={}).status_code == 404


def test_a_case_not_waiting_is_202_and_kept_unmatched() -> None:
    ctx = context(HMAC, takes=0)
    answer = post(ctx, SIGNED, **{"X-Zm-Delivery": "d1"})
    assert answer.status_code == 202 and answer.json() == {"status": "unmatched"}
    assert ctx.db.submissions == {} and ctx.db.values == []  # the values went again
    row = ctx.db.inbox["vendor_signed", "d1"]
    assert row["status"] == "unmatched" and row["reason"] == hooks.NOTHING_WAITS


def test_an_unknown_case_is_202_and_unmatched_without_the_engine() -> None:
    ctx = context(HMAC)
    body = {"data": {**SIGNED["data"], "case": "MX-9999"}}
    assert post(ctx, body).json() == {"status": "unmatched"}
    assert ctx.operaton.calls == [] and ctx.db.submissions == {}


def test_a_value_its_field_refuses_is_422_and_stores_nothing() -> None:
    ctx = context(HMAC)
    body = {"data": {**SIGNED["data"], "signed_on": "next week"}}
    answer = post(ctx, body)
    assert answer.status_code == 422
    assert [e["path"] for e in answer.json()["errors"]] == ["/vendor_signed_on"]
    assert ctx.db.inbox == {}


def test_a_delivery_too_large_is_refused() -> None:
    big = {"data": {**SIGNED["data"], "note": "x" * hooks.MAX_BYTES}}
    assert post(context(HMAC), big).status_code == 422


def test_paths_into_the_payload() -> None:
    payload = {"a": {"b": [{"c": 1}]}}
    assert hooks.path_value(payload, "a.b.0.c") == 1
    assert hooks.path_value(payload, "a.x") is hooks._MISSING
    assert hooks.path_value(payload, "a.b.5") is hooks._MISSING


# --- Mark received ------------------------------------------------------------------------------


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> Any:
    me = SimpleNamespace(levels={"legal": 1}, roles=frozenset())

    async def found(conn: Any, uid: Any) -> Any:
        return me

    async def visible(*_: Any) -> bool:
        return True

    monkeypatch.setattr(tasks, "person", found)
    monkeypatch.setattr(cases, "visible", visible)
    return me


def received(ctx: Any, values: dict[str, Any]) -> Any:
    body = hooks.ReceivedIn(values=values)
    return asyncio.run(hooks.mark_received(ctx, ASHA, "MX-0001", "vendor_signed", body))


def test_mark_received_saves_the_users_values_and_correlates(person: Any) -> None:
    ctx = context(None)
    out = received(ctx, {"vendor_signed_on": "2026-12-02"})
    assert out == hooks.ReceivedOut(code="MX-0001", event="vendor_signed")
    (sub,) = ctx.db.submissions.values()
    assert sub["by"] == ASHA and sub["tdk"] == "event:vendor_signed"
    assert ctx.operaton.calls[0][:2] == ("zm_vendor_signed", "MX-0001")


def test_mark_received_needs_the_waiting_stages_department(person: Any) -> None:
    person.levels = {"bd": 3}
    with pytest.raises(Forbidden):
        received(context(None), {})
    ctx = context(None)
    ctx.db.admin = True  # a client admin may
    assert received(ctx, {}).event == "vendor_signed"


def test_mark_received_is_409_when_nothing_waits_and_422_for_a_bad_value(person: Any) -> None:
    with pytest.raises(Conflict):
        received(context(None, takes=0), {})
    with pytest.raises(FormInvalid):
        received(context(None), {"vendor_signed_on": 5})
    with pytest.raises(FormInvalid):  # not a field of the event
        received(context(None), {"site_name": "x"})


def test_mark_received_404s_an_event_the_flow_doesnt_wait_for(person: Any) -> None:
    body = hooks.ReceivedIn(values={})
    with pytest.raises(NotFound):
        asyncio.run(hooks.mark_received(context(None), ASHA, "MX-0001", "nope", body))


def test_receivable_lists_the_events_with_their_fields() -> None:
    assert hooks.receivable(WORKFLOW, "f", {"bd": 1}, admin=False) == []
    (ev,) = hooks.receivable(WORKFLOW, "f", {"legal": 1}, admin=False)
    assert ev["key"] == "vendor_signed"
    assert [(f["key"], f["type"]) for f in ev["fields"]] == [
        ("vendor_signed_on", "date"),
        ("note", "text"),
    ]


# --- the owner console --------------------------------------------------------------------------


def test_the_owner_sets_a_secret_sealed_and_never_reads_it_back() -> None:
    ctx = context(None)
    owner = uuid.uuid4()
    listed = asyncio.run(hooks.list_events(owner, ctx))
    assert [(e.key, e.path, e.secret_kind) for e in listed] == [
        ("vendor_signed", "/hooks/acme/vendor_signed", None)
    ]
    body = hooks.SecretIn(kind="bearer", secret=SECRET)
    asyncio.run(hooks.put_secret(owner, "vendor_signed", body, ctx))
    assert SECRET.encode() not in ctx.db.box  # sealed
    assert secrets.unseal(ctx.db.box) == {"kind": "bearer", "secret": SECRET}
    (event,) = asyncio.run(hooks.list_events(owner, ctx))
    assert event.secret_kind == "bearer" and SECRET not in event.model_dump_json()
    with pytest.raises(NotFound):
        asyncio.run(hooks.put_secret(owner, "nope", body, ctx))


def test_a_waits_follow_up_task_belongs_to_its_stage() -> None:
    assert tasks.stage_of(WORKFLOW, "w__remind")["key"] == "legal"  # type: ignore[index]
    assert tasks.stage_of(WORKFLOW, "w") is None  # a wait itself is no task


def test_too_many_deliveries_from_one_address_are_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks, "RATE", (1, 60.0))
    ctx = context(HMAC)
    with TestClient(create_app(Resolver(ctx))) as http:  # type: ignore[arg-type]
        assert http.post("/hooks/acme/nope", json={}).status_code == 404
        assert http.post("/hooks/acme/nope", json={}).status_code == 429
