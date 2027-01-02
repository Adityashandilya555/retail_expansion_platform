"""#260 without the stack: who may correct a value, the value's rules, the engine variables and
what is written, against a fake database and a fake engine."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, corrections, field_history, holders, lookups, tasks, team
from zm_api.errors import (
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
    UnprocessableContent,
)

from .conftest import lock_free

CASE = tasks.Case(
    id=uuid.uuid4(),
    code="MX-0001",
    flow="f",
    release_version=1,
    process_instance_id="pi-1",
    created_at=None,  # type: ignore[arg-type]
)
ASHA = uuid.uuid4()


def _form(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "schema": {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        },
        "layout": [],
    }


def workflow(correct_by: Any = None) -> dict[str, Any]:
    flow: dict[str, Any] = {
        "key": "f",
        "stages": [
            {
                "key": "legal",
                "name": "Legal",
                "department": "legal",
                "tasks": [
                    {
                        "id": "t1",
                        "performer": {"role": "r"},
                        "route": [{"when": "rent > 100000", "to": "t1", "label": "x"}],
                    },
                    {
                        "parallel": [
                            {
                                "id": "t2",
                                "performer": {"role": "r"},
                                "skip_if": {"initiator_at_least": {}},
                            }
                        ]
                    },
                    {"id": "t4", "performer": {"from_field": "owner"}},
                ],
            },
            {
                "key": "bd",
                "name": "BD",
                "department": "bd",
                "tasks": [{"id": "t3", "performer": {"role": "r"}}],
            },
        ],
    }
    if correct_by is not None:
        flow["correct_by"] = correct_by
    return {
        "flows": [flow],
        "fields": {
            "rent": {"type": "number", "label": "Rent"},
            "double": {"type": "computed", "label": "Double"},
            "photo": {"type": "document", "label": "Photo"},
            "name": {"type": "text", "label": "Name"},
            "owner": {"type": "user", "label": "Owner"},
            "vendor": {
                "type": "lookup",
                "label": "Vendor",
                "source": {"list": "vendors"},
                "show": ["name"],
                "fills": [{"from": "gstin", "to": "name"}],
            },
        },
    }


FORMS = {
    "t1": _form(
        {
            "name": {"type": "string", "x-zm-type": "text"},
            "photo": {"type": "object", "x-zm-type": "document"},
        },
        ["name"],
    ),
    "start:f": _form(
        {
            "rent": {"type": "number", "x-zm-type": "number", "minimum": 0},
            "owner": {"type": "string", "x-zm-type": "user"},
            "double": {"type": "number", "x-zm-type": "computed", "x-zm-formula": "rent * 2"},
            "vendor": {
                "type": "object",
                "x-zm-type": "lookup",
                "properties": {"source": {}, "id": {"type": "string"}, "label": {}},
                "required": ["id"],
            },
        },
        ["rent"],
    ),
}


class Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def __iter__(self) -> Any:
        return iter(self.rows)

    def one(self) -> Any:
        return self.rows[0]

    def scalar_one(self) -> Any:
        return self.rows[0]

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None


class FakeConn:
    def __init__(self, db: "FakeDb") -> None:
        self.db = db

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Result:
        sql = str(stmt)
        if "is_client_admin" in sql:
            return Result([self.db.admin])
        if "from app.releases" in sql:
            return Result(
                [
                    SimpleNamespace(
                        workflow=self.db.workflow,
                        forms=FORMS,
                        routing_vars={"t1": ["rent", "double"], "t3": []},
                    )
                ]
            )
        if "distinct on" in sql:
            now = self.db.values | (self.db.fresh if self.db.locked else {})
            return Result([SimpleNamespace(field=k, value=v) for k, v in now.items()])
        if "for no key update" in sql:
            self.db.locked = True
            return Result([None])  # not archived (#555)
        if "from app.submissions" in sql:
            return Result(
                [SimpleNamespace(status="completed", values=v) for v in self.db.on_the_way]
            )
        if "insert into app.case_values" in sql:
            if self.db.fail_write:
                raise RuntimeError("write failed")
            self.db.writes.append(("value", params))
            return Result([])
        if "insert into app.value_corrections" in sql:
            self.db.writes.append(("correction", params))
            return Result([7])
        raise AssertionError(sql)


class FakeDb:
    def __init__(self, values: dict[str, Any], wf: dict[str, Any], admin: bool = False) -> None:
        self.values, self.workflow, self.admin = values, wf, admin
        self.writes: list[tuple[str, Any]] = []
        self.fail_write = False
        self.locked = False
        self.fresh: dict[str, Any] = {}
        """What was saved between this one's first read and its lock (field → value)."""
        self.on_the_way: list[dict[str, Any]] = []
        """What each submission that isn't saved yet writes."""

    @asynccontextmanager
    async def connect(self) -> Any:
        yield FakeConn(self)

    begin = connect


class Engine:
    def __init__(self, fail_on: int | None = None) -> None:
        self.vars: dict[tuple[str, str], Any] = {
            ("pi-1", "rent"): 120000,
            ("pi-1", "double"): 240000,
            ("pi-2", "rent"): 120000,
            ("pi-2", "double"): 240000,
        }
        self.calls: list[tuple[str, dict]] = []
        self.fail_on, self.n = fail_on, 0
        self.queries: list[dict] = []

    async def find_instances(self, query: dict) -> list[dict]:
        self.queries.append(query)
        return [{"id": "pi-1"}, {"id": "pi-2"}]

    async def variable(self, instance: str, name: str) -> Any:
        return self.vars.get((instance, name))

    async def set_variables(self, instance: str, values: dict) -> None:
        self.n += 1
        if self.fail_on == self.n:
            raise RuntimeError("engine down")
        self.calls.append((instance, dict(values)))
        for k, v in values.items():
            self.vars[(instance, k)] = v

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[dict]:
        return [{"processInstanceId": ids[0], "name": "case_status", "value": "open"}]

    async def activity_instances(self, pid: str) -> dict:
        return {"childActivityInstances": []}

    async def history_activities(self, pid: str) -> list[dict]:
        return [
            {
                "id": "a1",
                "activityId": "call_legal",
                "startTime": "2026-10-18T09:00:00.000+0000",
                "endTime": "2026-10-18T10:00:00.000+0000",
            }
        ]


