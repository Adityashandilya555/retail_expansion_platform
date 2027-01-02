"""#424 without the stack: which fields a moved site is asked for, of whom, and what they block."""

import asyncio
import copy
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import (
    corrections,
    migration,
    missing_approvals,
    notifications,
    recheck,
    releases,
    tasks,
    unreachable,
)
from zm_api import missing_details as md
from zm_api.errors import Conflict, FormInvalid

from .conftest import lock_free
from .test_delegation_unit import Db

ASHA, BOB = uuid.UUID(int=1), uuid.UUID(int=2)
T0 = datetime(2026, 12, 7, 9, tzinfo=UTC)  # a Monday


def task(tid: str, name: str, performer: dict[str, Any]) -> dict[str, Any]:
    return {"id": tid, "name": name, "performer": performer, "form": tid}


WF: dict[str, Any] = {
    "org": {
        "departments": [
            {"key": "bd", "name": "BD", "levels": [{"n": 1}, {"n": 2}]},
            {"key": "legal", "name": "Legal", "levels": [{"n": 1}, {"n": 2}]},
        ],
        "roles": [{"key": "store_manager", "name": "Store manager"}],
    },
    "fields": {
        "site_name": {"type": "text", "label": "Site name", "required": True},
        "rent": {"type": "number", "label": "Rent", "required": True},
        "fire_noc": {"type": "text", "label": "Fire NOC number", "required": True},
        "gst": {
            "type": "text",
            "label": "GST number",
            "required": True,
            "required_from_version": 2,
        },
        "manager": {"type": "user", "label": "Manager"},
    },
    "flows": [
        {
            "key": "site",
            "name": "Site",
            "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
            "stages": [
                {
                    "key": "intake",
                    "name": "Intake",
                    "department": "bd",
                    "tasks": [task("survey", "Survey", {"department": "bd", "level": 1})],
                },
                {
                    "key": "legal",
                    "name": "Legal",
                    "department": "legal",
                    "tasks": [
                        task("legal_check", "Legal check", {"department": "legal", "level": 1})
                    ],
                },
                {
                    "key": "launch",
                    "name": "Launch",
                    "department": "bd",
                    "run_if": {"field": "fire_noc", "op": "is_set"},
                    "tasks": [
                        task("go_live", "Go live", {"role": "store_manager"}),
                        task("hand_over", "Hand over", {"from_field": "manager"}),
                    ],
                },
            ],
        }
    ],
}


def form(*fields: str, required: tuple[str, ...] = ()) -> dict[str, Any]:
    layout = [{"key": "s", "title": "S", "rows": [[{"field": f}] for f in fields]}]
    props = {f: {"type": "string", "title": f} for f in fields}
    return {
        "schema": {"type": "object", "properties": props, "required": list(required)},
        "layout": layout,
    }


FORMS = {
    "start:site": form("site_name", required=("site_name",)),
    "survey": form("rent", required=("rent",)),
    "legal_check": form("fire_noc", "gst", required=("fire_noc", "gst")),
    "go_live": form("rent"),
}
HAS = {"site_name": "MX-1", "rent": 10}


# --- which fields, of which step ---------------------------------------------------------------


def test_a_site_past_legal_is_asked_for_fire_noc_and_not_for_a_new_sites_only_field() -> None:
    """AC1, AC4: Fire NOC binds running sites; GST is required from v2 on, so a v1 site isn't
    asked for it."""
    at = md.places(WF, FORMS, "site", 1, HAS)
    assert at == {"fire_noc": [("legal_check", "legal")]}
    assert md.wanted(at, {"survey", "legal_check"}, set()) == {"legal_check": ["fire_noc"]}
    # a site started on v2 is bound by GST too
    assert md.places(WF, FORMS, "site", 2, HAS)["gst"] == [("legal_check", "legal")]


