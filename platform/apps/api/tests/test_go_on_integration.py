"""Issue 775 over HTTP on the local stack: `pytest -m integration` after scripts/dev-up.sh.

In one stage Legal's A1, Costing and Fees run at once; Sup (Legal L3) may let the case go on
without Costing or Fees. Then comes B, whose B2 is skipped on a fee over 1000. A site in Pune goes
on to C: C0, then C1 beside C_COST, which answers itself when it is late, then C2, whose approver
may send it back to C0."""

import asyncio
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from zm_api import migration, rework
from zm_api.operaton import OperatonClient
from zm_api.publish import publish
from zm_worker import notify

from .conftest import eventually
from .test_publish import engine_client, vault_sql
from .test_step_holder_integration import ANSWER, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "dev": [("legal", 1)],
    "lena": [("legal", 2)],
    "sup": [("legal", 3)],
}
SUP = {"department": "legal", "level": 3}
REASON = "Opening on Monday"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    flow = doc["flows"][0]
    (one,) = flow["stages"][0]["tasks"]
    for key in ("cost", "fee"):
        doc["fields"][key] = {"type": "number", "label": key.title()}
        section = {"key": "main", "title": "Main", "rows": [[{"field": key}]]}
        doc["forms"][f"{key}_form"] = {"sections": [section]}

    def step(key: str, **more: Any) -> dict[str, Any]:
        return {**one, "id": key, "name": key.upper(), **more}

    late = {"go_on_without": [SUP]}
    lanes = [
        [step("a1")],
        [step("costing", form="cost_form", **late)],
        [step("fees", form="fee_form", **late)],
    ]
    flow["stages"][0]["tasks"] = [{"key": "at_once", "lanes": lanes}]
    dear = {"field": "fee", "op": "gt", "value": 1000}
    flow["stages"].append(
        {
            "key": "b",
            "name": "B",
            "department": "legal",
            "after": ["statutory"],
            "tasks": [step("b1"), step("b2", skip_if=dear)],
        }
    )
    timed = {
        "outcomes": [{"id": "ok", "label": "OK"}, {"id": "no", "label": "No"}],
        "sla": {"due": "P1D", "on_breach": {"after": "P1D", "do": "outcome", "outcome": "ok"}},
    }
    back = {
        "chain": [{"approver": {"department": "legal", "level": 2}}],
        "allow_reject": False,
        "send_back_to": "c0",
    }
    flow["stages"].append(
        {
            "key": "c",
            "name": "C",
            "department": "legal",
            "after": ["b"],
            "run_if": {"field": "city", "op": "eq", "value": "Pune"},
            "tasks": [
                step("c0"),
                {"key": "c_lanes", "lanes": [[step("c1")], [step("c_cost", **late, **timed)]]},
                step("c2", approval=back),
            ],
        }
    )
    flow["repair_by"] = [SUP]
    flow["controls"]["close"] = {"who": [SUP]}
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE) as w:
        try:
            yield w
        finally:  # the release change's, which hold the releases the clean-up deletes
            vault_sql("pilot", "delete from app.case_migrations")


def opens(code: str, *keys: str) -> dict[str, str]:
    """Every open step of the case, once they are `keys` and no other."""

    def now() -> list[tuple[str, str]]:
        with engine_client("pilot") as op:
            found = op.get("task", params={"processInstanceBusinessKey": code}).json()
        return sorted((t["taskDefinitionKey"], t["id"]) for t in found)

    found = eventually(now, lambda ts: [k for k, _ in ts] == sorted(keys))
    assert [k for k, _ in found] == sorted(keys)
    return dict(found)


def press(w: World, code: str, step: str = "costing", who: str = "sup") -> Any:
    body = {"step": step, "reason": REASON}
    return w.http.post(f"/app/cases/{code}/go-on", json=body, headers=w.auth(who))


def repair(w: World, code: str, action: str, stage: str = "statutory") -> None:
    body = {"action": action, "stage": stage, "reason": "again"}
    done = w.http.post(f"/app/cases/{code}/repair", json=body, headers=w.auth("sup"))
    assert done.status_code == 200, done.text