def world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    correct_by: Any = None,
    admin: bool = True,
    levels: dict[str, int] | None = None,
    roles: frozenset[str] = frozenset(),
    hidden: set[str] | None = None,
    visible: bool = True,
    found: bool = True,
    engine: Engine | None = None,
    people: set[str] | None = None,
) -> Any:
    db = FakeDb({"rent": 120000, "double": 240000, "name": "A"}, workflow(correct_by), admin)
    lock_free(monkeypatch)

    async def by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE} if found else {}

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels=levels or {}, roles=roles)

    async def is_visible(*_: Any) -> bool:
        return visible

    async def hidden_for(*_: Any) -> set[str]:
        return hidden or set()

    async def instances(conn: Any, case: Any) -> list[str]:
        return ["pi-1"]

    async def people_for(ctx: Any, flow: Any, form: Any, *_: Any) -> dict[str, set[str]]:
        return {f: people or set() for f in tasks.user_fields(form)}

    monkeypatch.setattr(tasks, "people_for", people_for)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(cases, "visible", is_visible)
    monkeypatch.setattr(cases, "instances", instances)
    monkeypatch.setattr(field_history, "hidden_for", hidden_for)
    return SimpleNamespace(db=db, operaton=engine or Engine())


def run(ctx: Any, field: str, value: Any, reason: str = "typo in LOI", kind: Any = "client") -> Any:
    body = corrections.CorrectionIn(value=value, reason=reason)
    return asyncio.run(corrections.correct(ctx, ASHA, kind, "MX-0001", field, body))


def test_rent_corrected_keeps_the_old_value_and_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch)
    out = run(ctx, "rent", 12000)
    assert (out.id, out.field, out.old, out.new) == (7, "rent", 120000, 12000)
    kinds = [(k, p) for k, p in ctx.db.writes]
    assert kinds[0][0] == "correction"
    assert kinds[0][1] | {} == {
        "c": CASE.id,
        "f": "rent",
        "o": 120000,
        "n": 12000,
        "r": "typo in LOI",
        "u": ASHA,
        "k": "client",
    }
    # the field and the computed one reading it: each a row tied to the correction
    rows = {p["f"]: (p["v"], p["x"]) for k, p in kinds[1:]}
    assert rows == {"rent": (12000, 7), "double": (24000, 7)}
    assert ctx.db.writes and all("submission" not in str(p) for _, p in kinds)


def test_a_user_not_in_correct_by_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    by = [{"department": "bd", "level": 2}, {"role": "cfo"}]
    for levels, roles in (({"bd": 1}, frozenset()), ({"legal": 3}, frozenset({"coo"}))):
        ctx = world(monkeypatch, correct_by=by, admin=True, levels=levels, roles=roles)
        with pytest.raises(Forbidden) as refused:
            run(ctx, "rent", 1)
        assert refused.value.status == 403
        assert ctx.db.writes == []
    for levels, roles in (({"bd": 2}, frozenset()), ({}, frozenset({"cfo"}))):  # a level, a role
        ctx = world(monkeypatch, correct_by=by, admin=False, levels=levels, roles=roles)
        assert run(ctx, "rent", 1).new == 1


def test_default_policy_is_client_admins_only(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = workflow()
    every = set(doc["fields"])
    assert corrections.correctable(doc, "f", {"management": 9}, frozenset(), True) == every
    assert not corrections.correctable(doc, "f", {"management": 9}, frozenset({"cfo"}), False)
    ctx = world(monkeypatch, admin=False, levels={"management": 1})
    with pytest.raises(Forbidden):
        run(ctx, "rent", 1)
    # a platform owner is always allowed, with no membership
    ctx = world(monkeypatch, admin=False)
    assert run(ctx, "rent", 1, kind="owner").field == "rent"
    # an out of scope or unknown case is 404 before any 403
    for kw in ({"visible": False}, {"found": False}):
        with pytest.raises(NotFound):
            run(world(monkeypatch, admin=False, **kw), "rent", 1)


def scoped(only: dict[str, list[str]]) -> dict[str, Any]:
    """`workflow()` with its forms: BD starts the case, Legal names, BD's step in Legal's stage and
    Finance's sub-flow step fill the rest."""
    wf = workflow([{"department": "bd", "level": 2, "only": only}, {"role": "cfo"}])

    def form(*fields: str) -> dict[str, Any]:
        return {"sections": [{"key": "s", "rows": [[{"field": f}] for f in fields]}]}

    wf["forms"] = {"site": form("rent"), "names": form("name"), "own": form("owner", "photo")}
    wf["forms"]["pay"] = form("vendor", "rent")
    flow = wf["flows"][0]
    flow["start"] = {"form": "site", "performers": [{"department": "bd", "level": 1}]}
    legal = flow["stages"][0]["tasks"]
    legal[0]["form"] = "names"
    legal[2] |= {"form": "own", "performer": {"department": "bd", "level": 1}}
    flow["stages"].append({"key": "u", "use": "payment"})
    wf["subflows"] = {
        "payment": {
            "name": "Payment",
            "stages": [
                {
                    "key": "pay",
                    "name": "Pay",
                    "department": "finance",
                    "tasks": [{"id": "p1", "performer": {"role": "r"}, "form": "pay"}],
                }
            ],
        }
    }
    return wf


@pytest.mark.parametrize(
    ("only", "reached"),
    [
        ({"fields": ["name"]}, {"name"}),
        ({"forms": ["pay"], "fields": ["name"]}, {"vendor", "rent", "name"}),
        # a step is its performer's department's, else its stage's; the start form its starters'
        ({"departments": ["bd"]}, {"rent", "owner", "photo"}),
        ({"departments": ["legal"]}, {"name"}),
        ({"departments": ["finance"]}, {"vendor", "rent"}),
        ({"departments": ["hr"]}, set()),
    ],
)
def test_an_entry_may_reach_only_a_field_a_form_or_a_department(only: Any, reached: set) -> None:
    """Issue 476: a Finance head corrects what Finance filled, not every department's data."""
    wf = scoped(only)
    assert corrections.correctable(wf, "f", {"bd": 2}, frozenset(), True) == reached
    assert corrections.correctable(wf, "f", {"bd": 1}, frozenset(), True) == set()
    both = corrections.correctable(wf, "f", {"bd": 2}, frozenset({"cfo"}), False)
    assert both == set(wf["fields"])  # the role's entry reaches every field


def test_a_field_outside_only_is_refused_whatever_the_page_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch, admin=True, levels={"bd": 2})
    ctx.db.workflow = scoped({"fields": ["rent"]})
    assert run(ctx, "rent", 12000).new == 12000
    before = list(ctx.db.writes)
    with pytest.raises(Forbidden):
        run(ctx, "name", "B")
    with pytest.raises(Forbidden):
        asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "name", "B"))
    with pytest.raises(Forbidden):
        asyncio.run(corrections.people(ctx, ASHA, "MX-0001", "owner"))
    assert ctx.db.writes == before


