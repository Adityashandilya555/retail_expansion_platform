"""Deploy compiled releases to compose `operaton-pilot` and run cases (#19, `-m integration`).

Uses the service account and port overrides of docker-compose.yml, like infra/operaton/tests.
"""

import copy
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from zm_compiler import Release, compile
from zm_compiler.compile import go_flag, step_gate, step_go_flag, withdraw_message
from zm_schema import validate

from .conftest import (
    BIG,
    NO,
    TWO_STAGE,
    YES,
    cleaned,
    decided,
    doc,
    handed_over,
    milestones,
    scored,
    some_of,
    step_triggers,
    template,
    triggers,
    two_tracks,
    watched,
)

pytestmark = pytest.mark.integration
EVERY = Path(__file__).parent / "fixtures" / "every_construct.json"

REST = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)


@pytest.fixture
def rest() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as client:
        yield client


@pytest.fixture
def deploy(rest: httpx.Client) -> Iterator[Any]:
    created: list[str] = []

    def _deploy(release: Release, name: str) -> dict[str, Any]:
        files = {n: (n, xml, "application/xml") for n, xml in release.bpmn.items()}
        data = {"deployment-name": name, "deployment-source": "zm-compiler-test"}
        response = rest.post("/deployment/create", data=data, files=files)
        assert response.status_code == 200, response.text
        body = response.json()
        created.append(body["id"])
        return body

    yield _deploy
    for deployment_id in created:
        rest.delete(f"/deployment/{deployment_id}", params={"cascade": "true"})


def definitions(rest: httpx.Client, deployment_id: str) -> list[str]:
    response = rest.get("/process-definition", params={"deploymentId": deployment_id})
    return sorted(d["key"] for d in response.json())


@pytest.mark.parametrize("key", ["matrix-retail", "qsr"])
def test_template_deploys_one_main_process_per_flow_plus_one_per_stage(rest, deploy, key) -> None:
    slug = f"t{uuid.uuid4().hex[:6]}"
    wf = template(key)
    release = compile(wf, slug)
    body = deploy(release, f"{key}-test")
    expected = sorted(
        [release.process_keys[f.key] for f in wf.flows]
        + [f"{release.process_keys[f.key]}__{s.key}" for f in wf.flows for s in f.stages]
    )
    assert definitions(rest, body["id"]) == expected


def run_case(rest: httpx.Client, release: Release, legal_outcome: str) -> str:
    """Start a case, complete BD, decide in Legal; return the main process's case_status."""
    key = release.process_keys["store_launch"]
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{key}/start",
        json={
            "businessKey": business_key,
            "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
        },
    )
    assert started.status_code == 200, started.text
    main_id = started.json()["id"]
    for task_key, variables in (
        ("bd_task", {}),
        ("legal_review", {"legal_review_outcome": {"value": legal_outcome, "type": "String"}}),
    ):
        tasks = eventually(
            lambda k=task_key: rest.get(
                "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": k}
            ).json()
        )
        assert len(tasks) == 1, (task_key, tasks)
        done = rest.post(f"/task/{tasks[0]['id']}/complete", json={"variables": variables})
        assert done.status_code == 204, done.text
    status = rest.get(
        "/history/variable-instance",
        params={"processInstanceId": main_id, "variableName": "case_status"},
    ).json()
    assert len(status) == 1, status
    return status[0]["value"]


def test_case_status_closed_in_legal_and_completed(rest, deploy) -> None:
    release = compile(doc(TWO_STAGE), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "case-status-test")
    assert run_case(rest, release, "reject") == "closed:legal"
    assert run_case(rest, release, "approve") == "completed"


def test_a_stage_that_fails_to_start_is_an_incident_not_the_users_rollback(rest, deploy) -> None:
    """#261: the step that ends BD commits; Legal's start is a job. It fails (a listener reads a
    variable nobody set), becomes an incident on `call_legal`, and once the cause is fixed a
    retry moves the case into Legal."""
    release = compile(doc(TWO_STAGE), f"t{uuid.uuid4().hex[:6]}")
    main = f"{release.process_keys['store_launch']}.bpmn"
    good = b"setVariable('m_legal', 'in progress')"
    assert good in release.bpmn[main]
    broken = release.bpmn[main].replace(good, b"setVariable('m_legal', fix_me)")
    deploy(replace(release, bpmn={**release.bpmn, main: broken}), "async-incident-test")

    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
        },
    )
    assert started.status_code == 200, started.text
    main_id = started.json()["id"]
    complete(rest, business_key, "bd_task")  # the user's submit succeeds: 204

    def job() -> dict[str, Any]:
        (found,) = rest.get("/job", params={"processInstanceId": main_id}).json()
        return found

    failed = eventually(job, lambda j: j.get("exceptionMessage") is not None)
    assert failed["exceptionMessage"], failed
    # don't wait out R3/PT1M: give up its retries now, as the third failure would
    assert rest.put(f"/job/{failed['id']}/retries", json={"retries": 0}).status_code == 204
    (incident,) = rest.get("/incident", params={"processInstanceId": main_id}).json()
    assert incident["activityId"] == "call_legal"
    assert not rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()

    # the owner fixes the cause and retries: the case moves into Legal
    fix = {"value": "in progress", "type": "String"}
    assert rest.put(f"/process-instance/{main_id}/variables/fix_me", json=fix).status_code == 204
    assert rest.put(f"/job/{failed['id']}/retries", json={"retries": 1}).status_code == 204
    assert not rest.get("/incident", params={"processInstanceId": main_id}).json()
    # the failure moved the job's due date a minute on: run it now rather than wait
    assert rest.post(f"/job/{failed['id']}/execute").status_code == 204
    complete(rest, business_key, "legal_review", legal_review_outcome="approve")


def test_delegate_resolve_complete_on_the_engine(rest, deploy) -> None:
    """#232: the holder asks a colleague (`delegate`: the colleague is the assignee, the holder the
    owner, state PENDING); `resolve` sends it back with no variables; the owner completes it."""
    release = compile(doc(TWO_STAGE), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "delegation-test")
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
        },
    )
    assert started.status_code == 200, started.text
    found = eventually(  # the first stage starts as a job (#261)
        lambda: rest.get(
            "/task",
            params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "bd_task"},
        ).json()
    )
    assert len(found) == 1
    task_id = found[0]["id"]

    def task() -> dict[str, Any]:
        return rest.get(f"/task/{task_id}").json()

    # the initiator's step starts assigned, so `claim` would be refused (500): set the assignee
    assert rest.post(f"/task/{task_id}/assignee", json={"userId": "asha"}).status_code == 204
    assert rest.post(f"/task/{task_id}/delegate", json={"userId": "bob"}).status_code == 204
    asked = task()
    assert (asked["assignee"], asked["owner"], asked["delegationState"]) == (
        "bob",
        "asha",
        "PENDING",
    )
    assert rest.post(f"/task/{task_id}/resolve", json={"variables": {}}).status_code == 204
    back = task()
    assert (back["assignee"], back["delegationState"]) == ("asha", "RESOLVED")
    done = rest.post(f"/task/{task_id}/complete", json={"variables": {}})
    assert done.status_code == 204, done.text
    after = eventually(  # Legal starts as a job (#261)
        lambda: rest.get(
            "/task",
            params={
                "processInstanceBusinessKey": business_key,
                "taskDefinitionKey": "legal_review",
            },
        ).json()
    )
    assert len(after) == 1  # the case moved on to Legal


def complete(rest: httpx.Client, business_key: str, task_key: str, **values: str) -> None:
    tasks = eventually(
        lambda: rest.get(
            "/task",
            params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": task_key},
        ).json()
    )
    assert len(tasks) == 1, (task_key, tasks)
    variables = {k: {"value": v, "type": "String"} for k, v in values.items()}
    done = rest.post(f"/task/{tasks[0]['id']}/complete", json={"variables": variables})
    assert done.status_code == 204, done.text


def start_every(
    rest: httpx.Client, release: Release, area: int, visit: str | None = None
) -> tuple[str, str]:
    """Start the every-construct flow; return (business key, main process instance id)."""
    business_key = f"EC-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['every']}/start",
        json={
            "businessKey": business_key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "area": {"value": area, "type": "Long"},
                "site_owner": {"value": "someone", "type": "String"},
                # the people_from_field step's candidate users: a comma-joined string of ids
                "reviewers": {"value": "rev-one,rev-two", "type": "String"},
                # as the API starts a case: a field nobody filled yet is null
                "visit": {"value": visit, "type": "String" if visit else "Null"},
            },
        },
    )
    assert started.status_code == 200, started.text
    return business_key, started.json()["id"]


def main_variable(rest: httpx.Client, main_id: str, name: str) -> list[Any]:
    found = rest.get(
        "/history/variable-instance", params={"processInstanceId": main_id, "variableName": name}
    ).json()
    return [v["value"] for v in found]


@pytest.mark.parametrize("one_button", [False, True])
def test_a_button_then_its_routes_decide_where_a_case_goes(rest, deploy, one_button) -> None:
    """Issue 496: Approved above 10 L opens finance_check; at 10 L, or with no amount, it goes on
    to `sign`; Reject at 12 L closes the case, for no route of its follows."""
    route = {"when": BIG, "to": "finance_check", "label": "Above 10 L", "outcome": "approve"}
    buttons = [YES] if one_button else [YES, NO]
    release = compile(doc(decided(buttons, [route])), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "route-after-a-button-test")

    def decide(amount: int | None, outcome: str) -> tuple[str, str]:
        business_key = f"RB-{uuid.uuid4().hex[:6]}"
        variables = {
            "initiator_groups": {"value": ",bd__L1,", "type": "String"},
            "amount": {"value": amount, "type": "Null" if amount is None else "Long"},
        }
        started = rest.post(
            f"/process-definition/key/{release.process_keys['store_launch']}/start",
            json={"businessKey": business_key, "variables": variables},
        )
        assert started.status_code == 200, started.text
        complete(rest, business_key, "bd_task")
        complete(rest, business_key, "legal_review", legal_review_outcome=outcome)
        return business_key, started.json()["id"]

    for amount, opens in ((1200000, "finance_check"), (1000000, "sign"), (None, "sign")):
        business_key, _ = decide(amount, "approve")
        assert _open_keys(rest, business_key) == [opens], amount
    if not one_button:
        business_key, main_id = decide(1200000, "reject")
        assert _open_keys(rest, business_key) == []
        assert main_variable(rest, main_id, "case_status") == ["closed:legal"]


def test_every_construct_deploys_and_runs(rest, deploy) -> None:
    """Every construct the compiler emits, in one release (#213): each new construct adds to the
    fixture, so a shape the engine refuses fails here, not on a client's Publish."""
    release = compile(doc(json.loads(EVERY.read_text())), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "every-construct-test")

    # short path: one button, the route's otherwise, @end
    business_key, main_id = start_every(rest, release, 50)
    complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")  # one button
    complete(rest, business_key, "bd_route")  # area 50: otherwise, the next step
    complete(rest, business_key, "bd_small", bd_small_outcome="done")  # @end: the stage is done
    stage = eventually(lambda: main_variable(rest, main_id, "stage"), lambda v: v == ["Legal \\"])
    assert stage == ["Legal \\"]  # the backslash stayed put (set as Legal's start job ran)

    # long path: route to a task with a skip rule, parallel lanes for a user field, then Legal's
    # approval sends back once and rejects
    business_key, main_id = start_every(rest, release, 500)
    complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")
    complete(rest, business_key, "bd_route")  # area 500: Large, not skipped (< 1000)
    complete(rest, business_key, "bd_large")
    for lane in ("bd_lane_a", "bd_lane_b"):
        (task,) = rest.get(
            "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": lane}
        ).json()
        if lane == "bd_lane_b":
            assert task["assignee"] == "someone"  # from_field site_owner
        complete(rest, business_key, lane)
    linked_step(rest, business_key, "completed")  # the worker opens the follow-up; it ends well
    complete(rest, business_key, "bd_after_follow_up")  # completed: not skipped
    (peers,) = rest.get(
        "/task",
        params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "bd_peers"},
    ).json()
    links = rest.get(f"/task/{peers['id']}/identity-links").json()
    assert {x["userId"] for x in links if x["type"] == "candidate"} == {"rev-one", "rev-two"}
    assert peers["priority"] == 75
    complete(rest, business_key, "bd_peers")
    appr = "legal_draft__appr_legal_L2"
    complete(rest, business_key, "legal_prep")
    complete(rest, business_key, "legal_draft")
    complete(rest, business_key, appr, **{f"{appr}_outcome": "send_back__legal_prep"})
    complete(rest, business_key, "legal_prep")  # sent back here
    complete(rest, business_key, "legal_draft")
    complete(rest, business_key, appr, **{f"{appr}_outcome": "reject"})
    assert main_variable(rest, main_id, "case_status") == ["closed:legal"]

    # skip path: area over 1000 skips Large and lane A, so only lane B waits; finishing it ends
    # the lanes (the join counts the skipped lane) and opens Legal
    business_key, _ = start_every(rest, release, 5000)
    complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")
    complete(rest, business_key, "bd_route")
    lanes = eventually(
        lambda: rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
    )
    assert [t["taskDefinitionKey"] for t in lanes] == ["bd_lane_b"]
    complete(rest, business_key, "bd_lane_b")
    linked_step(rest, business_key, "rejected")
    complete(rest, business_key, "bd_peers")
    complete(rest, business_key, "legal_prep")


def linked_step(rest: httpx.Client, business_key: str, result: str) -> str:
    """As the worker does (#223): fetch and lock the start-case task of the case, complete it
    with the child's id, then correlate the child's end to the stage instance."""
    worker = f"test-{uuid.uuid4().hex[:6]}"

    def fetch() -> list[dict[str, Any]]:
        topic = {"topicName": "zm-start-case", "lockDuration": 60000, "businessKey": business_key}
        got = rest.post(
            "/external-task/fetchAndLock",
            json={"workerId": worker, "maxTasks": 1, "topics": [topic]},
        )
        assert got.status_code == 200, got.text
        return got.json()

    (task,) = eventually(fetch)
    assert task["activityId"] == "bd_open_follow_up"
    assert task["processDefinitionKey"].endswith("__every__bd")
    child = {"bd_open_follow_up_child": {"value": str(uuid.uuid4()), "type": "String"}}
    done = rest.post(
        f"/external-task/{task['id']}/complete", json={"workerId": worker, "variables": child}
    )
    assert done.status_code == 204, done.text
    message = {
        "messageName": "zm_child_done__bd_open_follow_up",
        "processInstanceId": task["processInstanceId"],
        "processVariables": {"bd_open_follow_up_result": {"value": result, "type": "String"}},
    }
    sent = eventually(lambda: rest.post("/message", json=message), lambda r: r.status_code < 400)
    assert sent.status_code == 204, sent.text
    return task["processInstanceId"]


def test_linked_case_walk(rest, deploy) -> None:
    """#223: a step opens a case of another flow and waits for it. The stage holds at the
    external task, then at the message catch; the result the message carries is on the stage
    instance, and the task after it branches on it: done for a child that completed, skipped
    for one that was rejected."""
    release = compile(doc(json.loads(EVERY.read_text())), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "linked-case-test")
    for result in ("completed", "rejected"):
        business_key, _ = start_every(rest, release, 5000)
        complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")
        complete(rest, business_key, "bd_route")
        complete(rest, business_key, "bd_lane_b")
        # a message nobody waits for yet is refused (400): the worker retries it next pass
        early = rest.post("/message", json={"messageName": "zm_child_done__bd_open_follow_up"})
        assert early.status_code == 400
        stage_id = linked_step(rest, business_key, result)
        values = rest.get(
            "/history/variable-instance",
            params={"processInstanceId": stage_id, "variableName": "bd_open_follow_up_result"},
        ).json()
        assert [v["value"] for v in values] == [result]
        if result == "completed":  # the completed branch: the task after the step is asked
            complete(rest, business_key, "bd_after_follow_up")
        else:  # the rejected branch skips it: Legal is next
            after = rest.get(
                "/task",
                params={
                    "processInstanceBusinessKey": business_key,
                    "taskDefinitionKey": "bd_after_follow_up",
                },
            ).json()
            assert after == []
        complete(rest, business_key, "bd_peers")  # the peer review (#250) comes next either way
        complete(rest, business_key, "legal_prep")  # then the parent goes on to Legal


def run_timers(rest: httpx.Client, task_key: str, business_key: str, kind: str) -> None:
    """Execute the task's timer jobs of one kind (`timer-task-listener` or `timer-transition`)
    instead of waiting for them (#219)."""
    (task,) = rest.get(
        "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": task_key}
    ).json()
    jobs = rest.get("/job", params={"processInstanceId": task["processInstanceId"]}).json()
    ran = 0
    for job in jobs:
        definition = rest.get(f"/job-definition/{job['jobDefinitionId']}").json()
        if definition["jobType"] == kind:
            done = rest.post(f"/job/{job['id']}/execute")
            assert done.status_code == 204, done.text
            ran += 1
    assert ran, (kind, jobs)


def test_escalation_timer_adds_the_next_level(rest, deploy) -> None:
    release = compile(doc(json.loads(EVERY.read_text())), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "sla-escalation-test")
    business_key, _ = start_every(rest, release, 50)
    complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")
    complete(rest, business_key, "bd_route")  # area 50: bd_small, done by bd L1
    run_timers(rest, "bd_small", business_key, "timer-task-listener")
    (task,) = rest.get(
        "/task",
        params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "bd_small"},
    ).json()
    links = rest.get(f"/task/{task['id']}/identity-links").json()
    groups = {link["groupId"] for link in links if link["type"] == "candidate"}
    assert {"bd__L1", "bd__L2", "role__cfo"} <= groups
    assert task["due"]  # P2D from creation


def test_breach_timer_auto_rejects(rest, deploy) -> None:
    release = compile(doc(json.loads(EVERY.read_text())), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "sla-breach-test")
    business_key, main_id = start_every(rest, release, 5000)
    complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")
    complete(rest, business_key, "bd_route")
    complete(rest, business_key, "bd_lane_b")
    linked_step(rest, business_key, "rejected")  # the follow-up (#223): rejected skips its task
    complete(rest, business_key, "bd_peers")
    complete(rest, business_key, "legal_prep")
    complete(rest, business_key, "legal_draft")
    run_timers(rest, "legal_draft__appr_legal_L2", business_key, "timer-transition")
    assert main_variable(rest, main_id, "case_status") == ["closed:legal"]
    # the auto-reject went through the gateway, so the outcome and comment are on the instance
    outcome = rest.get(
        "/history/variable-instance", params={"variableName": "legal_draft__appr_legal_L2_outcome"}
    ).json()
    assert "reject" in [v["value"] for v in outcome]
    # the breach cut the stage short there and then: how the case page knows that it was this one
    # that ended the case (issue 552, `cases.breach_events`)
    [stage] = rest.get(
        "/history/activity-instance",
        params={"processInstanceId": main_id, "activityId": "call_legal"},
    ).json()
    [fired] = rest.get(
        "/history/activity-instance",
        params={
            "processInstanceId": stage["calledProcessInstanceId"],
            "activityId": "legal_draft__appr_legal_L2_breach",
        },
    ).json()
    assert stage["canceled"]
    assert abs(_at(stage["endTime"]) - _at(fired["endTime"])) < timedelta(seconds=5)


