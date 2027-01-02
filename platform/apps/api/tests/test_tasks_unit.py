"""Tasks API pieces without the stack (#26): forms as a user sees them, case codes, who may start
and open what, routing variables, and the routes' guards. The full flow runs in test_tasks.py
(`-m integration`)."""

import asyncio
import copy
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import make_dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from zm_api import (
    approval_requests,
    approvals,
    errors,
    handovers,
    missing_details,
    notifications,
    one_value,
    reassign,
    returned,
    scope,
    tasks,
    team,
    uniques,
)
from zm_api.context import Resolver
from zm_api.errors import FieldError, FormInvalid, NotFound
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.registry import Client
from zm_api.templates import load_templates
from zm_compiler import compile
from zm_schema import approvals as policy
from zm_schema import forms as form_rules
from zm_schema import migrate

from .conftest import bearer, lock_free, token

START = {
    "site_name": "Indiranagar",
    "city": "Bengaluru",
    "address": "12th Main",
    "store_model": "kiosk",
}


def matrix_retail() -> dict[str, Any]:
    return copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "matrix-retail"))


def with_hidden_section(doc: dict[str, Any]) -> dict[str, Any]:
    doc["fields"]["dd_partner_notes"] = {"type": "textarea", "label": "Partner notes"}
    doc["forms"]["legal_dd_checklist"]["sections"].append(
        {
            "key": "partner",
            "title": "Partner review",
            "hidden_below_level": {"department": "legal", "level": 2},
            "rows": [[{"field": "dd_partner_notes"}]],
        }
    )
    return doc


def form(doc: dict[str, Any], key: str) -> dict[str, Any]:
    spec = compile(migrate(doc), "pilot-local").forms[key]
    return {"schema": spec.schema, "layout": spec.layout}


def test_show_labels_come_from_the_releases_fields() -> None:
    """A task's read-only `show` panel names each value as the release does (#92)."""
    labels = tasks.field_labels(matrix_retail(), ["dd_notes", "dd_title_doc", "gone"])
    assert labels == {"dd_notes": "Notes", "dd_title_doc": "Title document clear", "gone": "gone"}


def test_show_types_come_from_the_releases_fields() -> None:
    """The `show` panel reads each value by its field's type (a currency with ₹, #338); a field
    the release doesn't have has none."""
    doc = {"fields": {"rent": {"type": "currency", "label": "Rent"}, "notes": {"type": "textarea"}}}
    types = tasks.field_types(doc, ["rent", "notes", "gone"])
    assert types == {"rent": "currency", "notes": "textarea"}


def test_show_units_come_from_the_releases_fields() -> None:
    """Issue 339: a measured value reads with its unit ("1,200 sq ft"); a field without one, or
    one the release doesn't have, has none."""
    doc = {
        "fields": {
            "carpet_area": {"type": "number", "label": "Carpet area", "unit": "sq_ft"},
            "lease": {"type": "computed", "label": "Lease", "unit": "years"},
            "staff": {"type": "number", "label": "Staff"},
        }
    }
    units = tasks.field_units(doc, ["carpet_area", "lease", "staff", "gone"])
    assert units == {"carpet_area": "sq_ft", "lease": "years"}


def test_a_section_hidden_below_l2_is_left_out_for_l1() -> None:
    full = form(with_hidden_section(matrix_retail()), "legal_dd_checklist")
    l1 = tasks.visible_form(full, {"legal": 1})
    assert "dd_partner_notes" not in l1["schema"]["properties"]
    assert [s["key"] for s in l1["layout"]] == [s["key"] for s in full["layout"]][:-1]
    assert l1["schema"]["x-zm-layout"] == l1["layout"]
    assert "dd_partner_notes" in full["schema"]["properties"]  # the release's copy is untouched
    # someone with no level in legal sees it as level 0
    assert tasks.visible_form(full, {}) == tasks.visible_form(full, {"bd": 2})

    l2 = tasks.visible_form(full, {"legal": 2})
    assert l2 == full
    # a value for the hidden field is not a field of L1's form
    with pytest.raises(FormInvalid) as e:
        tasks._validate(l1, {"dd_partner_notes": "x"})
    assert e.value.errors == [
        FieldError(path="/dd_partner_notes", message="Not a field of this form")
    ]
    tasks._validate(l2, {"dd_partner_notes": "x"})


def test_a_field_also_in_a_visible_section_stays_and_stays_required() -> None:
    doc = matrix_retail()
    doc["forms"]["start"]["sections"].append(
        {
            "key": "again",
            "title": "Again",
            "hidden_below_level": {"department": "bd", "level": 2},
            "rows": [[{"field": "site_name"}]],
        }
    )
    l1 = tasks.visible_form(form(doc, "start:store_launch"), {"bd": 1})
    assert "site_name" in l1["schema"]["properties"]
    assert "site_name" in l1["schema"]["required"]
    assert [s["key"] for s in l1["layout"]][-1] != "again"


def test_case_codes_and_initiator_groups() -> None:
    assert tasks.case_code("MX-{seq:4}", 1) == "MX-0001"
    assert tasks.case_code("AU-{seq:2}-x", 123) == "AU-123-x"
    assert tasks.initiator_groups({"legal__L2", "bd__L1"}) == ",bd__L1,legal__L2,"
    assert tasks.initiator_groups(set()) == ",,"  # matches no `contains(',g,')`


def test_starter_groups_follow_or_above_like_the_compiler() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    assert tasks.starter_groups(doc, flow) == {"bd__L1", "bd__L2"}
    flow["start"]["performers"] = [
        {"department": "legal", "level": 1},
        {"initiator": True},
    ]
    assert tasks.starter_groups(doc, flow) == {"legal__L1"}


def test_stage_of_finds_tasks_parallel_tasks_and_approval_steps() -> None:
    doc = matrix_retail()
    assert tasks.stage_of(doc, "legal_dd_checklist")["key"] == "legal"
    assert tasks.stage_of(doc, "nso_readiness")["key"] == "nso"
    parallel = next(
        t["lanes"][0][0]["id"]
        for s in doc["flows"][0]["stages"]
        for t in s["tasks"]
        if "lanes" in t
    )
    assert tasks.stage_of(doc, parallel)["key"] == "nso"
    assert tasks.stage_of(doc, "fin_supervisor__appr_management_L1")["key"] == "finance"
    assert tasks.stage_of(doc, "nowhere") is None
    # issue 557: a rule step's own submission, and the task that fills its field
    doc["flows"][0]["stages"][0]["tasks"].append({"id": "find", "name": "Find", "rule": "x"})
    for key in ("find", "find__fill"):
        assert tasks.stage_of(doc, key)["key"] == doc["flows"][0]["stages"][0]["key"]


def test_team_groups_cover_every_level_of_l2_departments() -> None:
    doc = matrix_retail()
    me = tasks.Person(uuid.uuid4(), {"legal": 2, "bd": 1})
    assert tasks.team_groups(doc, me) == {"legal__L1", "legal__L2"}
    assert tasks.team_groups(None, me) == {"legal__L1", "legal__L2"}  # nothing published yet
    assert tasks.team_groups(doc, tasks.Person(uuid.uuid4(), {"bd": 1})) == set()


def test_every_routing_variable_is_sent_and_only_scalars_within_the_text_column() -> None:
    values = {
        "ca_amount": 5,
        "kyc_done": True,
        "address": {"text": "x"},
        "items": [1],
        "short": "ok",
        "long": "x" * 4001,
        "unrouted": "secret",
    }
    names = ["ca_amount", "kyc_done", "address", "items", "short", "long", "blank"]
    # too big: null; not a scalar: only that it is filled (#492); left out: not sent, so an
    # earlier value stays
    assert tasks.routing_values(names, values) == {
        "ca_amount": 5,
        "kyc_done": True,
        "address": "filled",
        "items": "filled",
        "short": "ok",
        "long": None,
    }


def test_options_checklists_and_documents_reach_the_engine_as_strings_a_rule_can_test() -> None:
    """#214: a rule on a multi_select or checklist tests `,a,b,`; on a document, its key."""
    values = {
        "tags": ["a", "b"],
        "docs": {"gst": "yes", "pan": "no"},
        "lease": {"key": "c/lease.pdf", "sha256": "0" * 64, "name": "lease.pdf"},
    }
    assert tasks.routing_values(list(values), values) == {
        "tags": ",a,b,",
        "docs": ",gst,",
        "lease": "c/lease.pdf",
    }
    # a v1 release keeps what its legacy rules were written for: null (a release never changes)
    assert tasks.routing_values(list(values), values, encode=False) == dict.fromkeys(values)
    assert not tasks.encodes_lists({"schema_version": 1})
    assert tasks.encodes_lists({"schema_version": 2})
    assert not tasks.encodes_lists({})


def test_a_case_starts_with_every_routing_variable_of_its_flow() -> None:
    doc = matrix_retail()
    release = compile(migrate(doc), "pilot-local")
    names = tasks.flow_routing_names(release.routing_vars, doc["flows"][0])
    assert {"design_exec", "bd_review_draft_outcome", "lic_fssai"} <= names
    approvals = {k for k in release.routing_vars if "__appr_" in k}
    assert all(f"{k}_outcome" in names for k in approvals)
    assert "initiator" not in names  # set from the user at start, never null
    # a rule reads it from the start form, which a moved or imported case never filled
    start = {"start:store_launch": ["initiator", "initiator_groups", "city"], "start:other": ["x"]}
    assert tasks.flow_routing_names(start, doc["flows"][0]) == {"city"}
    assert tasks.assignee_fields(doc["flows"][0]) >= {"design_exec", "pe_exec", "project_exec"}


def test_a_form_that_shows_an_assignee_field_must_fill_it() -> None:
    doc = matrix_retail()
    doc["fields"]["design_exec"]["required"] = False  # optional in the form, yet it assigns
    for stage in doc["flows"][0]["stages"]:
        for t in stage["tasks"]:  # a draft needs a fallback for that (issue 488)
            if t.get("performer", {}).get("from_field") == "design_exec":
                t["performer"]["fallback"] = {"department": "design", "level": 2}
    spec = form(doc, "design_allocate")
    tasks._validate(spec, {})  # the schema alone lets it through
    with pytest.raises(FormInvalid) as e:
        tasks._validate(spec, {}, {"design_exec"})
    assert [(err.path, err.message) for err in e.value.errors] == [
        ("/design_exec", "Required: it assigns a later step")
    ]
    tasks._validate(spec, {"design_exec": str(uuid.uuid4())}, {"design_exec"})
    tasks._validate(form(doc, "start:store_launch"), START, {"design_exec"})  # not on this form


def test_a_field_may_stay_empty_when_every_step_it_assigns_does_without() -> None:
    """Issue 488: with a fallback on each step, or an approval asked for only when it is set."""
    flow = matrix_retail()["flows"][0]
    steps = [
        t
        for stage in flow["stages"]
        for t in stage["tasks"]
        if t.get("performer", {}).get("from_field") == "design_exec"
    ]
    assert len(steps) > 1
    steps[0]["performer"]["fallback"] = {"department": "design", "level": 2}
    assert "design_exec" in tasks.assignee_fields(flow)  # the other steps need it still
    for t in steps:
        t["performer"]["fallback"] = {"department": "design", "level": 2}
    assert "design_exec" not in tasks.assignee_fields(flow)
    link: dict[str, Any] = {"approver": {"from_field": "design_exec"}}
    steps[0]["approval"] = {"chain": [link]}
    assert "design_exec" in tasks.assignee_fields(flow)
    link["when"] = {"field": "design_exec", "op": "is_set"}
    assert "design_exec" not in tasks.assignee_fields(flow)


def test_who_can_be_picked_is_the_first_stage_of_the_steps_a_field_assigns() -> None:
    flow = matrix_retail()["flows"][0]
    assert tasks.pickable_department(flow, "design_exec") == "design"
    assert tasks.pickable_department(flow, "pe_exec") == "pe"
    # Project's, though fc_actuals (also project_exec's) sits in the later management stage
    assert tasks.pickable_department(flow, "project_exec") == "project"
    assert tasks.pickable_department(flow, "site_name") is None  # assigns nothing


ASHA, ASHA_B, DEV, LENA, MANI, PAT = (uuid.uuid4() for _ in range(6))
ACTIVE = [  # as the query gives them: active people by name, with their departments
    (ASHA, "Asha Rao", "asha@x.test", ["design"]),
    (ASHA_B, "Asha Rao", "asha.b@x.test", ["design"]),  # same name, another person
    (DEV, "Dev Menon", "dev@x.test", ["design", "pe"]),
    (LENA, "Lena Joseph", "lena@x.test", ["legal"]),
    (MANI, "Mani Iyer", "mani@x.test", ["management"]),
    (PAT, "Pat Shah", "pat@x.test", ["project"]),
]


def candidates(*ids: uuid.UUID) -> dict[str, tasks.Candidate]:
    found = {str(i): tasks.Candidate(str(i), n, e) for i, n, e, _ in ACTIVE}
    return {str(i): found[str(i)] for i in ids}


def test_the_people_a_field_lists_are_the_active_members_of_its_departments() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    found = tasks.pickable(flow, ["design_exec", "project_exec", "anyone"], ACTIVE)
    assert found == {
        "design_exec": candidates(ASHA, ASHA_B, DEV),  # two Asha Raos, told apart by email
        "project_exec": candidates(PAT),  # no management member
        "anyone": candidates(*(p[0] for p in ACTIVE)),  # assigns no task: anyone active
    }
    assert tasks.user_fields(form(doc, "design_allocate")) == ["design_exec"]
    assert tasks.user_fields(form(doc, "start:store_launch")) == []


