"""Cases that wait for one they opened (issue 724), on the local stack: `pytest -m integration`
after scripts/dev-up.sh. The unit side: apps/worker/tests/test_external_tasks.py."""

import asyncio
import uuid
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import attention
from zm_api.operaton import OperatonClient, OperatonError
from zm_worker import external_tasks

from . import test_at_once_integration as _once
from .conftest import eventually, with_flow_pages
from .test_at_once_integration import World, env, world  # noqa: F401
from .test_publish import vault_sql
from .test_tasks import Stack

pytestmark = pytest.mark.integration

LEGAL = {"department": "legal", "level": 1}


def step(key: str, name: str, **more: Any) -> dict[str, Any]:
    return {"id": key, "name": name, "performer": LEGAL, **more}


def workflow() -> dict[str, Any]:
    """A site opens its contract and waits; its last step may ask for a new contract."""

    def flow(key: str, tasks: list[Any]) -> dict[str, Any]:
        may = {"who": [LEGAL]}
        return {
            "key": key,
            "name": key.capitalize(),
            "case_label": key.capitalize(),
            "case_code": {"pattern": f"{key[0].upper()}-{{seq:4}}"},
            "start": {"performers": [LEGAL], "form": "start"},
            "controls": {"hold": may, "withdraw": may},
            "stages": [{"key": f"{key}_all", "name": "All", "department": "legal", "tasks": tasks}],
        }

    contract = {"flow": "contract", "map": {"site_name": "site_name"}, "wait": True}
    again = [{"id": "ok", "label": "Fine"}, {"id": "again", "label": "New one", "to": "ask"}]
    site = [
        step("ask", "Ask for a contract"),
        {"id": "contract", "name": "Contract", "start_case": contract},
        step("after", "After the contract", outcomes=again),
    ]
    rows = [[{"field": "site_name"}]]
    levels = [{"n": 1, "name": "Exec"}]
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {"departments": [{"key": "legal", "name": "Legal", "levels": levels}]},
            "flows": [flow("site", site), flow("contract", [step("sign", "Sign")])],
            "fields": {"site_name": {"type": "text", "label": "Site name", "required": True}},
            "forms": {"start": {"sections": [{"key": "s", "title": "S", "rows": rows}]}},
        }
    )