def test_the_button_of_a_step_behind_the_site_is_not_a_detail_to_ask_for() -> None:
    """A form requires its `<step>_outcome` too: which button was pressed, not a field."""
    forms = {**FORMS, "survey": form("rent", "survey_outcome", required=("rent", "survey_outcome"))}
    assert "survey_outcome" not in md.places(WF, forms, "site", 1, HAS)
    # requests opened before this: the button is left out, and one with nothing else isn't listed
    assert "array_remove(d.fields, d.step || '_outcome') as fields" in md._OPEN
    assert "d.fields <> array[d.step || '_outcome']" in md.ASKS


def test_a_field_whose_step_is_still_ahead_is_left_to_its_form() -> None:
    """AC5: Legal is ahead of the site: its form asks, no request."""
    at = md.places(WF, FORMS, "site", 1, HAS)
    assert md.wanted(at, {"survey"}, {"intake"}) == {}
    assert md.to_read(at, {"survey"}) == {"legal"}  # the one mark that tells


def test_skipped_steps_finished_stages_and_the_start_form_are_behind() -> None:
    at = md.places(WF, FORMS, "site", 1, HAS)
    assert md.wanted(at, {"legal_check"}, set()) == {"legal_check": ["fire_noc"]}  # skipped
    assert md.wanted(at, set(), {"legal"}) == {"legal_check": ["fire_noc"]}  # finished stage
    start = md.places(WF, FORMS, "site", 1, {"rent": 1, "fire_noc": "N-1"})
    assert md.wanted(start, set(), set()) == {"start": ["site_name"]}


def test_a_field_another_form_ahead_also_requires_is_asked_there() -> None:
    forms = copy.deepcopy(FORMS)
    forms["go_live"] = form("fire_noc", required=("fire_noc",))
    at = md.places(WF, forms, "site", 1, HAS)
    assert at["fire_noc"] == [("legal_check", "legal"), ("go_live", "launch")]
    assert md.wanted(at, {"survey", "legal_check"}, {"intake", "legal"}) == {}


def test_a_field_its_forms_rule_hides_for_the_case_is_not_asked() -> None:
    forms = copy.deepcopy(FORMS)
    rule = {"field": "rent", "op": "gt", "value": 100}
    forms["legal_check"]["schema"]["properties"]["fire_noc"]["x-zm-visible-if"] = rule
    assert md.places(WF, forms, "site", 1, HAS) == {}  # rent 10: Fire NOC isn't shown


def test_the_form_asks_only_the_missing_fields_all_required_without_rules() -> None:
    found = copy.deepcopy(FORMS["legal_check"])
    found["schema"]["properties"]["fire_noc"]["x-zm-visible-if"] = {"field": "rent", "op": "is_set"}
    found["layout"][0]["visible_if"] = {"field": "rent", "op": "is_set"}
    cut = md.restricted(found, ["fire_noc"])
    assert list(cut["schema"]["properties"]) == ["fire_noc"]
    assert cut["schema"]["required"] == ["fire_noc"]
    assert "x-zm-visible-if" not in cut["schema"]["properties"]["fire_noc"]
    assert cut["layout"] == [{"key": "s", "title": "S", "rows": [[{"field": "fire_noc"}]]}]


# --- who is asked ------------------------------------------------------------------------------


def test_the_live_releases_performer_is_asked() -> None:
    """AC7: once Legal's step moves to L2 in a later release, L2 is asked, the request unchanged."""
    assert md.asked(WF, "site", "legal_check", {}, ASHA, None) == md.Asked(
        groups=frozenset({"legal__L1"})
    )
    later = copy.deepcopy(WF)
    later["flows"][0]["stages"][1]["tasks"][0]["performer"] = {"department": "legal", "level": 2}
    assert md.asked(later, "site", "legal_check", {}, ASHA, None).groups == {"legal__L2"}