def test_a_list_names_its_department_even_when_nobody_is_in_it() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    found = tasks.pickable(flow, ["design_exec", "pe_exec", "anyone"], ACTIVE[:2])
    listed = tasks._listed(doc, flow, "design_exec", found)
    assert listed == tasks.Pickable("Design", list(candidates(ASHA, ASHA_B).values()))
    pe = tasks._listed(doc, flow, "pe_exec", found)
    assert (pe.department, pe.people) == ("Project estimation", [])  # the UI says why: nobody
    assert tasks._listed(doc, flow, "anyone", found).department is None
    with pytest.raises(NotFound):
        tasks._listed(doc, flow, "site_name", found)  # not a user field of the form


def test_a_person_outside_the_list_is_422() -> None:
    spec = form(matrix_retail(), "design_allocate")
    people = {"design_exec": candidates(ASHA)}
    for outsider in (str(LENA), "not-an-id"):
        with pytest.raises(FormInvalid) as e:
            tasks._validate(spec, {"design_exec": outsider}, {"design_exec"}, people=people)
        assert [(err.path, err.message) for err in e.value.errors] == [
            ("/design_exec", "Pick someone from the list")
        ]
    tasks._validate(spec, {"design_exec": str(ASHA)}, {"design_exec"}, people=people)
    with pytest.raises(FormInvalid) as e:  # empty: one error, the schema's
        tasks._validate(spec, {}, {"design_exec"}, people=people)
    assert [err.message for err in e.value.errors] == ["Required"]


def test_a_person_reads_by_name_and_an_unknown_id_as_unknown_person() -> None:
    defs = matrix_retail()["fields"]
    gone = str(uuid.uuid4())
    shouted = str(DEV).upper()  # any spelling of an id finds its person
    values = {
        "design_exec": str(ASHA),
        "pe_exec": gone,
        "project_exec": "Ravi Kumar",  # free text a user field took before #171
        "site_name": str(DEV),  # not a user field: left as it is
        "monthly_rent": 5,
    }
    names = {str(ASHA): "Asha Rao", str(DEV): "Dev Menon"}
    assert tasks.person_ids(defs, values) == {ASHA, uuid.UUID(gone)}
    assert tasks.named(defs, values, names) == {
        "design_exec": {"id": str(ASHA), "name": "Asha Rao"},
        "pe_exec": {"id": gone, "name": "Unknown person"},
        "project_exec": "Ravi Kumar",  # the name it was
        "site_name": str(DEV),
        "monthly_rent": 5,
    }
    assert tasks.named(defs, {"pe_exec": shouted}, names) == {
        "pe_exec": {"id": shouted, "name": "Dev Menon"}
    }
    assert tasks.named(defs, {"design_exec": None}, {}) == {"design_exec": None}


def test_hidden_fields_are_the_ones_no_visible_section_places() -> None:
    doc = with_hidden_section(matrix_retail())
    assert tasks.hidden_fields(doc, {"legal": 1}) == {"dd_partner_notes"}
    assert tasks.hidden_fields(doc, {"legal": 2}) == set()


def test_widening_a_case_code_keeps_its_counter() -> None:
    assert tasks.counter_key("MX-{seq:3}") == tasks.counter_key("MX-{seq:4}") == "MX-{seq}"
    assert tasks.counter_key("AU-{seq:2}") != tasks.counter_key("MX-{seq:2}")


def submission(**changes: Any) -> tasks.Submission:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "case_id": uuid.uuid4(),
        "operaton_task_id": "t1",
        "form_key": "fin_supervisor",
        "release_version": 1,
        "values": {"ca_amount": 5},
        "outcome": "send_back",
        "comment": "x" * 5000,
        "status": "pending",
        "attempts": 0,
        "submitted_by": uuid.uuid4(),
        "idempotency_key": "k",
        "assignment": {"assignee": None, "offered": [["finance__L1", ""]]},
        "last_error": tasks.BEGUN,
    }
    return tasks.Submission(**{**base, **changes})


def test_engine_values_fold_outcome_and_comment_back() -> None:
    names = ["fin_supervisor_outcome", "fin_supervisor_comment"]
    assert submission().engine_values(names) == {
        "fin_supervisor_outcome": "send_back",
        "fin_supervisor_comment": None,  # 5000 characters stay in app.submissions
    }


def test_which_engine_errors_are_a_clear_refusal() -> None:
    assert tasks.refused(NotFound())
    assert tasks.refused(OperatonError("complete", 400, "BadUserRequestException"))
    assert tasks.refused(OperatonError("claim", 500, "TaskAlreadyClaimedException"))
    # Operaton's own error answer comes after it rolled back: a refusal
    assert tasks.refused(OperatonError("complete", 500, "ProcessEngineException"))
    # no clear answer: Operaton may have done it
    assert not tasks.refused(OperatonError("complete", None, None))  # timeout, unreachable
    assert not tasks.refused(OperatonError("complete", 502, None))  # a proxy's non-JSON 502


class FakeEngine:
    """The reconciler's Operaton calls, scripted per test."""

    def __init__(
        self,
        task: dict | None,
        history: list[dict],
        complete: Exception | None = None,
        *,
        offered: tuple[str, ...] = ("finance__L1",),
        lands: bool = False,
    ):
        """`lands`: the first try, answered late, completes the task as the retry is sent."""
        self.task, self.history, self.error = task, history, complete
        self.offered, self.lands = offered, lands
        self.took: list[str] = []  # the submission the completion names; none named: an old one
        self.calls: list[str] = []
        self.told: dict[str, dict] = {}  # what it was told before the completion, by whom it is on

    async def get_task(self, task_id: str) -> dict:
        self.calls.append("get_task")
        if self.task is None:
            raise NotFound()
        return {"processInstanceId": "pi-2", "taskDefinitionKey": "fin_supervisor", **self.task}

    async def history_task(self, task_id: str) -> list[dict]:
        self.calls.append("history_task")
        return self.history

    async def history_updates(self, activity_instance_id: str, variable: str) -> list[dict]:
        assert (activity_instance_id, variable) == ("audit:1", handovers.MARK)
        return [{"value": s} for s in self.took]

    async def identity_links(self, task_id: str) -> list[dict]:
        return [{"groupId": g, "userId": None} for g in self.offered]

    async def claim(self, task_id: str, user_id: str) -> None:
        self.calls.append("claim")

    async def set_variables(self, instance_id: str, values: dict) -> None:
        self.calls.append("set_variables")
        self.told[instance_id] = values

    async def set_task_local(self, task_id: str, values: dict) -> None:
        self.calls.append("set_task_local")
        self.told[task_id] = values

    async def complete(self, task_id: str, values: dict) -> None:
        self.calls.append("complete")
        if self.lands:
            self.history = DONE
        if self.error:
            raise self.error


class Within:
    """The connection of the case's lock, for what is stubbed: a case with one step."""

    chain: list[dict] | None = None
    bosses: dict[str, str | None] = {}

    sub: tasks.Submission | None = None

    async def execute(self, query: Any, params: dict[str, Any]) -> Any:
        if "where id = :v" in str(query):  # the submission itself, read within the lock
            row = self.sub.__dict__
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: row))
        if "app.users" in str(query):
            row = {"name": f"Person {params['id']}", "manager": self.bosses[params["id"]]}
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: row))
        step = {"id": "fin", **({"approval": {"chain": self.chain}} if self.chain else {})}
        flow = {"key": "f", "stages": [{"key": "s", "tasks": [step]}]}
        case = SimpleNamespace(flow_key="f", workflow={"flows": [flow], "org": {}})
        return SimpleNamespace(one=lambda: case)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    async def rollback(self) -> None: ...


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """What the reconciler wrote, instead of a database."""
    out: list[tuple[str, ...]] = []

    async def commit(ctx: Any, sid: uuid.UUID) -> None:
        out.append(("commit",))

    async def set_status(ctx: Any, sid: uuid.UUID, status: str, error: str | None = None) -> None:
        out.append(("status", status))

    async def bump(conn: Any, sid: uuid.UUID) -> None:
        out.append(("attempt",))

    @asynccontextmanager
    async def moving(ctx: Any, case_id: uuid.UUID) -> Any:
        yield Within()

    async def pending(conn: Any, sid: uuid.UUID) -> bool:
        return True

    async def cancel(
        conn: Any, task_ids: list[str], only: Any = None, why: str | None = tasks.HANDED_ON
    ) -> list[str]:
        out.append(("cancelled", *task_ids))
        if why is not None:
            out.append(("submission_failed", why))
        return ["fin_supervisor"]

    async def emit(conn: Any, kind: str, case_id: uuid.UUID, dedupe: str, **more: Any) -> bool:
        out.append((kind, more["task_id"], more["task_key"], more["payload"]))
        return True

    async def engine_values(ctx: Any, sub: tasks.Submission) -> dict[str, Any]:
        return sub.engine_values(["fin_supervisor_outcome"])

    async def nothing_shared(ctx: Any, sub: Any, values: Any) -> tuple[tuple[str, str], dict]:
        return ("MX-0054", "pi-1"), {}  # test_one_value.py has the fields two steps fill

    async def sent_back(ctx: Any, sub: tasks.Submission, *, reason: str) -> None:
        out.append(("sent back",))  # test_sending_integration.py has what its sender gets

    async def view_of(*_: Any) -> None: ...

    async def look_again(*_: Any) -> None:
        out.append(("looked again",))

    monkeypatch.setattr(tasks, "_view_of", view_of)
    monkeypatch.setattr(tasks, "refuse_if_overtaken", look_again)
    monkeypatch.setattr(tasks, "sent_back", sent_back)
    monkeypatch.setattr(one_value, "of_submission", nothing_shared)
    monkeypatch.setattr(reassign, "moving", moving)
    monkeypatch.setattr(handovers, "cancel", cancel)
    monkeypatch.setattr(notifications, "emit", emit)
    monkeypatch.setattr(tasks, "commit", commit)
    monkeypatch.setattr(tasks, "_still_pending", pending)
    monkeypatch.setattr(tasks, "_set_status", set_status)
    monkeypatch.setattr(tasks, "_bump_attempts", bump)
    monkeypatch.setattr(tasks, "_engine_values", engine_values)
    return out


def settle(
    engine: FakeEngine,
    sub: tasks.Submission,
    chain: list[dict] | None = None,
    bosses: dict[str, str | None] | None = None,
) -> str:
    """`chain`: the approval of the case's one step; `bosses`: each person's manager."""
    Within.chain, Within.bosses, Within.sub = chain, bosses or {}, sub
    ctx = SimpleNamespace(operaton=engine, client=SimpleNamespace(slug="pilot-local"), db=None)
    return asyncio.run(tasks._reconcile_one(ctx, sub))  # type: ignore[arg-type]


DONE = [
    {
        "endTime": "2026-10-22T10:00:00.000+0000",
        "deleteReason": "completed",
        "activityInstanceId": "audit:1",
    }
]


def test_reconcile_commits_a_completed_one_without_asking_operaton(ledger: list) -> None:
    engine = FakeEngine(None, [])
    assert settle(engine, submission(status="completed")) == "committed"
    assert engine.calls == [] and ledger == [("commit",)]


def test_reconcile_commits_a_pending_one_operaton_already_completed(ledger: list) -> None:
    engine = FakeEngine(None, DONE)
    assert settle(engine, submission()) == "committed"
    # `completed` first (issue 446): until the values are written, the case's other steps wait
    assert "complete" not in engine.calls and ledger == [("status", "completed"), ("commit",)]


@pytest.mark.parametrize(
    ("ending", "names", "restored"),
    [
        ("completed", "second", "second"),  # the one the engine names, not the newest or oldest
        ("completed", None, "first"),  # sent before completions named one
        ("completed", "another", None),  # whoever had the step next did it
        ("deleted", None, None),  # its stage was stopped
        (None, None, "waits"),  # still open: any may land yet
    ],
)
def test_the_cancelled_submission_the_engine_took_is_restored(
    ending: str | None, names: str | None, restored: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = {k: uuid.uuid4() for k in ("first", "second", "third", "another")}
    rows = [SimpleNamespace(id=ids[k], operaton_task_id="t") for k in ("first", "second", "third")]
    done: list[tuple[str, Any]] = []

    class Conn:
        async def execute(self, query: Any, params: dict[str, Any]) -> Any:
            sql = str(query)
            if sql.startswith("select"):
                return SimpleNamespace(all=lambda: rows)
            if "'completed'" in sql:
                done.append(("restored", params["id"]))
                return None
            done.append(("settled", params["t"]))
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [r.id for r in rows])
            )

        async def rollback(self) -> None: ...

        @asynccontextmanager
        async def begin(self) -> Any:
            yield self

    async def release(conn: Any, submission: uuid.UUID) -> None:
        done.append(("released", submission))

    monkeypatch.setattr(uniques, "release", release)
    ended = {"endTime": ending, "deleteReason": ending, "activityInstanceId": "audit:1"}
    engine = FakeEngine(None, [ended])
    engine.took = [str(ids[names])] if names else []
    asyncio.run(handovers.landed(SimpleNamespace(operaton=engine), Conn(), uuid.uuid4()))  # type: ignore[arg-type]
    if restored == "waits":
        assert done == []
    elif restored:
        assert done == [("restored", ids[restored])]
    else:
        assert done == [("settled", "t"), *(("released", r.id) for r in rows)]


