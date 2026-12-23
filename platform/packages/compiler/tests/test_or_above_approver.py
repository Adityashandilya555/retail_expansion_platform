"""Issue 502: an approval step for a level may accept the levels above it too."""

import xml.etree.ElementTree as ET
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import validate
from zm_schema.approvals import approver_levels, step_ids

from .conftest import doc
from .test_role_approver import OP, _tasks, role_chain

BD = [1, 2, 3, 4]


def step(level: int, or_above: bool | None = None, department: str = "bd") -> dict[str, Any]:
    above = {} if or_above is None else {"or_above": or_above}
    return {"approver": {"department": department, "level": level, **above}}


@pytest.mark.parametrize(
    ("chain", "want"),
    [
        ([step(2)], [[2]]),  # as before: exactly that level
        ([step(2, False)], [[2]]),
        ([step(2, True)], [[2, 3, 4]]),
        ([step(4, True)], [[4]]),
        # L3 has its own step after: taking both would bar them from the second
        ([step(2, True), step(3, True)], [[2, 4], [3, 4]]),
        ([step(2, True), step(3, department="legal")], [[2, 3, 4], [3]]),
        ([step(3), step(2, True)], [[3], [2, 3, 4]]),  # an earlier step leaves nobody out
    ],
)
def test_who_may_do_a_level_step(chain: list[dict[str, Any]], want: list[list[int]]) -> None:
    assert [approver_levels(chain, i, BD) for i in range(len(chain))] == want


def approvals(*chain: dict[str, Any], sla: dict[str, Any] | None = None) -> dict[str, ET.Element]:
    """The compiled approval steps of BD's task; BD has levels 1 to 3."""
    data = role_chain(sla=sla)
    bd = next(d for d in data["org"]["departments"] if d["key"] == "bd")
    bd["levels"] = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]
    data["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"] = list(chain)
    assert validate(data) == []
    tasks = _tasks(compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"])
    return {k: tasks[k] for k in step_ids("bd_task", chain)}


def test_the_levels_above_are_candidates_and_the_steps_id_and_name_stay() -> None:
    [exact] = approvals(step(2)).values()
    [open_] = approvals(step(2, True)).values()
    assert exact.get(OP + "candidateGroups") == "bd__L2"
    assert open_.get(OP + "candidateGroups") == "bd__L2,bd__L3"
    assert (open_.get("id"), open_.get("name")) == (exact.get("id"), exact.get("name"))


def test_a_reassign_escalation_takes_it_from_every_level() -> None:
    legal = {"department": "legal", "level": 2}
    sla = {"due": "P2D", "escalate": [{"after": "P1D", "to": legal, "action": "reassign"}]}
    [task] = approvals(step(2, True), sla=sla).values()
    xml = ET.tostring(task).decode()
    for group in ("bd__L2", "bd__L3"):
        assert f"deleteCandidateGroup('{group}')" in xml
    assert "addCandidateGroup('legal__L2')" in xml
