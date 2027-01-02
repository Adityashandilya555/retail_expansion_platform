"""Issue 644, part B, through real submits on a real database and engine (`-m integration`): two
people with a step open at once fill the area, which a later rule reads."""

import dataclasses
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from zm_api import overwrite_reviews

from .conftest import bearer, eventually, token
from .test_checks_integration import Site, make  # noqa: F401
from .test_publish import vault_sql

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_checks")]

PEOPLE = {"asha": ("legal", 1), "finn": ("design", 1), "sup": ("bd", 1), "boss": ("bd", 2)}


class World:
    def __init__(self, site: Site, ids: dict[str, str]) -> None:
        self.s, self.ids = site, ids

    def call(self, who: str, method: str, path: str, status: int = 200, **kw: Any) -> Any:
        headers = bearer(token("client", client=self.s.slug, sub=self.ids[who]))
        headers |= kw.pop("headers", {})
        answer = self.s.http.request(method, path, headers=headers, **kw)
        assert answer.status_code == status, answer.text
        return answer.json() if answer.content else None

    def start(self) -> str:
        values = {"store_name": "Koramangala", "city": "Pune"}
        body = {"flow": "store_launch", "values": values}
        return str(self.call("sup", "POST", "/app/cases", 201, json=body)["code"])

    def open(self, who: str, code: str) -> Any:
        (task,) = eventually(lambda: self.call(who, "GET", f"/app/tasks?case={code}"))
        return self.call(who, "GET", f"/app/tasks/{task['id']}")

    def both(self, code: str) -> tuple[Any, Any]:
        """Asha's and Finn's steps, open a while before either answers (`SKEW`)."""
        steps = self.open("asha", code), self.open("finn", code)
        time.sleep(overwrite_reviews.SKEW.total_seconds() + 0.5)
        return steps

    def submit(self, who: str, step: Any, area: int, status: int = 200, **more: Any) -> Any:
        body = {"values": {"area_2": area}, "seen": step["seen"], **more}
        return self.call(
            who, "POST", f"/app/tasks/{step['task']['id']}/submit", status, json=body,
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )  # fmt: skip

    def attention(self) -> list[Any]:
        found = self.call("boss", "GET", "/app/admin/attention")
        return [i for i in found if i["kind"] == "replaced"]


@pytest.fixture
def world(make: Callable[..., Site]) -> Iterator[Callable[..., World]]:  # noqa: F811
    ids: dict[str, str] = {}
    for key, (department, level) in PEOPLE.items():
        [(uid,)] = vault_sql(
            "qsr",
            "insert into app.users (email, name, status, is_client_admin)"
            " values (%s, %s, 'active', %s) returning id",
            f"{key}-{uuid.uuid4().hex[:6]}@o.test", key.capitalize(), key == "boss",
        )  # fmt: skip
        ids[key] = str(uid)
        vault_sql(
            "qsr",
            "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
            uid, department, level,
        )  # fmt: skip

    def go(
        reads: bool = True,
        start: str | None = None,
        last: bool = False,
        cleanup: bool = False,
        **area: Any,
    ) -> World:
        """`start`: the area is on the start form too, for Legal alone; `last`: a step comes after
        the one that reads it; `cleanup`: closing the case leaves one to do."""
        s = make("rehearsal")
        flow = s.doc["flows"][0]
        s.doc["fields"]["area_2"] = {"type": "number", "label": "Area", **area}
        row = [[{"field": "area_2"}]]
        if start:
            s.doc["forms"][flow["start"]["form"]]["sections"].append(
                {"key": "own", "title": "Legal's", "rows": row,
                 "hidden_below_level": {"department": start, "level": 1}}
            )  # fmt: skip
        s.doc["forms"]["area"] = {"sections": [{"key": "a", "title": "Area", "rows": row}]}

        def step(key: str, department: str, **more: Any) -> dict[str, Any]:
            who = {"department": department, "level": 1}
            return {"id": key, "name": key.title(), "performer": who, "form": "area", **more}

        rule = {"skip_if": {"field": "area_2", "op": "gt", "value": 100}} if reads else {}
        both = {"key": "both", "lanes": [[step("one", "legal")], [step("two", "design")]]}
        flow["stages"] = [
            {"key": "survey", "name": "Survey", "department": "bd", "icon": "flag",
             "tasks": [both, step("confirm", "bd", **rule)] + [step("after", "bd")] * last},
        ]  # fmt: skip
        if cleanup:
            back = step("hand_back", "bd", name="Hand back", undoes="one")
            flow["stages"][0]["cleanup"] = [back]
        s.doc["apps"]["pages"] = [p for p in s.doc["apps"]["pages"] if p.get("department") is None]
        kept = {p["key"] for p in s.doc["apps"]["pages"]}
        s.doc["apps"]["nav"] = [n for n in s.doc["apps"]["nav"] if n["page"] in kept]
        s.doc["kpis"] = []
        for page in s.doc["apps"]["pages"]:
            if page["layout"] != "case":
                page["regions"] = {
                    "main": [{"block": "case_table", "props": {"flow": flow["key"]}}]
                }
        s.save()
        s.look()  # issue 740
        for rule_ in ("value_overwrite", "home_hero"):
            if rule_ in s.stopping():
                s.pass_(rule_, "Tried here")
        s.call("POST", "/publish")
        return World(s, ids)

    yield go
    vault_sql("qsr", "delete from app.cases")
    vault_sql("qsr", "delete from app.users where id = any(%s)", list(ids.values()))


