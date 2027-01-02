"""Ways a site could slip past a missing approval, wait for good, or be given to the wrong person
(issue 844), each as one story on the real engine. Needs the local stack (`-m integration`)."""

import asyncio
import copy
import time
from typing import Any

import pytest

from zm_api import approval_requests, corrections, migration, missing_approvals, reassign
from zm_api.approval_requests import NEVER_DONE
from zm_api.errors import NotFound
from zm_api.operaton import OperatonClient

from .conftest import eventually
from .test_migration import (
    moving,  # noqa: F401
    passes_until_done,
    publish_with,
    worker_pass,
)
from .test_missing_approvals_flow_integration import (
    CHECK,
    NEEDED,
    approved,
    checked,
    do,
    draft,
    flow_doc,
    form,
    launch,  # noqa: F401
    locked,
    mine,
    release,
    shown,
    stage,
    started,
    status,
    step,
    sweep,
    who,
)
from .test_missing_approvals_integration import (
    as_app,
    asked_of,
    id_of,
    post,
    repaired,
    requests,
    stands_at,
    submit,
)
from .test_publish import engine_client, vault_sql
from .test_publish_flow import Site, env, site  # noqa: F401

pytestmark = pytest.mark.integration


ROWS = [{"label": x, "amount": 1} for x in "ab"]


def statuses() -> dict[str, str]:
    return {r["step"]: r["status"] for r in requests()}


def asks(s: Site, code: str, **to: Any) -> str | None:
    """Asks for the site's request as the client admin; what the API says against it."""
    [answer] = post(s, "ask", ids=[id_of(code)], **({"to": to} if to else {})).json()
    return answer["problem"]


def check_of(doc: dict[str, Any]) -> dict[str, Any]:
    [check] = [t for t in stage(doc, "legal")["tasks"] if t["id"] == "check"]
    return check


def corrected(s: Site, code: str, name: str, value: Any) -> None:
    body = corrections.CorrectionIn(value=value, reason="Typed wrong")
    as_app(s, lambda ctx: corrections.correct(ctx, s.users["boss"], "owner", code, name, body))


def builds(s: Site, code: str) -> None:
    """The site is in Fit-out, and finishes after it."""
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")


# --- is it asked at all ---


def test_a_step_its_deadline_ended_is_asked_about_and_asked_for(launch: Site) -> None:  # noqa: F811
    """It pressed the button itself, so no submission says the step was done."""
    s = launch
    doc = flow_doc()
    [check] = stage(doc, "legal")["tasks"]
    check |= {
        "outcomes": [{"id": "go", "label": "Go"}, {"id": "redo", "label": "Redo", "to": "check"}],
        "sla": {"due": "P1D", "on_breach": {"do": "outcome", "outcome": "go", "after": "P1D"}},
    }
    draft(doc)
    s.publish()
    code, other = started(s), started(s)  # the other one is still at the check
    with engine_client("pilot") as op:
        ids = {i["id"] for i in op.get("process-instance", params={"businessKey": code}).json()}
        jobs = op.get("job", params={"activityId": "check_breach"}).json()
        [job] = [j for j in jobs if j["processInstanceId"] in ids]
        assert op.post(f"job/{job['id']}/execute").status_code == 204
    assert eventually(lambda: "check" not in mine(s, "lena", code))
    new = approved(doc, NEEDED)
    draft(new)
    url = f"/owner/clients/{s.client_id}/publish/missing-approvals"
    [ask] = s.http.get(url, headers=s.as_owner()).json()["asks"]
    assert (ask["sites"], ask["imported"], ask["choice"]) == ([code], False, "ask")
    release(s, new)
    assert [(r["code"], r["status"]) for r in requests()] == [(code, "to_choose")]
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    assert asks(s, code) is None
    do(s, "lara", "?", code, outcome="approve")
    builds(s, code)
    assert mine(s, "lena", other).keys() == {"check"}


