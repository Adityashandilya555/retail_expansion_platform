"""#232's routes: each calls its service as the signed-in user and answers its shape."""

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import business_codes, delegation, reassign, returned, sending, step_drafts, tasks
from zm_api.context import Resolver
from zm_api.main import create_app
from zm_api.registry import Client

from .conftest import bearer, token
from .test_tasks_unit import FakeRegistry

BOB = uuid.uuid4()


@pytest.fixture
def api(rows: dict[str, Client]) -> Any:
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        yield http


def test_the_routes_need_a_client_token(api: Any) -> None:
    for method, path in (
        ("POST", "/app/tasks/t1/claim"),
        ("POST", "/app/tasks/t1/unclaim"),
        ("POST", "/app/tasks/t1/delegate"),
        ("GET", "/app/team/tasks"),
        ("GET", f"/app/people/{BOB}/away"),
        ("PUT", f"/app/people/{BOB}/away"),
        ("DELETE", f"/app/people/{BOB}/away"),
    ):
        assert api.request(method, path, json={}).status_code == 401, path
        owner = bearer(token("owner", client=None))
        assert api.request(method, path, headers=owner, json={}).status_code == 403, path


def test_claim_unclaim_and_delegate_answer_who_holds_the_step(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def claim(ctx: Any, uid: uuid.UUID, task_id: str) -> delegation.Held:
        return delegation.Held(task_id, str(uid), "Asha")

    async def unclaim(ctx: Any, uid: uuid.UUID, task_id: str) -> delegation.Held:
        return delegation.Held(task_id, None, None)

    async def delegate(
        ctx: Any, uid: uuid.UUID, task_id: str, to: uuid.UUID, reason: str | None, fields: Any
    ) -> delegation.Delegated:
        assert reason == "help" and list(fields) == ["note"]
        return delegation.Delegated(task_id, str(to), "Bob")

    monkeypatch.setattr(delegation, "claim", claim)
    monkeypatch.setattr(delegation, "unclaim", unclaim)
    monkeypatch.setattr(delegation, "delegate", delegate)
    user = bearer(token())
    claimed = api.post("/app/tasks/t1/claim", headers=user).json()
    assert claimed["assignee_name"] == "Asha" and claimed["task_id"] == "t1"
    assert api.post("/app/tasks/t1/unclaim", headers=user).json()["assignee"] is None
    body = {"to": str(BOB), "reason": "help", "fields": ["note"]}
    asked = api.post("/app/tasks/t1/delegate", json=body, headers=user).json()
    assert (asked["assignee"], asked["assignee_name"]) == (str(BOB), "Bob")


def test_reassign_takes_a_person_or_the_group_and_a_reason(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple] = []

    async def reassign_(ctx: Any, by: Any, task_id: str, to: Any, **kw: Any) -> reassign.Reassigned:
        seen.append((to, kw))
        left = [reassign.NotMoved("t3", "Pay", "SP-2", "gone")] if kw["others"] else []
        moved = [task_id, *kw["others"]]
        return reassign.Reassigned(
            task_id, str(to) if to else None, "Bob" if to else None, moved, left
        )

    async def candidates(ctx: Any, uid: Any, task_id: str) -> reassign.Candidates:
        pickable = tasks.Pickable("Finance", [tasks.Candidate(str(BOB), "Bob", "b@x")])
        return reassign.Candidates(pickable, None, False, False, True)

    monkeypatch.setattr(reassign, "reassign", reassign_)
    monkeypatch.setattr(reassign, "candidates", candidates)
    user = bearer(token())
    first = api.post(
        "/app/tasks/t1/assignee", json={"user_id": str(BOB), "reason": "x"}, headers=user
    )
    assert first.json()["assignee"] == str(BOB)
    body = {"user_id": str(BOB), "reason": "x", "task_ids": ["t2"], "later_steps": True}
    more = api.post("/app/tasks/t1/assignee", json=body, headers=user).json()
    assert more["moved"] == ["t1", "t2"]
    assert more["not_moved"] == [
        {"task_id": "t3", "name": "Pay", "case_code": "SP-2", "reason": "gone"}
    ]
    back = api.post("/app/tasks/t1/assignee", json={"to_group": True, "reason": "x"}, headers=user)
    assert back.json()["assignee"] is None
    alone = {"reason": "x", "others": [], "later_steps": False, "several": []}  # issue 499
    assert seen == [
        (BOB, {"to_group": False, **alone}),
        (
            BOB,
            {
                "to_group": False,
                "reason": "x",
                "others": ["t2"],
                "later_steps": True,
                "several": [],
            },
        ),
        (None, {"to_group": True, **alone}),
    ]
    for also in ({"user_id": str(BOB)}, {"to_group": True}):  # issue 712: one target only
        both = {"user_ids": [str(BOB)], "reason": "x", **also}
        refused = api.post("/app/tasks/t1/assignee", json=both, headers=user)
        assert refused.status_code == 422, refused.text
    assert len(seen) == 3
    found = api.get("/app/tasks/t1/assignee/candidates", headers=user).json()
    assert found["reason_required"] is False and found["has_group"] is True
    assert found["people"][0]["name"] == "Bob"


def test_a_delegates_submit_answers_resolved_and_the_team_lists_open_steps(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def as_delegate(*a: Any, **k: Any) -> delegation.Resolved:
        return delegation.Resolved("t1")

    monkeypatch.setattr(delegation, "submit_as_delegate", as_delegate)
    sent = api.post(
        "/app/tasks/t1/submit",
        json={"values": {}},
        headers={**bearer(token()), "Idempotency-Key": "k"},
    ).json()
    assert sent == {
        "submission_id": None,
        "status": "resolved",
        "case_id": None,
        "release_version": None,
        "message": None,
    }
    item = tasks.TaskItem(
        id="t1",
        name="Check",
        flow="spend",
        case_code="SP-0001",
        stage="pay",
        created=datetime(2026, 12, 1, tzinfo=UTC),
        assignee=str(BOB),
        form_key="zm:fin_check",
        assignee_name="Bob",
    )

    async def team(ctx: Any, uid: Any) -> list[delegation.TeamTask]:
        return [delegation.TeamTask(item, 48)]

    async def coded(_ctx: Any, _uid: Any, items: list[tasks.TaskItem]) -> list[tasks.TaskItem]:
        return [replace(i, business_code="CA-101") for i in items]  # issue 482

    monkeypatch.setattr(delegation, "team_tasks", team)
    monkeypatch.setattr(business_codes, "on_tasks", coded)
    listed = api.get("/app/team/tasks", headers=bearer(token())).json()
    assert [(t["id"], t["assignee_name"], t["age_hours"], t["stage"]) for t in listed] == [
        ("t1", "Bob", 48, "pay")
    ]
    assert listed[0]["business_code"] == "CA-101"


def test_the_away_window_routes(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    window = delegation.Away(BOB, date(2026, 12, 5), date(2026, 12, 9), uuid.uuid4(), "Cat")
    removed: list[uuid.UUID] = []

    async def get_away(ctx: Any, by: Any, person: uuid.UUID) -> delegation.Away | None:
        return window if person == BOB else None

    async def put_away(ctx: Any, by: Any, person: uuid.UUID, start: date, end: date, cover: Any):
        return window

    async def delete_away(ctx: Any, by: Any, person: uuid.UUID) -> None:
        removed.append(person)

    monkeypatch.setattr(delegation, "get_away", get_away)
    monkeypatch.setattr(delegation, "put_away", put_away)
    monkeypatch.setattr(delegation, "delete_away", delete_away)
    user = bearer(token())
    got = api.get(f"/app/people/{BOB}/away", headers=user).json()
    assert got["cover_name"] == "Cat" and got["starts_on"] == "2026-12-05"
    assert api.get(f"/app/people/{uuid.uuid4()}/away", headers=user).json() is None
    body = {"starts_on": "2026-12-05", "ends_on": "2026-12-09", "cover": str(window.cover)}
    assert api.put(f"/app/people/{BOB}/away", json=body, headers=user).json()["cover_name"] == "Cat"
    assert api.delete(f"/app/people/{BOB}/away", headers=user).status_code == 204
    assert removed == [BOB]


def test_the_task_detail_carries_the_delegation_and_prefills_the_owners_form(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delegate's answers prefill the fields the form has and the viewer may see."""
    when = datetime(2026, 12, 5, tzinfo=UTC)
    found = delegation.Delegation("Bob", {"note": "ok", "gone": 1, "secret": "s"}, when)

    async def for_task(ctx: Any, uid: Any, task_id: str) -> delegation.Delegation:
        return found

    saved: list[step_drafts.Shown | None] = [None]
    came = [returned.Returned()]

    async def earlier(*_: Any) -> returned.Returned:
        return came[0]

    async def for_view(*_: Any) -> step_drafts.Shown | None:
        return saved[0]

    monkeypatch.setattr(delegation, "for_task", for_task)
    monkeypatch.setattr(step_drafts, "for_view", for_view)
    monkeypatch.setattr(returned, "for_view", earlier)
    item = tasks.TaskItem(
        id="t1",
        name="Check",
        flow="spend",
        case_code="SP-0001",
        stage="pay",
        created=when,
        assignee=None,
        form_key="zm:fin_check",
    )
    case = tasks.Case(
        id=uuid.uuid4(),
        code="SP-0001",
        flow="spend",
        release_version=1,
        process_instance_id="p1",
        created_at=when,
    )
    props = {"note": {}, "secret": {}}
    view = tasks.TaskView(
        item=item,
        task={"id": "t1", "taskDefinitionKey": "fin_check"},
        case=case,
        release=SimpleNamespace(workflow={"fields": {}, "org": {"departments": []}, "flows": []}),  # type: ignore[arg-type]
        me=tasks.Person(uuid.uuid4(), {}),
        editable=True,
        read_only_reason=None,
        form_key="fin_check",
        form={"schema": {"properties": props}, "layout": []},
        hidden=frozenset({"secret"}),
    )

    async def open_task(ctx: Any, uid: Any, task_id: str) -> tasks.TaskView:
        return view

    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(tasks, "unsaved", _nothing_unsaved)  # issue 446
    monkeypatch.setattr(sending, "marked", _none_marked)  # issue 747
    detail = api.get("/app/tasks/t1", headers=bearer(token())).json()
    assert detail["prefill"] == {"note": "ok"}  # not a field of the form, not a hidden one
    assert detail["delegation"]["by_name"] == "Bob"
    assert detail["draft"] is None
    assert (detail["earlier"], detail["returned"]) == (None, None)

    # issue 478: what was saved since is over the answer, and a field cleared by hand stays empty
    saved[0] = step_drafts.Shown(3, True, {"note": "better"}, when, "Asha")
    detail = api.get("/app/tasks/t1", headers=bearer(token())).json()
    assert detail["prefill"] == {"note": "better"}
    assert (detail["draft"]["version"], detail["draft"]["saved_by_name"]) == (3, "Asha")
    saved[0] = step_drafts.Shown(4, True, {"note": None}, when, "Asha")
    assert api.get("/app/tasks/t1", headers=bearer(token())).json()["prefill"] == {}

    # issue 474: a step that came back opens with its earlier answers, under both
    came[0] = returned.Returned(
        {"note": "first", "extra": "kept"},
        returned.Earlier("Asha", when),
        returned.By("Sup", when, "Wrong amount"),
    )
    detail = api.get("/app/tasks/t1", headers=bearer(token())).json()
    assert detail["prefill"] == {"extra": "kept"}  # cleared since: it stays cleared
    assert (detail["earlier"]["by_name"], detail["earlier"]["form"]) == ("Asha", None)
    assert (detail["returned"]["by_name"], detail["returned"]["comment"]) == ("Sup", "Wrong amount")
    saved[0] = None
    detail = api.get("/app/tasks/t1", headers=bearer(token())).json()
    assert detail["prefill"] == {"note": "ok", "extra": "kept"}
    assert detail["draft"] is None  # what the form opens with isn't a draft


def test_the_colleagues_route_lists_people_by_name(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def colleagues(ctx: Any, uid: Any, task_id: str) -> list:
        return [tasks.Candidate(str(BOB), "Bob", "b@x")]

    monkeypatch.setattr(delegation, "colleagues", colleagues)
    found = api.get("/app/tasks/t1/colleagues", headers=bearer(token())).json()
    assert found == [{"id": str(BOB), "name": "Bob", "email": "b@x"}]


async def _none_marked(ctx: Any, uid: Any, items: Any) -> Any:
    return items


async def _nothing_unsaved(*_: Any) -> bool:
    return False