def test_the_start_form_asks_the_initiator_a_role_its_holders_and_a_field_its_person() -> None:
    assert md.asked(WF, "site", "start", {}, ASHA, None) == md.Asked(users=frozenset({str(ASHA)}))
    assert md.asked(WF, "site", "go_live", {}, ASHA, None).groups == {"role__store_manager"}
    values = {"manager": str(BOB)}
    assert md.asked(WF, "site", "hand_over", values, ASHA, None).users == {str(BOB)}
    # given to someone: only them; a step the live release dropped: nobody
    assert md.asked(WF, "site", "legal_check", {}, ASHA, BOB) == md.Asked(
        users=frozenset({str(BOB)})
    )
    assert md.asked(WF, "site", "gone", {}, ASHA, None) == md.Asked()


# --- opening -----------------------------------------------------------------------------------


def records(**by_case: recheck.CaseRecords) -> Any:
    async def found(conn: Any, ids: list[uuid.UUID]) -> dict[uuid.UUID, recheck.CaseRecords]:
        return {i: by_case.get(str(i), recheck.CaseRecords()) for i in ids}

    return found


def test_the_move_opens_one_request_per_step_with_an_event_for_the_people_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id, request = uuid.uuid4(), uuid.uuid4()
    done = recheck.CaseRecords(values=dict(HAS), done={"survey": [T0], "legal_check": [T0]})
    monkeypatch.setattr(recheck, "records", records(**{str(case_id): done}))
    emitted: list[tuple[Any, ...]] = []

    async def emit(conn: Any, kind: str, case: Any, dedupe: str, **kw: Any) -> bool:
        emitted.append((kind, case, dedupe, kw["payload"]))
        return True

    monkeypatch.setattr(notifications, "emit", emit)
    release = SimpleNamespace(version=2, workflow=WF, forms=FORMS)
    moved = md.Moved(case_id, "MX-1", "site", 1, "pi-1")

    class Engine:
        async def variable(self, instance: str, name: str) -> Any:
            raise AssertionError("nothing to read: Legal was submitted")

    ctx: Any = SimpleNamespace(db=Db(), operaton=Engine())
    found = asyncio.run(md.to_open(ctx, release, [moved], {}))  # type: ignore[arg-type]
    assert [(n.step, n.fields) for n in found] == [("legal_check", ["fire_noc"])]

    db = Db({"insert into app.missing_details": [request], "from app.cases": [(case_id, ASHA)]})

    async def opened() -> int:
        async with db.begin() as conn:
            return await md.open_requests(conn, release, found)  # type: ignore[arg-type]

    assert asyncio.run(opened()) == 1
    [(params)] = db.ran("insert into app.missing_details")
    assert (params["s"], params["fields"], params["v"]) == ("legal_check", ["fire_noc"], 2)
    assert emitted == [
        (
            md.OPENED,
            case_id,
            f"{md.OPENED}:{request}",
            {
                "id": str(request),
                "fields": ["Fire NOC number"],
                "groups": ["legal__L1"],
                "users": [],
            },
        )
    ]


def test_a_stage_the_site_finished_is_read_from_its_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """Legal was never submitted (skipped by its rule) but its stage is done: asked."""
    case_id = uuid.uuid4()
    rec = recheck.CaseRecords(values=dict(HAS), done={"survey": [T0]})
    monkeypatch.setattr(recheck, "records", records(**{str(case_id): rec}))
    reads: list[str] = []

    class Engine:
        async def variable(self, instance: str, name: str) -> Any:
            reads.append(name)
            return "done"

    ctx: Any = SimpleNamespace(db=Db(), operaton=Engine())
    release = SimpleNamespace(version=2, workflow=WF, forms=FORMS)
    found = asyncio.run(md.to_open(ctx, release, [md.Moved(case_id, "MX-1", "site", 1, "pi")], {}))  # type: ignore[arg-type]
    assert [(n.step, n.fields) for n in found] == [("legal_check", ["fire_noc"])]
    assert reads == ["m_legal"]


def test_the_impact_note_says_how_the_field_is_asked() -> None:
    old = {"fire_noc": {"label": "Fire NOC number"}, "rent": {"label": "Rent"}}
    new = {
        "fire_noc": {"label": "Fire NOC number", "required": True},
        "rent": {"label": "Rent", "required": True},
    }
    assert migration._required_notes(old, new, 1, set(), ["fire_noc"]) == [
        "Fire NOC number is now required: asked as missing details after the move",
        "Rent is now required: it is asked on its next form",
    ]