def test_an_approval_let_go_doesnt_count_for_a_lower_level_added_later(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    post(s, "waive", ids=[id_of(code)], reason="Old")
    both = approved(flow_doc(), NEEDED)
    [check] = stage(both, "legal")["tasks"]
    check["approval"]["chain"].insert(0, {"approver": who("legal", 2), **NEEDED})
    release(s, both)
    assert statuses() == {CHECK: "waived", "check__appr_legal_L2": "to_choose"}


PERMITS = {
    "name": "Permits",
    "stages": [
        {
            "key": "apply",
            "name": "Apply",
            "department": "legal",
            "tasks": [step("fill", who("legal"), form="check"), step("fetch", who("legal"))],
        }
    ],
}


def in_a_sub_flow(s: Site) -> tuple[str, dict[str, Any]]:
    """A site that did Fill in the sub-flow Permits and is at the step after it; and the workflow
    that also asks Legal L3 about Fill."""
    doc = flow_doc()
    doc["subflows"] = {"permits": copy.deepcopy(PERMITS)}
    doc["flows"][0]["stages"].insert(
        3, {"use": "permits", "key": "papers", "after": ["legal", "design"]}
    )
    stage(doc, "fitout")["after"] = ["papers"]
    draft(doc)
    s.publish()
    code = checked(s)
    do(s, "paul", "draw", code)
    do(s, "lena", "fill", code, values={"clean": True})
    assert eventually(lambda: "fetch" in mine(s, "lena", code))
    chain = [{"approver": who("legal", 3)}]
    fill = doc["subflows"]["permits"]["stages"][0]["tasks"][0]
    fill["approval"] = {"on_reject": "reject_case", "chain": chain}
    return code, doc


@pytest.mark.parametrize("when", ["before the publish", "after it"])
def test_a_repair_out_of_a_sub_flow_doesnt_lose_the_approval(launch: Site, when: str) -> None:  # noqa: F811
    """The marks of the sub-flow's stages go with it, and the flow never comes back to them."""
    s = launch
    code, new = in_a_sub_flow(s)
    if when == "before the publish":
        repaired(s, code, "move", "fitout")
        release(s, new)
    else:
        release(s, new)
        repaired(s, code, "move", "fitout")
        sweep(s)
    assert [len(r["runs"]) for r in requests()] == [1]
    do(s, "paul", "build", code)
    assert eventually(lambda: "hold__end" in stands_at(code))
    assert asks(s, code) is None
    assert [r["status"] for r in requests()] == ["open"]
    do(s, "lara", "?", code, outcome="approve")
    assert eventually(lambda: status(code) == "completed")


# --- does it hold the site ---


def test_a_stage_whose_rule_changed_isnt_entered_without_the_approval(launch: Site) -> None:  # noqa: F811
    """v2 waits before Fit-out's rule, which reads what the approver fills in; v3 only after it."""
    s = launch
    link = {**NEEDED, "form": "opinion"}
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), link)
    stage(new, "fitout")["run_if"] = {"field": "opinion", "op": "ne", "value": "bad"}
    release(s, new)
    do(s, "paul", "draw", code)
    assert eventually(lambda: "holdrule_fitout" in stands_at(code))
    later = approved(flow_doc(), link)
    stage(later, "fitout")["run_if"] = {"field": "rent", "op": "gt", "value": 1}
    draft(later)
    publish_with(s, {"move_running": True})
    for _ in range(4):
        worker_pass(s)
        vault_sql("pilot", "update app.release_changes set next_check_at = now()")
        time.sleep(0.2)
    sweep(s)
    assert "holdrule_fitout" in stands_at(code) and not mine(s, "paul", code)
    assert statuses() == {CHECK: "to_choose"}
    assert asks(s, code) is None
    do(s, "lara", "?", code, outcome="approve", values={"opinion": "Fine"})
    builds(s, code)


