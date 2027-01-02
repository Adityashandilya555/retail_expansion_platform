"""Issue 478 without the stack: a step's saved answers follow the step, not its holder."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import holders, reassign, step_drafts, tasks
from zm_api.errors import Conflict, Forbidden, FormInvalid, NotFound, UnprocessableContent

from .test_reassign_unit import finance

ASHA, BINA, SUP = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
NAMES = {ASHA: "Asha", BINA: "Bina", SUP: "Sup"}
DOC = {"key": "cases/SP-0001/fin_check/bill/1-a.pdf", "sha256": "a" * 64, "name": "a.pdf"}
PROPS: dict[str, Any] = {
    "note": {"type": "string"},
    "amount": {"type": "number"},
    "secret": {"type": "string"},
    "total": {"x-zm-type": "computed"},
    "bill": {"x-zm-type": "document"},
    "fin_check_outcome": {"x-zm-type": "outcome"},
}


class Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def first(self) -> Any:
        return self.rows[0] if self.rows else None

    def all(self) -> list[Any]:
        return self.rows

    def scalars(self) -> list[Any]:
        return self.rows

    def scalar_one(self) -> Any:
        return self.rows[0]

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

    def __iter__(self) -> Any:
        return iter(self.rows)


class Vault:
    """`app.step_drafts` in memory, with what the module asks of the other tables."""

    def __init__(self) -> None:
        self.drafts: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, uuid.UUID] = {}  # key -> who uploaded it
        self.writes: list[str] = []
        self.raced = False
        self.only: dict[uuid.UUID, list[str]] = {}
        """Who was asked for which fields of the step (issue 554)."""

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    connect = begin

    async def execute(self, statement: Any, p: Any = None) -> Result:
        sql = " ".join(str(statement).split())
        if sql.startswith("select fields from app.task_delegations"):
            return Result([self.only[p["me"]]] if p["me"] in self.only else [])
        if sql.startswith("select version, values"):
            row = self.drafts.get(p["t"])
            return Result([SimpleNamespace(**row)] if row else [])
        if sql.startswith("insert into app.step_drafts"):
            self.writes.append("insert")
            if self.raced:
                return Result([])  # on conflict do nothing
            self.drafts[p["t"]] = {**self._row(p), "version": 1, "ended_at": None}
            return Result([SimpleNamespace(version=1)])
        if sql.startswith("update app.step_drafts set version"):
            self.writes.append("update")
            row = self.drafts[p["t"]]
            row.update(self._row(p), version=row["version"] + 1)
            return Result([SimpleNamespace(version=row["version"])])
        if sql.startswith("update app.step_drafts set ended_at"):
            for t in p["ids"]:
                self.drafts[t]["ended_at"] = "now"
            return Result([])
        if sql.startswith("select d.operaton_task_id"):
            assert "('pending', 'completed')" in sql  # an unsettled submission holds its draft
            return Result([t for t, r in self.drafts.items() if r["ended_at"] is None])
        if sql.startswith("select operaton_task_id"):
            found = [
                SimpleNamespace(operaton_task_id=t)
                for t, r in self.drafts.items()
                if r["ended_at"] is None and p["k"] in r["files"]
            ]
            return Result(found)
        if sql.startswith("select id, name from app.users"):
            return Result([SimpleNamespace(id=i, name=NAMES[i]) for i in p["ids"]])
        if "from app.files f" in sql:
            return Result(
                [
                    SimpleNamespace(
                        id=uuid.uuid4(),
                        field="bill",
                        name="a.pdf",
                        uploaded_by=self.uploads[k],
                        by_name=NAMES[self.uploads[k]],
                    )
                    for k in p["k"]
                ]
            )
        if sql.startswith("select count(*) from app.files"):
            return Result([sum(k in self.uploads for k in p["k"])])
        assert "pg_advisory_xact_lock_shared" in sql, sql
        return Result([])

    @staticmethod
    def _row(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "values": p["v"],
            "saved": p["s"],
            "files": p["f"],
            "updated_at": p["at"],
            "updated_by": p["by"],
        }


class World:
    """One open step, `t1`, whoever holds it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db = Vault()
        self.holder: uuid.UUID | None = ASHA
        self.owner: uuid.UUID | None = None
        self.hidden: dict[uuid.UUID, set[str]] = {}
        self.workflow = finance()
        self.open = {"t1"}
        self.asked: list[Any] = []
        self.ctx: Any = SimpleNamespace(db=self.db, operaton=self)
        self.case = SimpleNamespace(id=uuid.uuid4(), code="SP-0001", flow="spend")
        monkeypatch.setattr(tasks, "open_task", self.open_task)
        monkeypatch.setattr(tasks, "step_documents", self.step_documents)
        monkeypatch.setattr(reassign, "supervises", self.supervises)

    async def open_task(self, _ctx: Any, user: uuid.UUID, task_id: str) -> Any:
        if task_id not in self.open:
            raise NotFound("No such task")
        drop = self.hidden.get(user, set())
        level = 3 if user == SUP else 1
        return SimpleNamespace(
            task={
                "id": task_id,
                "taskDefinitionKey": "fin_check",
                "assignee": str(self.holder) if self.holder else None,
                "owner": str(self.owner) if self.owner else None,
                "delegationState": "PENDING" if self.owner else None,
            },
            case=self.case,
            release=SimpleNamespace(
                workflow=self.workflow, forms={"fin_check": {"schema": {"properties": PROPS}}}
            ),
            me=tasks.Person(user, {"finance": level}),
            editable=self.holder in (None, user) and user != SUP,
            read_only_reason=None,
            assignee_name=NAMES.get(self.holder) if self.holder else None,
            form_key="fin_check",
            form={"schema": {"properties": {k: v for k, v in PROPS.items() if k not in drop}}},
            hidden=frozenset(drop),
        )

    async def step_documents(self, _c: Any, _v: Any, user: uuid.UUID, keys: list[str]) -> Any:
        """The rule of `tasks.step_documents`: their own upload, or one the draft holds."""
        draft = self.db.drafts.get("t1", {"files": []})
        ok = [k for k in keys if self.db.uploads.get(k) == user or k in draft["files"]]
        return {"bill": [DOC]} if ok else {}

    async def supervises(self, _ctx: Any, view: Any) -> bool:
        return view.me.id == SUP

    async def identity_links(self, _task_id: str) -> list[dict[str, str]]:
        return [{"groupId": "finance__L1"}]

    async def all_tasks(self, query: Any) -> list[dict[str, str]]:
        self.asked.append(query)
        return [{"id": t} for t in query["taskIdIn"] if t in self.open]

    def visible_to(self, audience: str) -> None:
        step = reassign._step_def(self.workflow["flows"][0], "fin_check")
        assert step is not None
        step["draft_visible_to"] = audience

    def save(self, user: uuid.UUID, version: int, **values: Any) -> step_drafts.Shown:
        return asyncio.run(step_drafts.save(self.ctx, user, "t1", values, version))

    def seen(self, user: uuid.UUID) -> step_drafts.Shown | None:
        async def go() -> step_drafts.Shown | None:
            view = await self.open_task(self.ctx, user, "t1")
            return await step_drafts.for_view(self.ctx, user, view)

        return asyncio.run(go())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_the_next_holder_goes_on_from_what_was_saved(world: World) -> None:
    """AC: values, files and who saved each, after a release and a take."""
    world.db.uploads[DOC["key"]] = ASHA
    done = world.save(ASHA, 0, note="half", bill=DOC)
    assert (done.version, done.saved_by_name) == (1, "Asha")
    world.holder = None  # released: the group knows there is something, not what
    waiting = world.seen(BINA)
    assert waiting is not None and not waiting.visible and waiting.values == {}
    world.holder = BINA
    mine = world.seen(BINA)
    assert mine is not None and mine.values == {"note": "half", "bill": DOC}
    assert mine.fields is not None and mine.fields["note"].by_name == "Asha"
    assert [(f.field, f.uploaded_by_name) for f in mine.files] == [("bill", "Asha")]
    after = world.save(BINA, 1, note="whole", bill=DOC)  # Asha's upload, saved again by Bina
    assert after.version == 2 and after.fields is not None
    assert (after.fields["note"].by_name, after.fields["bill"].by_name) == ("Bina", "Asha")
    assert asyncio.run(step_drafts.may_read_file(world.ctx, BINA, DOC["key"]))
    assert not asyncio.run(step_drafts.may_read_file(world.ctx, ASHA, DOC["key"]))
    assert not asyncio.run(step_drafts.may_read_file(world.ctx, BINA, "cases/other.pdf"))