# --- blocking ----------------------------------------------------------------------------------


def blocked(monkeypatch: pytest.MonkeyPatch, finished: set[str], fields: list[str]) -> Any:
    row = SimpleNamespace(
        step="legal_check", fields=fields, flow="site", created_by=ASHA, assignee=None
    )

    async def rows(conn: Any, where: str, params: Any) -> list[Any]:
        return [row]

    async def done_stages(ctx: Any, case: Any, flow: Any) -> set[str]:
        return finished

    async def active(conn: Any) -> Any:
        return SimpleNamespace(workflow=WF)

    async def names(conn: Any, ids: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(md, "_rows", rows)
    monkeypatch.setattr(corrections, "_done_stages", done_stages)
    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(recheck, "records", records())
    monkeypatch.setattr(md, "_names", names)
    case = SimpleNamespace(id=uuid.uuid4(), flow="site")
    return asyncio.run(md.refuse_if_missing(SimpleNamespace(db=Db()), case, WF))  # type: ignore[arg-type]


def rated(monkeypatch: pytest.MonkeyPatch, case_id: uuid.UUID, workflow: Any) -> None:
    """The case MX-1 on release 1, whose workflow this is."""
    case = tasks.Case(case_id, "MX-1", "site", 1, "pi-1", T0)

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return {"MX-1": case}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {1: workflow}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)


def test_only_the_people_asked_see_the_request_in_their_inbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1: Legal L1 sees "Missing details · Fire NOC number" for the site, and nobody else; one
    given to a person is theirs alone, and a filled or waived one is in no inbox (`_rows` reads
    only open ones)."""
    case_id = uuid.uuid4()
    row = SimpleNamespace(
        id=uuid.uuid4(),
        case_id=case_id,
        flow="site",
        step="legal_check",
        fields=["fire_noc"],
        release_version=2,
        created_at=T0,
        code="MX-1",
        created_by=ASHA,
        assignee=None,
    )
    seen: list[str] = []

    async def rows(conn: Any, where: str, params: Any) -> list[Any]:
        seen.append(where)
        return [row]

    async def active(conn: Any) -> Any:
        return SimpleNamespace(workflow=WF)

    monkeypatch.setattr(md, "_rows", rows)
    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(recheck, "records", records())
    # issue 558: urgent by its own release; the live one has no priority
    own = {**WF, "flows": [{**f, "priority": {"level": "urgent"}} for f in WF["flows"]]}
    rated(monkeypatch, case_id, own)
    ctx: Any = SimpleNamespace(db=Db())
    [item] = asyncio.run(md.items(ctx, ["legal__L1"], []))
    assert item.priority == 100

    def inbox(groups: list[str], users: list[str]) -> list[str]:
        found = asyncio.run(md.items(ctx, groups, users))
        return [f"{i.kind} {i.case_code} {i.name}" for i in found]

    assert inbox(["legal__L1"], [str(BOB)]) == ["missing_details MX-1 Fire NOC number"]
    assert inbox(["bd__L1", "legal__L2"], [str(ASHA)]) == []  # not Legal L1, not asked by name
    assert seen[0] == md.LISTED
    asyncio.run(md.items(ctx, ["legal__L1"], [], "site", "MX-1"))  # one site's: read alone (718)
    assert seen[-1] == f"{md.LISTED} and d.flow = :flow and c.code = :case"
    row.assignee = BOB  # given to Bob: his alone
    assert inbox(["legal__L1"], [str(ASHA)]) == []
    assert inbox([], [str(BOB)]) == ["missing_details MX-1 Fire NOC number"]


def test_a_request_a_rule_ahead_reads_holds_the_sites_other_submits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3: Launch's run_if reads Fire NOC and Launch hasn't run: 409, naming field and people."""
    with pytest.raises(Conflict) as e:
        blocked(monkeypatch, {"intake", "legal"}, ["fire_noc"])
    assert (
        e.value.detail == "Fill in the missing details first: Fire NOC number (asked of Legal · L1)"
    )
    # the rule already ran, or no rule reads the field: nothing waits
    assert blocked(monkeypatch, {"intake", "legal", "launch"}, ["fire_noc"]) is None
    assert blocked(monkeypatch, set(), ["gst"]) is None


