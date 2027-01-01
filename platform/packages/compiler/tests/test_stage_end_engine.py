"""Issue 552 on the engine (`-m integration`): one of four teams ends the stage; the others stop, or
finish their open steps first. No case may be left with nothing open, nor an answer lost."""

import copy
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from zm_compiler import Release, broadcast_message, compile
from zm_schema import validate

from .conftest import doc, four_teams
from .test_deploy import (
    _engine_variables,
    _open_keys,
    _signed,
    complete,
    deploy,
    eventually,
    main_variable,
    rest,
    run_timers,
)
from .test_events import SIGNED
from .test_multi import OPTIONS

pytestmark = pytest.mark.integration
__all__ = ["deploy", "rest"]  # fixtures

LEGAL = "legal_check__appr_legal_L2"
FIN = "fin_budget__appr_legal_L2"
TEAMS = ["fin_budget", "it", "legal_check", "projects"]


class Case:
    """A case of `four_teams`, past BD, its stage Check open."""

    def __init__(self, rest: httpx.Client, deploy: Any, data: dict[str, Any]) -> None:
        assert validate(data) == []
        self.rest = rest
        self.release: Release = compile(doc(data), f"t{uuid.uuid4().hex[:6]}")
        deploy(self.release, "stage-end-test")

    def start(self, **values: Any) -> "Case":
        self.key = f"SE-{uuid.uuid4().hex[:6]}"
        started = self.rest.post(
            f"/process-definition/key/{self.release.process_keys['store_launch']}/start",
            json={
                "businessKey": self.key,
                "variables": _engine_variables(
                    {"initiator_groups": ",bd__L1,", "site_name": "Big", **values}
                ),
            },
        )
        assert started.status_code == 200, started.text
        self.main = started.json()["id"]
        self.do("bd_task")
        return self

    def do(self, step: str, **values: str) -> None:
        complete(self.rest, self.key, step, **values)

    def decide(self, step: str, outcome: str) -> None:
        self.do(step, **{f"{step}_outcome": outcome, f"{step}_comment": f"{step}: {outcome}"})

    def open(self, want: list[str]) -> None:
        got = eventually(lambda: _open_keys(self.rest, self.key), lambda now: now == want)
        assert got == want

    def result(self) -> list[Any]:
        return main_variable(self.rest, self.main, "check_result")

    def over(self, result: str = "rejected") -> None:
        """Check ended, and the next stage follows its trigger; the case then completes."""
        self.open(["hand_over"])
        assert self.result() == [result]
        self.do("hand_over")
        done = eventually(
            lambda: main_variable(self.rest, self.main, "case_status"),
            lambda now: now == ["completed"],
        )
        assert done == ["completed"]

    def reject(self, how: str) -> None:
        if how == "approval":
            self.do("legal_check")
            self.decide(LEGAL, "reject")
        elif how == "button":
            self.decide("legal_check", "no")
        elif how == "route":
            task = self.task("legal_check")
            sent = {"variables": {"score": {"value": 10, "type": "Long"}}}
            done = self.rest.post(f"/task/{task['id']}/complete", json=sent)
            assert done.status_code == 204, done.text
        else:
            run_timers(self.rest, "legal_check", self.key, "timer-transition")

    def send(self, step: str, **numbers: int) -> None:
        sent = {"variables": {k: {"value": v, "type": "Long"} for k, v in numbers.items()}}
        done = self.rest.post(f"/task/{self.task(step)['id']}/complete", json=sent)
        assert done.status_code == 204, done.text

    def task(self, step: str) -> dict[str, Any]:
        [found] = self.rest.get(
            "/task", params={"processInstanceBusinessKey": self.key, "taskDefinitionKey": step}
        ).json()
        return found

    def ended(self, step: str) -> list[str | None]:
        found = self.rest.get(
            "/history/task",
            params={"processInstanceBusinessKey": self.key, "taskDefinitionKey": step},
        ).json()
        return [t["deleteReason"] for t in found]