def page(w: World, code: str, who: str = "sup") -> dict[str, Any]:
    found = w.http.get(f"/app/cases/{code}", headers=w.auth(who))
    assert found.status_code == 200, found.text
    out: dict[str, Any] = found.json()
    return out


def rows(code: str) -> int:
    found = vault_sql(
        "pilot",
        "select count(*) from app.events e join app.cases c on c.id = e.case_id"
        " where c.code = %s and e.kind = 'went_on'",
        code,
    )
    return int(found[0][0])


def late(w: World, fee: int | None = 10) -> tuple[str, dict[str, str]]:
    """A case that waits for Costing alone (`fee` None: for both)."""
    code = w.start()
    now = opens(code, "a1", "costing", "fees")
    w.ok("asha", now["a1"], "submit", values=ANSWER)
    if fee is None:
        return code, opens(code, "costing", "fees")
    w.ok("bina", now["fees"], "submit", values={"fee": fee})
    return code, opens(code, "costing")


def over(code: str) -> bool:
    with engine_client("pilot") as op:
        left = eventually(
            lambda: op.get("process-instance", params={"businessKey": code}).json(),
            lambda found: found == [],
        )
    return left == []


def test_the_case_goes_on_and_the_step_comes_in_later(world: World) -> None:
    """AC 1 and 4: one press opens B once, Costing stays open, its value is saved later and
    nothing opens twice."""
    code, now = late(world)
    assert [g["step"] for g in page(world, code)["go_on"]] == ["costing"]
    world.ok("dev", now["costing"], "claim")
    assert press(world, code).status_code == 200
    after = opens(code, "b1", "costing")
    assert after["costing"] == now["costing"]

    shown = page(world, code)
    assert shown["go_on"] == []
    (line,) = [e for e in shown["events"] if e["kind"] == "went_on"]
    assert (line["task_name"], line["reason"]) == ("COSTING", REASON)
    assert line["by"] == world.ids["sup"] and line["label"]

    async def tell() -> None:
        async with Stack() as stack:
            await notify.send(await stack.ctx(world.slug), None)

    asyncio.run(tell())
    told = vault_sql(
        "pilot",
        "select n.user_id::text, n.title from app.notifications n join app.events e"
        " on e.id = n.event_id join app.cases c on c.id = n.case_id"
        " where c.code = %s and n.channel = 'in_app' and e.kind = 'went_on'",
        code,
    )
    title = f"{code} went on without COSTING, which you can still do: {REASON}"
    assert told == [(world.ids["dev"], title)]

    world.ok("dev", after["costing"], "submit", values={"cost": 77})
    assert opens(code, "b1") == {"b1": after["b1"]}
    saved = vault_sql(
        "pilot",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'cost'",
        code,
    )
    assert saved == [(77,)]
    world.ok("asha", after["b1"], "submit", values=ANSWER)
    world.ok("asha", opens(code, "b2")["b2"], "submit", values=ANSWER)
    assert over(code)


def test_on_time_the_stage_waits_for_it(world: World) -> None:
    code, now = late(world)
    world.ok("bina", now["costing"], "submit", values={"cost": 5})
    opens(code, "b1")
    refused = press(world, code)
    assert refused.status_code == 409 and "isn't open any more" in refused.json()["detail"]
    assert rows(code) == 0


def test_someone_not_named_is_refused(world: World) -> None:
    """AC 2, over the API: they aren't offered it either."""
    code, _ = late(world)
    assert page(world, code, "lena")["go_on"] == []
    refused = press(world, code, who="lena")
    assert refused.status_code == 403, refused.text
    opens(code, "costing")
    assert rows(code) == 0
    assert press(world, code, step="a1").status_code == 404


def test_a_rule_that_needs_its_value_refuses_and_names_it(world: World) -> None:
    """AC 3: B2's condition reads the fee; nothing of the press is saved or told."""
    code, now = late(world, fee=None)
    refused = press(world, code, step="fees")
    assert refused.status_code == 409
    assert "Fee (needed by B2)" in refused.json()["detail"]
    assert rows(code) == 0
    opens(code, "costing", "fees")
    # with the fee in, the case goes on without Costing and the fee skips B2
    world.ok("bina", now["fees"], "submit", values={"fee": 5000})
    assert press(world, code).status_code == 200
    world.ok("asha", opens(code, "b1", "costing")["b1"], "submit", values=ANSWER)
    assert over(code)  # B was the last stage: Costing closes with the case


