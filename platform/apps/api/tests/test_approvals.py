"""#52 without the stack: approval steps, reasons, chain progress and labels."""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from zm_api import approvals
from zm_api.errors import FormInvalid

QSR = json.loads(
    (Path(__file__).resolve().parents[3] / "packages/templates/qsr/workflow.json").read_text()
)
L2, L3 = "qsr_licences__appr_legal_L2", "qsr_licences__appr_legal_L3"


def qsr(**approval: Any) -> dict[str, Any]:
    wf = copy.deepcopy(QSR)
    stage = next(s for f in wf["flows"] for s in f["stages"] if s["key"] == "statutory")
    stage["tasks"].insert(
        0,
        {"id": "qsr_dd", "name": "Due diligence", "performer": {"department": "legal", "level": 1}},
    )
    stage["tasks"][1]["approval"].update(approval)
    return wf


def d(key: str, outcome: str | None, at: int) -> dict[str, Any]:
    return {
        "task_def_key": key,
        "outcome": outcome,
        "submitted_by": None,
        "name": f"by {key[-2:]}",
        "created_at": datetime(2026, 11, at, tzinfo=UTC),
    }


def test_a_step_knows_its_task_targets_and_reasons() -> None:
    wf = qsr(send_back_to=["qsr_licences", "qsr_dd"], reject_reasons=[{"id": "t", "label": "T"}])
    step = approvals.step_of(wf, L3)
    assert step is not None and step.ids == [L2, L3]
    assert step.targets() == [
        {"task_id": "qsr_licences", "name": "Statutory licences"},
        {"task_id": "qsr_dd", "name": "Due diligence"},
    ]
    assert approvals.step_of(wf, "qsr_licences") is None
    assert approvals.step_of(wf, "qsr_licences__appr_legal_L9") is None
    one = approvals.step_of(qsr(), L2)
    assert one is not None and [t["task_id"] for t in one.targets()] == ["qsr_licences"]


def test_chain_progress_is_the_current_round() -> None:
    step = approvals.step_of(qsr(), L3)
    assert step is not None
    # L2 approved, L3 sent back, the task again: a new round, both pending
    first = [d("qsr_licences", None, 1), d(L2, "approve", 2), d(L3, "send_back", 3)]
    assert [x.status for x in approvals.chain(step, first)] == ["approved", "sent_back"]
    again = [*first, d("qsr_licences", None, 4)]
    assert [x.status for x in approvals.chain(step, again)] == ["pending", "pending"]
    later = [*again, d(L2, "approve", 5)]
    chain = approvals.chain(step, later)
    assert [x.status for x in chain] == ["approved", "pending"]
    assert chain[0].by_name == "by L2" and chain[0].at == datetime(2026, 11, 5, tzinfo=UTC)
    assert approvals.status_of("send_back__qsr_dd") == "sent_back"
    assert approvals.status_of("reject") == "rejected"
    # sent back to another step (the due diligence), that step, then the task: a new round
    other = [*later, d(L3, "send_back__qsr_dd", 6), d("qsr_dd", None, 7)]
    assert [x.status for x in approvals.chain(step, other)] == ["approved", "sent_back"]
    redone = [*other, d("qsr_licences", None, 8)]
    assert [x.status for x in approvals.chain(step, redone)] == ["pending", "pending"]


def test_a_conditional_step_the_open_one_is_past_shows_skipped() -> None:
    wf = qsr()
    chain = next(
        t for f in wf["flows"] for s in f["stages"] for t in s["tasks"] if t.get("approval")
    )["approval"]["chain"]
    chain[0]["when"] = {"field": "city", "op": "eq", "value": "Pune"}  # #217
    step = approvals.step_of(wf, L3)
    assert step is not None
    started = [d("qsr_licences", None, 1)]
    links = approvals.chain(step, started, current_step=L3)
    assert [x.status for x in links] == ["skipped", "pending"]
    assert [x.name for x in links] == ["legal L2", "legal L3"]
    # without the open step, an undecided one is still pending
    assert [x.status for x in approvals.chain(step, started)] == ["pending", "pending"]


def test_a_repeated_approver_gets_its_own_step() -> None:
    """The same department and level twice in a chain: the compiler's `_<i>` id for the second."""
    wf = qsr()
    task = next(
        t for f in wf["flows"] for s in f["stages"] for t in s["tasks"] if t["id"] == "qsr_licences"
    )
    task["approval"]["chain"].append({"department": "legal", "level": 2})
    step = approvals.step_of(wf, f"{L2}_2")
    assert step is not None and step.ids == [L2, L3, f"{L2}_2"]
    links = approvals.chain(step, [d("qsr_licences", None, 1), d(L2, "approve", 2)])
    assert [x.status for x in links] == ["approved", "pending", "pending"]


@pytest.mark.parametrize(
    ("outcome", "reason", "message"),
    [
        ("reject", None, "Pick a reason"),
        ("reject", "nope", "Not one of this step's reasons"),
        ("approve", "t", "Only a rejection takes a reason"),
    ],
)
def test_reasons_are_checked(outcome: str, reason: str | None, message: str) -> None:
    wf = qsr(reject_reasons=[{"id": "t", "label": "T"}])
    with pytest.raises(FormInvalid) as e:
        approvals.check_reason(wf, L2, outcome, reason)
    assert [(x.path, x.message) for x in e.value.errors or []] == [("/reason", message)]


def test_without_reasons_a_rejection_needs_none_and_other_tasks_take_none() -> None:
    approvals.check_reason(qsr(), L2, "reject", None)
    approvals.check_reason(qsr(reject_reasons=[{"id": "t", "label": "T"}]), L2, "reject", "t")
    with pytest.raises(FormInvalid):
        approvals.check_reason(qsr(), "qsr_licences", "reject", "t")