def test_a_save_after_someone_elses_value_didnt_see_it(world: World) -> None:
    """Issue 477: an autosave that lands late says what its form was opened with."""

    def saw(seen: dict[str, int] | None, version: int, note: str, row: int) -> bool:
        fields = asyncio.run(
            step_drafts.save(world.ctx, ASHA, "t1", {"note": note}, version, seen)
        ).fields
        assert fields is not None
        return fields["note"].saw(row, datetime(2020, 1, 1, tzinfo=UTC))

    assert not saw({}, 0, "a", 7)  # opened before the case had a value
    assert not saw({"note": 6}, 1, "b", 7)
    assert saw({"note": 7}, 2, "c", 7)
    assert saw(None, 3, "d", 7)  # a form that doesn't say: by the time


def test_a_colleague_saves_only_the_fields_they_were_asked_for(world: World) -> None:
    """Issue 554: what the owner saved in the others stays, whatever their form sends."""
    world.save(ASHA, 0, note="Asha's", amount=2)
    world.holder, world.owner = BINA, ASHA
    world.db.only[BINA] = ["amount"]
    world.save(BINA, 1, note="Bina's", amount=3)
    row = world.db.drafts["t1"]
    assert row["values"] == {"note": "Asha's", "amount": 3}
    assert (row["saved"]["note"]["by"], row["saved"]["amount"]["by"]) == (str(ASHA), str(BINA))