def test_a_site_isnt_kept_waiting_for_a_dropped_approval_by_another_one_there(
    launch: Site,  # noqa: F811
) -> None:
    """Fit-out needs L2, and L3, whose opinion its rule reads. L2 is let go; v3 drops L3 and the
    rule, and keeps L2: nothing the site lacks is asked for any more."""
    s = launch
    s.publish()
    code = checked(s)
    l2, l3 = ({"approver": who("legal", n), **NEEDED} for n in (2, 3))
    both = approved(flow_doc())
    check_of(both)["approval"] = {"chain": [l2, {**l3, "form": "opinion"}]}
    stage(both, "fitout")["run_if"] = {"not": {"field": "opinion", "op": "eq", "value": "bad"}}
    release(s, both)
    do(s, "paul", "draw", code)
    assert eventually(lambda: "holdrule_fitout" in stands_at(code))
    sql = "select id from app.missing_approvals where step = 'check__appr_legal_L2'"
    [[second]] = vault_sql("pilot", sql)
    post(s, "waive", ids=[str(second)], reason="Old")
    assert "holdrule_fitout" in stands_at(code)
    later = approved(flow_doc())
    check_of(later)["approval"] = {"chain": [l2]}
    release(s, later)
    builds(s, code)


def test_a_corrected_answer_pauses_the_request_and_brings_it_back(launch: Site) -> None:  # noqa: F811
    """A route on the rent leads past the approval: it isn't needed while the route holds."""
    s = launch
    doc = flow_doc()
    dear = {"when": {"field": "rent", "op": "gt", "value": 100}, "to": "@end", "label": "Dear"}
    stage(doc, "legal")["tasks"][0]["route"] = [dear]
    draft(doc)
    s.publish()
    code = checked(s)
    release(s, approved(doc, NEEDED))
    assert asks(s, code) is None
    corrected(s, code, "rent", 500)
    assert statuses() == {CHECK: "watching"}
    corrected(s, code, "rent", 5)
    assert statuses() == {CHECK: "open"}
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    do(s, "lara", "?", code, outcome="approve")
    builds(s, code)


def test_a_waiver_lets_the_site_on_when_the_stages_rule_reads_what_nobody_filled(
    launch: Site,  # noqa: F811
) -> None:
    """The opinion is asked only where the approval is given, so the engine never had it."""
    s = launch
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), {**NEEDED, "form": "opinion"})
    stage(new, "fitout")["run_if"] = {"not": {"field": "opinion", "op": "eq", "value": "bad"}}
    release(s, new)
    do(s, "paul", "draw", code)
    assert eventually(lambda: "holdrule_fitout" in stands_at(code))
    post(s, "waive", ids=[id_of(code)], reason="Old")
    builds(s, code)


def test_a_moved_sites_rule_reads_an_answer_the_old_release_kept_to_itself(launch: Site) -> None:  # noqa: F811
    """No rule of v1 read the rent, so the engine never had it."""
    s = launch
    s.publish()
    low, high = checked(s), checked(s)
    corrected(s, high, "rent", 50)
    new = flow_doc()
    dear = {"field": "rent", "op": "gt", "value": 10}
    stage(new, "fitout")["run_if"] = dear
    release(s, new)
    for code in (low, high):
        do(s, "paul", "draw", code)
    builds(s, high)
    assert eventually(lambda: status(low) == "completed")


@pytest.mark.parametrize(
    ("name", "value", "rule"),
    [
        ("rent", 50, {"field": "rent", "op": "gt", "value": 10}),
        ("fees", ROWS, {"count": "fees", "op": "gt", "value": 1}),
    ],
)
@pytest.mark.parametrize("when", ["as it moves", "as the move is recorded"])
def test_an_answer_given_while_the_site_moves_reaches_the_new_rules(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    when: str,
    name: str,
    value: Any,
    rule: dict[str, Any],
) -> None:
    """v1 sends it nowhere, and the move read it before it was corrected."""
    s = launch
    doc = flow_doc()
    doc["fields"]["fees"] = {"type": "line_items", "label": "Fees"}
    doc["forms"]["hunt"] = form("rent", "fees")
    draft(doc)
    s.publish()
    code = checked(s)
    new = copy.deepcopy(doc)
    stage(new, "fitout")["run_if"] = rule
    draft(new)
    publish_with(s, {"move_running": True})
    assert worker_pass(s)["release_change_moving"] == 1
    if when == "as it moves":
        corrected(s, code, name, value)
    else:  # once its answers were read, before the new release counts
        real, late = reassign.hold, [value]

        async def corrected_first(*a: Any) -> None:
            if late:
                await asyncio.to_thread(corrected, s, code, name, late.pop())
            await real(*a)

        monkeypatch.setattr(reassign, "hold", corrected_first)
    assert eventually(lambda: not worker_pass(s)["move_running"])
    do(s, "paul", "draw", code)
    builds(s, code)