def eventually[T](read: Callable[[], T], done: Callable[[T], bool] = bool, wait: float = 20) -> T:
    """`read()` until `done` holds or `wait` seconds pass (then the last read): a stage starts as
    an async job (#261), seconds after the step before it committed."""
    deadline = time.monotonic() + wait
    while not done(got := read()) and time.monotonic() < deadline:
        time.sleep(0.2)
    return got


def _engine_variables(values: dict[str, Any]) -> dict[str, Any]:
    """As the API sends them (`zm_api.operaton.variables`): typed plain values only."""
    out: dict[str, Any] = {}
    for name, value in values.items():
        kind = (
            "Null"
            if value is None
            else "Boolean"
            if isinstance(value, bool)
            else "Long"
            if isinstance(value, int)
            else "Double"
            if isinstance(value, float)
            else "String"
        )
        out[name] = {"value": value, "type": kind}
    return out


def test_the_engine_agrees_with_the_evaluator_on_every_condition_vector(rest) -> None:
    """#214: each shared vector's compiled JUEL, run on the engine, takes the branch the Python
    evaluator predicts; an unset field evaluates false with no engine error (every variable a
    rule reads starts as null, as the API does at case start)."""
    from pydantic import TypeAdapter

    from zm_compiler.bpmn import End, Proc
    from zm_compiler.conditions import juel
    from zm_schema.blocks import count_var, sum_var
    from zm_schema.conditions import engine_value, rows_value
    from zm_schema.models import Condition

    vectors = json.loads(
        (Path(__file__).parents[2] / "schema/tests/condition_vectors.json").read_text()
    )
    types = {k: f["type"] for k, f in vectors["fields"].items()}
    names = [*types, "initiator_groups", *(f"{t}_outcome" for t in vectors["outcomes"])]
    totals = [
        (k, v(k)) for k, t in types.items() if t == "line_items" for v in (count_var, sum_var)
    ]
    names += [var for _, var in totals]
    adapter: TypeAdapter[Any] = TypeAdapter(Condition)
    run = uuid.uuid4().hex[:6]
    files = {}
    for i, v in enumerate(vectors["vectors"]):
        expr = juel(adapter.validate_python(v["condition"]), types, vectors["levels"])
        p = Proc(f"zm_vec_{run}_{i}", v["name"])
        p.node("start", "start")
        p.node("gw", "xor")
        p.flow("start", "gw")
        p.flow("gw", End("Yes", sets=[("result", "yes")]), f"${{{expr}}}", hint="yes")
        p.flow("gw", End("No", sets=[("result", "no")]), f"${{!({expr})}}", hint="no")
        files[f"vec_{i}.bpmn"] = (f"vec_{i}.bpmn", p.xml(), "application/xml")
    response = rest.post(
        "/deployment/create",
        data={"deployment-name": f"vectors-{run}", "deployment-source": "zm-compiler-test"},
        files=files,
    )
    assert response.status_code == 200, response.text
    try:
        wrong = []
        for i, v in enumerate(vectors["vectors"]):
            values = dict.fromkeys(names) | {k: engine_value(x) for k, x in v["values"].items()}
            # as the API sends them, with the form that fills the list
            values |= {
                var: rows_value(var, v["values"][k]) for k, var in totals if k in v["values"]
            }
            started = rest.post(
                f"/process-definition/key/zm_vec_{run}_{i}/start",
                json={"variables": _engine_variables(values)},
            )
            assert started.status_code == 200, (v["name"], started.text)
            result = main_variable(rest, started.json()["id"], "result")
            if result != ["yes" if v["expected"] else "no"]:
                wrong.append((v["name"], result))
        assert wrong == []
    finally:
        rest.delete(f"/deployment/{response.json()['id']}", params={"cascade": "true"})


def test_the_engine_reads_today_in_the_clients_timezone(rest) -> None:
    """Issue 497: the compiled rule and the evaluator agree on the days around today. The two
    zones are 25 hours apart, so their dates differ whatever the time is: an engine that read its
    own zone, or UTC, would be wrong in one of them."""
    from pydantic import TypeAdapter

    from zm_compiler.bpmn import End, Proc
    from zm_compiler.conditions import juel
    from zm_schema.conditions import day_from, evaluate, from_today, today_in
    from zm_schema.models import Condition

    adapter: TypeAdapter[Any] = TypeAdapter(Condition)
    types, run = {"expiry": "date"}, uuid.uuid4().hex[:6]
    files, cases = {}, []
    offsets = ("today", "P30D", "-P2W", "P1M", "-P1Y")
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):
        for op in ("before", "on_or_after"):
            for value in offsets:
                i = len(cases)
                cond = adapter.validate_python({"field": "expiry", "op": op, "value": value})
                expr = juel(cond, types, {}, (), zone)
                p = Proc(f"zm_today_{run}_{i}", f"{op} {value} {zone}")
                p.node("start", "start")
                p.node("gw", "xor")
                p.flow("start", "gw")
                p.flow("gw", End("Yes", sets=[("result", "yes")]), f"${{{expr}}}", hint="yes")
                p.flow("gw", End("No", sets=[("result", "no")]), f"${{!({expr})}}", hint="no")
                files[f"today_{i}.bpmn"] = (f"today_{i}.bpmn", p.xml(), "application/xml")
                cases.append((zone, op, value, cond))
    response = rest.post(
        "/deployment/create",
        data={"deployment-name": f"today-{run}", "deployment-source": "zm-compiler-test"},
        files=files,
    )
    assert response.status_code == 200, response.text
    try:
        wrong = []
        for i, (zone, op, value, cond) in enumerate(cases):
            for away in (-1, 0, 1, None):
                for _ in range(2):  # again when midnight fell between the two readings
                    today = today_in(zone)
                    offset = from_today(value)
                    assert offset is not None
                    day = day_from(today, *offset)
                    at = None if away is None else (day + timedelta(days=away)).isoformat()
                    started = rest.post(
                        f"/process-definition/key/zm_today_{run}_{i}/start",
                        json={"variables": _engine_variables({"expiry": at})},
                    )
                    assert started.status_code == 200, (zone, op, value, started.text)
                    if today_in(zone) == today:
                        break
                want = "yes" if evaluate(cond, {"expiry": at}, types, None, today) else "no"
                got = main_variable(rest, started.json()["id"], "result")
                if got != [want]:
                    wrong.append((zone, op, value, at, got))
        assert wrong == []
    finally:
        rest.delete(f"/deployment/{response.json()['id']}", params={"cascade": "true"})


def test_a_case_walks_through_a_shared_subflow(rest, deploy) -> None:
    """Two flows use `kyc`: each case does its own BD step, then the inner steps (the inner
    instances run under the sub-flow's process), then moves on; a close (or reject) inside it ends
    the case as `closed:<inner stage>` (`rejected:`)."""
    wf = copy.deepcopy(TWO_STAGE)
    wf["schema_version"] = 9
    legal = wf["flows"][0]["stages"].pop()
    wf["subflows"] = {
        "kyc": {
            "name": "KYC",
            "stages": [
                {**legal, "key": "id_check", "name": "ID check", "after": []}
                | {
                    "tasks": [
                        {"id": "kyc_id", "name": "Check the ID", "performer": {"initiator": True}}
                    ]
                },
                {**legal, "key": "aml", "name": "AML", "after": ["id_check"]}
                | {
                    "tasks": [
                        {
                            "id": "kyc_aml",
                            "name": "Screen",
                            "performer": {"initiator": True},
                            "outcomes": [
                                {"id": "ok", "label": "Clear"},
                                {"id": "stop", "label": "Stop", "to": "@close"},
                                {"id": "fail", "label": "Fail", "to": "@reject"},
                            ],
                        }
                    ]
                },
            ],
        }
    }
    second = copy.deepcopy(wf["flows"][0])
    second["key"] = "vendor"
    second["stages"][0]["tasks"][0]["id"] = "vendor_task"
    wf["flows"][0]["stages"].append({"use": "kyc", "key": "kyc_step", "after": ["bd"]})
    second["stages"].append({"use": "kyc", "key": "kyc_step", "after": ["bd"]})
    wf["flows"].append(second)
    release = compile(doc(wf), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "subflow-test")

    def start(flow: str) -> tuple[str, str]:
        business_key = f"S-{uuid.uuid4().hex[:6]}"
        started = rest.post(
            f"/process-definition/key/{release.process_keys[flow]}/start",
            json={
                "businessKey": business_key,
                "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
            },
        )
        assert started.status_code == 200, started.text
        return business_key, started.json()["id"]

    for flow, first, outcome, status in (
        ("store_launch", "bd_task", "ok", "completed"),
        ("vendor", "vendor_task", "ok", "completed"),
        ("vendor", "vendor_task", "stop", "closed:aml"),
        ("vendor", "vendor_task", "fail", "rejected:aml"),
    ):
        key, main_id = start(flow)
        complete(rest, key, first)
        complete(rest, key, "kyc_id")
        complete(rest, key, "kyc_aml", kyc_aml_outcome=outcome)
        found = rest.get(
            "/history/variable-instance",
            params={"processInstanceId": main_id, "variableName": "case_status"},
        ).json()
        assert [v["value"] for v in found] == [status]


def test_decisions_and_lanes_run_on_the_engine(rest, deploy) -> None:
    """#215: a `first` decision takes its branch or goes on; an `all` one opens every branch
    that holds, else otherwise; lanes with an approval and a rework loop join before the next
    step."""
    legal = {"department": "legal", "level": 1}
    big = {"field": "site_name", "op": "eq", "value": "Big"}

    def step(task_id: str, **more: Any) -> dict[str, Any]:
        return {"id": task_id, "name": task_id.title(), "performer": legal, **more}

    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["flows"][0]["stages"][1]["tasks"] = [
        step("intake"),
        {
            "key": "spend",
            "name": "Spend",
            "branches": [{"label": "Big", "when": big, "steps": [step("cfo")]}],
        },
        {
            "key": "kit",
            "name": "Kit",
            "mode": "all",
            "branches": [
                {"label": "Laptop", "when": big, "steps": [step("it")]},
                {"label": "Desk", "when": big, "steps": [step("facilities")]},
            ],
            "otherwise": [step("nothing")],
        },
        {
            "key": "both",
            "lanes": [
                [step("draft", approval={"chain": [{"approver": legal}], "allow_self": True})],
                [
                    step("setup"),
                    step(
                        "check",
                        outcomes=[
                            {"id": "ok", "label": "OK"},
                            {"id": "redo", "label": "Redo", "to": "setup"},
                        ],
                    ),
                ],
            ],
        },
        step("after"),
    ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "blocks-test")

    def open_now(business_key: str) -> list[str]:
        found = eventually(
            lambda: rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
        )
        return sorted(t["taskDefinitionKey"] for t in found)

    for site, path in (("Big", ["cfo", "facilities", "it"]), ("Small", ["nothing"])):
        business_key = f"B-{uuid.uuid4().hex[:6]}"
        started = rest.post(
            f"/process-definition/key/{release.process_keys['store_launch']}/start",
            json={
                "businessKey": business_key,
                "variables": {
                    "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                    "site_name": {"value": site, "type": "String"},
                },
            },
        )
        assert started.status_code == 200, started.text
        complete(rest, business_key, "bd_task")
        complete(rest, business_key, "intake")
        if site == "Big":
            complete(rest, business_key, "cfo")
        assert open_now(business_key) == [t for t in path if t != "cfo"], site
        for task in path[1:] if site == "Big" else path:
            complete(rest, business_key, task)
        assert open_now(business_key) == ["draft", "setup"]
        complete(rest, business_key, "draft")
        appr = "draft__appr_legal_L1"
        complete(rest, business_key, appr, **{f"{appr}_outcome": "approve"})
        complete(rest, business_key, "setup")
        complete(rest, business_key, "check", check_outcome="redo")  # back in its lane
        complete(rest, business_key, "setup")
        assert open_now(business_key) == ["check"]  # the other lane is done, the join waits
        complete(rest, business_key, "check", check_outcome="ok")
        assert open_now(business_key) == ["after"]


def test_a_rejected_kyc_ends_the_vendor_track_while_the_site_track_goes_on(rest, deploy) -> None:
    """#216: KYC's approval `on_reject: end_stage` ends the KYC stage with `kyc_result =
    rejected`; Finance setup's `run_if: {stage: kyc, is: completed}` skips it, the site track
    goes on and the case stays open until the survey is done. Approved, Finance runs."""
    release = compile(doc(two_tracks()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "stage-rules-test")
    appr = "kyc_check__appr_legal_L2"

    for outcome in ("reject", "approve"):
        business_key = f"K-{uuid.uuid4().hex[:6]}"
        started = rest.post(
            f"/process-definition/key/{release.process_keys['store_launch']}/start",
            json={
                "businessKey": business_key,
                "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
            },
        )
        assert started.status_code == 200, started.text
        main_id = started.json()["id"]

        def open_now(want: list[str], key: str = business_key) -> list[str]:
            found = eventually(
                lambda: sorted(
                    t["taskDefinitionKey"]
                    for t in rest.get("/task", params={"processInstanceBusinessKey": key}).json()
                ),
                lambda got: got == want,
            )
            return found

        complete(rest, business_key, "bd_task")
        assert open_now(["kyc_check", "site_survey"]) == ["kyc_check", "site_survey"]
        complete(rest, business_key, "kyc_check")
        complete(rest, business_key, appr, **{f"{appr}_outcome": outcome})
        if outcome == "reject":
            assert open_now(["site_survey"]) == ["site_survey"], outcome  # Finance skipped
            assert main_variable(rest, main_id, "kyc_result") == ["rejected"]
            assert main_variable(rest, main_id, "finance_result") == ["skipped"]
            assert main_variable(rest, main_id, "m_finance") == ["skipped"]
            assert main_variable(rest, main_id, "case_status") == ["open"]
        else:
            assert open_now(["fin_setup", "site_survey"]) == ["fin_setup", "site_survey"]
            complete(rest, business_key, "fin_setup")
        complete(rest, business_key, "site_survey")
        status = eventually(
            lambda m=main_id: main_variable(rest, m, "case_status"), lambda v: v == ["completed"]
        )
        assert status == ["completed"], outcome
        if outcome == "approve":
            assert main_variable(rest, main_id, "kyc_result") == ["completed"]
            assert main_variable(rest, main_id, "finance_result") == ["completed"]


def conditional_chain() -> dict[str, Any]:
    """BD's task approved by BD L2 always, by the group one level above the initiator when the
    total is over 5 L, and by Legal L2 when it is over 50 L (#217). Amounts are in lakh (L)."""
    wf = copy.deepcopy(TWO_STAGE)
    wf["fields"]["total"] = {"type": "number", "label": "Total (L)"}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "total"}])
    wf["flows"][0]["stages"][0]["tasks"][0]["approval"] = {
        "chain": [
            {"approver": {"department": "bd", "level": 2}},
            {
                "approver": {"relative": "initiator", "up": 1},
                "when": {"field": "total", "op": "gt", "value": 5},
            },
            {
                "approver": {"department": "legal", "level": 2},
                "when": {"field": "total", "op": "gt", "value": 50},
            },
        ],
        "allow_self": False,
    }
    wf["schema_version"] = 3
    return wf


@pytest.mark.parametrize(("total", "steps"), [(7, 2), (60, 3)])
def test_a_conditional_chain_takes_two_steps_for_7_l_and_three_for_60_l(
    rest, deploy, total, steps
) -> None:
    """The steps whose condition holds run, in order, each by its own group; the others are
    skipped, and the stage moves on after the last one that ran. Stages start as async jobs, so
    every wait is an `eventually`."""
    release = compile(doc(conditional_chain()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "conditional-approval-test")
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "initiator_up_1": {"value": "bd__L2", "type": "String"},  # set by the API at start
                "total": {"value": total, "type": "Long"},
            },
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "bd_task")
    ran = []
    for step, group in (
        ("bd_task__appr_bd_L2", "bd__L2"),
        ("bd_task__appr_up1", "bd__L2"),  # the case's own group, from initiator_up_1
        ("bd_task__appr_legal_L2", "legal__L2"),
    ):
        found = eventually(
            lambda s=step: rest.get(
                "/task",
                params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": s},
            ).json(),
            wait=20 if len(ran) < steps else 3,  # a step that isn't due: don't wait for it long
        )
        if len(ran) >= steps:
            assert found == [], f"{step} ran for {total} L"
            continue
        assert len(found) == 1, (step, found)
        links = rest.get(f"/task/{found[0]['id']}/identity-links").json()
        assert group in {link["groupId"] for link in links if link["type"] == "candidate"}
        complete(rest, business_key, step, **{f"{step}_outcome": "approve"})
        ran.append(step)
    assert len(ran) == steps
    # and Legal's own step follows the last approval that ran
    legal = eventually(
        lambda: rest.get(
            "/task",
            params={
                "processInstanceBusinessKey": business_key,
                "taskDefinitionKey": "legal_review",
            },
        ).json()
    )
    assert len(legal) == 1


def role_chain() -> dict[str, Any]:
    """Issue 509: BD's task approved by Finance L2 always, then by whoever holds the Business admin
    role when the amount is above 10 L (in rupees)."""
    wf = copy.deepcopy(TWO_STAGE)
    levels = [{"n": 1, "name": "Analyst"}, {"n": 2, "name": "Controller"}]
    wf["org"]["departments"].append({"key": "finance", "name": "Finance", "levels": levels})
    wf["org"]["roles"] = [{"key": "business_admin", "name": "Business admin"}]
    wf["fields"]["amount"] = {"type": "number", "label": "Amount"}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "amount"}])
    wf["flows"][0]["stages"][0]["tasks"][0]["approval"] = {
        "chain": [
            {"approver": {"department": "finance", "level": 2}},
            {
                "approver": {"role": "business_admin"},
                "when": {"field": "amount", "op": "gt", "value": 1_000_000},
            },
        ],
        "allow_self": False,
    }
    wf["schema_version"] = 3
    return wf


