"""Needs attention (#245, #261) against a fake engine: what is listed, for whom, and Retry. The
engine's own half (a failed start, its incident, the retry) is in test_cases_integration.py."""

import asyncio
import dataclasses
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import (
    approval_requests,
    attention,
    connections,
    hooks,
    notifications,
    one_value,
    reassign,
    rework,
    tasks,
)
from zm_api.errors import Conflict, FormInvalid, NotFound
from zm_api.operaton import OperatonClient, OperatonError

WORKFLOW = {
    "flows": [
        {
            "key": "launch",
            "stages": [
                {"key": "bd", "name": "BD", "tasks": [{"id": "bd_task", "name": "Find a site"}]},
                {
                    "key": "legal",
                    "name": "Legal",
                    "tasks": [
                        {"lanes": [[{"id": "pick", "name": "Pick the approver", "rule": "r"}]]},
                        {"id": "signed", "name": "Vendor signs", "wait": {"event": "e"}},
                        {"id": "open_vendor", "name": "Open the vendor", "start_case": {}},
                        {
                            "id": "create_vendor",
                            "name": "Create vendor",
                            "integration": {
                                "connector": "http_post",
                                "outputs": {"code": "vendor_code", "city": "city"},
                            },
                        },
                        {
                            "id": "loi",
                            "name": "Write the LOI",
                            "integration": {"connector": "pdf_letter", "outputs": {"file": "loi"}},
                        },
                    ],
                },
            ],
        }
    ],
    "fields": {
        "vendor_code": {"type": "text", "label": "Vendor code"},
        "city": {"type": "select", "label": "City", "options": [{"id": "pnq", "label": "Pune"}]},
        "loi": {"type": "document", "label": "LOI"},
    },
}


def case(code: str, instance: str) -> tasks.Case:
    return tasks.Case(
        id=uuid.uuid4(),
        code=code,
        flow="launch",
        release_version=1,
        process_instance_id=instance,
        created_at=None,  # type: ignore[arg-type]
    )


def incident(id: str, instance: str, activity: str, at: str, **more: Any) -> dict[str, Any]:
    return {
        "id": id,
        "rootCauseIncidentId": id,
        "processInstanceId": instance,
        "activityId": activity,
        "incidentType": "failedJob",
        "configuration": f"job-{id}",
        "incidentMessage": "Cannot resolve identifier 'fix_me'",
        "incidentTimestamp": f"2026-12-13T{at}:00.000+0000",
        **more,
    }


INSTANCES = [
    {"id": "main-1", "businessKey": "MX-0001", "definitionKey": "zm_acme__launch"},
    {"id": "legal-2", "businessKey": "MX-0002", "definitionKey": "zm_acme__launch__legal"},
    {"id": "lost", "businessKey": "start-9", "definitionKey": "zm_acme__launch"},
]


class Engine:
    """Operaton over HTTP, through the real client."""

    def __init__(self, incidents: list[dict[str, Any]]) -> None:
        self.incidents = incidents
        self.puts: list[tuple[str, Any]] = []
        self.posts: list[tuple[str, Any]] = []
        self.step, self.trying = "create_vendor", False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/engine-rest/")
        if request.method == "PUT":
            self.puts.append((path, json.loads(request.content)))
            return httpx.Response(204)
        if path == "incident":
            first, most = (int(request.url.params[k]) for k in ("firstResult", "maxResults"))
            return httpx.Response(200, json=self.incidents[first : first + most])
        if path.startswith("incident/"):
            found = next((i for i in self.incidents if path.endswith(i["id"])), None)
            return httpx.Response(200 if found else 404, json=found or {"message": "none"})
        if path == "external-task/ext-1":
            task = {"id": "ext-1", "activityId": self.step, "businessKey": "MX-0002"}
            task["processInstanceId"] = "pi-2"
            return httpx.Response(200, json=task)
        if path.startswith("external-task/"):
            self.posts.append((path.rpartition("/")[2], json.loads(request.content or "null")))
            if self.trying:
                return httpx.Response(400, json={"type": "x", "message": "locked"})
            return httpx.Response(204)
        ids = json.loads(request.content)["processInstanceIds"]
        return httpx.Response(200, json=[i for i in INSTANCES if i["id"] in ids])