def test_no_field_can_have_the_name_of_the_completions_mark() -> None:
    """Greptile on #614: a route would read the submission's id instead of the answer."""
    from zm_schema.semantics import FIELD_KEY

    assert not FIELD_KEY.fullmatch(handovers.MARK)


def test_reconcile_commits_only_the_submission_the_completion_names(ledger: list) -> None:
    """Greptile on #614: an earlier one, cancelled as the step was handed on, completed the task."""
    engine, sub = FakeEngine(None, DONE), submission()
    engine.took = [str(uuid.uuid4())]
    assert settle(engine, sub) == "failed" and ledger == [("sent back",)]
    engine.took = [str(sub.id)]
    assert settle(engine, sub) == "committed"


def test_reconcile_fails_one_whose_task_ended_otherwise(ledger: list) -> None:
    deleted = [{"endTime": "2026-10-22T10:00:00.000+0000", "deleteReason": "deleted"}]
    assert settle(FakeEngine(None, deleted), submission()) == "failed"
    assert settle(FakeEngine(None, []), submission()) == "failed"
    assert ledger == [("sent back",)] * 2


def test_reconcile_retries_an_open_task_once(ledger: list) -> None:
    engine = FakeEngine({"assignee": None}, [])
    assert settle(engine, submission()) == "committed"
    assert engine.calls == ["get_task", "claim", "complete"]
    assert ledger == [("attempt",), ("status", "completed"), ("commit",)]


def test_a_submission_nobody_sent_yet_has_its_second_try_left(ledger: list) -> None:
    """Issue 747: the API stopped before its turn, so the worker's is the first."""
    engine = FakeEngine({"assignee": None}, [], OperatonError("complete", None, None))
    assert settle(engine, submission(last_error=None)) == "retried"
    assert engine.calls == ["get_task", "claim", "complete"]
    assert ledger == [("looked again",)]


def test_reconcile_fails_an_open_task_after_one_retry(ledger: list) -> None:
    engine = FakeEngine({"assignee": None}, [])
    assert settle(engine, submission(attempts=1)) == "failed"
    assert "complete" not in engine.calls
    assert ledger == [("sent back",)]


def test_reconcile_never_completes_a_task_someone_else_holds(ledger: list) -> None:
    engine = FakeEngine({"assignee": "someone-else"}, [])
    assert settle(engine, submission()) == "cancelled"
    assert engine.calls == ["get_task"] and [e[0] for e in ledger] == [
        "cancelled",
        "submission_failed",
    ]
    # tried once or not, the answers are kept for whoever has it (issue 506)
    assert settle(engine, submission(attempts=1)) == "cancelled"
    mine = submission()
    engine = FakeEngine({"assignee": str(mine.submitted_by)}, [])
    assert settle(engine, mine) == "committed"
    assert engine.calls == ["get_task", "complete"]  # already ours: no claim


def test_reconcile_retry_refused_fails_but_no_answer_waits(ledger: list) -> None:
    refused = FakeEngine({"assignee": None}, [], OperatonError("complete", 400, "Bad"))
    assert settle(refused, submission()) == "failed"
    silent = FakeEngine({"assignee": None}, [], OperatonError("complete", None, None))
    assert settle(silent, submission()) == "retried"
    assert ledger == [("attempt",), ("sent back",), ("attempt",)]


def test_the_second_try_names_the_manager_of_the_person_in_these_answers(ledger: list) -> None:
    """Issue 739: the first may have ended before Operaton heard who that is."""
    engine = FakeEngine({"assignee": None}, [])
    chain = [{"approver": {"manager_of": "owner"}}]
    sub = submission(values={"owner": "dev"})
    assert settle(engine, sub, chain, {"dev": "ravi"}) == "committed"
    assert engine.told == {"pi-2": {"owner_manager_1": "ravi"}}
    assert engine.calls == ["get_task", "claim", "set_variables", "complete"]


