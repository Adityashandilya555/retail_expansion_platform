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


def test_the_field_changes_only_for_an_l2_of_every_department_it_assigns_steps_in() -> None:
    """project_exec assigns Project's steps and Management's fc_actuals: a Management L2 moving
    fc_actuals moves that step only, never who does the Project steps."""
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    assert reassign.field_departments(doc, flow, "project_exec") == {"project", "management"}
    assert reassign.field_departments(doc, flow, "design_exec") == {"design"}
    assert reassign.may_reassign(doc, flow, "fc_actuals", {"management": 2})
    assert not reassign.changes_the_field(doc, flow, "project_exec", {"management": 2})
    assert not reassign.changes_the_field(doc, flow, "project_exec", {"project": 2})
    assert reassign.changes_the_field(doc, flow, "project_exec", {"project": 2, "management": 3})
    assert reassign.changes_the_field(doc, flow, "design_exec", {"design": 2})