def test_routing_field_sets_every_active_instance_and_warns_when_its_branch_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine()
    ctx = world(monkeypatch, engine=engine)
    run(ctx, "rent", 12000)
    assert engine.queries == [{"businessKey": "MX-0001"}]
    assert engine.vars[("pi-1", "rent")] == engine.vars[("pi-2", "rent")] == 12000
    assert engine.vars[("pi-1", "double")] == engine.vars[("pi-2", "double")] == 24000
    # the preview: the Legal stage is done and a route of its reads rent
    out = asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "rent", 12000))
    assert out.routing and out.already_ran == ["Legal"]
    assert out.warning == (
        "Rules in Legal already went by the old value. Use Repair to move the case."
    )
    # a field no rule reads isn't routing: nothing for the engine, no warning
    engine = Engine()
    ctx = world(monkeypatch, engine=engine)
    run(ctx, "name", "B")
    assert engine.calls == [] and ctx.db.writes[0][1]["f"] == "name"
    quiet = asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "name", "B"))
    assert (quiet.routing, quiet.already_ran, quiet.warning) == (False, [], None)


@pytest.mark.parametrize(
    "rule",
    [
        {"run_if": {"field": "rent", "op": "gt", "value": 1}},
        {"run_if": {"not": {"field": "area", "op": "gt", "value": {"field": "rent"}}}},
        {"tasks": [{"id": "d", "branches": [{"when": {"legacy": "rent > 1"}, "steps": []}]}]},
        {"tasks": [{"approval": {"chain": [{"when": {"sum": "rent", "op": "gt", "value": 1}}]}}]},
    ],
)
def test_a_stage_reads_a_field_through_any_of_its_rules(rule: dict) -> None:
    """#214: typed rules, nested or a `{field}` value, on the stage, a branch or an approval."""
    flow = {"stages": [{"key": "s", "tasks": [], **rule}, {"key": "other", "tasks": []}]}
    assert [s["key"] for s in corrections._reads(flow, {"rent", "rent_sum"}, {})] == ["s"]
    assert corrections._reads(flow, {"city"}, {}) == []


def test_a_rule_table_reads_its_inputs() -> None:
    """Issue 476: a step that looks the case up in a table names the table, not the fields."""
    flow = {"stages": [{"key": "s", "tasks": [{"id": "look", "rule": "matrix"}]}]}
    tables = {"matrix": {"inputs": ["city", "rent"]}}
    assert corrections._reads(flow, {"rent"}, tables) == flow["stages"]
    assert corrections._reads(flow, {"name"}, tables) == []


class Passed(Engine):
    """Legal is open and `passed` are the gateways and tables it went through; BD was skipped."""

    def __init__(self, *passed: str) -> None:
        super().__init__()
        self.passed = passed

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[dict]:
        values = {"case_status": "open", "m_bd": "skipped"}
        return [
            {"processInstanceId": ids[0], "name": n, "value": values[n]}
            for n in names
            if n in values
        ]

    async def history_activities(self, pid: str, kind: str = "callActivity") -> list[dict]:
        at = {"startTime": "2026-10-18T09:00:00.000+0000"}
        if pid == "pi-1":
            legal = {"id": "a1", "activityId": "call_legal", "calledProcessInstanceId": "pi-2"}
            return [legal | at]
        tables = {"look"}
        return [
            {"id": p, "activityId": p, "endTime": "2026-10-18T10:00:00.000+0000"} | at
            for p in self.passed
            if (p in tables) == (kind == "businessRuleTask")
        ]


RENT = {"field": "rent", "op": "gt", "value": 1000}


