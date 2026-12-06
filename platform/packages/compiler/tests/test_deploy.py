"""Deploy compiled releases to compose `operaton-pilot` and run cases (#19, `-m integration`).

Uses the service account and port overrides of docker-compose.yml, like infra/operaton/tests.
"""

import copy
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from zm_compiler import Release, compile

from .conftest import TWO_STAGE, doc, template, two_tracks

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


def test_case_status_rejected_in_legal_and_completed(rest, deploy) -> None:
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
    complete(rest, business_key, "legal_prep")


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
    from zm_schema.conditions import engine_value
    from zm_schema.models import Condition

    vectors = json.loads(
        (Path(__file__).parents[2] / "schema/tests/condition_vectors.json").read_text()
    )
    types = {k: f["type"] for k, f in vectors["fields"].items()}
    names = [*types, "initiator_groups", *(f"{t}_outcome" for t in vectors["outcomes"])]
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


def test_decisions_and_lanes_run_on_the_engine(rest, deploy) -> None:
    """#215: a `first` decision takes its branch or goes on; an `all` one opens every branch
    that holds, else otherwise; lanes with an approval and a rework loop join before the next
    step."""
    legal = {"department": "legal", "level": 1}
    big = {"field": "site_name", "op": "eq", "value": "Big"}

    def step(task_id: str, **more: Any) -> dict[str, Any]:
        return {"id": task_id, "name": task_id.title(), "performer": legal, **more}

    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 4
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
