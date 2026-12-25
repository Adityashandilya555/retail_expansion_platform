"""A field two steps fill while both are open: the engine's rules go by the value the case has, on
the local stack: `pytest -m integration` after scripts/dev-up.sh. The unit side: test_one_value.py.
"""

import asyncio
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import tasks
from zm_api.errors import ServiceUnavailable
from zm_api.operaton import OperatonClient, OperatonError

from . import test_at_once_integration as _once
from .conftest import eventually
from .test_at_once_integration import World, env, sent, world  # noqa: F401
from .test_people import workflow as people_workflow
from .test_publish import engine_client, vault_sql
from .test_tasks import Stack

pytestmark = pytest.mark.integration

FIELDS = ("area", "shots")
"""`area`: asked before it is replaced (issue 477). `shots`: the last one wins."""


def workflow() -> dict[str, Any]:
    """Two flows; in both Build reads the fields, and has a step for each that is 3 or more.
    `store_launch`: Asha measures, then reports, while Finn's photo holds nothing (issue 507); all
    three fill the fields. `apart`: Asha's stage and Finn's run at once, and hers has one more step.
    """
    doc = people_workflow()
    doc["fields"] |= {
        "area": {"type": "number", "label": "Area"},
        "shots": {"type": "number", "label": "Shots", "on_conflict": "last_wins"},
    }
    rows = [[{"field": f}] for f in FIELDS]
    doc["forms"]["both"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}

    def step(key: str, dept: str, level: int = 1, **more: Any) -> dict[str, Any]:
        who = {"department": dept, "level": level}
        return {"id": key, "name": key.title(), "performer": who, **more}

    def stage(key: str, dept: str, tasks: list[Any], *after: str) -> dict[str, Any]:
        out = {"key": key, "name": key.title(), "department": dept, "tasks": tasks}
        return {**out, "after": list(after)} if after else out

    def build(p: str, *after: str) -> dict[str, Any]:
        lanes = [[step(f"{p}fit", "legal", 3)]] + [
            [step(f"{p}big_{f}", "legal", 3, skip_if={"field": f, "op": "lt", "value": 3})]
            for f in FIELDS
        ]
        return stage(f"{p}build", "legal", [{"key": f"{p}all", "lanes": lanes}], *after)

    launch = doc["flows"][0]
    launch["stages"] = [
        stage(
            "statutory",  # the pages of the template name it
            "design",
            [
                step("measure", "design", form="both"),
                step("photo", "budget", form="both", holds_stage=False),
                step("report", "design", form="both"),
            ],
        ),
        build("", "statutory"),
    ]
    design = [step("a_measure", "design", form="both"), step("a_report", "design")]
    costing = [step("a_photo", "budget", form="both")]
    apart = {
        **{k: v for k, v in launch.items() if k not in ("key", "name", "stages", "case_code")},
        "key": "apart",
        "name": "Apart",
        "stages": [
            stage("design", "design", design),
            stage("costing", "budget", costing),
            build("a_", "design", "costing"),
        ],
    }
    if "case_code" in launch:
        apart["case_code"] = launch["case_code"]
    doc["flows"].append(apart)
    return doc