HOWS = ("approval", "button", "route", "deadline")


@pytest.mark.parametrize("others", [None, "stop"])
@pytest.mark.parametrize("how", HOWS)
def test_the_others_stop(rest, deploy, how, others) -> None:
    case = Case(rest, deploy, four_teams(how, others)).start()
    case.open(TEAMS)
    case.reject(how)
    case.over()
    for step in ("fin_budget", "projects", "it"):
        assert case.ended(step) == ["deleted"]


@pytest.mark.parametrize("how", HOWS)
def test_the_others_finish_first(rest, deploy, how) -> None:
    """Finance's budget keeps its approval, its PO never opens; the answers stay."""
    case = Case(rest, deploy, four_teams(how, "finish")).start()
    case.open(TEAMS)
    case.reject(how)
    case.open(["fin_budget", "it", "projects"])
    case.do("fin_budget", budget="5000")
    case.open([FIN, "it", "projects"])
    case.do("it")
    case.decide(FIN, "approve")
    case.open(["projects"])
    case.do("projects")
    case.over()
    assert case.ended("fin_po") == [] and case.ended("legal_sign") == []
    assert main_variable(rest, case.main, "budget") == ["5000"]


def test_with_nobody_against_it_ends_as_completed(rest, deploy) -> None:
    case = Case(rest, deploy, four_teams("button", "finish")).start()
    case.decide("legal_check", "yes")
    case.do("fin_budget")
    case.decide(FIN, "approve")
    case.open(["fin_po", "it", "legal_sign", "projects"])
    for step in ("fin_po", "it", "legal_sign", "projects"):
        case.do(step)
    case.over("completed")


def two_against(others: str) -> dict[str, Any]:
    data = four_teams("approval", "finish")
    fin = data["flows"][0]["stages"][1]["tasks"][0]["lanes"][1][0]
    fin["approval"] |= {"on_reject": "end_stage", "others": others}
    return data


@pytest.mark.parametrize("others", ["finish", "stop"])
def test_a_second_team_says_no_too(rest, deploy, others) -> None:
    """It stays rejected and both reasons stay; one that stops the others does stop them."""
    case = Case(rest, deploy, two_against(others)).start()
    case.reject("approval")
    case.do("fin_budget")
    case.decide(FIN, "reject")
    if others == "finish":
        case.open(["it", "projects"])
        case.do("it")
        case.do("projects")
    case.over()
    for step in (LEGAL, FIN):
        assert main_variable(rest, case.main, f"{step}_comment") == [f"{step}: reject"]


def test_a_step_sent_back_is_still_redone(rest, deploy) -> None:
    case = Case(rest, deploy, four_teams("approval", "finish")).start()
    case.do("it")
    case.do("projects")
    case.do("fin_budget")
    case.reject("approval")
    case.open([FIN])
    case.decide(FIN, "send_back")
    case.open(["fin_budget"])
    case.do("fin_budget")
    case.decide(FIN, "approve")
    case.over()


def lanes_of(data: dict[str, Any]) -> list[Any]:
    return data["flows"][0]["stages"][1]["tasks"][0]["lanes"]


TIMER = {"id": "wait_it", "name": "Wait", "wait": {"after": "P30D"}}
EVENT = {"id": "wait_it", "name": "Wait", "wait": {"event": "vendor_signed"}}
WAITS: dict[str, dict[str, Any]] = {
    "timer": TIMER,
    "event": EVENT,
    "event_or_late": {
        **EVENT,
        "wait": {"event": "vendor_signed", "timeout": "P9D", "on_timeout": "close_case"},
    },
    "remind": {
        **EVENT,
        "wait": {"event": "vendor_signed", "timeout": "P9D", "on_timeout": "remind"},
    },
}