def test_a_stage_that_ends_as_its_move_starts_is_looked_at_again(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    new = flow_doc()
    stage(new, "fitout")["run_if"] = {"field": "rent", "op": "is_set"}
    draft(new)
    publish_with(s, {"move_running": True})

    async def gone(*_: Any) -> None:
        raise NotFound("Not found")

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "set_variables", gone)
        assert worker_pass(s) == {"release_change_waiting": 1}
    assert worker_pass(s)["release_change_moving"] == 1
    assert eventually(lambda: not worker_pass(s)["move_running"])
    do(s, "paul", "draw", code)
    builds(s, code)


def test_an_approval_by_a_button_the_site_never_had_is_still_asked_for(launch: Site) -> None:  # noqa: F811
    """Nobody can tell whether it was needed: the engine's null for that button is no answer."""
    s = launch
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), {**NEEDED, "when": {"outcome": {"task": "hunt", "is": "high"}}})
    buttons = [{"id": "high", "label": "High"}, {"id": "low", "label": "Low"}]
    stage(new, "find")["tasks"][0]["outcomes"] = buttons
    release(s, new)
    assert statuses() == {CHECK: "watching"}
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    sweep(s)
    assert statuses() == {CHECK: "to_choose"}
    assert asks(s, code) is None
    do(s, "lara", "?", code, outcome="approve")
    builds(s, code)


def test_an_approval_by_a_detail_still_to_fill_in_is_asked_for_once_it_is(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), {**NEEDED, "when": {"field": "permit", "op": "eq", "value": "big"}})
    new["forms"]["check"] = form("clean", "permit")
    release(s, new)
    assert statuses() == {CHECK: "watching"}
    [[detail]] = vault_sql("pilot", "select id from app.missing_details")
    body = {"values": {"permit": "big"}}
    url = f"/app/missing-details/{detail}"
    assert s.http.post(url, json=body, headers=s.as_user("lena")).status_code == 204
    assert statuses() == {CHECK: "to_choose"}
    assert asks(s, code) is None
    do(s, "paul", "draw", code)
    do(s, "lara", "?", code, outcome="approve")
    builds(s, code)


def test_a_moved_sites_rule_reads_the_button_of_a_step_it_never_had(launch: Site) -> None:  # noqa: F811
    """v2 adds a step with buttons to a stage the site finished, and Fit-out's rule reads it."""
    s = launch
    s.publish()
    code = checked(s)
    new = flow_doc()
    buttons = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]
    stage(new, "legal")["tasks"].append(step("noc", who("legal"), outcomes=buttons))
    stage(new, "fitout")["run_if"] = {"not": {"outcome": {"task": "noc", "is": "no"}}}
    release(s, new)
    do(s, "paul", "draw", code)
    builds(s, code)


def test_a_site_let_on_waits_after_all_when_a_correction_makes_the_approval_needed(
    launch: Site,  # noqa: F811
) -> None:
    """The pass it got while the approval wasn't needed is taken back: sent back, it waits where it
    went through before."""
    s = launch
    s.publish()
    code = checked(s)
    when = {"field": "permit", "op": "ne", "value": "none"}
    new = approved(flow_doc(), {**NEEDED, "when": when})
    new["forms"]["check"] = form("clean", "permit")
    release(s, new)
    [[owed]] = vault_sql("pilot", "select id from app.missing_details")
    body = {"values": {"permit": "none"}}
    url = f"/app/missing-details/{owed}"
    assert s.http.post(url, json=body, headers=s.as_user("lena")).status_code == 204
    do(s, "paul", "draw", code)
    assert eventually(lambda: "build" in mine(s, "paul", code))
    assert statuses() == {CHECK: "watching"}
    corrected(s, code, "permit", "P-1")
    assert statuses() == {CHECK: "to_choose"}
    repaired(s, code, "move", "design")
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    sweep(s)
    assert "hold_fitout" in stands_at(code)
    assert asks(s, code) is None
    do(s, "lara", "?", code, outcome="approve")
    builds(s, code)


