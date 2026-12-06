"""Deploy compiled releases to compose `operaton-pilot` and run cases (#19, `-m integration`).

Uses the service account and port overrides of docker-compose.yml, like infra/operaton/tests.
"""

import copy
import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from zm_compiler import Release, compile

from .conftest import TWO_STAGE, doc, template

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
        tasks = rest.get(
            "/task",
            params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": task_key},
        ).json()
        assert len(tasks) == 1, (task_key, tasks)
        done = rest.post(f"/task/{tasks[0]['id']}/complete", json={"variables": variables})
        assert done.status_code == 204, done.text
    status = rest.get(
        "/history/variable-instance",
        params={"processInstanceId": main_id, "variableName": "case_status"},
    ).json()
    assert len(status) == 1, status
    return status[0]["value"]


def test_case_status_rejected_in_legal_and_completed(rest, deploy) -> None:
    release = compile(doc(TWO_STAGE), f"t{uuid.uuid4().hex[:6]}")
    deploy(release, "case-status-test")
    assert run_case(rest, release, "reject") == "closed:legal"
    assert run_case(rest, release, "approve") == "completed"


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
    found = rest.get(
        "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "bd_task"}
    ).json()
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
    after = rest.get(
        "/task",
        params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": "legal_review"},
    ).json()
    assert len(after) == 1  # the case moved on to Legal


def complete(rest: httpx.Client, business_key: str, task_key: str, **values: str) -> None:
    tasks = rest.get(
        "/task", params={"processInstanceBusinessKey": business_key, "taskDefinitionKey": task_key}
    ).json()
    assert len(tasks) == 1, (task_key, tasks)
    variables = {k: {"value": v, "type": "String"} for k, v in values.items()}
    done = rest.post(f"/task/{tasks[0]['id']}/complete", json={"variables": variables})
    assert done.status_code == 204, done.text


def start_every(rest: httpx.Client, release: Release, area: int) -> tuple[str, str]:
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
    assert main_variable(rest, main_id, "stage") == ["Legal \\"]  # the backslash stayed put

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
    lanes = rest.get("/task", params={"processInstanceBusinessKey": business_key}).json()
    assert [t["taskDefinitionKey"] for t in lanes] == ["bd_lane_b"]
    complete(rest, business_key, "bd_lane_b")
    complete(rest, business_key, "bd_peers")
    complete(rest, business_key, "legal_prep")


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


def test_a_case_walks_through_a_shared_subflow(rest, deploy) -> None:
    """Two flows use `kyc`: each case does its own BD step, then the inner steps (the inner
    instances run under the sub-flow's process), then moves on; a close inside it closes the case
    as `closed:<inner stage>`."""
    wf = copy.deepcopy(TWO_STAGE)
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