def waits(kind: str) -> dict[str, Any]:
    """Projects waits, for a month, for an event, or for Legal's own step, and then has a step."""
    data = four_teams("button", "finish")
    data["fields"]["vendor_signed_on"] = {"type": "date", "label": "Signed on"}
    data["events"] = [copy.deepcopy(SIGNED)]
    lanes = lanes_of(data)
    if kind == "trigger":
        after = {"stage": "check", "step": "legal_check", "outcome": "yes"}
        lanes[2] = [lanes[2][0] | {"after": [after], "if_not_met": "wait"}]
    else:
        lanes[2] = [WAITS[kind], lanes[2][0]]
    return data


@pytest.mark.parametrize("kind", ["timer", "event", "event_or_late", "remind", "trigger"])
def test_what_waits_goes_too(rest, deploy, kind) -> None:
    """Nothing would open after the wait, so the stage doesn't stand still for it."""
    case = Case(rest, deploy, waits(kind)).start()
    case.open(["fin_budget", "it", "legal_check"])
    case.do("it")
    case.reject("button")
    case.do("fin_budget")
    case.decide(FIN, "approve")
    case.over()
    assert case.ended("projects") == []


@pytest.mark.parametrize("kind", ["timer", "event", "event_or_late", "remind", "trigger"])
def test_what_waits_still_goes_on_by_itself(rest, deploy, kind) -> None:
    case = Case(rest, deploy, waits(kind)).start()
    case.open(["fin_budget", "it", "legal_check"])
    if kind == "timer":
        stage = f"{case.release.process_keys['store_launch']}__check"
        [run] = rest.get(
            "/process-instance", params={"businessKey": case.key, "processDefinitionKey": stage}
        ).json()
        jobs = rest.get("/job", params={"processInstanceId": run["id"], "timers": "true"}).json()
        for job in jobs:
            assert rest.post(f"/job/{job['id']}/execute").status_code == 204
        case.open(["fin_budget", "it", "legal_check", "projects"])
    elif kind == "trigger":
        case.decide("legal_check", "yes")
        case.open(["fin_budget", "it", "legal_sign", "projects"])
    else:
        assert len(eventually(lambda: _signed(rest, case.key))) == 1
        case.open(["fin_budget", "it", "legal_check", "projects"])


def test_an_open_follow_up_goes_with_the_wait(rest, deploy) -> None:
    case = Case(rest, deploy, waits("remind")).start()
    case.open(["fin_budget", "it", "legal_check"])
    stage = f"{case.release.process_keys['store_launch']}__check"
    [run] = rest.get(
        "/process-instance", params={"businessKey": case.key, "processDefinitionKey": stage}
    ).json()
    [job] = rest.get("/job", params={"processInstanceId": run["id"], "timers": "true"}).json()
    assert rest.post(f"/job/{job['id']}/execute").status_code == 204
    case.open(["fin_budget", "it", "legal_check", "wait_it__remind"])
    case.reject("button")
    case.open(["fin_budget", "it"])


def test_blocks_inside_a_lane(rest, deploy) -> None:
    """The team that says no is two lanes deep; beside it a chosen branch, every branch that holds,
    and an approval by two of two."""
    data = four_teams("button", "finish")
    lanes = lanes_of(data)
    more = [{**copy.deepcopy(lanes[2][0]), "id": f"x{n}", "name": f"X{n}"} for n in range(1, 7)]
    true = {"field": "site_name", "op": "eq", "value": "Big"}
    lanes[0] = [{"key": "inner", "lanes": [lanes[0], [more[0]]]}, more[1]]
    lanes[2] = [
        {
            "key": "one",
            "name": "One",
            "branches": [{"label": "A", "when": true, "steps": [more[2]]}],
        },
        more[3],
    ]
    lanes[3] = [
        {
            "key": "every",
            "name": "Every",
            "mode": "all",
            "branches": [
                {"label": "A", "when": true, "steps": [more[4]]},
                {"label": "B", "when": true, "steps": [more[5]]},
            ],
        }
    ]
    lanes[1][0]["approval"]["chain"][0] |= {"mode": "all", "of": 2}
    case = Case(rest, deploy, data).start()
    case.open(["fin_budget", "legal_check", "x1", "x3", "x5", "x6"])
    case.reject("button")
    case.do("fin_budget")
    case.open([FIN, FIN, "x1", "x3", "x5", "x6"])
    for step in ("x1", "x3", "x5", "x6"):
        case.do(step)
    case.open([FIN, FIN])
    for left in (1, 0):
        task = rest.get(
            "/task", params={"processInstanceBusinessKey": case.key, "taskDefinitionKey": FIN}
        ).json()[0]
        said = {"variables": {f"{FIN}_outcome": {"value": "approve", "type": "String"}}}
        assert rest.post(f"/task/{task['id']}/complete", json=said).status_code == 204
        if left:
            case.open([FIN])
    case.over()
    assert case.ended("x2") == [] and case.ended("x4") == []