def test_the_second_try_of_someone_without_a_manager_now_gives_the_step_back(
    ledger: list, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue 739: nothing is taken or completed, and the sender hears why."""
    engine, sub = FakeEngine({"assignee": None}, []), submission(values={"owner": "dev"})
    chain = [{"approver": {"manager_of": "owner"}}]
    assert settle(engine, sub, chain, {"dev": None}) == "failed"
    assert engine.calls == ["get_task"] and engine.told == {}
    why = "Person dev has no manager set; ask your client admin"
    assert ledger == [
        ("cancelled", "t1"),  # looked at until the step ends: the first try may land yet
        (
            "submission_failed",
            "t1",
            "fin_supervisor",
            {"user": str(sub.submitted_by), "reason": why},
        ),
    ]
    assert "Person dev" not in caplog.text


def test_a_second_try_cut_off_before_the_completion_isnt_used_up(ledger: list) -> None:
    """Greptile on #840: what comes before it can be told again."""
    engine, sub = FakeEngine({"assignee": None}, []), submission(values={"owner": "dev"})
    chain, real = [{"approver": {"manager_of": "owner"}}], engine.set_variables

    async def silent(*_: Any) -> None:
        raise OperatonError("set_variables", None, None)

    engine.set_variables = silent  # type: ignore[method-assign]
    assert settle(engine, sub, chain, {"dev": "ravi"}) == "retried"
    assert "complete" not in engine.calls and ledger == []
    engine.set_variables = real  # type: ignore[method-assign]
    assert settle(engine, sub, chain, {"dev": "ravi"}) == "committed"


def test_the_second_try_notes_who_decided_a_step_of_several(ledger: list) -> None:
    """Issue 739: as the first does, for the audit (#218)."""
    engine = FakeEngine({"assignee": None, "taskDefinitionKey": "fin__appr_legal_L2"}, [])
    chain = [{"approver": {"department": "legal", "level": 2}, "mode": "at_least", "k": 2}]
    sub = submission(outcome="approve")
    assert settle(engine, sub, chain) == "committed"
    assert engine.told == {"t1": {"zm_decided_by": str(sub.submitted_by), "zm_outcome": "approve"}}
    # one approver is enough: no note
    alone = FakeEngine({"assignee": None, "taskDefinitionKey": "fin__appr_legal_L2"}, [])
    assert settle(alone, sub, [{"approver": {"department": "legal", "level": 2}}]) == "committed"
    assert alone.told == {}


@pytest.mark.parametrize("was", ["offered to others", "theirs, now nobody's", "before 0070"])
def test_reconcile_never_takes_back_a_step_that_changed_hands(ledger: list, was: str) -> None:
    """Issue 506: nobody holds it, as after a hand-over by one of the engine's own timers, which
    waits for no lock: it is theirs to take only if it stands as it did when they submitted it."""
    engine = FakeEngine({"assignee": None}, [], offered=("role__cfo",) if "others" in was else ())
    sub = submission()
    if "nobody's" in was:
        sub = submission(assignment={"assignee": str(sub.submitted_by), "offered": []})
    elif "0070" in was:
        sub = submission(assignment=None)
    assert settle(engine, sub) == "cancelled"
    assert engine.calls == ["get_task"] and [e[0] for e in ledger] == [
        "cancelled",
        "submission_failed",
    ]


def test_reconcile_keeps_a_first_try_that_lands_during_the_retry(ledger: list) -> None:
    """Its answer was lost, not the completion: the engine refuses the second, and the values of
    the first are saved."""
    engine = FakeEngine({"assignee": None}, [], NotFound(), lands=True)
    assert settle(engine, submission()) == "committed"
    assert ledger == [("attempt",), ("status", "completed"), ("commit",)]


def test_reconcile_leaves_one_a_hand_over_cancelled_meanwhile(
    ledger: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(conn: Any, sid: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(tasks, "_still_pending", cancelled)
    engine = FakeEngine({"assignee": None}, [])
    assert settle(engine, submission()) == "skipped"
    assert engine.calls == [] and ledger == []


def test_reconcile_leaves_a_busy_case_to_the_next_pass(
    ledger: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(ctx: Any, case_id: uuid.UUID) -> Any:
        raise reassign.Busy

    engine = FakeEngine({"assignee": None}, [])
    with monkeypatch.context() as m:
        m.setattr(reassign, "moving", busy)
        assert settle(engine, submission()) == "skipped"
    assert engine.calls == [] and ledger == []  # no attempt spent, still pending
    assert settle(engine, submission()) == "committed"


# --- details that weren't saved (issue 446) -------------------------------------------------------


@pytest.fixture
def failing_commit(ledger: list, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """`commit` raises; each counted failure lands in the ledger with its pass number."""
    passes: list[int] = []

    async def commit(ctx: Any, sid: uuid.UUID) -> None:
        raise RuntimeError("duplicate key value violates unique constraint")

    async def count(ctx: Any, sid: uuid.UUID, error: str) -> tuple[str, int]:
        passes.append(len(passes) + 1)
        ledger.append(("commit_failed", error))
        return "MX-0054", passes[-1]

    monkeypatch.setattr(tasks, "commit", commit)
    monkeypatch.setattr(tasks, "_count_commit_failure", count)
    return ledger


def test_a_failing_commit_is_counted_and_logged_with_the_case_and_pass(
    failing_commit: list, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("ERROR", logger="zm_api.tasks"):
        for _ in range(3):
            assert settle(FakeEngine(None, []), submission(status="completed")) == "commit_failed"
    assert [r.getMessage() for r in caplog.records] == [
        f"couldn't save the details of case MX-0054, pass {n}" for n in (1, 2, 3)
    ]
    assert all(r.levelname == "ERROR" and r.exc_info for r in caplog.records)
    assert failing_commit[0] == ("commit_failed", "RuntimeError")


def test_a_commit_error_names_the_constraint_and_never_a_value() -> None:
    """The owner reads it on Needs attention: the client's values stay out, whichever driver
    message holds them."""

    def wrapped(cause: Exception) -> IntegrityError:
        orig = RuntimeError(f"<class 'x'>: {cause}")
        orig.__cause__ = cause
        return IntegrityError("insert …", {"v": 4460}, orig)

    class CheckViolationError(Exception):
        constraint_name = "case_values_check"

    class DataError(Exception):
        pass

    row = CheckViolationError("violates check\nDETAIL:  Failing row contains (monthly_rent, 4460).")
    assert tasks._commit_error(wrapped(row)) == "CheckViolationError (case_values_check)"
    argument = DataError("invalid input for query argument $3: '4460'")
    assert tasks._commit_error(wrapped(argument)) == "DataError"
    assert tasks._commit_error(KeyError("4460")) == "KeyError"


def test_a_pending_one_the_engine_took_waits_as_completed_when_its_commit_fails(
    failing_commit: list,
) -> None:
    """From history: the engine has the step, so the case's other steps wait for its values."""
    assert settle(FakeEngine(None, DONE), submission()) == "commit_failed"
    assert [e[0] for e in failing_commit] == ["status", "commit_failed"]
    assert failing_commit[0] == ("status", "completed")


class FakeDb:
    """`ctx.db` for `submit`: its insert returns the submission's row; `unsaved` reads `stuck`."""

    def __init__(self, row: dict[str, Any], stuck: bool = False) -> None:
        self.row, self.stuck = row, stuck
        self.status = "pending"  # what a hand-over left of the submission (issue 506)
        self.free = True  # the case's lock
        self.locked = False
        self.inserted = 0

    def _conn(self) -> Any:
        db = self

        class Conn:
            async def execute(self, stmt: Any, params: Any = None) -> Any:
                sql = str(stmt)
                if "advisory" in sql:
                    db.locked = db.free and "unlock" not in sql
                    return SimpleNamespace(scalar_one=lambda: db.free)
                if sql.startswith("select status"):
                    return SimpleNamespace(scalar_one_or_none=lambda: db.status)
                if sql.startswith(
                    "select s.id, s.operaton_task_id"
                ):  # none completed late (issue 506)
                    return SimpleNamespace(all=lambda: [])
                if "exists" in sql:
                    return SimpleNamespace(scalar_one=lambda: db.stuck)
                if sql.startswith("update app.submissions set last_error"):
                    return None  # the engine hears of it now (issue 747)
                if "where id = :v" in sql:  # as it is when its turn comes
                    why = None if db.status == "pending" else handovers.ENDED
                    now = {**db.row, "status": db.status, "last_error": why}
                    found = SimpleNamespace(one_or_none=lambda: now)
                    return SimpleNamespace(mappings=lambda: found)
                if "idempotency_key = :v" in sql:
                    rows = SimpleNamespace(one_or_none=lambda: None)
                    return SimpleNamespace(mappings=lambda: rows)
                db.inserted += 1
                rows = SimpleNamespace(one=lambda: db.row)
                return SimpleNamespace(mappings=lambda: rows)

            @asynccontextmanager
            async def begin(self) -> Any:
                yield self

            async def commit(self) -> None: ...

            async def rollback(self) -> None: ...

        @asynccontextmanager
        async def cm() -> Any:
            yield Conn()

        return cm()

    def connect(self) -> Any:
        return self._conn()

    def begin(self) -> Any:
        return self._conn()


class SubmitEngine:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.holder = str(uuid.UUID(int=1))

    async def get_task(self, task_id: str) -> dict:
        return {"assignee": self.holder}

    async def complete(self, task_id: str, values: dict) -> None:
        self.calls.append("complete")


def _submit_world(monkeypatch: pytest.MonkeyPatch, *, stuck: bool) -> tuple[Any, SubmitEngine]:
    uid = uuid.UUID(int=1)
    sub = submission(submitted_by=uid, case_id=uuid.UUID(int=2))
    view = SimpleNamespace(
        task={
            "id": "t1",
            "taskDefinitionKey": "fin_supervisor",
            "processInstanceId": "pi-2",
            "assignee": str(uid),
        },
        offered=frozenset(),
        item=SimpleNamespace(item_key=None),
        case=SimpleNamespace(
            id=sub.case_id,
            flow="launch",
            code="MX-0054",
            process_instance_id="pi-1",
            started_version=1,
            release_version=1,
        ),
        release=SimpleNamespace(workflow={"flows": []}, forms={}, version=1, routing_vars={}),
        form={"schema": {}},
        read_only_reason=None,
        editable=True,
        form_key="fin_supervisor",
        hidden=frozenset(),
        assignee_name=None,
    )

    async def open_task(ctx: Any, user_id: Any, task_id: str) -> Any:
        return view

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def checked(*_: Any) -> tuple:
        return {"ca_amount": 5}, None, None, []

    async def none_decided(*_: Any) -> Any:
        from collections import Counter

        return Counter()

    async def set_status(ctx: Any, sid: uuid.UUID, status: str, error: str | None = None) -> None:
        return None

    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(missing_details, "refuse_if_missing", nothing)
    monkeypatch.setattr(tasks, "check", checked)
    monkeypatch.setattr(tasks, "refuse_self_approval", nothing)
    monkeypatch.setattr(tasks, "_hold", nothing)
    monkeypatch.setattr(tasks, "_deciders", none_decided)
    monkeypatch.setattr(tasks, "_set_status", set_status)
    row = {k: getattr(sub, k) for k in sub.__dataclass_fields__}
    engine = SubmitEngine()
    ctx = SimpleNamespace(
        db=FakeDb(row, stuck), operaton=engine, client=SimpleNamespace(slug="pilot-local")
    )
    return ctx, engine


def test_a_commit_failing_after_the_engine_took_the_step_is_taken_not_an_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ctx, engine = _submit_world(monkeypatch, stuck=False)

    async def commit(ctx: Any, sid: uuid.UUID) -> None:
        raise RuntimeError("duplicate key")

    monkeypatch.setattr(tasks, "commit", commit)
    with caplog.at_level("ERROR", logger="zm_api.tasks"):
        sub = asyncio.run(
            tasks.submit(ctx, uuid.UUID(int=1), "t1", {}, idempotency_key="k-446")  # type: ignore[arg-type]
        )
    assert sub.status == "completed" and engine.calls == ["complete"]
    assert [r.getMessage() for r in caplog.records] == [
        "couldn't save the details of case MX-0054 after the engine took the step"
    ]


@pytest.mark.parametrize("handed", ["after it was recorded", "before"])
def test_a_submit_that_meets_a_hand_over_sends_nothing_and_leaves_a_draft(
    monkeypatch: pytest.MonkeyPatch, handed: str
) -> None:
    """Issue 506: the hand-over had the case's lock first. Recorded before it, the submission is
    cancelled by it; after it, the step has someone else by then."""
    ctx, engine = _submit_world(monkeypatch, stuck=False)
    if handed == "before":
        engine.holder = "someone-else"
    else:
        ctx.db.status = "failed"
    kept: list[tuple[list[str], Any]] = []

    async def cancel(conn: Any, task_ids: list[str], only: Any = None, why: Any = "") -> None:
        assert why is None  # they hear it as the answer
        kept.append((task_ids, only))

    monkeypatch.setattr(handovers, "cancel", cancel)
    with pytest.raises(errors.Conflict, match="saved as a draft"):
        asyncio.run(tasks.submit(ctx, uuid.UUID(int=1), "t1", {}, idempotency_key="k-506"))
    # not the new holder's; the hand-over did it already if it came after
    assert engine.calls == []
    assert kept == ([(["t1"], ctx.db.row["id"])] if handed == "before" else [])


def test_a_submit_on_a_busy_case_records_nothing_so_the_same_key_works_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """409 after the wait: nothing was looked at, recorded or sent."""
    ctx, engine = _submit_world(monkeypatch, stuck=False)

    async def commit(ctx: Any, sid: uuid.UUID) -> Any:
        return submission(status="committed", submitted_by=uuid.UUID(int=1))

    monkeypatch.setattr(tasks, "commit", commit)

    def send() -> Any:
        return asyncio.run(tasks.submit(ctx, uuid.UUID(int=1), "t1", {}, idempotency_key="k"))

    with monkeypatch.context() as m:
        m.setattr(reassign, "LOCK_WAIT", 0.0)
        ctx.db.free = False
        with pytest.raises(errors.Conflict, match="Try again"):
            send()
    assert engine.calls == [] and ctx.db.inserted == 0
    ctx.db.free = True
    assert send().status == "committed" and engine.calls == ["complete"] and ctx.db.inserted == 1


def test_a_submit_does_all_of_it_within_the_cases_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 477: from the checks that read the case to the values saved, on the lock's own
    connection, so a correction or another submission comes wholly before or after."""
    ctx, engine = _submit_world(monkeypatch, stuck=False)
    did: list[str] = []

    def within(name: str) -> None:
        real = getattr(tasks, name)

        async def noted(c: Any, *a: Any, **k: Any) -> Any:
            assert ctx.db.locked and c.db is not ctx.db, name
            did.append(name)
            return await real(c, *a, **k)

        monkeypatch.setattr(tasks, name, noted)

    async def saved(*_: Any) -> Any:
        return submission(status="committed", submitted_by=uuid.UUID(int=1))

    monkeypatch.setattr(tasks, "commit", saved)

    async def follow(conn: Any, case: Any, key: str, values: Any, *_: Any) -> Any:
        assert ctx.db.locked  # the computed fields a rule reads (issue 480)
        did.append("follow")
        return values

    monkeypatch.setattr(tasks, "follow", follow)
    for name in ("refuse_if_unsaved", "check", "_send", "commit"):
        within(name)
    asyncio.run(tasks.submit(ctx, uuid.UUID(int=1), "t1", {}, idempotency_key="k"))
    assert did == ["refuse_if_unsaved", "check", "follow", "_send", "commit"]
    assert not ctx.db.locked


@pytest.mark.parametrize("status", ["pending", "completed"])
def test_reconcile_saves_within_the_cases_lock(
    ledger: list, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    held: list[bool] = []

    @asynccontextmanager
    async def moving(ctx: Any, case_id: uuid.UUID) -> Any:
        held.append(True)
        yield Within()
        held.clear()

    async def commit(ctx: Any, sid: uuid.UUID) -> None:
        assert held
        ledger.append(("commit",))

    monkeypatch.setattr(reassign, "moving", moving)
    monkeypatch.setattr(tasks, "commit", commit)
    assert settle(FakeEngine(None, DONE), submission(status=status)) == "committed"
    assert ledger[-1] == ("commit",) and not held


def test_a_case_with_an_unsaved_step_refuses_every_other_submit_before_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, engine = _submit_world(monkeypatch, stuck=True)
    with pytest.raises(errors.Conflict, match="The previous step's details are still being saved"):
        asyncio.run(tasks.submit(ctx, uuid.UUID(int=1), "t1", {}, idempotency_key="k-446"))  # type: ignore[arg-type]
    assert engine.calls == []


def test_an_answer_a_rule_asked_for_goes_with_what_is_computed_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 492: `tax` is on the form an earlier step filled, not on the one that asks; left as
    it was, a later rule would read the old, empty tax."""
    ctx, _ = _submit_world(monkeypatch, stuck=False)
    view = asyncio.run(tasks.open_task(ctx, uuid.UUID(int=1), "t1"))
    key = view.form_key = view.task["taskDefinitionKey"] = "pay__ask0_ca_amount"
    amount = {"type": "number", "x-zm-type": "currency"}
    tax = {"type": "number", "x-zm-type": "computed", "x-zm-formula": "ca_amount * 2"}
    view.release.forms = {
        "start:launch": {"schema": {"properties": {"ca_amount": amount, "tax": tax}}},
        key: {"schema": {"properties": {"ca_amount": amount}}},
    }
    recorded: dict[str, Any] = {}

    async def latest(conn: Any, case_id: uuid.UUID, fields: list[str]) -> dict[str, Any]:
        assert {"ca_amount", "tax"} <= set(fields)
        return {"ca_amount": None, "tax": None}

    async def claim(conn: Any, case_id: uuid.UUID, values: dict[str, Any], **_: Any) -> None:
        recorded.update(values)

    async def commit(ctx: Any, sid: uuid.UUID) -> tasks.Submission:
        return submission(status="committed", submitted_by=uuid.UUID(int=1))

    monkeypatch.setattr(tasks, "latest_values", latest)
    monkeypatch.setattr(tasks.uniques, "claim", claim)
    monkeypatch.setattr(tasks, "commit", commit)
    asyncio.run(tasks.submit(ctx, uuid.UUID(int=1), "t1", {}, idempotency_key="k-492"))  # type: ignore[arg-type]
    assert recorded == {"ca_amount": 5, "tax": 10.0}


@pytest.mark.parametrize(("key", "required"), [("pay", []), ("pay__ask0_amount", ["amount"])])
def test_a_step_that_asks_needs_its_field_however_old_the_case(
    monkeypatch: pytest.MonkeyPatch, key: str, required: list[str]
) -> None:
    """Issue 492: a field required from release 2 is optional for a case started on release 1; a
    step that asks for it, left blank, would only open again."""
    me = tasks.Person(uuid.UUID(int=1), {"bd": 1})
    schema = {"properties": {"amount": {"type": "number"}}, "required": ["amount"]}
    release = SimpleNamespace(
        forms={key: {"schema": schema, "layout": []}},
        workflow={"fields": {"amount": {"required_from_version": 2}}, "forms": {}, "flows": []},
    )
    task = {
        "id": "t1",
        "taskDefinitionKey": key,
        "formKey": f"zm:{key}",
        "assignee": str(me.id),
        "processDefinitionId": "d",
    }
    case = SimpleNamespace(id=uuid.UUID(int=2), flow="launch", started_version=1)

    async def get_task(task_id: str) -> dict[str, Any]:
        return task

    def gives(value: Any) -> Any:
        async def call(*_: Any, **__: Any) -> Any:
            return value

        return call

    monkeypatch.setattr(tasks, "person", gives(me))
    monkeypatch.setattr(tasks.releases, "active_release", gives(None))
    monkeypatch.setattr(tasks.releases, "release_for_task", gives(release))
    item = SimpleNamespace(assignee_name=None)
    monkeypatch.setattr(tasks, "_items", gives([(item, case, None)]))
    monkeypatch.setattr(tasks, "_barred", gives(set()))
    monkeypatch.setattr(tasks, "_deciders", gives({}))
    ctx: Any = SimpleNamespace(operaton=SimpleNamespace(get_task=get_task), db=_Db())
    view = asyncio.run(tasks.open_task(ctx, me.id, "t1"))
    assert view.form["schema"]["required"] == required


def test_a_step_the_engine_gave_no_clear_answer_for_holds_up_the_others() -> None:
    """Its values may be missing from the next step just the same. Not its own task, which says
    the submission is being processed; nor one being submitted right now (no error yet)."""
    seen: list[tuple[str, dict]] = []

    class Conn:
        async def execute(self, stmt: Any, params: Any = None) -> Any:
            seen.append((" ".join(str(stmt).split()), params))
            return SimpleNamespace(scalar_one=lambda: True)

    @asynccontextmanager
    async def connect() -> Any:
        yield Conn()

    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))
    assert asyncio.run(tasks.unsaved(ctx, uuid.UUID(int=2), "t2")) is True
    [(sql, params)] = seen
    assert "status = 'pending' and (:alone or last_error <> :begun)" in sql
    assert "operaton_task_id <> :t" in sql
    assert params == {"c": uuid.UUID(int=2), "t": "t2", "alone": False, "begun": tasks.BEGUN}


def test_retry_commit_ignores_ids_that_arent_a_waiting_save() -> None:
    assert asyncio.run(tasks.retry_commit(SimpleNamespace(), "not-a-uuid")) is False  # type: ignore[arg-type]


def test_who_may_open_a_task() -> None:
    me = tasks.Person(uuid.uuid4(), {"legal": 1})
    lead = tasks.Person(uuid.uuid4(), {"legal": 2})
    other = tasks.Person(uuid.uuid4(), {"bd": 1})
    open_task = {"assignee": None}
    assert tasks.may_open(me, open_task, {"legal__L1"}, "legal") is True
    assert tasks.may_open(me, {"assignee": str(me.id)}, set(), None) is True
    # claimed by someone else: a candidate can read it, not submit it
    assert tasks.may_open(me, {"assignee": str(lead.id)}, {"legal__L1"}, "legal") is False
    assert tasks.may_open(lead, open_task, {"legal__L1"}, "legal") is False  # team, read-only
    assert tasks.may_open(lead, {"assignee": "someone"}, set(), "legal") is False
    with pytest.raises(NotFound):
        tasks.may_open(other, open_task, {"legal__L1"}, "legal")
    with pytest.raises(NotFound):
        tasks.may_open(me, {"assignee": "someone"}, set(), "bd")


def test_the_owner_of_a_delegated_step_may_read_it_and_submit_once_resolved() -> None:
    """S3-34: asked a colleague, the owner is not the assignee: read-only while it is pending,
    theirs again once Operaton's `resolve` gives them the assignee back. #553: a resolved owner
    is no claim to a step someone else holds now."""
    owner = tasks.Person(uuid.uuid4(), {"legal": 1})
    asked = {"assignee": "colleague", "owner": str(owner.id), "delegationState": "PENDING"}
    assert tasks.may_open(owner, asked, set(), "bd") is False
    back = {**asked, "assignee": str(owner.id), "delegationState": "RESOLVED"}
    assert tasks.may_open(owner, back, set(), "bd") is True
    taken = {**back, "assignee": "chitra"}  # released, then taken by someone else
    assert tasks.may_open(owner, taken, {"legal__L1"}, "legal") is False
    with pytest.raises(NotFound):
        tasks.may_open(owner, taken, set(), "bd")


def test_form_invalid_is_a_422_problem_with_field_errors() -> None:
    app = FastAPI()
    errors.install(app)

    @app.get("/boom")
    async def boom() -> None:
        raise FormInvalid([FieldError(path="/ca_amount", message="Required")])

    response = TestClient(app).get("/boom")
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["errors"] == [{"path": "/ca_amount", "message": "Required"}]


class FakeRegistry:
    def __init__(self, rows: dict[str, Client]) -> None:
        self.rows = rows

    async def __call__(self, slug: str) -> Client | None:
        return self.rows.get(slug)


def test_routes_need_a_client_token_and_submit_needs_an_idempotency_key(
    rows: dict[str, Client],
) -> None:
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        assert http.get("/app/tasks").status_code == 401
        owner = bearer(token("owner", client=None))
        assert http.get("/app/tasks", headers=owner).status_code == 403
        assert http.post("/app/cases", json={"flow": "x"}, headers=owner).status_code == 403
        user = bearer(token())
        response = http.post("/app/tasks/t1/submit", json={"values": {}}, headers=user)
        assert response.status_code == 400
        assert "Idempotency-Key" in response.json()["detail"]
        long_key = {**user, "Idempotency-Key": "k" * 201}
        assert http.post("/app/tasks/t1/submit", json={}, headers=long_key).status_code == 400


def test_people_to_pick_need_exactly_one_of_task_id_and_flow(rows: dict[str, Client]) -> None:
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        path = "/app/fields/design_exec/people"
        assert http.get(path, params={"task_id": "t1"}).status_code == 401
        assert http.get(path, headers=bearer(token("owner", client=None))).status_code == 403
        user = bearer(token())
        for params in ({}, {"task_id": "t1", "flow": "store_launch"}):
            response = http.get(path, params=params, headers=user)
            assert response.status_code == 400, params
            assert "exactly one of task_id, flow" in response.json()["detail"]


@respx.mock
def test_new_operaton_calls() -> None:
    asyncio.run(_new_operaton_calls())


async def _new_operaton_calls() -> None:
    base = "http://operaton.test/engine-rest"
    op = OperatonClient(base, auth=("zm-service", "pw"), client="pilot-local")
    links = respx.get(f"{base}/task/t%201/identity-links", params={"type": "candidate"}).mock(
        return_value=httpx.Response(200, json=[{"groupId": "legal__L1", "type": "candidate"}])
    )
    instances = respx.post(f"{base}/process-instance").mock(
        return_value=httpx.Response(200, json=[{"id": "a", "businessKey": "MX-0001"}])
    )
    unclaim = respx.post(f"{base}/task/t1/unclaim").mock(return_value=httpx.Response(204))
    delete = respx.delete(
        f"{base}/process-instance/a", params={"skipCustomListeners": "true"}
    ).mock(return_value=httpx.Response(204))
    definitions = respx.get(
        f"{base}/process-definition", params={"deploymentId": "d1", "key": "zm_x__f"}
    ).mock(return_value=httpx.Response(200, json=[{"id": "zm_x__f:2:abc"}]))
    started = respx.post(f"{base}/process-definition/zm_x__f%3A2%3Aabc/start").mock(
        return_value=httpx.Response(200, json={"id": "pi1"})
    )
    try:
        definition = await op.definition_in("d1", "zm_x__f")
        assert await op.start(definition["id"], business_key="MX-0001", values={"a": 1}) == {
            "id": "pi1"
        }
        assert json.loads(started.calls[0].request.content) == {
            "variables": {"a": {"value": 1, "type": "Long"}},
            "businessKey": "MX-0001",
        }
        respx.get(f"{base}/process-definition", params={"deploymentId": "d2"}).mock(
            return_value=httpx.Response(200, json=[])
        )
        with pytest.raises(NotFound):
            await op.definition_in("d2", "zm_x__f")
        assert await op.identity_links("t 1") == [{"groupId": "legal__L1", "type": "candidate"}]
        assert await op.process_instances(["a", "b"]) == [{"id": "a", "businessKey": "MX-0001"}]
        # in the body: hundreds of ids would overflow the request line
        assert json.loads(instances.calls[0].request.content) == {"processInstanceIds": ["a", "b"]}
        await op.unclaim("t1")
        assert await op.process_instances([]) == []  # no call for nothing
        await op.delete_process_instance("a")
    finally:
        await op.aclose()
    assert (
        links.called
        and instances.call_count == 1
        and delete.called
        and definitions.called
        and unclaim.called
    )


def test_person_groups_include_held_roles() -> None:
    """AC1: the groups feed `candidateGroups`, so only the holder's query includes `role__cfo`."""

    class Conn:
        def __init__(self, roles: list[str]) -> None:
            self.roles = roles

        async def execute(self, statement: Any, _params: Any) -> Any:
            if "app.role_holders" in str(statement):
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.roles))
            row = SimpleNamespace(status="active", department="bd", level=1, region=None)
            return SimpleNamespace(all=lambda: [row])

    who = uuid.uuid4()
    holder = asyncio.run(tasks.person(Conn(["cfo"]), who))  # type: ignore[arg-type]
    other = asyncio.run(tasks.person(Conn([]), who))  # type: ignore[arg-type]
    assert holder.groups == {"bd__L1", "role__cfo"}
    assert other.groups == {"bd__L1"}


def test_starter_groups_include_role_starters() -> None:
    doc = matrix_retail()
    flow = doc["flows"][0]
    flow["start"]["performers"] = [{"department": "legal", "level": 1}, {"role": "cfo"}]
    assert tasks.starter_groups(doc, flow) == {"legal__L1", "role__cfo"}


def _with_approval(
    chain: list[dict[str, Any]], *, skippable: bool = False, **extra: Any
) -> tuple[dict[str, Any], str]:
    """matrix-retail with an approval on its first task: (the workflow, that task's id). The task
    comes with its `skip_if` (initiator_at_least bd L2) only when `skippable`."""
    from zm_schema import flat_stages

    wf = matrix_retail()
    first = flat_stages(wf, wf["flows"][0])[0]["tasks"][0]
    first = first.get("parallel", [first])[0]
    first["approval"] = {"chain": chain, **extra}
    if not skippable:
        first.pop("skip_if", None)
    return wf, first["id"]


UP1 = [{"approver": {"relative": "initiator", "up": 1}}]


def test_initiator_up_is_the_group_one_level_above_the_initiator() -> None:
    wf, _ = _with_approval(UP1)
    assert tasks.initiator_up(wf, wf["flows"][0], ["bd__L1"]) == {"initiator_up_1": "bd__L2"}
    plain = matrix_retail()
    assert tasks.initiator_up(plain, plain["flows"][0], ["bd__L2"]) == {}  # no relative approver


def test_a_conditional_step_nobody_is_above_goes_to_the_top_level() -> None:
    wf, _ = _with_approval([{**UP1[0], "when": {"field": "city", "op": "eq", "value": "Pune"}}])
    assert tasks.initiator_up(wf, wf["flows"][0], ["bd__L2"]) == {"initiator_up_1": "bd__L2"}


def test_a_top_level_starter_on_a_task_that_may_be_skipped_starts_fine() -> None:
    """The task's own `skip_if` (the matrix-retail pattern) means the step may never run: no
    refusal at start, the step falls back to the department's top level."""
    wf, tid = _with_approval(UP1, skippable=True)
    assert wf["flows"][0]["stages"][0]["tasks"][0]["skip_if"]
    assert tasks.initiator_up(wf, wf["flows"][0], ["bd__L2"]) == {"initiator_up_1": "bd__L2"}
    wf, _ = _with_approval(UP1, skippable=True)
    first = wf["flows"][0]["stages"][0]["tasks"][0]
    assert policy.relative_ups(wf, wf["flows"][0], sure=True) == []
    first.pop("skip_if")
    assert policy.relative_ups(wf, wf["flows"][0], sure=True) == [1]


def test_a_route_or_an_outcome_jump_in_the_stage_makes_a_step_unsure() -> None:
    wf, _ = _with_approval(UP1)
    stage = wf["flows"][0]["stages"][0]
    assert policy.relative_ups(wf, wf["flows"][0], sure=True) == [1]
    stage["tasks"][-1].setdefault("outcomes", []).append(
        {"id": "skip", "label": "Skip", "to": "@end"}
    )
    assert policy.relative_ups(wf, wf["flows"][0], sure=True) == []


@pytest.mark.parametrize(
    ("groups", "why"),
    [
        (["bd__L2"], "no level above Business development Supervisor"),
        (["legal__L1"], "you have no level in Business development"),
    ],
)
def test_initiator_up_refuses_a_case_nobody_could_approve(groups: list[str], why: str) -> None:
    wf, _ = _with_approval(UP1)
    with pytest.raises(errors.UnprocessableContent, match=f"approver above you: {why}"):
        tasks.initiator_up(wf, wf["flows"][0], groups)


@pytest.mark.parametrize(
    ("version", "allow_self", "history", "refused"),
    [
        (3, False, [("task", "me")], True),  # separation of duties (#217)
        (3, False, [("task", "other")], False),
        (3, False, [("task", "me"), ("task", "other")], True),  # an earlier round counts too
        (3, False, [("task", "other"), ("L1", "me")], True),  # so does an earlier step
        (3, False, [("task", "other"), ("L1", "me"), ("task", "other")], False),  # a new round
        (3, True, [("task", "me")], False),  # the approval allows it
        (2, False, [("task", "me")], False),  # releases before v3 always allowed it
    ],
)
def test_the_submitter_of_a_task_cannot_approve_it(
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    allow_self: bool,
    history: list[tuple[str, str]],
    refused: bool,
) -> None:
    me, other = uuid.uuid4(), uuid.uuid4()
    chain = [{"approver": {"department": "bd", "level": n}} for n in (1, 2)]
    wf, tid = _with_approval(chain, allow_self=allow_self)
    wf["schema_version"] = version
    keys = {"task": tid, "L1": f"{tid}__appr_bd_L1"}
    who = {"me": me, "other": other}

    async def decisions(_ctx: Any, _case: Any) -> list[dict[str, Any]]:
        return [{"task_def_key": keys[k], "submitted_by": who[w]} for k, w in history]

    monkeypatch.setattr(tasks, "decisions", decisions)
    view = SimpleNamespace(
        release=SimpleNamespace(workflow=wf),
        task={"taskDefinitionKey": f"{tid}__appr_bd_L2"},
        case=SimpleNamespace(id=uuid.uuid4(), flow=wf["flows"][0]["key"]),
        own_work=False,
    )
    run = tasks.refuse_self_approval(None, view, me)  # type: ignore[arg-type]
    if refused:
        with pytest.raises(errors.Forbidden, match="someone else must approve"):
            asyncio.run(run)
    else:
        asyncio.run(run)


# --- issue 221: form and document rules --------------------------------------------------------

FIXTURES = Path(__file__).parents[3] / "packages" / "schema" / "tests" / "fixtures"
RULES_FORM = {"schema": json.loads((FIXTURES / "vendor_rules.schema.json").read_text())}


def _doc(n: str) -> dict[str, str]:
    return {"key": f"c/{n}.jpg", "sha256": "0" * 64, "name": f"{n}.jpg"}


def _refused(values: dict[str, Any], **kw: Any) -> dict[str, str]:
    with pytest.raises(FormInvalid) as e:
        tasks._validate(RULES_FORM, {"site_name": "Acme Traders", **values}, **kw)
    return {f.path: f.message for f in e.value.errors}


@pytest.mark.parametrize(
    ("values", "path", "message"),
    [
        ({"msme_registered": True, "udyam_no": "U-1"}, "/msme_certificate", "Required"),
        ({"gstin": "27AAAPL1234C1Z"}, "/gstin", "Enter a 15-character GSTIN"),
        ({"turnover": -5}, "/turnover", "At least 0"),
        ({"turnover": 2_000_000_000}, "/turnover", "At most 1000000000"),
        ({"site_name": "Ab"}, "/site_name", "At least 3 characters"),
        ({"site_name": "x" * 51}, "/site_name", "At most 50 characters"),
        (
            {"signed_on": "2026-12-01", "starts_on": "2026-11-01"},
            "/starts_on",
            "On or after 2026-12-01",
        ),
        ({"site_photos": [_doc("a")]}, "/site_photos", "Add at least 2 files"),
        ({"site_photos": [_doc(x) for x in "abcd"]}, "/site_photos", "At most 3 files"),
    ],
)
def test_each_rule_is_a_422_at_its_field(values: dict[str, Any], path: str, message: str) -> None:
    documents = {"site_photos": [_doc(x) for x in "abcd"]}
    assert _refused(values, documents=documents) == {path: message}


def test_a_hidden_field_is_never_required_and_its_value_is_cleared() -> None:
    values = {"site_name": "Acme Traders", "msme_registered": False, "udyam_no": "U-1"}
    tasks._validate(RULES_FORM, tasks._shown(RULES_FORM, values))  # udyam_no is required, hidden
    assert tasks._shown(RULES_FORM, values) == {
        "site_name": "Acme Traders",
        "msme_registered": False,
    }
    shown = {**values, "msme_registered": True}
    assert tasks._shown(RULES_FORM, shown) == shown


def test_every_file_of_a_slot_is_one_uploaded_to_it() -> None:
    photos = [_doc("a"), _doc("b")]
    tasks._validate(
        RULES_FORM,
        {"site_name": "Acme Traders", "site_photos": photos},
        documents={"site_photos": photos},
    )
    said = _refused({"site_photos": [_doc("a"), _doc("z")]}, documents={"site_photos": photos})
    assert said == {"/site_photos": "Not a file uploaded to this field"}
    assert tasks._document_keys(RULES_FORM, {"site_photos": photos}) == ["c/a.jpg", "c/b.jpg"]


def test_pick_from_narrows_a_user_field_to_a_level_or_above() -> None:
    flow = matrix_retail()["flows"][0]
    people = [
        (ASHA, "Asha Rao", "asha@x.test", ["design:1"]),
        (DEV, "Dev Menon", "dev@x.test", ["design:2", "pe:1"]),
        (MANI, "Mani Iyer", "mani@x.test", ["design:3"]),
    ]
    rule = {"department": "design", "level": 2, "or_above": True}
    found = tasks.pickable(flow, ["anyone"], people, {"anyone": rule})
    assert found == {"anyone": candidates(DEV, MANI)}
    exact = tasks.pickable(flow, ["anyone"], people, {"anyone": {**rule, "or_above": False}})
    assert exact == {"anyone": candidates(DEV)}
    form = {"schema": {"properties": {"anyone": {"x-zm-type": "user", "x-zm-pick-from": rule}}}}
    assert tasks._listed(matrix_retail(), flow, "anyone", found, form).department == "Design"


def test_pick_from_takes_anyone_who_fits_one_of_its_entries() -> None:
    """Issue 508: a level, a role and the case's region, side by side."""
    flow = matrix_retail()["flows"][0]
    people = [
        (ASHA, "Asha Rao", "asha@x.test", ["design:1:west"], []),
        (DEV, "Dev Menon", "dev@x.test", ["design:2", "pe:1"], ["cfo"]),
        (MANI, "Mani Iyer", "mani@x.test", ["pe:1:east"], []),
    ]
    level = {"department": "design", "level": 1, "or_above": False}

    def listed(*entries: Any, **values: Any) -> list[str]:
        found = tasks.pickable(flow, ["anyone"], people, {"anyone": list(entries)}, values)
        return [c.name.split()[0] for c in found["anyone"].values()]

    assert listed(level) == ["Asha"]
    assert listed(level, {"role": "cfo"}) == ["Asha", "Dev"]
    assert listed({"region_from": "zone"}, zone="east") == ["Mani"]
    assert listed({"region_from": "zone"}) == []  # no region yet: nobody, never everybody
    assert listed({"region_from": "zone"}, {"role": "cfo"}) == ["Dev"]


def test_the_list_says_whose_people_it_holds_and_what_it_waits_for() -> None:
    workflow = matrix_retail()
    workflow["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    workflow["fields"]["zone"] = {"type": "select", "label": "Zone"}
    rule = [{"department": "design", "region_from": "zone"}, {"role": "cfo"}]
    form = {"schema": {"properties": {"anyone": {"x-zm-type": "user", "x-zm-pick-from": rule}}}}
    flow = workflow["flows"][0]

    def said(**regions: Any) -> Any:
        return tasks._listed(workflow, flow, "anyone", {"anyone": {}}, form, regions)

    assert (said().department, said().waits_for) == ("Design or CFO", "Zone")
    assert said(zone="west").waits_for is None


def _rules_view() -> Any:
    """An open task whose form is the vendor rules fixture, in a release with no flow."""
    return SimpleNamespace(
        form_key="vendor",
        form=RULES_FORM,
        release=SimpleNamespace(forms={"vendor": RULES_FORM}, workflow={"flows": []}),
        case=SimpleNamespace(flow="store_launch", id=uuid.uuid4()),
        task={"id": "t1", "taskDefinitionKey": "vendor"},
        item=SimpleNamespace(item_key=None),
        hidden=set(),
    )


def test_an_approver_who_does_not_approve_fills_in_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 505: what they typed isn't saved, and what the case holds isn't cleared; with Approve
    the form is asked for as any other."""

    async def none(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(tasks, "_documents", none)
    key = "bd_task__appr_bd_L2"
    schema = json.loads((FIXTURES / "approver_form.schema.json").read_text())
    form = {"schema": schema, "layout": schema["x-zm-layout"]}
    view = _rules_view()
    view.form_key, view.form, view.task["taskDefinitionKey"] = key, form, key
    # the date assigns a later step (Greptile on #662): needed with Approve, never with another
    flow = {"key": "store_launch", "stages": [], "start": {"performers": []}}
    view.release = SimpleNamespace(forms={key: form}, workflow={"flows": [flow], "org": {}})
    monkeypatch.setattr(tasks, "assignee_fields", lambda _: ["cost"])
    monkeypatch.setattr(tasks, "people_for", none)
    view = make_dataclass("View", vars(view))(**vars(view))

    def submit(outcome: str, comment: str | None, **values: Any) -> Any:
        run = tasks.check(None, view, uuid.uuid4(), values, outcome, comment, None)  # type: ignore[arg-type]
        return asyncio.run(run)[:3]

    assert submit("send_back", "Wrong rent", board_date="x") == ({}, "send_back", "Wrong rent")
    given = {"board_date": "2026-12-20", "cost": 5}
    assert submit("approve", None, **given) == (given, "approve", None)
    # nor is a saved answer cleared as one left blank: the form held no field of its own then
    left, gone = tasks.as_decided(view, "reject")
    assert gone == {"board_date", "cost"}
    assert set(left.form["schema"]["properties"]) == {f"{key}_outcome", f"{key}_comment"}
    assert tasks.as_decided(view, "approve") == (view, set())
    with pytest.raises(FormInvalid) as e:
        submit("approve", None, cost=5)
    assert [(f.path, f.message) for f in e.value.errors] == [("/board_date", "Required")]


def test_a_submit_clears_a_hidden_field_and_refuses_a_rule_at_its_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The submit path itself (`check`), as the acceptance criteria of issue 221 read it."""

    async def documents(*_: Any) -> dict[str, list[dict[str, str]]]:
        return {}

    monkeypatch.setattr(tasks, "_documents", documents)
    view, me = _rules_view(), uuid.uuid4()

    def submit(values: dict[str, Any]) -> dict[str, Any]:
        run = tasks.check(None, view, me, values, None, None, None)  # type: ignore[arg-type]
        return asyncio.run(run)[0]

    base = {"site_name": "Acme Traders"}
    # MSME yes and no certificate: 422 at the field
    with pytest.raises(FormInvalid) as e:
        submit({**base, "msme_registered": True, "udyam_no": "U-1"})
    assert [(f.path, f.message) for f in e.value.errors] == [("/msme_certificate", "Required")]
    # a bad GSTIN: 422 with the field's message
    with pytest.raises(FormInvalid) as e:
        submit({**base, "gstin": "27AAAPL1234C1Z"})
    assert [(f.path, f.message) for f in e.value.errors] == [
        ("/gstin", "Enter a 15-character GSTIN")
    ]
    # MSME no: it passes, and the hidden field's stale value is null, so no route reads it
    stored = submit({**base, "msme_registered": False, "udyam_no": "U-1"})
    assert stored["udyam_no"] is None and stored["msme_certificate"] is None
    assert stored["msme_registered"] is False


def test_a_submit_is_held_to_what_an_earlier_step_filled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 480's acceptance: a start of 10 Jan on an earlier step refuses 5 Jan."""
    case = {"starts": "2026-01-10", "rate": 2, "other": 1}
    props = {
        "ends": {
            "type": "string",
            "x-zm-type": "date",
            "x-zm-validate": {"min_date": {"field": "starts"}},
        },
        "area": {"type": "number", "x-zm-type": "number"},
        "due": {"type": "number", "x-zm-type": "computed", "x-zm-formula": "area * rate"},
        "paid": {
            "type": "number",
            "x-zm-type": "number",
            "x-zm-validate": {"max": {"field": "due"}},
        },
    }
    form = {"schema": {"type": "object", "properties": props}}
    view = _rules_view()
    view.form = form
    view.release = SimpleNamespace(forms={"vendor": form}, workflow={"flows": []})
    asked: list[list[str]] = []

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    async def latest(_: Any, __: Any, fields: list[str]) -> dict[str, Any]:
        asked.append(fields)
        return {k: v for k, v in case.items() if k in fields}

    async def documents(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(tasks, "latest_values", latest)
    monkeypatch.setattr(tasks, "_documents", documents)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))

    def refused(**values: Any) -> list[tuple[str, str]]:
        try:
            asyncio.run(tasks.check(ctx, view, uuid.uuid4(), values, None, None, None))
        except FormInvalid as e:
            return [(f.path, f.message) for f in e.errors]
        return []

    assert refused(ends="2026-01-05") == [("/ends", "On or after 2026-01-10")]
    assert refused(ends="2026-01-10") == []
    # a limit this form works out itself, from what it asks and an earlier step's rate
    assert refused(area=10, paid=21) == [("/paid", "At most 20")]
    assert refused(area=10, paid=20) == []
    assert set(map(tuple, asked)) == {("rate", "starts")}
    view.hidden = {"starts"}  # nothing of a field hidden from them is read, or told
    assert refused(ends="2026-01-05") == []


def test_a_linked_start_skips_the_starter_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """#223: the parent flow's step is the permission, so a worker's linked start passes
    `check_starter=False`; a person's start still needs a starter group."""
    from contextlib import asynccontextmanager

    from zm_api.errors import Forbidden
    from zm_api.releases import ReleaseRow

    release = ReleaseRow(
        version=1,
        deployment_id="d",
        workflow=matrix_retail(),
        forms={},
        ui={},
        routing_vars={},
        process_keys={"store_launch": "p"},
        blocks_used={},
        sha256="x",
        published_by=None,
        published_at=None,  # type: ignore[arg-type]
        active=True,
    )
    outsider = SimpleNamespace(groups={"legal__L1"}, levels={"legal": 1})

    async def person(conn: Any, user_id: Any) -> Any:
        return outsider

    async def active(conn: Any) -> ReleaseRow:
        return release

    class Stop(Exception):
        pass

    real = tasks.startable_flow

    def startable(rel: Any, key: str, groups: Any, **kw: Any) -> Any:
        found = real(rel, key, groups, **kw)  # raises Forbidden for a person who may not start
        raise Stop(found["key"])

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "_active", active)
    monkeypatch.setattr(tasks, "startable_flow", startable)
    ctx = SimpleNamespace(db=SimpleNamespace(connect=connect))

    with pytest.raises(Forbidden):
        asyncio.run(tasks.start_case(ctx, uuid.uuid4(), "store_launch", START))  # type: ignore[arg-type]
    with pytest.raises(Stop, match="store_launch"):  # past the check: only the stub stops it
        asyncio.run(
            tasks.start_case(
                ctx,  # type: ignore[arg-type]
                uuid.uuid4(),
                "store_launch",
                START,
                start_key=None,
                check_starter=False,
            )
        )


def test_task_items_carry_due(monkeypatch: pytest.MonkeyPatch) -> None:
    """#219: the Operaton task's `due` reaches the item as an aware UTC time; no SLA, no due."""
    flow = {"key": "f", "stages": []}
    case = SimpleNamespace(id=None, flow="f", code="C-1", release_version=1, archived_at=None)

    class Engine:
        async def process_instances(self, ids: list[str]) -> list[dict]:
            return [{"id": "p1", "businessKey": "C-1"}]

    class Db:
        def connect(self) -> "Db":
            return self

        async def __aenter__(self) -> "Db":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    async def cases_by_code(conn: Any, codes: list[str]) -> dict:
        return {"C-1": case}

    async def workflows(conn: Any, versions: Any) -> dict:
        return {1: {"flows": [flow]}}

    monkeypatch.setattr(tasks, "_cases_by_code", cases_by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    base = {
        "processInstanceId": "p1",
        "taskDefinitionKey": "x",
        "created": "2026-12-05T09:00:00.000+0000",
    }
    found = [
        {**base, "id": "t1", "due": "2026-12-07T09:30:00.000+0000"},
        {**base, "id": "t2"},
    ]
    ctx: Any = SimpleNamespace(operaton=Engine(), db=Db())
    items = [i for i, _, _ in asyncio.run(tasks._items(ctx, found, None))]
    assert [i.due.isoformat() if i.due else None for i in items] == [
        "2026-12-07T09:30:00+00:00",
        None,
    ]


# ── richer tasks (#250) ──


class _Db:
    def connect(self) -> "_Db":
        return self

    async def __aenter__(self) -> "_Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class InboxEngine:
    """Operaton's task queries over a fixed set of tasks: assignee, candidate groups, and
    candidate users (a task's `candidates`), with `unassigned`."""

    def __init__(self, found: list[dict]) -> None:
        self.found = found
        self.queries: list[dict] = []
        self.follow_ups: list[tuple[str, Any]] = []
        self.holder: str | None = None

    async def all_tasks(self, query: dict) -> list[dict]:
        self.queries.append(query)
        out = []
        for t in self.found:
            if "assignee" in query and t.get("assignee") == query["assignee"]:
                out.append(t)
            elif query.get("unassigned") and t.get("assignee") is None:
                if query.get("candidateUser") in t.get("candidates", []):
                    out.append(t)
                elif set(query.get("candidateGroups", [])) & set(t.get("groups", [])):
                    out.append(t)
        return out

    async def process_instances(self, ids: list[str]) -> list[dict]:
        return [{"id": "p1", "businessKey": "C-1"}]

    async def get_task(self, task_id: str) -> dict:
        return {"assignee": self.holder}

    async def set_follow_up(self, task_id: str, at: Any) -> None:
        self.follow_ups.append((task_id, at))


def inbox(
    monkeypatch: pytest.MonkeyPatch, engine: InboxEngine, people: dict[uuid.UUID, tasks.Person]
) -> Any:
    case = SimpleNamespace(id=None, flow="f", code="C-1", release_version=1, archived_at=None)

    async def cases_by_code(conn: Any, codes: Any) -> dict:
        return {"C-1": case}

    async def workflows(conn: Any, versions: Any) -> dict:
        return {1: {"flows": [{"key": "f", "stages": []}]}}

    async def person(conn: Any, user_id: uuid.UUID) -> tasks.Person:
        return people[user_id]

    monkeypatch.setattr(tasks, "_cases_by_code", cases_by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)

    async def names_of(conn: Any, ids: Any) -> dict:
        return {}

    async def no_requests(*_: Any, **__: Any) -> list:  # #424: no missing details open
        return []

    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "names_of", names_of)
    monkeypatch.setattr(missing_details, "items", no_requests)
    monkeypatch.setattr(approval_requests, "items", no_requests)
    return SimpleNamespace(operaton=engine, db=_Db())


def op_task(tid: str, **fields: Any) -> dict:
    return {
        "id": tid,
        "processInstanceId": "p1",
        "taskDefinitionKey": tid,
        "created": "2026-12-05T09:00:00.000+0000",
        **fields,
    }


def test_urgent_task_sorts_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1: priority first, then the earlier due date (none last), then age, then id."""
    me = tasks.Person(uuid.uuid4(), {"bd": 1})
    found = [
        op_task(
            "normal_soon", assignee=str(me.id), priority=50, due="2026-12-06T09:00:00.000+0000"
        ),
        op_task("low", assignee=str(me.id), priority=25, due="2026-12-01T09:00:00.000+0000"),
        op_task("urgent_no_due", assignee=str(me.id), priority=100),
        op_task(
            "normal_later", assignee=str(me.id), priority=50, due="2026-12-09T09:00:00.000+0000"
        ),
        op_task("normal_no_due", assignee=str(me.id), priority=50),
        op_task("high", assignee=str(me.id), priority=75, followUp="2026-12-20T09:00:00.000+0000"),
    ]
    ctx = inbox(monkeypatch, InboxEngine(found), {me.id: me})
    got = asyncio.run(tasks.list_tasks(ctx, me.id))
    assert [t.id for t in got] == [
        "urgent_no_due",
        "high",
        "normal_soon",
        "normal_later",
        "normal_no_due",
        "low",
    ]
    assert [t.priority for t in got] == [100, 75, 50, 50, 50, 25]
    assert (
        got[1].follow_up is not None and got[1].follow_up.isoformat() == "2026-12-20T09:00:00+00:00"
    )
    assert got[0].follow_up is None
    assert [tasks.priority_label(t.priority) for t in got] == [
        "Urgent",
        "High",
        "Normal",
        "Normal",
        "Normal",
        "Low",
    ]


def held_view(me: tasks.Person, assignee: str | None, holder_name: str | None = None) -> Any:
    item = tasks.TaskItem(
        id="t1",
        name="Check",
        flow="f",
        case_code="C-1",
        stage=None,
        created=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        assignee=assignee,
        form_key=None,
    )
    return SimpleNamespace(
        item=item,
        task={"id": "t1", "assignee": assignee},
        assignee_name=holder_name,
        me=me,
        case=SimpleNamespace(id=None),
    )


def test_follow_up_only_by_the_assignee_and_moves_to_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2: the holder sets a future follow-up (the item carries it, so the inbox files it under
    Later); an unassigned task is 409 "Take it first", another's "With <name>", a past date 422,
    and a task the user can't open stays 404 (`open_task`)."""
    me = tasks.Person(uuid.uuid4(), {"bd": 1})
    engine = InboxEngine([])
    ctx: Any = SimpleNamespace(operaton=engine, db=_Db())
    now = datetime.now(UTC)
    later = now + timedelta(days=3)
    views: dict[str, Any] = {}

    async def open_task(ctx: Any, user_id: uuid.UUID, task_id: str) -> Any:
        if task_id not in views:
            raise NotFound("No such task")
        return views[task_id]

    monkeypatch.setattr(tasks, "open_task", open_task)
    lock_free(monkeypatch)
    views["mine"] = held_view(me, str(me.id))
    views["free"] = held_view(me, None)
    engine.holder = str(me.id)
    views["theirs"] = held_view(me, str(uuid.uuid4()), "Ravi")

    item = asyncio.run(tasks.set_follow_up(ctx, me.id, "mine", later))
    assert item.follow_up == later and engine.follow_ups == [("mine", later)]
    assert item.follow_up > now  # Later, not Now
    asyncio.run(tasks.set_follow_up(ctx, me.id, "mine", None))
    assert engine.follow_ups[-1] == ("mine", None)

    with pytest.raises(errors.Conflict, match="Take it first"):
        asyncio.run(tasks.set_follow_up(ctx, me.id, "free", later))
    with pytest.raises(errors.Conflict, match="With Ravi"):
        asyncio.run(tasks.set_follow_up(ctx, me.id, "theirs", later))
    with pytest.raises(errors.FormInvalid) as e:
        asyncio.run(tasks.set_follow_up(ctx, me.id, "mine", now - timedelta(minutes=1)))
    assert e.value.errors[0].path == "/at"
    with pytest.raises(NotFound):
        asyncio.run(tasks.set_follow_up(ctx, me.id, "elsewhere", later))
    engine.holder = "ravi"  # since it was opened (issue 858)
    with pytest.raises(errors.Conflict, match="changed hands just now"):
        asyncio.run(tasks.set_follow_up(ctx, me.id, "mine", later))
    assert len(engine.follow_ups) == 2  # none of the refusals reached Operaton


def test_both_candidates_see_it_until_one_takes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: a task naming two candidate users is in both inboxes (the third query), and once one
    takes it, it is only in theirs. Both may open it; once taken, only the holder may submit."""
    ana = tasks.Person(uuid.uuid4(), {})
    raj = tasks.Person(uuid.uuid4(), {})
    other = tasks.Person(uuid.uuid4(), {})
    t = op_task("review", candidates=[str(ana.id), str(raj.id)])
    engine = InboxEngine([t])
    ctx = inbox(monkeypatch, engine, {p.id: p for p in (ana, raj, other)})

    def listed(p: tasks.Person) -> list[str]:
        return [i.id for i in asyncio.run(tasks.list_tasks(ctx, p.id))]

    assert listed(ana) == ["review"] and listed(raj) == ["review"] and listed(other) == []
    asked = [{k: v for k, v in q.items() if k != "sorting"} for q in engine.queries]
    assert {"candidateUser": str(ana.id), "unassigned": True} in asked
    assert tasks.may_open(raj, t, set(), None, {str(ana.id), str(raj.id)}) is True
    with pytest.raises(NotFound):
        tasks.may_open(other, t, set(), None, {str(ana.id), str(raj.id)})

    t["assignee"] = str(ana.id)  # Ana takes it
    assert listed(ana) == ["review"] and listed(raj) == []
    assert tasks.may_open(raj, t, set(), None, {str(ana.id), str(raj.id)}) is False
    assert tasks.may_open(ana, t, set(), None, {str(ana.id), str(raj.id)}) is True


def test_a_multiple_user_field_is_sent_to_the_engine_as_a_comma_list() -> None:
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert tasks.routing_values(["reviewers", "tags"], {"reviewers": [a, b], "tags": ["x"]}) == {
        "reviewers": f"{a},{b}",  # plain: `candidateUsers` reads it as it is
        "tags": ",x,",  # a list of options, comma-wrapped (#214)
    }


def test_a_lead_sees_named_candidate_tasks_under_team(monkeypatch: pytest.MonkeyPatch) -> None:
    """#250: `team` also has the tasks offered to a team member by name, so a step naming people
    (not a group) shows to the lead: in one query, however many they are (issue 720)."""
    lead = tasks.Person(uuid.uuid4(), {"bd": 2})
    ana, raj = uuid.uuid4(), uuid.uuid4()
    t = op_task("review", candidates=[str(ana)])
    engine = InboxEngine([t])
    ctx = inbox(monkeypatch, engine, {lead.id: lead})

    async def active(conn: Any) -> None:
        return None

    async def members(conn: Any, departments: Any) -> list[uuid.UUID]:
        assert set(departments) == {"bd"}
        return [ana, raj]

    async def none(*_: Any, **__: Any) -> list:  # no release sets a policy (issue 501)
        return []

    async def everything(*_: Any) -> scope.Viewer:
        return scope.Viewer("all")

    monkeypatch.setattr(tasks.releases, "active_release", active)
    monkeypatch.setattr(tasks, "team_members", members)

    async def named(conn: Any, people: Any, groups: Any, case: Any) -> list[str]:
        assert set(people) == {ana, raj} and set(groups) == {"bd__L1", "bd__L2"} and case is None
        return [t["id"]]

    monkeypatch.setattr(team, "_offered_by_name", named)
    monkeypatch.setattr(team, "_policies", none)
    monkeypatch.setattr(scope, "viewer", everything)
    asyncio.run(tasks.list_tasks(ctx, lead.id, "team"))
    assert [q["taskIdIn"] for q in engine.queries if "taskIdIn" in q] == [[t["id"]]]
    assert not any("candidateUser" in q for q in engine.queries[:2])


class _Created:
    """`select created_by from app.cases`: the starter of the case."""

    def __init__(self, who: uuid.UUID) -> None:
        self.who = who

    async def __aenter__(self) -> "_Created":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def execute(self, *_: Any, **__: Any) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: self.who)


@pytest.mark.parametrize(
    ("starter_level", "barred"),
    [
        (2, True),  # the top level: nobody is above, the step fell back to bd L2: barred
        (1, False),  # BD L2 is above them, and is not them
    ],
)
def test_the_initiator_is_barred_from_a_relative_step_that_fell_back(
    monkeypatch: pytest.MonkeyPatch, starter_level: int, barred: bool
) -> None:
    """A top-level starter's case has a relative `up: 1` step: it goes to the department's top
    level at start (no refusal), and the initiator, who is in that group, can't approve it."""
    me = uuid.uuid4()
    wf, tid = _with_approval(UP1, skippable=True)
    step = f"{tid}__appr_up1"

    async def decisions(_ctx: Any, _case: Any) -> list[dict[str, Any]]:
        return []

    async def person(_conn: Any, who: uuid.UUID) -> tasks.Person:
        return tasks.Person(who, {"bd": starter_level})

    monkeypatch.setattr(tasks, "decisions", decisions)
    monkeypatch.setattr(tasks, "person", person)
    ctx = SimpleNamespace(db=SimpleNamespace(connect=lambda: _Created(me)))
    view = SimpleNamespace(
        release=SimpleNamespace(workflow=wf),
        task={"taskDefinitionKey": step},
        case=SimpleNamespace(id=uuid.uuid4(), flow=wf["flows"][0]["key"]),
        own_work=False,
    )
    got = asyncio.run(tasks.barred_approvers(ctx, view))  # type: ignore[arg-type]
    assert (me in got) is barred
    if barred:
        with pytest.raises(errors.Forbidden, match="someone else must approve"):
            asyncio.run(tasks.refuse_self_approval(ctx, view, me))  # type: ignore[arg-type]


@pytest.mark.parametrize("allow_self", [False, True])
def test_who_helped_with_the_work_or_corrected_it_may_not_approve_it(
    monkeypatch: pytest.MonkeyPatch, allow_self: bool
) -> None:
    """Issue 692: in any round, as whoever submitted it. Not whoever corrected another step."""
    wf, tid = _with_approval([{"approver": {"department": "bd", "level": 2}}])
    approvals.step_of(wf, f"{tid}__appr_bd_L2").task["approval"]["allow_self"] = allow_self  # type: ignore[union-attr]
    ana, helper, corrector, redid, other = (uuid.uuid4() for _ in range(5))

    async def decisions(_ctx: Any, _case: Any) -> list[dict[str, Any]]:
        return [
            {"task_def_key": tid, "submitted_by": ana, "also": [helper, corrector]},
            {"task_def_key": "another", "submitted_by": other, "also": [other]},
            {"task_def_key": tid, "submitted_by": redid, "also": []},
        ]

    monkeypatch.setattr(tasks, "decisions", decisions)
    case = SimpleNamespace(id=uuid.uuid4(), flow=wf["flows"][0]["key"])
    got = asyncio.run(tasks._barred(None, wf, f"{tid}__appr_bd_L2", case))  # type: ignore[arg-type]
    assert got == (set() if allow_self else {ana, helper, corrector, redid})


def test_a_barred_user_reads_the_step_but_may_not_claim_or_submit_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step opens read-only with the separation-of-duties message."""
    me = uuid.uuid4()
    wf, tid = _with_approval([{"approver": {"department": "bd", "level": 2}}])
    step = f"{tid}__appr_bd_L2"

    async def barred(*_: Any) -> set[uuid.UUID]:
        return {me}

    async def people(_ctx: Any) -> dict[uuid.UUID, Any]:  # someone else has the level too
        return {who: (None, {"bd": 2}, set(), {}) for who in (me, uuid.uuid4())}

    monkeypatch.setattr(tasks, "_barred", barred)
    monkeypatch.setattr(reassign, "people", people)
    task = {"id": "t", "taskDefinitionKey": step, "processDefinitionId": "p", "assignee": None}
    case = SimpleNamespace(id=uuid.uuid4(), flow=wf["flows"][0]["key"], started_version=1)
    release = SimpleNamespace(workflow=wf, forms={f"zm:{step}": {"schema": {}, "layout": []}})

    async def _items(*_: Any) -> list[Any]:
        return [(SimpleNamespace(assignee_name=None), case, {"department": "bd"})]

    async def release_for_task(*_: Any) -> Any:
        return release

    async def person(*_: Any) -> tasks.Person:
        return tasks.Person(me, {"bd": 2})

    class Engine:
        async def get_task(self, _id: str) -> dict[str, Any]:
            return task

        async def identity_links(self, _id: str) -> list[dict[str, str]]:
            return [{"groupId": "bd__L2"}]

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(tasks, "_items", _items)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "_form_key", lambda t: f"zm:{step}")
    monkeypatch.setattr(tasks.releases, "release_for_task", release_for_task)
    monkeypatch.setattr(tasks, "binding", lambda form, *_: form)
    monkeypatch.setattr(tasks, "visible_form", lambda form, *_: form)
    monkeypatch.setattr(tasks, "hidden_fields", lambda *_: set())

    async def active(_conn: Any) -> None:
        return None

    monkeypatch.setattr(tasks.releases, "active_release", active)
    ctx = SimpleNamespace(operaton=Engine(), db=SimpleNamespace(connect=lambda: Conn()))
    view = asyncio.run(tasks.open_task(ctx, me, "t"))  # type: ignore[arg-type]
    assert view.editable is False and view.read_only_reason == tasks.SELF_APPROVAL


# --- S3-55: the six types the app draws now --------------------------------------------------

TYPES_FORM = {"schema": json.loads((FIXTURES / "site_types.schema.json").read_text())}
SITE = {"site_name": "Andheri West", "facilities": ["parking"]}


@pytest.mark.parametrize(
    ("values", "path", "message"),
    [
        ({"facilities": []}, "/facilities", "Required"),
        (
            {"lease_lock_in": {"from": "2030-03-31", "to": "2027-04-01"}},
            "/lease_lock_in",
            "The end is before the start",
        ),
        (
            {"site_address": {"text": "12 SV Road, 01234", "pin": "01234"}},
            "/site_address/pin",
            "Enter a 6-digit PIN code",
        ),
        ({"rent_escalation": 101}, "/rent_escalation", "At most 100"),
        ({"fit_out_share": 5}, "/fit_out_share", "At least 10"),
        ({"noc_note": "seen"}, "/noc_note", "Not a field of this form"),  # info: no value
    ],
)
def test_each_new_type_is_a_422_at_its_field(
    values: dict[str, Any], path: str, message: str
) -> None:
    with pytest.raises(FormInvalid) as e:
        tasks._validate(TYPES_FORM, {**SITE, **values})
    assert {f.path: f.message for f in e.value.errors} == {path: message}


def test_the_new_types_pass_and_an_address_stored_as_text_still_reads() -> None:
    tasks._validate(
        TYPES_FORM,
        {
            **SITE,
            "lease_lock_in": {"from": "2027-04-01", "to": "2030-03-31"},
            "rent_escalation": 5,
            "fit_out_share": 12.5,
            "footfall": 4,
            "site_address": {"text": "12 SV Road, Andheri West, Mumbai"},  # before S3-55
        },
    )


def test_a_form_asks_only_for_the_documents_its_list_names() -> None:
    """Issue 557: the listed ones become required, in the list's order; the others go, with the
    rows and sections they leave empty."""
    cell = lambda f: [{"field": f, "span": 12}]  # noqa: E731
    layout = [
        {"key": "a", "title": "A", "rows": [cell("fssai"), cell("note")]},
        {"key": "b", "title": "B", "rows": [cell("noc")]},
    ]
    schema = {
        "properties": {"fssai": {}, "note": {}, "noc": {}},
        "required": ["note", "noc"],
        "x-zm-layout": layout,
        "x-zm-show": ["noc", "area"],
        "x-zm-documents-from": {"field": "papers", "of": ["fssai", "noc"]},
    }
    form = {"schema": schema, "layout": layout}
    assert tasks.with_documents(form, None) == form  # never filled: as drawn
    one = tasks.with_documents(form, ["fssai"])
    assert list(one["schema"]["properties"]) == ["fssai", "note"]
    assert one["schema"]["required"] == ["note", "fssai"]
    assert one["schema"]["x-zm-show"] == ["area"]
    assert one["layout"] == one["schema"]["x-zm-layout"] == layout[:1]
    none = tasks.with_documents(form, [])
    assert list(none["schema"]["properties"]) == none["schema"]["required"] == ["note"]
    plain = {"schema": {"properties": {}}, "layout": []}
    assert tasks.with_documents(plain, ["fssai"]) == plain


def test_a_document_the_list_names_is_always_asked_for_and_needs_a_file() -> None:
    """Greptile on #642: whatever hides it otherwise, and a slot of several files isn't empty."""
    file = {"type": "object", "x-zm-type": "document"}
    rule = {"field": "kind", "op": "eq", "value": "food"}
    cell = lambda f: {"field": f, "span": 6}  # noqa: E731
    layout = [
        {"key": "a", "title": "A", "rows": [[cell("kind"), cell("own")]]},
        {
            "key": "b",
            "title": "B",
            "visible_if": rule,
            "rows": [[cell("noc"), cell("note")], [cell("many")]],
        },
    ]
    schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string"},
            "own": file | {"x-zm-visible-if": rule},
            "noc": file,
            "note": {"type": "string"},
            "many": {"type": "array", "items": file, "x-zm-type": "document"},
            "three": {"type": "array", "items": file, "minItems": 3, "x-zm-type": "document"},
        },
        "required": [],
        "x-zm-layout": layout,
        "x-zm-documents-from": {"field": "papers", "of": ["own", "noc", "many", "three"]},
    }
    form = tasks.with_documents(
        {"schema": schema, "layout": layout}, ["own", "noc", "many", "three"]
    )

    def told(**values: Any) -> set[str]:
        return {e["path"][1:] for e in form_rules.submission_errors(form["schema"], values)}

    three = [{"key": "x"}] * 3
    assert told(kind="toys", three=three) == {"own", "noc", "many"}
    assert told(kind="toys", own={}, noc={}, many=[], three=three) == {"many"}
    assert told(kind="toys", own={}, noc={}, many=[{}], three=three) == set()
    assert form["schema"]["properties"]["three"]["minItems"] == 3
    shown = [(s["key"], "visible_if" in s, [[c["field"] for c in r] for r in s["rows"]])
             for s in form["layout"]]  # fmt: skip
    assert shown == [
        ("a", False, [["kind", "own"]]),
        ("b__asked", False, [["noc"], ["many"]]),
        ("b", True, [["note"]]),
    ]
    assert "minItems" not in schema["properties"]["many"]  # the release's own is as it was


