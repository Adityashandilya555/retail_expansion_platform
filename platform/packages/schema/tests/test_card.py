"""Issue 689: the card a reply starts from, and words noted before anybody agreed to them."""

import copy
from typing import Any

import pytest

from zm_schema import coverage
from zm_schema.card import SIZE, card, rounds
from zm_schema.session import QUESTIONS, round_of, session

from .test_session import four_and_five, item, template

HALF = "CFO above 10 lakh, for Mumbai not sure"


def note(doc: dict[str, Any], key: str, part: str, words: str) -> None:
    items = [i for i in doc["brief"]["items"] if i["id"] != key]
    one = {"id": key, "part": part, "ask": "When is it needed?", "state": "open", "answer": words}
    doc["brief"]["items"] = [*items, one]


def settled(*parts: str) -> dict[str, Any]:
    doc = template("blank")
    doc["brief"] = {"items": [item(q.id, q.part) for q in QUESTIONS if q.part in parts]}
    return doc


def ready() -> dict[str, Any]:
    """`four_and_five` with all said but who approves."""
    doc = four_and_five()
    of_late = ("roles", "deadlines")
    doc["brief"]["items"] += [item(q.id, q.part) for q in QUESTIONS if q.part in of_late]
    return doc


def many(n: int) -> dict[str, Any]:
    """`ready` with so many departments: a round as long as they come."""
    doc = ready()
    dept = doc["org"]["departments"][0]
    doc["org"]["departments"] += [dept | {"key": f"d{i}", "name": f"D{i}"} for i in range(n)]
    return doc


def test_the_card_says_where_the_setup_is_and_what_to_ask() -> None:
    doc = settled("central_object", "associated_objects")
    doc["brief"]["items"].append(item("roles_named", "roles"))
    doc["brief"]["items"][0]["answer"] = "A shop, called Store and Stores"
    text = card(doc, "Example Retail")
    assert text is not None
    assert text.startswith(
        "Client: Example Retail\nSetup: round 1 of 5, The thing and the people. 0 settled."
    )
    assert "  - central_name: A shop, called Store and Stores\n" in text
    ask = text.partition("Ask now:\n")[2]
    assert [line.split(":")[0] for line in ask.splitlines()] == [
        "- org_departments", "- org_starters", "- org_people",
    ]  # fmt: skip
    assert "Default: One level for a department you give none." in ask
    assert "not agreed yet" not in text and "For later" not in text


def test_half_an_answer_is_kept_and_its_question_asked_with_it() -> None:
    """F206: a new chat asked as if nothing was said."""
    doc = settled("central_object", "associated_objects", "organisation", "roles", "pages")
    doc["brief"]["items"] += [item("tasks_admin", "tasks"), item("way_normal", "tasks")]
    before = session(doc)
    note(doc, "approvals_when", "approvals", HALF)  # a part that isn't open yet
    text = card(doc, "x")
    assert text is not None and f'- approvals_when (Conditional approvals): "{HALF}"' in text
    assert session(doc).part == before.part  # it settles nothing
    assert any(g.rule.startswith("brief") and g.severity == "error" for g in coverage(doc, set()))

    doc = ready()
    note(doc, "approvals_when", "approvals", HALF)
    found = session(doc)
    assert found.part == "steps"
    [asked] = [q for q in found.ask if q.id == "approvals_when"]
    assert (asked.said, asked.ask) == (HALF, "When is it needed?")
    assert asked.as_dict()["said"] == HALF
    others = [q.as_dict() for q in found.ask if q.id != "approvals_when"]
    assert others and not any("said" in q for q in others)
    text = card(doc, "x")
    assert text is not None and "ask only for what is missing" in text
    agreed = copy.deepcopy(doc)
    agreed["brief"]["items"][-1]["state"] = "answered"
    assert "not agreed yet" not in (card(agreed, "x") or "")