@pytest.mark.parametrize(
    ("passed", "ran"),
    [
        ((), []),
        (("t2_skip",), []),  # a rule of another field
        (("t1_gw",), ["Legal"]),
        (("t4_skip",), ["Legal"]),
        (("t4__appr_bd_L1_when",), []),  # the first approval has no condition on it
        (("t4__appr_bd_L2_when",), ["Legal"]),
        (("pick",), []),  # `all`: one gateway for each branch, this is the merge before them
        (("pick__b0",), []),
        (("pick__b1",), ["Legal"]),
        (("look",), ["Legal"]),
    ],
)
def test_an_open_stage_warns_once_a_rule_on_the_field_was_passed(
    monkeypatch: pytest.MonkeyPatch, passed: tuple[str, ...], ran: list[str]
) -> None:
    """Issue 476: the approval above 1,000 was skipped for the old rent, and Legal still runs."""
    ctx = world(monkeypatch, engine=Passed(*passed))
    wf = ctx.db.workflow
    wf["rules"] = {"matrix": {"name": "Matrix", "inputs": ["rent"], "outputs": [], "rows": []}}
    legal, bd = wf["flows"][0]["stages"]
    city = {"field": "name", "op": "eq", "value": "x"}
    legal["tasks"][2] |= {
        "skip_if": RENT,
        "approval": {
            "chain": [
                {"approver": {"department": "bd", "level": 1}, "when": city},
                {"approver": {"department": "bd", "level": 2}, "when": RENT},
            ]
        },
    }
    branches = [{"when": city, "steps": []}, {"when": RENT, "steps": []}]
    legal["tasks"] += [
        {"key": "pick", "name": "Pick", "mode": "all", "branches": branches},
        {"id": "look", "name": "Look up", "rule": "matrix"},
    ]
    out = asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "rent", 5))
    assert out.already_ran == ran
    bd["run_if"] = RENT  # BD was skipped on the old rent: it might run on the new one
    out = asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "rent", 5))
    assert out.already_ran == [*ran, "BD"]


class InSubflow(Engine):
    """The case is in the sub-flow `u`, whose Pay stage was skipped: only its own instance knows."""

    async def history_activities(self, pid: str, kind: str = "callActivity") -> list[dict]:
        if pid != "pi-1":
            return []
        use = {"id": "a1", "activityId": "call_u", "calledProcessInstanceId": "sub-1"}
        return [use | {"startTime": "2026-10-18T09:00:00.000+0000"}]

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[dict]:
        found = {"pi-1": ("case_status", "open"), "sub-1": ("m_pay", "skipped")}
        return [
            {"processInstanceId": i, "name": found[i][0], "value": found[i][1]}
            for i in ids
            if found[i][0] in names
        ]


def test_a_stage_skipped_inside_a_running_sub_flow_is_warned_about(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile and Codex on #613: it has no call activity and no mark on the case yet."""
    ctx = world(monkeypatch, engine=InSubflow())
    flow = {
        "stages": [
            {"key": "u", "name": "Payment", "department": "finance", "tasks": []},
            {"key": "pay", "name": "Pay", "department": "finance", "via": "u"}
            | {"run_if": RENT, "tasks": []},
        ]
    }
    case = SimpleNamespace(id=uuid.uuid4(), process_instance_id="pi-1")

    async def instances(conn: Any, case: Any) -> list[str]:
        return ["pi-1"]

    monkeypatch.setattr(corrections.cases, "instances", instances)
    monkeypatch.setattr(corrections.cases, "uses_of", lambda flow: {"u"})
    reads = corrections._went_by(ctx, case, flow, {"rent"}, {})  # type: ignore[arg-type]
    assert asyncio.run(reads) == ["Pay"]


def test_a_routing_field_whose_branch_has_not_run_warns_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch)

    async def none(pid: str) -> list[dict]:
        return []

    ctx.operaton.history_activities = none
    out = asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "rent", 5))
    assert (out.routing, out.already_ran, out.warning) == (True, [], None)


def test_a_value_failing_its_rules_is_422_at_value(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch)
    for bad in (-5, "lots", None):
        with pytest.raises(UnprocessableContent) as refused:
            run(ctx, "rent", bad)
        assert refused.value.status == 422
        assert [e.path for e in refused.value.errors] == ["/value"]
    with pytest.raises(UnprocessableContent) as same:
        run(ctx, "rent", 120000)
    assert same.value.detail == "No change"
    assert ctx.db.writes == [] and ctx.operaton.calls == []


def test_a_document_or_computed_or_unknown_field_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch)
    with pytest.raises(UnprocessableContent) as doc:
        run(ctx, "photo", {})
    assert doc.value.detail == "Documents are replaced through their slot"
    with pytest.raises(UnprocessableContent):
        run(ctx, "double", 1)
    with pytest.raises(NotFound):
        run(ctx, "nope", 1)
    ctx.db.workflow["fields"]["orphan"] = {"type": "text", "label": "On no form"}
    with pytest.raises(NotFound):
        run(ctx, "orphan", "x")


def test_an_engine_or_write_failure_leaves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # the engine fails after the first instance took its variables: they are put back
    engine = Engine(fail_on=2)
    ctx = world(monkeypatch, engine=engine)
    with pytest.raises(RuntimeError):
        run(ctx, "rent", 12000)
    assert ctx.db.writes == []
    assert engine.vars[("pi-1", "rent")] == 120000 and engine.vars[("pi-1", "double")] == 240000
    # the write fails after the engine took everything
    engine = Engine()
    ctx = world(monkeypatch, engine=engine)
    ctx.db.fail_write = True
    with pytest.raises(RuntimeError):
        run(ctx, "rent", 12000)
    assert all(v in (120000, 240000) for v in engine.vars.values())
    assert engine.vars[("pi-2", "rent")] == 120000
    # a restore that itself fails is logged, not raised over the cause
    engine = Engine()
    ctx = world(monkeypatch, engine=engine)
    ctx.db.fail_write = True
    original = engine.set_variables

    async def flaky(instance: str, values: dict) -> None:
        if values.get("rent") == 120000:
            raise OSError("gone")
        await original(instance, values)

    engine.set_variables = flaky  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="write failed"):
        run(ctx, "rent", 12000)


