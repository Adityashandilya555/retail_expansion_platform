"""S1-02 (#11), Operaton 2.2.2 since #67: our image, checked against compose `operaton-pilot`
(scripts/dev-up.sh).

Host ports and the service account follow docker-compose.yml, including its overrides.
Each test cleans up after itself, so it also passes on a kept data volume.
"""

import os
import subprocess
import time
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

pytestmark = pytest.mark.integration

BASE = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}"
ISO_BASE = f"http://localhost:{os.environ.get('OPERATON_ISO_PORT', '8081')}"
REST = f"{BASE}/engine-rest"
SERVICE_ACCOUNT = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)
SUPABASE_DB = 54322
PG_ISO = int(os.environ.get("PG_ISO_PORT", "5434"))
GROUP = {"id": "legal__L2", "name": "Legal L2", "type": "WORKFLOW"}
# What the image runs on every start (default.yml's spring.sql.init, #67)
UPGRADE = (Path(__file__).parents[1] / "upgrade.sql").read_text()
SCHEMA_LOG = "select id_, version_ from operaton.act_ge_schema_log order by id_"

BPMN_WITHOUT_TTL = """<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL" targetNamespace="zm-s1-02">
  <process id="zm_s1_02_no_ttl" isExecutable="true">
    <startEvent id="start"/>
    <sequenceFlow id="flow" sourceRef="start" targetRef="end"/>
    <endEvent id="end"/>
  </process>
</definitions>
"""


@pytest.fixture
def rest():
    with httpx.Client(base_url=REST, auth=SERVICE_ACCOUNT, timeout=10) as client:
        yield client


@pytest.fixture
def legal_l2(rest):
    rest.delete(f"/group/{GROUP['id']}")
    response = rest.post("/group/create", json=GROUP)
    yield response
    rest.delete(f"/group/{GROUP['id']}")


def test_group_id_with_level_suffix_is_accepted(legal_l2):
    assert legal_l2.status_code == 204, legal_l2.text


def test_uuid_user_is_created_and_joins_the_group(rest, legal_l2):
    user_id = str(uuid.uuid4())
    created = rest.post(
        "/user/create",
        json={
            "profile": {
                "id": user_id,
                "firstName": "S1",
                "lastName": "Two",
                "email": "s1@example.com",
            },
            "credentials": {"password": "not-a-real-Password-1"},
        },
    )
    try:
        assert created.status_code == 204, created.text
        joined = rest.put(f"/group/{GROUP['id']}/members/{user_id}")
        assert joined.status_code == 204, joined.text
    finally:
        rest.delete(f"/user/{user_id}")


def test_id_pattern_is_still_enforced(rest):
    response = rest.post("/group/create", json={"id": "bad id!", "name": "Bad", "type": "WORKFLOW"})
    # Operaton maps the whitelist's ProcessEngineException to 500, not 400 (EnsureUtil.java; the
    # same at v2.1.5 and v2.2.2).
    assert response.status_code == 500, response.text
    assert "not a valid resource identifier" in response.json()["message"]


def test_rest_needs_credentials_but_health_does_not():
    assert httpx.get(f"{REST}/task", timeout=10).status_code == 401
    assert httpx.get(f"{BASE}/health", timeout=10).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/operaton/app/tasklist/",
        "/",  # webapps-neo stays off in client engines: ops use the ops console (#87)
        "/swaggerui/index.html",
    ],
)
def test_webapps_are_off(path):
    assert httpx.get(f"{BASE}{path}", timeout=10).status_code == 404


def test_bpmn_without_history_ttl_deploys(rest):
    response = rest.post(
        "/deployment/create",
        data={"deployment-name": "zm-s1-02-no-ttl"},
        files={"process.bpmn": ("process.bpmn", BPMN_WITHOUT_TTL, "text/xml")},
    )
    assert response.status_code == 200, response.text
    rest.delete(f"/deployment/{response.json()['id']}", params={"cascade": "true"})


def connect(db_port: int) -> psycopg.Connection:
    return psycopg.connect(
        f"postgresql://postgres:postgres@localhost:{db_port}/postgres", connect_timeout=5
    )


def test_ten_failed_logins_do_not_lock_a_user_for_good(rest):
    user_id, password = str(uuid.uuid4()), "not-a-real-Password-2"
    profile = {"id": user_id, "firstName": "Lock", "lastName": "Probe", "email": "s1@example.com"}
    rest.post("/user/create", json={"profile": profile, "credentials": {"password": password}})
    try:
        # Operaton's default (login-max-attempts 10) would refuse even the right password from here.
        with connect(SUPABASE_DB) as conn:
            conn.execute(
                "update operaton.act_id_user set attempts_ = 10, lock_exp_time_ = null"
                " where id_ = %s",
                (user_id,),
            )
        response = httpx.get(f"{REST}/task", auth=(user_id, password), timeout=10)
        assert response.status_code == 200, response.text
    finally:
        rest.delete(f"/user/{user_id}")


def test_engine_holds_at_most_five_connections():
    with connect(SUPABASE_DB) as conn:
        (count,) = conn.execute(
            "select count(*) from pg_stat_activity"
            " where application_name = 'PostgreSQL JDBC Driver'"
        ).fetchone()
    assert 1 <= count <= 5, count


@pytest.mark.parametrize("db_port", [SUPABASE_DB, PG_ISO])
def test_engine_tables_live_only_in_operaton_schema(db_port):
    with connect(db_port) as conn:
        rows = conn.execute(
            "select table_schema, count(*) from information_schema.tables"
            " where table_name like 'act\\_%' group by table_schema"
        ).fetchall()
    assert set(dict(rows)) == {"operaton"}, rows


