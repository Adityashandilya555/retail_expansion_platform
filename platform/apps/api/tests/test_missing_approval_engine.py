"""Issue 691 on a real engine (`-m integration`): two sites on a release whose step one approver
decides, and a new release that adds a second. The one past the step is listed; the one at the
first approver isn't, and the new flow asks the second after it. Moved and its stage redone, the
listed one is asked too, though the approval it had is one a reopened step keeps. And why a site
waiting at an approval of two people is listed when it takes three: moved, it passes with two.

Engine only, no vault, as `test_settle_engine.py`, whose flow and engine it uses.
"""

import asyncio
import copy
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import migration, recheck, repair, tasks
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import migrate

from .test_migration_unit import release
from .test_settle_engine import AUTH, FLOW, REST, eventually, rest  # noqa: F401 - the fixture

pytestmark = pytest.mark.integration

FIRST, SECOND = "legal_dd__appr_legal_L2", "legal_dd__appr_legal_L3"


def flow(*levels: int) -> dict[str, Any]:
    doc = copy.deepcopy(FLOW)
    legal = doc["org"]["departments"][1]
    legal["levels"] = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]
    chain = [{"approver": {"department": "legal", "level": n}} for n in levels]
    doc["flows"][0]["stages"][1]["tasks"][0]["approval"] = {"chain": chain, "if_reopened": "keep"}
    return doc


class NoDb:
    @asynccontextmanager
    async def connect(self):  # noqa: ANN202
        yield None