@pytest.mark.parametrize(("amount", "steps"), [(1_200_000, 2), (500_000, 1)])
def test_a_role_step_opens_for_the_roles_holders_only_above_10_l(
    rest, deploy, amount, steps
) -> None:
    """Issue 509, AC1: at 12 L the second step opens for `role__business_admin` alone (no level
    group); at 5 L it is skipped and Legal follows Finance's approval."""
    release = compile(doc(role_chain()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "role-approval-test")
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "amount": {"value": amount, "type": "Long"},
            },
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "bd_task")
    expected = [
        ("bd_task__appr_finance_L2", {"finance__L2"}),
        ("bd_task__appr_role_business_admin", {"role__business_admin"}),
    ]
    for i, (step, groups) in enumerate(expected):
        found = eventually(
            lambda s=step: rest.get(
                "/task",
                params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": s},
            ).json(),
            wait=20 if i < steps else 3,
        )
        if i >= steps:
            assert found == [], f"{step} ran for {amount}"
            continue
        assert len(found) == 1, (step, found)
        links = rest.get(f"/task/{found[0]['id']}/identity-links").json()
        assert {x["groupId"] for x in links if x["type"] == "candidate"} == groups
        assert not any(x.get("userId") for x in links if x["type"] == "candidate")
        complete(rest, business_key, step, **{f"{step}_outcome": "approve"})
    legal = eventually(
        lambda: rest.get(
            "/task",
            params={
                "processInstanceBusinessKey": business_key,
                "taskDefinitionKey": "legal_review",
            },
        ).json()
    )
    assert len(legal) == 1


@pytest.mark.parametrize("version", [7, 8])
def test_a_role_steps_reject_ends_the_case_as_its_draft_says(rest, deploy, version) -> None:
    """Issue 552: a role (issue 509) that rejects ends the case as a level's reject does."""
    data = role_chain()
    data["schema_version"] = version
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "role-reject-test")
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "amount": {"value": 1_200_000, "type": "Long"},
            },
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "bd_task")
    finance, role = "bd_task__appr_finance_L2", "bd_task__appr_role_business_admin"
    complete(rest, business_key, finance, **{f"{finance}_outcome": "approve"})
    complete(rest, business_key, role, **{f"{role}_outcome": "reject"})
    status = eventually(
        lambda: main_variable(rest, started.json()["id"], "case_status"), lambda s: s != ["open"]
    )
    assert status == ["closed:bd" if version == 7 else "rejected:bd"]
    assert _open_keys(rest, business_key) == []


# --- issue 228: rule tables ----------------------------------------------------------------------

RULES = Path(__file__).parents[2] / "schema" / "tests" / "valid" / "rule_tables.json"
LAKH = 100_000


@pytest.mark.parametrize(
    ("region", "category", "amount", "row", "level"),
    [
        ("north", "it", 12 * LAKH, 1, "finance__L3"),
        ("south", "it", 60 * LAKH, 2, "management__L2"),
        ("north", "retail", 12 * LAKH, 3, "finance__L2"),
        ("north", "it", 5 * LAKH, 3, "finance__L2"),
    ],
)
def test_the_deployed_decision_table_decides_as_written(
    rest, deploy, region, category, amount, row, level
) -> None:
    """The compiled DMN deploys with the release and, evaluated over REST, picks the first row
    that matches, as `test_rule_table` reads it (`zm_row`)."""
    slug = f"t{uuid.uuid4().hex[:6]}"
    body = deploy(compile(doc(json.loads(RULES.read_text())), slug), "rule-table-test")
    found = rest.get(
        "/decision-definition",
        params={"deploymentId": body["id"], "key": f"zm_{slug}__rule__approver_matrix"},
    ).json()
    assert len(found) == 1, found
    values = _engine_variables({"region": region, "category": category, "amount": amount})
    result = rest.post(
        f"/decision-definition/{found[0]['id']}/evaluate", json={"variables": values}
    )
    assert result.status_code == 200, result.text
    [hit] = result.json()
    assert (hit["zm_row"]["value"], hit["level"]["value"]) == (row, level)


def test_a_blank_input_matches_no_ne_cell(rest, deploy) -> None:
    """`ne` on a blank (null) input is false, as in a condition: the default row decides."""
    wf = json.loads(RULES.read_text())
    wf["rules"]["approver_matrix"]["rows"][0]["when"][0] = {"op": "ne", "value": "south"}
    slug = f"t{uuid.uuid4().hex[:6]}"
    body = deploy(compile(doc(wf), slug), "rule-table-null-test")
    [found] = rest.get(
        "/decision-definition",
        params={"deploymentId": body["id"], "key": f"zm_{slug}__rule__approver_matrix"},
    ).json()
    values = _engine_variables({"region": None, "category": "it", "amount": 12 * LAKH})
    result = rest.post(f"/decision-definition/{found['id']}/evaluate", json={"variables": values})
    assert result.status_code == 200, result.text
    assert [h["level"]["value"] for h in result.json()] == ["finance__L2"]


@pytest.mark.parametrize(
    ("region", "amount", "group", "cleared"),
    [
        ("north", 12 * LAKH, "finance__L3", False),
        ("south", 60 * LAKH, "management__L2", False),
        # as for a skipped step or a case moved past it: the default row's group
        ("north", 12 * LAKH, "finance__L2", True),
    ],
)
def test_a_case_goes_to_the_level_the_rule_table_gives(
    rest, deploy, region, amount, group, cleared
) -> None:
    """The rule step sets `approver_matrix__level` before the task; its approval step goes to
    that group (the default row's when it is null); and a branch reading the output runs the
    board pack only for management."""
    release = compile(doc(json.loads(RULES.read_text())), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "rule-table-case-test")
    business_key = f"CX-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['capex']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables(
                {
                    "initiator_groups": ",bd__L1,",
                    "region": region,
                    "category": "it",
                    "amount": amount,
                }
            ),
        },
    )
    assert started.status_code == 200, started.text
    if cleared:  # the rule step set it in the stage's own process, where confirm waits
        [confirm] = eventually(
            lambda: rest.get(
                "/task",
                params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "confirm"},
            ).json()
        )
        var = f"/process-instance/{confirm['processInstanceId']}/variables/approver_matrix__level"
        assert rest.put(var, json={"value": None, "type": "Null"}).status_code == 204
    complete(rest, business_key, "confirm")
    step = "confirm__appr_rule_approver_matrix_level"
    found = eventually(
        lambda: rest.get(
            "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": step}
        ).json()
    )
    assert len(found) == 1, found
    links = rest.get(f"/task/{found[0]['id']}/identity-links").json()
    assert {link["groupId"] for link in links if link["type"] == "candidate"} == {group}
    complete(rest, business_key, step, **{f"{step}_outcome": "approve"})
    board = eventually(
        lambda: rest.get(
            "/task",
            params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "board_pack"},
        ).json(),
        wait=20 if group == "management__L2" else 3,
    )
    assert len(board) == (1 if group == "management__L2" else 0)


def test_a_rule_step_that_throws_is_an_incident_not_the_users_rollback(rest, deploy) -> None:
    """Issue 261 (261b): a rule step runs as a job. The step before it commits; the decision
    fails (its key reads a variable nobody set), becomes an incident on the rule step, and once
    the cause is fixed a retry moves the case on to the approval."""
    wf = json.loads(RULES.read_text())
    prep = {"id": "prep", "name": "Prepare", "performer": {"initiator": True}}
    wf["flows"][0]["stages"][0]["tasks"].insert(0, prep)
    slug = f"t{uuid.uuid4().hex[:6]}"
    release = compile(doc(wf), slug)
    stage_key = f"{release.process_keys['capex']}__approval"
    stage = f"{stage_key}.bpmn"
    good = f'operaton:decisionRef="zm_{slug}__rule__approver_matrix"'.encode()
    assert good in release.bpmn[stage]
    broken = release.bpmn[stage].replace(good, b'operaton:decisionRef="${fix_me}"')
    deploy(replace(release, bpmn={**release.bpmn, stage: broken}), "rule-incident-test")

    business_key = f"CX-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['capex']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables(
                {"initiator_groups": ",bd__L1,", "region": "north", "category": "it", "amount": 1}
            ),
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "prep")  # the user's submit succeeds: 204

    def job() -> list[dict[str, Any]]:
        params = {"processDefinitionKey": stage_key, "activityId": "pick_approver"}
        return rest.get("/job", params=params).json()

    [failed] = eventually(job, lambda js: bool(js) and js[0].get("exceptionMessage") is not None)
    # the engine read R3/PT1M from the rule task: 3 tries, the next one a minute on (the default
    # strategy would also leave 2 retries, but due at once)
    assert failed["retries"] == 2, failed
    due = datetime.strptime(failed["dueDate"], "%Y-%m-%dT%H:%M:%S.%f%z")
    assert timedelta(seconds=30) < due - datetime.now(UTC) < timedelta(seconds=90), failed
    # don't wait out R3/PT1M: give up its retries now, as the third failure would
    assert rest.put(f"/job/{failed['id']}/retries", json={"retries": 0}).status_code == 204
    stage_id = failed["processInstanceId"]
    (incident,) = rest.get("/incident", params={"processInstanceId": stage_id}).json()
    assert incident["activityId"] == "pick_approver"
    assert not rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()

    # the owner fixes the cause and retries: the rule decides and the approval opens
    fix = {"value": f"zm_{slug}__rule__approver_matrix", "type": "String"}
    assert rest.put(f"/process-instance/{stage_id}/variables/fix_me", json=fix).status_code == 204
    assert rest.put(f"/job/{failed['id']}/retries", json={"retries": 1}).status_code == 204
    assert rest.post(f"/job/{failed['id']}/execute").status_code == 204
    complete(rest, business_key, "confirm")


def test_a_watch_opens_the_cfo_step_once_when_the_budget_goes_above_50_l(rest, deploy) -> None:
    """Issue 249: below ₹50 L nothing happens; a submission above it opens the CFO step at once,
    mid-stage; a second raise opens no other; the stage waits for the step before Legal."""
    release = compile(doc(watched()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "watch-test")

    def start() -> str:
        business_key = f"T-{uuid.uuid4().hex[:6]}"
        started = rest.post(
            f"/process-definition/key/{release.process_keys['store_launch']}/start",
            json={
                "businessKey": business_key,
                "variables": _engine_variables(
                    {"initiator_groups": ",bd__L1,", "bud_total": None}  # as the API starts it
                ),
            },
        )
        assert started.status_code == 200, started.text
        return business_key

    def open_tasks(business_key: str, key: str, wait: float = 20) -> list[dict[str, Any]]:
        return eventually(
            lambda: rest.get(
                "/task",
                params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": key},
            ).json(),
            wait=wait,
        )

    def submit(business_key: str, key: str, budget: int | None = None) -> None:
        (task,) = open_tasks(business_key, key)
        values = {} if budget is None else {"bud_total": budget}
        done = rest.post(
            f"/task/{task['id']}/complete", json={"variables": _engine_variables(values)}
        )
        assert done.status_code == 204, done.text

    # below the threshold, twice: no CFO step, and the case moves on to Legal
    low = start()
    submit(low, "bd_task", 3_000_000)
    submit(low, "bd_revise", 4_000_000)
    assert len(open_tasks(low, "legal_review")) == 1
    assert open_tasks(low, "cfo_ok", wait=0) == []

    # above it: the CFO step opens at once, beside the revision
    high = start()
    submit(high, "bd_task", 6_000_000)
    assert len(open_tasks(high, "cfo_ok")) == 1
    assert len(open_tasks(high, "bd_revise")) == 1
    # a second raise opens no other
    submit(high, "bd_revise", 7_000_000)
    assert len(open_tasks(high, "cfo_ok", wait=2)) == 1
    # BD's own steps are done, but its stage waits for the CFO step
    assert open_tasks(high, "legal_review", wait=2) == []
    submit(high, "cfo_ok")
    assert len(open_tasks(high, "legal_review")) == 1


def test_a_flow_watch_fires_once_across_stages_running_at_once(rest, deploy) -> None:
    """Issue 249: BD and Legal run at once and both fill the budget; the flag is the case's
    (its main instance's), so the second raise, in the other stage, fires nothing."""
    data = watched()
    bd, legal = data["flows"][0]["stages"]
    del bd["watch"]
    bd["tasks"] = bd["tasks"][:1]
    legal["after"] = []
    legal["tasks"][0]["form"] = "budget"
    data["flows"][0]["watch"] = [
        {
            "key": "big",
            "when": {"field": "bud_total", "op": "gt", "value": 5000000},
            "then": {"notify": [{"to": "initiator", "channel": "in_app"}]},
        }
    ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "flow-watch-test")
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables({"initiator_groups": ",bd__L1,", "bud_total": None}),
        },
    )
    assert started.status_code == 200, started.text

    def submit(key: str, budget: int, **more: str) -> None:
        (task,) = eventually(
            lambda: rest.get(
                "/task",
                params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": key},
            ).json()
        )
        values = _engine_variables({"bud_total": budget, **more})
        done = rest.post(f"/task/{task['id']}/complete", json={"variables": values})
        assert done.status_code == 204, done.text

    def fired() -> int:
        instances = rest.get(
            "/history/process-instance", params={"processInstanceBusinessKey": business_key}
        ).json()
        return sum(
            len(
                rest.get(
                    "/history/activity-instance",
                    params={"processInstanceId": i["id"], "activityId": "watch__big-start"},
                ).json()
            )
            for i in instances
        )

    submit("bd_task", 6_000_000)
    assert eventually(fired) == 1
    submit("legal_review", 7_000_000, legal_review_outcome="approve")
    time.sleep(1)
    assert fired() == 1


def _start_multi(rest: httpx.Client, release: Release, **values: Any) -> tuple[str, str]:
    business_key = f"M-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables({"initiator_groups": ",bd__L1,", **values}),
        },
    )
    assert started.status_code == 200, started.text
    return business_key, started.json()["id"]


def _open(rest: httpx.Client, business_key: str, key: str, n: int) -> list[dict[str, Any]]:
    query = {"processInstanceBusinessKey": business_key, "taskDefinitionKey": key}
    found = eventually(lambda: rest.get("/task", params=query).json(), lambda t: len(t) == n)
    assert len(found) == n, (key, found)
    return found


def _decide(rest: httpx.Client, task: dict[str, Any], name: str, value: str) -> None:
    body = {"variables": _engine_variables({name: value})}
    done = rest.post(f"/task/{task['id']}/complete", json=body)
    assert done.status_code == 204, done.text


@pytest.mark.parametrize("answers", [["approve", "approve"], ["approve", "reject"]])
def test_two_of_three_approve_and_the_third_task_closes(rest, deploy, answers) -> None:
    """Issue 218: `at_least {k: 2, of: 3}` opens three Legal L2 tasks. Two approvals complete the
    case and close the third task; one reject ends the step with the reject policy (the default)."""
    from .test_multi import STEP, n_of_m

    release = compile(doc(n_of_m()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "n-of-m-test")
    business_key, main_id = _start_multi(rest, release)
    complete(rest, business_key, "bd_task")
    complete(rest, business_key, "legal_review", legal_review_outcome="approve")
    three = _open(rest, business_key, STEP, 3)
    assert {t["name"] for t in three} == {"Legal review: Legal L2 approval (2 of 3)"}
    for task, answer in zip(three, answers, strict=False):
        _decide(rest, task, f"{STEP}_outcome", answer)
    expected = "completed" if answers[-1] == "approve" else "rejected:legal"
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda v: expected in v
    )
    assert expected in status
    query = {"processInstanceBusinessKey": business_key}
    assert rest.get("/task", params=query).json() == []  # the third one too


def test_a_for_each_opens_one_task_per_item_then_goes_on(rest, deploy) -> None:
    """Issue 218: three stores picked, three "Fit-out review" tasks open at once, each with its
    `loopCounter`; Legal's review opens only once all three are done."""
    from .test_multi import per_store

    release = compile(doc(per_store()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "for-each-test")
    business_key, _ = _start_multi(rest, release, stores=",s1,s2,s3,", stores_count=3)
    complete(rest, business_key, "bd_task")
    reviews = _open(rest, business_key, "fit_out", 3)
    counters = sorted(
        rest.get(f"/task/{t['id']}/variables/loopCounter").json()["value"] for t in reviews
    )
    assert counters == [0, 1, 2]
    # #422: each item task records the definition that created it (`DelegateTask` in a listener)
    origins = [rest.get(f"/task/{t['id']}/localVariables/zm_def").json()["value"] for t in reviews]
    assert origins == [t["processDefinitionId"] for t in reviews]
    for task in reviews[:2]:
        _decide(rest, task, "note", "ok")
    _open(rest, business_key, "fit_out", 1)
    _decide(rest, reviews[2], "note", "ok")
    _open(rest, business_key, "legal_review", 1)


def test_a_for_each_over_nothing_goes_straight_on(rest, deploy) -> None:
    """Issue 218: a list never filled (its count still null) runs no item."""
    from .test_multi import per_store

    release = compile(doc(per_store()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "for-each-none-test")
    business_key, _ = _start_multi(rest, release, stores=None, stores_count=None)
    complete(rest, business_key, "bd_task")
    _open(rest, business_key, "legal_review", 1)


def _review(rest: httpx.Client, task: dict[str, Any], site_ok: bool) -> None:
    body = {"variables": _engine_variables({"site_ok": site_ok})}
    done = rest.post(f"/task/{task['id']}/complete", json=body)
    assert done.status_code == 204, done.text


def test_a_sequential_for_each_opens_one_item_at_a_time(rest, deploy) -> None:
    """Issue 262: three stores, one review open at a time, in order; then Legal's review."""
    from .test_sequential import in_order

    release = compile(doc(in_order(until=None)), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "for-each-seq-test")
    business_key, _ = _start_multi(rest, release, stores=",s1,s2,s3,", stores_count=3)
    complete(rest, business_key, "bd_task")
    for n in range(3):
        [task] = _open(rest, business_key, "fit_out", 1)
        counter = rest.get(f"/task/{task['id']}/variables/loopCounter").json()["value"]
        assert counter == n
        _review(rest, task, site_ok=True)  # no `until`: a yes doesn't stop it
    _open(rest, business_key, "legal_review", 1)


def test_a_sequential_for_each_stops_once_its_until_holds(rest, deploy) -> None:
    """Issue 262: `until: site_ok is yes`; the second store says yes, so the third never opens
    and the stage goes on."""
    from .test_sequential import in_order

    release = compile(doc(in_order()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "for-each-until-test")
    business_key, _ = _start_multi(rest, release, stores=",s1,s2,s3,", stores_count=3)
    complete(rest, business_key, "bd_task")
    [first] = _open(rest, business_key, "fit_out", 1)
    _review(rest, first, site_ok=False)
    [second] = _open(rest, business_key, "fit_out", 1)
    assert second["id"] != first["id"]
    _review(rest, second, site_ok=True)
    _open(rest, business_key, "legal_review", 1)
    _open(rest, business_key, "fit_out", 0)


def test_a_blank_answer_cant_stop_a_sequential_for_each_with_an_older_value(rest, deploy) -> None:
    """Review of issue 262: `site_ok` is already yes when the loop starts (a run before, a
    correction); an item that leaves it blank doesn't stop the loop, as each item starts it
    empty."""
    from .test_sequential import in_order

    release = compile(doc(in_order()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "for-each-reset-test")
    business_key, _ = _start_multi(rest, release, stores=",s1,s2,", stores_count=2, site_ok=True)
    complete(rest, business_key, "bd_task")
    [first] = _open(rest, business_key, "fit_out", 1)
    done = rest.post(f"/task/{first['id']}/complete", json={"variables": {}})
    assert done.status_code == 204, done.text
    [second] = _open(rest, business_key, "fit_out", 1)
    assert second["id"] != first["id"]


def _controlled_case(
    rest: httpx.Client, release: Release, contract_start: str | None
) -> tuple[str, str]:
    business_key = f"W-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "contract_start": {
                    "value": contract_start,
                    "type": "String" if contract_start else "Null",
                },
            },
        },
    )
    assert started.status_code == 200, started.text
    return business_key, started.json()["id"]


