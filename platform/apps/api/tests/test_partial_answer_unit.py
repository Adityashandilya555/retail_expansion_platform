"""Issue 554 without the stack: a colleague who is asked may answer part of the form. What they
send is checked field by field, by the same rules as a submit; what is empty is the owner's."""

from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import delegation, step_drafts, tasks
from zm_api.errors import Conflict, FormInvalid, UnprocessableContent

from .test_delegation_unit import ASHA, BOB, Db, Engine, ctx_of, opens, people, run, waiting

__all__ = ["people"]  # the fixture

KEY = "fin_check"
PROPS: dict[str, dict[str, Any]] = {
    "name": {"title": "Name", "type": "string", "minLength": 1},
    "rent": {"title": "Rent", "type": "number", "minimum": 0},
    "deposit": {"title": "Deposit", "type": "number"},
    "city": {"title": "City", "type": "string", "x-zm-type": "select", "enum": ["pune", "goa"]},
    "noc": {"title": "NOC", "type": "object", "x-zm-type": "document"},
    f"{KEY}_outcome": {"type": "string", "x-zm-type": "outcome", "enum": ["ok"]},
    f"{KEY}_comment": {"title": "Comment", "type": "string"},
}
FORM = {
    "schema": {
        "type": "object",
        "properties": PROPS,
        "required": ["name", "rent", "deposit", "city", "noc", f"{KEY}_outcome"],
        "additionalProperties": False,
    },
    "layout": [],
}
FILE = {"key": "cases/a/noc.pdf", "sha256": "0", "name": "noc.pdf"}


def view(who: Any) -> Any:
    release = SimpleNamespace(workflow={"flows": [], "fields": {}, "org": {}}, forms={KEY: FORM})
    return SimpleNamespace(
        task={"id": "t1", "taskDefinitionKey": KEY, "assignee": str(who)},
        item=SimpleNamespace(item_key=None),
        case=SimpleNamespace(id="c", code="SP-0001", flow="spend"),
        release=release,
        form_key=KEY,
        form=FORM,
        hidden=frozenset(),
        editable=True,
    )


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch, people: dict) -> Any:  # noqa: F811
    """`ask(values, saved, fields)`: Bob's answer to Asha's question about a step with `saved`
    answers: what the delegation keeps of it, and what reached the draft."""

    async def documents(ctx: Any, v: Any, uid: Any, uploads: list[str]) -> dict:
        return {"noc": [FILE]} if FILE["key"] in uploads else {}

    monkeypatch.setattr(tasks, "step_documents", documents)

    def answer(
        values: dict[str, Any],
        saved: dict[str, Any] | None = None,
        fields: list[str] | None = None,
        comment: str | None = None,
        mine: set[str] | None = None,
        files: int = 1,
    ) -> tuple[Any, Any]:
        draft: dict[str, Any] = {}

        async def saved_values(*_: Any) -> tuple[dict[str, Any], set[str]]:
            return dict(saved or {}), mine or set()

        async def add_answer(
            conn: Any, v: Any, uid: Any, sent: dict[str, Any], _: Any
        ) -> dict[str, Any]:
            draft.update(sent)
            return dict(sent)

        monkeypatch.setattr(step_drafts, "saved_values", saved_values)
        monkeypatch.setattr(step_drafts, "add_answer", add_answer)
        opens(monkeypatch, view(BOB))
        db, engine = Db(), Engine()
        db.answer("count(*) from app.files", [files])
        db.answer("resolved_at is null order by id", [waiting(fields=fields)])
        done = run(
            delegation.submit_as_delegate(ctx_of(db, engine), BOB, "t1", values, comment=comment)
        )
        assert done == delegation.Resolved("t1") and engine.calls == [("resolve", "t1")]
        (stored,) = db.ran("update app.task_delegations set values")
        return stored["v"], draft

    return answer


def test_one_document_of_five_required_fields_is_an_answer(ask: Any) -> None:
    """AC 1."""
    assert ask({"noc": FILE}) == ({"noc": FILE}, {"noc": FILE})
    assert ask({"noc": FILE, "name": "", "rent": None})[0] == {"noc": FILE}  # empty: not theirs


def test_what_they_did_fill_in_is_checked(ask: Any) -> None:
    """AC 3, and the other rules of a field: its options, its limits, its files."""
    for values, path in (
        ({"rent": "a lot"}, "/rent"),
        ({"rent": -1}, "/rent"),
        ({"city": "delhi"}, "/city"),
        ({"noc": {**FILE, "key": "cases/b/other.pdf"}}, "/noc"),
        ({"nope": 1}, "/nope"),
    ):
        with pytest.raises(FormInvalid) as refused:
            ask({"name": "fine", **values})
        assert [e.path for e in refused.value.errors] == [path]