@pytest.mark.parametrize("others", ["stop", "finish"])
def test_a_watch_ends_the_stage(rest, deploy, others) -> None:
    data = four_teams("button", "stop")
    rule = {"field": "budget", "op": "gt", "value": 100}
    then = {"end_stage": True, "others": others}
    data["flows"][0]["stages"][1]["watch"] = [{"key": "too_much", "when": rule, "then": then}]
    case = Case(rest, deploy, data).start()
    case.open(TEAMS)
    task = case.task("fin_budget")
    sent = {"variables": {"budget": {"value": 500, "type": "Long"}}}
    assert rest.post(f"/task/{task['id']}/complete", json=sent).status_code == 204
    if others == "finish":
        case.open([FIN, "it", "legal_check", "projects"])
        case.decide("legal_check", "yes")
        case.decide(FIN, "approve")
        case.do("it")
        case.open(["projects"])
        case.do("projects")
    case.over()


def test_what_else_is_open_in_the_stage(rest, deploy) -> None:
    """A step done once per store finishes what is open of each store; a step a watch adds doesn't
    open any more; one that doesn't hold the stage goes on beside it."""
    data = four_teams("button", "finish")
    data["fields"]["stores"] = {"type": "multi_select", "label": "Stores", "options": OPTIONS}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "stores"}])
    stage, lanes = data["flows"][0]["stages"][1], lanes_of(data)
    fit, sign_off = ({**lanes[2][0], "id": k, "name": k.title()} for k in ("fit", "sign_off"))
    lanes[2] = [{"key": "each", "for_each": "stores", "steps": [fit, sign_off]}]
    lanes[3] = [lanes[3][0] | {"holds_stage": False, "at_stage_end": "stay_open"}]
    extra = {**fit, "id": "extra", "name": "Extra"}
    rule = {"field": "budget", "op": "gt", "value": 100}
    stage["watch"] = [{"key": "big", "when": rule, "then": {"add_step": extra}}]
    case = Case(rest, deploy, data).start(stores=",s1,s2,", stores_count=2)
    case.open(["fin_budget", "fit", "fit", "it", "legal_check"])
    one = rest.get(
        "/task", params={"processInstanceBusinessKey": case.key, "taskDefinitionKey": "fit"}
    ).json()[0]
    assert rest.post(f"/task/{one['id']}/complete", json={}).status_code == 204
    case.open(["fin_budget", "fit", "it", "legal_check", "sign_off"])
    case.reject("button")
    task = case.task("fin_budget")
    sent = {"variables": {"budget": {"value": 500, "type": "Long"}}}
    assert rest.post(f"/task/{task['id']}/complete", json=sent).status_code == 204
    case.decide(FIN, "approve")
    case.open(["fit", "it", "sign_off"])  # no Extra, no PO
    case.do("fit")
    case.open(["it", "sign_off"])  # the second store's sign-off never opens
    case.do("sign_off")
    case.open(["hand_over", "it"])
    assert case.result() == ["rejected"]


def when(field: str, op: str, value: Any) -> dict[str, Any]:
    return {"field": field, "op": op, "value": value}