def test_who_cleared_an_answer_before_any_save_is_known(world: World) -> None:
    """A list seeded into the form, cleared first thing: the next holder sees who did it."""
    world.save(ASHA, 0, note=None)
    saved = world.db.drafts["t1"]["saved"]
    assert world.db.drafts["t1"]["values"] == {"note": None}
    assert saved["note"]["by"] == str(ASHA)


def test_the_later_of_two_saves_is_refused_and_writes_nothing(world: World) -> None:
    world.save(ASHA, 0, note="first")
    with pytest.raises(Conflict) as late:
        world.save(ASHA, 0, note="second")
    assert late.value.code == step_drafts.CHANGED_CODE and "Sync" in str(late.value.detail)
    assert world.db.drafts["t1"]["values"] == {"note": "first"}
    # both first saves at the same moment: the insert that lost is the later one
    world.db.drafts.clear()
    world.db.raced = True
    with pytest.raises(Conflict) as raced:
        world.save(ASHA, 0, note="second")
    assert raced.value.code == step_drafts.CHANGED_CODE


def test_the_same_save_sent_again_is_answered_and_writes_nothing(world: World) -> None:
    """Its first reply was lost. Anything else over the older version is still refused."""
    world.save(ASHA, 0, note="first")
    before = dict(world.db.drafts["t1"])
    assert world.save(ASHA, 0, note="first").version == 1
    assert world.db.drafts["t1"] == before
    for values in ({"note": "second"}, {"note": "first", "amount": 1}, {"amount": 1}):
        with pytest.raises(Conflict):
            world.save(ASHA, 0, **values)
    world.save(ASHA, 1, amount=5)
    with pytest.raises(Conflict):  # a later save came in between
        world.save(ASHA, 0, note="first")
    with pytest.raises(Conflict):  # the last save had more in it than this one
        world.save(ASHA, 1, note="first")
    assert world.save(ASHA, 1, amount=5).version == 2
    world.holder = BINA
    with pytest.raises(Conflict):  # the same answer, typed by someone else
        world.save(BINA, 1, amount=5)


def test_a_submit_of_an_older_form_is_refused(world: World) -> None:
    async def submitted(version: int) -> None:
        async with world.db.begin() as conn:
            await step_drafts.refuse_if_changed(conn, "t1", version)

    asyncio.run(submitted(0))  # nothing saved: nothing to replace
    world.save(ASHA, 0, note="first")
    asyncio.run(submitted(1))
    with pytest.raises(Conflict) as late:
        asyncio.run(submitted(0))
    assert late.value.code == step_drafts.CHANGED_CODE


def test_a_field_left_out_keeps_and_a_null_clears(world: World) -> None:
    world.save(ASHA, 0, note="n", amount=3)
    done = world.save(ASHA, 1, note=None)
    assert done.values == {"note": None, "amount": 3} and done.version == 2
    assert world.save(ASHA, 2, amount=3).version == 2  # nothing changed: no new version
    assert world.db.writes == ["insert", "update"]


def test_only_the_holder_saves(world: World) -> None:
    with pytest.raises(Conflict, match="With Asha"):
        world.save(BINA, 0, note="x")
    world.holder = None
    with pytest.raises(Conflict, match="Take this step first"):
        world.save(BINA, 0, note="x")
    world.holder = SUP  # e.g. barred by separation of duties: readable, not theirs to fill
    with pytest.raises(Forbidden):
        world.save(SUP, 0, note="x")
    assert world.db.drafts == {}


def test_a_save_takes_only_the_forms_fields_and_the_steps_files(world: World) -> None:
    """The decision and computed fields are never saved; another's upload that was never handed
    over is refused, as is an unknown field."""
    done = world.save(ASHA, 0, note="n", total=9, fin_check_outcome="approve")
    assert done.values == {"note": "n"}
    with pytest.raises(FormInvalid) as unknown:
        world.save(ASHA, 1, nope=1)
    assert [e.path for e in unknown.value.errors or []] == ["/nope"]
    world.db.uploads[DOC["key"]] = BINA
    for bad in (DOC, "text", {"key": 1}):
        with pytest.raises(FormInvalid) as refused:
            world.save(ASHA, 1, bill=bad)
        assert [e.path for e in refused.value.errors or []] == ["/bill"]
    with pytest.raises(UnprocessableContent, match="too long"):
        world.save(ASHA, 1, note="x" * step_drafts.MAX_BYTES)
    world.db.uploads.clear()  # the cleanup took it after the check
    world.db.drafts["t1"]["files"] = [DOC["key"]]
    with pytest.raises(Conflict, match=tasks.FILE_GONE[:10]):
        world.save(ASHA, 1, bill=DOC)