def test_pressed_before_the_other_lane_is_done(world: World) -> None:
    code = world.start()
    now = opens(code, "a1", "costing", "fees")
    world.ok("bina", now["fees"], "submit", values={"fee": 10})
    assert press(world, code).status_code == 200
    world.ok("asha", opens(code, "a1", "costing")["a1"], "submit", values=ANSWER)
    opens(code, "b1", "costing")


def test_pressed_four_times_at_once_it_happens_once(world: World) -> None:
    code, _ = late(world)
    with ThreadPoolExecutor(4) as pool:
        said = [f.result().status_code for f in [pool.submit(press, world, code) for _ in range(4)]]
    assert said == [200] * 4
    opens(code, "b1", "costing")
    assert rows(code) == 1


def test_a_press_beside_the_submit(world: World) -> None:
    """Whichever is first: B opens once, and the value is saved."""
    for _ in range(4):
        code, now = late(world)
        with ThreadPoolExecutor(2) as pool:
            done = pool.submit(world.post, "bina", now["costing"], "submit", values={"cost": 9})
            pressed = pool.submit(press, world, code)
        assert done.result().status_code == 200, done.result().text
        assert pressed.result().status_code in (200, 409), pressed.result().text
        opens(code, "b1")
        assert rows(code) == (pressed.result().status_code == 200)


def test_the_engine_down_or_its_answer_lost(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Down: nothing is saved. Its answer lost: pressed again, it is saved and told once."""
    code, _ = late(world)
    real = OperatonClient.set_variable

    async def down(*_: Any) -> None:
        raise RuntimeError("down")

    async def lost(self: OperatonClient, *args: Any) -> None:
        await real(self, *args)
        raise RuntimeError("the answer was lost")

    for broken, left in ((down, ("costing",)), (lost, ("b1", "costing"))):
        monkeypatch.setattr(OperatonClient, "set_variable", broken)
        assert press(world, code).status_code == 500
        monkeypatch.setattr(OperatonClient, "set_variable", real)
        opens(code, *left)
        assert rows(code) == 0
        assert [g["step"] for g in page(world, code)["go_on"]] == ["costing"]
    assert press(world, code).status_code == 200
    assert page(world, code)["go_on"] == []
    assert press(world, code).status_code == 200
    opens(code, "b1", "costing")
    assert rows(code) == 1


def test_a_paused_stage_waits(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """What its stage started on was reopened (`if_reopened: pause`): no step of it is done now."""
    code, _ = late(world)

    async def why(*_: Any) -> str:
        return "Paused until LOI is done again"

    with monkeypatch.context() as m:
        m.setattr(rework, "paused", why)
        refused = press(world, code)
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Paused until LOI is done again"
    assert rows(code) == 0
    opens(code, "costing")


def test_a_held_case_waits(world: World) -> None:
    code, _ = late(world)
    for action, status in (("hold", 409), ("resume", 200)):
        done = world.http.post(
            f"/app/cases/{code}/{action}", json={"reason": "x"}, headers=world.auth("sup")
        )
        assert done.status_code == 200, done.text
        assert bool(page(world, code)["go_on"]) == (action == "resume")
        assert press(world, code).status_code == status


def test_a_case_that_ends_takes_the_open_step_with_it(world: World) -> None:
    code, _ = late(world)
    assert press(world, code).status_code == 200
    world.ok("asha", opens(code, "b1", "costing")["b1"], "submit", values=ANSWER)
    world.ok("asha", opens(code, "b2", "costing")["b2"], "submit", values=ANSWER)
    assert over(code)


def test_a_stage_done_again_waits_for_it_again(world: World) -> None:
    """Moved back to its stage, the case has each step once, and waits for Costing until it goes
    on again."""
    code, _ = late(world)
    assert press(world, code).status_code == 200
    opens(code, "b1", "costing")
    repair(world, code, "move")
    now = opens(code, "a1", "costing", "fees")
    world.ok("asha", now["a1"], "submit", values=ANSWER)
    world.ok("bina", now["fees"], "submit", values={"fee": 10})
    opens(code, "costing")
    assert [g["step"] for g in page(world, code)["go_on"]] == ["costing"]
    assert press(world, code).status_code == 200
    opens(code, "b1", "costing")
    assert rows(code) == 2


def test_a_skipped_stage_closes_it(world: World) -> None:
    code, _ = late(world)
    repair(world, code, "skip")
    opens(code, "b1")


def to_c(w: World) -> tuple[str, dict[str, str]]:
    """A case in C, with both lanes open."""
    code = w.start(city="Pune")
    now = opens(code, "a1", "costing", "fees")
    w.ok("asha", now["a1"], "submit", values=ANSWER)
    w.ok("bina", now["costing"], "submit", values={"cost": 1})
    w.ok("bina", now["fees"], "submit", values={"fee": 5000})
    w.ok("asha", opens(code, "b1")["b1"], "submit", values=ANSWER)
    w.ok("asha", opens(code, "c0")["c0"], "submit", values=ANSWER)
    return code, opens(code, "c1", "c_cost")


def in_pune(w: World) -> tuple[str, dict[str, str]]:
    """A case that waits in C for C_COST alone."""
    code, now = to_c(w)
    w.ok("asha", now["c1"], "submit", values=ANSWER)
    return code, opens(code, "c_cost")


def test_sent_back_in_its_own_stage_it_waits_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stage's process is the same, and the step is open still: it isn't opened twice, and each
    time is told, also where the engine's answer is lost the second time."""
    code, _ = in_pune(world)
    assert press(world, code, "c_cost").status_code == 200
    assert page(world, code)["go_on"] == []
    world.ok("asha", opens(code, "c2", "c_cost")["c2"], "submit", values=ANSWER)

    def asked() -> list[str]:
        mine = world.http.get("/app/tasks", params={"case": code}, headers=world.auth("lena"))
        return [t["id"] for t in mine.json() if t["form_key"].startswith("zm:c2__appr")]

    (check,) = eventually(asked)
    world.ok("lena", check, "submit", outcome="send_back", values={}, comment="again")
    world.ok("asha", opens(code, "c0", "c_cost")["c0"], "submit", values=ANSWER)
    world.ok("asha", opens(code, "c1", "c_cost")["c1"], "submit", values=ANSWER)
    opens(code, "c_cost")
    assert [g["step"] for g in page(world, code)["go_on"]] == ["c_cost"]
    real = OperatonClient.set_variable

    async def lost(self: OperatonClient, *args: Any) -> None:
        await real(self, *args)
        raise RuntimeError("the answer was lost")

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "set_variable", lost)
        assert press(world, code, "c_cost").status_code == 500
    opens(code, "c2", "c_cost")
    assert rows(code) == 1
    assert press(world, code, "c_cost").status_code == 200
    assert rows(code) == 2


