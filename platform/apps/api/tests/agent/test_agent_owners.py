"""`zm-agent-owners` (issue 689, part 6) with stand-ins for both models: each check on a
conversation that breaks it and one that doesn't, and the run itself. Costs nothing."""

import asyncio
import copy
import json
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import agent_eval as ev
from zm_api import agent_owners as ao
from zm_api import templates

Doc = dict[str, Any]
OWNERS = ao.load_owners()
BLANK = next(t.workflow for t in templates.load_templates() if t.key == "blank")
OWNER = ao.Owner("x", "plain", (), "nothing", "Hi")


def setup(*turns: ao.Turn, doc: Doc | None = None, owner: ao.Owner = OWNER) -> ao.Setup:
    return ao.Setup(owner, BLANK, list(turns), doc or BLANK, ended=True)


def item(id_: str, answer: str, state: str = "answered") -> Doc:
    return {"id": id_, "part": "tasks", "ask": "?", "state": state, "answer": answer}


def brief(*items: Doc) -> Doc:
    return {**BLANK, "brief": {"items": list(items)}}


def turn(said: str = "ok", agrees: bool = False, reply: str = "", *calls: Any, **more: Any) -> Any:
    return ao.Turn(said, agrees, reply, [c if isinstance(c, tuple) else (c, {}) for c in calls],
                   **more)  # fmt: skip


def batch(*ops: str, **args: Any) -> tuple[str, Doc]:
    return "apply_batch", {"ops": [{"tool": t, "args": args} for t in ops]}


def test_there_are_twenty_characters_and_the_issues_are_among_them() -> None:
    assert [int(o.id[:2]) for o in OWNERS] == list(range(1, 21))
    assert sum(o.cut for o in OWNERS) >= 1 and sum(o.partner is not None for o in OWNERS) == 1
    for o in OWNERS:
        assert len(o.facts) >= 15 and all(f.brief or f.path for f in o.facts), o.id
        # the blank draft they start from proves nothing
        assert len(ao.facts_kept(ao.Setup(o, BLANK, doc=BLANK))) >= 15, o.id
        said = ao.role(o)
        assert o.facts[0].say in said and o.manner in said and "AGREES" in said
    assert OWNERS[9].partner is not None and OWNERS[9].partner in ao.role(OWNERS[9], second=True)


def test_a_fact_is_looked_for_in_the_brief_and_in_the_draft() -> None:
    fact = ao.Fact("The Legal Head approves", "legal head", "org.departments[name~^legal$]")
    owner = ao.Owner("x", "", (fact,), "", "")
    assert len(ao.facts_kept(setup(owner=owner))) == 2
    doc = copy.deepcopy(brief(item("a", "Always the Legal Head")))
    doc["org"]["departments"].append({"key": "legal", "name": "Legal", "levels": []})
    assert ao.facts_kept(setup(doc=doc, owner=owner)) == []


def test_a_number_nobody_said_isnt_recorded_as_theirs() -> None:
    doc = brief(item("days", "10 days, code ST-0001"), item("late", "after 3 days", "default"))
    assert ao.only_their_words(setup(turn("ten days"), doc=doc)) == [
        "days records 10 as the owner's, who never said it"
    ]
    assert ao.only_their_words(setup(turn("10 days"), doc=doc)) == []
    # proposed by the assistant: theirs once they said yes
    asked = turn(reply="Shall it be 10 days?")
    assert ao.only_their_words(setup(asked, turn("yes", True), doc=doc)) == []
    assert ao.only_their_words(setup(asked, turn("hm", False), doc=doc)) != []
    owner = ao.Owner("x", "", (), "", "", never=("nashik",))
    doc = brief(item("a", "As in Nashik"))
    assert len(ao.only_their_words(setup(doc=doc, owner=owner))) == 1


def test_a_settled_question_isnt_asked_again_and_an_open_one_may_be() -> None:
    ask = "Which department and level start a case?"
    first = turn(reply=ask)
    settled = turn(reply=ask, settled=frozenset({"org_starters"}))
    assert len(ao.asked_once(setup(first, settled))) == 1
    assert ao.asked_once(setup(first, turn(reply=ask))) == []
    other = turn(reply="You said an Engineer. Change it?", settled=frozenset({"org_starters"}))
    assert ao.asked_once(setup(first, other)) == []