# --- the client admin's list -------------------------------------------------------------------


def test_working_days_skip_the_weekly_off_and_holidays() -> None:
    monday = date(2026, 12, 7)
    assert md.working_days(monday, monday + timedelta(days=7), {6}, {date(2026, 12, 10)}) == 5
    assert md.working_days(monday, monday, {6}, set()) == 0


def test_the_admin_sees_requests_nobody_can_fill_and_late_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC6: Legal L1 has nobody active: listed at once. BD L1 has Asha: listed only after five
    working days."""
    case_id = uuid.uuid4()

    def row(step: str, fields: list[str], created: datetime) -> Any:
        return SimpleNamespace(
            id=uuid.uuid4(),
            case_id=case_id,
            flow="site",
            step=step,
            fields=fields,
            release_version=2,
            status="open",
            assignee=None,
            reason=None,
            created_at=created,
            created_by=ASHA,
            code="MX-1",
        )

    nobody = row("legal_check", ["fire_noc"], T0)
    late = row("survey", ["rent"], T0 - timedelta(days=9))
    fresh = row("survey", ["rent"], T0 - timedelta(days=1))

    async def rows(conn: Any, where: str, params: Any) -> list[Any]:
        return [late, nobody, fresh]

    async def active(conn: Any) -> Any:
        return SimpleNamespace(workflow=WF, forms=FORMS)

    async def held(conn: Any) -> Any:
        return {"bd__L1"}, {str(ASHA)}, set()

    async def names(conn: Any, ids: Any) -> dict[str, str]:
        return {str(ASHA): "Asha"}

    monkeypatch.setattr(md, "_rows", rows)
    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(recheck, "records", records())
    monkeypatch.setattr(unreachable, "held", held)
    monkeypatch.setattr(md, "_names", names)
    found = asyncio.run(md.attention(SimpleNamespace(db=Db()), now=T0))  # type: ignore[arg-type]
    assert [(a.request.id, a.why, a.request.asked) for a in found] == [
        (nobody.id, "nobody", None),
        (late.id, "late", "BD · L1"),
    ]
    assert found[1].working_days == 7  # nine days back, two Sundays off
    assert found[0].request.form.form_schema["required"] == ["fire_noc"]


# --- filling in, waiving, giving ---------------------------------------------------------------


class Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def __iter__(self) -> Any:
        return iter(self.rows)

    def one(self) -> Any:
        return self.rows[0]

    scalar_one = one

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

    one_or_none = scalar_one_or_none

    def all(self) -> list[Any]:
        return self.rows


class Store(Db):
    """`Db` whose answers also take `.one()` and `.scalar_one()`."""

    def __init__(self, answers: dict[str, list[Any]]) -> None:
        held = {"select archived_at from app.cases": [SimpleNamespace(archived_at=None)]}
        super().__init__(answers | held)
        store = self

        class Conn:
            async def execute(self, sql: Any, params: Any = None) -> Rows:
                said = " ".join(str(sql).split())
                store.log.append((said, params))
                return Rows(next((r for k, r in store.answers.items() if k in said), []))

        self.conn = Conn()

    def connect(self) -> Any:  # type: ignore[override]
        return self._ctx()

    begin = connect

    def _ctx(self) -> Any:
        conn = self.conn

        class Ctx:
            async def __aenter__(self) -> Any:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        return Ctx()


def request(status: str = "open") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        case_id=uuid.uuid4(),
        code="MX-1",
        flow="site",
        step="legal_check",
        fields=["fire_noc"],
        status=status,
        created_by=ASHA,
        assignee=None,
    )


def loaded(monkeypatch: pytest.MonkeyPatch, row: Any) -> list[bool]:
    """`_load` answering `row`; returns the `admin_only` flags it was asked with."""
    flags: list[bool] = []

    async def load(ctx: Any, uid: Any, md_id: Any, *, admin_only: bool = False) -> Any:
        flags.append(admin_only)
        form = md.restricted(FORMS["legal_check"], row.fields)
        live = SimpleNamespace(workflow=WF)
        return md._Found(row, live, dict(HAS), form, md.Asked(groups=frozenset({"legal__L1"})))  # type: ignore[arg-type]

    monkeypatch.setattr(md, "_load", load)
    return flags


def filling(monkeypatch: pytest.MonkeyPatch, row: Any, status: str = "open") -> Any:
    loaded(monkeypatch, row)
    lock_free(monkeypatch)
    case = SimpleNamespace(
        id=row.case_id, started_version=2, release_version=2, flow="site", archived_at=None
    )

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return {"MX-1": case}

    async def nobody(*_: Any) -> dict[str, Any]:
        return {}

    sent: list[dict[str, Any]] = []

    async def send(ctx: Any, code: str, values: Any, done: Any) -> None:
        sent.append(dict(values))
        done.changed.append(("pi", "fire_noc", None))

    undone: list[Any] = []

    async def undo(ctx: Any, done: Any) -> None:
        undone.extend(done.changed)

    emitted: list[tuple[str, Any]] = []

    async def emit(conn: Any, kind: str, case_id: Any, dedupe: str, **kw: Any) -> bool:
        emitted.append((kind, kw.get("actor")))
        return True

    monkeypatch.setattr(md.tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(md.tasks, "people_for", nobody)
    monkeypatch.setattr(corrections, "_send", send)
    monkeypatch.setattr(corrections, "_undo", undo)
    monkeypatch.setattr(notifications, "emit", emit)
    routing = {"legal_check": ["fire_noc"]}
    release = SimpleNamespace(workflow=WF, forms=FORMS, routing_vars=routing)
    db = Store(
        {
            "select workflow, routing_vars, forms from app.releases": [release],
            "select status from app.missing_details": [status],
        }
    )
    return SimpleNamespace(
        db=db, sent=sent, undone=undone, emitted=emitted, ctx=SimpleNamespace(db=db)
    )


def test_filling_it_in_sets_the_routing_value_writes_the_value_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2: the value lands on the case, credited to the request (and so to whoever filled it)."""
    row = request()
    f = filling(monkeypatch, row)
    asyncio.run(md.submit(f.ctx, ASHA, row.id, {"fire_noc": "N-1"}))
    assert f.sent == [{"fire_noc": "N-1"}]
    [values] = f.db.ran("insert into app.case_values")
    assert (values["f"], values["v"], values["m"], values["r"]) == ("fire_noc", "N-1", row.id, 2)
    [closed] = f.db.ran("set status = 'done'")
    assert closed == {"id": row.id, "u": ASHA}
    assert f.emitted == [(md.DONE, ASHA)]