def test_moved_back_after_it_went_on_in_a_stage_still_running(world: World) -> None:
    """The stage is cut short, and the step goes with it: it opens again with the stage."""
    code, _ = in_pune(world)
    assert press(world, code, "c_cost").status_code == 200
    opens(code, "c2", "c_cost")
    repair(world, code, "move", "b")
    world.ok("asha", opens(code, "b1")["b1"], "submit", values=ANSWER)
    world.ok("asha", opens(code, "c0")["c0"], "submit", values=ANSWER)
    now = opens(code, "c1", "c_cost")
    world.ok("asha", now["c1"], "submit", values=ANSWER)
    opens(code, "c_cost")
    world.ok("bina", now["c_cost"], "submit", values=ANSWER, outcome="ok")
    opens(code, "c2")


@pytest.mark.parametrize("c1_done", [False, True])
def test_a_step_before_the_lanes_reopened_while_they_wait(world: World, c1_done: bool) -> None:
    """Its gate goes with the lanes: they meet once, and nothing is left behind."""
    code, now = in_pune(world) if c1_done else to_c(world)
    body = {"action": "step", "stage": "c", "step": "c0", "reason": "again"}
    done = world.http.post(f"/app/cases/{code}/repair", json=body, headers=world.auth("sup"))
    assert done.status_code == 200, done.text
    world.ok("asha", opens(code, "c0", "c_cost")["c0"], "submit", values=ANSWER)
    world.ok("asha", opens(code, "c1", "c_cost")["c1"], "submit", values=ANSWER)
    world.ok("bina", now["c_cost"], "submit", values=ANSWER, outcome="ok")
    world.ok("asha", opens(code, "c2")["c2"], "submit", values=ANSWER)

    def asked() -> list[str]:
        mine = world.http.get("/app/tasks", params={"case": code}, headers=world.auth("lena"))
        return [t["id"] for t in mine.json() if t["form_key"].startswith("zm:c2__appr")]

    (check,) = eventually(asked)
    world.ok("lena", check, "submit", outcome="approve", values={})
    assert over(code)


