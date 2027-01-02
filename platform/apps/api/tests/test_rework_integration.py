"""Reopening one step (issue 550), on the local pilot engine: `pytest -m integration` after
scripts/dev-up.sh. Engine only, no vault, as in test_repair_apart_integration.py: the repairs are
kept in memory. `test_rework_vault_integration.py` does it over HTTP, with the vault."""

import asyncio
import time
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import cases, hooks, repair, rework, tasks, uniques
from zm_api.errors import Conflict
from zm_api.operaton import OperatonClient

from .test_milestone_moves_integration import (  # noqa: F401  (fixtures)
    AUTH,
    LEGAL1,
    REST,
    complete,
    draft,
    eventually,
    open_keys,
    releases,
    rest,
)

pytestmark = pytest.mark.integration

APPROVED = {"a1__appr_legal_L1_outcome": "approve"}
A1_OK = ("a1__appr_legal_L1", APPROVED)


def task(key: str, **more: Any) -> dict[str, Any]:
    return {"id": key, "name": key.upper(), "performer": LEGAL1, **more}


def stage(key: str, *tasks_: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"key": key, "name": key.upper(), "department": "legal", "tasks": list(tasks_), **more}


def doc(
    if_reopened: str | None = None, keep: bool = False, version: int = 9, **more: Any
) -> dict[str, Any]:
    """A: at once A1 (approved) then A2; A3; and A4 for each shop; then A5. B, which waits for A1:
    B1, B2. C, which waits for all of A: C1. D, after C: D1. S, a sub-flow after A1: S1 beside S2,
    then S3."""
    out = draft(False)
    out["schema_version"] = version
    options = [{"id": "x", "label": "X"}, {"id": "y", "label": "Y"}]
    out["fields"]["shops"] = {"type": "multi_select", "label": "Shops", "options": options}
    out["forms"]["start"]["sections"][0]["rows"].append([{"field": "shops"}])
    approval = {"chain": [{"approver": LEGAL1}], "allow_reject": False}
    if keep:
        approval["if_reopened"] = "keep"
    on_a1 = {"stage": "a", "step": "a1", **({"if_reopened": if_reopened} if if_reopened else {})}
    lanes = [
        [task("a1", approval=approval), task("a2")],
        [task("a3")],
        [{"key": "fe", "for_each": "shops", "steps": [task("a4")]}],
    ]
    out["subflows"] = {
        "sub": {
            "name": "Sub",
            "stages": [stage("s", {"key": "q", "lanes": [[task("s1")], [task("s2")]]}, task("s3"))],
        }
    }
    out["flows"][0]["stages"] = [
        stage("a", {"key": "p", "lanes": lanes}, task("a5")),
        stage("b", task("b1"), task("b2"), after=[on_a1], **more),
        stage("c", task("c1"), after=["a"], if_not_met="wait"),
        stage("d", task("d1"), after=["c"]),
        {"key": "u", "use": "sub", "after": ["a"]},
    ]
    return out