def test_a_wait_until_a_date_opens_the_next_task_only_then(rest, deploy) -> None:
    """Issue 220: Legal waits until `contract_start` (tomorrow), then two days; each timer is a
    job due then. Executed early here, the review opens only after both."""
    from datetime import date, timedelta

    from .test_case_controls import controlled

    release = compile(doc(controlled()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "wait-test")
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    business_key, _ = _controlled_case(rest, release, tomorrow)
    complete(rest, business_key, "bd_task")

    def timer_jobs() -> list[dict[str, Any]]:
        key = f"{release.process_keys['store_launch']}__legal"
        legal = rest.get(
            "/process-instance", params={"businessKey": business_key, "processDefinitionKey": key}
        ).json()
        if not legal:
            return []
        query = {"processInstanceId": legal[0]["id"], "timers": "true"}
        return rest.get("/job", params=query).json()

    for kind in ("until", "after"):
        (job,) = eventually(timer_jobs, lambda jobs: len(jobs) == 1)
        assert rest.get("/task", params={"processInstanceBusinessKey": business_key}).json() == []
        if kind == "until":
            assert job["dueDate"].startswith(tomorrow)
        done = rest.post(f"/job/{job['id']}/execute")
        assert done.status_code == 204, done.text
    open_now = eventually(
        lambda: [
            t["taskDefinitionKey"]
            for t in rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
        ]
    )
    assert open_now == ["legal_review"]


def test_a_wait_on_an_empty_date_does_not_wait(rest, deploy) -> None:
    """Issue 220 review: a date left empty compiles to `PT0S`, so the task before the wait
    completes (a null `timeDate` would fail it) and the wait passes at once: the stage goes on to
    the next wait (`cool_off`, two days)."""
    from .test_case_controls import controlled

    release = compile(doc(controlled()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "wait-empty-test")
    business_key, _ = _controlled_case(rest, release, None)
    complete(rest, business_key, "bd_task")
    key = f"{release.process_keys['store_launch']}__legal"

    def timers() -> list[str]:
        legal = rest.get(
            "/process-instance", params={"businessKey": business_key, "processDefinitionKey": key}
        ).json()
        if not legal:
            return []
        query = {"processInstanceId": legal[0]["id"], "timers": "true"}
        return [
            a
            for a in ("wait_start", "cool_off")
            for _ in rest.get("/job", params={**query, "activityId": a}).json()
        ]

    assert eventually(timers, lambda found: found == ["cool_off"]) == ["cool_off"]


def test_a_held_case_refuses_a_complete_and_resume_restores_it(rest, deploy) -> None:
    """Issue 220: hold suspends the main instance and each stage found by the business key; a
    suspended task can't be completed, and after activating both it can."""
    from .test_case_controls import controlled

    release = compile(doc(controlled()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "hold-test")
    business_key, main = _controlled_case(rest, release, "2030-01-01")
    eventually(
        lambda: rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
    )
    instances = rest.get("/process-instance", params={"businessKey": business_key}).json()
    assert main in [i["id"] for i in instances] and len(instances) == 2

    def suspend(suspended: bool) -> None:
        for i in instances:
            put = rest.put(f"/process-instance/{i['id']}/suspended", json={"suspended": suspended})
            assert put.status_code == 204, put.text

    suspend(True)
    (task,) = rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
    assert task["suspended"] is True
    refused = rest.post(f"/task/{task['id']}/complete", json={"variables": {}})
    assert refused.status_code >= 400
    suspend(False)
    done = rest.post(f"/task/{task['id']}/complete", json={"variables": {}})
    assert done.status_code == 204, done.text


def test_withdraw_ends_the_case_and_every_open_task(rest, deploy) -> None:
    """Issue 220: the flow's withdraw message, correlated to the main instance, cancels the
    running stage (its tasks go) and ends the case as `withdrawn`; a second one finds nothing."""
    from zm_compiler import withdraw_message

    from .test_case_controls import controlled

    release = compile(doc(controlled()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "withdraw-test")
    business_key, main_id = _controlled_case(rest, release, "2099-01-01")
    query = {"processInstanceBusinessKey": business_key}
    assert eventually(lambda: rest.get("/task", params=query).json())  # BD's step is open
    message = withdraw_message(release.process_keys["store_launch"])
    body = {
        "messageName": message,
        "processInstanceId": main_id,
        "processVariables": {"withdraw_reason": {"value": "Landlord pulled out", "type": "String"}},
    }
    sent = rest.post("/message", json=body)
    assert sent.status_code == 204, sent.text
    assert rest.get("/task", params={"processInstanceBusinessKey": business_key}).json() == []
    assert rest.get("/process-instance", params={"businessKey": business_key}).json() == []
    assert main_variable(rest, main_id, "case_status") == ["withdrawn"]
    assert main_variable(rest, main_id, "withdraw_reason") == ["Landlord pulled out"]
    assert rest.post("/message", json=body).status_code == 400  # already ended


def _event_case(rest: httpx.Client, release: Release) -> str:
    """A case of `test_events.waiting`'s flow, at Legal's wait for the vendor's signature."""
    business_key = f"E-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
        },
    )
    assert started.status_code == 200, started.text
    return business_key


def _signed(rest: httpx.Client, business_key: str) -> list[Any]:
    """The API's correlation (issue 244): by the case code, to whatever waits; [] when nothing
    does (never a 400)."""
    from zm_compiler import event_message

    sent = rest.post(
        "/message",
        json={
            "messageName": event_message("vendor_signed"),
            "businessKey": business_key,
            "all": True,
            "resultEnabled": True,
            "processVariables": {"vendor_signed_on": {"value": "2026-12-01", "type": "String"}},
        },
    )
    assert sent.status_code == 200, sent.text
    return sent.json()


def _legal(rest: httpx.Client, release: Release, business_key: str) -> str:
    key = f"{release.process_keys['store_launch']}__legal"
    found = rest.get(
        "/process-instance", params={"businessKey": business_key, "processDefinitionKey": key}
    ).json()
    return found[0]["id"]


def _open_keys(rest: httpx.Client, business_key: str) -> list[str]:
    found = rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
    return sorted(t["taskDefinitionKey"] for t in found)


def test_an_event_before_its_timeout_moves_the_case_on(rest, deploy) -> None:
    """Issue 244: nothing waits before Legal starts (the delivery is unmatched); once Legal waits
    on its event-based gateway, the message wins, the timer goes, and the review opens with the
    value on the stage."""
    from .test_events import waiting

    release = compile(doc(waiting(timeout="P14D", on_timeout="remind")), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "event-test")
    business_key = _event_case(rest, release)
    eventually(lambda: _open_keys(rest, business_key))
    assert _signed(rest, business_key) == []  # BD's step is still open: unmatched
    complete(rest, business_key, "bd_task")
    assert len(eventually(lambda: _signed(rest, business_key))) == 1
    assert eventually(lambda: _open_keys(rest, business_key)) == ["legal_review"]
    legal = _legal(rest, release, business_key)
    timers = rest.get("/job", params={"timers": "true", "processInstanceId": legal}).json()
    assert timers == []  # the timer went with the gateway's other branch
    values = rest.get(
        "/history/variable-instance",
        params={"variableName": "vendor_signed_on", "processInstanceId": legal},
    ).json()
    assert [v["value"] for v in values] == ["2026-12-01"]


def test_the_timeout_wins_when_no_event_comes(rest, deploy) -> None:
    """Issue 244: the timer fires first (executed early here), so the follow-up task opens; done,
    another timeout starts. The event stays armed throughout: one that comes while a follow-up is
    open moves the case on and cancels the follow-up."""
    from .test_events import waiting

    release = compile(doc(waiting(timeout="P14D", on_timeout="remind")), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "event-timeout-test")
    business_key = _event_case(rest, release)
    complete(rest, business_key, "bd_task")
    key = f"{release.process_keys['store_launch']}__legal"

    def timers() -> list[dict[str, Any]]:
        legal = rest.get(
            "/process-instance", params={"businessKey": business_key, "processDefinitionKey": key}
        ).json()
        if not legal:
            return []
        return rest.get(
            "/job", params={"processInstanceId": legal[0]["id"], "timers": "true"}
        ).json()

    (job,) = eventually(timers, lambda jobs: len(jobs) == 1)
    assert rest.post(f"/job/{job['id']}/execute").status_code == 204
    assert eventually(lambda: _open_keys(rest, business_key)) == ["signed__remind"]
    complete(rest, business_key, "signed__remind")
    (job,) = eventually(timers, lambda jobs: len(jobs) == 1)  # another timeout
    assert rest.post(f"/job/{job['id']}/execute").status_code == 204
    assert eventually(lambda: _open_keys(rest, business_key)) == ["signed__remind"]
    assert len(_signed(rest, business_key)) == 1  # the follow-up is open, the event still waits
    assert eventually(lambda: _open_keys(rest, business_key)) == ["legal_review"]
    assert timers() == []


def test_a_failed_check_rejects_the_case_and_every_other_departments_step(rest, deploy) -> None:
    """Issue 552, criterion 1: "Title check" set to reject the case is marked Failed in a lane
    while the other lane and another department's stage are open. Every step closes, the case
    reads `rejected:legal`, and nothing after it starts."""
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    bd, legal = data["flows"][0]["stages"]
    title = {
        "id": "title_check",
        "name": "Title check",
        "performer": legal1,
        "outcomes": [
            {"id": "clear", "label": "Clear"},
            {"id": "failed", "label": "Failed", "to": "@reject"},
        ],
    }
    survey = {"id": "land_survey", "name": "Land survey", "performer": legal1}
    legal["tasks"] = [{"key": "checks", "lanes": [[title], [survey]]}]
    design = {"id": "draw", "name": "Draw", "performer": legal1}
    after = {"id": "open_store", "name": "Open the store", "performer": legal1}
    more = {"department": "legal"}
    data["flows"][0]["stages"] = [
        bd,
        legal,
        {"key": "design", "name": "Design", "after": ["bd"], "tasks": [design]} | more,
        {"key": "open", "name": "Open", "after": ["legal", "design"], "tasks": [after]} | more,
    ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "reject-test")
    every = ["draw", "land_survey", "title_check"]
    for outcome, status in (("failed", ["rejected:legal"]), ("clear", ["open"])):
        business_key, main_id = _clean_case(rest, release, [])
        complete(rest, business_key, "bd_task")
        found = eventually(lambda k=business_key: _open_keys(rest, k), lambda k: len(k) == 3)
        assert found == every
        complete(rest, business_key, "title_check", title_check_outcome=outcome)
        assert main_variable(rest, main_id, "case_status") == status
        assert _open_keys(rest, business_key) == ([] if outcome == "failed" else every[:2])
        running = rest.get("/process-instance", params={"businessKey": business_key}).json()
        assert bool(running) == (outcome == "clear")


@pytest.mark.parametrize("button", [False, True], ids=["plain", "after a button"])
@pytest.mark.parametrize(
    ("to", "status", "left"),
    [
        ("@reject", "rejected:legal", []),  # the acceptance criterion
        ("@close", "closed:legal", []),
        ("@end", "open", ["draw", "open_store"]),  # past `sign`, and the next stage opens
    ],
)
def test_a_route_ends_what_a_button_would(rest, deploy, to, status, left, button) -> None:
    """Issue 495: score 20 is under the route's 30; 30 isn't, and that case goes on."""
    low = {"when": {"field": "score", "op": "lt", "value": 30}, "to": to, "label": "Low"}
    outcomes = [{"id": "ok", "label": "Ok"}, {"id": "no", "label": "No", "to": "@close"}]
    data = scored([low | ({"outcome": "ok"} if button else {})], outcomes if button else None)
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "route-ending-test")
    for score, ends, opened in ((20, status, left), (30, "open", ["draw", "sign"])):
        business_key, main_id = _clean_case(rest, release, [])
        complete(rest, business_key, "bd_task")
        both = eventually(lambda k=business_key: _open_keys(rest, k), lambda k: len(k) == 2)
        assert both == ["draw", "legal_review"]
        pressed = {"legal_review_outcome": "ok"} if button else {}
        complete(rest, business_key, "legal_review", score=score, **pressed)
        found = eventually(lambda k=business_key: _open_keys(rest, k), lambda k: k == opened)  # noqa: B023
        assert found == opened
        assert main_variable(rest, main_id, "case_status") == [ends]
        running = rest.get("/process-instance", params={"businessKey": business_key}).json()
        assert bool(running) == (ends == "open")


@pytest.mark.parametrize("version", [7, 8])
def test_an_approvals_reject_ends_the_case_as_its_draft_says(rest, deploy, version) -> None:
    """Issue 552: left out, `on_reject` rejects the case from v8; an older draft still closes it."""
    data = two_tracks()
    data["schema_version"] = version
    del data["flows"][0]["stages"][1]["tasks"][0]["approval"]["on_reject"]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "approval-reject-test")
    business_key, main_id = _clean_case(rest, release, [])
    complete(rest, business_key, "bd_task")
    complete(rest, business_key, "kyc_check")
    step = "kyc_check__appr_legal_L2"
    complete(rest, business_key, step, **{f"{step}_outcome": "reject"})
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s != ["open"]
    )
    assert status == ["closed:kyc" if version == 7 else "rejected:kyc"]
    assert _open_keys(rest, business_key) == []


def _clean_case(rest: httpx.Client, release: Release, done: list[str]) -> tuple[str, str]:
    """Issue 247: a case of `cleaned()` with the steps in `done` approved, in order."""
    business_key = f"C-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
        },
    )
    assert started.status_code == 200, started.text
    for step in done:
        complete(rest, business_key, step, **{f"{step}_outcome": "approve"})
    return business_key, started.json()["id"]


ENDINGS = [("@close", "closing", "closed"), ("@reject", "rejecting", "rejected")]


@pytest.mark.parametrize(("to", "ending", "ended"), ENDINGS)
@pytest.mark.parametrize(
    ("done", "rejects", "cleanup"),
    [
        ([], "bd_task", []),
        (["bd_task"], "legal_review", ["refund_deposit"]),
        (["bd_task", "legal_review"], "design_review", ["cancel_agreement", "refund_deposit"]),
    ],
)
def test_a_close_opens_the_cleanup_of_each_finished_stage_only(
    rest, deploy, done, rejects, cleanup, to, ending, ended
) -> None:
    """Issue 247: a reject in a stage opens the cleanup of the stages finished before it (both
    at once), and none for the stage that closed; the case is closing until they are done.
    Issue 552: a rejection the same, and it ends rejected."""
    release = compile(doc(cleaned(to)), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "cleanup-test")
    business_key, main_id = _clean_case(rest, release, done)
    stage = {"bd_task": "bd", "legal_review": "legal", "design_review": "design"}[rejects]
    complete(rest, business_key, rejects, **{f"{rejects}_outcome": "reject"})
    if not cleanup:  # no finished stage: the close behaves as before
        status = eventually(lambda: main_variable(rest, main_id, "case_status"))
        assert status == [f"{ended}:{stage}"]
        assert _open_keys(rest, business_key) == []
        return
    assert eventually(lambda: _open_keys(rest, business_key), lambda k: k == cleanup) == cleanup
    assert main_variable(rest, main_id, "case_status") == [f"{ending}:{stage}"]
    for step in cleanup:
        complete(rest, business_key, step)
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s != [f"{ending}:{stage}"]
    )
    assert status == [f"{ended}:{stage}"]
    assert rest.get("/process-instance", params={"businessKey": business_key}).json() == []


def test_a_withdraw_after_bd_opens_the_refund_then_ends_withdrawn(rest, deploy) -> None:
    """Issue 247: withdraw runs the finished stages' cleanup too; Legal, still running, gets
    none."""
    from zm_compiler import withdraw_message

    release = compile(doc(cleaned()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "cleanup-withdraw-test")
    business_key, main_id = _clean_case(rest, release, ["bd_task"])
    eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["legal_review"])
    body = {
        "messageName": withdraw_message(release.process_keys["store_launch"]),
        "processInstanceId": main_id,
    }
    sent = rest.post("/message", json=body)
    assert sent.status_code == 204, sent.text
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["refund_deposit"])
    assert found == ["refund_deposit"]
    assert main_variable(rest, main_id, "case_status") == ["closing"]
    complete(rest, business_key, "refund_deposit")
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["withdrawn"]
    )
    assert status == ["withdrawn"]


def test_a_moved_case_keeps_its_cleanup_and_gets_none_new_for_done_stages(rest, deploy) -> None:
    """Issue 247 with a move (#66): v1 cleans up BD only; a case past BD and Legal moves to v2,
    which adds Legal's cleanup. BD's maps, so its cleanup moves; Legal finished before the move,
    so the new cleanup doesn't apply: a reject in Design opens the refund only."""
    slug = f"t{uuid.uuid4().hex[:6]}"
    old = cleaned()
    old["flows"][0]["stages"][1]["cleanup"] = []
    v1 = compile(doc(old), slug)
    first = deploy(v1, "cleanup-move-v1")
    business_key, main_id = _clean_case(rest, v1, ["bd_task", "legal_review"])
    eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["design_review"])
    v2 = compile(doc(cleaned()), slug)
    second = deploy(v2, "cleanup-move-v2")
    key = v1.process_keys["store_launch"]

    def definition(deployment: dict[str, Any]) -> str:
        params = {"deploymentId": deployment["id"], "key": key}
        (found,) = rest.get("/process-definition", params=params).json()
        return found["id"]

    plan = rest.post(
        "/migration/generate",
        json={
            "sourceProcessDefinitionId": definition(first),
            "targetProcessDefinitionId": definition(second),
            "updateEventTriggers": True,
        },
    )
    assert plan.status_code == 200, plan.text
    moved = rest.post(
        "/migration/execute",
        json={"migrationPlan": plan.json(), "processInstanceIds": [main_id]},
    )
    assert moved.status_code == 204, moved.text
    complete(rest, business_key, "design_review", design_review_outcome="reject")
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["refund_deposit"])
    assert found == ["refund_deposit"]


def _bd_done_case(rest: httpx.Client, release: Release) -> tuple[str, str]:
    """Issue 248: a case of the two-stage flow with BD done: Legal's review is open."""
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {"initiator_groups": {"value": ",bd__L1,", "type": "String"}},
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "bd_task")
    review = eventually(
        lambda: rest.get(
            "/task",
            params={
                "processInstanceBusinessKey": business_key,
                "taskDefinitionKey": "legal_review",
            },
        ).json()
    )
    assert len(review) == 1
    return business_key, review[0]["processInstanceId"]


