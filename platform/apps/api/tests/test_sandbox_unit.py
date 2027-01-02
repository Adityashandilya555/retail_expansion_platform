"""The sandbox engine (#226) against mocked engine-rest: a deployment never outlives its call, a
refusal comes back as the engine's messages, and a flow reads in plain words."""

import asyncio
import copy
import json
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest
import respx

from zm_api import cli, publish, sandbox
from zm_api.errors import BadRequest, ServiceUnavailable
from zm_api.operaton import OperatonClient, OperatonError
from zm_compiler import compile, event_message
from zm_schema import migrate
from zm_schema.paths import Run, paths
from zm_schema.semantics import broadcast_message

from .test_auto_move_unit import Recording
from .test_operaton_client import PARSE_REFUSAL
from .test_org_moves_unit import publishing  # noqa: F401 - the fixture
from .test_publish_unit import matrix_retail

RULES = Path(__file__).parents[3] / "packages" / "schema" / "tests" / "valid" / "rule_tables.json"

BASE = "http://sandbox.test:8080/engine-rest"
run = asyncio.run


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_OPERATON_URL", BASE)
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv("SANDBOX_OPERATON_PASSWORD", "pw")
    monkeypatch.setattr(sandbox, "_said", None)


def release():  # noqa: ANN201
    return compile(migrate(matrix_retail()), "pilot")


def test_no_sandbox_is_said_never_taken_for_a_passed_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_OPERATON_URL", raising=False)
    assert sandbox.client() is None
    with pytest.raises(sandbox.Unavailable, match="isn't set up"):
        run(sandbox.check_release("pilot", release()))
    assert run(sandbox.unavailable()) == sandbox.UNSET


@respx.mock
def test_a_release_the_engine_takes_is_deployed_then_deleted(engine: None) -> None:
    respx.get(f"{BASE}/deployment").respond(200, json=[])
    deploy = respx.post(f"{BASE}/deployment/create").respond(200, json={"id": "d-1"})
    delete = respx.delete(f"{BASE}/deployment/d-1").respond(204)
    assert run(sandbox.check_release("pilot", release())) == []
    assert b"sandbox-pilot-" in deploy.calls.last.request.content
    assert delete.calls.last.request.url.params["cascade"] == "true"


@respx.mock
def test_a_refusal_lists_the_engines_messages_and_leaves_nothing(engine: None) -> None:
    respx.get(f"{BASE}/deployment").respond(200, json=[])
    respx.post(f"{BASE}/deployment/create").respond(400, json=PARSE_REFUSAL)
    delete = respx.delete(url__startswith=f"{BASE}/deployment/").respond(204)
    found = run(sandbox.check_release("pilot", release()))
    assert found == publish.engine_messages(PARSE_REFUSAL["details"]) and found
    assert not delete.called  # a refused deploy persists nothing


@respx.mock
def test_the_deployment_goes_even_when_the_call_fails() -> None:
    respx.get(f"{BASE}/deployment").respond(200, json=[])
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
    total = {"sum": "amount", "op": "gt", "value": 10}
    assert sandbox.rule_words(total, fields) == "the total of Amount is more than 10"
    rows = {"count": "amount", "op": "lt", "value": 3}
    assert sandbox.rule_words(rows, fields) == "the number of rows in Amount is less than 3"


def test_explain_reads_a_for_each_its_order_and_its_early_stop() -> None:
    """Issues 218 and 262."""
    fields = {"stores": {"label": "Stores"}, "site_ok": {"label": "Site OK"}}
    step = {"id": "t", "name": "Visit", "performer": {"department": "bd", "level": 1}}
    each = {"key": "e", "for_each": "stores", "steps": [step]}
    in_order = {**each, "order": "sequential", "until": {"field": "site_ok", "op": "is_true"}}
    at_once = {**each, "until": in_order["until"]}  # refused by semantics, still read plainly
    assert sandbox._items([each, in_order, at_once], fields, {}, "") == [
        "- For each item of Stores, at once, then wait for all:",
        "  - Visit: bd L1",
        "- For each item of Stores, one at a time, in order, stopping once Site OK is ticked:",
        "  - Visit: bd L1",
        "- For each item of Stores, at once, until Site OK is ticked (the items still open end):",
        "  - Visit: bd L1",
    ]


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
    assert "Stage Finance (BD), only if stage kyc was completed (else skipped):" in text
    assert "\n  Finance starts when KYC is over, however it ends.\n" in text  # before v9
    late = copy.deepcopy(wf)  # issue 483: a rule that doesn't hold follows if_not_met
    late["flows"][0]["stages"][1]["if_not_met"] = "wait"
    assert "was completed (else skipped)" not in sandbox.explain(late, "f")
    approval["on_reject"] = {"to": "k"}
    assert "; a reject sends it back to Check" in sandbox.explain(wf, "f")  # named
    # issue 218: an N-of-M step; a stored draft may lack its count (no KeyError)
    approval["chain"] = [{"approver": who, "mode": "at_least", "of": 3, "k": 2}]
    assert "BD L1 (2 of 3, each a different person)" in sandbox.explain(wf, "f")
    approval["chain"] = [{"approver": who, "mode": "at_least", "of": 3}]
    assert "(? of 3, each a different person) (its count is missing)" in sandbox.explain(wf, "f")
    flow["stages"][1]["tasks"][0] |= {"holds_stage": False, "at_stage_end": "move_to_case"}
    beside = "doesn't hold the stage: the case completes only once it is done"  # issue 507
    assert beside in sandbox.explain(wf, "f")
    flow["stages"][1]["tasks"][0]["not_done_by"] = ["k"]  # issue 504
    assert "\n    not by whoever did Check\n" in sandbox.explain(wf, "f")


def test_explain_reads_a_stages_cleanup() -> None:
    """Issue 247: the steps that undo a stage's work if the case closes after it."""
    who = {"department": "bd", "level": 1}
    refund = {"id": "refund", "name": "Refund deposit", "performer": who}
    stage = {"key": "loi", "name": "LOI", "department": "bd", "cleanup": [refund]}
    stage["tasks"] = [{"id": "sign", "name": "Sign", "performer": who}]
    flow = {"key": "f", "name": "Sites", "start": {"performers": [who]}, "stages": [stage]}
    wf = {"flows": [flow], "org": {"departments": [{"key": "bd", "name": "BD"}]}}
    text = sandbox.explain(wf, "f")
    assert (
        "  If the case closes or is withdrawn after this stage, first clean up:\n"
        "    - Refund deposit: BD L1"
    ) in text
    refund["undoes"] = "sign"  # issue 525
    assert "      only once 'Sign' was done, even before the stage ends" in sandbox.explain(wf, "f")


class FakeEngine:
    """Just enough engine for `simulate`: bd_review_draft is open, completing it opens
    bd_site_details; one stage start waits as a job, one timer is due."""

    def __init__(self) -> None:
        self.open = [
            {
                "id": "t1",
                "processInstanceId": "pi-stage",
                "taskDefinitionKey": "bd_review_draft",
                "name": "Review",
            }
        ]
        self.jobs_left = [{"id": "j1"}]
        self.timers = [{"id": "j2", "activityId": "reminder"}]
        self.completed: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.started: dict = {}

    async def deployments_before(self, source, before):  # noqa: ANN001, ANN201
        return []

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
        self.open = [
            {
                "id": "t2",
                "processInstanceId": "pi-stage",
                "taskDefinitionKey": "bd_site_details",
                "name": "Details",
            }
        ]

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


# --- a connector's step (#245): the script answers for the other system --------------------------

