"""#56: which cases a user sees, by their level's scope."""

from typing import Any

import pytest

from zm_api import scope


def org(**scopes: dict[int, str]) -> dict[str, Any]:
    return {
        "org": {
            "departments": [
                {
                    "key": d,
                    "name": d,
                    "levels": [
                        {"n": n, "name": f"L{n}", **({"scope": sc} if sc else {})}
                        for n, sc in lv.items()
                    ],
                }
                for d, lv in scopes.items()
            ]
        }
    }


@pytest.mark.parametrize(
    ("levels", "admin", "want"),
    [
        ({"legal": 1}, False, "own"),
        ({"legal": 2}, False, "department"),
        ({"bd": 1}, False, "all"),  # a level with no scope set: all
        ({"legal": 1, "bd": 1}, False, "all"),  # the widest of their levels
        ({"legal": 1}, True, "all"),  # a client admin sees every case
        ({}, False, "own"),  # no membership, once any level restricts
    ],
)
def test_scope_of(levels: dict[str, int], admin: bool, want: str) -> None:
    wf = org(legal={1: "own", 2: "department"}, bd={1: None})
    assert scope.scope_of(wf, levels, admin) == want


def test_a_release_that_restricts_nothing_keeps_v1() -> None:
    wf = org(legal={1: None, 2: "all"})
    assert scope.scope_of(wf, {}, False) == "all"
    assert scope.scope_of(None, {"legal": 1}, False) == "all"  # nothing published


class S:
    def __init__(self, department: str, state: str) -> None:
        self.department, self.state = department, state


def test_admits() -> None:
    reached = scope.reached([S("bd", "done"), S("legal", "open"), S("design", "queued")])
    assert reached == {"bd", "legal"}
    own = scope.Viewer("own", frozenset({"legal"}), frozenset({"MX-0001"}))
    assert own.admits("MX-0001", set()) and not own.admits("MX-0002", reached)
    dept = scope.Viewer("department", frozenset({"legal"}), frozenset())
    assert dept.admits("MX-0002", reached) and not dept.admits("MX-0003", {"bd"})
    assert scope.Viewer("all").admits("MX-0009", set())