def test_replacing_anothers_answer_takes_a_reason_and_is_looked_at(
    world: Callable[..., World],
) -> None:
    w = world()
    code = w.start()
    asha, finn = w.both(code)
    w.submit("asha", asha, 1)
    refused = w.submit("finn", finn, 5, 409)
    [changed] = refused["changed"]
    assert (changed["saved"], changed["yours"], changed["by_name"]) == (1, 5, "Asha")
    assert changed["needs_reason"] is True
    # seen and confirmed, but without a word: still refused, and nothing is saved
    finn["seen"]["area_2"] = changed["seen"]
    again = w.submit("finn", finn, 5, 409)
    assert again["changed"][0]["needs_reason"] is True
    assert w.attention() == []
    w.submit("finn", finn, 5, replace_reason="Measured it twice")

    [item] = eventually(w.attention)
    seen = item["overwrite"]
    assert (item["case_code"], item["step"], seen["label"]) == (code, "Two", "Area")
    assert (seen["had"], seen["had_by_name"]) == (1, "Asha")
    assert (seen["value"], seen["by_name"], seen["reason"]) == (5, "Finn", "Measured it twice")
    assert seen["rules"] == ["the skip rule of 'Confirm'"]
    told = vault_sql(
        "qsr", "select payload ->> 'user', payload ->> 'field' from app.events"
        " where kind = 'answer_replaced'"
    )  # fmt: skip
    assert told == [(w.ids["asha"], "Area")]
    # the platform's own list and the two who answered don't see it
    assert all(i["kind"] != "replaced" for i in w.s.call("GET", "/attention"))
    assert w.call("asha", "GET", f"/app/cases/{code}")["overwrites"] == []
    mine = {"seen": seen["seen"]}
    w.call("asha", "POST", f"/app/cases/{code}/overwrites/{seen['id']}/accept", 404, json=mine)

    # a step that opens after both changes it freely
    sup = w.open("sup", code)
    assert w.call("boss", "GET", f"/app/cases/{code}")["overwrites"][0]["id"] == seen["id"]
    w.submit("sup", sup, 7)
    # the case ended, and with it the question
    assert eventually(lambda: w.attention() == [])


def test_a_correction_closes_it_and_reaches_the_running_stages(
    world: Callable[..., World],
) -> None:
    w = world()
    code = w.start()
    asha, finn = w.both(code)
    w.submit("asha", asha, 1)
    [changed] = w.submit("finn", finn, 5, 409)["changed"]
    finn["seen"]["area_2"] = changed["seen"]
    w.submit("finn", finn, 5, replace_reason="Mine is newer")
    eventually(w.attention)
    body = {"value": 1, "reason": "Asha has the survey"}
    w.call("boss", "POST", f"/app/cases/{code}/fields/area_2/correct", json=body)
    assert w.attention() == []
    assert w.call("boss", "GET", f"/app/cases/{code}")["overwrites"] == []
    sup = w.open("sup", code)
    w.submit("sup", sup, 1)


def test_accepting_closes_it_once(world: Callable[..., World]) -> None:
    w = world()
    code = w.start()
    asha, finn = w.both(code)
    w.submit("asha", asha, 1)
    [changed] = w.submit("finn", finn, 5, 409)["changed"]
    finn["seen"]["area_2"] = changed["seen"]
    w.submit("finn", finn, 5, replace_reason="Mine is newer")
    [item] = eventually(w.attention)
    path = f"/app/cases/{code}/overwrites/{item['id']}/accept"
    body = {"seen": item["overwrite"]["seen"]}
    w.call("boss", "POST", path, 204, json=body)
    w.call("boss", "POST", path, 404, json=body)
    assert w.attention() == []