def extra(data: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {**lanes_of(data)[3][0], "id": "extra", "name": "Extra", **more}


def test_a_no_after_every_lane_is_done(rest, deploy) -> None:
    """A step a watch added is all that is open; what it says ends the stage as rejected still."""
    data = four_teams("button", "stop")
    data["flows"][0]["stages"][1]["watch"] = [
        {
            "key": "big",
            "when": when("budget", "gt", 100),
            "then": {"add_step": extra(data, form="score")},
        },
        {
            "key": "low",
            "when": when("score", "lt", 30),
            "then": {"end_stage": True, "others": "finish"},
        },
    ]
    case = Case(rest, deploy, data).start()
    case.open(TEAMS)
    case.send("fin_budget", budget=500)
    case.decide("legal_check", "yes")
    case.decide(FIN, "approve")
    case.open(["extra", "fin_po", "it", "legal_sign", "projects"])
    for step in ("fin_po", "it", "legal_sign", "projects"):
        case.do(step)
    case.open(["extra"])
    case.send("extra", score=10)
    case.over()


def test_a_repeating_watch_opens_nothing_after_the_no(rest, deploy) -> None:
    """Its step was open and done before; the budget sent back is still redone."""
    data = four_teams("button", "finish")
    data["flows"][0]["stages"][1]["watch"] = [
        {
            "key": "big",
            "when": when("budget", "gt", 100),
            "then": {"add_step": extra(data)},
            "repeat": True,
        }
    ]
    case = Case(rest, deploy, data).start()
    case.open(TEAMS)
    case.send("fin_budget", budget=500)
    case.open(["extra", FIN, "it", "legal_check", "projects"])
    case.do("extra")
    case.do("it")
    case.do("projects")
    case.reject("button")
    case.decide(FIN, "send_back")
    case.open(["fin_budget"])
    case.send("fin_budget", budget=600)
    case.open([FIN])
    case.decide(FIN, "approve")
    case.over()


def test_a_broadcast_sent_again_opens_nothing_after_the_no(rest, deploy) -> None:
    data = four_teams("button", "finish")
    flow = data["flows"][0]
    flow["broadcasts"] = [
        {"key": "check_it", "label": "Check it", "stages": ["check"], "step": extra(data)}
    ]
    case = Case(rest, deploy, data).start()
    case.open(TEAMS)

    def send() -> None:
        name = broadcast_message(flow["key"], "check_it", "check")
        sent = rest.post("/message", json={"messageName": name, "businessKey": case.key})
        assert sent.status_code == 204, sent.text

    send()
    case.open(["extra", *TEAMS])
    case.do("extra")
    case.reject("button")
    send()
    case.open(["fin_budget", "it", "projects"])
    case.do("it")
    case.do("projects")
    case.do("fin_budget")
    case.decide(FIN, "approve")
    case.over()


def test_an_events_value_wins_over_the_cases_old_one(rest, deploy) -> None:
    """A step that doesn't hold the stage fills the same date: the wait takes the case's value as
    it begins, not as the event brings a newer one."""
    data = waits("event")
    lanes = lanes_of(data)
    row = {"key": "signed", "title": "Signed", "rows": [[{"field": "vendor_signed_on"}]]}
    data["forms"]["signed"] = {"sections": [row]}
    beside = {"holds_stage": False, "at_stage_end": "stay_open", "form": "signed"}
    lanes[3] = [lanes[3][0] | beside]
    lanes[2][1]["skip_if"] = {"field": "vendor_signed_on", "op": "is_empty"}
    case = Case(rest, deploy, data).start()
    case.open(["fin_budget", "it", "legal_check"])
    assert len(eventually(lambda: _signed(rest, case.key))) == 1
    case.open(["fin_budget", "it", "legal_check", "projects"])


@pytest.mark.parametrize("skipped", [False, True])
def test_a_watch_that_holds_as_the_stage_starts(rest, deploy, skipped) -> None:
    """The flags are reset as the stage starts, before the watch says no: the stage's first steps
    open, and it is rejected, also when each of its steps is skipped."""
    data = four_teams("button", "stop")
    big = when("site_name", "eq", "Big")
    data["flows"][0]["stages"][1]["watch"] = [
        {"key": "at_start", "when": big, "then": {"end_stage": True, "others": "finish"}}
    ]
    if skipped:
        for step in (x for lane in lanes_of(data) for x in lane):
            step["skip_if"] = big
    case = Case(rest, deploy, data).start()
    if not skipped:
        case.open(TEAMS)
        case.decide("legal_check", "yes")
        case.do("it")
        case.do("projects")
        case.do("fin_budget")
        case.decide(FIN, "approve")
    case.over()
    assert case.ended("legal_sign") == [] and case.ended("fin_po") == []


def test_in_a_shared_subflow(rest, deploy) -> None:
    data = four_teams("approval", "finish")
    flow = data["flows"][0]
    check = flow["stages"].pop(1)
    check.pop("after")
    data["subflows"] = {"checks": {"name": "Checks", "stages": [check]}}
    flow["stages"].insert(1, {"key": "checks", "use": "checks", "after": ["bd"]})
    flow["stages"][2]["after"] = [{"stage": "checks", "needs": "ended"}]
    case = Case(rest, deploy, data).start()
    case.open(TEAMS)
    case.reject("approval")
    for step in ("it", "projects", "fin_budget"):
        case.do(step)
    case.decide(FIN, "approve")
    case.open(["hand_over"])


def at_once(*calls: Callable[[], httpx.Response]) -> list[int]:
    """Every call at the same moment, each done again while the engine says somebody else was
    faster (its optimistic lock, code 1), as the API does."""

    def until_done(call: Callable[[], httpx.Response]) -> int:
        for _ in range(20):
            got = call()
            if got.status_code != 500 or got.json().get("code") != 1:
                return got.status_code
        raise AssertionError(got.text)

    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(until_done, c) for c in calls]]


