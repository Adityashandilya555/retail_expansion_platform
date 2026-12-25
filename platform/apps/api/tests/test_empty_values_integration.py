"""What a rule answers when a field it reads is empty (issue 492), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

The amount of a case is optional. The LOI needs Budget's approval above 10 lakh, and without an
amount too (`if_empty: match`). Payment is skipped up to 10 lakh; with no amount the case stops
and Legal L3 gives it first. The unit side: test_empty_values_unit.py.
"""

from typing import Any

import pytest

from .conftest import eventually
from .test_people import workflow as people_workflow
from .test_rule_people_integration import PEOPLE, World, env, world  # noqa: F401

pytestmark = pytest.mark.integration

ASK = {"ask": {"department": "legal", "level": 3}}
DESIGN = {"department": "design", "level": 1}
LAKH_10 = 1_000_000


def workflow() -> dict[str, Any]:
    doc = people_workflow()
    doc["fields"] |= {
        "amount": {"type": "currency", "label": "Amount"},
        "offered": {"type": "date", "label": "Offered"},
        "signed": {"type": "date", "label": "Signed"}
        | {"validate": {"min_date": {"field": "offered"}}},
        "deposit": {"type": "yes_no", "label": "Deposit paid"},
        "place": {"type": "address", "label": "Place"},
    }
    flow = doc["flows"][0]
    rows = [[{"field": k}] for k in ("amount", "offered", "signed", "deposit", "place")]
    doc["forms"][flow["start"]["form"]]["sections"].append(
        {"key": "deal", "title": "Deal", "rows": rows}
    )
    flow["start"]["performers"] = [DESIGN]
    above = {"field": "amount", "op": "gt", "value": LAKH_10, "if_empty": "match"}
    chain = [{"approver": {"department": "budget", "level": 1}, "when": above}]
    late = {"field": "signed", "op": "on_or_after", "value": "2027-04-01", "if_empty": ASK}
    unpaid = {"any": [{"field": "deposit", "op": "is_empty"}, late]}
    flow["stages"][0]["tasks"] = [
        {"id": "loi", "name": "LOI", "performer": DESIGN, "approval": {"chain": chain}},
        {
            "id": "pay",
            "name": "Payment",
            "performer": DESIGN,
            "skip_if": {"field": "amount", "op": "lte", "value": LAKH_10, "if_empty": ASK},
        },
        {
            "key": "checks",
            "name": "Checks",
            "mode": "all",
            "branches": [
                {"label": "Late", "when": late, "steps": [step("late")]},
                {"label": "Unpaid", "when": unpaid, "steps": [step("deposit_due")]},
            ],
            "otherwise": [step("file")],
        },
        step("visit", skip_if={"field": "place", "op": "is_empty"}),
        step("wrap_up"),
    ]
    return doc


def step(key: str, **more: Any) -> dict[str, Any]:
    return {"id": key, "name": key.replace("_", " ").title(), "performer": DESIGN, **more}


def waits_for(w: World, code: str) -> dict[str, list[str]]:
    """Who has an open step of the case, and which."""
    found = {p: w.get(p, f"/app/tasks?case={code}") for p in PEOPLE}
    return {p: sorted(t["name"] for t in ts) for p, ts in found.items() if ts}


def now(w: World, code: str, expected: dict[str, list[str]]) -> None:
    assert eventually(lambda: waits_for(w, code) == expected or None), waits_for(w, code)


def test_no_amount_goes_to_the_approver_and_then_asks_for_it(world: World) -> None:  # noqa: F811
    code = world.start("asha")
    world.submit("asha", code)
    # acceptance: `amount > 10L` with `if_empty: match`, no amount: the approval runs
    now(world, code, {"finn": ["LOI: Budget L1 approval"]})
    world.submit("finn", code, "approve")
    # the skip rule turns on the amount: the case stops and Legal L3 is asked
    now(world, code, {"sup": ["Payment"]})
    opened = world.step("sup", code)
    assert list(opened["form"]["schema"]["properties"]) == ["amount"]
    refused = world.http.post(
        f"/app/tasks/{opened['task']['id']}/submit",
        json={"values": {}, "outcome": None},
        headers={**world.auth("sup"), "Idempotency-Key": "492-blank"},
    )
    assert refused.status_code == 422, refused.text
    world.submit("sup", code, amount=LAKH_10 + 1)
    now(world, code, {"asha": ["Payment"]})  # it isn't skipped: the rule was read again
    found = world.get("sup", f"/app/cases/{code}/history")["entries"]
    [told] = [e for e in found if e["field"] == "amount"]
    assert told["new"] == LAKH_10 + 1


def test_a_small_amount_needs_neither(world: World) -> None:  # noqa: F811
    """No deposit answer opens one branch whatever the date; the other still turns on the date."""
    code = world.start("asha", amount=5, place={"text": "1 MG Road"})
    world.submit("asha", code)
    now(world, code, {"sup": ["Checks"]})  # no approval, no payment
    world.submit("sup", code, signed="2027-03-31")
    now(world, code, {"asha": ["Deposit Due"]})  # not late, but unpaid
    world.submit("asha", code)
    now(world, code, {"asha": ["Visit"]})  # the engine knows there is an address


def test_a_filled_case_asks_nobody(world: World) -> None:  # noqa: F811
    code = world.start("asha", amount=5, signed="2027-03-31", deposit=False)
    world.submit("asha", code)
    now(world, code, {"asha": ["File"]})  # a No is an answer, not an empty one
    world.submit("asha", code)
    now(world, code, {"asha": ["Wrap Up"]})  # no address: no visit


def test_a_date_asked_for_is_held_to_the_cases_own(world: World) -> None:  # noqa: F811
    """Review of #624: the step's form has only the date asked for, so its limit was dropped."""
    code = world.start("asha", amount=5, deposit=False, offered="2027-01-10")
    world.submit("asha", code)
    now(world, code, {"sup": ["Checks"]})
    opened = world.step("sup", code)
    assert opened["given"] == {"offered": "2027-01-10"}

    def send(key: str, **values: str) -> Any:
        return world.http.post(
            f"/app/tasks/{opened['task']['id']}/submit",
            json={"values": values, "outcome": None},
            headers={**world.auth("sup"), "Idempotency-Key": key},
        )

    early = send("492-early", signed="2027-01-09")
    assert early.status_code == 422, early.text
    [error] = early.json()["errors"]
    assert (error["path"], error["message"]) == ("/signed", "On or after 2027-01-10")
    assert send("492-forged", signed="2027-01-09", offered="2020-01-01").status_code == 422
    taken = send("492-on", signed="2027-01-10")
    assert taken.status_code == 200, taken.text
    now(world, code, {"asha": ["File"]})
    found = world.get("sup", f"/app/cases/{code}/history")["entries"]
    assert [e["new"] for e in found if e["field"] == "offered"] == ["2027-01-10"]