def test_it_says_what_the_case_says_now_and_accepting_means_that(
    world: Callable[..., World],
) -> None:
    """A step that opened later changed the answer again: nobody accepts what isn't there."""
    w = world(last=True)
    code = reviewed(w)
    [before] = w.attention()
    assert (before["overwrite"]["changed"], before["overwrite"]["now"]) == (False, None)
    w.submit("sup", w.open("sup", code), 7)
    [item] = w.attention()
    seen = item["overwrite"]
    assert (seen["had"], seen["value"]) == (1, 5)
    assert (seen["changed"], seen["now"], seen["now_by_name"]) == (True, 7, "Sup")
    assert w.call("boss", "GET", f"/app/cases/{code}")["overwrites"] == [seen]
    path = f"/app/cases/{code}/overwrites/{seen['id']}/accept"
    w.call("boss", "POST", path, 409, json={"seen": before["overwrite"]["seen"]})
    assert w.attention() == [item]
    w.call("boss", "POST", path, 204, json={"seen": seen["seen"]})
    assert w.attention() == []


def test_looking_asks_operaton_nothing_and_leaves_ended_cases_in_the_database(
    world: Callable[..., World], monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world()
    ended, runs = reviewed(w), reviewed(w)
    w.s.call("POST", f"/cases/{ended}/close", json={"reason": "The landlord left"})
    rows: list[int] = []
    real = overwrite_reviews.still_open

    async def counted(ctx: Any, case_id: Any = None) -> Any:
        class Nobody:
            def __getattr__(self, name: str) -> Any:
                raise AssertionError(f"asked Operaton: {name}")

        found = await real(dataclasses.replace(ctx, operaton=Nobody()), case_id)
        rows.append(len(found))
        return found

    monkeypatch.setattr(overwrite_reviews, "still_open", counted)
    assert [i["case_code"] for i in w.attention()] == [runs]
    assert rows == [1]


def test_a_closed_case_in_its_clean_up_isnt_listed(world: Callable[..., World]) -> None:
    """Its process runs on, and nobody could accept it there."""
    w = world(cleanup=True)
    code = reviewed(w)
    w.s.call("POST", f"/cases/{code}/close", json={"reason": "The landlord left"})
    left = eventually(lambda: w.call("sup", "GET", f"/app/tasks?case={code}"))
    assert [t["name"] for t in left] == ["Hand back"]
    assert w.attention() == []


@pytest.mark.parametrize(("reads", "area"), [(False, {}), (True, {"on_conflict": "last_wins"})])
def test_nothing_is_asked_where_no_rule_reads_it_or_the_last_one_wins(
    world: Callable[..., World], reads: bool, area: dict[str, Any]
) -> None:
    w = world(reads, **area)
    code = w.start()
    asha, finn = w.both(code)
    w.submit("asha", asha, 1)
    if area:
        w.submit("finn", finn, 5)
    else:  # asked, as ever, and needs no words
        [changed] = w.submit("finn", finn, 5, 409)["changed"]
        assert changed["needs_reason"] is False
        finn["seen"]["area_2"] = changed["seen"]
        w.submit("finn", finn, 5)
    assert w.attention() == []


def reviewed(w: World) -> str:
    """A case where Finn replaced Asha's answer, which nobody has looked at."""
    code = w.start()
    asha, finn = w.both(code)
    w.submit("asha", asha, 1)
    [changed] = w.submit("finn", finn, 5, 409)["changed"]
    finn["seen"]["area_2"] = changed["seen"]
    w.submit("finn", finn, 5, replace_reason="Five, as measured")
    assert eventually(w.attention)
    return code


def test_an_answer_the_start_form_hides_is_told_to_no_admin_below_it(
    world: Callable[..., World],
) -> None:
    """As the case's page hides it, though the step's own form shows it to everybody."""
    w = world(start="legal")
    code = reviewed(w)
    on_case = w.call("boss", "GET", f"/app/cases/{code}")["overwrites"]
    for seen in [w.attention()[0]["overwrite"], *on_case]:
        assert seen["hidden"] is True
        assert (seen["had"], seen["value"], seen["reason"]) == (None, None, "")
    assert w.attention()[0]["message"] is None
    path = f"/app/cases/{code}/overwrites/{on_case[0]['id']}/accept"
    w.call("boss", "POST", path, 204, json={"seen": on_case[0]["seen"]})


def test_a_case_that_ended_and_is_opened_again_doesnt_bring_it_back(
    world: Callable[..., World],
) -> None:
    w = world()
    code = reviewed(w)
    w.s.call("POST", f"/cases/{code}/close", json={"reason": "The landlord left"})
    assert eventually(lambda: w.attention() == [])
    body = {"action": "reopen", "stage": "survey", "reason": "The landlord is back"}
    w.s.call("POST", f"/cases/{code}/repair", json=body)
    assert eventually(lambda: w.call("boss", "GET", f"/app/cases/{code}")["status"] == "open")
    assert w.attention() == []
    assert w.call("boss", "GET", f"/app/cases/{code}")["overwrites"] == []