def sender(case: Case, step: str, **values: str) -> Callable[[], httpx.Response]:
    task = case.task(step)
    body = {"variables": {k: {"value": v, "type": "String"} for k, v in values.items()}}
    return lambda: httpx.post(
        f"{case.rest.base_url}task/{task['id']}/complete",
        json=body,
        auth=case.rest.auth,
        timeout=30,
    )


ROUNDS = 12


def test_two_teams_say_no_at_the_same_moment(rest, deploy) -> None:
    case = Case(rest, deploy, two_against("finish"))
    for _ in range(ROUNDS):
        case.start()
        for step in ("legal_check", "fin_budget", "it", "projects"):
            case.do(step)
        case.open([FIN, LEGAL])
        sent = at_once(
            *(
                sender(case, s, **{f"{s}_outcome": "reject", f"{s}_comment": s})
                for s in (LEGAL, FIN)
            )
        )
        assert sent == [204, 204]
        case.over()


@pytest.mark.parametrize("others", ["stop", "finish"])
def test_a_step_is_sent_as_the_stage_ends(rest, deploy, others) -> None:
    """The answer is taken, or refused because its step is gone: never a case with nothing open."""
    case = Case(rest, deploy, four_teams("approval", others))
    for _ in range(ROUNDS):
        case.start()
        case.open(TEAMS)
        for step in ("legal_check", "it"):
            case.do(step)
        case.open(["fin_budget", LEGAL, "projects"])
        no = sender(case, LEGAL, **{f"{LEGAL}_outcome": "reject"})
        rejected, sent = at_once(no, sender(case, "projects"))
        assert rejected == 204
        if others == "finish":
            assert sent == 204
            case.do("fin_budget")
            case.decide(FIN, "approve")
        else:
            assert sent in (204, 404, 500)
        case.over()