def test_a_correction_whose_watch_ends_the_case_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#392: the first instance's write fires an exit watch that ends the case; the next instance
    is gone by its turn. That isn't a failure: nothing is put back, and the correction is saved.
    Each instance takes every changed value in one call, so its watch sees them together."""
    engine = Engine()
    ended: set[str] = set()
    original = engine.set_variables

    async def exits(instance: str, values: dict) -> None:
        if instance in ended:
            raise RuntimeError("execution doesn't exist")
        await original(instance, values)
        ended.add("pi-2")  # the watch closed the case: the stage instance went with it

    async def left(query: dict) -> list[dict]:
        return [{"id": i} for i in ("pi-1", "pi-2") if i not in ended]

    engine.set_variables = exits  # type: ignore[method-assign]
    engine.find_instances = left  # type: ignore[method-assign]
    ctx = world(monkeypatch, engine=engine)
    assert run(ctx, "rent", 12000).new == 12000
    assert engine.calls == [("pi-1", {"rent": 12000, "double": 24000})]
    assert ctx.db.writes  # recorded
    assert engine.vars[("pi-1", "rent")] == 12000  # not put back


def test_a_hidden_field_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch, hidden={"rent"}, levels={"bd": 1})
    with pytest.raises(Forbidden) as refused:
        run(ctx, "rent", 1)
    assert refused.value.status == 403 and ctx.db.writes == []
    # an owner sees every field
    assert run(world(monkeypatch, hidden={"rent"}), "rent", 1, kind="owner").new == 1


def test_a_value_query_is_json(monkeypatch: pytest.MonkeyPatch) -> None:
    assert corrections.parse_value('{"a": [1]}') == {"a": [1]}
    with pytest.raises(UnprocessableContent) as refused:
        corrections.parse_value("{nope")
    assert [e.path for e in refused.value.errors] == ["/value"]


def test_the_routes_pass_the_actor_kind_and_a_parsed_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from zm_api import cases_routes, migration

    seen: list[tuple[Any, ...]] = []

    async def fake_preview(*a: Any) -> str:
        seen.append(("preview", *a))
        return "p"

    async def fake_correct(*a: Any) -> str:
        seen.append(("correct", *a))
        return "c"

    monkeypatch.setattr(corrections, "preview", fake_preview)
    monkeypatch.setattr(corrections, "correct", fake_correct)
    ctx: Any = object()
    body = corrections.CorrectionIn(value=3, reason="r")
    owner: Any = SimpleNamespace(owner_id=ASHA)
    cid = uuid.uuid4()

    async def go() -> list[Any]:
        return [
            await cases_routes.preview_correction("MX", "rent", ctx, ASHA, "[1]"),
            await cases_routes.post_correction("MX", "rent", body, ctx, ASHA),
            await migration.get_correction_preview(cid, "MX", "rent", ctx, owner, '"x"'),
            await migration.post_correction(cid, "MX", "rent", body, ctx, owner),
        ]

    assert asyncio.run(go()) == ["p", "c", "p", "c"]
    assert seen == [
        ("preview", ctx, ASHA, "client", "MX", "rent", [1]),
        ("correct", ctx, ASHA, "client", "MX", "rent", body),
        ("preview", ctx, ASHA, "owner", "MX", "rent", "x"),
        ("correct", ctx, ASHA, "owner", "MX", "rent", body),
    ]


class _Rows(list):
    def one(self) -> Any:
        return self[0]

    def all(self) -> list:
        return list(self)

    def one_or_none(self) -> Any:
        return self[0] if self else None

    def scalar_one_or_none(self) -> Any:
        return self[0] if self else None


def case_page(
    monkeypatch: pytest.MonkeyPatch,
    at: datetime,
    *,
    admin: bool = True,
    forms: dict[str, Any] | None = None,
    ui: dict[str, Any] | None = None,
    saved: dict[str, Any] | None = None,
    named_by: str | None = None,
) -> cases.CaseDetail:
    """`cases.get_case` of a corrected, escalated and reassigned case, against a fake database."""

    wf = workflow()
    wf["org"] = {"departments": [{"key": "management", "name": "Management", "levels": [{"n": 1}]}]}
    wf["flows"][0] |= {"name": "Flow", "case_label": "Site", "start": {"form": "s"}}
    for st in wf["flows"][0]["stages"]:
        st["name"] = st["key"]
        for t in tasks.tasks_in(st["tasks"]):
            t["name"] = t["id"]
    fixes = [
        SimpleNamespace(
            field="rent",
            old=1,
            new=2,
            reason="typo",
            by_user=ASHA,
            by_kind="client",
            at=at,
            by_name="Asha",
        ),
        SimpleNamespace(
            field="rent",
            old=2,
            new=3,
            reason="again",
            by_user=ASHA,
            by_kind="owner",
            at=at,
            by_name=None,
        ),
        SimpleNamespace(
            field="secret",
            old=1,
            new=2,
            reason="r",
            by_user=ASHA,
            by_kind="client",
            at=at,
            by_name="Asha",
        ),
    ]
    answers = {
        "is_client_admin": [admin],
        "from app.overwrite_reviews": [],  # issue 644; it reads the corrections too, so first
        "value_corrections": fixes,
        "case_repairs": [],
        "case_statuses": [],
        "case_migrations": [],
        "case_stage_imports": [],
        "case_controls": [],
        "case_escalations": [],
        "e.kind = :k": [],  # issue 558: priorities set by hand
        "from app.events": [  # issue 463: what the SLA escalated by itself
            SimpleNamespace(
                kind="escalated",
                task_key="gone",
                at=at,
                to_group="legal__L2",
                action="handover",
                to_name=None,
                to_user=None,
                deadline="2 days after it was due",
                actor=None,
                by_name=None,
                reason=None,
                label=None,
            ),
            SimpleNamespace(  # issue 506: and what a person handed over
                kind="escalated",
                task_key="gone",
                at=at,
                to_group=None,
                action="handover",
                to_name=None,
                to_user=None,
                deadline=None,
                actor=ASHA,
                by_name="Asha",
                reason="Too big",
                label="CFO",
            ),
            SimpleNamespace(  # issue 516: a deadline that only told someone
                kind="deadline_action",
                task_key="gone",
                at=at,
                to_group=None,
                action=None,
                to_name=None,
                to_user=None,
                told="holders_manager",
                deadline="when it was due",
                actor=None,
                by_name=None,
                reason=None,
                label=None,
            ),
        ],
        "case_broadcasts": [],
        "from app.missing_details d": [],  # #424
        "from app.missing_approvals a": [],  # issue 844
        "from app.task_delegations d": [],  # issue 500
        "from app.deadline_extensions x": [],  # issue 720
        "from app.submissions": [],
        "task_reassignments": [
            SimpleNamespace(
                task_def_key="fill",
                field=field,
                at=at,
                by_user=ASHA,
                reason="cover",
                by_name="Asha",
                from_name="Asha",
                to_name="Bob",
                from_user=ASHA,
                to_user=None,
                to_group=None,
                by_kind="client",
                later=later,
                own=False,
            )
            for field, later in (("owner", True), ("owner", False), ("secret", True))
        ],
        "from app.cases c": [SimpleNamespace(created_by=ASHA, name="Asha")],
        "active and version": [],
        "select distinct on (field)": [],
    }

    class Conn:
        async def execute(self, stmt: Any, params: Any = None) -> _Rows:
            sql = str(stmt)
            if "from app.releases where version" in sql:
                return _Rows(
                    [
                        SimpleNamespace(
                            version=1, workflow=wf, forms=forms or {}, ui=ui or {}, active=True
                        )
                    ]
                )
            return _Rows(next(v for k, v in answers.items() if k in sql))

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield Conn()

    async def noop_tasks(*_: Any, **__: Any) -> list:
        return []

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels={}, roles=frozenset())

    async def by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE}

    async def viewer(*_: Any) -> Any:
        return SimpleNamespace(admits=lambda code: True)

    async def values(conn: Any, ids: Any, fields: Any) -> dict:
        return {CASE.id: {k: v for k, v in (saved or {}).items() if k in fields}}

    async def names(conn: Any, ids: Any) -> dict:
        return {}

    async def no_steps(*_: Any) -> list:
        return []  # test_holders.py

    async def instances(conn: Any, case: Any) -> list[str]:
        return ["pi-1"]

    monkeypatch.setattr(tasks, "list_tasks", noop_tasks)
    monkeypatch.setattr(tasks, "person", person)

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "names_of", names)
    monkeypatch.setattr(cases, "viewer", viewer)
    monkeypatch.setattr(cases, "_latest_values", values)
    monkeypatch.setattr(holders, "lines", no_steps)
    monkeypatch.setattr(cases, "instances", instances)
    monkeypatch.setattr(tasks, "hidden_fields", lambda w, levels: {"secret"})

    async def no_links(conn: Any, case_id: Any) -> tuple[None, list]:
        return None, []  # linked cases (issue 223): none

    monkeypatch.setattr(cases, "case_links", no_links)

    async def no_auto(conn: Any, case_id: Any, workflow: Any) -> tuple[None, None, list]:
        return None, None, []  # started automatically (issue 246): no

    monkeypatch.setattr(cases, "auto_links", no_auto)

    async def no_team(*_: Any, **__: Any) -> None:
        return None  # nobody's lead, and no policy names them (issue 501)

    monkeypatch.setattr(team, "find", no_team)
    ctx: Any = SimpleNamespace(db=Db(), operaton=Engine())
    return asyncio.run(cases.get_case(ctx, ASHA, "MX-0001", named_by))


def test_the_case_detail_carries_can_correct_and_the_corrected_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = datetime(2026, 10, 18, 9, tzinfo=UTC)
    detail = case_page(monkeypatch, at)
    assert detail.can_repair is False
    fixed = [e for e in detail.events if e.kind == "corrected"]
    assert [(e.field, e.label, e.old, e.new, e.reason, e.by_name) for e in fixed] == [
        ("rent", "Rent", 1, 2, "typo", "Asha"),
        ("rent", "Rent", 2, 3, "again", "Owner"),
        ("secret", "secret", None, None, "r", "Asha"),  # hidden from the viewer: no values
    ]
    # issue 499: a line says when the later steps follow too, unless the field is hidden
    moved = [(e.to_name, e.action) for e in detail.events if e.kind == "reassigned"]
    assert moved == [("Bob", "later_steps"), ("Bob", None), (None, None)]
    raised, handed = [e for e in detail.events if e.kind == "escalated"]
    assert (handed.by, handed.by_name, handed.to_name) == (ASHA, "Asha", "CFO")
    assert (handed.action, handed.reason) == ("handover", "Too big")
    assert (raised.at, raised.task, raised.action, raised.by) == (at, "gone", "handover", None)
    assert raised.to_name == "legal · L2"


def test_a_business_code_hidden_from_the_user_opens_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 482: else a link would tell whose code it is."""
    at = datetime(2026, 10, 18, 9, tzinfo=UTC)
    assert case_page(monkeypatch, at, named_by="rent").row.code == "MX-0001"
    with pytest.raises(NotFound):
        case_page(monkeypatch, at, named_by="secret")