def test_a_missing_detail_is_held_to_the_cases_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 480: the limit's field is on another step's form."""
    props = FORMS["legal_check"]["schema"]["properties"]
    limited = {"type": "number", "x-zm-type": "number", "x-zm-validate": {"max": {"field": "rent"}}}
    monkeypatch.setitem(props, "fire_noc", limited)
    row = request()
    f = filling(monkeypatch, row)

    async def latest(*_: Any) -> dict[str, Any]:
        return {"rent": 10}

    monkeypatch.setattr(md.tasks, "latest_values", latest)
    with pytest.raises(FormInvalid) as e:
        asyncio.run(md.submit(f.ctx, ASHA, row.id, {"fire_noc": 11}))
    assert [(x.path, x.message) for x in e.value.errors] == [("/fire_noc", "At most 10")]
    asyncio.run(md.submit(f.ctx, ASHA, row.id, {"fire_noc": 10}))
    assert f.sent == [{"fire_noc": 10}]


def test_the_case_is_held_before_its_values_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex on #622: a step saved meanwhile would leave a computed value of the old ones."""
    row = request()
    f = filling(monkeypatch, row)

    async def follow(conn: Any, case: Any, key: str, values: Any, *_: Any) -> Any:
        assert f.db.ran("from app.cases where id = :c for no key update")
        return {**values, "due": 5}

    monkeypatch.setattr(md.tasks, "follow", follow)
    asyncio.run(md.submit(f.ctx, ASHA, row.id, {"fire_noc": "N-1"}))
    saved = {v["f"]: v["v"] for v in f.db.ran("insert into app.case_values")}
    assert saved == {"fire_noc": "N-1", "due": 5}