def with_failed(**button: Any) -> dict[str, Any]:
    """QSR with a Failed button on the site sign-off that rejects the case."""
    wf = qsr()
    task = next(
        t for s in wf["flows"][0]["stages"] for t in s["tasks"] if t["id"] == "qsr_site_signoff"
    )
    task["outcomes"] = [{"id": "ok", "label": "OK"}, {"id": "failed", "label": "Failed"} | button]
    return wf


def test_a_button_that_rejects_the_case_takes_a_reason() -> None:
    """Issue 552: a task's `@reject` button is a rejection too; its other buttons are not."""
    title = {"id": "title", "label": "Title not clear"}
    wf = with_failed(to="@reject", reject_reasons=[title])
    approvals.check_reason(wf, "qsr_site_signoff", "failed", "title")
    approvals.check_reason(wf, "qsr_site_signoff", "ok", None)
    for outcome, reason in (("failed", None), ("failed", "nope"), ("ok", "title")):
        with pytest.raises(FormInvalid):
            approvals.check_reason(wf, "qsr_site_signoff", outcome, reason)
    assert approvals.reason_label(wf, "qsr_site_signoff", "failed", "title") == "Title not clear"
    approvals.check_reason(with_failed(to="@reject"), "qsr_site_signoff", "failed", None)


def test_which_decisions_reject_the_whole_case() -> None:
    """Issue 552: a button by where it goes; an approval by `on_reject`, which its release's schema
    version reads when it was left out (a published release is never migrated)."""
    assert approvals.rejects_case(with_failed(to="@reject"), "qsr_site_signoff", "failed")
    assert not approvals.rejects_case(with_failed(to="@reject"), "qsr_site_signoff", "ok")
    assert not approvals.rejects_case(with_failed(to="@close"), "qsr_site_signoff", "failed")
    assert approvals.rejects_case(qsr(), L2, "reject")
    assert not approvals.rejects_case(qsr(), L2, "approve")
    assert not approvals.rejects_case(qsr() | {"schema_version": 7}, L2, "reject")
    assert not approvals.rejects_case(qsr(on_reject="end_stage"), L2, "reject")


def test_a_stages_rejection_counts_where_its_release_says_what_the_others_do() -> None:
    """Issue 552: a case on an older release keeps the history it had."""
    old, new = qsr(on_reject="end_stage"), qsr(on_reject="end_stage", others="stop")
    assert not approvals.rejects(old, L2, "reject")
    assert approvals.rejects(new, L2, "reject") and not approvals.rejects(new, L2, "approve")
    assert approvals.rejects(qsr(), L2, "reject")
    button = with_failed(to="@reject_stage")
    assert approvals.rejects(button, "qsr_site_signoff", "failed")
    assert approvals.rejects_stage(old, L2, "reject")
    assert approvals.rejects_stage(button, "qsr_site_signoff", "failed")
    assert not approvals.rejects_stage(with_failed(to="@reject"), "qsr_site_signoff", "failed")
    assert not approvals.rejects_stage(qsr(), L2, "reject")


def test_labels() -> None:
    wf = qsr(
        send_back_to=["qsr_licences", "qsr_dd"], reject_reasons=[{"id": "t", "label": "Title"}]
    )
    assert approvals.outcome_label(wf, L3, "send_back__qsr_dd") == "Send back to Due diligence"
    assert approvals.outcome_label(wf, L3, "approve") == "Approve"
    assert approvals.outcome_label(wf, "qsr_licences", None) is None
    assert approvals.reason_label(wf, L2, "reject", "t") == "Title"
    assert (
        approvals.reason_label(wf, L2, "reject", "gone") == "gone"
    )  # a reason removed since: its id


def test_a_rule_approver_is_named_by_its_tables_name() -> None:
    """#228: as the compiler names the engine task, by the table's name, not its key."""
    path = Path(__file__).parents[3] / "packages/schema/tests/valid/rule_tables.json"
    wf = json.loads(path.read_text())
    step = approvals.step_of(wf, "confirm__appr_rule_approver_matrix_level")
    assert step is not None and step.rules == {"approver_matrix": "Capex approver matrix"}
    [link] = approvals.chain(step, [])
    assert link.name == "Chosen by Capex approver matrix"


def test_a_role_step_is_named_by_the_role_and_has_no_level() -> None:
    """Issue 509: chain status names a role step by the role, with no department or level."""
    wf = qsr()
    wf["org"]["roles"] = [{"key": "business_admin", "name": "Business admin"}]
    stage = next(s for f in wf["flows"] for s in f["stages"] if s["key"] == "statutory")
    stage["tasks"][1]["approval"]["chain"].append({"approver": {"role": "business_admin"}})
    key = "qsr_licences__appr_role_business_admin"
    step = approvals.step_of(wf, key)
    assert step is not None and step.ids == [L2, L3, key]
    last = approvals.chain(step, [d(L2, "approve", 1), d(L3, "approve", 2)])[-1]
    assert (last.name, last.department, last.level, last.status) == (
        "Business admin",
        None,
        None,
        "pending",
    )


def test_a_task_decides_when_it_approves_or_offers_buttons() -> None:
    pick = {"id": "pick", "outcomes": [{"id": "yes"}, {"id": "no"}]}
    ask = {"id": "ask", "outcomes": [{"id": "ok"}]}
    wf = {"flows": [{"key": "f", "stages": [{"key": "s", "tasks": [pick, ask]}]}]}
    assert approvals.decides(wf, "pick")
    assert not approvals.decides(wf, "ask") and not approvals.decides(wf, "gone")