def test_nothing_is_let_on_while_a_move_runs_or_answers_arent_saved(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    vault_sql("pilot", "update app.case_migrations set status = 'running'")
    post(s, "waive", ids=[id_of(code)], reason="Old")
    sweep(s)
    assert "hold_fitout" in stands_at(code)
    vault_sql("pilot", "update app.case_migrations set status = 'done'")
    draw = "task_def_key = 'draw'"
    vault_sql("pilot", f"update app.submissions set status = 'completed' where {draw}")
    sweep(s)
    assert "hold_fitout" in stands_at(code)
    vault_sql("pilot", f"update app.submissions set status = 'committed' where {draw}")
    sweep(s)
    builds(s, code)


def test_a_publish_meanwhile_keeps_a_site_from_finishing_without_it(launch: Site) -> None:  # noqa: F811
    """v3 drops the approval and v4 brings it back, before the site was let on for v3."""
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc()))
    do(s, "paul", "draw", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: "hold__end" in stands_at(code))
    draft(flow_doc())
    publish_with(s, {"move_running": True})
    [[dropped]] = vault_sql("pilot", "select id from app.release_changes where status = 'open'")
    sql = (
        "select e.proc_inst_id_, e.proc_def_id_ from operaton.act_ru_execution e"
        " join operaton.act_ru_execution p on p.id_ = e.proc_inst_id_"
        " where p.business_key_ = %s and e.act_id_ = 'hold__end'"
    )
    [[instance, definition]] = vault_sql("pilot", sql, code)
    draft(approved(flow_doc()))
    publish_with(s, {"move_running": True})
    held = {code: [(instance, "_end", definition)]}
    assert as_app(s, lambda c: missing_approvals.let_past(c, held, 3, dropped)) == 0
    assert "hold__end" in stands_at(code) and statuses() == {CHECK: "to_choose"}


def test_a_site_let_past_is_still_asked_when_the_approval_comes_back_before_it_moves(
    launch: Site,  # noqa: F811
) -> None:
    """v3 drops the approval and lets the site on; v4 brings it back before the site moved."""
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    draft(flow_doc())
    publish_with(s, {"move_running": True})
    assert worker_pass(s) == {"release_change_let_on": 1}
    assert eventually(lambda: "build" in mine(s, "paul", code))
    release(s, approved(flow_doc(), NEEDED))
    assert statuses() == {CHECK: "to_choose"}
    do(s, "paul", "build", code)
    assert eventually(lambda: "hold__end" in stands_at(code))
    assert asks(s, code) is None
    do(s, "lara", "?", code, outcome="approve")
    assert eventually(lambda: status(code) == "completed")


# --- who is asked, and who may decide ---


def test_who_did_the_work_isnt_picked_while_someone_else_can_decide(launch: Site) -> None:  # noqa: F811
    """Also when the approval allows it with a reason once nobody else is left (issue 503)."""
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED, if_all_barred="allow_with_reason"))
    people = post(s, "choices", ids=[id_of(code)]).json()["people"]
    why = {p["name"]: p["why_not"] for p in people}
    assert why["lena"] and why["lara"] is None
    lena = {"user": str(s.users["lena"])}
    assert "did this work" in str(asks(s, code, **lena))
    assert asks(s, code, **who("legal", 1)) is not None
    assert statuses() == {CHECK: "to_choose"}