def ctx(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Any:
    known = {c.code: c for c in (case("MX-0001", "main-1"), case("MX-0002", "main-2"))}

    async def by_code(conn: Any, codes: Any) -> dict[str, tasks.Case]:
        return {c: known[c] for c in codes if c in known}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {v: WORKFLOW for v in versions}

    async def no_stuck_saves(ctx: Any) -> list[tasks.Unsaved]:
        return []

    async def not_a_save(ctx: Any, submission_id: str) -> bool:
        return False

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(tasks, "stuck_saves", no_stuck_saves)  # issue 446: tested below
    monkeypatch.setattr(tasks, "refused_submissions", no_stuck_saves)  # issue 756: tested below

    async def none_unheard(ctx: Any, *, engine_messages: bool) -> list[Any]:
        return []

    # issue 724: tested in test_waiting_cases_integration.py
    monkeypatch.setattr(attention, "unheard_items", none_unheard)
    monkeypatch.setattr(tasks, "retry_commit", not_a_save)

    async def none_waiting(ctx: Any, instance_id: str | None = None) -> list[Any]:
        return []

    monkeypatch.setattr(attention, "waiting_items", none_waiting)  # issue 546: tested below
    monkeypatch.setattr(attention, "waiting_step_items", none_waiting)  # issue 548: on the engine

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    operaton = OperatonClient("http://engine/engine-rest", auth=("u", "p"), client="acme")
    operaton.http = httpx.AsyncClient(
        base_url="http://engine/engine-rest/", transport=httpx.MockTransport(engine)
    )
    return SimpleNamespace(
        db=SimpleNamespace(connect=connect), operaton=operaton, client=SimpleNamespace(slug="acme")
    )


def listed(c: Any, *, owner: bool) -> list[attention.AttentionItem]:
    return asyncio.run(attention.items(c, engine_messages=owner))


def test_each_failure_is_listed_once_with_its_case_stage_and_step_longest_wait_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine(
        [
            incident("i1", "legal-2", "pick", "09:30"),
            incident("i2", "main-2", "call_legal", "09:30", rootCauseIncidentId="i1"),  # its copy
            incident("i3", "main-1", "call_legal", "08:00"),
        ]
    )
    found = listed(ctx(engine, monkeypatch), owner=True)
    assert [(i.id, i.case_code, i.flow, i.stage, i.step) for i in found] == [
        ("i3", "MX-0001", "launch", "Legal", None),  # the stage itself couldn't start
        ("i1", "MX-0002", "launch", "Legal", "Pick the approver"),
    ]
    assert found[0].message == "Cannot resolve identifier 'fix_me'"


def test_a_client_admin_reads_the_workers_reason_but_not_the_engines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    external = {"incidentType": "failedExternalTask", "incidentMessage": "No such flow"}
    engine = Engine(
        [
            incident("i1", "legal-2", "pick", "08:00"),
            incident("i2", "legal-2", "open_vendor", "09:00", **external),
        ]
    )
    found = listed(ctx(engine, monkeypatch), owner=False)
    assert [(i.step, i.message) for i in found] == [
        ("Pick the approver", None),
        ("Open the vendor", "No such flow"),
    ]


def test_a_process_with_no_case_shows_to_the_owner_only(monkeypatch: pytest.MonkeyPatch) -> None:
    c = ctx(Engine([incident("i1", "lost", "call_bd", "08:00")]), monkeypatch)
    ((code, flow, step),) = [(i.case_code, i.flow, i.step) for i in listed(c, owner=True)]
    assert (code, flow, step) == ("start-9", None, "call_bd")
    assert listed(c, owner=False) == []


@pytest.fixture
def no_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """No approval is missing (issue 844): `test_missing_approvals_integration.py`."""

    async def none(_ctx: Any) -> list[Any]:
        return []

    monkeypatch.setattr(approval_requests, "attention", none)


@pytest.mark.usefixtures("no_requests")
def test_the_client_admins_hear_of_each_cause_once_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 756: two cases stuck at one step are one notice; the engine's reason is in none."""
    engine = Engine(
        [
            incident("i1", "legal-2", "create_vendor", "09:00", incidentMessage="token=abc"),
            incident("i2", "legal-1", "create_vendor", "10:00"),
            incident("i3", "main-1", "call_legal", "11:00"),
            incident("i5", "legal-1", "loi", "12:00"),  # another step of the same name
            incident("i4", "lost", "call_bd", "08:00"),  # no case is recorded: the owner's only
        ]
    )
    c = ctx(engine, monkeypatch)
    c.db.begin = c.db.connect
    legal = {"businessKey": "MX-0001", "definitionKey": "zm_acme__launch__legal"}
    monkeypatch.setitem(globals(), "INSTANCES", [*INSTANCES, {"id": "legal-1", **legal}])
    monkeypatch.setattr(attention, "where", lambda *a: ("Legal", None if "call" in a[3] else "Go"))
    sent: dict[str, dict[str, Any]] = {}

    async def emit(_conn: Any, kind: str, case_id: Any, dedupe: str, **more: Any) -> bool:
        new = dedupe not in sent
        sent.setdefault(dedupe, {"kind": kind, **more["payload"]})
        return new

    monkeypatch.setattr(notifications, "emit", emit)
    assert asyncio.run(attention.announce(c)) == Counter({attention.STUCK: 3})
    assert asyncio.run(attention.announce(c)) == Counter()  # the same day: nothing new
    day = datetime.now(UTC).date().isoformat()
    where = "zm_acme__launch__legal/create_vendor"  # the engine's keys: two steps may share a name
    at = json.dumps(["case_stuck", "incident", "launch", where, day])
    assert sent[at]["cases"] == 2 and sent[at]["step"] == "Go"
    assert "token" not in str(sent)
    engine.incidents = []
    assert asyncio.run(attention.announce(c)) == Counter()


@pytest.mark.usefixtures("no_requests")
@pytest.mark.parametrize(
    ("instance", "activity", "stage", "step"),
    [("legal-2", "join_x", "Legal", "A step of Legal"), ("main-1", "join_x", None, "A step")],
)
def test_a_notice_never_shows_the_engines_own_id(
    monkeypatch: pytest.MonkeyPatch, instance: str, activity: str, stage: str | None, step: str
) -> None:
    c = ctx(Engine([incident("i1", instance, activity, "09:00")]), monkeypatch)
    c.db.begin = c.db.connect
    sent: list[dict[str, Any]] = []

    async def emit(*_: Any, payload: dict[str, Any]) -> bool:
        sent.append(payload)
        return True

    monkeypatch.setattr(notifications, "emit", emit)
    asyncio.run(attention.announce(c))
    assert sent == [{"kind": "incident", "stage": stage, "step": step, "cases": 1}]
    assert [i.step for i in listed(c, owner=True)] == [activity]  # the list still says where


def test_every_page_of_incidents_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    many = [incident(f"i{n}", "main-1", "call_legal", "08:00") for n in range(201)]
    assert len(listed(ctx(Engine(many), monkeypatch), owner=True)) == 201


@pytest.mark.parametrize(
    ("activity", "key", "names"),
    [
        ("signed__timeout", "zm_acme__launch__legal", ("Legal", "Vendor signs")),
        ("bd_task__appr_bd_L2", "zm_acme__launch__bd", ("BD", "Find a site")),
        ("bd_task_breach", "zm_acme__launch__bd", ("BD", "Find a site")),
        ("bd_task__appr_bd_L2_breach", "zm_acme__launch__bd", ("BD", "Find a site")),
        ("start", "zm_acme__launch__legal__cleanup", ("Legal", "Cleanup")),
        ("bd_task__unmet", "zm_acme__launch__bd", ("BD", "Find a site")),
        ("unmet_legal", "zm_acme__launch", ("Legal", None)),
        ("unmet_gone", "zm_acme__launch", (None, "unmet_gone")),
        ("join_x", "zm_acme__launch__legal", ("Legal", "join_x")),
        ("join_x", "", (None, "join_x")),
    ],
)
def test_an_elements_id_names_its_stage_and_step(
    activity: str, key: str, names: tuple[str | None, str | None]
) -> None:
    assert attention.where(WORKFLOW, "launch", key, activity) == names


def test_retry_gives_the_failed_work_one_more_try_now(monkeypatch: pytest.MonkeyPatch) -> None:
    external = {"incidentType": "failedExternalTask", "configuration": "ext-1"}
    engine = Engine(
        [
            incident("i1", "main-1", "call_legal", "08:00"),
            incident("i2", "legal-2", "open_vendor", "08:00", **external),
            incident("copy", "main-2", "call_legal", "08:00", configuration=None),
        ]
    )
    c = ctx(engine, monkeypatch)
    asyncio.run(attention.retry(c, "i1", "the owner"))
    asyncio.run(attention.retry(c, "i2", "the owner"))
    assert engine.puts == [
        # no due date: the last failure had moved it a minute on
        ("job/job-i1/retries", {"retries": 1, "dueDate": None}),
        ("external-task/ext-1/retries", {"retries": 1}),
    ]
    with pytest.raises(NotFound):  # retried already, or the case ended
        asyncio.run(attention.retry(c, "gone", "the owner"))
    with pytest.raises(Conflict):
        asyncio.run(attention.retry(c, "copy", "the owner"))
    assert len(engine.puts) == 2


def test_a_held_case_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its instance is suspended: the try would clear the incident and then not run."""
    held = [i | {"suspended": i["id"] == "main-1"} for i in INSTANCES]
    monkeypatch.setitem(globals(), "INSTANCES", held)
    engine = Engine([incident("i1", "main-1", "call_legal", "08:00")])
    with pytest.raises(Conflict, match="on hold"):
        asyncio.run(attention.retry(ctx(engine, monkeypatch), "i1", "the owner"))
    assert engine.puts == []


# --- details that weren't saved (issue 446) -------------------------------------------------------


def stuck(at: str) -> tasks.Unsaved:
    return tasks.Unsaved(
        id=uuid.uuid4(),
        case_code="MX-0003",
        flow="launch",
        release_version=1,
        task_def_key="bd_task__appr_bd_L2",
        since=datetime.fromisoformat(f"2026-12-13T{at}:00+00:00"),
        last_error="IntegrityError: duplicate key value",
    )


def test_a_stuck_save_is_listed_with_the_incidents_for_both_audiences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = ctx(Engine([incident("i1", "main-1", "call_legal", "09:00")]), monkeypatch)
    save = stuck("08:30")

    async def stuck_saves(ctx: Any) -> list[tasks.Unsaved]:
        return [save]

    monkeypatch.setattr(tasks, "stuck_saves", stuck_saves)
    owner = listed(c, owner=True)
    assert [(i.id, i.kind, i.case_code, i.stage, i.step) for i in owner] == [
        (str(save.id), "unsaved", "MX-0003", "BD", "Find a site"),  # the longest wait first
        ("i1", "incident", "MX-0001", "Legal", None),
    ]
    assert owner[0].message == "IntegrityError: duplicate key value"  # the owner reads why
    admin = listed(c, owner=False)
    assert admin[0].kind == "unsaved" and admin[0].message == attention.UNSAVED
    # nothing failed in the engine: the stuck save is still listed
    quiet = ctx(Engine([]), monkeypatch)
    monkeypatch.setattr(tasks, "stuck_saves", stuck_saves)
    assert [i.kind for i in listed(quiet, owner=False)] == ["unsaved"]


def test_a_refused_submission_is_listed_with_the_engines_words_for_the_owner_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 756."""
    c = ctx(Engine([]), monkeypatch)
    sent = dataclasses.replace(stuck("08:30"), last_error=f"{tasks.REFUSED}no way out of 'gw' 42")

    async def refused(ctx: Any) -> list[tasks.Unsaved]:
        return [sent]

    monkeypatch.setattr(tasks, "refused_submissions", refused)
    (admin,), (owner,) = listed(c, owner=False), listed(c, owner=True)
    assert (admin.id, admin.kind, admin.stage) == (str(sent.id), "refused", "BD")
    assert admin.message == attention.REFUSED and owner.message == "no way out of 'gw' 42"


def _engine_says(status: int, kind: str | None, message: str = "", code: int = 0) -> OperatonError:
    e = OperatonError("complete", status, kind)
    e.upstream_message, e.upstream_code = message, code
    return e


@pytest.mark.parametrize(
    ("e", "theirs"),
    [
        (_engine_says(500, "RestException", "No outgoing sequence flow"), False),
        (_engine_says(400, "RestException", "a value it can't read"), True),
        (_engine_says(500, "TaskAlreadyClaimedException"), True),
        (_engine_says(500, "RestException", "a lost lock", code=1), True),
        (_engine_says(500, "RestException", "task with id 't' is suspended."), True),
        (_engine_says(502, None), True),  # no clear answer: the reconciler finds out
        (NotFound("gone"), True),
    ],
)
def test_only_a_refusal_the_sender_can_not_mend_needs_attention(e: Any, theirs: bool) -> None:
    assert tasks.not_theirs(e) is not theirs
    assert tasks._refusal(e).startswith(tasks.REFUSED) is not theirs


def test_retry_saves_a_stuck_save_without_asking_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine([incident("i1", "main-1", "call_legal", "08:00")])
    c = ctx(engine, monkeypatch)
    saved: list[str] = []

    async def retry_commit(ctx: Any, submission_id: str) -> bool:
        saved.append(submission_id)
        return submission_id == "s1"

    monkeypatch.setattr(tasks, "retry_commit", retry_commit)
    asyncio.run(attention.retry(c, "s1", "the owner"))
    assert saved == ["s1"] and engine.puts == []
    asyncio.run(attention.retry(c, "i1", "the owner"))  # not a save: the incident's retry
    assert engine.puts == [("job/job-i1/retries", {"retries": 1, "dueDate": None})]


# --- "Do it by hand" (#245) ----------------------------------------------------------------------

ASHA = uuid.uuid4()
CONNECTOR = {"incidentType": "failedExternalTask", "configuration": "ext-1"}


def by_hand(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, held: bool = False, meanwhile: str = ""
) -> Any:
    """`do_by_hand` of the engine's one incident; what it saved is in `.saved`."""
    c = ctx(engine, monkeypatch)
    c.saved = []

    async def save_run(
        ctx: Any, case: Any, step: str, it: Any, task: str, by: Any, run: Any
    ) -> Any:
        assert [p for p, _ in engine.posts] == ["lock"]  # no try can run while it is saved
        c.saved.append((case.code, step, task, by, run))
        return {"vendor_code": run.values["vendor_code"]}

    async def is_held(conn: Any, case_id: Any) -> bool:
        return held or now == "held"

    async def is_paused(ctx: Any, case: Any, workflow: Any, step: str) -> None:
        if now == "paused":
            raise Conflict("The stage is paused")

    now = ""

    @asynccontextmanager
    async def moving(ctx: Any, case_id: Any) -> Any:
        nonlocal now
        now = meanwhile  # what became of the case while this waited in line
        assert engine.posts == []  # the engine's lock would run out in a long line (issue 747)
        yield None  # nobody else is changing the case

    monkeypatch.setattr(reassign, "moving", moving)

    async def current(ctx: Any, case_id: Any, version: int, names: Any) -> Any:
        return names  # nothing newer was saved

    monkeypatch.setattr(one_value, "current", current)

    async def shared_of(ctx: Any, version: int, values: Any) -> tuple[dict[str, Any], bool]:
        return {}, False  # test_one_value.py has the fields two steps fill

    monkeypatch.setattr(one_value, "shared_of", shared_of)
    monkeypatch.setattr(connections, "save_run", save_run)
    monkeypatch.setattr(hooks, "_held", is_held)
    monkeypatch.setattr(rework, "refuse_if_paused", is_paused)
    c.do = lambda **values: asyncio.run(attention.do_by_hand(c, "i1", ASHA, values))
    return c


def test_only_a_client_admin_is_asked_for_what_the_connector_would_have_filled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = ["create_vendor", "loi", "open_vendor"]
    c = ctx(
        Engine([incident(s, "legal-2", s, f"0{n}:00", **CONNECTOR) for n, s in enumerate(steps)]),
        monkeypatch,
    )
    asked, letter, start = listed(c, owner=False)
    assert asked.step == "Create vendor" and asked.by_hand is not None
    assert [f.model_dump() for f in asked.by_hand] == [
        {"key": "vendor_code", "label": "Vendor code", "type": "text", "options": []},
        {
            "key": "city",
            "label": "City",
            "type": "select",
            "options": [{"value": "pnq", "label": "Pune"}],
        },
    ]
    assert letter.by_hand is None and start.by_hand is None  # a file, and not a connector's
    assert all(i.by_hand is None for i in listed(c, owner=True))


def test_by_hand_saves_the_persons_values_then_moves_the_case_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine([incident("i1", "legal-2", "create_vendor", "08:00", **CONNECTOR)])
    c = by_hand(engine, monkeypatch)
    c.do(vendor_code="V-77", city="pnq")
    run = connections.Run({"vendor_code": "V-77", "city": "pnq"}, "by_hand", None)
    assert c.saved == [("MX-0002", "create_vendor", "ext-1", ASHA, run)]
    (_, lock), (done, body) = engine.posts
    assert done == "complete" and body["workerId"] == lock["workerId"]
    assert body["variables"]["vendor_code"]["value"] == "V-77"


@pytest.mark.parametrize(
    ("change", "values", "error"),
    [
        ({}, {"vendor_code": "V-77"}, FormInvalid),  # every field it fills
        ({}, {"vendor_code": "V-77", "city": "goa"}, FormInvalid),
        ({}, {"vendor_code": "V-77", "city": "pnq", "rent": 1}, FormInvalid),
        ({"step": "loi"}, {}, Conflict),
        ({"step": "open_vendor"}, {}, Conflict),
        ({"trying": True}, {"vendor_code": "V-77", "city": "pnq"}, Conflict),
        ({"held": True}, {"vendor_code": "V-77", "city": "pnq"}, Conflict),
    ],
)
def test_by_hand_refuses_and_saves_nothing(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], values: dict[str, Any], error: Any
) -> None:
    engine = Engine([incident("i1", "legal-2", "create_vendor", "08:00", **CONNECTOR)])
    engine.step, engine.trying = change.get("step", engine.step), change.get("trying", False)
    c = by_hand(engine, monkeypatch, held=change.get("held", False))
    with pytest.raises(error):
        c.do(**values)
    assert c.saved == [] and not any(p == "complete" for p, _ in engine.posts)


