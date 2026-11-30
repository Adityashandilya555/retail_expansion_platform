"""#186 without the stack: which steps can be reassigned, and by whom."""

from zm_api import reassign, tasks

from .test_tasks_unit import matrix_retail


def test_only_a_step_assigned_from_a_field_is_reassignable_and_only_by_its_stage_l2() -> None:
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    assert reassign.assigned_from(flow, "design_recce") == "design_exec"
    assert reassign.assigned_from(flow, "design_recce_review") is None  # a group's step
    assert reassign.assigned_from(flow, "nowhere") is None
    assert reassign.may_reassign(doc, flow, "design_recce", {"design": 2})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"design": 1})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"legal": 2})  # another stage
    assert not reassign.may_reassign(doc, flow, "design_recce_review", {"design": 2})
    assert not reassign.may_reassign(doc, None, "design_recce", {"design": 2})