ERP = {
    "id": "create_vendor",
    "name": "Create vendor",
    "integration": {
        "connector": "http_post",
        "connection": "erp",
        "inputs": {"name": {"field": "site_name"}},
        "outputs": {"code": "vendor_code"},
        "on_error": {"to": "fix"},
    },
}
CONNECTED = {
    "flows": [
        {
            "key": "f",
            "stages": [
                {
                    "key": "s",
                    "department": "d",
                    "name": "S",
                    "tasks": [
                        ERP,
                        {"id": "fix", "name": "Fix it", "performer": {"initiator": True}},
                    ],
                }
            ],
        }
    ],
    "fields": {
        "site_name": {"type": "text", "label": "Site name"},
        "vendor_code": {"type": "text", "label": "Vendor code"},
    },
}


class ErpEngine(FakeEngine):
    """Only the connector's step is open; answering it ends the case."""

    def __init__(self) -> None:
        super().__init__()
        self.open = []
        self.waiting = [
            {
                "id": "x1",
                "processInstanceId": "pi-stage",
                "activityId": "create_vendor",
                "topicName": "zm.http_post",
            }
        ]
        self.answers: list[tuple] = []

    async def fetch_and_lock(self, worker, topics, lock_ms, n, business_key=None):  # noqa: ANN001, ANN201
        assert topics == ["zm.http_post"] and business_key.startswith("SIM-")
        return list(self.waiting)

    async def complete_external(self, task_id, worker, values):  # noqa: ANN001, ANN201
        self.waiting = []
        self.answers.append(("done", values))

    async def external_bpmn_error(self, task_id, worker, code, message):  # noqa: ANN001, ANN201
        self.waiting = []
        self.answers.append(("refused", code))


def connected(step: dict, workflow: dict = CONNECTED) -> tuple[sandbox.Trace, list[tuple]]:
    fake = ErpEngine()
    compiled = SimpleNamespace(
        process_keys={"f": "zm_t__f"}, routing_vars={"create_vendor": ["vendor_code"]}
    )
    script = sandbox.Script(
        start={}, initiator_groups=["d__L1"], steps=[sandbox.ScriptStep.model_validate(step)]
    )

    @asynccontextmanager
    async def deployed(*_: object):  # noqa: ANN202
        yield {"id": "d-1"}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sandbox, "deployed", deployed)
        trace = run(sandbox.simulate(fake, "t", workflow, compiled, "f", script))  # type: ignore[arg-type]
    return trace, fake.answers


def test_a_script_answers_a_connectors_step_as_the_other_system() -> None:
    trace, answers = connected({"task": "create_vendor", "values": {"vendor_code": "V1"}})
    assert answers == [("done", {"vendor_code": "V1"})]
    assert [(s.name, s.groups, s.outcome) for s in trace.steps] == [("Create vendor", [], None)]
    assert connected({"auto": True})[1] == [("done", {})]
    refused = connected({"task": "create_vendor", "outcome": "refused"})[1]
    assert refused == [("refused", "ZM_http_post_FAILED")]
    still = connected({"advance": "P1D"})[0]
    assert [t.task for t in still.open_tasks] == ["create_vendor"]


def test_only_a_step_with_on_error_can_be_refused() -> None:
    for outcome, workflow in (("approve", CONNECTED), ("refused", copy.deepcopy(CONNECTED))):
        if outcome == "refused":
            del workflow["flows"][0]["stages"][0]["tasks"][0]["integration"]["on_error"]
        with pytest.raises(BadRequest, match="connector's step"):
            connected({"task": "create_vendor", "outcome": outcome}, workflow)


def test_explain_says_what_a_connector_does() -> None:
    items = sandbox._items(
        CONNECTED["flows"][0]["stages"][0]["tasks"][:1],  # type: ignore[index]
        CONNECTED["fields"],  # type: ignore[arg-type]
        {},
        "",
        {"fix": "Fix it"},
    )
    assert items == [
        "- Create vendor: sends data to erp from Site name and fills Vendor code; if it is"
        " refused, goes to Fix it"
    ]


# --- a sandbox that can't check (issue 531) ------------------------------------------------------


@respx.mock
@pytest.mark.parametrize(
    "answer",
    [
        {"side_effect": httpx.ConnectError("down")},
        {"side_effect": httpx.ReadTimeout("slow")},
        {"return_value": httpx.Response(401, json={"type": "X", "message": "no"})},
        {"return_value": httpx.Response(404)},
    ],
    ids=["down", "slow", "bad credentials", "no engine at the URL"],
)
def test_a_sandbox_that_cant_answer_is_said_so(engine: None, answer: dict[str, Any]) -> None:
    respx.get(f"{BASE}/deployment").mock(**answer)
    respx.get(f"{BASE}/deployment/count").mock(**answer)
    respx.post(f"{BASE}/deployment/create").mock(**answer)
    with pytest.raises(sandbox.Unavailable, match="isn't answering"):
        run(sandbox.check_release("pilot", release()))
    assert run(sandbox.unavailable()) == sandbox.DOWN


