"""Which flows a change touches, and what a release still waits for (issue 748), with the vault,
the engine and the copy pretended."""

import asyncio
import copy
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import clients, trials
from zm_api.errors import Conflict

from .test_tasks_unit import matrix_retail

AT = datetime(2027, 1, 3, tzinfo=UTC)
LIVE = uuid.uuid4()
COPY = uuid.uuid4()


def test_a_flow_changed_when_anything_it_reaches_did() -> None:
    live = matrix_retail()
    assert trials.changed_flows(live, copy.deepcopy(live)) == {}
    [flow, *_] = live["flows"]
    only = {flow["key"]: flow["name"]}

    looks = copy.deepcopy(live)
    looks["apps"]["pages"] = looks["apps"]["pages"][:1]
    assert trials.changed_flows(live, looks) == {}

    step = copy.deepcopy(live)
    step["flows"][0]["stages"][0]["name"] = "Another name"
    assert flow["key"] in trials.changed_flows(live, step)

    # a field on a form of one of its steps, though nothing in the flow itself is different
    form = live["forms"][flow["start"]["form"]]
    field = next(c["field"] for s in form["sections"] for r in s["rows"] for c in r)
    label = copy.deepcopy(live)
    label["fields"][field]["label"] = "Another label"
    assert flow["key"] in trials.changed_flows(live, label)

    for part, held in (
        ("rules", {"limits": {"rows": [1]}}),
        ("lists", [{"key": "limits", "x": 1}]),
    ):
        uses, other = copy.deepcopy(live), copy.deepcopy(live)
        for doc in (uses, other):
            doc["flows"][0]["stages"][0]["tasks"][0]["reads"] = "limits"
            doc[part] = copy.deepcopy(held)
        assert trials.changed_flows(uses, other) == {}
        (other[part]["limits"] if part == "rules" else other[part][0])["more"] = 2
        assert flow["key"] in trials.changed_flows(uses, other), part

    more = copy.deepcopy(live)
    more["flows"].append({**copy.deepcopy(flow), "key": "second", "name": "Second"})
    assert trials.changed_flows(live, more) == {"second": "Second"}
    assert set(only) <= {f["key"] for f in live["flows"]}


def trial(**more: Any) -> dict[str, Any]:
    return {
        "copy_id": COPY, "copy_name": "Pilot (copy)", "steps": 9, "steps_done": 9, "error": None,
        "ready_at": AT, "tried_sha256": "now", "tried_version": 2, "tried_by": "Asha",
        "tried_at": AT, "lists": False, "keep": False, "created_at": AT, **more,
    }  # fmt: skip


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A live client whose draft renames a stage, and the cases that ran on its copy."""
    live, draft = matrix_retail(), matrix_retail()
    draft["flows"][0]["stages"][0]["name"] = "Another name"
    w = SimpleNamespace(ran=set(), trial=None, unpublished=True, stage="live", on=True, asked=[])
    w.flow = draft["flows"][0]

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield None

    w.ctx = SimpleNamespace(db=Db(), client=SimpleNamespace(id=LIVE, slug="pilot", stage="live"))
    app = SimpleNamespace(state=SimpleNamespace(platform=SimpleNamespace(engine=Db)))
    w.request = SimpleNamespace(app=app)

    async def full_case(_conn: Any, _ctx: Any, version: int, flow: str) -> bool:
        w.asked.append((version, flow))
        return flow in w.ran

    def answers(value: Any) -> Any:
        async def answer(*_: Any) -> Any:
            return value() if callable(value) else value

        return answer

    monkeypatch.setattr(trials.releases, "active_release", answers(SimpleNamespace(workflow=live)))
    monkeypatch.setattr(trials.releases, "get_draft", answers(draft))
    monkeypatch.setattr(trials.releases, "published_fields", answers([]))
    monkeypatch.setattr(trials.drafts, "read", answers((draft, "now")))
    monkeypatch.setattr(trials, "_context", answers(w.ctx))
    monkeypatch.setattr(trials, "_open", answers(lambda: w.trial))
    monkeypatch.setattr(trials, "upgrade", lambda doc: doc)
    monkeypatch.setattr(trials.ready, "full_case", full_case)
    monkeypatch.setattr(trials.ready, "_unpublished", lambda *_: ["it"] if w.unpublished else [])
    monkeypatch.setattr(trials.settings, "try_before_release", lambda: w.on)
    return w


def let(w: Any, sha: str | None = None, urgent: str | None = None) -> trials.Let:
    return asyncio.run(trials.let(w.request, w.ctx, sha, urgent))


@pytest.mark.parametrize(
    ("found", "said"),
    [
        (None, "Nobody tried"),
        (trial(ready_at=None), "isn't ready"),
        (trial(copy_id=None), "isn't ready"),
        (trial(tried_sha256=None), "wasn't published on the copy"),
        (trial(tried_sha256="before"), "has changed since it was tried"),
        (trial(), "No case of"),
    ],
)
def test_a_change_that_wasnt_tried_whole_isnt_released(world: Any, found: Any, said: str) -> None:
    world.trial = found
    with pytest.raises(Conflict, match=said) as refused:
        let(world)
    assert refused.value.code == trials.FIRST
    # an urgent fix may, with its reason, and it names nobody who tried it
    allowed = let(world, urgent="Nobody can submit")
    assert (allowed.sha, allowed.urgent, allowed.tried_by) == ("now", "Nobody can submit", None)


def test_what_was_tried_whole_is_released_and_only_that(world: Any) -> None:
    world.trial, world.ran = trial(), {world.flow["key"]}
    allowed = let(world, urgent="typed, and not needed")
    assert (allowed.sha, allowed.tried_by, allowed.urgent) == ("now", "Asha", None)
    assert world.asked == [(2, world.flow["key"])]  # on the version that was tried
    with pytest.raises(Conflict):  # another draft than the dialog showed
        let(world, sha="before")


def test_nothing_is_asked_where_nothing_changed_or_it_is_off(world: Any) -> None:
    world.unpublished = False
    assert let(world) == trials.Let(sha="now")  # this draft and no later one
    world.unpublished, world.on = True, False
    assert let(world) == trials.Let(sha=None)


def test_a_copy_that_is_away_doesnt_stop_an_urgent_fix(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def away(*_: Any) -> Any:
        raise OSError("down")

    world.trial = trial()
    monkeypatch.setattr(trials, "_context", away)
    with pytest.raises(Conflict, match="didn't answer"):
        let(world)
    assert let(world, urgent="Nobody can submit").urgent == "Nobody can submit"


def test_what_the_console_hears() -> None:
    assert trials._out(trial()).ends_at == AT + timedelta(days=7)
    assert trials._out(trial(keep=True)).ends_at is None
    assert trials._out(trial(ready_at=None)).state == "making"
    assert trials._out(trial(ready_at=None, error="no more projects")).state == "failed"
    assert trials._out(trial(ready_at=None, copy_id=None)).state == "failed"
    name = trials._name("a" * clients.SLUG_MAX)
    assert len(name) == clients.SLUG_MAX and name != trials._name("a" * clients.SLUG_MAX)


def test_it_is_on_by_itself_only_where_a_copy_can_be_made(monkeypatch: pytest.MonkeyPatch) -> None:
    from zm_api import settings

    for name in ("TRY_BEFORE_RELEASE", "RAILWAY_ENVIRONMENT_ID"):
        monkeypatch.delenv(name, raising=False)
    assert not settings.try_before_release()
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "e")
    assert settings.try_before_release()
    monkeypatch.setenv("TRY_BEFORE_RELEASE", "off")
    assert not settings.try_before_release()