@pytest.mark.parametrize("kind", ["timer", "trigger"])
def test_a_wait_begins_as_the_stage_ends(rest, deploy, kind) -> None:
    """The wait doesn't see the reject, nor the reject the wait: one of them must be done again."""
    data = waits(kind)
    lanes = lanes_of(data)
    first = {**copy.deepcopy(lanes[3][0]), "id": "first", "name": "First"}
    lanes[2] = [first, *lanes[2]]
    case = Case(rest, deploy, data)
    for _ in range(ROUNDS):
        case.start()
        case.open(["fin_budget", "first", "it", "legal_check"])
        case.do("it")
        case.do("fin_budget")
        case.decide(FIN, "approve")
        case.open(["fin_po", "first", "legal_check"])
        case.do("fin_po")
        no = sender(case, "legal_check", legal_check_outcome="no")
        assert at_once(no, sender(case, "first")) == [204, 204]
        case.over()


def test_a_write_from_outside_says_no_while_only_a_wait_is_open(rest, deploy) -> None:
    """As another stage's form fills the watched field (#753): the write itself may be what ends
    the stage's process, as nothing but the wait is open in it."""
    data = four_teams("button", "stop")
    lanes_of(data)[2] = [WAITS["timer"], lanes_of(data)[2][0]]
    low = {"key": "low", "when": when("score", "lt", 30)}
    low["then"] = {"end_stage": True, "others": "finish"}
    data["flows"][0]["stages"][1]["watch"] = [low]
    case = Case(rest, deploy, data).start()
    case.open(["fin_budget", "it", "legal_check"])
    case.decide("legal_check", "yes")
    case.do("legal_sign")
    case.do("it")
    case.do("fin_budget")
    case.decide(FIN, "approve")
    case.do("fin_po")
    case.open([])
    find = {
        "businessKey": case.key,
        "processDefinitionKey": f"{case.release.process_keys['store_launch']}__check",
    }
    [stage] = rest.get("/process-instance", params=find).json()
    wrote = rest.post(
        f"/process-instance/{stage['id']}/variables",
        json={"modifications": {"score": {"value": 10, "type": "Long"}}},
    )
    assert wrote.status_code == 204, wrote.text
    case.over()
    assert case.ended("projects") == []


def per_store(order: str) -> dict[str, Any]:
    """Projects lists, does a step for each store, and reviews, which may go back to the list."""
    data = four_teams("button", "finish")
    data["fields"]["stores"] = {"type": "multi_select", "label": "Stores", "options": OPTIONS}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "stores"}])
    lanes = lanes_of(data)
    a, fit, sign, review = (
        {**lanes[2][0], "id": k, "name": k.title()} for k in ("listing", "fit", "sign", "review")
    )
    review["outcomes"] = [
        {"id": "ok", "label": "OK"},
        {"id": "back", "label": "B", "to": "listing"},
    ]
    lanes[2] = [a, {"key": "each", "for_each": "stores", "order": order, "steps": [fit, sign]}]
    lanes[2].append(review)
    lanes.pop(3)
    return data


@pytest.mark.parametrize("order", ["parallel", "sequential"])
def test_the_steps_of_each_item_are_redone_after_a_send_back(rest, deploy, order) -> None:
    case = Case(rest, deploy, per_store(order)).start(stores=",s1,", stores_count=1)
    for step in ("fin_budget", "listing", "fit", "sign"):
        case.do(step)
    case.decide(FIN, "approve")
    case.do("fin_po")
    case.open(["legal_check", "review"])
    case.reject("button")
    case.decide("review", "back")
    for step in ("listing", "fit", "sign"):
        case.open([step])
        case.do(step)
    case.open(["review"])
    case.decide("review", "ok")
    case.over()


def test_the_next_item_doesnt_open_once_the_stage_is_ending(rest, deploy) -> None:
    case = Case(rest, deploy, per_store("sequential")).start(stores=",s1,s2,", stores_count=2)
    for step in ("fin_budget", "listing"):
        case.do(step)
    case.decide(FIN, "approve")
    case.do("fin_po")
    case.open(["fit", "legal_check"])
    case.reject("button")
    case.do("fit")
    case.over()
    assert case.ended("sign") == [] and len(case.ended("fit")) == 1
