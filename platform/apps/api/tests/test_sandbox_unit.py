"""The sandbox engine (#226) against mocked engine-rest: a deployment never outlives its call, a
refusal comes back as the engine's messages, and a flow reads in plain words."""

import asyncio

import pytest
import respx

from zm_api import publish, sandbox
from zm_api.errors import BadRequest
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import migrate

from .test_operaton_client import PARSE_REFUSAL
from .test_publish_unit import matrix_retail

BASE = "http://sandbox.test:8080/engine-rest"
run = asyncio.run


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_OPERATON_URL", BASE)
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv("SANDBOX_OPERATON_PASSWORD", "pw")


def release():  # noqa: ANN201
    return compile(migrate(matrix_retail()), "pilot")


def test_no_sandbox_means_no_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_OPERATON_URL", raising=False)
    assert sandbox.client() is None
    assert run(sandbox.check_release("pilot", release())) == []


@respx.mock
def test_a_release_the_engine_takes_is_deployed_then_deleted(engine: None) -> None:
    deploy = respx.post(f"{BASE}/deployment/create").respond(200, json={"id": "d-1"})
    delete = respx.delete(f"{BASE}/deployment/d-1").respond(204)
    assert run(sandbox.check_release("pilot", release())) == []
    assert b"sandbox-pilot-" in deploy.calls.last.request.content
    assert delete.calls.last.request.url.params["cascade"] == "true"


@respx.mock
def test_a_refusal_lists_the_engines_messages_and_leaves_nothing(engine: None) -> None:
    respx.post(f"{BASE}/deployment/create").respond(400, json=PARSE_REFUSAL)
    delete = respx.delete(url__startswith=f"{BASE}/deployment/").respond(204)
    found = run(sandbox.check_release("pilot", release()))
    assert found == publish.engine_messages(PARSE_REFUSAL["details"]) and found
    assert not delete.called  # a refused deploy persists nothing


@respx.mock
def test_the_deployment_goes_even_when_the_call_fails() -> None:
    respx.post(f"{BASE}/deployment/create").respond(200, json={"id": "d-2"})
    delete = respx.delete(f"{BASE}/deployment/d-2").respond(204)
    op = OperatonClient(BASE, auth=("u", "p"), client="sandbox")

    async def boom() -> None:
        async with sandbox.deployed(op, "pilot", release()):
            raise BadRequest("the script failed")

    with pytest.raises(BadRequest, match="the script failed"):
        run(boom())
    assert delete.called


def test_a_bad_duration_is_refused() -> None:
    assert sandbox._duration("P2DT4H").total_seconds() == 52 * 3600
    for bad in ("2 days", "P", "PT"):
        with pytest.raises(BadRequest, match="duration"):
            sandbox._duration(bad)


def test_explain_reads_decisions_lanes_and_approvals() -> None:
    fields = {"amount": {"label": "Amount"}}
    names = {"bd": "Business development"}
    who = {"department": "bd", "level": 2}
    step = {"id": "t", "name": "Check", "performer": who}
    decision = {
        "key": "size",
        "name": "By size",
        "mode": "first",
        "branches": [
            {
                "label": "Big",
                "when": {"field": "amount", "op": "gt", "value": 10},
                "steps": [{**step, "approval": {"chain": [{"relative": "initiator", "up": 1}]}}],
            }
        ],
        "otherwise": [],
    }
    lanes = {"key": "both", "lanes": [[step], [{**step, "name": "Sign"}]]}
    assert sandbox._items([decision, lanes], fields, names, "") == [
        "- By size (the first that holds):",
        "  - Big, if Amount is more than 10:",
        "    - Check: Business development L2",
        "      then approved by: 1 level above the initiator; not by whoever submitted it",
        "  - Otherwise: go on",
        "- At once, then wait for all:",
        "  - Lane 1:",
        "    - Check: Business development L2",
        "  - Lane 2:",
        "    - Sign: Business development L2",
    ]
    rule = {"initiator_at_least": {"department": "bd", "level": 2}}
    assert sandbox.rule_words(rule, fields, names) == (
        "the initiator is at least Business development L2"
    )


def test_explain_reads_run_if_and_on_reject() -> None:
    """Issue 216: a stage's run_if on its heading; what a reject does, after its approvers."""
    who = {"department": "bd", "level": 1}
    approval = {"chain": [{"approver": who}], "allow_self": True, "on_reject": "end_stage"}
    flow = {
        "key": "f",
        "name": "Vendors",
        "start": {"performers": [who]},
        "stages": [
            {
                "key": "kyc",
                "name": "KYC",
                "department": "bd",
                "tasks": [{"id": "k", "name": "Check", "performer": who, "approval": approval}],
            },
            {
                "key": "fin",
                "name": "Finance",
                "department": "bd",
                "after": ["kyc"],
                "run_if": {"stage": "kyc", "is": "completed"},
                "tasks": [{"id": "f", "name": "Set up", "performer": who}],
            },
        ],
    }
    wf = {"flows": [flow], "org": {"departments": [{"key": "bd", "name": "BD"}]}}
    text = sandbox.explain(wf, "f")
    assert "then approved by: BD L1; a reject ends only this stage" in text
    assert "Stage Finance (BD), after kyc, only if stage kyc was completed (else skipped):" in text
    approval["on_reject"] = {"to": "k"}
    assert "; a reject sends it back to k" in sandbox.explain(wf, "f")