class Vault:
    """`app.case_repairs` and `app.events`, as `repair` and `rework` read and write them."""

    def __init__(self) -> None:
        self.repairs: list[Any] = []
        self.events: list[dict[str, Any]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    begin = connect

    async def rollback(self) -> None: ...

    async def execute(self, statement: Any, p: Any = None) -> Any:
        sql = str(statement)
        rows: list[Any] = []
        if "insert into app.case_repairs" in sql:
            keys = {"a": "action", "s": "stage", "r": "reason", "x": "cancelled", "e": "effects"}
            self.repairs.append(SimpleNamespace(**{v: p[k] for k, v in keys.items()}))
            rows = [len(self.repairs)]
        elif "insert into app.events" in sql:
            self.events.append(p)
            rows = [len(self.events)]
        elif "from app.case_repairs" in sql:
            rows = self.repairs
        else:
            known = ("pg_advisory", "from app.users", "from app.missing_approvals")
            assert any(k in sql for k in known), sql
        return SimpleNamespace(
            all=lambda: rows,
            __iter__=lambda: iter(rows),
            scalar_one=lambda: rows[0],
            scalar_one_or_none=lambda: rows[0],
        )


class Case:
    """A running case of one release, and what the API does to it."""

    def __init__(self, client: httpx.Client, row: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rest, self.row, self.vault = client, row, Vault()
        self.code = f"T-{uuid.uuid4().hex[:6]}"
        params = {"deploymentId": row.deployment_id, "key": row.process_keys["store_launch"]}
        (found,) = client.get("/process-definition", params=params).json()
        given = {
            "initiator_groups": {"value": ",bd__L1,legal__L1,"},
            "initiator": {"value": "asha"},
            "shops_count": {"value": 2, "type": "Integer"},
        }
        started = client.post(
            f"/process-definition/{found['id']}/start",
            json={"businessKey": self.code, "variables": given},
        )
        assert started.status_code == 200, started.text
        self.main = started.json()["id"]
        self.slug = row.process_keys["store_launch"].removeprefix("zm_").split("__")[0]
        self.case = tasks.Case(
            uuid.uuid4(), self.code, "store_launch", row.version, self.main, datetime.now(UTC)
        )

        async def stored(_conn: Any, versions: Any) -> dict[int, Any]:
            return {v: row.workflow for v in versions}

        async def by_code(_conn: Any, _codes: Any) -> dict[str, Any]:
            return {self.code: self.case}

        async def none(*_: Any) -> set[str]:
            return set()

        async def the_one(*_: Any) -> list[str]:
            return [self.main]

        monkeypatch.setattr(tasks, "_workflows", stored)
        monkeypatch.setattr(tasks, "_cases_by_code", by_code)
        monkeypatch.setattr(repair, "_repaired_ids", none)
        monkeypatch.setattr(hooks, "_held", none)
        monkeypatch.setattr(uniques, "live", none)
        monkeypatch.setattr(cases, "instances", the_one)

    def on(self, call: Any) -> Any:
        async def run() -> Any:
            engine = OperatonClient(REST, auth=AUTH, client="test", timeout=30)
            try:
                return await call(
                    SimpleNamespace(
                        operaton=engine, db=self.vault, client=SimpleNamespace(slug=self.slug)
                    )
                )
            finally:
                await engine.aclose()

        return asyncio.run(run())

    def do(self, action: str, stage_: str, step: str | None = None, **kw: Any) -> Any:
        body = repair.RepairIn(action=action, stage=stage_, step=step, reason="Wrong rent")  # type: ignore[arg-type]
        me = uuid.uuid4()
        told = self.on(
            lambda c: repair.preview(c, me, "owner", self.code, action, stage_, step=step)
        )  # type: ignore[arg-type]  # noqa: E501
        self.on(lambda c: repair.repair(c, me, "owner", self.code, body, **kw))
        return told

    def paused(self, step: str) -> str | None:
        return self.on(lambda c: rework.paused(c, self.case, self.row.workflow, step))  # type: ignore[no-any-return]

    def steps(self) -> list[str]:
        found = self.on(lambda c: repair.steps(c, uuid.uuid4(), "owner", self.code))
        return [s.step for s in found]

    def done(self, *steps: Any) -> None:
        for s in steps:
            key, values = s if isinstance(s, tuple) else (s, {})
            complete(self.rest, self.code, key, **values)

    def one(self, step: str) -> None:
        """One item's step of the for-each."""
        found = [t for t in self.tasks() if t["taskDefinitionKey"] == step]
        self.rest.post(f"/task/{found[0]['id']}/complete", json={}).raise_for_status()

    def tasks(self) -> list[dict[str, Any]]:
        params = {"processInstanceBusinessKey": self.code}
        return self.rest.get("/task", params=params).json()  # type: ignore[no-any-return]

    def ids(self) -> dict[str, str]:
        return {t["taskDefinitionKey"]: t["id"] for t in self.tasks()}

    def opens(self, *keys: str) -> None:
        want = sorted(keys)
        assert eventually(lambda: open_keys(self.rest, self.code), lambda k: k == want) == want

    def finish(self) -> list[str]:
        """Do every step that opens, until the case completes."""
        did: list[str] = []
        while keys := eventually(lambda: open_keys(self.rest, self.code), wait=3):
            assert len(did) < 40, did
            self.one(keys[0]) if keys[0] == "a4" else self.done((keys[0], APPROVED))
            did.append(keys[0])
        path = f"/history/process-instance/{self.main}"
        state = eventually(lambda: self.rest.get(path).json()["state"], lambda s: s != "ACTIVE")
        assert state == "COMPLETED", did
        return did


@pytest.fixture
def start(rest: httpx.Client, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:  # noqa: F811
    made: list[Any] = []

    def one(document: dict[str, Any]) -> Case:
        made.append(releases(rest, document))
        return Case(rest, next(made[-1]).old, monkeypatch)

    yield one
    for m in made:
        next(m, None)


def test_only_the_step_opens_again_and_the_stage_after_it_starts_once(start: Any) -> None:
    """AC 1: A1 reopened while A3, A4 and B1 are open: they stay as they are, A1 is a real step
    again, and its second approval starts no second B1."""
    c = start(doc())
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    before = c.ids()
    seen = c.do("step", "a", "a1")
    assert [x.name for x in seen.cancels] == ["A2"]
    assert "B has already started and keeps going" in seen.notes
    assert seen.told == ["B1: whoever can take it"]
    c.opens("a1", "a3", "a4", "a4", "b1")
    after = c.ids()
    assert {k: after[k] for k in ("a3", "b1")} == {k: before[k] for k in ("a3", "b1")}
    assert after["a1"] != before.get("a1")
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")  # one B1, the same
    assert c.ids()["b1"] == before["b1"]
    [event] = c.vault.events  # AC 4: B1's holder is told, by name and why
    assert (event["kind"], event["tid"]) == ("step_reopened", before["b1"])
    assert event["payload"]["of"] == "A1 in A"
    assert event["payload"]["reason"] == "Wrong rent"
    did = c.finish()
    assert (did.count("b1"), did.count("c1"), did.count("d1")) == (1, 1, 1)


def test_a_paused_stage_waits_for_the_approval(start: Any) -> None:
    """AC 2: B1 stays open, and can't be submitted until A1 is approved again."""
    c = start(doc("pause"))
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    assert c.paused("b1") is None
    seen = c.do("step", "a", "a1")
    assert any(n.startswith("B is paused") for n in seen.notes)
    c.opens("a1", "a3", "a4", "a4", "b1")
    assert c.paused("b1") == "Paused until A1 in A is done again: Wrong rent"
    assert c.paused("a3") is None
    c.done("a1")
    assert c.paused("b1") is not None  # done, not approved yet
    c.done(A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    assert c.paused("b1") is None
    c.finish()


def test_a_restarted_stage_starts_again_after_the_approval(start: Any) -> None:
    """AC 3, the engine's side: B is cancelled, also past its first step, and starts once A1 is
    approved again."""
    c = start(doc("restart"))
    c.done("a1", A1_OK, "b1")
    c.opens("a2", "a3", "a4", "a4", "b2")
    seen = c.do("step", "a", "a1")
    assert [x.name for x in seen.cancels] == ["A2", "B2"]
    c.opens("a1", "a3", "a4", "a4")
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    did = c.finish()
    assert (did.count("b1"), did.count("c1")) == (1, 1)


def test_a_stage_that_has_not_started_waits_again(start: Any) -> None:
    d = doc()
    stages = d["flows"][0]["stages"]
    stages.append(stage("x", task("x1")))
    stages[1]["after"].append("x")
    c = start(d)
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "x1")
    assert "B hasn't started: it waits until A1 in A is done again" in c.do("step", "a", "a1").notes
    c.opens("a1", "a3", "a4", "a4", "x1")
    c.done("x1")
    c.opens("a1", "a3", "a4", "a4")  # not on X alone
    assert c.finish().count("b1") == 1


def test_a_stage_waiting_for_its_rule_goes_back_to_its_gate(start: Any) -> None:
    """Issue 483: B's trigger is met and its `run_if` isn't. Reopening A1 takes the trigger back,
    so B may not start on its rule alone; and it starts once, on A1's new answer."""
    d = doc()
    d["fields"]["score"] = {"type": "number", "label": "Score"}
    d["forms"]["a1"] = {"sections": [{"key": "s", "title": "S", "rows": [[{"field": "score"}]]}]}
    stages = d["flows"][0]["stages"]
    stages[0]["tasks"][0]["lanes"][0][0]["form"] = "a1"
    stages[1] |= {"if_not_met": "wait", "run_if": {"field": "score", "op": "gt", "value": 50}}
    c = start(d)

    def score(value: int) -> None:
        body = {"variables": {"score": {"value": value, "type": "Integer"}}}
        c.rest.post(f"/task/{c.ids()['a1']}/complete", json=body).raise_for_status()

    def at_rule() -> int:
        params = {"processInstanceIds": c.main, "activityIdIn": "unruled_b"}
        return len(c.rest.get("/process-instance", params=params).json())

    c.opens("a1", "a3", "a4", "a4")
    score(10)
    c.done(A1_OK)
    c.opens("a2", "a3", "a4", "a4")
    assert eventually(at_rule) == 1
    assert any(n.startswith("B hasn't started") for n in c.do("step", "a", "a1").notes)
    assert at_rule() == 0
    path = f"/process-instance/{c.main}/variables/score"
    c.rest.put(path, json={"value": 90, "type": "Integer"}).raise_for_status()
    c.opens("a1", "a3", "a4", "a4")  # the rule holds now, the trigger doesn't
    score(80)
    c.done(A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    assert c.finish().count("b1") == 1


def test_a_step_reopens_from_its_approval_the_join_and_past_it(start: Any) -> None:
    c = start(doc())
    c.done("a1")
    assert c.steps() == ["a1"]
    c.do("step", "a", "a1")  # its approval is open: that goes
    c.opens("a1", "a3", "a4", "a4")
    c.done("a1", A1_OK, "a2")
    assert c.steps() == ["a1", "a2"]
    c.do("step", "a", "a1")  # its lane waits at the join
    c.opens("a1", "a3", "a4", "a4", "b1")
    c.done("a1", A1_OK, "a2", "a3")
    c.one("a4")
    c.one("a4")
    c.opens("a5", "b1")
    assert c.steps() == ["a1", "a2", "a3"]  # not A4, done for each shop
    seen = c.do("step", "a", "a2")  # past the join: A5 comes again, the other lanes don't
    assert [x.name for x in seen.cancels] == ["A5"]
    c.opens("a2", "b1")
    c.done("a2")
    c.opens("a5", "b1")
    c.finish()


def test_what_cannot_be_reopened_is_refused_and_changes_nothing(start: Any) -> None:
    c = start(doc())

    def refused(stage_: str, step: str) -> str:
        with pytest.raises(Conflict) as e:
            c.do("step", stage_, step)
        return str(e.value.detail)

    c.opens("a1", "a3", "a4", "a4")
    assert refused("a", "a1") == "That step is open already"
    assert "nothing to reopen" in refused("a", "a2")
    assert "nothing to reopen" in refused("a", "a5")
    c.one("a4")
    assert "once for each item" in refused("a", "a4")
    assert "isn't running" in refused("c", "c1")
    c.opens("a1", "a3", "a4")
    c.done("a1", A1_OK, "a2", "a3")
    c.one("a4")
    c.done("a5")
    c.opens("b1", "c1", "s1", "s2")
    assert "move the case back to it instead" in refused("a", "a1")  # A has finished
    assert c.vault.repairs == []


def test_a_step_inside_a_sub_flow_reopens(start: Any) -> None:
    c = start(doc())
    c.done("a1", A1_OK, "a2", "a3")
    c.one("a4")
    c.one("a4")
    c.done("a5")
    c.done("s1")
    c.opens("b1", "c1", "s2")
    assert "s1" in c.steps()
    c.do("step", "s", "s1")
    c.opens("b1", "c1", "s1", "s2")
    c.done("s1", "s2")
    c.opens("b1", "c1", "s3")
    c.finish()


def test_an_approval_that_stands_is_not_asked_again(start: Any) -> None:
    c = start(doc(keep=True))
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    assert "A1 keeps its approval" in c.do("step", "a", "a1").notes
    c.done("a1")
    c.opens("a2", "a3", "a4", "a4", "b1")
    assert "A1 keeps its approval" in c.do("step", "a", "a1").notes  # each time
    c.done("a1")
    c.opens("a2", "a3", "a4", "a4", "b1")
    c.do("step", "a", "a1")
    c.do("move", "a", restart_running=True)  # the whole stage: asked again
    c.opens("a1", "a3", "a4", "a4", "b1")
    c.done("a1")
    c.opens("a1__appr_legal_L1", "a3", "a4", "a4", "b1")
    c.finish()


def test_a_kept_approval_is_asked_again_when_a_later_step_sends_back(start: Any) -> None:
    d = doc(keep=True)
    a2 = d["flows"][0]["stages"][0]["tasks"][0]["lanes"][0][1]
    a2["outcomes"] = [{"id": "ok", "label": "OK"}, {"id": "redo", "label": "Redo", "to": "a1"}]
    c = start(d)
    c.done("a1", A1_OK)
    c.do("step", "a", "a1")
    c.done("a1")
    c.opens("a2", "a3", "a4", "a4", "b1")
    c.done(("a2", {"a2_outcome": "redo"}))
    c.opens("a1", "a3", "a4", "a4", "b1")
    c.done("a1")
    c.opens("a1__appr_legal_L1", "a3", "a4", "a4", "b1")
    c.done(A1_OK)
    assert "A1 keeps its approval" in c.do("step", "a", "a1").notes


@pytest.mark.parametrize("how", ["pause", "restart"])
def test_moving_a_whole_stage_back_follows_the_setting_too(start: Any, how: str) -> None:
    c = start(doc(how))
    c.done("a1", A1_OK, "a2", "a3")
    c.one("a4")
    c.one("a4")
    c.done("a5")
    c.opens("b1", "c1", "s1", "s2")
    c.do("move", "a")
    b = ["b1"] if how == "pause" else []
    # C has a gate of its own and says nothing: it keeps going; the sub-flow runs after A
    c.opens("a1", "a3", "a4", "a4", "c1", *b)
    assert (c.paused("b1") is not None) == (how == "pause")
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1", "c1")
    assert c.paused("b1") is None
    # the end's join held no old token of A's: the case completes
    assert c.finish().count("s3") == 1


def step_doc() -> dict[str, Any]:
    """Issue 548: A, whose A3 waits for A1 beside it and B0, and B beside A, whose B1 waits for A1
    and A2."""
    d = doc()
    on = {k: {"stage": k[0], "step": k} for k in ("a1", "a2", "b0")}
    a3 = task("a3", after=[on["a1"], on["b0"]], if_not_met="skip")
    b1 = task("b1", after=[on["a1"], on["a2"]], if_not_met="skip")
    d["flows"][0]["stages"] = [
        stage("a", {"key": "p", "lanes": [[task("a1")], [task("a2")], [a3], [task("a4")]]}),
        stage("b", {"key": "q", "lanes": [[task("b0")], [b1]]}),
    ]
    d["subflows"] = {}
    return d


def test_a_step_waiting_for_a_reopened_step_waits_again(start: Any) -> None:
    c = start(step_doc())
    c.opens("a1", "a2", "a4", "b0")
    c.done("a1")  # its lane ends too, which A3 reads
    said = c.do("step", "a", "a1").notes
    # neither had started, nor was any of their triggers but this one met
    assert sum("hasn't started: it waits until A1 in A is done again" in n for n in said) == 2
    c.done("a2", "b0")
    time.sleep(1)
    c.opens("a1", "a4")  # neither opened, nor skipped
    c.done("a1")
    c.opens("a3", "a4", "b1")
    assert sorted(c.finish()) == ["a3", "a4", "b1"]


def test_a_step_that_started_on_a_reopened_step_keeps_going(start: Any) -> None:
    c = start(step_doc())
    c.done("a1", "a2")
    c.opens("a4", "b0", "b1")
    told = c.do("step", "a", "a1")
    assert "B1 in B has already started and keeps going" in told.notes
    assert [t.split(":")[0] for t in told.told] == ["B1"]  # not B0, which didn't wait for it
    c.opens("a1", "a4", "b0", "b1")
    c.done("b1", "a1", "b0")
    c.opens("a3", "a4")
    c.done("a3")
    assert "B1 in B has finished and stays as it is" in c.do("step", "a", "a2").notes
    assert sorted(c.finish()) == ["a2", "a4"]


def test_a_whole_stage_moved_back_takes_its_steps_marks_back(start: Any) -> None:
    c = start(step_doc())
    c.done("a1")
    c.do("move", "a", restart_running=True)
    c.opens("a1", "a2", "a4", "b0")
    c.done("a2", "b0")
    time.sleep(1)
    c.opens("a1", "a4")
    c.done("a1")
    c.opens("a3", "a4", "b1")
    c.finish()


def test_a_finished_stage_moved_back_beside_another_still_completes(start: Any) -> None:
    """The token its first run left at the end's join kept the case open for ever."""
    d = doc()
    d["flows"][0]["stages"] = [
        stage("a", task("a1")),
        stage("b", task("b1"), after=[{"stage": "a", "step": "a1"}]),
    ]
    d["subflows"] = {}
    c = start(d)
    c.done("a1")
    c.opens("b1")
    c.do("move", "a")
    c.opens("a1", "b1")
    assert sorted(c.finish()) == ["a1", "b1"]


def test_a_case_of_an_older_release_goes_on_as_the_default(start: Any) -> None:
    """Schema 8 has no `if_reopened`, and its step's mark says "ended"."""
    d = doc(version=8)
    d["flows"][0]["stages"][2].pop("if_not_met")
    c = start(d)
    c.row.workflow["schema_version"] = 8
    c.done("a1", A1_OK)
    c.opens("a2", "a3", "a4", "a4", "b1")
    assert "B has already started and keeps going" in c.do("step", "a", "a1").notes
    c.opens("a1", "a3", "a4", "a4", "b1")
    assert c.paused("b1") is None
    assert c.finish().count("b1") == 1
