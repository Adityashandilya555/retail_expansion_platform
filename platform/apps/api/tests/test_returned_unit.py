"""Issue 474 without the stack: a step that comes back opens with its earlier answers, for its own
case, step and item, never with what this user may not see."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import approvals, returned, step_drafts, tasks

ASHA, SUP = uuid.uuid4(), uuid.uuid4()
T0 = datetime(2026, 12, 20, tzinfo=UTC)
CASE = uuid.uuid4()


def doc_of(name: str) -> dict[str, str]:
    return {"key": f"cases/C-1/check/bill/{name}", "sha256": "a" * 64, "name": name}


PROPS: dict[str, Any] = {
    "note": {"type": "string"},
    "amount": {"type": "number"},
    "secret": {"type": "string"},
    "payer": {"type": "string", "x-zm-type": "user"},
    "total": {"type": "number", "x-zm-type": "computed"},
    "bill": {"x-zm-type": "document"},
    "photos": {"type": "array", "x-zm-type": "document"},
    "check_outcome": {"type": "string", "x-zm-type": "outcome"},
    "check_comment": {"type": "string"},
}
SENT: dict[str, Any] = {
    "note": "first",
    "amount": 5,
    "secret": "s",
    "payer": str(ASHA),
    "total": 6,
    "bill": doc_of("a.pdf"),
    "photos": [doc_of("1.jpg"), doc_of("2.jpg")],
    "gone": "dropped by a newer release",
    "cleared": None,
}


def workflow() -> dict[str, Any]:
    """check (approved by legal L2) then pay, whose approval may send back to check; beside them
    `other`, in another lane; `each` runs once per store."""
    link = {"approver": {"department": "legal", "level": 2}}
    lane = [
        {"id": "check", "name": "Check", "form": "check", "approval": {"chain": [link]}},
        {
            "id": "pay",
            "name": "Pay",
            "route": [{"when": {}, "to": "check", "label": "Again"}],
            "approval": {"chain": [link], "send_back_to": ["check", "pay"]},
        },
    ]
    other = [{"id": "other", "name": "Other", "approval": {"chain": [link]}}]
    each = {
        "key": "e",
        "for_each": "stores",
        "steps": [{"id": "visit", "name": "Visit", "form": "check", "approval": {"chain": [link]}}],
    }
    cells = [{"field": k} for k in ("note", "amount", "bill", "photos")]
    return {
        "org": {"departments": [{"key": "legal", "name": "Legal", "levels": []}]},
        "fields": {"payer": {"type": "user"}},
        "forms": {"check": {"sections": [{"key": "s", "title": "S", "rows": [cells]}]}},
        "flows": [
            {
                "key": "f",
                "stages": [
                    {"key": "dd", "tasks": [{"key": "p", "lanes": [lane, other]}, each]},
                    {"key": "fitout", "tasks": []},
                ],
            }
        ],
    }


class Rows(list):  # type: ignore[type-arg]
    def first(self) -> Any:
        return self[0] if self else None

    def all(self) -> Any:
        return self

    def scalar_one(self) -> Any:
        return self[0]


class Vault:
    """The case's submissions and values, as the module's queries read them."""

    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.repairs: list[Any] = []
        self.latest: dict[str, Any] = {}
        self.since: dict[str, Any] = {}

    def submit(self, key: str, values: Any = None, item: str | None = None, **more: Any) -> None:
        at = T0 + timedelta(hours=len(self.sent))
        row = {"outcome": None, "comment": None, "name": "Asha", "case_id": CASE, **more}
        base = {"task_def_key": key, "values": values or {}, "item": item}
        self.sent.append(SimpleNamespace(**base, created_at=at, updated_at=at, at=at, **row))

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    async def execute(self, statement: Any, p: Any = None) -> Rows:
        sql = " ".join(str(statement).split())
        newest = [s for s in reversed(self.sent) if s.case_id == p.get("c")]
        if sql.startswith("select s.values"):
            assert "s.item is not distinct from" in sql and "s.status = 'committed'" in sql
            mine = [s for s in newest if (s.task_def_key, s.item) == (p["k"], p["item"])]
            return Rows(mine[p["skip"] :][:1])
        if sql.startswith("select s.task_def_key"):
            return Rows(s for s in newest if s.created_at > p["at"])
        if "from app.case_repairs" in sql:
            return Rows(r for r in self.repairs if r.at > p["at"])
        if "from app.case_values" in sql:
            found = self.since if "submission_id is null" in sql else self.latest
            return Rows(SimpleNamespace(field=f, value=found[f]) for f in p["f"] if f in found)
        assert "from app.users" in sql, sql
        return Rows(SimpleNamespace(id=i, name="Asha") for i in p["ids"])


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db = Vault()
        self.wf = workflow()
        self.mine = {"bill": [doc_of("a.pdf")], "photos": [doc_of("1.jpg"), doc_of("2.jpg")]}

        async def step_documents(_c: Any, _v: Any, _u: Any, keys: list[str]) -> Any:
            return {f: [d for d in ds if d["key"] in keys] for f, ds in self.mine.items()}

        monkeypatch.setattr(tasks, "step_documents", step_documents)

    def open(
        self, key: str = "check", item: str | None = None, hidden: tuple[str, ...] = ()
    ) -> returned.Returned:
        form = {"schema": {"properties": PROPS, "x-zm-show": ["amount"]}, "layout": []}
        view: Any = SimpleNamespace(
            item=SimpleNamespace(item_key=item, stage="dd"),
            case=SimpleNamespace(id=CASE, flow="f"),
            release=SimpleNamespace(workflow=self.wf, forms={"check": form, "visit": form}),
            me=tasks.Person(SUP, {"legal": 2}),
            form_key=key,
            form=form,
            hidden=frozenset(hidden),
        )
        ctx: Any = SimpleNamespace(db=self.db)
        return asyncio.run(returned.for_view(ctx, ASHA, view))

    def step(self, name: str) -> dict[str, Any]:
        found = next(t for t in tasks._flow_tasks(self.wf["flows"][0]) if t["id"] == name)
        return found


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_a_step_first_reached_has_nothing_earlier(world: World) -> None:
    world.db.submit("check", SENT, case_id=uuid.uuid4())  # another case's
    world.db.submit("other", SENT)
    assert world.open() == returned.Returned()


def test_a_step_sent_back_opens_with_its_answers_and_files(world: World) -> None:
    """AC 1, and who sent it back, when and why."""
    world.db.submit("check", {"note": "older"})
    world.db.submit("check", SENT)
    world.db.submit("check__appr_legal_L2", outcome="send_back", comment="Fix it", name="Sup")
    got = world.open()
    assert got.answers == {
        k: SENT[k] for k in ("note", "amount", "secret", "payer", "bill", "photos")
    }  # not the computed one, the field that is gone, or the one left empty
    assert got.earlier == returned.Earlier("Asha", T0 + timedelta(hours=1))
    assert got.by == returned.By("Sup", T0 + timedelta(hours=2), "Fix it")


def test_a_hidden_field_is_never_given_back(world: World) -> None:
    world.db.submit("check", SENT)
    world.db.latest = {"secret": "now"}
    assert "secret" not in world.open(hidden=("secret",)).answers
    world.step("check")["on_return"] = "latest_values"
    assert "secret" not in world.open(hidden=("secret",)).answers


def test_a_value_the_field_no_longer_takes_is_dropped(world: World) -> None:
    world.db.submit("check", {"note": "ok", "amount": "five"})  # it was a text field then
    assert world.open().answers == {"note": "ok"}


def test_only_the_steps_own_files_come_back(world: World) -> None:
    world.db.submit("check", SENT)
    world.mine = {"photos": [doc_of("2.jpg")]}
    got = world.open().answers
    assert "bill" not in got and got["photos"] == [doc_of("2.jpg")]


def test_a_correction_since_is_the_newer_answer(world: World) -> None:
    world.db.submit("check", {"note": "first", "amount": 5})
    world.db.since = {"amount": 7}
    assert world.open().answers == {"note": "first", "amount": 7}


def test_on_return_picks_what_the_form_opens_with(world: World) -> None:
    """AC 2: `empty` opens blank, and still says who sent it back."""
    world.db.submit("check", {"note": "first", "amount": 5})
    world.db.submit("check__appr_legal_L2", outcome="send_back")
    world.db.latest = {"amount": 9, "total": 9}
    world.step("check")["on_return"] = "latest_values"
    got = world.open()
    assert got.answers == {"amount": 9} and got.earlier is not None and got.earlier.latest
    world.step("check")["on_return"] = "empty"
    got = world.open()
    assert (got.answers, got.earlier) == ({}, None) and got.by is not None


def test_a_broadcasts_step_has_its_own_settings(world: World) -> None:
    """Sent to the case again, it opens as its `on_return` says; its draft is seen as it says."""
    step: dict[str, Any] = {"id": "recheck", "name": "Re-check FSSAI", "form": "check"}
    sent = {"key": "fssai", "label": "Re-check", "stages": ["dd"], "step": step}
    world.wf["flows"][0]["broadcasts"] = [sent]
    world.db.submit("recheck", {"note": "March"})
    assert world.open("recheck").answers == {"note": "March"}
    step |= {"on_return": "empty", "draft_visible_to": "step_group"}
    assert world.open("recheck").answers == {}
    release = SimpleNamespace(workflow=world.wf)
    task = {"taskDefinitionKey": "recheck"}
    view: Any = SimpleNamespace(release=release, case=SimpleNamespace(flow="f"), task=task)
    assert step_drafts.visible_to(view) == "step_group"


def test_items_never_mix(world: World) -> None:
    world.db.submit("visit", {"note": "pune"}, item="Pune")
    world.db.submit("visit", {"note": "goa"}, item="Goa")
    world.db.submit("visit__appr_legal_L2", outcome="send_back", item="Goa", comment="goa")
    world.db.latest = world.db.since = {"note": "goa's", "secret": "case"}
    got = world.open("visit", "Pune")
    assert got.answers == {"note": "pune", "secret": "case"} and got.by is None
    world.step("visit")["on_return"] = "latest_values"
    assert world.open("visit", "Pune").answers == {"note": "pune", "secret": "case"}
    goa = world.open("visit", "Goa")
    assert goa.by is not None and goa.by.comment == "goa"
    assert world.open("visit", "Delhi") == returned.Returned()
    assert world.open("visit", None) == returned.Returned()  # the engine didn't say which item


def test_an_answer_a_rule_asked_for_stays_with_its_item(world: World) -> None:
    """Issue 498: who a rule step asks inside a for-each, one task per item."""
    [each] = [x for x in world.wf["flows"][0]["stages"][0]["tasks"] if "for_each" in x]
    each["steps"].append({"id": "pick", "name": "Pick", "rule": "who"})
    world.db.submit("pick__ask", {"note": "pune"}, item="Pune")
    assert world.open("pick__ask", "Pune").answers == {"note": "pune"}
    assert world.open("pick__ask", "Goa") == returned.Returned()
    world.db.submit("pick__ask", {"note": "whose?"})  # saved before its item was
    assert world.open("pick__ask", None) == returned.Returned()


def test_a_repair_says_who_and_why(world: World) -> None:
    world.db.submit("check", SENT)
    at = T0 + timedelta(days=1)
    row = {"action": "move", "effects": {}, "reason": "Redo", "by_kind": "client"}
    row |= {"at": at, "name": "Sup"}
    world.db.repairs = [SimpleNamespace(stage="fitout", **row)]  # past this step
    assert world.open().by is None
    world.db.repairs = [SimpleNamespace(stage="dd", **row)]
    assert world.open().by == returned.By("Sup", at, "Redo")
    world.db.repairs = [SimpleNamespace(stage="dd", **row | {"by_kind": "owner"})]
    assert world.open().by == returned.By("Owner", at, "Redo")
    # issue 550: one step reopened brings back that step and those after it, not its stage's others
    row |= {"action": "step", "stage": "dd"}
    world.db.repairs = [SimpleNamespace(**row | {"effects": {"steps": ["other"]}})]
    assert world.open().by is None
    world.db.repairs = [SimpleNamespace(**row | {"effects": {"steps": ["check"]}})]
    assert world.open().by == returned.By("Sup", at, "Redo")


def test_the_approver_reads_the_round_before_without_what_is_hidden(world: World) -> None:
    step = "check__appr_legal_L2"
    world.db.submit("check", SENT)
    assert world.open(step) == returned.Returned()  # the first round: nothing before it
    world.db.submit(step, outcome="send_back")
    world.db.submit("check", {"note": "second"})
    got = world.open(step, hidden=("secret",))
    assert got.answers == {} and got.by is None and got.earlier is not None
    assert got.earlier.values["note"] == "first"
    assert got.earlier.values["payer"] == {"id": str(ASHA), "name": "Asha"}
    assert "gone" not in got.earlier.values and "secret" not in got.earlier.values
    assert got.earlier.form is not None
    schema = got.earlier.form["schema"]
    assert not {"secret", "check_outcome", "check_comment"} & set(schema["properties"])
    assert "x-zm-show" not in schema


@pytest.mark.parametrize(
    ("by", "outcome", "key", "back"),
    [
        ("check__appr_legal_L2", "send_back", "check", True),
        ("check__appr_legal_L2", "approve", "check", False),
        ("pay__appr_legal_L2", "send_back__check", "check", True),
        ("pay__appr_legal_L2", "send_back__check", "pay", True),  # on the way again
        ("pay__appr_legal_L2", "send_back__pay", "check", False),
        ("pay", None, "check", True),  # its route
        ("other__appr_legal_L2", "send_back", "check", False),  # another lane
        ("check__appr_legal_L2", "send_back", "other", False),
        ("nope", None, "check", False),
    ],
)
def test_what_can_have_sent_a_step_back(by: str, outcome: str, key: str, back: bool) -> None:
    assert approvals.goes_back_over(workflow(), by, outcome, key) is back


def test_a_reject_that_goes_back_says_who_and_why(world: World) -> None:
    """`on_reject: {to}` returns the case to an earlier step; any other reject ends something."""
    world.db.submit("check", {"note": "first"})
    world.db.submit("pay__appr_legal_L2", outcome="reject", comment="Wrong amount", name="Ravi")
    for ends in ("close_case", "end_stage"):
        world.step("pay")["approval"]["on_reject"] = ends
        assert world.open().by is None
    world.step("pay")["approval"]["on_reject"] = {"to": "check"}
    by = world.open().by
    assert by is not None and (by.by_name, by.comment) == ("Ravi", "Wrong amount")
    back = ("pay__appr_legal_L2", "reject")
    assert approvals.goes_back_over(world.wf, *back, "pay")  # on the way again
    assert not approvals.goes_back_over(world.wf, *back, "other")
    world.step("pay")["approval"]["on_reject"] = {"to": "pay"}
    assert not approvals.goes_back_over(world.wf, *back, "check")


def test_a_colleague_answers_over_the_earlier_answers() -> None:
    """Issue 554's answer is checked beside them; what was cleared since isn't among them."""
    row = SimpleNamespace(ended_at=None, values={"note": None, "amount": 2}, saved={})
    db: Any = SimpleNamespace()

    async def execute(*_: Any) -> Rows:
        return Rows([row] if row else [])

    db.execute = execute
    view: Any = SimpleNamespace(task={"id": "t"}, form={"schema": {"properties": PROPS}})
    before = {"note": "first", "amount": 1, "secret": "s"}
    known, mine = asyncio.run(step_drafts.saved_values(db, view, ASHA, before))
    assert (known, mine) == ({"amount": 2, "secret": "s"}, set())
    row = None  # type: ignore[assignment]
    assert asyncio.run(step_drafts.saved_values(db, view, ASHA, before))[0] == before