@pytest.fixture(scope="module", autouse=True)
def flows() -> Iterator[None]:
    """`world` publishes these."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_once, "workflow", workflow)
        yield


def start(world: World, flow: str = "store_launch") -> str:  # noqa: F811
    body = {"flow": flow, "values": {"store_name": "Koramangala", "city": "Bengaluru"}}
    started = world.http.post("/app/cases", json=body, headers=world.auth("sup"))
    assert started.status_code == 201, started.text
    return str(started.json()["code"])


def saved(code: str, field: str) -> Any:
    ((value,),) = vault_sql(
        "pilot",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = %s order by v.at desc, v.id desc limit 1",
        code,
        field,
    )
    return value


def in_the_engine(code: str, field: str) -> set[Any]:
    """The field in every running instance of the case."""
    with engine_client("pilot") as op:
        found = op.get("process-instance", params={"businessKey": code}).json()
        each = [op.get(f"process-instance/{i['id']}/variables").json() for i in found]
    assert each
    return {v.get(field, {}).get("value") for v in each}


def send(world: World, who: str, step: Any, field: str, value: int) -> None:  # noqa: F811
    """Submit; asked first whether to replace a newer value, they keep their own."""
    answer = world.submit(who, step, step["seen"], **{field: value})
    if answer.status_code == 409:
        assert field == "area", answer.text
        (change,) = answer.json()["changed"]
        answer = world.submit(who, step, {field: change["seen"]}, **{field: value})
    assert answer.status_code == 200, answer.text


def went_by(world: World, code: str, field: str, value: int) -> None:  # noqa: F811
    """The case has `value`, and Build opened the step for a big one only when it is."""

    def opened() -> set[str]:
        names = {t["name"] for t in world.get("sup", f"/app/tasks?case={code}")}
        return names if "Fit" in names or "A_Fit" in names else set()

    names = eventually(opened)
    assert saved(code, field) == value
    assert in_the_engine(code, field) == {value}
    assert any(n.endswith(f"Big_{field.title()}") for n in names) == (value >= 3)


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("last", [2, 1])
def test_a_stages_step_after_a_side_step(world: World, field: str, last: int) -> None:  # noqa: F811
    """Measure leaves 1, the photo makes it 5, and the report, opened before that, says `last`: 1 is
    what it opened with, so to the engine nothing had changed."""
    code = start(world)
    first = world.step("asha", code)
    send(world, "asha", first, field, 1)
    photo, report = world.step("finn", code), world.step("asha", code)
    assert report["task"]["id"] != first["task"]["id"]
    send(world, "finn", photo, field, 5)
    assert in_the_engine(code, field) == {5}  # the open stage's too
    send(world, "asha", report, field, last)
    went_by(world, code, field, last)


@pytest.mark.parametrize("field", FIELDS)
def test_a_side_step_after_the_stages(world: World, field: str) -> None:  # noqa: F811
    code = start(world)
    send(world, "asha", world.step("asha", code), field, 1)
    photo, report = world.step("finn", code), world.step("asha", code)
    send(world, "asha", report, field, 2)
    eventually(lambda: world.get("sup", f"/app/tasks?case={code}"))
    send(world, "finn", photo, field, 5)
    assert (saved(code, field), in_the_engine(code, field)) == (5, {5})


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("last", [5, 1])
def test_two_stages_at_once(world: World, field: str, last: int) -> None:  # noqa: F811
    """Design fills it first and ends last: its copy must not come back over Costing's."""
    code = start(world, "apart")
    measure, photo = world.step("asha", code), world.step("finn", code)
    send(world, "asha", measure, field, 6 - last)
    send(world, "finn", photo, field, last)
    eventually(lambda: in_the_engine(code, field) == {last})
    report = world.step("asha", code)
    assert world.submit("asha", report, {}).status_code == 200
    went_by(world, code, field, last)


@pytest.mark.parametrize("lands", [True, False])
def test_a_step_the_engine_gave_no_answer_for(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    lands: bool,
) -> None:
    """The case's process was told first. The reconciler sends the step again: taken, every stage
    gets the value; never taken, the case has its earlier one back."""
    code = start(world, "apart")
    measure, photo = world.step("asha", code), world.step("finn", code)
    send(world, "asha", measure, "shots", 1)

    async def silent(*_: Any) -> None:
        raise OperatonError("complete", None, None)

    async def run() -> Counter[str]:
        out: Counter[str] = Counter()
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            with monkeypatch.context() as mp:
                mp.setattr(OperatonClient, "complete", silent)
                with pytest.raises(ServiceUnavailable):
                    await sent(ctx, world, "finn", {**photo, "seen": {}}, shots=5)
                if not lands:
                    out += await tasks.reconcile(ctx, older_than=0)
                    out += await tasks.reconcile(ctx, older_than=0)
            if lands:
                out += await tasks.reconcile(ctx, older_than=0)
        return out

    done, now = asyncio.run(run()), 5 if lands else 1
    assert done["committed" if lands else "failed"] == 1, done
    assert (saved(code, "shots"), in_the_engine(code, "shots")) == (now, {now})