def test_an_earlier_round_keeps_the_documents_it_had(monkeypatch: pytest.MonkeyPatch) -> None:
    """Greptile on #642: the list names others by now."""
    layout = [{"key": "a", "title": "A", "rows": [[{"field": "old"}], [{"field": "new"}]]}]
    schema = {
        "properties": {"old": {"x-zm-type": "document"}, "new": {"x-zm-type": "document"}},
        "required": [],
        "x-zm-layout": layout,
        "x-zm-documents-from": {"field": "papers", "of": ["old", "new"]},
    }
    sent = SimpleNamespace(values={"old": {"key": "f"}}, name="Asha", created_at=None)

    async def before(*_: Any, **__: Any) -> Any:
        return sent

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    monkeypatch.setattr(returned, "_sent", before)
    view: Any = SimpleNamespace(
        release=SimpleNamespace(
            forms={"up": {"schema": schema, "layout": layout}}, workflow={"fields": {}}
        ),
        me=SimpleNamespace(levels={}),
        case=SimpleNamespace(id=uuid.UUID(int=1)),
        hidden=frozenset(),
    )
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))
    step: Any = SimpleNamespace(task={"id": "up"})
    found = asyncio.run(returned._round_before(ctx, view, step))
    assert found is not None and found.values == {"old": {"key": "f"}}
    assert found.form is not None
    assert list(found.form["schema"]["properties"]) == ["old"]


