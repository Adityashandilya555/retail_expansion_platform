"""Issue 494: the limits in force, as a case takes them. The page and a real case:
test_limits_integration.py."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import limits, recheck, words

WORKFLOW = {
    "limits": {
        "cfo_above": {"label": "CFO approves above", "value": 100, "min": 10, "max": 500},
        "visits": {"label": "Visits", "value": 2.5},
    }
}


@pytest.mark.parametrize(
    ("changed", "now"),
    [
        (None, 100),  # never, or back to the published one
        (Decimal(200), 200),
        (Decimal("99.5"), 99.5),
        (Decimal(501), 100),  # a later publish narrowed the bounds
        (Decimal(9), 100),
    ],
)
def test_the_value_in_force(changed: Any, now: float) -> None:
    found = limits.in_force(WORKFLOW["limits"]["cfo_above"], changed)
    assert (found, type(found)) == (now, type(now))


def test_a_case_takes_every_limit_of_its_release() -> None:
    class Conn:
        async def execute(self, _: Any, params: dict[str, Any]) -> list[Any]:
            assert params == {"k": ["cfo_above", "visits"]}
            return [SimpleNamespace(key="cfo_above", new=Decimal(200))]

    conn: Any = Conn()
    assert asyncio.run(limits.current(conn, WORKFLOW)) == {
        "zm_limit__cfo_above": 200,
        "zm_limit__visits": 2.5,
    }
    ctx: Any = None  # a release without limits reads nothing
    assert asyncio.run(limits.at_start(ctx, {"flows": []})) == {}


def test_a_rule_on_a_limit_in_words_and_on_running_cases() -> None:
    rule = {"field": "rent", "op": "gt", "value": {"limit": "cfo_above"}}
    said = words.rule_words(rule, {"rent": {"label": "Rent"}})
    assert said == "Rent is more than the limit cfo_above"
    types = {"rent": "currency"}
    assert recheck.Facts({"rent": 150, "zm_limit__cfo_above": 200}, types, {}).holds(rule) is False
    assert recheck.Facts({"rent": 150}, types, {}).holds(rule) is None  # it holds none: not known