def test_the_owners_saved_answers_are_neither_checked_nor_sent_back(ask: Any) -> None:
    assert ask({"rent": 5}, saved={"deposit": "half typed", "name": "A"}) == (
        {"rent": 5},
        {"rent": 5},
    )


def test_the_owners_mistake_sent_back_as_it_was_blocks_nothing(ask: Any) -> None:
    half = {"deposit": "half typed"}
    assert ask({"rent": 5, **half}, saved=half)[0] == {"rent": 5}
    with pytest.raises(FormInvalid):  # the colleague's own is checked
        ask({"rent": 5, **half}, saved=half, mine={"deposit"})
    assert ask({"rent": 5}, saved={"rent": 5}, mine={"rent"})[0] == {"rent": 5}


def test_what_they_saved_before_is_checked_and_answered_too(ask: Any) -> None:
    half = {"rent": "a lot"}
    for sent in ({}, {"rent": None}, {"name": "A"}):
        with pytest.raises(FormInvalid) as refused:
            ask(sent, saved=half, mine={"rent"})
        assert [e.path for e in refused.value.errors] == ["/rent"]
    saved = {"rent": 5, "name": "A"}
    assert ask({"city": "goa"}, saved=saved, mine={"rent"})[0] == {"rent": 5, "city": "goa"}
    # one they typed when the step was theirs, and weren't asked for now: the owner's to finish
    assert ask({"name": "A"}, saved=half, mine={"rent"}, fields=["name"])[0] == {"name": "A"}


def test_a_file_the_cleanup_took_meanwhile_is_not_answered_with(ask: Any) -> None:
    with pytest.raises(Conflict, match=tasks.FILE_GONE):
        ask({"noc": FILE}, files=0)


def test_only_the_fields_asked_for_count(ask: Any) -> None:
    kept, _ = ask({"rent": 5, "name": "changed"}, saved={"name": "A"}, fields=["rent"])
    assert kept == {"rent": 5}
    kept, _ = ask({"rent": 5, "name": 7}, fields=["rent"], comment="the landlord agreed")
    assert kept == {"rent": 5, f"{KEY}_comment": "the landlord agreed"}  # a word to the owner


def test_the_decision_stays_the_owners(ask: Any) -> None:
    assert ask({"rent": 5, f"{KEY}_outcome": "ok"})[0] == {"rent": 5}


def test_a_cover_still_does_the_whole_step(
    monkeypatch: pytest.MonkeyPatch,
    people: dict,  # noqa: F811
) -> None:
    opens(monkeypatch, view(BOB))
    db = Db({"resolved_at is null order by id": [waiting(kind="away")]})
    with pytest.raises(FormInvalid) as refused:
        run(delegation.submit_as_delegate(ctx_of(db, Engine()), BOB, "t1", {"name": "A"}))
    assert {e.path for e in refused.value.errors} >= {"/rent", "/deposit", "/city", "/noc"}
    assert not db.ran("set resolved_at = now()")


def test_asking_for_fields_keeps_them_and_refuses_one_the_form_lacks(
    monkeypatch: pytest.MonkeyPatch,
    people: dict,  # noqa: F811
) -> None:
    async def none(*_: Any) -> set:
        return set()

    monkeypatch.setattr(tasks, "barred_approvers", none)
    monkeypatch.setattr(delegation, "_task_def", lambda v: {})
    monkeypatch.setattr(delegation, "_approval_link", _no_link)
    opens(monkeypatch, view(ASHA))
    db, engine = Db(), Engine()
    run(delegation.delegate(ctx_of(db, engine), ASHA, "t1", BOB, None, ["rent", "noc", "rent"]))
    assert db.ran("insert into app.task_delegations")[0]["f"] == ["rent", "noc"]
    for bad in ("nope", f"{KEY}_outcome"):
        with pytest.raises(UnprocessableContent) as refused:
            run(delegation.delegate(ctx_of(Db(), engine), ASHA, "t1", BOB, None, ["rent", bad]))
        assert refused.value.errors[0].path == "/fields/1"
    assert engine.calls == [("delegate", "t1", str(BOB))]


async def _no_link(*_: Any) -> None:
    return None


def test_what_is_still_missing_by_label() -> None:
    """The owner reads it; their submit refuses the same fields (AC 2)."""
    filled = {"name": "A", "rent": 5, "noc": FILE}
    assert tasks.still_missing(FORM, filled) == ["Deposit", "City"]
    with pytest.raises(FormInvalid) as refused:
        tasks._validate(FORM, {**filled, f"{KEY}_outcome": "ok"}, documents={"noc": [FILE]})
    assert [e.path for e in refused.value.errors] == ["/city", "/deposit"]
    assert tasks.still_missing(FORM, filled | {"deposit": 1, "city": "goa"}) == []