def test_a_site_past_the_step_is_listed_and_a_redo_asks_the_new_approver(
    rest: httpx.Client,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slug = f"t{uuid.uuid4().hex[:8]}"
    rows, deployed = [], []
    past, waits = (f"T-{uuid.uuid4().hex[:6]}" for _ in range(2))
    ids: dict[str, str] = {}

    def is_open(code: str, key: str) -> list[dict[str, Any]]:
        params = {"processInstanceBusinessKey": code, "taskDefinitionKey": key}
        return list(rest.get("/task", params=params).json())

    def complete(code: str, key: str, **values: str) -> None:
        (task,) = eventually(lambda: is_open(code, key))
        body = {"variables": {k: {"value": v, "type": "String"} for k, v in values.items()}}
        done = rest.post(f"/task/{task['id']}/complete", json=body)
        assert done.status_code == 204, done.text

    try:
        for version, levels in ((1, (2,)), (2, (2, 3))):
            doc = migrate(flow(*levels))
            built = compile(doc, slug)
            files = {n: (n, xml, "application/xml") for n, xml in built.bpmn.items()}
            created = rest.post("/deployment/create", data={"deployment-name": slug}, files=files)
            assert created.status_code == 200, created.text
            deployed.append(created.json()["id"])
            stored = doc.model_dump(mode="json", by_alias=True, exclude_unset=True)
            keys = {"deployment_id": deployed[-1], "process_keys": built.process_keys}
            rows.append(replace(release(version, stored), **keys))
            for code in (past, waits) if version == 1 else ():
                started = rest.post(
                    f"/process-definition/key/{built.process_keys['store_launch']}/start",
                    json={
                        "businessKey": code,
                        "variables": {"initiator": {"value": "u1", "type": "String"}},
                    },
                )
                assert started.status_code == 200, started.text
                ids[code] = started.json()["id"]
                complete(code, "bd_task")
                complete(code, "legal_dd")
        old, new = rows
        complete(past, FIRST, **{f"{FIRST}_outcome": "approve"})
        assert eventually(lambda: is_open(past, "legal_agreement"))
        assert eventually(lambda: is_open(waits, FIRST))
        at = datetime.now(UTC)
        approved = datetime.now(UTC)
        records = {
            past: recheck.CaseRecords(
                done={"legal_dd": [at], FIRST: [approved]},
                sent={
                    "legal_dd": [recheck.Sent(at, None, 1)],
                    FIRST: [recheck.Sent(approved, "approve", 1)],
                },
            ),
            waits: recheck.CaseRecords(
                done={"legal_dd": [at]}, sent={"legal_dd": [recheck.Sent(at, None, 1)]}
            ),
        }

        async def moved() -> dict[str, list[recheck.Recheck]]:
            """What the move says of each, and then the move."""
            operaton = OperatonClient(REST, auth=AUTH, client=slug)
            try:
                plans = await migration.Plans.between(operaton, old, new)
                found = {}
                for code, instance in ids.items():
                    case = migration._Case(uuid.uuid4(), code, "store_launch", 1, 1, instance)
                    here = (await operaton.process_instances([instance]))[0]
                    found[code] = await migration._assess(
                        operaton,
                        plans,
                        old,
                        new,
                        case,
                        here,
                        set(),
                        asyncio.Semaphore(2),
                        {},
                        records[code],
                    )
                assert [r.problems for r in found.values()] == [[], []]
                for r in found.values():
                    for process, key in r.instances.items():
                        plan = await plans.of(key)
                        assert plan is not None
                        await operaton.migrate_async(plan.body, [process])
                return {code: r.rechecks for code, r in found.items()}
            finally:
                await operaton.aclose()

        why = "finished Due diligence before the Legal L3 approval was added"
        assert asyncio.run(moved()) == {
            past: [recheck.Recheck("approval", SECOND, "legal", "Not asked", "Asked", why)],
            waits: [],
        }

        def on_new(code: str) -> bool:
            query = {"businessKey": code, "deploymentId": deployed[1]}
            return bool(rest.get("/process-instance", params=query).json()) and all(
                x["processDefinitionId"] in there
                for x in rest.get("/task", params={"processInstanceBusinessKey": code}).json()
            )

        params = {"deploymentId": deployed[1]}
        there = {d["id"] for d in rest.get("/process-definition", params=params).json()}
        assert eventually(lambda: on_new(past) and on_new(waits))

        # the new flow asks the site that was at the first approver
        complete(waits, FIRST, **{f"{FIRST}_outcome": "approve"})
        assert eventually(lambda: is_open(waits, SECOND))
        assert not is_open(past, SECOND)  # and never goes back for the other

        async def stored_v2(conn: Any, versions: list[int]) -> dict[int, Any]:
            return {v: new.workflow for v in versions}

        async def none_repaired(conn: Any, case_id: Any) -> set[str]:
            return set()

        monkeypatch.setattr(tasks, "_workflows", stored_v2)
        monkeypatch.setattr(repair, "_repaired_ids", none_repaired)

        async def redo() -> None:
            operaton = OperatonClient(REST, auth=AUTH, client=slug)
            case = tasks.Case(uuid.uuid4(), past, "store_launch", 2, ids[past], datetime.now(UTC))
            try:
                ctx: Any = SimpleNamespace(
                    db=NoDb(), operaton=operaton, client=SimpleNamespace(slug=slug)
                )
                plan = await repair.plan(ctx, case, "move", "legal", restart_running=True)
                await operaton.modify(plan.instance_id, plan.instructions, "issue 691")
            finally:
                await operaton.aclose()

        asyncio.run(redo())
        complete(past, "legal_dd")
        complete(past, FIRST, **{f"{FIRST}_outcome": "approve"})
        assert eventually(lambda: is_open(past, SECOND))
    finally:
        for deployment in deployed:
            rest.delete(f"/deployment/{deployment}", params={"cascade": "true"})


@pytest.mark.parametrize(
    ("then", "now", "listed", "passes_with"),
    [
        ({"mode": "all", "of": 2}, {"mode": "all", "of": 3}, True, 2),
        ({"mode": "at_least", "k": 2, "of": 3}, {"mode": "all", "of": 3}, False, 3),
    ],
)
def test_a_moved_site_waits_for_no_more_people_than_its_approval_opened_with(
    rest: httpx.Client,  # noqa: F811
    then: dict[str, Any],
    now: dict[str, Any],
    listed: bool,
    passes_with: int,
) -> None:
    slug, code = f"t{uuid.uuid4().hex[:8]}", f"T-{uuid.uuid4().hex[:6]}"
    rows: list[Any] = []

    def is_open(key: str) -> list[dict[str, Any]]:
        params = {"processInstanceBusinessKey": code, "taskDefinitionKey": key}
        return list(rest.get("/task", params=params).json())

    def complete(key: str, **values: str) -> None:
        task = eventually(lambda: is_open(key))[0]
        body = {"variables": {k: {"value": v, "type": "String"} for k, v in values.items()}}
        done = rest.post(f"/task/{task['id']}/complete", json=body)
        assert done.status_code == 204, done.text

    async def move(instance: str) -> migration.Running:
        operaton, at = OperatonClient(REST, auth=AUTH, client=slug), datetime.now(UTC)
        sent = {"legal_dd": [recheck.Sent(at, None, 1)]}
        rec = recheck.CaseRecords(done={"legal_dd": [at]}, sent=sent)
        case = migration._Case(uuid.uuid4(), code, "store_launch", 1, 1, instance)
        try:
            plans = await migration.Plans.between(operaton, *rows)
            [here] = await operaton.process_instances([instance])
            gate = asyncio.Semaphore(2)
            found = await migration._assess(
                operaton, plans, *rows, case, here, set(), gate, {}, rec
            )
            assert found.problems == []
            for process, key in found.instances.items():
                plan = await plans.of(key)
                assert plan is not None
                await operaton.migrate_async(plan.body, [process])
            return found
        finally:
            await operaton.aclose()

    try:
        for version, link in ((1, then), (2, now)):
            draft = flow(2)
            step = draft["flows"][0]["stages"][1]["tasks"][0]
            step["approval"]["chain"][0].update(link)
            doc = migrate(draft)
            built = compile(doc, slug)
            files = {n: (n, xml, "application/xml") for n, xml in built.bpmn.items()}
            created = rest.post("/deployment/create", data={"deployment-name": slug}, files=files)
            assert created.status_code == 200, created.text
            stored = doc.model_dump(mode="json", by_alias=True, exclude_unset=True)
            keys = {"deployment_id": created.json()["id"], "process_keys": built.process_keys}
            rows.append(replace(release(version, stored), **keys))
            if version == 1:
                start = f"/process-definition/key/{built.process_keys['store_launch']}/start"
                who = {"initiator": {"value": "u1", "type": "String"}}
                started = rest.post(start, json={"businessKey": code, "variables": who})
                assert started.status_code == 200, started.text
                complete("bd_task")
                complete("legal_dd")
        complete(FIRST, **{f"{FIRST}_outcome": "approve"})
        found = asyncio.run(move(started.json()["id"]))
        assert [x.rule for x in found.rechecks] == [FIRST] * listed
        params = {"deploymentId": rows[1].deployment_id}
        there = {d["id"] for d in rest.get("/process-definition", params=params).json()}
        assert eventually(lambda: {t["processDefinitionId"] for t in is_open(FIRST)} <= there)
        for _ in range(passes_with - 1):
            assert not is_open("legal_agreement")
            complete(FIRST, **{f"{FIRST}_outcome": "approve"})
        assert eventually(lambda: is_open("legal_agreement"))
    finally:
        for r in rows:
            rest.delete(f"/deployment/{r.deployment_id}", params={"cascade": "true"})