def _blocks(*blocks: dict[str, Any]) -> dict[str, Any]:
    page = {"key": "p", "layout": "case", "flow": "f", "regions": {"overview": list(blocks)}}
    return {"pages": [page]}


NAMES_OTHER = {"block": "case_fields", "props": {"sections": ["_other"]}}


@pytest.mark.parametrize(
    ("admin", "ui", "other", "flagged", "told"),
    [
        (False, {}, [], [], False),
        (False, _blocks({"block": "case_fields"}), [], [], False),
        (True, {}, ["rent"], [], True),
        # sent to everyone, for the block that names the section and no other
        (False, _blocks(NAMES_OTHER, {"block": "case_fields"}), ["rent"], ["rent"], True),
    ],
)
def test_a_value_on_no_form_reaches_only_who_may_see_other_details(
    monkeypatch: pytest.MonkeyPatch, admin: bool, ui: dict, other: list, flagged: list, told: bool
) -> None:
    """Issue 476: `rent` is on no form here (a connector wrote it); `name` is on the start form,
    `photo` on a step's. The timeline keeps its corrections' values from the same people."""
    forms = {
        "start:f": _form({"name": {"type": "string", "x-zm-type": "text"}}, []),
        "t1": _form({k: {} for k in ("photo", "owner", "vendor", "double")}, []),
    }
    at = datetime(2026, 10, 18, 9, tzinfo=UTC)
    saved = {"name": "A", "rent": 7}
    detail = case_page(monkeypatch, at, admin=admin, ui=ui, forms=forms, saved=saved)
    cells = [f for s in detail.sections if s.key == "_other" for f in s.fields]
    # `name` is on a form with no layout here: Other details, as before, for everyone
    assert [f["key"] for f in cells if f["key"] != "name"] == other
    assert "name" in {f["key"] for f in cells}
    assert [f["key"] for f in cells if f.get("named_only")] == flagged
    rent = [(e.old, e.new) for e in detail.events if e.kind == "corrected" and e.field == "rent"]
    assert rent == ([(1, 2), (2, 3)] if told else [(None, None), (None, None)])
    assert "rent" not in detail.row.fields