def test_an_escalation_opens_a_task_for_the_target_and_the_step_stays_open(rest, deploy) -> None:
    """Issue 248, acceptance 1 on the engine: `zm_escalate` to Legal's stage instance opens an
    "Escalation" task for Legal L2 (named, with the reason), and the review stays open with its
    assignee; answering the escalation leaves the review as it was."""
    from zm_compiler import ESCALATE_MESSAGE, ESCALATION_TASK

    from .test_escalate_broadcast import opted

    release = compile(doc(opted(escalate_to=["next_level"])), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "escalate-test")
    business_key, legal = _bd_done_case(rest, release)
    (review,) = rest.get(
        "/task",
        params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "legal_review"},
    ).json()
    assert rest.post(f"/task/{review['id']}/claim", json={"userId": "asha"}).status_code == 204
    values = {
        "zm_esc_groups": "legal__L2",
        "zm_esc_name": f"Escalation: Legal review on {business_key}",
        "zm_esc_reason": "Landlord silent",
        "zm_esc_id": "esc-1",
    }
    body = {
        "messageName": ESCALATE_MESSAGE,
        "processInstanceId": legal,
        "processVariables": {k: {"value": v, "type": "String"} for k, v in values.items()},
    }
    assert rest.post("/message", json=body).status_code == 204
    query = {"processInstanceId": legal, "taskDefinitionKey": ESCALATION_TASK}
    (esc,) = rest.get("/task", params=query).json()
    assert esc["name"] == f"Escalation: Legal review on {business_key}"
    assert esc["description"] == "Landlord silent"
    links = rest.get(f"/task/{esc['id']}/identity-links", params={"type": "candidate"}).json()
    assert [link["groupId"] for link in links] == ["legal__L2"]
    found = rest.post(
        "/task",
        json={
            **query,
            "taskVariables": [{"name": "zm_escalation", "operator": "eq", "value": "esc-1"}],
        },
    ).json()
    assert [t["id"] for t in found] == [esc["id"]]
    (still,) = rest.get(
        "/task",
        params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "legal_review"},
    ).json()
    assert still["id"] == review["id"] and still["assignee"] == "asha"
    assert rest.post(f"/task/{esc['id']}/complete", json={"variables": {}}).status_code == 204
    assert rest.get(f"/task/{review['id']}").json()["assignee"] == "asha"


def test_a_filtered_broadcast_reaches_only_the_case_it_is_sent_to(rest, deploy) -> None:
    """Issue 248, acceptance 2 on the engine: the broadcast's message by one case's code opens the
    step in that case's Legal only; a case still in BD can't take it; with no business key every
    case waiting in Legal takes it."""
    from zm_compiler import broadcast_message

    from .test_escalate_broadcast import RECHECK, opted

    release = compile(doc(opted(broadcasts=[RECHECK])), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "broadcast-test")
    a, _ = _bd_done_case(rest, release)
    b, _ = _bd_done_case(rest, release)
    message = broadcast_message("store_launch", "fssai", "legal")
    sent = rest.post(
        "/message",
        json={"messageName": message, "businessKey": a, "all": True, "resultEnabled": True},
    )
    assert sent.status_code == 200 and len(sent.json()) == 1, sent.text

    def rechecks(key: str) -> list[Any]:
        query = {"processInstanceBusinessKey": key, "taskDefinitionKey": "fssai_recheck"}
        return rest.get("/task", params=query).json()

    assert len(rechecks(a)) == 1 and rechecks(b) == []
    everywhere = rest.post(
        "/message", json={"messageName": message, "all": True, "resultEnabled": True}
    )
    assert everywhere.status_code == 200
    assert len(rechecks(a)) == 2 and len(rechecks(b)) == 1


def test_a_bulk_hold_blocks_completes_until_resumed(rest, deploy) -> None:
    """Issue 248, acceptance 3 on the engine: bulk hold suspends each case's main and stage
    instance (`PUT /process-instance/{id}/suspended`, issue 220's single hold per case); then no
    task of those cases completes, and after the resume they do."""
    release = compile(doc(TWO_STAGE), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "bulk-hold-test")
    keys = [_bd_done_case(rest, release)[0] for _ in range(5)]
    ids = [
        i["id"]
        for k in keys
        for i in rest.get("/process-instance", params={"businessKey": k}).json()
    ]
    assert len(ids) == 10  # each case's main and Legal instance

    def batch(suspended: bool) -> None:
        for instance_id in ids:
            sent = rest.put(
                f"/process-instance/{instance_id}/suspended", json={"suspended": suspended}
            )
            assert sent.status_code == 204, sent.text
        found = rest.get("/process-instance", params={"processInstanceIds": ",".join(ids)}).json()
        assert len(found) == 10 and all(i["suspended"] is suspended for i in found)

    batch(True)
    tasks = [
        t for k in keys for t in rest.get("/task", params={"processInstanceBusinessKey": k}).json()
    ]
    assert len(tasks) == 5 and all(t["suspended"] for t in tasks)
    for t in tasks:
        refused = rest.post(
            f"/task/{t['id']}/complete",
            json={"variables": {"legal_review_outcome": {"value": "approve", "type": "String"}}},
        )
        assert refused.status_code >= 400
    batch(False)
    for t in tasks:
        done = rest.post(
            f"/task/{t['id']}/complete",
            json={"variables": {"legal_review_outcome": {"value": "approve", "type": "String"}}},
        )
        assert done.status_code == 204, done.text


# --- issue 256: reporting managers and region groups ---------------------------------------------


def _manager_chain(**extra: Any) -> dict[str, Any]:
    """BD's task approved by the initiator's manager, then their manager's manager, then (by
    region, when regions are set) Legal L2 of the site's region."""
    wf = copy.deepcopy(TWO_STAGE)
    wf["schema_version"] = 9
    wf["fields"]["site_region"] = {
        "type": "select",
        "label": "Site region",
        "options": [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}],
        "required": True,
    }
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "site_region"}])
    chain: list[dict[str, Any]] = [
        {"approver": {"manager_of": "initiator", "up": 1}},
        {"approver": {"manager_of": "initiator", "up": 2}},
    ]
    if extra.get("regions"):
        wf["org"]["regions"] = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
        chain.append(
            {"approver": {"department": "legal", "level": 2, "region_from": "site_region"}}
        )
    if extra.get("fallback"):
        chain[0]["approver"]["fallback"] = {"department": "bd", "level": 2}
    wf["flows"][0]["stages"][0]["tasks"][0]["approval"] = {"chain": chain}
    return wf


def _links(rest: httpx.Client, task_id: str) -> set[tuple[str | None, str | None]]:
    links = rest.get(f"/task/{task_id}/identity-links").json()
    return {(x.get("userId"), x.get("groupId")) for x in links if x["type"] == "candidate"}


def _step(rest: httpx.Client, business_key: str, key: str) -> dict[str, Any]:
    found = eventually(
        lambda: rest.get(
            "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": key}
        ).json()
    )
    assert len(found) == 1, (key, found)
    return found[0]


def _start_capex(rest: httpx.Client, release: Release, **variables: str) -> str:
    business_key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                **{k: {"value": v, "type": "String"} for k, v in variables.items()},
            },
        },
    )
    assert started.status_code == 200, started.text
    return business_key


def test_ravi_approves_first_then_meera_then_the_west_legal_l2_group(rest, deploy) -> None:
    """Asha's manager Ravi, then his manager Meera (the API set both at start), then Legal L2 of
    the site's region: `candidateGroups="legal__L2__r_${site_region}"`, evaluated by the engine."""
    release = compile(doc(_manager_chain(regions=True)), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "manager-chain-test")
    key = _start_capex(
        rest,
        release,
        initiator_manager_1="ravi",
        initiator_manager_2="meera",
        site_region="west",
    )
    complete(rest, key, "bd_task")
    first = _step(rest, key, "bd_task__appr_mgr_initiator_1")
    assert _links(rest, first["id"]) == {("ravi", None)}
    complete(
        rest, key, "bd_task__appr_mgr_initiator_1", bd_task__appr_mgr_initiator_1_outcome="approve"
    )
    second = _step(rest, key, "bd_task__appr_mgr_initiator_2")
    assert _links(rest, second["id"]) == {("meera", None)}
    complete(
        rest, key, "bd_task__appr_mgr_initiator_2", bd_task__appr_mgr_initiator_2_outcome="approve"
    )
    legal = _step(rest, key, "bd_task__appr_legal_L2_r_site_region")
    assert _links(rest, legal["id"]) == {(None, "legal__L2__r_west")}


def test_a_fallback_sends_the_step_to_its_level_when_there_is_no_manager(rest, deploy) -> None:
    release = compile(doc(_manager_chain(fallback=True)), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "manager-fallback-test")
    key = _start_capex(rest, release, initiator_manager_1="", initiator_manager_2="meera")
    complete(rest, key, "bd_task")
    first = _step(rest, key, "bd_task__appr_mgr_initiator_1")
    assert _links(rest, first["id"]) == {(None, "bd__L2")}
    again = _start_capex(rest, release, initiator_manager_1="ravi", initiator_manager_2="meera")
    complete(rest, again, "bd_task")
    assert _links(rest, _step(rest, again, "bd_task__appr_mgr_initiator_1")["id"]) == {
        ("ravi", None)
    }


@pytest.mark.parametrize("several", [False, True])
def test_a_steps_fallback_gets_it_when_its_field_is_empty(rest, deploy, several: bool) -> None:
    """Issue 488: `{from_field}` and `{people_from_field}`, for an empty value, an unset one and
    a person named."""
    wf = copy.deepcopy(TWO_STAGE)
    wf["schema_version"] = 7
    wf["fields"]["owner"] = {"type": "user", "label": "Owner", "multiple": several}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "owner"}])
    wf["flows"][0]["stages"][0]["tasks"][0]["performer"] = {
        "people_from_field" if several else "from_field": "owner",
        "fallback": {"department": "bd", "level": 2},
    }
    release = compile(doc(wf), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-fallback-test")
    for value in ({"value": None}, {"value": "", "type": "String"}):
        key = f"T-{uuid.uuid4().hex[:6]}"
        started = rest.post(
            f"/process-definition/key/{release.process_keys['store_launch']}/start",
            json={"businessKey": key, "variables": {"owner": value}},
        )
        assert started.status_code == 200, started.text
        task = _step(rest, key, "bd_task")
        assert task["assignee"] is None and _links(rest, task["id"]) == {(None, "bd__L2")}
    task = _step(rest, _start_capex(rest, release, owner="ravi"), "bd_task")
    named = (task["assignee"], _links(rest, task["id"]))
    assert named == ((None, {("ravi", None)}) if several else ("ravi", set()))


# --- #394: a stage started early by a start rule ------------------------------------------------


def _early_release(rest: httpx.Client, deploy: Any) -> Release:
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["flows"][0]["stages"][0]["tasks"][0]["outcomes"] = [
        {"id": "approve", "label": "Approve"},
        {"id": "hold", "label": "Hold"},
    ]
    data["flows"][0]["start_rules"] = [
        {
            "key": "legal_now",
            "label": "Start Legal now",
            "opens": {"stage": "legal"},
            "who": [{"initiator": True}],
        }
    ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "start-early-test")
    return release


def _start_early(rest: httpx.Client, release: Release, business_key: str) -> httpx.Response:
    from zm_compiler import start_message

    name = start_message(release.process_keys["store_launch"], "legal")
    return rest.post("/message", json={"messageName": name, "businessKey": business_key})


def test_a_stage_started_early_gives_its_step_to_the_fallback(rest, deploy) -> None:
    """Issue 488: the person comes from the stage before, which is still open."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 7
    data["fields"]["owner"] = {"type": "user", "label": "Owner", "required": True}
    data["forms"]["pick"] = {
        "sections": [{"key": "p", "title": "Pick", "rows": [[{"field": "owner"}]]}]
    }
    bd, legal = data["flows"][0]["stages"]
    bd["tasks"][0]["form"] = "pick"
    legal["tasks"][0]["performer"] = {"from_field": "owner"}
    rule = {"key": "now", "label": "Now", "opens": {"stage": "legal"}, "who": [{"initiator": True}]}
    data["flows"][0]["start_rules"] = [rule]
    [refused] = validate(data)
    assert "start rule 'now' can open stage 'legal' early" in refused.message
    legal["tasks"][0]["performer"]["fallback"] = {"department": "legal", "level": 2}
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "early-fallback-test")
    key = f"T-{uuid.uuid4().hex[:6]}"
    started = rest.post(  # the API starts a case with every routing variable null
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={"businessKey": key, "variables": {"owner": {"value": None}}},
    )
    assert started.status_code == 200, started.text
    eventually(lambda: _open_keys(rest, key))
    assert _start_early(rest, release, key).status_code == 204
    task = _step(rest, key, "legal_review")
    assert task["assignee"] is None and _links(rest, task["id"]) == {(None, "legal__L2")}


def test_a_stage_started_early_runs_beside_the_one_before_it_once(rest, deploy) -> None:
    """#394: Legal (after BD) starts by its message while BD is open; when BD ends Legal isn't
    started again; a second start finds nothing waiting; the case ends once both are done."""
    release = _early_release(rest, deploy)
    business_key, main_id = _clean_case(rest, release, [])
    assert eventually(lambda: _open_keys(rest, business_key)) == ["bd_task"]
    sent = _start_early(rest, release, business_key)
    assert sent.status_code == 204, sent.text
    both = eventually(lambda: _open_keys(rest, business_key), lambda k: len(k) == 2)
    assert both == ["bd_task", "legal_review"]
    assert _start_early(rest, release, business_key).status_code == 400  # nothing waits for it
    complete(rest, business_key, "bd_task", bd_task_outcome="approve")
    time.sleep(2)
    assert _open_keys(rest, business_key) == ["legal_review"]  # not a second Legal
    complete(rest, business_key, "legal_review", legal_review_outcome="approve")
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["completed"]
    )
    assert status == ["completed"]


def test_a_stage_nobody_starts_early_starts_when_the_ones_before_end(rest, deploy) -> None:
    """#394: no start: Legal waits for BD as it always did; once it runs, an early start is
    refused (nothing waits for it)."""
    release = _early_release(rest, deploy)
    business_key, main_id = _clean_case(rest, release, [])
    complete(rest, business_key, "bd_task", bd_task_outcome="approve")
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["legal_review"])
    assert found == ["legal_review"]
    assert _start_early(rest, release, business_key).status_code == 400
    complete(rest, business_key, "legal_review", legal_review_outcome="approve")
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["completed"]
    )
    assert status == ["completed"]


def test_a_stage_started_early_doesnt_copy_back_what_the_one_before_it_filled(rest, deploy) -> None:
    """#394 review: Legal starts early holding BD's answers as the case seeded them (null); BD
    ends with its outcome; Legal ends later. Legal's process drops BD's names as it ends, so the
    case keeps BD's outcome and BD stays done (without the drop: null and "in progress")."""
    release = _early_release(rest, deploy)
    business_key = f"C-{uuid.uuid4().hex[:6]}"
    seeded = {"bd_task_outcome": {"value": None, "type": "Null"}}
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={"businessKey": business_key, "variables": seeded},
    )
    assert started.status_code == 200, started.text
    main_id = started.json()["id"]
    assert eventually(lambda: _open_keys(rest, business_key)) == ["bd_task"]
    assert _start_early(rest, release, business_key).status_code == 204
    eventually(lambda: _open_keys(rest, business_key), lambda k: len(k) == 2)
    complete(rest, business_key, "bd_task", bd_task_outcome="approve")
    eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["legal_review"])
    complete(rest, business_key, "legal_review", legal_review_outcome="approve")
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["completed"]
    )
    assert status == ["completed"]
    assert main_variable(rest, main_id, "bd_task_outcome") == ["approve"]
    assert main_variable(rest, main_id, "m_bd") == ["done"]


def test_skipping_the_stage_an_early_one_waits_for_starts_it(rest, deploy) -> None:
    """#394 review: repair's skip (`startAfterActivity` past `call_bd` with the stage's result
    and mark set, then cancel BD) wakes Legal's gate: nobody started it early, and BD's edge no
    longer leads to it."""
    release = _early_release(rest, deploy)
    business_key, main_id = _clean_case(rest, release, [])
    assert eventually(lambda: _open_keys(rest, business_key)) == ["bd_task"]
    tree = rest.get(f"/process-instance/{main_id}/activity-instances").json()
    [bd] = [a["id"] for a in tree["childActivityInstances"] if a["activityId"] == "call_bd"]
    skipped = {"value": "skipped", "type": "String"}
    sent = rest.post(
        f"/process-instance/{main_id}/modification",
        json={
            "instructions": [
                {
                    "type": "startAfterActivity",
                    "activityId": "call_bd",
                    "variables": {"bd_result": skipped, "m_bd": skipped},
                },
                {"type": "cancel", "activityInstanceId": bd},
            ]
        },
    )
    assert sent.status_code == 204, sent.text
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["legal_review"])
    assert found == ["legal_review"]


# --- #392: a watch that ends the stage or closes the case -------------------------------------


def _exit_case(rest: httpx.Client, release: Release, **start: Any) -> tuple[str, str]:
    business_key = f"X-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables({"initiator_groups": ",bd__L1,", **start}),
        },
    )
    assert started.status_code == 200, started.text
    return business_key, started.json()["id"]


def _submit(rest: httpx.Client, business_key: str, key: str, **values: Any) -> None:
    (task,) = eventually(
        lambda: rest.get(
            "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": key}
        ).json()
    )
    done = rest.post(f"/task/{task['id']}/complete", json={"variables": _engine_variables(values)})
    assert done.status_code == 204, done.text  # the submit stands: the interrupt comes after it


def test_a_closing_watch_closes_the_case_from_mid_stage(rest, deploy) -> None:
    """#392: below ₹50 L the case goes on; above it the watch closes the case `closed:bd`, the
    other step of BD gone; a value already above it as BD starts closes it at once."""
    release = compile(doc(watched(then={"close_case": True})), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "exit-watch-close-test")
    low, _ = _exit_case(rest, release, bud_total=None)
    _submit(rest, low, "bd_task", bud_total=3_000_000)
    assert eventually(lambda: _open_keys(rest, low), lambda k: k == ["bd_revise"]) == ["bd_revise"]

    high, main_id = _exit_case(rest, release, bud_total=None)
    _submit(rest, high, "bd_task", bud_total=6_000_000)
    status = eventually(  # issue 753: in a job of its own
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s != ["open"]
    )
    assert status == ["closed:bd"]
    assert _open_keys(rest, high) == []
    running = {"businessKey": high}
    assert eventually(lambda: rest.get("/process-instance", params=running).json() == [])

    at_start, main_id = _exit_case(rest, release, bud_total=6_000_000)
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s != ["open"]
    )
    assert status == ["closed:bd"]
    assert _open_keys(rest, at_start) == []


