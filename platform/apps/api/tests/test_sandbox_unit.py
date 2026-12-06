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