def test_whom_the_release_names_may_with_a_reason_when_all_did_the_work(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    own = {**NEEDED, "approver": who("legal", 1)}
    release(s, approved(flow_doc(), own, if_all_barred="allow_with_reason"))
    assert asks(s, code) is None
    task = mine(s, "lena", code)["?"]
    assert submit(s, "lena", task, outcome="approve").status_code == 422
    assert submit(s, "lena", task, outcome="approve", comment="Alone").status_code == 200


def test_with_one_of_three_given_two_more_are_asked_and_not_the_first_again(launch: Site) -> None:  # noqa: F811
    s = launch
    doc = flow_doc()
    stage(doc, "legal")["tasks"][0]["performer"] = who("projects")
    one = {"approver": {**who("legal"), "or_above": True}}
    draft(approved(doc, one))
    s.publish()
    code = started(s)
    do(s, "paul", "check", code, values={"clean": True})
    do(s, "lara", "check__appr_legal_L1", code, outcome="approve")
    release(s, approved(doc, {**one, "mode": "all", "of": 3}))
    assert [[run["need"] for run in r["runs"]] for r in requests()] == [[2]]
    assert asks(s, code) is None
    task = mine(s, "lena", code)["?"]
    assert submit(s, "lara", task, outcome="approve").status_code == 403
    do(s, "lena", "?", code, outcome="approve")
    assert [r["status"] for r in requests()] == ["open"]
    do(s, "lars", "?", code, outcome="approve")
    assert [r["status"] for r in requests()] == ["approved"]


def test_only_the_ticked_sites_are_asked_about_and_the_fourth_stays_listed(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    codes = [checked(s) for _ in range(4)]
    release(s, approved(flow_doc(), NEEDED))
    answers = post(s, "ask", ids=[id_of(c) for c in codes[:3]]).json()
    assert [a["problem"] for a in answers] == [None] * 3
    assert {r["code"]: r["status"] for r in requests()} == {
        **dict.fromkeys(codes[:3], "open"),
        codes[3]: "to_choose",
    }
    url = "/app/admin/attention/missing-approvals"
    listed = s.http.get(url, headers=s.as_user("boss")).json()
    assert [a["request"]["case_code"] for a in listed] == codes[3:]


def test_a_redo_picked_for_one_site_isnt_recorded_as_let_go(launch: Site) -> None:  # noqa: F811
    """The others keep what was decided; this one's own choice beats theirs."""
    s = launch
    s.publish()
    code, other = checked(s), checked(s)
    draft(approved(flow_doc(), NEEDED))
    publish_with(s, {"move_running": True, "changed": {f"approval:legal:{CHECK}": "keep"}})
    url = f"/owner/clients/{s.client_id}/release-change"
    body = {"sites": {code: "reopen"}}
    assert s.http.patch(url, json=body, headers=s.as_owner()).status_code == 200
    passes_until_done(s)
    found = {r["code"]: r["status"] for r in requests()}
    assert found[other] == "waived" and found[code] != "waived"
    assert as_app(s, migration.finish_reopens) == {"reopened": 1}
    assert eventually(lambda: "check" in mine(s, "lena", code))


def test_an_approver_a_hidden_field_names_isnt_told_to_who_cant_see_it(launch: Site) -> None:  # noqa: F811
    s = launch
    doc = flow_doc()
    doc["fields"]["judge"] = {"type": "user", "label": "Judge", "required": True}
    doc["forms"]["check"]["sections"].append(
        {"key": "p", "title": "P", "rows": [[{"field": "judge"}]], "visible_to": ["legal"]}
    )
    draft(doc)
    s.publish()
    code = started(s)
    do(s, "lena", "check", code, values={"clean": True, "judge": str(s.users["lara"])})
    release(s, approved(doc, {**NEEDED, "approver": {"from_field": "judge"}}))
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    assert asks(s, code) is None
    for user, told in (("paul", ["Legal"]), ("lars", ["lara"])):
        assert [a["asked"] for a in shown(s, user, code)] == [told], user
    assert [w["asked"] for w in locked(s, "paul")] == [["Legal"]]
    # the client admin is in neither department: not on its page, nor in Needs attention
    page = s.http.get(f"/app/missing-approvals/{id_of(code)}", headers=s.as_user("boss"))
    assert (page.status_code, page.json()["asked"]) == (200, ["Legal"]), page.text
    task = mine(s, "lara", code)["?"]
    assert submit(s, "lara", task, outcome="refuse", comment="Not yet").status_code == 200
    url = "/app/admin/attention/missing-approvals"
    [item] = s.http.get(url, headers=s.as_user("boss")).json()
    assert (item["cause"], item["request"]["asked"]) == ("refused", ["Legal"])
    # whom an admin chose is no secret of the field's
    assert asks(s, code, user=str(s.users["lars"])) is None
    assert [a["asked"] for a in shown(s, "paul", code)] == [["lars"]]


def test_a_detail_an_earlier_step_asks_for_too_comes_first_as_well(launch: Site) -> None:  # noqa: F811
    """It is kept under the first step that asks for it, which isn't the one to approve."""
    s = launch
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), {**NEEDED, "approver": who("bd", 1)})
    new["forms"]["hunt"], new["forms"]["check"] = form("rent", "permit"), form("clean", "permit")
    release(s, new)
    [[detail, kept]] = vault_sql("pilot", "select id, step from app.missing_details")
    assert kept == "hunt"
    assert asks(s, code) is None
    [item] = asked_of(s, "bd1", code)
    task = item.id
    early = submit(s, "bd1", task, outcome="approve")
    assert early.status_code == 409 and "Permit number" in early.text
    link = f"/app/missing-approvals/{id_of(code)}"
    assert "Permit number" in s.http.get(link, headers=s.as_user("bd1")).json()["owed"]
    body = {"values": {"permit": "P-1"}}
    url = f"/app/missing-details/{detail}"
    assert s.http.post(url, json=body, headers=s.as_user("bd1")).status_code == 204
    # bd1 filled it in, so someone else says whether it is right
    assert submit(s, "bd1", task, outcome="approve").status_code == 403