def test_an_ending_watch_ends_the_stage_rejected_and_a_later_stage_decides(rest, deploy) -> None:
    """#392: the watch ends BD with the result `rejected` while `bd_revise` is open; Legal, run
    only if BD was rejected, then runs. Below the threshold BD completes and Legal is skipped."""
    data = watched(then={"end_stage": True})
    data["flows"][0]["stages"][1]["run_if"] = {"stage": "bd", "is": "rejected"}
    data["flows"][0]["stages"][1]["after"] = [{"stage": "bd", "needs": "ended"}]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "exit-watch-end-test")
    high, high_id = _exit_case(rest, release, bud_total=None)
    _submit(rest, high, "bd_task", bud_total=6_000_000)
    found = eventually(lambda: _open_keys(rest, high), lambda k: k == ["legal_review"])
    assert found == ["legal_review"]  # bd_revise is gone, and Legal runs
    assert main_variable(rest, high_id, "bd_result") == ["rejected"]  # the case page reads it

    low, main_id = _exit_case(rest, release, bud_total=None)
    _submit(rest, low, "bd_task", bud_total=3_000_000)
    _submit(rest, low, "bd_revise", bud_total=3_500_000)
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["completed"]
    )
    assert status == ["completed"]


def test_a_closing_watch_runs_the_cleanup_of_the_stages_done_before(rest, deploy) -> None:
    """#392: closing from Legal by data runs BD's cleanup, as a reject in Legal does (#247)."""
    data = cleaned()
    data["fields"]["landlord_withdrew"] = {"type": "yes_no", "label": "Landlord withdrew"}
    data["forms"]["landlord"] = {
        "sections": [{"key": "l", "title": "Landlord", "rows": [[{"field": "landlord_withdrew"}]]}]
    }
    legal = data["flows"][0]["stages"][1]
    legal["tasks"][0]["form"] = "landlord"
    legal["watch"] = [
        {
            "key": "landlord_gone",
            "when": {"field": "landlord_withdrew", "op": "is_true"},
            "then": {"close_case": True},
        }
    ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "exit-watch-cleanup-test")
    business_key, main_id = _clean_case(rest, release, ["bd_task"])
    _submit(rest, business_key, "legal_review", landlord_withdrew=True)
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["refund_deposit"])
    assert found == ["refund_deposit"]
    assert main_variable(rest, main_id, "case_status") == ["closing:legal"]
    complete(rest, business_key, "refund_deposit")
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["closed:legal"]
    )
    assert status == ["closed:legal"]
    assert _open_keys(rest, business_key) == []
    assert rest.get("/process-instance", params={"businessKey": business_key}).json() == []


# --- #409: a stage waits for one step of another (a milestone) ----------------------------------


def _ms_case(
    rest: httpx.Client, deploy: Any, outcome: str | None = None, skip: bool = False
) -> tuple[str, str]:
    """A case of `milestones()` with BD and Design done: Legal's Sign LOI is open (or, skipped,
    Register), and Fit-out waits at its gate."""
    release = compile(doc(milestones(outcome)), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "milestone-test")
    business_key = f"M-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables({"initiator_groups": ",bd__L1,", "skip_loi": skip}),
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "bd_task")
    complete(rest, business_key, "design_task")
    first = "register" if skip else "sign_loi"
    assert eventually(lambda: _open_keys(rest, business_key), lambda k: k == [first]) == [first]
    return business_key, started.json()["id"]


def _flag(rest: httpx.Client, main_id: str, name: str = "zm_ms_sign_loi") -> list[Any]:
    return main_variable(rest, main_id, name)


APPROVE = "sign_loi__appr_legal_L2"


def test_a_milestone_starts_the_stage_while_its_own_stage_is_open(rest, deploy) -> None:
    """#409: Fit-out (after Design and the LOI's signing) waits while the LOI awaits its approval;
    once approved, it opens beside Legal's next step; the case ends once all are done."""
    business_key, main_id = _ms_case(rest, deploy)
    complete(rest, business_key, "sign_loi")
    assert eventually(lambda: _open_keys(rest, business_key)) == [APPROVE]  # not yet: approval
    complete(rest, business_key, APPROVE, **{f"{APPROVE}_outcome": "approve"})
    both = eventually(lambda: _open_keys(rest, business_key), lambda k: len(k) == 2)
    assert both == ["build", "register"]
    assert _flag(rest, main_id) == ["true"]
    complete(rest, business_key, "register")
    complete(rest, business_key, "build")
    status = eventually(
        lambda: main_variable(rest, main_id, "case_status"), lambda s: s == ["completed"]
    )
    assert status == ["completed"]
    assert main_variable(rest, main_id, "m_legal") == ["done"]  # Fit-out's stale copy dropped


def test_a_milestone_reached_before_the_gate_passes_it_at_once(rest, deploy) -> None:
    """#409: the gate is state-based: the LOI signed while Design is still open, Fit-out opens
    the moment Design ends."""
    release = compile(doc(milestones()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "milestone-test")
    business_key = f"M-{uuid.uuid4().hex[:6]}"
    started = rest.post(
        f"/process-definition/key/{release.process_keys['store_launch']}/start",
        json={
            "businessKey": business_key,
            "variables": _engine_variables({"initiator_groups": ",bd__L1,", "skip_loi": False}),
        },
    )
    assert started.status_code == 200, started.text
    complete(rest, business_key, "bd_task")
    complete(rest, business_key, "sign_loi")
    complete(rest, business_key, APPROVE, **{f"{APPROVE}_outcome": "approve"})
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: "register" in k)
    assert found == ["design_task", "register"]
    complete(rest, business_key, "design_task")
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: "build" in k)
    assert found == ["build", "register"]


def test_a_cancelled_step_sets_no_mark_and_its_stage_end_opens_the_gate(rest, deploy) -> None:
    """#409: an `end` listener would fire on a cancel too; the marker sits on the way on, so a
    Sign LOI cancelled (here by a modification, as repair does) marks nothing. Fit-out then
    starts when Legal ends (the fallback)."""
    business_key, main_id = _ms_case(rest, deploy)
    [child] = rest.get("/process-instance", params={"superProcessInstance": main_id}).json()
    tree = rest.get(f"/process-instance/{child['id']}/activity-instances").json()
    [sign] = [a["id"] for a in tree["childActivityInstances"] if a["activityId"] == "sign_loi"]
    sent = rest.post(
        f"/process-instance/{child['id']}/modification",
        json={
            "instructions": [
                {"type": "startBeforeActivity", "activityId": "register"},
                {"type": "cancel", "activityInstanceId": sign},
            ]
        },
    )
    assert sent.status_code == 204, sent.text
    assert eventually(lambda: _open_keys(rest, business_key)) == ["register"]
    assert _flag(rest, main_id) == []
    complete(rest, business_key, "register")
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["build"])
    assert found == ["build"]


def test_a_skipped_step_waits_for_its_stage_to_end(rest, deploy) -> None:
    """#409: a skip goes round the marker; Fit-out starts when Legal ends."""
    business_key, main_id = _ms_case(rest, deploy, skip=True)
    time.sleep(1)
    assert _open_keys(rest, business_key) == ["register"]
    complete(rest, business_key, "register")
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["build"])
    assert found == ["build"]
    assert _flag(rest, main_id) == []


def test_a_rejected_step_ends_its_stage_and_that_opens_the_gate(rest, deploy) -> None:
    """#409: `on_reject: end_stage`: no mark; Legal ends `rejected`, so Fit-out starts, as it
    would after a plain `after: [legal]`."""
    business_key, main_id = _ms_case(rest, deploy)
    complete(rest, business_key, "sign_loi")
    complete(rest, business_key, APPROVE, **{f"{APPROVE}_outcome": "reject"})
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == ["build"])
    assert found == ["build"]
    assert _flag(rest, main_id) == []
    assert main_variable(rest, main_id, "legal_result") == ["rejected"]


def test_an_outcome_milestone_waits_for_that_outcome(rest, deploy) -> None:
    """#409: `outcome: signed`: Hold marks nothing (Fit-out waits for Legal's end); Signed
    opens Fit-out beside Register."""
    business_key, main_id = _ms_case(rest, deploy, outcome="signed")
    complete(rest, business_key, "sign_loi", sign_loi_outcome="hold")
    assert eventually(lambda: _open_keys(rest, business_key)) == ["register"]
    time.sleep(1)
    assert _open_keys(rest, business_key) == ["register"]
    assert _flag(rest, main_id, "zm_ms_sign_loi__signed") == []
    business_key, main_id = _ms_case(rest, deploy, outcome="signed")
    complete(rest, business_key, "sign_loi", sign_loi_outcome="signed")
    both = eventually(lambda: _open_keys(rest, business_key), lambda k: len(k) == 2)
    assert both == ["build", "register"]
    assert _flag(rest, main_id, "zm_ms_sign_loi__signed") == ["true"]


# --- #546: a stage starts when its triggers succeed -----------------------------------------------

TITLE = {"reason": "The checks of A failed"}


def _tr_case(rest: httpx.Client, deploy: Any, data: dict[str, Any], **values: Any) -> Any:
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "trigger-test")
    return _start_multi(rest, release, skip_a1=values.pop("skip_a1", False), **values)


def _approve(rest: httpx.Client, business_key: str, step: str, how: str = "approve") -> None:
    appr = f"{step}__appr_legal_L2"
    complete(rest, business_key, step)
    complete(rest, business_key, appr, **{f"{appr}_outcome": how})


def _send_approval(rest: httpx.Client, task: dict[str, Any]) -> int:
    """An approval, sent again when it lost the lock, as the API does."""
    name = f"{task['taskDefinitionKey']}_outcome"
    for attempt in range(4):
        time.sleep(0.05 * attempt)
        done = rest.post(
            f"/task/{task['id']}/complete",
            json={"variables": _engine_variables({name: "approve"})},
        )
        if done.status_code == 204 or done.json()["code"] != 1:  # 1: lost the lock
            break
    return done.status_code


def _keys(rest: httpx.Client, business_key: str, want: list[str]) -> None:
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == want)
    assert found == want


def _status(rest: httpx.Client, main_id: str, want: str) -> None:
    found = eventually(lambda: main_variable(rest, main_id, "case_status"), lambda s: s == [want])
    assert found == [want]


def test_a_stage_waits_for_every_trigger_to_succeed_then_opens_once(rest, deploy) -> None:
    """A1 approved and A2 waiting for its approval open nothing; both approved open one B1, while
    A3, A4 and C's gate are as they were."""
    business_key, main_id = _tr_case(rest, deploy, triggers("skip"))
    _keys(rest, business_key, ["a1", "a2", "a3", "a4"])
    _approve(rest, business_key, "a1")
    complete(rest, business_key, "a2")
    time.sleep(1)
    _keys(rest, business_key, ["a2__appr_legal_L2", "a3", "a4"])
    appr = "a2__appr_legal_L2"
    complete(rest, business_key, appr, **{f"{appr}_outcome": "approve"})
    _keys(rest, business_key, ["a3", "a4", "b1"])
    for step in ("a3", "a4"):  # A's end opens no second B1, and not C
        complete(rest, business_key, step)
    time.sleep(1)
    _keys(rest, business_key, ["b1"])
    complete(rest, business_key, "b1")
    _keys(rest, business_key, ["c1"])
    complete(rest, business_key, "c1")
    _status(rest, main_id, "completed")


@pytest.mark.parametrize("apart", [False, True])
def test_two_triggers_met_at_the_same_moment_open_one_stage(rest, deploy, apart) -> None:
    """Both approvals sent at once, each twice, with the API's retry of a lost lock; `apart`: A2
    is a step of another stage, so nothing but the gates' own count (`GATE_TURN`) is shared."""
    data = triggers("skip")
    if apart:
        stages = data["flows"][0]["stages"]
        a2 = stages[0]["tasks"][0]["lanes"].pop(1)
        more = {"id": "a5", "name": "A5", "performer": a2[0]["performer"]}
        stages.append({"key": "z", "name": "Z", "department": "legal", "tasks": [*a2, more]})
        stages[1]["after"][1]["stage"] = "z"
    opened = ["a3", "a4", "a5", "b1"] if apart else ["a3", "a4", "b1"]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "trigger-test")

    for _ in range(8):
        business_key, _main = _start_multi(rest, release, skip_a1=False)
        for step in ("a1", "a2"):
            complete(rest, business_key, step)
        tasks = [_open(rest, business_key, f"{x}__appr_legal_L2", 1)[0] for x in ("a1", "a2")]
        with ThreadPoolExecutor(4) as pool:
            sent = list(pool.map(lambda t: _send_approval(rest, t), tasks * 2))
        assert sent.count(204) == 2, sent
        _keys(rest, business_key, opened)


def test_a_skipped_trigger_skips_the_stage_and_the_next_follows_its_own(rest, deploy) -> None:
    business_key, main_id = _tr_case(rest, deploy, triggers("skip"), skip_a1=True)
    _approve(rest, business_key, "a2")
    for step in ("a3", "a4"):
        complete(rest, business_key, step)
    _keys(rest, business_key, ["c1"])
    assert main_variable(rest, main_id, "m_b") == ["skipped"]
    complete(rest, business_key, "c1")
    _status(rest, main_id, "completed")


def test_a_skipped_trigger_can_still_start_the_stage(rest, deploy) -> None:
    business_key, _ = _tr_case(rest, deploy, triggers("start"), skip_a1=True)
    _approve(rest, business_key, "a2")
    for step in ("a3", "a4"):
        _keys(rest, business_key, ["a3", "a4"] if step == "a3" else ["a4"])
        complete(rest, business_key, step)
    _keys(rest, business_key, ["b1"])


def test_a_stage_that_waits_opens_when_someone_starts_it(rest, deploy) -> None:
    business_key, main_id = _tr_case(rest, deploy, triggers("wait"), skip_a1=True)
    _approve(rest, business_key, "a2")
    for step in ("a3", "a4"):
        complete(rest, business_key, step)
    assert eventually(lambda: main_variable(rest, main_id, "m_a"), lambda m: m == ["done"])
    time.sleep(1)
    _keys(rest, business_key, [])
    waits = rest.get("/process-instance", params={"activityIdIn": "after_b"}).json()
    assert main_id in {i["id"] for i in waits}
    put = rest.put(
        f"/process-instance/{main_id}/variables/{go_flag('b')}",
        json={"value": "true", "type": "String"},
    )
    assert put.status_code == 204, put.text
    _keys(rest, business_key, ["b1"])


@pytest.mark.parametrize("cleanup", [False, True])
def test_a_trigger_rejected_for_good_rejects_the_case(rest, deploy, cleanup) -> None:
    """Every open step goes with it, after the finished stages' cleanup when the flow has any."""
    data = triggers(TITLE)
    a = data["flows"][0]["stages"][0]
    if cleanup:
        legal1 = {"department": "legal", "level": 1}
        a["cleanup"] = [{"id": "undo_a", "name": "Undo A", "performer": legal1}]
    data["flows"][0]["stages"][2]["after"] = []  # C is open beside
    business_key, main_id = _tr_case(rest, deploy, data)
    _approve(rest, business_key, "a1", "reject")
    if cleanup:
        _keys(rest, business_key, ["undo_a"])
        complete(rest, business_key, "undo_a")
    _status(rest, main_id, "rejected:b")
    _keys(rest, business_key, [])
    query = {"processInstanceId": main_id, "activityId": "unmet_b", "finished": True}
    assert len(rest.get("/history/activity-instance", params=query).json()) == 1


def test_a_stage_its_deadline_ended_is_a_failed_trigger(rest, deploy) -> None:
    """Issues 516 and 546: A1's deadline ends stage A, so B, which needs A1, rejects the case."""
    data = triggers(TITLE)
    a1 = data["flows"][0]["stages"][0]["tasks"][0]["lanes"][0][0]
    a1["sla"] = {"due": "P1D", "on_breach": {"after": "P1D", "do": "end_stage"}}
    business_key, main_id = _tr_case(rest, deploy, data)
    _keys(rest, business_key, ["a1", "a2", "a3", "a4"])
    run_timers(rest, "a1", business_key, "timer-transition")
    _status(rest, main_id, "rejected:b")
    _keys(rest, business_key, [])


def _score_case(
    rest: httpx.Client, deploy: Any, how: Any, score: int, answer: str = "yes"
) -> tuple[str, str]:
    """A case of `handed_over` with A1 approved at `score`, Asha its owner; A2 to A4 are open."""
    data = handed_over(how)
    if how == "wait":  # started by hand, nobody may have filled the owner
        b1, b2 = data["flows"][0]["stages"][1]["tasks"]
        b1 |= {"performer": b2["performer"], "show_unfilled": ["score"]}
        del b2["skip_if"]
    empty = {"score": None, "owner": None}  # as the API starts a case
    business_key, main_id = _tr_case(rest, deploy, data, **empty)
    [a1] = _open(rest, business_key, "a1", 1)
    values = _engine_variables({"score": score, "owner": "asha", "a1_outcome": answer})
    done = rest.post(f"/task/{a1['id']}/complete", json={"variables": values})
    assert done.status_code == 204, done.text
    appr = "a1__appr_legal_L2"
    complete(rest, business_key, appr, **{f"{appr}_outcome": "approve"})
    return business_key, main_id


@pytest.mark.parametrize(("answer", "after"), [("yes", []), ("maybe", ["b2"])])
def test_a_stage_reads_what_its_trigger_filled_while_the_other_stage_is_open(
    rest, deploy, answer, after
) -> None:
    """Issue 483: B's rule reads A1's score, B1 goes to A1's owner, B2's skip rule reads A1's
    button, and what B holds of A doesn't come back over it when B ends."""
    business_key, main_id = _score_case(rest, deploy, "skip", 80, answer)
    _keys(rest, business_key, ["a2", "a3", "a4", "b1"])
    [b1] = _open(rest, business_key, "b1", 1)
    assert b1["assignee"] == "asha"
    complete(rest, business_key, "b1")
    if after:
        _keys(rest, business_key, ["a2", "a3", "a4", *after])
        complete(rest, business_key, "b2")
    _keys(rest, business_key, ["a2", "a3", "a4", "c1"])
    _approve(rest, business_key, "a2")
    for step in ("a3", "a4", "c1"):
        complete(rest, business_key, step)
    _status(rest, main_id, "completed")
    assert main_variable(rest, main_id, "score") == [80]
    assert main_variable(rest, main_id, "a1_outcome") == [answer]


def test_a_score_too_low_skips_the_stage(rest, deploy) -> None:
    business_key, main_id = _score_case(rest, deploy, "skip", 40)
    _keys(rest, business_key, ["a2", "a3", "a4", "c1"])
    assert main_variable(rest, main_id, "m_b") == ["skipped"]


def test_a_score_too_low_rejects_the_case(rest, deploy) -> None:
    business_key, main_id = _score_case(rest, deploy, TITLE, 40)
    _status(rest, main_id, "rejected:b")
    _keys(rest, business_key, [])
    query = {"processInstanceId": main_id, "activityId": "unmet_b", "finished": True}
    assert len(rest.get("/history/activity-instance", params=query).json()) == 1


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_score_too_low_waits_until_it_is_met_or_someone_starts_it(rest, deploy, by_hand) -> None:
    business_key, main_id = _score_case(rest, deploy, "wait", 40)
    query = {"activityIdIn": "unruled_b"}
    waits = lambda: [i["id"] for i in rest.get("/process-instance", params=query).json()]  # noqa: E731
    assert main_id in eventually(waits, lambda ids: main_id in ids)
    _keys(rest, business_key, ["a2", "a3", "a4"])
    name, value = (go_flag("b"), "true") if by_hand else ("score", 60)
    put = rest.put(
        f"/process-instance/{main_id}/variables/{name}", json=_engine_variables({name: value})[name]
    )
    assert put.status_code == 204, put.text
    _keys(rest, business_key, ["a2", "a3", "a4", "b1"])


