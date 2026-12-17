"""#422's engine contract, on the sandbox engine: `pytest -m integration` (OPERATON_SANDBOX_PORT).

A user task records the definition that created it (`ORIGIN`, a create listener), the runtime
variable query finds it by task, and moving the case to a newer definition keeps it while the
task's `processDefinitionId` changes (MigratingUserTaskInstance.java:64-73,82 at v2.2.2): so the
worker knows which release named a moved step's groups.
"""

import asyncio
import os
import uuid

import httpx
import pytest

from zm_api import sandbox
from zm_compiler import ORIGIN
from zm_compiler.bpmn import ORIGIN_SET

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    port = os.environ.get("OPERATON_SANDBOX_PORT", "8082")
    monkeypatch.setenv("SANDBOX_OPERATON_URL", f"http://localhost:{port}/engine-rest")
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv(
        "SANDBOX_OPERATON_PASSWORD",
        os.environ.get("ZM_SANDBOX_ADMIN_USER_PASSWORD", "zm-sandbox-local-only"),
    )


def one_step(key: str, name: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" \
xmlns:operaton="http://operaton.org/schema/1.0/bpmn" targetNamespace="zm">
<bpmn:process id="{key}" name="{name}" isExecutable="true">
<bpmn:startEvent id="s" /><bpmn:sequenceFlow id="f1" sourceRef="s" targetRef="t" />
<bpmn:userTask id="t" name="Step" operaton:candidateGroups="audit__L1"><bpmn:extensionElements>\
<operaton:taskListener event="create" expression="{ORIGIN_SET}" /></bpmn:extensionElements>\
</bpmn:userTask>
<bpmn:sequenceFlow id="f2" sourceRef="t" targetRef="e" /><bpmn:endEvent id="e" />
</bpmn:process></bpmn:definitions>""".encode()


def test_a_step_keeps_the_definition_that_created_it_when_its_case_moves() -> None:
    key = f"zmorigin{uuid.uuid4().hex[:10]}"

    async def go() -> tuple[str, str, str, str]:
        op = sandbox.client()
        assert op is not None
        deployments: list[str] = []
        try:
            defs = []
            for name in ("v1", "v2"):
                d = await op.deploy(key, {f"{key}.bpmn": one_step(key, name)}, source=key)
                deployments.append(d["id"])
                defs.append((await op.definition_in(d["id"], key))["id"])
            instance = await op.start(defs[0])
            (task,) = await op.list_tasks({"processInstanceId": instance["id"]})
            before = await op.variable_instances({"variableName": ORIGIN, "taskIdIn": [task["id"]]})
            plan = await op.generate_migration(defs[0], defs[1])
            found = sandbox.settings.sandbox_operaton()
            assert found is not None
            url, auth = found
            body = {  # what `migrate_async` sends, run at once
                "migrationPlan": plan,
                "processInstanceIds": [instance["id"]],
                "skipCustomListeners": True,
                "skipIoMappings": True,
            }
            async with httpx.AsyncClient(auth=auth) as http:
                (await http.post(f"{url}/migration/execute", json=body)).raise_for_status()
            moved = await op.get_task(task["id"])
            after = await op.variable_instances({"variableName": ORIGIN, "taskIdIn": [task["id"]]})
            assert [v["taskId"] for v in before + after] == [task["id"]] * 2
            return defs[0], before[0]["value"], moved["processDefinitionId"], after[0]["value"]
        finally:
            for d in deployments:
                await op.delete_deployment(d)
            await op.aclose()

    v1, marked, now, kept = asyncio.run(go())
    assert marked == v1  # set on create
    assert now != v1 and kept == v1  # the engine says v2's definition; the marker, v1's