def test_details_kept_under_two_steps_name_both_who_owe_them(launch: Site) -> None:  # noqa: F811
    s = launch
    doc = flow_doc()
    doc["fields"]["stamp"] = {"type": "text", "label": "Stamp", "required": True}
    draft(doc)
    s.publish()
    code = checked(s)
    new = approved(doc, NEEDED)
    new["forms"]["hunt"] = form("rent", "permit")
    new["forms"]["check"] = form("clean", "permit", "stamp")
    release(s, new)
    assert asks(s, code) is None
    link = f"/app/missing-approvals/{id_of(code)}"
    owed = s.http.get(link, headers=s.as_user("lara")).json()["owed"]
    first, _, both = owed.partition(": ")
    assert first == "Fill in the missing details first"
    people = {"Permit number (asked of BD · L1)", "Stamp (asked of Legal · L1)"}
    assert set(both.split("; ")) == people


def test_who_owes_a_detail_isnt_told_when_a_hidden_field_names_them(launch: Site) -> None:  # noqa: F811
    s = launch
    doc = flow_doc()
    doc["fields"]["handler"] = {"type": "user", "label": "Handler", "required": True}
    rows = [[{"field": "handler"}]]
    doc["forms"]["pick"] = {
        "sections": [{"key": "p", "title": "P", "rows": rows, "visible_to": ["legal"]}]
    }
    check_of(doc)["performer"] = {"from_field": "handler"}
    stage(doc, "legal")["tasks"].insert(0, step("pick", who("legal"), form="pick"))
    draft(doc)
    s.publish()
    code = started(s)
    do(s, "lena", "pick", code, values={"handler": str(s.users["lars"])})
    do(s, "lars", "check", code, values={"clean": True})
    new = approved(doc, {**NEEDED, "approver": who("bd", 1)})
    new["forms"]["check"] = form("clean", "permit")
    release(s, new)
    vault_sql("pilot", "update app.users set is_client_admin = true where id = %s", s.users["lara"])
    assert asks(s, code) is None
    [item] = asked_of(s, "bd1", code)
    said = "Fill in the missing details first: Permit number (asked of Legal)"
    link = f"/app/missing-approvals/{id_of(code)}"
    assert s.http.get(link, headers=s.as_user("bd1")).json()["owed"] == said
    refused = submit(s, "bd1", item.id, outcome="approve")
    assert refused.status_code == 409 and said in refused.text
    assert "asked of lars" in s.http.get(link, headers=s.as_user("lara")).json()["owed"]