def test_a_value_the_case_page_keeps_back_cant_be_read_by_correcting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview answers for the old value, so who may correct any field but isn't shown this one
    is refused, as for a hidden field."""
    ctx = world(monkeypatch, correct_by=[{"department": "bd", "level": 1}], levels={"bd": 1})
    ctx.db.workflow["fields"]["score"] = {"type": "number", "label": "Score"}

    async def unseen(*_: Any) -> set[str]:
        return {"score"}

    monkeypatch.setattr(field_history, "unseen", unseen)
    with pytest.raises(Forbidden, match="can't see"):
        run(ctx, "score", 1)
    assert run(ctx, "rent", 1).new == 1


def test_a_user_field_goes_through_the_people_check(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch, people={"u-member"})
    for bad in ("u-outsider", ""):  # a non-member; empty, though it assigns a later step
        with pytest.raises(UnprocessableContent) as refused:
            run(ctx, "owner", bad)
        assert [e.path for e in refused.value.errors] == ["/value"]
    assert ctx.db.writes == []
    assert run(ctx, "owner", "u-member").new == "u-member"


def test_a_suspended_instance_gets_the_variable_too(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = Engine()
    run(world(monkeypatch, engine=engine), "rent", 12000)
    assert all("active" not in q for q in engine.queries)


def test_the_case_row_is_locked_and_a_value_changed_meanwhile_is_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch)
    run(ctx, "rent", 12000)
    assert ctx.db.locked  # the case row is locked before the value is re-read
    # another correction landed between the read and the write: roll the engine back
    engine = Engine()
    ctx = world(monkeypatch, engine=engine)
    ctx.db.fresh["rent"] = 99
    with pytest.raises(Conflict) as stale:
        run(ctx, "rent", 12000)
    assert stale.value.status == 409
    assert stale.value.detail == "The value changed meanwhile; reload"
    assert ctx.db.writes == []
    assert engine.vars[("pi-1", "rent")] == engine.vars[("pi-2", "rent")] == 120000
    assert engine.vars[("pi-1", "double")] == 240000


def test_a_formula_reads_what_a_step_saved_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex on #622: the last one saved leaves the computed values right."""
    double = FORMS["start:f"]["schema"]["properties"]["double"]
    monkeypatch.setitem(double, "x-zm-formula", "rent * times")
    ctx = world(monkeypatch)
    ctx.db.values |= {"times": 2}
    ctx.db.fresh["times"] = 3
    run(ctx, "rent", 12000)
    assert {p["f"]: p["v"] for k, p in ctx.db.writes if k == "value"}["double"] == 36000
    assert ctx.operaton.vars[("pi-1", "double")] == 36000


def test_a_field_a_step_is_still_saving_isnt_corrected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 477: the engine took the step, or may have; saved later, its value would replace the
    corrected one. Also one the correction recomputes."""
    for values in ({"rent": 99}, {"double": 5, "name": "B"}):
        engine = Engine()
        ctx = world(monkeypatch, engine=engine)
        ctx.db.on_the_way.append(values)
        with pytest.raises(Conflict, match="still being saved"):
            run(ctx, "rent", 12000)
        assert ctx.db.writes == [] and engine.calls == []
    ctx = world(monkeypatch)
    ctx.db.on_the_way.append({"name": "B"})
    assert run(ctx, "rent", 12000).new == 12000


def test_a_corrected_date_moves_the_wait_timers_that_read_it() -> None:
    """Issue 220 review: a wait the case reached made its timer from the old date."""
    flows = [
        {
            "stages": [
                {"tasks": [{"id": "w1", "name": "W", "wait": {"until": "start"}}]},
                {"tasks": [{"id": "s", "start_case": {"flow": "v"}, "wait": True}]},
                {"tasks": [{"id": "w2", "name": "W", "wait": {"after": "P1D"}}]},
            ]
        }
    ]
    sub = {"setup": {"stages": [{"tasks": [{"id": "w3", "wait": {"until": "start"}}]}]}}
    assert corrections.waits_on(flows, "start") == {"w1"}
    assert corrections.waits_on(sub, "start") == {"w3"}
    moved: list[str] = []
    queries: list[dict] = []

    class Jobs:
        async def find_instances(self, query: dict) -> list[dict]:
            return [{"id": "pi-1"}]

        async def jobs(self, query: dict) -> list[dict]:
            queries.append(query)
            return [{"id": f"job-{query['activityId']}"}]

        async def recalculate_due(self, job_id: str) -> None:
            moved.append(job_id)

    ctx: Any = SimpleNamespace(operaton=Jobs())
    asyncio.run(corrections._move_waits(ctx, {"flows": flows, "subflows": sub}, "start", "MX-1"))
    assert moved == ["job-w1", "job-w3"]
    assert queries[0] == {"processInstanceId": "pi-1", "activityId": "w1", "timers": "true"}
    asyncio.run(corrections._move_waits(ctx, {"flows": flows}, "rent", "MX-1"))
    assert moved == ["job-w1", "job-w3"]  # no wait reads rent


def test_a_corrected_pick_is_checked_against_its_source_as_at_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S3-56 review: a correction runs `lookups.apply` like a submit: a pick the source doesn't
    offer is 422 at `value`, a forged label is replaced by the source's, and no fills are copied
    (a correction changes one field)."""
    calls: list[tuple[Any, ...]] = []

    async def apply(ctx: Any, wf: Any, props: Any, values: Any, case_id: Any = None) -> Any:
        calls.append((set(props), values, case_id))
        if values["vendor"]["id"] != "v1":
            raise FormInvalid([FieldError(path="/vendor", message="Pick one from the list")])
        return {"vendor": {"source": "list:vendors", "id": "v1", "label": "Acme"}}

    monkeypatch.setattr(lookups, "apply", apply)
    ctx = world(monkeypatch)
    with pytest.raises(UnprocessableContent) as refused:
        run(ctx, "vendor", {"id": "v9", "label": "anything"})
    assert [(e.path, e.message) for e in refused.value.errors] == [
        ("/value", "Pick one from the list")
    ]
    assert ctx.db.writes == []
    out = run(ctx, "vendor", {"id": "v1", "label": "forged"})
    assert out.new == {"source": "list:vendors", "id": "v1", "label": "Acme"}
    assert calls[-1] == ({"vendor"}, {"vendor": {"id": "v1", "label": "forged"}}, CASE.id)
    assert {p["f"] for k, p in ctx.db.writes[1:]} == {"vendor"}  # `name`, its fill, untouched