def test_who_sees_a_draft_follows_the_setting(world: World) -> None:
    world.save(ASHA, 0, note="n")

    def seen() -> list[bool]:
        return [world.seen(u) is not None for u in (ASHA, BINA, SUP)]

    assert seen() == [True, False, False]
    world.visible_to("holder_and_supervisors")
    assert seen() == [True, False, True]
    world.visible_to("step_group")
    assert seen() == [True, True, False]
    world.holder = None  # the group sees it before anyone takes the step
    group = world.seen(BINA)
    assert group is not None and group.visible and group.values == {"note": "n"}


def test_a_draft_names_nobody_a_hidden_field_decides(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 712: who saved it has the step. The answers and the times stay, and one's own name."""
    world.visible_to("step_group")
    world.save(ASHA, 0, note="n")
    told = world.seen(BINA)
    assert told is not None and told.fields is not None
    assert told.saved_by_name and told.fields["note"].by == ASHA
    monkeypatch.setattr(holders, "decided_by", lambda *_: True)
    told = world.seen(BINA)
    assert told is not None and told.fields is not None
    assert (told.values, told.saved_by_name) == ({"note": "n"}, None) and told.saved_at
    assert (told.fields["note"].by, told.fields["note"].by_name) == (None, None)
    own = world.seen(ASHA)
    assert own is not None and own.saved_by_name
    world.visible_to("holder_and_supervisors")
    lead = world.seen(SUP)  # whoever may reassign the step knows who has it
    assert lead is not None and lead.saved_by_name == "Asha"


def test_whoever_asked_a_colleague_still_sees_it(world: World) -> None:
    world.save(ASHA, 0, note="n")
    world.holder, world.owner = BINA, ASHA
    assert world.save(BINA, 1, amount=5).values == {"note": "n", "amount": 5}
    owners = world.seen(ASHA)
    assert owners is not None and owners.values == {"note": "n", "amount": 5}


def test_a_section_hidden_from_the_holder_is_neither_shown_nor_lost(world: World) -> None:
    world.save(ASHA, 0, note="n", secret="s")
    world.holder, world.hidden[BINA] = BINA, {"secret"}
    mine = world.seen(BINA)
    assert mine is not None and mine.values == {"note": "n"}
    assert mine.fields is not None and "secret" not in mine.fields
    world.save(BINA, 1, note="m")
    assert world.db.drafts["t1"]["values"] == {"note": "m", "secret": "s"}


def test_a_colleagues_answer_goes_into_the_draft(world: World) -> None:
    """It may be part of the form (issue 554): a field they left out keeps what was saved, seen on
    their form or not, and only what they changed is theirs."""
    world.save(ASHA, 0, note="n", amount=1, secret="s", bill=None)
    world.holder, world.owner, world.hidden[BINA] = BINA, ASHA, {"secret"}

    async def answer(values: dict[str, Any]) -> dict[str, Any]:
        view = await world.open_task(world.ctx, BINA, "t1")
        return await step_drafts.add_answer(world.db, view, BINA, values)  # type: ignore[arg-type]

    assert asyncio.run(answer({"note": "n", "amount": 2, "total": 4})) == {"amount": 2}
    draft = world.db.drafts["t1"]
    assert draft["values"] == {"note": "n", "amount": 2, "secret": "s", "bill": None}
    assert draft["saved"]["amount"]["by"] == str(BINA) and draft["version"] == 2


def test_a_draft_ends_with_its_step(world: World) -> None:
    """AC: until then its files are kept; after it nobody reads it or saves over it."""
    world.save(ASHA, 0, note="n")
    assert asyncio.run(step_drafts.end_closed(world.ctx)) == 0  # on hold, taken, released: open
    assert world.asked == [{"taskIdIn": ["t1"]}]
    world.open.clear()
    assert asyncio.run(step_drafts.end_closed(world.ctx)) == 1
    assert asyncio.run(step_drafts.end_closed(world.ctx)) == 0
    world.open.add("t1")
    assert world.seen(ASHA) is None
    with pytest.raises(Conflict, match="isn't open"):
        world.save(ASHA, 1, note="late")


def test_nothing_else_reads_a_draft() -> None:
    """AC: a draft feeds no rule, KPI or case value: only these name its table."""
    src = Path(step_drafts.__file__).parent
    named = {f.name for f in src.rglob("*.py") if "app.step_drafts" in f.read_text()}
    # tasks: a submit takes the draft's files, and its commit ends the draft
    assert named == {"step_drafts.py", "tasks.py"}