@pytest.fixture(scope="module", autouse=True)
def flows() -> Iterator[None]:
    """`world` publishes these."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_once, "workflow", workflow)
        mp.setattr(_once, "PEOPLE", {"lena": ("legal", 1)})
        yield


class Sites:
    def __init__(self, world: World) -> None:  # noqa: F811
        self.world = world

    def on(self, run: Any) -> Any:
        async def go() -> Any:
            async with Stack() as stack:
                return await run(await stack.ctx(self.world.slug))

        return asyncio.run(go())

    def work(self) -> Counter[str]:
        """One pass of the worker."""
        return self.on(external_tasks.run_client)

    def post(self, path: str, **body: Any) -> Any:
        headers = {**self.world.auth("lena"), "Idempotency-Key": uuid.uuid4().hex}
        answer = self.world.http.post(f"/app{path}", json=body, headers=headers)
        assert answer.is_success, answer.text
        return answer.json()

    def names(self, code: str) -> list[str]:
        return [t["name"] for t in self.world.get("lena", f"/app/tasks?case={code}")]

    def do(self, code: str, **body: Any) -> None:
        task = self.world.step("lena", code)["task"]["id"]
        self.post(f"/tasks/{task}/submit", **body)

    def links(self, code: str) -> list[tuple[str, str | None, bool]]:
        """The contracts it opened, in order: code, result, and whether its wait is over."""
        return vault_sql(
            "pilot",
            "select k.code, l.result, l.notified_at is not null from app.case_links l"
            " join app.cases p on p.id = l.parent_case_id"
            " join app.cases k on k.id = l.child_case_id where p.code = %s order by l.id",
            code,
        )

    def waiting(self) -> str:
        """A site that waits for its contract."""
        code = self.post("/cases", flow="site", values={"site_name": uuid.uuid4().hex})["code"]
        self.contract(code)
        return code

    def contract(self, code: str) -> None:
        """Ask for one more, and work until it is open."""
        before = len(self.links(code))
        self.do(code)
        assert eventually(lambda: self.work() is None or len(self.links(code)) > before)

    def signed(self, code: str) -> None:
        self.do(self.links(code)[-1][0])


@pytest.fixture
def sites(world: World) -> Sites:  # noqa: F811
    vault_sql("pilot", "delete from app.case_links")  # another test's waits aren't this one's
    return Sites(world)


def fails(monkeypatch: pytest.MonkeyPatch, code: str, wrong: OperatonError) -> list[str]:
    """Telling this site fails with `wrong`; who was told, or tried, in order."""
    ((stage,),) = vault_sql(
        "pilot",
        "select l.parent_instance_id from app.case_links l"
        " join app.cases p on p.id = l.parent_case_id where p.code = %s",
        code,
    )
    real, tried = OperatonClient.correlate, []

    async def correlate(op: OperatonClient, message: str, instance: str, values: Any) -> bool:
        tried.append("it" if instance == stage else "other")
        if instance == stage:
            raise wrong
        return await real(op, message, instance, values)

    monkeypatch.setattr(OperatonClient, "correlate", correlate)
    return tried


def test_one_that_errors_holds_up_no_other_and_needs_attention_after_three(
    sites: Sites, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = sites.waiting(), sites.waiting()
    sites.signed(first)
    sites.signed(second)
    wrong = OperatonError("correlate", 500, "ProcessEngineException")
    wrong.upstream_message = "Unknown property used in expression"

    def listed(ours: bool = False) -> list[Any]:
        found = sites.on(lambda ctx: attention.items(ctx, engine_messages=ours))
        return [i for i in found if i.case_code == first]

    with monkeypatch.context() as mp:
        fails(mp, first, wrong)
        assert sites.work() == Counter(resulted=2, error=1, notified=1)
        assert eventually(lambda: sites.names(second)) == ["After the contract"]
        assert sites.work() == Counter(error=1) and listed() == []
        assert sites.work() == Counter(error=1)
        [item] = listed()
        assert (item.kind, item.stage, item.step) == ("unheard", "All", "Contract")
        assert item.message == attention.UNHEARD  # an admin isn't shown the engine's words
        assert listed(ours=True)[0].message == "Unknown property used in expression"
        assert sites.on(attention.announce)["case_stuck"] == 1
    assert sites.work() == Counter(notified=1)  # mended: it goes on by itself
    assert eventually(lambda: sites.names(first)) == ["After the contract"]
    assert listed() == []


def test_a_silent_engine_ends_the_pass_and_counts_for_nobody(
    sites: Sites, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = sites.waiting(), sites.waiting()
    sites.signed(first)
    sites.signed(second)
    with monkeypatch.context() as mp:
        tried = fails(mp, first, OperatonError("correlate", None, None))
        with pytest.raises(OperatonError):
            sites.work()
        assert tried == ["it"]
    assert vault_sql("pilot", "select sum(failures) from app.case_links") == [(0,)]
    assert sites.work()["notified"] == 2


@pytest.mark.parametrize("ended", [True, False], ids=["first-ended", "first-ends-late"])
def test_only_the_newest_contract_ends_the_wait(sites: Sites, ended: bool) -> None:
    """The worker stopped right after telling the site, before it noted that; then the site opens a
    second contract. `first-ends-late`: how the first ended isn't known yet either."""
    code = sites.waiting()
    sites.signed(code)
    assert sites.work() == Counter(resulted=1, notified=1)
    lost = "notified_at = null" if ended else "notified_at = null, result = null"
    vault_sql("pilot", f"update app.case_links set {lost}")
    sites.do(code, outcome="again")
    sites.contract(code)
    for _ in range(3):
        sites.work()
    assert [(r, over) for _, r, over in sites.links(code)] == [("completed", True), (None, False)]
    assert sites.names(code) == []
    sites.signed(code)
    assert sites.work() == Counter(resulted=1, notified=1)
    assert eventually(lambda: sites.names(code)) == ["After the contract"]


def test_a_withdrawn_site_is_told_no_more(sites: Sites, monkeypatch: pytest.MonkeyPatch) -> None:
    code = sites.waiting()
    sites.post(f"/cases/{code}/withdraw", reason="No longer wanted")
    sites.signed(code)
    assert sites.work() == Counter(resulted=1, over=1)
    tried = fails(monkeypatch, code, OperatonError("correlate", 500, "x"))
    assert sites.work() == Counter() and tried == []


def test_two_hundred_that_run_take_at_most_five_calls(
    sites: Sites, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = sites.waiting()
    vault_sql(
        "pilot",
        "insert into app.case_links (parent_case_id, child_case_id, step, parent_instance_id,"
        " external_task_id, wait) select parent_case_id, child_case_id, step, parent_instance_id,"
        " external_task_id || n, wait from app.case_links, generate_series(1, 199) n",
    )
    assert len(sites.links(code)) == 200
    real, calls = OperatonClient._call, []

    async def counted(op: OperatonClient, name: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(name)
        return await real(op, name, *args, **kwargs)

    monkeypatch.setattr(OperatonClient, "_call", counted)
    assert sites.on(external_tasks.notify_waiting) == Counter()
    assert calls == ["histories"] * 2


def test_a_site_on_hold_goes_on_once_resumed(sites: Sites) -> None:
    code = sites.waiting()
    sites.post(f"/cases/{code}/hold", reason="Waiting for the landlord")
    sites.signed(code)
    for _ in range(4):  # it isn't a failure, however long it lasts
        assert sites.work()["unreceived"] == 1
    assert vault_sql("pilot", "select failures from app.case_links") == [(0,)]
    sites.post(f"/cases/{code}/resume")
    assert sites.work() == Counter(notified=1)
    assert eventually(lambda: sites.names(code)) == ["After the contract"]