def test_a_press_beside_its_deadline(world: World) -> None:
    """The step answers itself as somebody presses: C2 opens once, whichever is first."""
    for _ in range(3):
        code, now = in_pune(world)
        with engine_client("pilot") as op:
            at = op.get(f"task/{now['c_cost']}").json()["processInstanceId"]
            jobs = op.get("job", params={"processInstanceId": at}).json()
            (timer,) = [j["id"] for j in jobs]
            with ThreadPoolExecutor(2) as pool:
                fired = pool.submit(op.post, f"job/{timer}/execute")
                pressed = pool.submit(press, world, code, "c_cost")
            assert pressed.result().status_code in (200, 409), pressed.result().text
            if fired.result().status_code != 204:  # it lost the race: the engine tries it again
                op.post(f"job/{timer}/execute")
        opens(code, "c2")


def test_a_reopened_case_has_the_step_once(world: World) -> None:
    code, _ = late(world)
    assert press(world, code).status_code == 200
    opens(code, "b1", "costing")
    closed = world.http.post(
        f"/app/cases/{code}/close", json={"reason": "x"}, headers=world.auth("sup")
    )
    assert closed.status_code == 200, closed.text
    opens(code)
    repair(world, code, "reopen", "b")
    now = opens(code, "b1", "costing")
    assert page(world, code)["go_on"] == []
    world.ok("bina", now["costing"], "submit", values={"cost": 3})
    opens(code, "b1")


def test_reopened_past_a_stage_nobody_went_on_from(world: World) -> None:
    """The case was closed while it waited: the step is behind it, and doesn't come back."""
    code, _ = late(world)
    closed = world.http.post(
        f"/app/cases/{code}/close", json={"reason": "x"}, headers=world.auth("sup")
    )
    assert closed.status_code == 200, closed.text
    opens(code)
    repair(world, code, "reopen", "b")
    opens(code, "b1")


def test_a_release_change_keeps_both_states(world: World) -> None:
    """Moved to a new release, a case that waits can still go on, and one that did goes on once.
    What the new release hides isn't named on a case of the old one either. Last in the file: its
    release stays."""
    stays, _ = late(world, fee=None)
    waits, _ = late(world)
    went, _ = late(world)
    assert press(world, went).status_code == 200
    opens(went, "b1", "costing")
    doc = workflow()
    doc["flows"][0]["stages"][1]["tasks"][1]["name"] = "B2 renamed"
    (secret,) = doc["forms"]["fee_form"]["sections"]
    secret["visible_to"] = ["budget"]

    async def go() -> list[str]:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
            await publish(ctx, stack.registry.engine(), None)
            move = await migration.start(ctx, 1, [waits, went], None)
            for _ in range(60):
                move = (await migration.moves(ctx))[0]
                if move.status != "running":
                    break
                await asyncio.sleep(0.5)
            return [move.status]

    assert asyncio.run(go()) == ["done"]
    versions = vault_sql(
        "pilot", "select release_version from app.cases where code in (%s, %s)", waits, went
    )
    assert versions == [(2,), (2,)]
    refused = press(world, stays, step="fees")
    assert refused.status_code == 409
    assert "a detail you can't see (needed by B2)" in refused.json()["detail"]
    assert "Fee" not in refused.json()["detail"]
    assert page(world, went)["go_on"] == []
    assert [g["step"] for g in page(world, waits)["go_on"]] == ["costing"]
    assert press(world, waits).status_code == 200
    for code in (waits, went):
        now = opens(code, "b1", "costing")
        world.ok("bina", now["costing"], "submit", values={"cost": 4})
        opens(code, "b1")
        assert rows(code) == 1