@pytest.mark.parametrize("name", ["URL", "USER", "PASSWORD"])
def test_a_half_set_sandbox_is_not_set_up(
    engine: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    monkeypatch.delenv(f"SANDBOX_OPERATON_{name}")
    assert run(sandbox.unavailable()) == sandbox.UNSET
    assert f"SANDBOX_OPERATON_{name} isn't set" in caplog.text


def test_the_cli_refuses_a_blank_reason(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["drafts", "publish", "--client", "pilot", "--without-sandbox", "  "])
    assert "invalid reason value" in capsys.readouterr().err
    assert cli.reason(" Launch is today ") == "Launch is today"


@respx.mock
def test_a_sandbox_that_answers_is_available(engine: None) -> None:
    count = respx.get(f"{BASE}/deployment/count").respond(200, json={"count": 0})
    assert run(sandbox.unavailable()) is None
    assert count.calls.last.request.headers["authorization"]  # /engine answers without signing in
    assert run(sandbox.unavailable()) is None and count.call_count == 1  # it holds for a while


def test_the_publish_path_uses_a_short_timeout(engine: None) -> None:
    quick, slow = sandbox.client(sandbox.PUBLISH_TIMEOUT), sandbox.client()
    assert quick is not None and slow is not None
    assert (quick.http.timeout.read, slow.http.timeout.read) == (10.0, 30.0)
    run(quick.aclose())
    run(slow.aclose())


REASON = "Railway is down and the fix can't wait"


@pytest.mark.parametrize(
    ("stage", "reason", "logged"),
    [("live", REASON, REASON), ("rehearsal", None, sandbox.DOWN), ("rehearsal", REASON, REASON)],
)
def test_publish_goes_on_unchecked_in_rehearsal_or_with_a_reason_and_logs_it(
    publishing: dict[str, Any],  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    reason: str | None,
    logged: str,
) -> None:
    monkeypatch.setattr(sandbox, "check_release", out_of_reach)
    publishing["ctx"].client.stage = stage
    platform = Recording()
    done = run(publish.publish(publishing["ctx"], platform, None, without_sandbox=reason))  # type: ignore[arg-type]
    assert done.created and any("engine check was skipped" in w for w in done.warnings)
    [row] = [p for sql, p in platform.sql if "insert into platform.releases" in sql]
    assert row["skipped"] == logged


@pytest.mark.parametrize("stage", ["live", "releasing"])
def test_publish_waits_for_the_engine_check_on_a_live_client(
    publishing: dict[str, Any],  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    async def never(*_: Any, **__: Any) -> None:
        raise AssertionError("the client's engine was touched")

    monkeypatch.setattr(sandbox, "check_release", out_of_reach)
    monkeypatch.setattr(publish, "_ensure_groups", never)
    publishing["ctx"].client.stage = stage
    platform = Recording()
    with pytest.raises(ServiceUnavailable, match="isn't answering.*give a reason") as refused:
        run(publish.publish(publishing["ctx"], platform, None))  # type: ignore[arg-type]
    assert refused.value.code == "no_engine_check" and platform.sql == []


def test_a_reason_is_not_logged_when_the_check_ran(publishing: dict[str, Any]) -> None:  # noqa: F811
    platform = Recording()
    done = run(publish.publish(publishing["ctx"], platform, None, without_sandbox=REASON))  # type: ignore[arg-type]
    [row] = [p for sql, p in platform.sql if "insert into platform.releases" in sql]
    assert row["skipped"] is None and not any("engine check" in w for w in done.warnings)


async def out_of_reach(*_: Any, **__: Any) -> Any:
    raise sandbox.Unavailable(sandbox.DOWN)


@respx.mock
def test_each_call_first_deletes_old_sandbox_deployments(engine: None) -> None:
    listed = respx.get(f"{BASE}/deployment").respond(200, json=[{"id": "old-1"}, {"id": "old-2"}])
    gone = [respx.delete(f"{BASE}/deployment/{i}").respond(204) for i in ("old-1", "old-2")]
    respx.post(f"{BASE}/deployment/create").respond(200, json={"id": "d-1"})
    own = respx.delete(f"{BASE}/deployment/d-1").respond(204)
    assert run(sandbox.check_release("pilot", release())) == []
    params = listed.calls.last.request.url.params
    assert params["source"] == "zm-sandbox"
    before = datetime.strptime(params["before"], "%Y-%m-%dT%H:%M:%S.000%z")
    age = datetime.now(UTC) - before
    assert timedelta(minutes=14, seconds=50) < age < timedelta(minutes=15, seconds=10)
    assert all(g.calls.last.request.url.params["cascade"] == "true" for g in gone)
    assert own.called


@respx.mock
def test_a_failed_sweep_only_logs(engine: None, caplog: pytest.LogCaptureFixture) -> None:
    respx.get(f"{BASE}/deployment").respond(500, json={"type": "X", "message": "boom"})
    respx.post(f"{BASE}/deployment/create").respond(200, json={"id": "d-1"})
    respx.delete(f"{BASE}/deployment/d-1").respond(204)
    with caplog.at_level("WARNING"):
        assert run(sandbox.check_release("pilot", release())) == []
    assert "couldn't clear old deployments" in caplog.text
    # and a delete that fails midway is no worse
    respx.get(f"{BASE}/deployment").respond(200, json=[{"id": "old-1"}])
    respx.delete(f"{BASE}/deployment/old-1").respond(500, json={"type": "X", "message": "boom"})
    assert run(sandbox.check_release("pilot", release())) == []


# --- simulate: engine errors, offsets, limits ----------------------------------------------------


def one_step_script() -> sandbox.Script:
    return sandbox.Script(start={}, initiator_groups=[], steps=[step_of("bd_review_draft")])


def step_of(task: str) -> sandbox.ScriptStep:
    return sandbox.ScriptStep(task=task)


def test_an_engine_failure_in_a_step_comes_back_with_its_message_and_number() -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()

    async def complete(task_id, values):  # noqa: ANN001, ANN202
        error = OperatonError("complete", 400, "ProcessEngineException", None)
        error.upstream_message = "Unknown property used in expression: ${amount > 5}"
        raise error

    fake.complete = complete  # type: ignore[method-assign]
    with pytest.raises(BadRequest, match=r"step 1: Unknown property used in expression") as e:
        run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", one_step_script()))  # type: ignore[arg-type]
    assert e.value.status == 400
    assert fake.deleted == ["d-1"]


def failing(task_id: str, said: str = "No outgoing sequence flow could be selected") -> FakeEngine:
    """An engine that fails on the draft when this step is completed."""
    fake = FakeEngine()
    complete = fake.complete

    async def fails(tid: str, values: Any) -> None:
        if fake.open[0]["taskDefinitionKey"] == task_id:
            error = OperatonError("complete", 500, "ProcessEngineException", None)
            error.upstream_message = said
            raise error
        await complete(tid, values)

    fake.complete = fails  # type: ignore[method-assign]
    return fake


def simulated(fake: FakeEngine, script: sandbox.Script, **forms: Any) -> Any:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    built = replace(
        release(), forms={**dict.fromkeys(release().forms, SimpleNamespace(schema={})), **forms}
    )
    return run(sandbox.simulate(fake, "pilot", workflow, built, "store_launch", script))  # type: ignore[arg-type]


def test_an_engine_failure_says_which_move_broke_and_what_it_got_past() -> None:
    """Issue 697: a broken path, and not one nobody tried."""
    with pytest.raises(sandbox.EngineFailed, match="No outgoing sequence flow") as e:
        simulated(failing("bd_review_draft"), one_step_script())
    assert e.value.step == "bd_review_draft" and e.value.broken["why"].startswith("No outgoing")
    assert e.value.passed[0] == sandbox.RELEASE_MARK and len(e.value.passed) == 2  # and the start
    trace = simulated(FakeEngine(), one_step_script())
    assert e.value.at in trace.passed  # the same move, once it is mended
    assert "passed" not in trace.model_dump()  # the assistant has no use for it


def test_a_script_the_form_refuses_breaks_nothing() -> None:
    """The engine fails on a rule that reads what the script left out: no real case gets there."""
    asks = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
    with pytest.raises(BadRequest, match="The script is wrong, not the draft") as e:
        simulated(
            failing("bd_review_draft"),
            one_step_script(),
            bd_review_draft=SimpleNamespace(schema=asks),
        )
    assert not isinstance(e.value, sandbox.EngineFailed) and "city: Required" in str(e.value)


def test_a_person_named_by_their_place_is_no_wrong_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """The form takes a person's id; a script has only their place to give (issue 498)."""
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    who = {"type": "object", "properties": {"buyer": {"type": "string", "format": "uuid"}}}
    built = replace(release(), forms={"a": SimpleNamespace(schema=who)})
    monkeypatch.setattr(sandbox, "person_inputs", lambda _: {"buyer"})
    case = sandbox._Case(FakeEngine(), workflow, built, "k", "m", "store_launch")  # type: ignore[arg-type]
    case.fills("a", {"buyer": {"department": "finance", "level": 3}}, {})
    assert case.wrong() is None
    case.fills("a", {"buyer": 7}, {})
    assert "buyer" in (case.wrong() or "")


def test_an_answer_over_an_earlier_forms_limit_is_the_scripts_fault() -> None:
    """The real form refuses a cost above the budget of the step before, or one an event gave."""
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    shapes = {
        k: {"properties": {f: {"type": "number"}}} for k, f in (("a", "budget"), ("b", "cost"))
    }
    built = replace(release(), forms={k: SimpleNamespace(schema=v) for k, v in shapes.items()})
    asked: list[dict[str, Any]] = []

    def errors(_schema: Any, _values: Any, given: Any = None) -> list[dict[str, str]]:
        asked.append(dict(given))
        return []

    case = sandbox._Case(FakeEngine(), workflow, built, "k", "m", "store_launch")  # type: ignore[arg-type]
    case.fills("a", {"budget": 100}, {})
    case.sent.append(("", {"rent": 5}))  # an event's
    case.fills("b", {"cost": 101}, {})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sandbox, "submission_errors", errors)
        assert case.wrong() is None
    assert asked == [{"budget": 100}, {"budget": 100, "rent": 5, "cost": 101}]


def test_the_same_step_with_other_values_is_another_move() -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    case = sandbox._Case(FakeEngine(), workflow, release(), "k", "m", "store_launch")  # type: ignore[arg-type]
    name = next(n for names in case.release.routing_vars.values() for n in names)

    def mark(values: dict[str, Any], outcome: str | None, before: dict[str, Any] = {}) -> str:  # noqa: B006
        case.known = {}
        case.learns(before)  # an event, or an earlier step
        told = {k: v for k, v in values.items() if k == name}
        case.fills("a", values, told, outcome)
        return case.now[0]

    assert mark({name: 1}, "yes") == mark({name: 1, "a_note_no_rule_reads": "x"}, "yes")
    assert len({mark({name: 1}, "yes"), mark({name: 2}, "yes"), mark({name: 1}, "no")}) == 3
    # what an event said counts, and a field emptied is as one never filled
    assert mark({}, "yes", {"amount": 5}) != mark({}, "yes", {"amount": 9})
    assert mark({name: None}, "yes", {name: 1}) == mark({}, "yes") != mark({}, "yes", {name: 1})


def test_a_broken_button_is_the_drafts_fault_when_the_form_asks_for_the_button() -> None:
    """The client app sends the button with the form, so the script's answer is a whole one."""
    asks = {
        "type": "object",
        "properties": {"bd_review_draft_outcome": {"type": "string"}},
        "required": ["bd_review_draft_outcome"],
    }
    press = sandbox.ScriptStep(task="bd_review_draft", outcome="approve")
    script = sandbox.Script(start={}, initiator_groups=[], steps=[press])
    with pytest.raises(sandbox.EngineFailed):
        simulated(failing("bd_review_draft"), script, bd_review_draft=SimpleNamespace(schema=asks))


def test_a_job_that_fails_twice_is_the_drafts_fault_and_a_lost_race_isnt() -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)

    class Jobs(FakeEngine):
        def __init__(self, error: OperatonError, left: int) -> None:
            super().__init__()
            self.error, self.left = error, left

        async def jobs(self, _query: Any) -> list[dict[str, Any]]:
            return [{"id": "j"}] if self.left > 0 else []

        async def execute_job(self, _id: str) -> None:
            self.left -= 1
            raise self.error

    def settle(error: OperatonError, left: int) -> None:
        engine = Jobs(error, left)
        case = sandbox._Case(engine, workflow, release(), "k", "m", "store_launch")  # type: ignore[arg-type]
        run(case._continue(["d"]))

    broken = OperatonError("execute_job", 500, "ProcessEngineException", None)
    broken.upstream_message = "Unknown property used in expression"
    with pytest.raises(OperatonError):
        settle(broken, 3)
    lost = OperatonError("execute_job", 500, "OptimisticLockingException", None)
    lost.upstream_message = "updated by another transaction"
    settle(lost, 3)