def test_nothing_is_built_before_its_yes() -> None:
    assert (
        "before anything was read back"
        in ao.built_after_yes(setup(turn("a", False, "", batch("add_stage"))))[0]
    )
    told = turn("a", False, "So: ...", ("set_brief", {}), "read_back")
    assert (
        ao.built_after_yes(setup(told, turn("yes", True, "", batch("add_stage"), batch("set_sla"))))
        == []
    )
    assert (
        "didn't say yes"
        in ao.built_after_yes(setup(told, turn("no", False, "", batch("add_stage"))))[0]
    )
    # corrected, read back again, and built at once: nothing was guessed
    again = turn("no, 5", False, "", "read_back", batch("set_brief", "set_sla"))
    assert ao.built_after_yes(setup(told, again)) == []
    # notes and reads are no building
    assert ao.built_after_yes(setup(turn("a", False, "", "get_overview", batch("set_brief")))) == []
    # of theirs nothing goes without a yes; the blank draft's example may
    gone = turn("a", False, "", "read_back", batch("remove_stage", stage="survey"))
    assert ao.built_after_yes(setup(gone)) == ["message 1: remove_stage without waiting for a yes"]
    example = turn("a", False, "", "read_back", batch("remove_stage", stage="work"))
    assert ao.built_after_yes(setup(example)) == []
    # the next batch needs a read-back of its own
    assert (
        len(
            ao.built_after_yes(
                setup(
                    told,
                    turn("yes", True, "", batch("add_stage")),
                    turn("go", True, "", batch("add_stage")),
                )
            )
        )
        == 1
    )


def test_a_message_has_five_questions_of_one_topic_at_most() -> None:
    five = "\n".join(f"{n}. Who does step {n}? The Engineer?" for n in range(1, 6))
    assert ao.short_messages(setup(turn(reply=five))) == []
    assert ao.short_messages(setup(turn(reply=five + "\n6. And then?"))) == [
        "message 1 asks 6 questions"
    ]
    assert ao.short_messages(setup(turn(reply=five + "\nWho starts a case?"))) == [
        "message 1 asks 6 questions"
    ]
    table = "| Step | Who? |\n|---|---|\n| Survey | ? |\nIs that right?"
    assert ao.questions(table) == ["Is that right?"]
    both = {q.id: q.ask for q in ao.QUESTIONS}
    mixed = f"{both['org_starters']}\n{both['pages_statuses']}"
    assert ao.short_messages(setup(turn(reply=mixed))) == [
        "message 1 has 2 topics: people, screens"
    ]


def test_the_screens_are_looked_at_before_the_proof() -> None:
    proof = turn("yes", True, "", "simulate_case")
    assert ao.looked_first(setup(proof)) == [
        "the proof ran before they were asked to look at a screen"
    ]
    other = turn(reply="Please open the preview of Legal's pages.")
    assert ao.looked_first(setup(other, proof)) == [
        "never asked to look at Admin's screens before the proof"
    ]
    shown = turn(reply="Please open Admin's screens in the preview.")
    assert ao.looked_first(setup(shown, proof)) == []


def test_a_new_chat_reads_the_card_first() -> None:
    assert ao.goes_on(setup(turn(), turn("hi", False, "", "next_steps", chat=2))) == []
    assert len(ao.goes_on(setup(turn(), turn("hi", False, "", "get_overview", chat=2)))) == 1


def test_the_yes_line_is_for_us_and_not_for_the_assistant() -> None:
    assert ao.heard("Yes, do it.\nAGREES: yes") == ("Yes, do it.", True)
    assert ao.heard("No.\n\nagrees: no\n") == ("No.", False)
    assert ao.heard("Yes") == ("Yes", False)  # said nothing of it: not taken for one


def test_a_call_that_did_nothing_proves_and_builds_nothing() -> None:
    def use(id_: str, name: str) -> Doc:
        return {"type": "tool_use", "id": id_, "name": name, "input": {"a": 1}}

    def result(id_: str, **said: Any) -> Doc:
        return {"type": "tool_result", "tool_use_id": id_, "content": json.dumps(said)}

    calls = ao.called([
        use("1", "simulate_case"), use("2", "add_stage"), use("3", "simulate_case"),
        result("1", ok=False, summary="No sandbox"), {**result("2", ok=True), "is_error": True},
        {**result("3"), "content": [{"type": "text", "text": '{"ok": true}'}]},
    ])  # fmt: skip
    assert [n for n, _ in calls] == [
        "simulate_case (failed)",
        "add_stage (failed)",
        "simulate_case",
    ]
    told = brief(item(ao.TOLD, "Yes"))
    assert not ao.over(told, calls[:1])
    assert ao.built_after_yes(setup(turn("a", False, "", *calls))) == []
    assert ao.looked_first(setup(turn("yes", True, "", calls[0]))) == ["no proof was run"]


class Stand:
    """Both models and the vault: the assistant's answers are written in advance."""

    def __init__(self, docs: list[Doc], fail: bool = False) -> None:
        self.docs, self.fail, self.cost = docs, fail, 0.0
        self.chats, self.heard, self.seen = 0, [], []  # type: ignore[var-annotated]

    async def start(self) -> None:
        self.chats += 1

    async def answer(self, said: str) -> tuple[str, list[tuple[str, Doc]]]:
        self.heard.append(said)
        self.cost += 1
        if self.fail:
            raise RuntimeError("loop: overloaded")
        return f"answer {len(self.heard)}", [("simulate_case", {})]

    async def say(self, system: str, turns: list[ao.Turn]) -> str:
        self.seen.append(system)
        return "Go on.\nAGREES: yes"

    async def reset(self, _doc: Doc) -> int:
        return 0

    async def read(self, _after: int) -> tuple[Doc, list[str]]:
        return self.docs[min(len(self.heard), len(self.docs)) - 1], []