@pytest.mark.parametrize("meanwhile", ["held", "paused"])
def test_by_hand_saves_nothing_on_a_case_stopped_while_it_waited(
    monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """The engine refuses a held step once its answers are saved: a later try hears `SAVED`."""
    engine = Engine([incident("i1", "legal-2", "create_vendor", "08:00", **CONNECTOR)])
    c = by_hand(engine, monkeypatch, meanwhile=meanwhile)
    with pytest.raises(Conflict):
        c.do(vendor_code="V-77", city="pnq")
    assert c.saved == [] and engine.posts == []


def test_by_hand_says_so_when_an_earlier_try_left_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Theirs would be dropped; the lock goes back, so the Retry it points to runs at once."""
    engine = Engine([incident("i1", "legal-2", "create_vendor", "08:00", **CONNECTOR)])
    c = by_hand(engine, monkeypatch)

    async def taken(*_: Any) -> Any:
        raise Conflict(connections.SAVED)

    monkeypatch.setattr(connections, "save_run", taken)
    with pytest.raises(Conflict, match="saved already"):
        c.do(vendor_code="V-77", city="pnq")
    assert [p for p, _ in engine.posts] == ["lock", "unlock"]


# --- issue 546: a stage waiting for a trigger that failed ---------------------------------------


def waiting(
    monkeypatch: pytest.MonkeyPatch,
    *,
    marks: dict[str, str],
    version: int = 9,
    run_if: dict[str, Any] | None = None,
    node: str = "after_b",
) -> Any:
    """A case of stages a, b (after a's step `sign`) and c (after a), at both gates; `node`: where
    b is."""
    sign = {"id": "sign", "name": "Sign LOI"}
    stages = [
        {"key": "a", "name": "Legal", "tasks": [sign]},
        {"key": "b", "name": "Fit-out", "tasks": [], "after": [{"stage": "a", "step": "sign"}]}
        | {"if_not_met": "wait"}
        | ({"run_if": run_if} if run_if else {}),
        {"key": "c", "name": "Design", "tasks": [], "after": ["a"], "if_not_met": "skip"},
    ]
    workflow = {"schema_version": version, "flows": [{"key": "launch", "stages": stages}]}

    class Conn:
        async def execute(self, *_: Any) -> Any:
            return SimpleNamespace(scalars=lambda: [1])

    @asynccontextmanager
    async def connect() -> Any:
        yield Conn()

    class Engine:
        held = False

        def __init__(self) -> None:
            self.set: list[Any] = []

        async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
            if query["activityIdIn"] == ["unruled_b"]:
                return [INSTANCES[0]] if node == "unruled_b" else []
            at = ["after_b", "unruled_b"] if run_if else ["after_b"]  # c is skipped by itself
            assert query["activityIdIn"] == at
            return [INSTANCES[0]]

        async def history_variables(self, ids: list[str], names: list[str]) -> list[Any]:
            assert set(marks) <= set(names) and ids == ["main-1"]
            at = "2026-12-13T08:00:00.000+0000"
            return [{"processInstanceId": "main-1", "name": k, "value": v, "createTime": at}
                    for k, v in marks.items()]  # fmt: skip

        async def process_instances(self, ids: list[str]) -> list[Any]:
            return [{"id": i, "suspended": self.held} for i in ids]

        async def set_variable(self, instance: str, name: str, value: str) -> None:
            self.set.append((instance, {name: value}))

    async def by_code(conn: Any, codes: Any) -> dict[str, tasks.Case]:
        return {"MX-0001": case("MX-0001", "main-1")} if "MX-0001" in codes else {}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {v: workflow for v in versions}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    return SimpleNamespace(
        db=SimpleNamespace(connect=connect), operaton=Engine(), client=SimpleNamespace(slug="acme")
    )


def test_a_stage_whose_trigger_failed_is_listed_and_started_by_hand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = waiting(monkeypatch, marks={"m_a": "done"})  # over, without the step's mark
    [item] = asyncio.run(attention.waiting_items(c))
    assert (item.kind, item.id, item.stage, item.start) == ("waiting", "main-1", "Fit-out", "b")
    assert item.message == "It waits for Sign LOI in Legal, which can't happen any more"
    asyncio.run(attention.start_waiting(c, "main-1", "b", "an admin"))
    assert c.operaton.set == [("main-1", {"zm_go_b": "true"})]
    with pytest.raises(Conflict):  # it decides by itself
        asyncio.run(attention.start_waiting(c, "main-1", "c", "an admin"))
    c.operaton.held = True
    with pytest.raises(Conflict):
        asyncio.run(attention.start_waiting(c, "main-1", "b", "an admin"))
    assert len(c.operaton.set) == 1


MET = {"m_a": "in progress", "zm_ok_sign": "true"}


@pytest.mark.parametrize(
    ("marks", "node", "message"),
    [
        (MET, "unruled_b", "The condition it runs on isn't met"),
        (MET, "call_b", None),  # its rule held: its start is still a job, so no `m_b` yet
        ({"m_a": "done"}, "after_b", "It waits for Sign LOI in Legal, which can't happen any more"),
        ({"m_a": "in progress"}, "after_b", None),
        ({**MET, "m_b": "in progress"}, "call_b", None),  # it runs
    ],
)
def test_a_stage_whose_rule_does_not_hold_is_listed_once_and_started_by_hand(
    monkeypatch: pytest.MonkeyPatch, marks: dict[str, str], node: str, message: str | None
) -> None:
    rule = {"field": "score", "op": "gt", "value": 50}
    c = waiting(monkeypatch, marks=marks, run_if=rule, node=node)
    found = asyncio.run(attention.waiting_items(c))
    assert [i.message for i in found] == ([message] if message else [])
    if found:
        asyncio.run(attention.start_waiting(c, "main-1", "b", "an admin"))
        assert c.operaton.set == [("main-1", {"zm_go_b": "true"})]


@pytest.mark.parametrize(
    ("marks", "version"),
    [
        ({"m_a": "in progress"}, 9),  # it can still be met
        ({"m_a": "done", "zm_ok_sign": "true"}, 9),  # met
        ({"m_a": "done", "m_b": "done"}, 9),  # b is over: the instance is at another gate
        ({}, 8),  # a release from before issue 546 starts by itself
    ],
)
def test_a_stage_that_waits_as_it_should_is_not_listed(
    monkeypatch: pytest.MonkeyPatch, marks: dict[str, str], version: int
) -> None:
    c = waiting(monkeypatch, marks=marks, version=version)
    assert asyncio.run(attention.waiting_items(c)) == []


def test_too_few_of_several_triggers_left_are_named_together() -> None:
    """Issue 547."""
    stages = {"a": {"name": "Legal", "tasks": [{"id": "sign", "name": "Sign LOI"}]}}
    stages["c"] = {"name": "Design", "tasks": []}
    entry = {"any": [{"stage": "a", "step": "sign"}, "c"], "at_least": 2}
    assert attention._failed_words(entry, stages) == (
        "at least 2 of (Sign LOI in Legal, Design to succeed)"
    )
    unit = {"stages": [{"key": "b", "after": [entry]}, {"key": "d", "after": [entry]}]}
    unit["stages"][1]["if_not_met"] = "skip"
    assert list(attention._gates({"schema_version": 9}, unit)) == ["after_b"]  # d decides by itself