def test_a_trigger_in_a_for_each_waits_for_every_item(rest, deploy) -> None:
    business_key, main_id = _tr_case(
        rest, deploy, triggers("skip", each=True), markets="north,south", markets_count=2
    )
    _approve(rest, business_key, "a2")
    first, second = _open(rest, business_key, "a1", 2)
    appr = "a1__appr_legal_L2"
    _decide(rest, first, "x", "y")
    _decide(rest, _open(rest, business_key, appr, 1)[0], f"{appr}_outcome", "approve")
    time.sleep(1)
    _keys(rest, business_key, ["a1", "a3", "a4"])
    _decide(rest, second, "x", "y")
    _decide(rest, _open(rest, business_key, appr, 1)[0], f"{appr}_outcome", "approve")
    _keys(rest, business_key, ["a3", "a4", "b1"])
    for step in ("a3", "a4"):
        complete(rest, business_key, step)
    time.sleep(1)
    _keys(rest, business_key, ["b1"])
    assert _flag(rest, main_id, "zm_ok_a1") == ["true"]


def test_an_older_trigger_in_a_for_each_still_opens_after_its_first_item(rest, deploy) -> None:
    """A v8 draft published again keeps its timing."""
    old = triggers(each=True)
    old["schema_version"] = 8
    old["flows"][0]["stages"][2]["after"] = ["b"]
    business_key, _ = _tr_case(rest, deploy, old, markets="north,south", markets_count=2)
    _approve(rest, business_key, "a2")
    first, _second = _open(rest, business_key, "a1", 2)
    appr = "a1__appr_legal_L2"
    _decide(rest, first, "x", "y")
    _decide(rest, _open(rest, business_key, appr, 1)[0], f"{appr}_outcome", "approve")
    _keys(rest, business_key, ["a1", "a3", "a4", "b1"])


def test_the_items_of_a_for_each_finished_at_once_are_all_counted(rest, deploy) -> None:
    release = compile(doc(triggers("skip", each=True)), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "trigger-test")
    appr = "a1__appr_legal_L2"

    def send(task: dict[str, Any]) -> None:
        for attempt in range(4):
            time.sleep(0.05 * attempt)
            done = rest.post(
                f"/task/{task['id']}/complete",
                json={"variables": _engine_variables({f"{appr}_outcome": "approve"})},
            )
            if done.status_code == 204:
                return
        raise AssertionError(done.text)

    for _ in range(5):
        values = {"skip_a1": False, "markets": "north,south", "markets_count": 2}
        business_key, _main = _start_multi(rest, release, **values)
        _approve(rest, business_key, "a2")
        for task in _open(rest, business_key, "a1", 2):
            _decide(rest, task, "x", "y")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(send, _open(rest, business_key, appr, 2)))
        _keys(rest, business_key, ["a3", "a4", "b1"])


def test_a_trigger_on_a_whole_stage_needs_its_success(rest, deploy) -> None:
    """KYC rejected (its stage ends, the case goes on): Finance, after KYC, is skipped."""
    for how, want in (("approve", ["fin_setup", "site_survey"]), ("reject", ["site_survey"])):
        data = two_tracks()
        finance = data["flows"][0]["stages"][2]
        del finance["run_if"]
        finance |= {"after": ["kyc"], "if_not_met": "skip"}
        business_key, main_id = _tr_case(rest, deploy, data)
        complete(rest, business_key, "bd_task")
        _approve(rest, business_key, "kyc_check", how)
        _keys(rest, business_key, want)
        if how == "reject":
            complete(rest, business_key, "site_survey")
            _status(rest, main_id, "completed")


def test_two_of_four_triggers_open_the_stage_once(rest, deploy) -> None:
    """Issue 547: A3, then A1 succeed: one B1, and A2 and A4 stay open; their end opens no more."""
    business_key, main_id = _tr_case(rest, deploy, some_of(2, "skip"))
    complete(rest, business_key, "a3")
    time.sleep(1)
    _keys(rest, business_key, ["a1", "a2", "a4"])
    _approve(rest, business_key, "a1")
    _keys(rest, business_key, ["a2", "a4", "b1"])
    complete(rest, business_key, "b1")
    _keys(rest, business_key, ["a2", "a4", "c1"])
    _approve(rest, business_key, "a2")
    complete(rest, business_key, "a4")
    time.sleep(1)
    _keys(rest, business_key, ["c1"])
    complete(rest, business_key, "c1")
    _status(rest, main_id, "completed")


@pytest.mark.parametrize("how", ["skip", "start", "wait", "reject"])
def test_too_few_triggers_left_are_answered_at_once(rest, deploy, how) -> None:
    """Issue 547: three of the four rejected, `if_not_met` applies with the fourth still open."""
    data = some_of(2, TITLE if how == "reject" else how, apart=True)
    business_key, main_id = _tr_case(rest, deploy, data)
    for step in ("a1", "a2"):
        _approve(rest, business_key, step, "reject")
    time.sleep(1)
    _keys(rest, business_key, ["a3", "a4"])  # two are left: still possible
    _approve(rest, business_key, "a3", "reject")
    if how == "reject":
        _status(rest, main_id, "rejected:b")
        _keys(rest, business_key, [])
        return
    time.sleep(1)
    _keys(rest, business_key, {"skip": ["a4", "c1"], "start": ["a4", "b1"], "wait": ["a4"]}[how])
    _approve(rest, business_key, "a4")  # comes too late to change it
    time.sleep(1)
    _keys(rest, business_key, {"skip": ["c1"], "start": ["b1"], "wait": []}[how])


def test_triggers_of_an_any_met_at_the_same_moment_open_one_stage(rest, deploy) -> None:
    """Issue 547: all four approvals of four stages sent at once, with the API's retry of a lost
    lock: one B1, for any one and for any two of them."""
    for at_least in (1, 2):
        release = compile(doc(some_of(at_least, "skip", apart=True)), f"t{uuid.uuid4().hex[:6]}")
        deploy(release, "trigger-test")
        for _ in range(5):
            business_key, _main = _start_multi(rest, release, skip_a1=False)
            steps = ("a1", "a2", "a3", "a4")
            for step in steps:
                complete(rest, business_key, step)
            tasks = [_open(rest, business_key, f"{x}__appr_legal_L2", 1)[0] for x in steps]
            with ThreadPoolExecutor(4) as pool:
                sent = list(pool.map(lambda t: _send_approval(rest, t), tasks))
            assert sent == [204] * 4
            _keys(rest, business_key, ["b1"])
            time.sleep(0.5)
            _keys(rest, business_key, ["b1"])


def test_a_step_beside_a_choice_with_its_whole_stage(rest, deploy) -> None:
    """Issue 547: A1, and any one of S1 (A1, then A5) and S2 as a whole."""
    data = some_of(1, "skip", apart=True)
    stages = data["flows"][0]["stages"]
    s1 = stages[0]["tasks"]
    s1.append({"id": "a5", "name": "A5", "performer": s1[0]["performer"]})
    b = next(s for s in stages if s["key"] == "b")
    b["after"] = [{"any": ["s1", "s2"]}, {"stage": "s1", "step": "a1"}]
    business_key, _ = _tr_case(rest, deploy, data)
    _approve(rest, business_key, "a1")
    time.sleep(1)
    _keys(rest, business_key, ["a2", "a3", "a4", "a5"])
    _approve(rest, business_key, "a2")
    _keys(rest, business_key, ["a3", "a4", "a5", "b1"])


def test_one_trigger_and_any_of_two_others(rest, deploy) -> None:
    """Issue 547, one level of nesting: all of (A1, any of (A2, A3))."""
    data = some_of(1, "skip")
    a1, *others = data["flows"][0]["stages"][1]["after"][0]["any"]
    data["flows"][0]["stages"][1]["after"] = [a1, {"any": others[:2]}]
    business_key, _ = _tr_case(rest, deploy, data)
    complete(rest, business_key, "a3")
    time.sleep(1)
    _keys(rest, business_key, ["a1", "a2", "a4"])
    _approve(rest, business_key, "a1")
    _keys(rest, business_key, ["a2", "a4", "b1"])


@pytest.mark.parametrize("how", ["skip", "reject"])
def test_a_trigger_that_fails_in_a_subflow(rest, deploy, how) -> None:
    """The gate is the sub-flow's own; a reject there rejects the case."""
    data = two_tracks()
    flow = data["flows"][0]
    kyc, finance = flow["stages"][1:3]
    del finance["run_if"]
    kyc["after"] = []
    finance |= {"after": ["kyc"], "if_not_met": "skip" if how == "skip" else TITLE}
    data["subflows"] = {"vendor": {"name": "Vendor", "stages": [kyc, finance]}}
    flow["stages"][1:3] = [{"key": "vendors", "use": "vendor", "after": ["bd"]}]
    business_key, main_id = _tr_case(rest, deploy, data)
    complete(rest, business_key, "bd_task")
    _approve(rest, business_key, "kyc_check", "reject")
    if how == "reject":
        _status(rest, main_id, "rejected:finance")
        _keys(rest, business_key, [])
        return
    _keys(rest, business_key, ["site_survey"])
    complete(rest, business_key, "site_survey")
    _status(rest, main_id, "completed")
    assert main_variable(rest, main_id, "m_finance") == ["skipped"]


@pytest.mark.parametrize("early", [True, False])
def test_a_stage_that_can_start_early_still_follows_its_failed_trigger(rest, deploy, early) -> None:
    from zm_compiler import start_message

    data = two_tracks()
    finance = data["flows"][0]["stages"][2]
    del finance["run_if"]
    finance |= {"after": ["kyc"], "if_not_met": "skip"}
    who = [{"initiator": True}]
    data["flows"][0]["start_rules"] = [
        {"key": "now", "label": "Start Finance", "opens": {"stage": "finance"}, "who": who}
    ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "trigger-test")
    business_key, main_id = _start_multi(rest, release)
    complete(rest, business_key, "bd_task")
    if early:
        # both opened first: one the message collides with is tried again a minute later
        _keys(rest, business_key, ["kyc_check", "site_survey"])
        name = start_message(release.process_keys["store_launch"], "finance")
        sent = rest.post("/message", json={"messageName": name, "businessKey": business_key})
        assert sent.status_code == 204, sent.text
        _keys(rest, business_key, ["fin_setup", "kyc_check", "site_survey"])
        complete(rest, business_key, "fin_setup")
    _approve(rest, business_key, "kyc_check", "reject")
    _keys(rest, business_key, ["site_survey"])
    complete(rest, business_key, "site_survey")
    _status(rest, main_id, "completed")
    assert main_variable(rest, main_id, "m_finance") == ["done" if early else "skipped"]


# --- issue 548: a step waits for triggers of its own ----------------------------------------------

A_ALL = ["a1", "a2", "a3", "a4"]


def test_each_step_of_a_stage_opens_by_its_own_triggers(rest, deploy) -> None:
    """A1 and A2 done open only B1; then B1 done opens B3, whatever B2 does; B2 and B4 open with
    A3, B5 with the end of A; the case ends once every step of B is done."""
    business_key, main_id = _tr_case(rest, deploy, step_triggers())
    _keys(rest, business_key, A_ALL)
    _approve(rest, business_key, "a1")
    time.sleep(1)
    _keys(rest, business_key, ["a2", "a3", "a4"])
    _approve(rest, business_key, "a2")
    _keys(rest, business_key, ["a3", "a4", "b1"])
    time.sleep(1)
    _keys(rest, business_key, ["a3", "a4", "b1"])
    complete(rest, business_key, "b1")
    _keys(rest, business_key, ["a3", "a4", "b3"])
    complete(rest, business_key, "a3")
    _keys(rest, business_key, ["a4", "b2", "b3", "b4"])
    complete(rest, business_key, "a4")  # A ends; B4 is open already, and only once
    _keys(rest, business_key, ["b2", "b3", "b4", "b5"])
    for step in ("b2", "b3", "b4"):
        complete(rest, business_key, step)
    _keys(rest, business_key, ["b5"])
    complete(rest, business_key, "b5")
    _keys(rest, business_key, ["c1"])  # after B
    complete(rest, business_key, "c1")
    _status(rest, main_id, "completed")
    names = {v["name"] for v in rest.get("/history/variable-instance", params={
        "processInstanceId": main_id}).json()}  # fmt: skip
    assert not [n for n in names if n.startswith(("zm_wake", "zm_over_", "zm_open_"))]


def test_a_steps_triggers_met_at_the_same_moment_open_it_once(rest, deploy) -> None:
    """Both approvals sent at once, each twice, with the API's retry of a lost lock: A1 a step of A
    and A2 of another stage, so the step's gate is in a third process."""
    data = step_triggers()
    stages = data["flows"][0]["stages"]
    a2 = stages[0]["tasks"][0]["lanes"].pop(1)
    more = {"id": "a5", "name": "A5", "performer": a2[0]["performer"]}
    stages.append({"key": "z", "name": "Z", "department": "legal", "tasks": [*a2, more]})
    stages[1]["tasks"][0]["lanes"][0][0]["after"][1]["stage"] = "z"
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-trigger-test")
    for _ in range(8):
        business_key, _main = _start_multi(rest, release, skip_a1=False)
        for step in ("a1", "a2"):
            complete(rest, business_key, step)
        tasks = [_open(rest, business_key, f"{x}__appr_legal_L2", 1)[0] for x in ("a1", "a2")]
        with ThreadPoolExecutor(4) as pool:
            sent = list(pool.map(lambda t: _send_approval(rest, t), tasks * 2))
        assert sent.count(204) == 2, sent
        _keys(rest, business_key, ["a3", "a4", "a5", "b1"])


def test_a_trigger_met_as_the_case_gets_to_the_step_is_not_missed(rest, deploy) -> None:
    """B0 before the waiting B1, in its lane: B0 and A1 done at the same moment, or A1 first."""
    data = step_triggers()
    a, b = data["flows"][0]["stages"][:2]
    [b1] = b["tasks"][0]["lanes"][0]
    b1["after"] = [{"stage": "a", "step": "a3"}]
    b["tasks"] = [{"id": "b0", "name": "B0", "performer": b1["performer"]}, b1]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-trigger-test")

    def send(task: dict[str, Any]) -> int:
        for attempt in range(4):
            time.sleep(0.05 * attempt)
            done = rest.post(f"/task/{task['id']}/complete", json={})
            if done.status_code == 204 or done.json()["code"] != 1:
                break
        return done.status_code

    for _ in range(8):
        business_key, _main = _start_multi(rest, release, skip_a1=False)
        tasks = [_open(rest, business_key, x, 1)[0] for x in ("a3", "b0")]
        with ThreadPoolExecutor(2) as pool:
            assert list(pool.map(send, tasks)) == [204, 204]
        _keys(rest, business_key, ["a1", "a2", "a4", "b1"])
    business_key, _main = _start_multi(rest, release, skip_a1=False)
    complete(rest, business_key, "a3")
    _keys(rest, business_key, ["a1", "a2", "a4", "b0"])
    complete(rest, business_key, "b0")
    _keys(rest, business_key, ["a1", "a2", "a4", "b1"])


def _go(rest: httpx.Client, main_id: str, step: str) -> None:
    """Starts a waiting step by hand, as Needs attention does."""
    [b] = [
        x["id"]
        for x in rest.get("/process-instance", params={"superProcessInstance": main_id}).json()
        if any(
            c["activityId"] == step_gate(step)
            for c in rest.get(f"/process-instance/{x['id']}/activity-instances").json()[
                "childTransitionInstances"
            ]
            + rest.get(f"/process-instance/{x['id']}/activity-instances").json()[
                "childActivityInstances"
            ]
        )
    ]
    sent = rest.put(f"/process-instance/{b}/variables/{step_go_flag(step)}", json={"value": "true"})
    assert sent.status_code == 204, sent.text


@pytest.mark.parametrize("how", ["skip", "start", "wait", {"reason": "A was not cleared"}])
def test_what_a_step_does_when_its_trigger_fails(rest, deploy, how) -> None:
    """A1 skipped: B1 learns it as A ends. B3, after B1 of its own stage, learns that B1 was
    skipped at once."""
    b1 = {"if_not_met": how}
    business_key, main_id = _tr_case(rest, deploy, step_triggers(b1=b1), skip_a1=True)
    _keys(rest, business_key, ["a2", "a3", "a4"])
    _approve(rest, business_key, "a2")
    complete(rest, business_key, "a3")
    time.sleep(1)
    _keys(rest, business_key, ["a4", "b2", "b4"])
    complete(rest, business_key, "a4")
    if isinstance(how, dict):
        _status(rest, main_id, "rejected:b")
        assert _open_keys(rest, business_key) == []
        return
    _keys(rest, business_key, ["b1", "b2", "b4", "b5"] if how == "start" else ["b2", "b4", "b5"])
    if how == "wait":
        time.sleep(1)
        _keys(rest, business_key, ["b2", "b4", "b5"])
        _go(rest, main_id, "b1")
        _keys(rest, business_key, ["b1", "b2", "b4", "b5"])
    if how != "skip":
        complete(rest, business_key, "b1")
        _keys(rest, business_key, ["b2", "b3", "b4", "b5"])
        complete(rest, business_key, "b3")
    for step in ("b2", "b4", "b5"):
        complete(rest, business_key, step)
    _keys(rest, business_key, ["c1"])