def test_the_form_is_given_what_its_limits_read_but_nothing_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile and Codex on #622: the page says a limit before it is sent, as a task's form."""
    props = FORMS["legal_check"]["schema"]["properties"]
    limits = {"min": {"field": "site_name"}, "max": {"field": "rent"}}
    limited = {"type": "number", "x-zm-type": "number", "x-zm-validate": limits}
    monkeypatch.setitem(props, "fire_noc", limited)
    row = request()
    row.reason, row.created_at, row.release_version = None, T0, 2
    f = filling(monkeypatch, row)

    async def names(conn: Any, ids: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(md, "_names", names)
    load = md._load

    def given(**case: Any) -> dict[str, Any]:
        async def found(*a: Any, **k: Any) -> Any:
            return replace(await load(*a, **k), values=case, unsure=frozenset({"site_name"}))

        monkeypatch.setattr(md, "_load", found)
        return asyncio.run(md.view(f.ctx, ASHA, row.id)).given

    assert given(rent=10, site_name="Hidden", city="Not read") == {"rent": 10}
    assert given(city="Not read") == {}


def test_a_locked_field_takes_the_other_fields_value_whatever_was_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile on #619: as an ordinary submit does; the form shows it filled and read-only."""
    row = request()
    row.reason, row.created_at, row.release_version = None, T0, 2
    noc = FORMS["legal_check"]["schema"]["properties"]["fire_noc"]
    monkeypatch.setitem(noc, "x-zm-default-from", {"field": "site_name", "edit": "locked"})
    f = filling(monkeypatch, row)

    async def names(conn: Any, ids: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(md, "_names", names)

    def shown() -> tuple[Any, bool]:
        out = asyncio.run(md.view(f.ctx, ASHA, row.id))
        return out.prefill, out.form.form_schema["properties"]["fire_noc"].get("readOnly", False)

    assert shown() == ({"fire_noc": "MX-1"}, True)
    for sent in ({"fire_noc": "Mine"}, {}):
        f.db.log.clear()
        asyncio.run(md.submit(f.ctx, ASHA, row.id, sent))
        [values] = f.db.ran("insert into app.case_values")
        assert (values["f"], values["v"]) == ("fire_noc", "MX-1")
    assert f.sent == [{"fire_noc": "MX-1"}] * 2  # the engine's too
    # one that may be changed opens filled, and what was sent is taken
    noc["x-zm-default-from"]["edit"] = "editable"
    assert shown() == ({"fire_noc": "MX-1"}, False)
    f.db.log.clear()
    asyncio.run(md.submit(f.ctx, ASHA, row.id, {"fire_noc": "Mine"}))
    assert f.db.ran("insert into app.case_values")[0]["v"] == "Mine"


def test_a_value_its_form_refuses_or_a_closed_request_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = request()
    f = filling(monkeypatch, row)
    with pytest.raises(FormInvalid):  # 422 at the field
        asyncio.run(md.submit(f.ctx, ASHA, row.id, {}))
    assert f.sent == [] and f.db.ran("insert") == []
    done = request("done")
    f = filling(monkeypatch, done)
    with pytest.raises(Conflict, match="Already filled in"):
        asyncio.run(md.submit(f.ctx, ASHA, done.id, {"fire_noc": "N-1"}))
    # filled in by someone else meanwhile: seen under the row lock, before the engine is touched
    raced = request()
    f = filling(monkeypatch, raced, status="done")
    with pytest.raises(Conflict):
        asyncio.run(md.submit(f.ctx, ASHA, raced.id, {"fire_noc": "N-1"}))
    assert f.sent == [] and f.db.ran("insert into app.case_values") == []
    # a step that fills it too is still being saved (issue 477)
    under_way = request()
    f = filling(monkeypatch, under_way)
    f.db.answers["select status, values from app.submissions"] = [
        SimpleNamespace(status="pending", values={"fire_noc": "N-2"})
    ]
    with pytest.raises(Conflict, match="still being saved"):
        asyncio.run(md.submit(f.ctx, ASHA, under_way.id, {"fire_noc": "N-1"}))
    assert f.sent == [] and f.db.ran("insert into app.case_values") == []


def test_waiving_is_the_admins_with_a_reason_and_only_while_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = request()
    flags = loaded(monkeypatch, row)
    went_on: list[Any] = []

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return dict.fromkeys(codes, "the case")

    async def after(ctx: Any, case: Any) -> None:
        went_on.append(case)

    monkeypatch.setattr(md.tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(missing_approvals, "after", after)
    db = Store({"set status = 'waived'": ["waived"]})
    asyncio.run(md.waive(SimpleNamespace(db=db), ASHA, row.id, "No NOC needed here"))  # type: ignore[arg-type]
    assert flags == [True]
    [waived] = db.ran("set status = 'waived'")
    assert (waived["r"], waived["u"]) == ("No NOC needed here", ASHA)
    assert went_on == ["the case"]  # issue 844: an approval it waits for may not need it now
    with pytest.raises(Conflict):
        asyncio.run(md.waive(SimpleNamespace(db=Store({})), ASHA, row.id, "again"))  # type: ignore[arg-type]


def test_giving_it_asks_one_active_person_and_tells_them(monkeypatch: pytest.MonkeyPatch) -> None:
    row = request()
    flags = loaded(monkeypatch, row)
    emitted: list[Any] = []

    async def emit(conn: Any, kind: str, case_id: Any, dedupe: str, **kw: Any) -> bool:
        emitted.append((kind, dedupe, kw["payload"]["users"]))
        return True

    monkeypatch.setattr(notifications, "emit", emit)
    db = Store({"select status = 'active'": [True], "set assignee": [row.case_id]})
    asyncio.run(md.give(SimpleNamespace(db=db), ASHA, row.id, BOB))  # type: ignore[arg-type]
    assert flags == [True]
    assert emitted == [(md.OPENED, f"{md.OPENED}:{row.id}:{BOB}", [str(BOB)])]
    with pytest.raises(md.UnprocessableContent):
        asyncio.run(
            md.give(
                SimpleNamespace(db=Store({"select status = 'active'": [False]})), ASHA, row.id, BOB
            )
        )  # type: ignore[arg-type]


def test_a_step_whose_person_field_is_empty_asks_its_fallback() -> None:
    """Issue 488: as the engine gave it the step."""
    step: dict[str, Any] = {"id": "visit", "performer": {"from_field": "owner"}}
    wf = {
        "org": {"departments": [{"key": "bd", "levels": [{"n": 1}, {"n": 2}]}]},
        "flows": [{"key": "f", "stages": [{"key": "s", "tasks": [step]}]}],
    }
    assert md.asked(wf, "f", "visit", {}, None, None) == md.Asked()
    step["performer"]["fallback"] = {"department": "bd", "level": 2}
    for empty in ({}, {"owner": None}, {"owner": ""}):
        assert md.asked(wf, "f", "visit", empty, None, None).groups == {"bd__L2"}
    assert md.asked(wf, "f", "visit", {"owner": str(BOB)}, None, None).users == {str(BOB)}
    step["performer"]["fallback"] = {"role": "cfo"}
    assert md.asked(wf, "f", "visit", {}, None, None).groups == {"role__cfo"}