def test_a_correction_is_held_to_the_cases_other_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 480: the limit's field is another step's."""
    ctx = world(monkeypatch)
    ctx.db.values["cap"] = 240000
    rent = {"type": "number", "x-zm-type": "number", "x-zm-validate": {"max": {"field": "cap"}}}
    monkeypatch.setitem(FORMS["start:f"]["schema"]["properties"], "rent", rent)
    with pytest.raises(UnprocessableContent) as refused:
        run(ctx, "rent", 240001)
    assert [(e.path, e.message) for e in refused.value.errors] == [("/value", "At most 240000")]
    assert ctx.db.writes == []


def _limited(monkeypatch: pytest.MonkeyPatch, **formulas: str) -> Any:
    """`amount` (10) held to `due`, one of the computed fields that follow it."""
    fields = {
        "amount": {
            "type": "number",
            "x-zm-type": "number",
            "x-zm-validate": {"max": {"field": "due"}},
        },
        **{
            k: {"type": "number", "x-zm-type": "computed", "x-zm-formula": f}
            for k, f in formulas.items()
        },
    }
    for k, p in fields.items():
        monkeypatch.setitem(FORMS["start:f"]["schema"]["properties"], k, p)
    ctx = world(monkeypatch)
    ctx.db.workflow["fields"] |= {
        k: {"type": p["x-zm-type"], "label": k} for k, p in fields.items()
    }
    ctx.db.values |= {"amount": 10, **formulas_of(10, formulas)}
    return ctx


def formulas_of(amount: int, formulas: dict[str, str]) -> dict[str, Any]:
    paid = amount * 2 if "paid" in formulas else amount
    return {"due": 100 - paid} | ({"paid": paid} if "paid" in formulas else {})


@pytest.mark.parametrize(
    ("formulas", "fits", "over", "most"),
    [
        ({"due": "100 - amount"}, 40, 60, 40),
        ({"due": "100 - paid", "paid": "amount * 2"}, 30, 40, 20),  # through another one
    ],
)
def test_a_correction_is_held_to_a_limit_that_moves_with_it(
    monkeypatch: pytest.MonkeyPatch, formulas: dict[str, str], fits: int, over: int, most: int
) -> None:
    """Greptile on #622: the limit is what it is once the correction is saved; the preview and
    the save say the same."""
    ctx = _limited(monkeypatch, **formulas)

    def preview(value: Any) -> Any:
        return asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "amount", value))

    for ask in (preview, lambda v: run(ctx, "amount", v)):
        with pytest.raises(UnprocessableContent) as refused:
            ask(over)
        assert [(e.path, e.message) for e in refused.value.errors] == [
            ("/value", f"At most {most}")
        ]
        with pytest.raises(UnprocessableContent) as refused:
            ask("lots")
        assert [e.path for e in refused.value.errors] == ["/value"]
        assert ctx.db.writes == []
        ask(fits)
    assert {p["f"]: p["v"] for k, p in ctx.db.writes if k == "value"} == {
        "amount": fits,
        **formulas_of(fits, formulas),
    }


def test_a_limit_the_correction_doesnt_move_isnt_its_matter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another field's own limit, over already, doesn't refuse the correction of this one."""
    ctx = _limited(monkeypatch, due="100 - amount")
    ctx.db.values["amount"] = 90  # over what is due since before the limit was there
    assert run(ctx, "rent", 12000).new == 12000


def test_correcting_a_list_moves_the_total_a_rule_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """#214: a `{sum}` rule's variable follows the list; the list itself stays here."""
    ctx = world(monkeypatch)
    ctx.db.workflow["fields"]["capex"] = {"type": "line_items", "label": "Capex"}
    step = ctx.db.workflow["flows"][0]["stages"][0]["tasks"][0]
    step["skip_if"] = {"sum": "capex", "op": "gt", "value": 5}
    row = {"type": "array", "x-zm-type": "line_items", "items": {"type": "object"}}
    monkeypatch.setitem(FORMS["t1"]["schema"]["properties"], "capex", row)
    monkeypatch.setattr(corrections, "_routing_names", lambda _: {"rent", "capex_sum"})
    rows = [{"label": "a", "amount": 2}, {"label": "b", "amount": 3}]
    seen = asyncio.run(corrections.preview(ctx, ASHA, "client", "MX-0001", "capex", rows))
    assert (seen.routing, seen.already_ran) == (True, ["Legal"])
    run(ctx, "capex", rows)
    assert ctx.operaton.calls == [("pi-1", {"capex_sum": 5}), ("pi-2", {"capex_sum": 5})]