@pytest.mark.parametrize("cleanup", [False, True])
@pytest.mark.parametrize("how", ["reject", "close", "end_stage", "withdraw"])
def test_a_waiting_step_ends_with_its_stage(rest, deploy, how, cleanup) -> None:
    """B3 waits for B1 while B2, beside it, ends the case or the stage, or the case is withdrawn."""
    outs = [{"id": "ok", "label": "OK"}, {"id": "no", "label": "No", "to": f"@{how}"}]
    if how == "end_stage":
        chain = [{"approver": {"department": "legal", "level": 2}}]
        b2 = {"approval": {"chain": chain, "allow_self": True, "on_reject": "end_stage"}}
    else:
        b2 = {"outcomes": outs if how != "withdraw" else []}
    data = step_triggers(b2=b2)
    flow = data["flows"][0]
    flow["controls"] = {"withdraw": {"who": [{"initiator": True}]}}
    if cleanup:
        undo = {"id": "undo_a", "name": "Undo A", "performer": {"department": "legal", "level": 1}}
        flow["stages"][0]["cleanup"] = [undo]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-trigger-test")
    business_key, main_id = _start_multi(rest, release, skip_a1=False)
    complete(rest, business_key, "a3")
    _keys(rest, business_key, ["a1", "a2", "a4", "b2", "b4"])
    if how == "withdraw":
        message = withdraw_message(release.process_keys["store_launch"])
        sent = rest.post("/message", json={"messageName": message, "processInstanceId": main_id})
        assert sent.status_code == 204, sent.text
        _status(rest, main_id, "withdrawn")
    elif how == "end_stage":
        _approve(rest, business_key, "b2", "reject")
        _keys(rest, business_key, ["a1", "a2", "a4", "c1"])
        return
    else:
        complete(rest, business_key, "b2", b2_outcome="no")
        _status(rest, main_id, "rejected:b" if how == "reject" else "closed:b")
    assert _open_keys(rest, business_key) == []


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("score", [80, 20])
def test_a_step_reads_what_its_trigger_filled_after_its_stage_began(
    rest, deploy, score, whole
) -> None:
    """Issue 483 for a step: B runs from the start, so its copy of the case has no score and no
    owner. B1, after A1 (or the whole of A), is A1's owner's and skipped under 50; the step after it
    reads them too, and nothing of B's comes back over the case's as B ends."""
    data = handed_over()
    a, b, c = data["flows"][0]["stages"]
    trigger = "a" if whole else b.pop("after")[0]
    b.pop("after", None)
    b.pop("run_if"), b.pop("if_not_met")
    a["tasks"][0]["lanes"][0][0].pop("skip_if", None)  # else nobody may have filled the owner
    who = b["tasks"][1]["performer"]
    low = {"field": "score", "op": "lt", "value": 50}
    b1 = b["tasks"][0] | {"after": [trigger], "if_not_met": TITLE, "skip_if": low}
    b2 = b1 | {"id": "b2", "name": "B2", "skip_if": {"not": low}}
    del b2["after"], b2["if_not_met"]
    beside = {"id": "b0", "name": "B0", "performer": who}
    b["tasks"] = [{"key": "all_b", "lanes": [[b1, b2], [beside]]}]
    business_key, main_id = _tr_case(rest, deploy, data, score=None, owner=None)
    _keys(rest, business_key, ["a1", "a2", "a3", "a4", "b0"])
    [a1] = _open(rest, business_key, "a1", 1)
    values = _engine_variables({"score": score, "owner": "asha", "a1_outcome": "yes"})
    done = rest.post(f"/task/{a1['id']}/complete", json={"variables": values})
    assert done.status_code == 204, done.text
    appr = "a1__appr_legal_L2"
    complete(rest, business_key, appr, **{f"{appr}_outcome": "approve"})
    if whole:
        _keys(rest, business_key, ["a2", "a3", "a4", "b0"])
        _approve(rest, business_key, "a2")
        for step in ("a3", "a4"):
            complete(rest, business_key, step)
    mine = "b1" if score == 80 else "b2"
    [task] = _open(rest, business_key, mine, 1)
    assert task["assignee"] == "asha"
    complete(rest, business_key, mine)
    complete(rest, business_key, "b0")
    if not whole:
        _keys(rest, business_key, ["a2", "a3", "a4", "c1"])
    held = rest.get(f"/process-instance/{main_id}/variables").json()
    assert (held["score"]["value"], held["owner"]["value"]) == (score, "asha")


@pytest.mark.parametrize("filled", [False, True])
def test_a_waiting_step_reads_the_newer_value_unless_its_stage_has_filled_it(
    rest, deploy, filled
) -> None:
    """The case starts with a score of 0, which both A1's form and one of B ask for. B1, after A1,
    reads A1's 80 while B hasn't filled its own yet (B2 does later), and B's 10 once B0 has."""
    data = handed_over()
    a, b, _c = data["flows"][0]["stages"]
    trigger = b.pop("after")[0]
    b.pop("run_if"), b.pop("if_not_met")
    a["tasks"][0]["lanes"][0][0].pop("skip_if", None)
    low = {"field": "score", "op": "lt", "value": 50}
    who = b["tasks"][1]["performer"]
    b1 = {"id": "b1", "name": "B1", "performer": who, "after": [trigger], "if_not_met": TITLE}
    asks = {"performer": who, "form": "a1"}
    b2 = {"id": "b2", "name": "B2"} | asks
    b0 = {"id": "b0", "name": "B0"} | (asks if filled else {"performer": who})
    b["tasks"] = [b0, b1 | {"skip_if": low}, b2]
    business_key, main_id = _tr_case(rest, deploy, data, score=0, owner="ravi")

    def send(step: str, score: int) -> None:
        [task] = _open(rest, business_key, step, 1)
        values = _engine_variables({"score": score, "owner": "asha", f"{step}_outcome": "yes"})
        done = rest.post(f"/task/{task['id']}/complete", json={"variables": values})
        assert done.status_code == 204, done.text

    _keys(rest, business_key, ["a1", "a2", "a3", "a4", "b0"])
    send("b0", 10) if filled else complete(rest, business_key, "b0")
    _keys(rest, business_key, ["a1", "a2", "a3", "a4"])
    send("a1", 80)
    complete(rest, business_key, "a1__appr_legal_L2", a1__appr_legal_L2_outcome="approve")
    _keys(rest, business_key, ["a2", "a3", "a4", "b2" if filled else "b1"])
    if not filled:
        complete(rest, business_key, "b1")
    send("b2", 20)
    _keys(rest, business_key, ["a2", "a3", "a4", "c1"])
    held = rest.get(f"/process-instance/{main_id}/variables").json()
    assert held["score"]["value"] == 20
    assert not [n for n in held if n.startswith("zm_was_")]


def test_steps_that_may_each_start_the_other_open_once(rest, deploy) -> None:
    """B1 after A3 or B2, B2 after B1 or A4: whichever of A3 and A4 is done first opens one, and
    that one the other."""
    data = step_triggers()
    a, b = data["flows"][0]["stages"][:2]
    for [step] in a["tasks"][0]["lanes"]:  # else a reject of A could leave both waiting for ever
        step.pop("approval", None), step.pop("skip_if", None)
    b["tasks"][0]["lanes"] = lanes = b["tasks"][0]["lanes"][:2]
    for [step], other, first in zip(lanes, ("b2", "b1"), ("a3", "a4"), strict=True):
        step["after"] = [
            {"any": [{"stage": "a", "step": first}, {"stage": "b", "step": other}]},
        ]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-trigger-test")
    for first, opens, then in (("a3", "b1", "b2"), ("a4", "b2", "b1")):
        business_key, _main = _start_multi(rest, release, skip_a1=False)
        rest_of_a = [x for x in A_ALL if x != first]
        complete(rest, business_key, first)
        _keys(rest, business_key, [*rest_of_a, opens])
        complete(rest, business_key, opens)
        _keys(rest, business_key, [*rest_of_a, then])
        complete(rest, business_key, then)
        _keys(rest, business_key, [*rest_of_a, "c1"])


def test_a_deadline_that_ends_the_stage_ends_its_waiting_steps(rest, deploy) -> None:
    """B2's missed deadline ends B while B1, B3 and B5 wait; C starts and nothing of B is left."""
    late = {"due": "P1D", "on_breach": {"after": "P1D", "do": "end_stage"}}
    release = compile(doc(step_triggers(b2={"sla": late})), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-trigger-test")
    business_key, _ = _start_multi(rest, release, skip_a1=False)
    complete(rest, business_key, "a3")
    _keys(rest, business_key, ["a1", "a2", "a4", "b2", "b4"])
    run_timers(rest, "b2", business_key, "timer-transition")
    _keys(rest, business_key, ["a1", "a2", "a4", "c1"])
    _approve(rest, business_key, "a1")  # what B1 waited for: nobody is left to tell
    _approve(rest, business_key, "a2")
    _keys(rest, business_key, ["a4", "c1"])


def test_steps_wait_in_a_decision_and_in_nested_lanes(rest, deploy) -> None:
    """A `mode: all` decision's branches are lanes too: Y waits for X, which its own rule leaves
    out; then W, after the block in its lane, waits for a step of the lane beside."""
    data = step_triggers()
    b = data["flows"][0]["stages"][1]
    who = {"department": "legal", "level": 1}

    def step(key: str, *after: str, **more: Any) -> dict[str, Any]:
        refs = [{"stage": "b", "step": x} for x in after]
        found = {"id": key, "name": key.upper(), "performer": who} | more
        return found | ({"after": refs} if refs else {})

    skip = {"field": "skip_a1", "op": "is_true"}
    pick = {"key": "pick", "name": "Pick", "mode": "all", "branches": [
        {"label": "One", "when": {"field": "skip_a1", "op": "is_false"}, "steps": [step("x")]},
        {"label": "Two", "when": {"field": "site_name", "op": "is_empty"},
         "steps": [step("y", "x", if_not_met="start")]},
    ]}  # fmt: skip
    late = step("w", "v", if_not_met="skip")
    b["tasks"] = [{"key": "all_b", "lanes": [[pick, late], [step("u"), step("v", skip_if=skip)]]}]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "step-trigger-test")
    business_key, _main = _start_multi(rest, release, skip_a1=False, site_name="")
    _keys(rest, business_key, [*A_ALL, "u", "x"])
    complete(rest, business_key, "x")
    _keys(rest, business_key, [*A_ALL, "u", "y"])
    complete(rest, business_key, "y")
    complete(rest, business_key, "u")
    _keys(rest, business_key, [*A_ALL, "v"])
    complete(rest, business_key, "v")
    _keys(rest, business_key, [*A_ALL, "w"])
    business_key, _main = _start_multi(rest, release, skip_a1=True, site_name="")
    _keys(rest, business_key, ["a2", "a3", "a4", "u", "y"])
    complete(rest, business_key, "y")
    _keys(rest, business_key, ["a2", "a3", "a4", "u"])
    complete(rest, business_key, "u")  # V is skipped, so W is, and B ends
    _keys(rest, business_key, ["a2", "a3", "a4", "c1"])


def test_sla_times_count_from_a_duration_due_and_from_a_date_field(rest, deploy) -> None:
    """Issue 514 on the engine: due in 5 days, an escalation 1 day after due fires on day 6. On a
    date field, the timers follow the date when it is corrected (recalculated, as the worker
    does), and one counted from the step's opening stays; with no date yet nothing fires."""
    from .test_compile import dated_sla

    def timers(due: Any, visit: str | None) -> tuple[str, datetime, dict[str, dict[str, Any]]]:
        release = compile(doc(dated_sla(due)), f"t{uuid.uuid4().hex[:6]}")
        deploy(release, "sla-from-due-test")
        business_key, _ = start_every(rest, release, 50, visit=visit)
        complete(rest, business_key, "bd_submit", bd_submit_outcome="submit")
        complete(rest, business_key, "bd_route")
        query = {"processInstanceBusinessKey": business_key, "taskDefinitionKey": "bd_small"}
        (task,) = rest.get("/task", params=query).json()
        return task["processInstanceId"], _at(task["created"]), read(task["processInstanceId"])

    def read(instance: str) -> dict[str, dict[str, Any]]:
        out = {}
        for activity in ("bd_small", "bd_small_breach"):
            query = {"processInstanceId": instance, "activityId": activity, "timers": "true"}
            for job in rest.get("/job", params=query).json():
                config = rest.get(f"/job-definition/{job['jobDefinitionId']}").json()
                out[config["jobConfiguration"]] = job
        return out

    _, created, jobs = timers("P5D", None)
    late = _at(jobs["DURATION: P6D"]["dueDate"]) - created
    assert abs(late - timedelta(days=6)) < timedelta(minutes=1)

    # issue 515: the end of that day in India, whatever the engine's own timezone
    day = datetime.now(UTC).replace(hour=18, minute=29, second=0, microsecond=0)
    day += timedelta(days=10)
    instance, created, jobs = timers({"field": "visit"}, f"{day:%Y-%m-%d}")
    esc, before, breach = (
        next(j for k, j in jobs.items() if f"plusSeconds({s})" in k)
        for s in (86400, -86400, 187200)
    )
    opened = jobs["DURATION: P1D"]
    assert _at(esc["dueDate"]) == day + timedelta(days=1)
    assert _at(before["dueDate"]) == day - timedelta(days=1)
    assert _at(breach["dueDate"]) == day + timedelta(days=2, hours=4)
    assert abs(_at(opened["dueDate"]) - created - timedelta(days=1)) < timedelta(minutes=1)

    moved = {"value": f"{day + timedelta(days=7):%Y-%m-%d}", "type": "String"}
    assert rest.put(f"/process-instance/{instance}/variables/visit", json=moved).is_success
    for job in jobs.values():
        done = rest.post(
            f"/job/{job['id']}/duedate/recalculate", params={"creationDateBased": "true"}
        )
        assert done.status_code == 204, done.text
    again = read(instance)
    for key, job in jobs.items():
        week = timedelta(0) if job is opened else timedelta(days=7)
        shift = _at(again[key]["dueDate"]) - _at(job["dueDate"]) - week
        assert abs(shift) < timedelta(seconds=1), key

    _, created, jobs = timers({"field": "visit"}, None)
    waiting = [_at(j["dueDate"]) - created for k, j in jobs.items() if "visit" in k]
    assert len(waiting) == 3 and min(waiting) > timedelta(days=3000)


def _at(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


def _late_case(rest: httpx.Client, deploy: Any, breach: dict[str, Any]) -> tuple[str, str]:
    """Issue 516: `title_check` in a lane beside `land_survey`, after `gather` and before `sign`,
    with another department's `draw` open, and its deadline just passed. (business key, main id)."""
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 8
    bd, legal = data["flows"][0]["stages"]
    title = {
        "id": "title_check",
        "name": "Title check",
        "performer": legal1,
        "outcomes": [
            {"id": "clear", "label": "Clear"},
            {"id": "failed", "label": "Failed", "to": "@reject"},
        ],
        "sla": {
            "due": "P1D",
            "escalate": [
                {"after": "PT0S", "to": "performer", "action": "notify"},
                {"after": "P2D", "to": {"department": "legal", "level": 2}, "action": "reassign"},
            ],
            "on_breach": {"after": "P30D", **breach},
        },
    }

    def step(key: str) -> dict[str, Any]:
        return {"id": key, "name": key, "performer": legal1}

    legal["tasks"] = [
        step("gather"),
        {"key": "checks", "lanes": [[title], [step("land_survey")]]},
        step("sign"),
    ]
    design = {"key": "design", "name": "Design", "after": ["bd"], "department": "legal"}
    after = {"key": "open", "name": "Open", "after": ["legal", "design"], "department": "legal"}
    data["flows"][0]["stages"] = [
        bd,
        legal,
        design | {"tasks": [step("draw")]},
        after | {"tasks": [step("open_store")]},
    ]
    if breach["do"] == "send_back":  # not out of a lane
        legal["tasks"] = [step("gather"), title, step("sign")]
    release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "deadline-test")
    business_key, main_id = _clean_case(rest, release, [])
    complete(rest, business_key, "bd_task")
    complete(rest, business_key, "gather")
    eventually(lambda: "draw" in _open_keys(rest, business_key))
    return business_key, main_id


@pytest.mark.parametrize(
    ("breach", "status", "left"),
    [
        # criterion 2: the case is rejected and every other step, of any department, closes
        ({"do": "reject_case", "reason": "No reply"}, "rejected:legal", []),
        ({"do": "outcome", "outcome": "failed"}, "rejected:legal", []),
        ({"do": "close_case"}, "closed:legal", []),
        ({"do": "outcome", "outcome": "clear"}, "open", ["draw", "land_survey"]),
        ({"do": "end_stage"}, "open", ["draw"]),
        ({"do": "send_back", "to": "gather"}, "open", ["draw", "gather"]),
    ],
    ids=["reject_case", "reject_button", "close_case", "button", "end_stage", "send_back"],
)
def test_what_a_missed_deadline_does_to_the_case(rest, deploy, breach, status, left) -> None:
    business_key, main_id = _late_case(rest, deploy, breach)
    run_timers(rest, "title_check", business_key, "timer-transition")
    found = eventually(lambda: _open_keys(rest, business_key), lambda k: k == left)
    assert found == left
    assert main_variable(rest, main_id, "case_status") == [status]
    running = rest.get("/process-instance", params={"businessKey": business_key}).json()
    assert bool(running) == (status == "open")
    if breach["do"] == "outcome":  # a later rule reads the button as if a person pressed it
        read = rest.get(
            "/history/variable-instance", params={"variableName": "title_check_outcome"}
        ).json()
        assert breach["outcome"] in [v["value"] for v in read]


def test_a_missed_deadline_hands_the_step_to_the_next_level_only(rest, deploy) -> None:
    """Issue 516, criterion 3, on the engine; the notify before it is no timer of its own."""
    business_key, _ = _late_case(rest, deploy, {"do": "reject_case"})
    found = rest.get(
        "/task",
        params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "title_check"},
    ).json()[0]
    held = rest.post(f"/task/{found['id']}/assignee", json={"userId": "ravi"})
    assert held.status_code == 204, held.text
    run_timers(rest, "title_check", business_key, "timer-task-listener")
    assert rest.get(f"/task/{found['id']}").json()["assignee"] is None
    assert _links(rest, found["id"]) == {(None, "legal__L2")}
    assert "title_check" in _open_keys(rest, business_key)


def test_each_approval_step_escalates_to_its_own_target(rest, deploy) -> None:
    """Issue 519: Business admin -> Legal L3, a different time and target each; Legal has no level
    above, so its `next_level` is the CFO."""
    from .test_role_approver import own_deadlines

    release = compile(doc(own_deadlines()), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "own-deadline-test")
    business_key, _ = _clean_case(rest, release, [])
    complete(rest, business_key, "bd_task")
    late = {"bd_L2": 3, "role_business_admin": 1, "legal_L3": 5}
    for key, days in late.items():
        aid = f"bd_task__appr_{key}"
        found = _step(rest, business_key, aid)
        open_for = _at(found["due"]) - _at(found["created"])
        assert abs(open_for - timedelta(days=days)) < timedelta(seconds=5), key
        if key == "role_business_admin":
            assert _links(rest, found["id"]) == {(None, "role__business_admin")}
            run_timers(rest, aid, business_key, "timer-task-listener")
            assert _links(rest, found["id"]) == {(None, "bd__L2")}
        if key == "legal_L3":
            assert _links(rest, found["id"]) == {(None, "legal__L3")}
            jobs = rest.get("/job", params={"processInstanceId": found["processInstanceId"]}).json()
            opened = _at(found["created"]) - timedelta(hours=1)  # whole days, a moment apart or not
            assert sorted((_at(j["dueDate"]) - opened).days for j in jobs) == [7, 14]
            run_timers(rest, aid, business_key, "timer-task-listener")
            assert _links(rest, found["id"]) == {(None, "legal__L3"), (None, "role__cfo")}
            run_timers(rest, aid, business_key, "timer-transition")  # its own breach: rejected
            assert aid not in _open_keys(rest, business_key)
            break
        complete(rest, business_key, aid, **{f"{aid}_outcome": "approve"})
