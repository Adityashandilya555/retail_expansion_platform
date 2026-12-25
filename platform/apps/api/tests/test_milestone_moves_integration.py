"""Moving a running case to a release whose stage waits for a step (issue 410), on the local pilot
engine: `pytest -m integration` after scripts/dev-up.sh.

v1 starts Fit-out after Design and Legal; v2 starts it after Design and Legal's Sign LOI (issue
409's gate `after_fitout`). A case moved mid-Legal has no token at that gate, so `open_gates`
starts it (`POST /process-instance/{id}/modification`, startBeforeActivity) and marks a Sign LOI
done before the move; a case past the join gets nothing."""

import asyncio
import copy
import os
import time
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import migration
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import migrate

pytestmark = pytest.mark.integration

REST = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)
LEGAL1 = {"department": "legal", "level": 1, "or_above": True}
LEVELS = [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Sup"}]
ME = {"initiator": True}
NO_LOI = {"reason": "No LOI"}


def draft(milestone: bool | str, design: bool = True, if_not_met: Any = None) -> dict[str, Any]:
    """BD, then Legal (Sign LOI: signed or hold, then Register) and Design beside it; Fit-out
    after Design and Legal (v1), or Design and Legal's Sign LOI signed (v2); without `design`,
    after Legal's Sign LOI alone. Legal's end starts it too, unless `if_not_met` says what a
    failed trigger does (issue 546). `milestone`: another step to wait for."""
    signed = {"stage": "legal", "step": "sign_loi", "outcome": "signed"}
    needs = {} if if_not_met else {"needs": "ended"}
    legal: Any = signed | needs if milestone else "legal"
    if isinstance(milestone, str):
        legal = {"stage": "legal", "step": milestone, "needs": "ended"}
    sign = {
        "id": "sign_loi",
        "name": "Sign LOI",
        "performer": LEGAL1,
        "outcomes": [{"id": "signed", "label": "Signed"}, {"id": "hold", "label": "Hold"}],
    }
    rows = [[{"field": "site_name"}]]
    return copy.deepcopy({
        "schema_version": 9,
        "org": {"departments": [
            {"key": "bd", "name": "BD", "levels": LEVELS},
            {"key": "legal", "name": "Legal", "levels": LEVELS},
        ]},
        "fields": {"site_name": {"type": "text", "label": "Site name"}},
        "forms": {"start": {"sections": [{"key": "s", "title": "Site", "rows": rows}]}},
        "flows": [{
            "key": "store_launch",
            "name": "Store launch",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"department": "bd", "level": 1, "or_above": True}],
                      "form": "start"},
            "stages": [
                {"key": "bd", "name": "BD", "department": "bd",
                 "tasks": [{"id": "bd_task", "name": "BD task", "performer": ME}]},
                {"key": "legal", "name": "Legal", "department": "legal", "after": ["bd"],
                 "tasks": [sign, {"id": "register", "name": "Register", "performer": LEGAL1}]},
                {"key": "design", "name": "Design", "department": "bd", "after": ["bd"],
                 "tasks": [{"id": "design_task", "name": "Design", "performer": ME}]},
                {"key": "fitout", "name": "Fit-out", "department": "legal",
                 "after": ["design", legal] if design else [legal],
                 **({"if_not_met": if_not_met} if if_not_met else {}),
                 "tasks": [{"id": "build", "name": "Build", "performer": LEGAL1}]},
            ],
        }],
    })  # fmt: skip


def eventually[T](read: Callable[[], T], done: Callable[[T], bool] = bool, wait: float = 20) -> T:
    deadline = time.monotonic() + wait
    while not done(got := read()) and time.monotonic() < deadline:
        time.sleep(0.2)
    return got


@pytest.fixture
def rest() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as client:
        yield client


@pytest.fixture
def world(rest: httpx.Client) -> Iterator[SimpleNamespace]:
    """v1 and v2 of one slug deployed; both gone afterwards (cascade)."""
    yield from releases(rest, draft(False), draft(True))


@pytest.fixture
def lone(rest: httpx.Client) -> Iterator[SimpleNamespace]:
    """As `world`, v2's Fit-out waiting for Legal's Sign LOI alone."""
    yield from releases(rest, draft(False), draft(True, design=False))


@pytest.fixture
def strict(rest: httpx.Client) -> Iterator[SimpleNamespace]:
    """v1's Fit-out waits for Legal's Register; v2's for the signed LOI, and v2 rejects the case
    when Legal ends without it (issue 546)."""
    yield from releases(rest, draft("register"), draft(True, if_not_met=NO_LOI))