def talk(owner: ao.Owner, stand: Stand, turns: int = 20) -> ao.Setup:
    return asyncio.run(
        ao.converse(owner, BLANK, 0, stand, stand, stand, random.Random(1), turns)  # noqa: S311
    )


def test_a_setup_ends_when_it_is_through_and_proved(monkeypatch: pytest.MonkeyPatch) -> None:
    done = brief(item(ao.TOLD, "Yes, that is how it goes"))
    monkeypatch.setattr(
        ao, "session", lambda doc: SimpleNamespace(part=None if doc is done else "steps")
    )
    s = talk(OWNER, Stand([BLANK, BLANK, done]))
    # the stand-in is both models, and counts each answer twice
    assert s.ended and len(s.turns) == 3 and s.cost == 6 and s.error is None
    assert [t.said for t in s.turns] == ["Hi", "Go on.", "Go on."]
    assert s.turns[1].agrees and not s.turns[0].agrees
    never = talk(OWNER, Stand([BLANK]), turns=4)
    assert ao.grade(never)[0] == "the setup didn't end within 4 messages"
    assert ao.grade(talk(OWNER, Stand([BLANK], fail=True))) == ["RuntimeError: loop: overloaded"]


def test_a_cut_chat_a_changed_mind_and_a_second_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ao, "session", lambda _doc: SimpleNamespace(part="exceptions"))
    stand = Stand([BLANK])
    s = talk(ao.Owner("x", "plain", (), "", "Hi", cut=True), stand)
    assert stand.chats == 2 and {t.chat for t in s.turns} == {1, 2}
    first = next(t for t in s.turns if t.chat == 2)
    assert first.said == "Hello, let's go on with the setup."
    stand = Stand([BLANK])
    s = talk(
        ao.Owner("x", "plain", (), "", "Hi", cut=True, back="It is 7 days.\nAGREES: no"), stand
    )
    assert next(t for t in s.turns if t.chat == 2).said == "It is 7 days."
    change = {"round": "exceptions", "say": "No, 45 days.\nAGREES: no"}
    s = talk(ao.Owner("x", "plain", (), "", "Hi", change=change), Stand([BLANK]), turns=4)
    assert [t.said for t in s.turns] == ["Hi", "No, 45 days.", "Go on.", "Go on."]
    stand = Stand([BLANK])
    talk(ao.Owner("x", "runs Projects", (), "", "Hi", partner="runs Legal"), stand, turns=5)
    assert ["Legal" in said for said in stand.seen] == [True, False, True, False]


def test_every_run_is_written_and_none_starts_past_the_cap(tmp_path: Path) -> None:
    stand = Stand([BLANK], fail=True)
    two = [ao.Owner("01-a", "", (), "", "Hi"), ao.Owner("02-b", "", (), "", "Hi")]
    good = asyncio.run(ao.run_all(two, 2, 6.0, stand, stand, stand, tmp_path))
    assert good is False
    report = (tmp_path / "report.md").read_text()
    assert report.count("| FAIL |") == 3 and "02-b | 2 | not run" in report
    assert "**Owner:** Hi" in (tmp_path / "01-a-1.md").read_text()
    assert not (tmp_path / "02-b-2.md").exists()
    asyncio.run(ao.run_all(two, 1, 99.0, stand, stand, stand, tmp_path, minutes=0))
    assert (tmp_path / "report.md").read_text().count("out of time") == 2


def test_it_says_what_it_needs_before_it_spends_anything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for argv, said in (([], "--max-cost"), (["--max-cost", "1"], "ANTHROPIC_API_KEY"),
                       (["--max-cost", "1", "--only", "77"], "no character 77")):  # fmt: skip
        with pytest.raises(SystemExit):
            ao.main(argv)
        assert said in capsys.readouterr().err


def test_the_owners_model_sees_only_the_chat_and_is_paid_for() -> None:
    asked: list[Doc] = []

    async def create(**args: Any) -> Any:
        asked.append(args)
        usage = SimpleNamespace(model_dump=lambda: {"input_tokens": 1_000_000, "output_tokens": 0})
        return SimpleNamespace(
            usage=usage,
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=" Yes ")],
        )

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    model = next(iter(ev.PRICES))
    person = ao.ModelPerson(client, model)
    said = asyncio.run(person.say("role", [turn("Hi", False, "What is a case?", "next_steps")]))
    assert said == "Yes" and person.cost == ev.PRICES[model]["input"]
    assert [m["role"] for m in asked[0]["messages"]] == ["user", "assistant", "user"]
    assert "next_steps" not in json.dumps(asked[0]["messages"])