class FakeEngine:
    """Just enough engine for `simulate`: bd_review_draft is open, completing it opens
    bd_site_details; one stage start waits as a job, one timer is due."""

    def __init__(self) -> None:
        self.open = [{"id": "t1", "taskDefinitionKey": "bd_review_draft", "name": "Review"}]
        self.jobs_left = [{"id": "j1"}]
        self.timers = [{"id": "j2", "activityId": "reminder"}]
        self.completed: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.started: dict = {}

    async def deploy(self, name, files, *, source):  # noqa: ANN001, ANN201
        return {"id": "d-1"}

    async def delete_deployment(self, deployment_id):  # noqa: ANN001, ANN201
        self.deleted.append(deployment_id)

    async def definitions_in(self, deployment_id):  # noqa: ANN001, ANN201
        return [{"id": "def-main"}]

    async def definition_in(self, deployment_id, key):  # noqa: ANN001, ANN201
        return {"id": "def-main"}

    async def start(self, definition_id, *, business_key, values):  # noqa: ANN001, ANN201
        self.started = {"key": business_key, **values}
        return {"id": "pi-1"}

    async def jobs(self, query):  # noqa: ANN001, ANN201
        if query.get("timers"):
            found, self.timers = self.timers, []
            return found
        found, self.jobs_left = self.jobs_left, []
        return found

    async def execute_job(self, job_id):  # noqa: ANN001, ANN201
        return None

    async def all_tasks(self, query):  # noqa: ANN001, ANN201
        return list(self.open)

    async def identity_links(self, task_id):  # noqa: ANN001, ANN201
        return [{"groupId": "bd__L2", "type": "candidate"}]

    async def complete(self, task_id, values):  # noqa: ANN001, ANN201
        self.completed.append((task_id, dict(values)))
        self.open = [{"id": "t2", "taskDefinitionKey": "bd_site_details", "name": "Details"}]

    async def history_variables(self, ids, names):  # noqa: ANN001, ANN201
        return [
            {"name": "case_status", "value": "open"},
            {"name": "m_bd_qualification", "value": "in progress"},
        ]  # noqa: E501

    async def history_instances(self, key):  # noqa: ANN001, ANN201
        return [{"id": "pi-1"}]

    async def history_activities(self, instance_id, kind):  # noqa: ANN001, ANN201
        if kind != "userTask":
            return []
        a2 = {"id": "a2", "activityId": "x2", "activityName": "Details", "startTime": "2"}
        a1 = {"id": "a1", "activityId": "x1", "activityName": "Review", "startTime": "1"}
        return [a2, a1]


def test_simulate_walks_the_script_and_deletes_the_deployment() -> None:
    draft = matrix_retail()
    workflow = migrate(draft).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()
    script = sandbox.Script(
        start={},
        initiator_groups=["bd__L1"],
        steps=[
            sandbox.ScriptStep(
                task="bd_review_draft", values={}, outcome=None, auto=False, advance=None
            ),
            sandbox.ScriptStep(task=None, values={}, outcome=None, auto=False, advance="P2D"),
        ],
    )
    trace = run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", script))  # type: ignore[arg-type]
    assert [(s.task, s.groups, s.outcome) for s in trace.steps] == [
        ("bd_review_draft", ["bd__L2"], sandbox._first_outcome(workflow, "bd_review_draft"))
    ]
    assert fake.completed[0][1]["bd_review_draft_outcome"] == trace.steps[0].outcome
    assert [t.task for t in trace.open_tasks] == ["bd_site_details"]
    assert trace.timers == ["reminder"] and trace.path == ["Review", "Details"]
    assert trace.case_status == "open" and trace.stages == {"bd_qualification": "in progress"}
    assert fake.started["initiator"] == sandbox.INITIATOR and fake.started["key"].startswith("SIM-")
    assert fake.deleted == ["d-1"]


def test_simulate_names_what_is_open_when_the_script_is_wrong() -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()
    wrong = sandbox.ScriptStep(task="nope", values={}, outcome=None, auto=False, advance=None)
    script = sandbox.Script(start={}, initiator_groups=[], steps=[wrong])
    with pytest.raises(BadRequest, match="'nope' isn't open .*bd_review_draft"):
        run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", script))  # type: ignore[arg-type]
    assert fake.deleted == ["d-1"]
    with pytest.raises(BadRequest, match="No flow"):
        run(sandbox.simulate(fake, "pilot", workflow, release(), "nope", script))  # type: ignore[arg-type]


def test_auto_runs_every_open_task_on_its_first_button() -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()

    async def complete(task_id, values):  # noqa: ANN001, ANN202
        fake.completed.append((task_id, dict(values)))
        fake.open = []  # the case is done after one

    fake.complete = complete  # type: ignore[method-assign]
    auto = sandbox.ScriptStep(task=None, values={}, outcome=None, auto=True, advance=None)
    script = sandbox.Script(start={}, initiator_groups=[], steps=[auto])
    trace = run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", script))  # type: ignore[arg-type]
    assert [s.task for s in trace.steps] == ["bd_review_draft"] and trace.open_tasks == []