@pytest.mark.parametrize(
    ("created_at", "after"),
    [
        ("7.24.0", [("0", "7.24.0"), ("1400", "7.25.0")]),  # by 2.1: upgraded, once
        ("7.25.0", [("0", "7.25.0")]),  # by 2.2: nothing to do
        ("7.26.0", [("0", "7.26.0")]),  # by a newer engine: no older step runs again
    ],
)
def test_upgrade_sql_runs_each_step_once_and_only_from_its_version(created_at, after):
    with connect(PG_ISO) as conn, conn.transaction(force_rollback=True):
        conn.execute("delete from operaton.act_ge_schema_log")
        conn.execute(
            "insert into operaton.act_ge_schema_log values ('0', now(), %s)", (created_at,)
        )
        conn.execute(UPGRADE)
        conn.execute(UPGRADE)
        assert conn.execute(SCHEMA_LOG).fetchall() == after


def test_upgrade_sql_leaves_a_vault_the_engine_has_not_created_alone():
    with connect(PG_ISO) as conn, conn.transaction(force_rollback=True):
        conn.execute("alter table operaton.act_ge_schema_log rename to act_ge_schema_log_later")
        conn.execute(UPGRADE)


@pytest.mark.skipif(
    not os.environ.get("CI"), reason="restarts operaton-iso: CI only, never a shared stack"
)
def test_the_engine_runs_upgrade_sql_when_it_starts():
    # End to end through Spring's script runner, as zm_engine: a 2.1 schema log, then a restart.
    with connect(PG_ISO) as conn:
        conn.execute("delete from operaton.act_ge_schema_log")
        conn.execute("insert into operaton.act_ge_schema_log values ('0', now(), '7.24.0')")
    platform = Path(__file__).parents[3]
    subprocess.run(["docker", "compose", "restart", "operaton-iso"], cwd=platform, check=True)
    for _ in range(90):
        try:
            if httpx.get(f"{ISO_BASE}/health", timeout=5).status_code == 200:
                break
        except httpx.TransportError:
            pass
        time.sleep(2)
    else:
        pytest.fail("operaton-iso didn't come back after the restart")
    with connect(PG_ISO) as conn:
        assert conn.execute(SCHEMA_LOG).fetchall() == [("0", "7.24.0"), ("1400", "7.25.0")]


def _process(key: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><definitions'
        ' xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"'
        ' xmlns:operaton="http://operaton.org/schema/1.0/bpmn" targetNamespace="zm-367">'
        f'<process id="{key}" isExecutable="true">{body}</process></definitions>'
    )


CASE = _process(
    "zm_367_case",
    '<startEvent id="start"/><sequenceFlow id="f1" sourceRef="start" targetRef="call_legal"/>'
    '<callActivity id="call_legal" calledElement="zm_367_legal"/>'
    '<sequenceFlow id="f2" sourceRef="call_legal" targetRef="end"/><endEvent id="end"/>',
)
STAGE = _process(
    "zm_367_legal",
    '<startEvent id="start"/><sequenceFlow id="s1" sourceRef="start" targetRef="dd"/>'
    '<userTask id="dd"/><sequenceFlow id="s2" sourceRef="dd" targetRef="agreement"/>'
    '<userTask id="agreement"/><sequenceFlow id="s3" sourceRef="agreement" targetRef="done"/>'
    '<endEvent id="done"/>',
)


def test_a_running_stage_restarts_in_its_own_process_and_keeps_one(rest):
    """#367 (zm_api.repair._plan_restart): one modification of the stage's process (start before
    its start event, cancel what runs) takes it back to its first step; its call activity isn't
    restarted, so the case still has exactly one process for the stage."""
    files = {n: (n, doc, "text/xml") for n, doc in [("case.bpmn", CASE), ("legal.bpmn", STAGE)]}
    deployed = rest.post("/deployment/create", data={"deployment-name": "zm-367"}, files=files)
    assert deployed.status_code == 200, deployed.text
    try:
        case = rest.post("/process-definition/key/zm_367_case/start", json={}).json()["id"]
        [stage] = rest.get("/process-instance", params={"superProcessInstance": case}).json()
        [dd] = rest.get("/task", params={"processInstanceId": stage["id"]}).json()
        rest.post(f"/task/{dd['id']}/complete", json={}).raise_for_status()
        tree = rest.get(f"/process-instance/{stage['id']}/activity-instances").json()
        now = tree["childActivityInstances"]
        assert [a["activityId"] for a in now] == ["agreement"]
        body = {
            "instructions": [{"type": "startBeforeActivity", "activityId": "start"}]
            + [{"type": "cancel", "activityInstanceId": a["id"]} for a in now],
            "annotation": "zm-367",
        }
        modified = rest.post(f"/process-instance/{stage['id']}/modification", json=body)
        assert modified.status_code == 204, modified.text
        kids = rest.get("/process-instance", params={"superProcessInstance": case}).json()
        assert [k["id"] for k in kids] == [stage["id"]]
        open_now = rest.get("/task", params={"processInstanceId": stage["id"]}).json()
        assert [t["taskDefinitionKey"] for t in open_now] == ["dd"]
        tree = rest.get(f"/process-instance/{case}/activity-instances").json()
        assert [a["activityId"] for a in tree["childActivityInstances"]] == ["call_legal"]
    finally:
        rest.delete(f"/deployment/{deployed.json()['id']}", params={"cascade": "true"})