def releases(rest: httpx.Client, *drafts: dict[str, Any]) -> Iterator[SimpleNamespace]:
    slug = f"t{uuid.uuid4().hex[:6]}"
    made: list[str] = []
    rows = []
    for n, doc in enumerate(drafts, 1):
        model = migrate(doc)
        release = compile(model, slug)
        files = {k: (k, x, "application/xml") for k, x in release.bpmn.items()}
        data = {"deployment-name": f"ms-move-v{n}", "deployment-source": "zm-api-test"}
        created = rest.post("/deployment/create", data=data, files=files)
        assert created.status_code == 200, created.text
        made.append(created.json()["id"])
        workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
        rows.append(
            SimpleNamespace(
                version=n,
                deployment_id=made[-1],
                workflow=workflow,
                process_keys=release.process_keys,
            )
        )
    yield SimpleNamespace(rest=rest, old=rows[0], new=rows[-1])
    for d in made:
        rest.delete(f"/deployment/{d}", params={"cascade": "true"})


def open_keys(rest: httpx.Client, key: str) -> list[str]:
    found = rest.get("/task", params={"processInstanceBusinessKey": key}).json()
    return sorted(t["taskDefinitionKey"] for t in found)


def complete(rest: httpx.Client, key: str, task: str, **values: str) -> None:
    found = eventually(
        lambda: rest.get(
            "/task", params={"processInstanceBusinessKey": key, "taskDefinitionKey": task}
        ).json()
    )
    assert len(found) == 1, (task, found)
    variables = {k: {"value": v, "type": "String"} for k, v in values.items()}
    done = rest.post(f"/task/{found[0]['id']}/complete", json={"variables": variables})
    assert done.status_code == 204, done.text


def start(w: SimpleNamespace, *done: tuple[str, dict[str, str]]) -> tuple[str, str]:
    """A v1 case with BD done, then `done` completed in order: (task, values)."""
    key = f"T-{uuid.uuid4().hex[:6]}"
    params = {"deploymentId": w.old.deployment_id, "key": w.old.process_keys["store_launch"]}
    (v1,) = w.rest.get("/process-definition", params=params).json()
    started = w.rest.post(  # by id: by key would start the latest, v2
        f"/process-definition/{v1['id']}/start",
        json={
            "businessKey": key,
            "variables": {
                "initiator_groups": {"value": ",bd__L1,", "type": "String"},
                "initiator": {"value": "asha", "type": "String"},
            },
        },
    )
    assert started.status_code == 200, started.text
    complete(w.rest, key, "bd_task")
    eventually(lambda: open_keys(w.rest, key), lambda k: {"sign_loi", "design_task"} <= set(k))
    for task, values in done:
        complete(w.rest, key, task, **values)
    return key, started.json()["id"]


def move(w: SimpleNamespace, key: str) -> None:
    """Every running instance of the case to v2's definition of its key, as a move does."""
    rest = w.rest

    def definition(deployment: str, process_key: str) -> str:
        params = {"deploymentId": deployment, "key": process_key}
        (found,) = rest.get("/process-definition", params=params).json()
        return str(found["id"])

    running = rest.post("/process-instance", json={"businessKey": key}).json()
    by_def: dict[str, list[str]] = {}
    for i in running:
        by_def.setdefault(i["definitionId"], []).append(i["id"])
    for source, ids in by_def.items():
        process_key = rest.get(f"/process-definition/{source}").json()["key"]
        plan = rest.post(
            "/migration/generate",
            json={
                "sourceProcessDefinitionId": source,
                "targetProcessDefinitionId": definition(w.new.deployment_id, process_key),
                "updateEventTriggers": True,
            },
        )
        assert plan.status_code == 200, plan.text
        moved = rest.post(
            "/migration/execute", json={"migrationPlan": plan.json(), "processInstanceIds": ids}
        )
        assert moved.status_code == 204, (process_key, moved.text)


def open_gates(w: SimpleNamespace, key: str, main: str) -> list[str]:
    async def run() -> list[str]:
        engine = OperatonClient(REST, auth=AUTH, client="test", timeout=30)
        try:
            return await migration.open_gates(
                engine,
                w.old,
                w.new,
                "store_launch",
                key,
                main,  # type: ignore[arg-type]
            )
        finally:
            await engine.aclose()

    return asyncio.run(run())


