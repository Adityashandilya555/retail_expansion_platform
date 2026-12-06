"""Compiled releases on the real engine (`-m integration`, compose `operaton-pilot`)."""

import json
import os
from pathlib import Path
from xml.sax.saxutils import quoteattr

import httpx
import pytest

from zm_compiler import compile
from zm_schema import migrate

pytestmark = pytest.mark.integration
EVERY = (
    Path(__file__).parents[3]
    / "packages"
    / "compiler"
    / "tests"
    / "fixtures"
    / "every_construct.json"
)
REST = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)


def test_candidate_users_and_priority_on_the_engine() -> None:
    """#250: Operaton parses `candidateUsers="${reviewers}"` and the priority expression, and
    keeps them in the deployed model."""
    release = compile(migrate(json.loads(EVERY.read_text())), "ec250")
    files = {n: (n, xml, "application/xml") for n, xml in release.bpmn.items()}
    data = {"deployment-name": "zm-250", "deployment-source": "zm-api-test"}
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as rest:
        made = rest.post("/deployment/create", data=data, files=files)
        assert made.status_code == 200, made.text
        deployment = made.json()["id"]
        try:
            stage = rest.get(
                "/process-definition",
                params={"deploymentId": deployment, "key": "zm_ec250__every__bd"},
            ).json()[0]
            xml = rest.get(f"/process-definition/{stage['id']}/xml").json()["bpmn20Xml"]
            assert 'operaton:candidateUsers="${reviewers}"' in xml
            # the rule renders through the compiler's typed-condition path; the engine must
            # keep the same attribute the compiler produced
            expr = quoteattr("${((area != null && area > 500)) ? 100 : 50}")
            assert f"operaton:priority={expr}" in xml
            assert 'operaton:priority="75"' in xml
        finally:
            rest.delete(f"/deployment/{deployment}", params={"cascade": "true"})