@pytest.mark.parametrize(
    ("status", "said"), [(None, None), (503, None), (502, "Bad gateway"), (500, None)]
)
def test_a_sandbox_that_doesnt_answer_stays_a_502(status: int | None, said: str | None) -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()

    async def complete(task_id, values):  # noqa: ANN001, ANN202
        error = OperatonError("complete", status, None)
        error.upstream_message = said
        raise error

    fake.complete = complete  # type: ignore[method-assign]
    with pytest.raises(OperatonError):  # never a broken path, which nobody could pass
        run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", one_step_script()))  # type: ignore[arg-type]
    assert fake.deleted == ["d-1"]


def test_advance_keeps_a_running_offset() -> None:
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()
    asked: list[str] = []

    async def jobs(query):  # noqa: ANN001, ANN202
        asked.append(query["dueDates"])
        return []

    fake.jobs = jobs  # type: ignore[method-assign]
    case = sandbox._Case(fake, workflow, release(), "SIM-1")  # type: ignore[arg-type]
    run(case.advance(timedelta(days=1), ["def-main"]))
    run(case.advance(timedelta(days=1), ["def-main"]))
    first, second = (
        datetime.strptime(x.removeprefix("lt_"), "%Y-%m-%dT%H:%M:%S.%f%z") for x in asked
    )
    assert abs((second - first) - timedelta(days=1)) < timedelta(seconds=30)
    assert case.offset == timedelta(days=2)