def test_a_detail_the_steps_form_hides_for_this_site_isnt_waited_for(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), NEEDED)
    new["forms"]["hunt"] = form("rent", "permit")
    new["forms"]["check"] = form("clean", "permit")
    [section] = new["forms"]["check"]["sections"]
    hidden = {"key": "extra", "title": "Extra", "rows": [section["rows"].pop()]}
    hidden["visible_if"] = {"field": "clean", "op": "is_false"}
    new["forms"]["check"]["sections"].append(hidden)
    release(s, new)
    assert vault_sql("pilot", "select step from app.missing_details") == [("hunt",)]
    assert asks(s, code) is None
    do(s, "paul", "draw", code)
    do(s, "lara", "?", code, outcome="approve")
    builds(s, code)


@pytest.mark.parametrize("clock", ["pause", "keep_running"])
def test_a_site_on_hold_isnt_decided_about(launch: Site, clock: str) -> None:  # noqa: F811
    s = launch
    doc = flow_doc()
    doc["flows"][0]["controls"] = {"hold": {"who": [who("bd")], "clock": clock}}
    draft(doc)
    s.publish()
    code = checked(s)
    release(s, approved(doc, NEEDED))
    assert asks(s, code) is None
    task = mine(s, "lara", code)["?"]
    why = {"reason": "Landlord is away"}
    held = s.http.post(f"/app/cases/{code}/hold", json=why, headers=s.as_user("bd1"))
    assert held.status_code in (200, 201, 204), held.text
    for said in ({"outcome": "approve"}, {"outcome": "refuse", "comment": "Not yet"}):
        refused = submit(s, "lara", task, **said)
        assert (refused.status_code, refused.json()["detail"]) == (409, "The case is on hold")


def test_an_approval_that_cant_be_saved_leaves_the_engine_as_it_was(
    launch: Site,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = launch
    s.publish()
    code = checked(s)
    new = approved(flow_doc(), {**NEEDED, "form": "opinion"})
    stage(new, "fitout")["run_if"] = {"field": "opinion", "op": "ne", "value": "bad"}
    release(s, new)
    assert asks(s, code) is None

    async def fails(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the database is gone")

    def opinion() -> set[Any]:
        sql = (
            "select v.text_ from operaton.act_ru_variable v join operaton.act_ru_execution p"
            " on p.id_ = v.proc_inst_id_ where p.business_key_ = %s and v.name_ = 'opinion'"
        )
        return {row[0] for row in vault_sql("pilot", sql, code)}

    with monkeypatch.context() as broken:
        broken.setattr(approval_requests, "_record", fails)
        task, said = mine(s, "lara", code)["?"], {"opinion": "Fine"}
        assert submit(s, "lara", task, outcome="approve", values=said).status_code == 500
    assert opinion() <= {None} and statuses() == {CHECK: "open"}
    do(s, "lara", "?", code, outcome="approve", values={"opinion": "Fine"})
    assert opinion() == {"Fine"}


# --- what the screens say ---


def test_after_a_refusal_the_next_team_waits_for_a_client_admin(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    assert asks(s, code) is None
    assert [w["asked"] for w in locked(s, "paul")] == [["Legal · L3"]]
    do(s, "lara", "?", code, outcome="refuse", comment="No")
    assert [w["asked"] for w in locked(s, "paul")] == [[]]


def test_a_step_never_done_has_nothing_to_approve(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    vault_sql("pilot", "update app.missing_approvals set runs = '[]'")
    assert asks(s, code) == NEVER_DONE


def test_the_activity_names_an_approval_a_later_release_dropped(launch: Site) -> None:  # noqa: F811
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    post(s, "waive", ids=[id_of(code)], reason="Old")
    release(s, flow_doc())
    events = s.http.get(f"/app/cases/{code}", headers=s.as_user("paul")).json()["events"]
    assert [e["label"] for e in events if e["kind"] == "details"] == ["Check: Legal L3 approval"]