def test_a_long_setup_keeps_to_its_size_and_cuts_no_word_nobody_agreed_to() -> None:
    doc = ready()
    for i in doc["brief"]["items"]:
        i["answer"] = "A long answer. " * 30
    words = "What they said about the money. " * 30
    note(doc, "approvals_when", "approvals", words)
    doc["brief"]["items"].append(item("wish", "pages", "later") | {"answer": "A map. " * 90})
    own = [{"id": f"own_{n}", "part": "approvals", "ask": f"{n}: {'And who signs that? ' * 8}",
            "state": "open"} for n in range(40)]  # fmt: skip
    doc["brief"]["items"] += own
    text = card(doc, "Example Retail")
    assert text is not None and len(text) <= SIZE
    assert " ".join(words.split()) in text
    people = [q for q in QUESTIONS if round_of({"id": q.id}) == "people"]
    assert f"- The thing and the people: {len(people)} answers, in `get_brief`" in text
    assert "For later: 1 items" in text
    shown = text.count("\n- own_")
    assert 0 < shown < 40 and f"- and {40 - shown} more, in `session.ask`" in text


def test_a_long_round_half_answered_keeps_to_its_size_too() -> None:
    doc = many(41)
    doc["brief"]["items"] += [
        item(f"tasks_d{n}", "tasks") | {"answer": "A long answer. " * 20} for n in range(40)
    ]
    text = card(doc, "Example Retail")
    assert text is not None and len(text) <= SIZE
    assert "- tasks_d40: " in text and "answers, in `get_brief`" in text


def test_a_departments_table_is_named_and_not_repeated() -> None:
    doc = ready()
    doc["brief"]["items"] = [i for i in doc["brief"]["items"] if i["id"] != "tasks_admin"]
    text = card(doc, "x")
    assert text is not None and "(show its 9 rows, in `session.ask`)" in text and "'B5'" not in text


def test_a_question_of_the_assistants_own_is_asked_with_its_part() -> None:
    doc = settled("central_object", "associated_objects")
    own = {"id": "org_night", "part": "organisation", "ask": "Who works at night?", "state": "open"}
    doc["brief"]["items"].append(own)
    text = card(doc, "x")
    assert text is not None and "- org_night: Who works at night?" in text
    own["part"] = "pages"  # its turn comes later
    assert "org_night" not in (card(doc, "x") or "")


@pytest.mark.parametrize("key", ["matrix-retail", "qsr"])
def test_a_client_nobody_guides_has_a_card_only_for_what_is_open(key: str) -> None:
    doc = template(key)
    assert card(doc, "x") is None
    doc.setdefault("brief", {}).setdefault("items", [])
    note(doc, "approvals_capex", "approvals", HALF)
    text = card(doc, "x")
    assert text is not None and HALF in text


def test_everything_settled_says_to_build() -> None:
    doc = four_and_five()
    doc["brief"]["items"] += [
        item(q.id, q.part) for q in QUESTIONS if q.part in ("approvals", "roles")
    ]
    doc["brief"]["items"] += [item(q.id, q.part) for q in session(doc).ask]
    assert session(doc).part is None
    text = card(doc, "x")
    assert text is not None and "every round is settled" in text and "Ask now" not in text


def test_the_console_has_each_round_with_what_is_agreed_and_only_said() -> None:
    doc = ready()
    note(doc, "approvals_when", "approvals", HALF)
    found = {r["title"]: r for r in rounds(doc)}
    assert list(found)[0] == "The thing and the people" and len(found) == 5
    steps = found["The steps, one department at a time"]
    assert steps["state"] == "open"
    assert steps["said"] == [{"ask": "When is it needed?", "answer": HALF, "state": "open"}]
    assert found["The thing and the people"]["state"] == "settled"
    assert found["The thing and the people"]["agreed"] and not found["Screens"]["said"]
    assert rounds(template("qsr")) == []  # nobody guides it