def test_a_script_is_limited_in_steps_and_time(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [sandbox.ScriptStep(auto=True)] * sandbox.MAX_STEPS
    sandbox.Script(start={}, initiator_groups=[], steps=ok)
    with pytest.raises(ValueError, match="at most"):
        sandbox.Script(start={}, initiator_groups=[], steps=[*ok, sandbox.ScriptStep(auto=True)])
    workflow = migrate(matrix_retail()).model_dump(mode="json", by_alias=True, exclude_unset=True)
    fake = FakeEngine()
    monkeypatch.setattr(sandbox, "BUDGET_SECONDS", -1.0)
    with pytest.raises(BadRequest, match="budget"):
        run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", one_step_script()))  # type: ignore[arg-type]
    assert fake.deleted == ["d-1"]


def test_a_step_is_one_move_and_has_defaults() -> None:
    assert sandbox.ScriptStep(task="t").values == {}
    assert sandbox.ScriptStep(advance="P1D").auto is False
    for bad in (
        {},
        {"task": "t", "auto": True},
        {"auto": True, "advance": "P1D"},
        {"auto": True, "outcome": "approve"},
        {"advance": "P1D", "values": {"a": 1}},
        {"event": "e", "auto": True},  # issue 391
        {"event": "e", "outcome": "x"},
        {"broadcast": "b"},
        {"stage": "s", "auto": True},
        {"broadcast": "b", "stage": "s", "values": {"a": 1}},
        {"control": "hold", "auto": True},  # issue 405
        {"control": "withdraw", "values": {"a": 1}},
        {"control": "pause"},
    ):
        with pytest.raises(ValueError, match="exactly one|belong|go together|literal_error|Input"):
            sandbox.ScriptStep(**bad)
    assert sandbox.ScriptStep(event="e", values={"a": 1}).values == {"a": 1}
    assert sandbox.ScriptStep(broadcast="b", stage="s").stage == "s"


# --- explain: names, and the document's own version ----------------------------------------------


def test_explain_names_the_steps_and_reads_the_documents_version() -> None:
    fields = {"amount": {"label": "Amount"}}
    names = {"bd": "Business development"}
    who = {"department": "bd", "level": 2}
    steps = {"check": "Check the site", "sign": "Sign off"}
    task = {
        "id": "check",
        "name": "Check the site",
        "performer": who,
        "outcomes": [{"id": "ok", "label": "Fine", "to": "sign"}],
        "route": [
            {"when": {"outcome": {"task": "check", "is": "ok"}}, "to": "sign", "outcome": "ok"}
        ],
        "approval": {"chain": [{"relative": "initiator", "up": 1}]},
    }
    lines = sandbox._items([task], fields, names, "", steps, 4)
    assert "  [Fine] if Check the site chose ok: goes to Sign off" in lines  # issue 496
    assert "  [Fine] otherwise goes to Sign off" in lines
    bare = {"id": "check", "name": "Check the site", "performer": who, "route": task["route"]}
    assert "  if Check the site chose ok: goes to Sign off" in sandbox._items(
        [bare], fields, names, "", steps, 4
    )
    bare["route"] = [bare["route"][0] | {"to": "@reject"}]  # issue 495
    assert "  if Check the site chose ok: rejects the case" in sandbox._items(
        [bare], fields, names, "", steps, 4
    )
    assert lines[-1].endswith("; not by whoever submitted it")
    old = sandbox._items([task], fields, names, "", steps, 2)  # before v3 the submitter could
    assert not old[-1].endswith("not by whoever submitted it")
    assert sandbox.rule_words({"outcome": {"task": "sign", "is": "no"}}, fields, names, steps) == (
        "Sign off chose no"
    )


def test_explain_reads_start_case_steps_and_people_from_a_field() -> None:
    """Track B in a lane: a start-case step (#223) has no performer, and a people_from_field
    performer (#251) is one of several people."""
    fields = {"reviewers": {"label": "Reviewers"}}
    open_step = {
        "id": "open_vendor",
        "name": "Open a vendor case",
        "start_case": {"flow": "vendor_onboarding", "map": {}, "wait": True},
    }
    review = {"id": "review", "name": "Review", "performer": {"people_from_field": "reviewers"}}
    lines = sandbox._items([{"key": "side", "lanes": [[open_step], [review]]}], fields, {}, "")
    assert "    - Open a vendor case: opens a vendor_onboarding case, and waits until it ends" in (
        lines
    )
    assert "    - Review: one of the people in Reviewers" in lines


def test_explain_reads_rule_steps_their_approvers_and_conditions() -> None:
    """Issue 228: a rule step, an approval to the group a rule table gives, a rule's output."""
    flow = json.loads(RULES.read_text())
    assert sandbox.explain(flow, "capex").splitlines()[2:] == [
        "  - Pick the approver: looks the case up in rule table approver_matrix",
        "  - Confirm the request: whoever started the case",
        "    then approved by: the level rule table approver_matrix gives; not by whoever"
        " submitted it; a reject rejects the case",
        "  - Big ticket? (the first that holds):",
        "    - Board pack, if rule table approver_matrix gave level management__L2:",
        "      - Prepare the board pack: Management L1",
        "    - Otherwise: go on",
    ]


def test_evaluating_a_rule_table_deploys_finds_its_decision_and_reads_the_row() -> None:
    """Issue 228: the decision of this deployment (others may share its key), evaluated with the
    values as typed variables; no row matched is row null."""
    release = compile(migrate(json.loads(RULES.read_text())), "pilot")
    base = "http://sandbox/engine-rest"
    with respx.mock(base_url=base) as mock:
        mock.get("/deployment").respond(json=[])
        mock.post("/deployment/create").respond(json={"id": "dep-1"})
        decisions = mock.get(
            "/decision-definition",
            params={"deploymentId": "dep-1", "key": "zm_pilot__rule__approver_matrix"},
        ).respond(json=[{"id": "dec-1"}])
        evaluate = mock.post("/decision-definition/dec-1/evaluate")
        evaluate.side_effect = [
            httpx.Response(200, json=[{"level": {"value": "finance__L3"}, "zm_row": {"value": 1}}]),
            httpx.Response(200, json=[]),
        ]
        mock.delete("/deployment/dep-1").respond(204)
        engine = OperatonClient(base, auth=("u", "p"), client="sandbox")
        values = {"region": "north", "category": "it", "amount": 1_200_000}
        got = asyncio.run(sandbox.test_rule(engine, "pilot", release, "approver_matrix", values))
        none = asyncio.run(sandbox.test_rule(engine, "pilot", release, "approver_matrix", {}))
    assert got == {"row": 1, "outputs": {"level": "finance__L3"}}
    assert none == {"row": None, "outputs": {}}
    assert decisions.called
    sent = json.loads(evaluate.calls[0].request.content)["variables"]
    assert sent == {
        "region": {"value": "north", "type": "String"},
        "category": {"value": "it", "type": "String"},
        "amount": {"value": 1_200_000, "type": "Long"},
    }


def test_explain_reads_watch_rules() -> None:
    """Issue 249: a stage's watch under its steps, a flow's at the end."""
    who = {"department": "bd", "level": 1}
    big = {"field": "bud", "op": "gt", "value": 5000000}
    flow = {
        "key": "f",
        "name": "Sites",
        "start": {"performers": [who]},
        "stages": [
            {
                "key": "pe",
                "name": "PE",
                "department": "bd",
                "tasks": [{"id": "b", "name": "Budget", "performer": who}],
                "watch": [
                    {
                        "key": "big",
                        "when": big,
                        "then": {"add_step": {"id": "cfo", "name": "CFO", "performer": who}},
                    }
                ],
            }
        ],
        "watch": [
            {
                "key": "tell",
                "when": big,
                "repeat": True,
                "then": {"notify": [{"to": "initiator", "channel": "email"}]},
            }
        ],
    }
    wf = {
        "flows": [flow],
        "org": {"departments": [{"key": "bd", "name": "BD"}]},
        "fields": {"bud": {"label": "Budget total"}},
    }
    lines = sandbox.explain(wf, "f").splitlines()
    assert lines[-3:] == [
        "  - Watch big: the first time Budget total is more than 5000000 mid-stage, opens at once:",
        "    - CFO: BD L1",
        "- Watch tell: each time Budget total is more than 5000000 mid-stage, notifies the "
        "initiator",
    ]


def test_explain_reads_waits_and_case_controls() -> None:
    """Issue 220: a wait until a date field (by its label) or for a duration, and who may
    withdraw (with a reason) or hold the case."""
    who = {"department": "bd", "level": 1}
    flow = {
        "key": "f",
        "name": "Vendors",
        "start": {"performers": [who]},
        "controls": {
            "withdraw": {"who": [{"initiator": True}], "reason_required": True},
            "hold": {"who": [who]},
        },
        "stages": [
            {
                "key": "kyc",
                "name": "KYC",
                "department": "bd",
                "tasks": [
                    {"id": "w1", "name": "Contract starts", "wait": {"until": "start_on"}},
                    {"id": "w2", "name": "Cooling off", "wait": {"after": "P2D"}},
                    {"id": "k", "name": "Check", "performer": who},
                ],
            }
        ],
    }
    wf = {
        "flows": [flow],
        "fields": {"start_on": {"type": "date", "label": "Start date"}},
        "org": {"departments": [{"key": "bd", "name": "BD"}]},
    }
    text = sandbox.explain(wf, "f")
    assert "- Contract starts: waits until Start date" in text
    assert "- Cooling off: waits for P2D" in text
    assert "A case may be withdrawn by " in text and " with a reason." in text
    assert "A case may be put on hold and resumed by BD L1; its deadlines wait meanwhile." in text
    wf["flows"][0]["controls"]["hold"]["clock"] = "keep_running"  # type: ignore[index]
    assert "by BD L1; its deadlines keep running meanwhile." in sandbox.explain(wf, "f")


def test_explain_reads_a_wait_for_an_event() -> None:
    """Issue 244: a wait for an event, plain or whichever comes first with its timeout."""
    plain = {"id": "s", "name": "Vendor signs", "wait": {"event": "vendor_signed"}}
    raced = {
        "id": "s2",
        "name": "Deposit lands",
        "wait": {"event": "deposit", "timeout": "P14D", "on_timeout": {"to": "k"}},
    }
    remind = {**raced, "wait": {**raced["wait"], "on_timeout": "remind"}}
    lines = sandbox._items([plain, raced, remind], {}, {}, "", {"k": "Check"})
    assert lines == [
        "- Vendor signs: waits for the event vendor_signed from outside",
        "- Deposit lands: waits for the event deposit from outside, whichever comes first: it or"
        " P14D, then goes to Check",
        "- Deposit lands: waits for the event deposit from outside, whichever comes first: it or"
        " P14D, then a follow-up task each time, while it still waits for the event",
    ]


@pytest.mark.parametrize(
    ("then", "said"),
    [
        ({"close_case": True}, "closes the case (the stage's open steps are cancelled)"),
        ({"end_stage": True}, "ends this stage with the result rejected"),
    ],
)
def test_explain_names_a_watchs_exit(then: dict[str, Any], said: str) -> None:
    """#392: an exit watch is said as what it ends, never as a notice to nobody."""
    who = {"department": "bd", "level": 1}
    flow = {
        "key": "f",
        "name": "Sites",
        "start": {"performers": [who]},
        "stages": [
            {
                "key": "pe",
                "name": "PE",
                "department": "bd",
                "tasks": [{"id": "b", "name": "Budget", "performer": who}],
                "watch": [
                    {"key": "gone", "when": {"field": "gone", "op": "is_true"}, "then": then}
                ],
            }
        ],
    }
    wf = {
        "flows": [flow],
        "org": {"departments": [{"key": "bd", "name": "BD"}]},
        "fields": {"gone": {"label": "Landlord withdrew"}},
    }
    text = sandbox.explain(wf, "f")
    assert said in text and "notifies" not in text


def test_explain_says_each_start_rule_who_what_when_and_while_what_is_pending() -> None:
    """Issue 394: a stage rule and a step rule in words, with their access and conditions."""
    who = {"department": "bd", "level": 1}
    task = lambda id, name: {"id": id, "name": name, "performer": who}  # noqa: E731
    flow = {
        "key": "f",
        "name": "Sites",
        "start": {"performers": [who]},
        "stages": [
            {
                "key": "legal",
                "name": "Legal",
                "department": "legal",
                "tasks": [task("noc", "Legal NOC")],
            },
            {
                "key": "fitout",
                "name": "Fit-out",
                "department": "bd",
                "after": ["legal"],
                "tasks": [task("plan", "Plan")],
            },
        ],  # fmt: skip
        "broadcasts": [
            {
                "key": "visit",
                "label": "Visit",
                "stages": ["legal", "fitout"],
                "step": task("visit_step", "Second site visit"),
            },
        ],  # fmt: skip
        "start_rules": [
            {
                "key": "fitout_now",
                "label": "Start Fit-out now",
                "opens": {"stage": "fitout"},
                "who": [{"department": "bd", "level": 2}],
                "admins": False,
                "while_pending": ["noc"],
            },
            {
                "key": "visit",
                "label": "Second visit",
                "opens": {"step": "visit"},
                "who": [{"initiator": True}],
                "when": {"field": "amount", "op": "gt", "value": 1000000},
                "where": "each",
                "max_open": 2,
            },
        ],
    }
    wf = {
        "flows": [flow],
        "fields": {"amount": {"type": "number", "label": "Amount"}},
        "org": {"departments": [{"key": "bd", "name": "BD"}, {"key": "legal", "name": "Legal"}]},
    }
    lines = sandbox.explain(wf, "f").splitlines()
    at = lines.index("Out of the normal order, on one case:")
    assert lines[at + 1 : at + 3] == [
        "- Start Fit-out now: starts stage Fit-out before Legal ends (once only: it doesn't"
        " start again when it ends); by BD L2 or above (not client admins); only while Legal NOC is"
        " pending.",
        "- Second visit: opens the step Second site visit in each of Legal, Fit-out, at most 2"
        " open at once; by whoever started the case, or a client admin; only if Amount is more"
        " than 1000000.",
    ]
    assert lines[at + 3].startswith("Stage Legal")  # before the stages
    del flow["start_rules"]
    assert "Out of the normal order" not in sandbox.explain(wf, "f")


# --- issue 391: events and broadcasts --------------------------------------------------------


EVENTFUL: dict[str, Any] = {
    "fields": {
        "signed_on": {"type": "date", "label": "Signed on"},
        "note": {"type": "text", "label": "Note"},
    },
    "events": [
        {
            "key": "signed",
            "label": "Signed",
            "sets": [{"from": "$.on", "field": "signed_on"}, {"from": "$.n", "field": "note"}],
        },
        {"key": "unused", "label": "Unused", "sets": []},
    ],
    "flows": [
        {
            "key": "f",
            "stages": [{"key": "legal", "tasks": [{"id": "w", "wait": {"event": "signed"}}]}],
            "broadcasts": [{"key": "recheck", "stages": ["legal"]}],
        }
    ],
}


class Correlating:
    def __init__(self, took: int | Exception) -> None:
        self.took, self.sent = took, []  # type: ignore[var-annotated]

    async def waiting_for(self, message, business_key):  # noqa: ANN001, ANN201
        return ["pi-stage"] if self.took else []

    async def correlate_all(self, message, business_key, values):  # noqa: ANN001, ANN201
        self.sent.append((message, business_key, dict(values)))
        if isinstance(self.took, Exception):
            raise self.took
        return self.took


def a_case(engine: Any) -> Any:
    rel = SimpleNamespace(routing_vars={"event:signed": ["signed_on"]})
    return sandbox._Case(engine, EVENTFUL, rel, "SIM-1", "pi-1", "f")  # type: ignore[arg-type]


def test_a_job_started_between_two_reads_is_still_run() -> None:
    """The job executor ran the main process's job after the stage's jobs were read and before its
    own were: both reads find nothing, and the stage has only just started."""
    reads = iter([[], [], [{"id": "stage-start"}], [], [], [], [], []])
    ran: list[str] = []

    async def jobs(_: Any) -> list[dict[str, str]]:
        return next(reads)

    async def execute_job(job: str) -> None:
        ran.append(job)

    case = a_case(SimpleNamespace(jobs=jobs, execute_job=execute_job))
    run(case._continue(["stage", "main"]))
    assert ran == ["stage-start"]


def test_an_event_sends_only_what_a_rule_reads_and_is_refused_when_nothing_waits() -> None:
    engine = Correlating(1)
    values = {"signed_on": "2026-12-01", "note": "ok"}
    assert run(a_case(engine).send_event("signed", values)) is None
    assert engine.sent == [(event_message("signed"), "SIM-1", {"signed_on": "2026-12-01"})]
    engine.took = 0
    assert run(a_case(engine).send_event("signed", {})) == "nothing waits for signed"
    engine.took = OperatonError("correlate_all", 400, "RestException")
    assert run(a_case(engine).send_event("signed", {})) == "nothing waits for signed"


@pytest.mark.parametrize(
    ("event", "values", "said"),
    [
        ("nope", {}, "No step of the flow waits for event 'nope'"),
        ("unused", {}, "No step of the flow waits for event 'unused'"),
        ("signed", {"signed_on": "soon"}, "Event 'signed': /signed_on"),
        ("signed", {"other": 1}, "Event 'signed': /other"),
    ],
)
def test_an_event_the_flow_cant_take_is_the_scripts_mistake(
    event: str, values: dict[str, Any], said: str
) -> None:
    engine = Correlating(1)
    with pytest.raises(BadRequest, match=re.escape(said)):
        run(a_case(engine).send_event(event, values))
    assert engine.sent == []


def test_a_broadcast_goes_to_the_case_in_its_stage_or_is_refused() -> None:
    engine = Correlating(1)
    flow = EVENTFUL["flows"][0]
    assert run(a_case(engine).send_broadcast(flow, "recheck", "legal")) is None
    assert engine.sent == [(broadcast_message("f", "recheck", "legal"), "SIM-1", {})]
    engine.took = 0
    said = run(a_case(engine).send_broadcast(flow, "recheck", "legal"))
    assert said == "recheck opened nowhere: the case isn't in legal"
    with pytest.raises(BadRequest, match="no broadcast 'nope'"):
        run(a_case(engine).send_broadcast(flow, "nope", "legal"))
    with pytest.raises(BadRequest, match="doesn't go to stage 'finance'"):
        run(a_case(engine).send_broadcast(flow, "recheck", "finance"))


def test_a_refused_move_is_listed_and_the_run_goes_on() -> None:
    draft = matrix_retail()
    workflow = migrate(draft).model_dump(mode="json", by_alias=True, exclude_unset=True)
    workflow["events"] = EVENTFUL["events"]
    workflow["fields"] |= EVENTFUL["fields"]
    workflow["flows"][0]["stages"][0]["tasks"].append({"id": "w", "wait": {"event": "signed"}})
    fake = FakeEngine()
    fake.correlate_all = Correlating(0).correlate_all  # type: ignore[attr-defined]
    fake.waiting_for = Correlating(0).waiting_for  # type: ignore[attr-defined]
    script = sandbox.Script(
        start={},
        initiator_groups=[],
        steps=[sandbox.ScriptStep(event="signed"), step_of("bd_review_draft")],
    )
    trace = run(sandbox.simulate(fake, "pilot", workflow, release(), "store_launch", script))  # type: ignore[arg-type]
    assert [r.model_dump() for r in trace.refused] == [
        {"step": 1, "why": "nothing waits for signed"}
    ]
    assert [s.task for s in trace.steps] == ["bd_review_draft"]  # step 2 still ran


class Historic:
    """Two instances: the case and its `legal` stage, with waits, starts and a broadcast."""

    def __init__(self) -> None:
        self.acts = {
            ("pi-main", "intermediateTimer"): [
                {"activityId": "pause", "activityType": "intermediateTimer", "endTime": "t"},
            ],
            ("pi-legal", "intermediateMessageCatch"): [
                {"activityId": "w__event", "activityType": "intermediateMessageCatch",
                 "endTime": "t", "canceled": False},
                {"activityId": "x", "activityType": "intermediateMessageCatch",
                 "endTime": "t", "canceled": True},
                {"activityId": "y", "activityType": "intermediateMessageCatch", "endTime": None},
            ],
            ("pi-legal", "conditionalStartEvent"): [
                {"activityId": "watch__big-start", "activityType": "conditionalStartEvent"},
            ],
            ("pi-legal", "messageStartEvent"): [
                {"activityId": "zm_bc__recheck__start", "activityType": "messageStartEvent"},
            ],
        }  # fmt: skip

    async def history_instances(self, key):  # noqa: ANN001, ANN201
        return [
            {"id": "pi-main", "processDefinitionKey": "zm_pilot__f"},
            {"id": "pi-legal", "processDefinitionKey": "zm_pilot__f__legal"},
        ]

    async def history_activities(self, instance_id, kind):  # noqa: ANN001, ANN201
        return self.acts.get((instance_id, kind), [])


def test_the_trace_reads_ended_waits_watch_starts_and_broadcasts_by_stage() -> None:
    _, ids, ended, broadcasts = run(sandbox._path(Historic(), "SIM-1", "zm_pilot__f"))  # type: ignore[arg-type]
    assert {"watch__big-start", "zm_bc__recheck__start", "w__event", "x", "y"} <= set(ids)
    assert ended == ["pause", "w__event"]  # not the cancelled one, nor the one still waiting
    assert broadcasts == ["recheck:legal"]


def eventful(**wait: Any) -> dict[str, Any]:
    """Issue 391: BD fills a budget (a watch above ₹50 L opens a CFO step); Legal waits for the
    vendor's signature before its review; a broadcast re-checks FSSAI in Legal."""
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    levels = [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Sup"}]
    rows = lambda *f: [[{"field": x}] for x in f]  # noqa: E731
    return {
        "schema_version": 9,
        "org": {
            "departments": [
                {"key": "bd", "name": "BD", "levels": levels},
                {"key": "legal", "name": "Legal", "levels": levels},
            ]
        },
        "fields": {
            "site_name": {"type": "text", "label": "Site name"},
            "bud_total": {"type": "currency", "label": "Budget"},
            "vendor_signed_on": {"type": "date", "label": "Signed on"},
        },
        "forms": {
            "start": {"sections": [{"key": "s", "title": "Site", "rows": rows("site_name")}]},
            "budget": {"sections": [{"key": "b", "title": "Budget", "rows": rows("bud_total")}]},
        },
        "events": [
            {
                "key": "vendor_signed",
                "label": "Vendor signed",
                "case_code_from": "data.case",
                "sets": [{"from": "data.signed_on", "field": "vendor_signed_on"}],
            }
        ],
        "flows": [
            {
                "key": "store_launch",
                "name": "Store launch",
                "case_label": "Site",
                "case_code": {"pattern": "T-{seq:3}"},
                "start": {
                    "performers": [{"department": "bd", "level": 1, "or_above": True}],
                    "form": "start",
                },
                "stages": [
                    {
                        "key": "bd",
                        "name": "BD",
                        "department": "bd",
                        "tasks": [
                            {"id": "bd_task", "name": "BD task", "performer": {"initiator": True},
                             "form": "budget"},
                        ],
                        "watch": [
                            {
                                "key": "bud_high",
                                "when": {"field": "bud_total", "op": "gt", "value": 5000000},
                                "then": {"add_step": {"id": "cfo_ok", "name": "CFO approval",
                                                      "performer": {"department": "legal",
                                                                    "level": 2}}},
                            }
                        ],
                    },
                    {
                        "key": "legal",
                        "name": "Legal",
                        "department": "legal",
                        "after": ["bd"],
                        "tasks": [
                            {"id": "signed", "name": "Vendor signs",
                             "wait": {"event": "vendor_signed", **wait}},
                            {"id": "legal_review", "name": "Legal review", "performer": legal1},
                        ],
                    },
                ],
                "broadcasts": [
                    {
                        "key": "fssai",
                        "label": "Re-check FSSAI",
                        "stages": ["legal"],
                        "step": {"id": "fssai_recheck", "name": "Re-check FSSAI",
                                 "performer": legal1},
                    }
                ],
            }
        ],
    }  # fmt: skip


@pytest.mark.parametrize("wait", [{}, {"timeout": "P2D", "on_timeout": "remind"}])
def test_the_watch_event_and_broadcast_paths_have_scripts_the_tool_takes(
    wait: dict[str, Any],
) -> None:
    from zm_schema import paths, validate

    draft = eventful(**wait)
    assert [e for e in validate(draft) if not e.warning] == []
    by_id = {p.id: p for p in paths.paths(draft)}
    expect = {"watch:bud_high", "event:signed", "broadcast:store_launch:fssai:legal"}
    expect |= {"wait:signed"} if wait else set()
    assert expect <= set(by_id)
    if not wait:
        assert "wait:signed" not in by_id  # an event wait without a timeout has no timer
    for pid in expect:
        script = by_id[pid].script
        sandbox.Script.model_validate(script)  # every key present, as the tool's schema asks
        for s in script["steps"]:
            assert set(s) == set(sandbox.ScriptStep.model_fields)
    assert by_id["event:signed"].script["steps"][1]["values"] == {"vendor_signed_on": None}


@pytest.mark.parametrize(("fails", "tries"), [(1, 2), (5, sandbox.DELETE_TRIES)])
def test_a_deployment_delete_the_engine_refuses_once_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, fails: int, tries: int
) -> None:
    """Two simulations at once deploy one process key: a cascade delete can lose a race in the
    engine's definition cache (500). It is tried again; still failing, it is left for the sweep."""
    from zm_api.errors import ApiError

    async def no_wait(_: float) -> None:
        return None

    monkeypatch.setattr(sandbox.asyncio, "sleep", no_wait)
    calls: list[str] = []

    class Engine:
        async def delete_deployment(self, deployment_id: str) -> None:
            calls.append(deployment_id)
            if len(calls) <= fails:
                raise ApiError("cachedProcessDefinition is null")

    asyncio.run(sandbox._delete(Engine(), "dep-1"))
    assert calls == ["dep-1"] * tries


def controlled(**controls: Any) -> dict[str, Any]:
    """Issue 405: the eventful draft, Legal pausing two days instead of waiting for the vendor,
    with the flow's `controls` (hold and withdraw by the initiator by default)."""
    draft = eventful()
    draft["events"] = []
    legal = draft["flows"][0]["stages"][1]
    legal["tasks"][0] = {"id": "pause", "name": "Pause", "wait": {"after": "P2D"}}
    who = [{"initiator": True}]
    draft["flows"][0]["controls"] = controls or {"hold": {"who": who}, "withdraw": {"who": who}}
    return draft


def test_the_tool_schema_lists_control_with_its_three_moves() -> None:
    schema = sandbox.ScriptStep.model_json_schema()
    assert "control" in schema["required"]
    found = schema["properties"]["control"]["anyOf"][0]
    assert found["enum"] == ["hold", "resume", "withdraw"]


def test_an_event_only_another_flow_waits_for_is_the_scripts_mistake() -> None:
    """Greptile on #403: the events a simulation may send are those its own flow waits for."""
    draft = eventful()
    refit = copy.deepcopy(draft["flows"][0])
    refit["key"], refit["stages"] = "refit", refit["stages"][:1]  # no Legal: nothing waits
    draft["flows"].append(refit)
    case = sandbox._Case(None, draft, SimpleNamespace(routing_vars={}), "SIM-1", "pi-1", "refit")  # type: ignore[arg-type]
    with pytest.raises(BadRequest, match="No step of the flow waits for event 'vendor_signed'"):
        asyncio.run(case.send_event("vendor_signed", {"vendor_signed_on": "2026-12-01"}))


# --- issue 490: which way a case took ------------------------------------------------------------


def test_only_a_simulation_records_the_ways_and_a_draft_without_any_runs_as_it_is() -> None:
    draft = migrate(matrix_retail())
    release = compile(draft, "pilot")
    gateways = sandbox._gateways(draft.model_dump(mode="json", by_alias=True, exclude_unset=True))
    assert gateways == {"bd_review_draft_skip", "legal_licensing_gw"}
    recorded, names = sandbox.with_ways(release, gateways)
    assert sorted(names) == [
        "zm_way__bd_review_draft_skip__0",
        "zm_way__bd_review_draft_skip__1",
        "zm_way__legal_licensing_gw__0",
        "zm_way__legal_licensing_gw__1",
    ]
    assert all(b"zm_way__" not in xml for xml in release.bpmn.values())  # Publish's own
    changed = [f for f in release.bpmn if release.bpmn[f] != recorded.bpmn[f]]
    assert len(changed) == 2  # each other file, DMN too, as compiled
    assert sandbox.with_ways(release, set()) == (release, [])


def test_a_buttons_ways_are_numbered_as_the_compiler_writes_them() -> None:
    """Issue 496: the gateway's nth way is the one the path numbered n is proved by."""
    raw = copy.deepcopy(matrix_retail())
    legal = next(s for s in raw["flows"][0]["stages"] if s["key"] == "legal")
    step = next(t for t in legal["tasks"] if t["id"] == "legal_licensing")
    route = step["route"][0]
    step["outcomes"] = [
        {"id": "stop", "label": "Stop", "to": "@close"},
        {"id": "ok", "label": "Ok"},
    ]
    step["route"] = [route | {"outcome": "ok"}, route | {"outcome": "stop", "label": "Not yet"}]
    draft = migrate(raw)
    doc = draft.model_dump(mode="json", by_alias=True, exclude_unset=True)
    assert "legal_licensing_gw" in sandbox._gateways(doc)
    release, _ = sandbox.with_ways(compile(draft, "pilot"), {"legal_licensing_gw"})
    names = {}
    for file, xml in release.bpmn.items():
        for flow in ET.fromstring(xml).iter() if file.endswith(".bpmn") else ():
            if flow.get("sourceRef") == "legal_licensing_gw":
                [n] = re.findall(r"zm_way__legal_licensing_gw__(\d)", ET.tostring(flow, "unicode"))
                names[f"legal_licensing_gw:{n}"] = flow.get("name")
    routes = [p for p in paths(doc) if p.id.startswith("route:")]
    took = {way: [p.id for p in routes if p.test(Run("", [], ways=[way]))] for way in names}
    assert {names[way]: ids for way, ids in took.items()} == {
        "Not yet": ["route:legal_licensing:1"],
        "Stop": ["route:legal_licensing:stop:otherwise"],
        "Some pending": ["route:legal_licensing:0"],
        "Ok": ["route:legal_licensing:ok:otherwise"],
    }


def test_the_ways_read_back_name_the_gateway_and_the_flow_out_of_it() -> None:
    class Engine:
        async def history_instances(self, key: str) -> list[dict]:
            return [{"id": "main"}, {"id": "stage"}]

        async def history_variables(self, ids: list[str], names: list[str]) -> list[dict]:
            assert ids == ["main", "stage"]
            return [{"name": "zm_way__a__b_skip__1", "value": "true"}]

    names = ["zm_way__a__b_skip__0", "zm_way__a__b_skip__1"]
    assert asyncio.run(sandbox._ways(Engine(), "SIM-1", names)) == ["a__b_skip:1"]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("seen", "want"),
    [
        ([{"m_b": None}, {"m_b": "in progress", "flag": "true", "m_a": "in progress"}], "open"),
        ([{"m_b": "in progress", "flag": None, "m_a": "done"}], "not_met"),
        ([{"m_b": "done", "flag": None, "m_a": "skipped"}], "not_met"),
        # both at once: which of the two let it start can't be told
        ([{"m_b": "in progress", "flag": "true", "m_a": "done"}], None),
        ([{"m_b": None, "flag": "true", "m_a": "in progress"}], None),  # waits for more
        ([{"m_b": None, "flag": None, "m_a": "done"}], "not_met"),  # issue 546: waits for someone
    ],
)
def test_a_trigger_is_read_as_its_stage_starts(seen: list[dict], want: str | None) -> None:
    class Engine:
        async def history_variables(self, ids: list[str], names: list[str]) -> list[dict]:
            return [{"name": {"flag": "zm_ms_sign"}.get(k, k), "value": v}
                    for k, v in seen.pop(0).items()]  # fmt: skip

    ref = {"stage": "a", "step": "sign"}
    tasks = [{"id": "sign", "name": "Sign", "performer": {}}]
    stages = [{"key": "a", "tasks": tasks}, {"key": "b", "tasks": [], "after": [ref]}]
    draft = {"flows": [{"key": "f", "stages": stages}]}
    case = sandbox._Case(Engine(), draft, SimpleNamespace(routing_vars={}), "SIM-1", "pi-1", "f")  # type: ignore[arg-type]
    for _ in list(seen):
        asyncio.run(case.watch_triggers())
    assert case.triggers == ([f"b:a:sign:{want}"] if want else [])


def test_explain_says_what_a_table_collects_and_which_documents_a_step_asks_for() -> None:
    who = {"department": "d", "level": 1}
    step = {"id": "up", "name": "Upload", "performer": who, "documents_from": "papers"}
    rule = {"id": "find", "name": "Find", "rule": "needed"}
    wf = copy.deepcopy(CONNECTED)
    wf["flows"][0] |= {"name": "F", "start": {"performers": [who], "form": "s"}}
    wf["flows"][0]["stages"][0]["tasks"] = [rule, step]
    wf["org"] = {"departments": [{"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}]}
    wf["fields"]["papers"] = {"type": "multi_select", "label": "Licences needed", "options": []}
    wf["rules"] = {"needed": {"name": "N", "hit": "collect", "into": "papers", "ask": who}}
    said = sandbox.explain(wf, "f")
    assert (
        "Licences needed gets the list of what is given by every row of needed that matches."
        in said
    )
    assert "matches, D L1 gives it." in said
    assert "asks only for the documents named in Licences needed" in said