def test_a_case_moved_after_its_milestone_opens_fit_out_once_design_is_done(
    world: SimpleNamespace,
) -> None:
    key, main = start(world, ("sign_loi", {"sign_loi_outcome": "signed"}))
    eventually(lambda: open_keys(world.rest, key), lambda k: "register" in k)
    move(world, key)
    assert open_gates(world, key, main) == ["fitout"]
    assert open_gates(world, key, main) == []  # a second pass opens nothing twice
    complete(world.rest, key, "design_task")
    found = eventually(lambda: open_keys(world.rest, key), lambda k: "build" in k)
    assert found == ["build", "register"]  # Fit-out runs beside the rest of Legal


def test_a_case_moved_before_its_milestone_opens_fit_out_when_the_step_is_signed(
    world: SimpleNamespace,
) -> None:
    key, main = start(world)
    move(world, key)
    assert open_gates(world, key, main) == ["fitout"]
    complete(world.rest, key, "design_task")
    assert "build" not in eventually(lambda: open_keys(world.rest, key), wait=2)
    complete(world.rest, key, "sign_loi", sign_loi_outcome="signed")
    found = eventually(lambda: open_keys(world.rest, key), lambda k: "build" in k)
    assert found == ["build", "register"]


def test_a_case_past_the_join_is_left_as_it_is(world: SimpleNamespace) -> None:
    key, main = start(world, ("design_task", {}), ("sign_loi", {"sign_loi_outcome": "signed"}))
    complete(world.rest, key, "register")
    eventually(lambda: open_keys(world.rest, key), lambda k: k == ["build"])
    move(world, key)
    assert open_gates(world, key, main) == []
    assert open_keys(world.rest, key) == ["build"]


def test_a_case_whose_milestone_passed_before_the_move_starts_the_gated_stage_at_once(
    lone: SimpleNamespace,
) -> None:
    """Audit of issue 410: Sign LOI was signed before the move and Fit-out waits for nothing
    else, so its gate passes as the move opens it, beside the rest of Legal and Design."""
    key, main = start(lone, ("sign_loi", {"sign_loi_outcome": "signed"}))
    eventually(lambda: open_keys(lone.rest, key), lambda k: "register" in k)
    move(lone, key)
    assert open_gates(lone, key, main) == ["fitout"]
    found = eventually(lambda: open_keys(lone.rest, key), lambda k: "build" in k)
    assert found == ["build", "design_task", "register"]


def test_a_case_moved_after_its_loi_was_signed_isnt_rejected_when_legal_has_ended(
    strict: SimpleNamespace,
) -> None:
    """Issue 546: v1 didn't mark Sign LOI, so the move does; else Legal's end would read as a
    failure."""
    key, main = start(strict, ("sign_loi", {"sign_loi_outcome": "signed"}), ("register", {}))
    eventually(lambda: open_keys(strict.rest, key), lambda k: k == ["design_task"])
    move(strict, key)
    assert open_gates(strict, key, main) == []  # it waits at the gate already
    complete(strict.rest, key, "design_task")
    assert eventually(lambda: open_keys(strict.rest, key), lambda k: k == ["build"]) == ["build"]


def test_a_case_moved_after_its_loi_failed_does_what_the_new_release_says(
    strict: SimpleNamespace,
) -> None:
    key, main = start(strict, ("sign_loi", {"sign_loi_outcome": "hold"}), ("register", {}))
    eventually(lambda: open_keys(strict.rest, key), lambda k: k == ["design_task"])
    move(strict, key)
    assert open_gates(strict, key, main) == []  # it waits at the gate already
    assert eventually(lambda: open_keys(strict.rest, key), lambda k: not k) == []
    params = {"processInstanceId": main, "variableName": "case_status"}
    [status] = strict.rest.get("/history/variable-instance", params=params).json()
    assert status["value"] == "rejected:fitout"


@pytest.mark.parametrize("if_not_met", [None, "wait"])
def test_a_case_waiting_at_a_gate_follows_what_the_new_release_changed_in_it(
    rest: httpx.Client, if_not_met: str | None
) -> None:
    """Issue 546: the step both releases wait for failed. v1 waits for its end (and Design), or
    for someone; v2 rejects the case, without anything else happening to it."""
    made = releases(rest, draft(True, if_not_met=if_not_met), draft(True, if_not_met=NO_LOI))
    w = next(made)
    try:
        key, main = start(w, ("sign_loi", {"sign_loi_outcome": "hold"}), ("register", {}))
        assert eventually(lambda: open_keys(rest, key), lambda k: k == ["design_task"])
        move(w, key)
        assert open_gates(w, key, main) == []  # it waits at the gate already
        assert eventually(lambda: open_keys(rest, key), lambda k: not k) == []
        params = {"processInstanceId": main, "variableName": "case_status"}
        [status] = rest.get("/history/variable-instance", params=params).json()
        assert status["value"] == "rejected:fitout"
    finally:
        next(made, None)