def test_a_submit_replaces_no_value_saved_since_the_form_was_opened() -> None:
    """Issue 477: refused with both values, people by name; a value seen, the same one, a blank for
    a blank and a field the last one wins pass."""
    at, boss = datetime(2026, 12, 24, tzinfo=UTC), uuid.UUID(int=7)
    rows = {
        "area": SimpleNamespace(field="area", id=9, value=1200, at=at, by_name="Asha"),
        "lead": SimpleNamespace(field="lead", id=8, value=str(boss), at=at, by_name=None),
        "note": SimpleNamespace(field="note", id=5, value="", at=at, by_name="Asha"),
        "remark": SimpleNamespace(field="remark", id=6, value="x", at=at, by_name="Asha"),
    }
    going: list[Any] = []

    class Conn:
        async def execute(self, stmt: Any, params: Any = None) -> Any:
            sql = str(stmt)
            if "for no key update" in sql:
                return SimpleNamespace(one_or_none=lambda: SimpleNamespace(archived_at=None))
            if "app.submissions where" in sql:
                assert params["t"] == "t2"  # not the step's own
                return going
            if "from app.users" in sql:
                return [SimpleNamespace(id=boss, name="Bina")]
            return [rows[f] for f in params["f"] if f in rows]

    defs = {
        "area": {"type": "number", "label": "Area"},
        "lead": {"type": "user", "label": "Lead"},
        "note": {"type": "text", "label": "Note"},
        "remark": {"type": "text", "label": "Remark", "on_conflict": "last_wins"},
        "twice": {"type": "computed", "label": "Twice"},
    }
    props = {k: {"x-zm-type": d["type"]} for k, d in defs.items()}
    view: Any = SimpleNamespace(
        release=SimpleNamespace(workflow={"fields": defs, "flows": []}),
        form_key="survey",
        form={"schema": {"properties": props | {"survey_outcome": {}}}},
        case=SimpleNamespace(id=uuid.UUID(int=3)),
        task={"id": "t2"},
        hidden=frozenset(),
    )

    def send(seen: dict[str, int], **values: Any) -> list[Any]:
        try:
            asyncio.run(tasks.refuse_if_replacing(Conn(), view, values, seen))  # type: ignore[arg-type]
        except errors.Conflict as e:
            if e.changed is None:
                return [e.detail]
            assert e.code == "value_changed"
            return [(c.label, c.saved, c.yours, c.by_name, c.seen) for c in e.changed]
        return []

    assert send({}, area=1500, remark="y", twice=3000) == [("Area", 1200, 1500, "Asha", 9)]
    assert send({"area": 4}, area=1500) == [("Area", 1200, 1500, "Asha", 9)]
    assert send({}, lead=None) == [("Lead", {"id": str(boss), "name": "Bina"}, None, None, 8)]
    assert send({"area": 9}, area=1500) == send({}, area=1200) == send({}, note=None) == []

    # hidden from them since: refused too, and told nothing of it
    view.hidden = frozenset({"area", "store"})
    assert send({}, area=1500) == [tasks.CHANGED_UNSEEN]
    assert send({"area": 9}, area=1500) == [tasks.CHANGED_UNSEEN]  # nor is a guess confirmed
    assert send({}, area=1500, lead=None) == [
        ("Lead", {"id": str(boss), "name": "Bina"}, None, None, 8)
    ]
    opened = tasks.known(view, [rows["area"]])["area"]
    assert opened != 9 and send({"*": opened}, area=1500) == send({}, area=1200) == []
    rows["area"].id = 10  # saved again
    assert send({"*": opened}, area=1500) == [tasks.CHANGED_UNSEEN]
    view.hidden, rows["area"].id = frozenset(), 9

    going.append(SimpleNamespace(values={"area": 1300}))  # another step's, on its way
    assert send({"area": 9}, area=1300) == []
    assert send({"area": 9}, area=1500) == [tasks.UNSAVED]  # no value to show yet
