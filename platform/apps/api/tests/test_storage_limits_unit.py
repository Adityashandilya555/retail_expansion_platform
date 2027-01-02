"""Issue 752: Publish waits until the client's storage takes the draft's biggest upload."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import storage_limits
from zm_api.clients import GB, client_storage
from zm_api.errors import ServiceUnavailable, UnprocessableContent


def draft(**mb: int) -> dict[str, Any]:
    fields = {
        k: {"type": "document", "label": k.title(), "document": {"accept": ["pdf"], "max_mb": n}}
        for k, n in mb.items()
    }
    rows = [[{"field": k}] for k in mb]
    forms = {"f": {"sections": [{"key": "s", "rows": rows}]}}
    return {"fields": fields, "forms": forms, "flows": [{"start": {"form": "f"}}]}


def client(limit: int | None = 50, plan: str | None = "pro", ref: str | None = "ref") -> Any:
    return SimpleNamespace(id="c", supabase_ref=ref, upload_limit_mb=limit, storage_plan=plan)


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """`answers`: what the client's row says at each look; `asked`: the sizes left for it."""
    state = SimpleNamespace(asked=[], answers=[])

    async def ask(_platform: Any, _id: Any, mb: int) -> None:
        state.asked.append(mb)

    async def answer(_platform: Any, _id: Any) -> Any:
        return state.answers.pop(0) if len(state.answers) > 1 else state.answers[0]

    monkeypatch.setattr(storage_limits, "_ask", ask)
    monkeypatch.setattr(storage_limits, "_answer", answer)
    monkeypatch.setattr(storage_limits, "POLL", 0.001)
    return state


def row(limit: int | None = 50, *, waiting: bool = False, **more: Any) -> dict[str, Any]:
    at = datetime.now(UTC) if waiting else None
    return {"wanted_at": at, "refused_mb": None, "problem": None, "upload_limit_mb": limit,
            "storage_plan": "pro", **more}  # fmt: skip


def ensure(who: Any, doc: dict[str, Any], wait: float = 0.05) -> None:
    asyncio.run(storage_limits.ensure(None, who, doc, wait))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("who", "doc"),
    [
        (client(limit=50), draft(loi=25, plan=50)),
        (client(ref=None, limit=None), draft(loi=100)),  # a local client
        (client(limit=None), draft()),  # no uploads
    ],
)
def test_nothing_is_asked_when_the_storage_is_known_to_do(
    worker: SimpleNamespace, who: Any, doc: dict[str, Any]
) -> None:
    ensure(who, doc)
    assert worker.asked == []


def test_a_bigger_upload_waits_for_the_limit_to_be_raised(worker: SimpleNamespace) -> None:
    worker.answers = [row(waiting=True), row(waiting=True), row(80)]
    ensure(client(limit=50), draft(loi=25, plan=80))
    assert worker.asked == [80]


def test_a_plan_that_doesnt_allow_it_names_the_upload_the_limit_and_the_plan(
    worker: SimpleNamespace,
) -> None:
    worker.answers = [row(50, refused_mb=80, storage_plan="free")]
    with pytest.raises(UnprocessableContent) as e:
        ensure(client(limit=None, plan=None), draft(loi=25, plan=80))
    [error] = e.value.errors or []
    assert error.path == "fields.plan.document.max_mb"
    for words in ("'Plan'", "80 MB", "at most 50 MB", "(free)"):
        assert words in error.message


@pytest.mark.parametrize("answer", [row(waiting=True), row(None, problem="ConnectError"), None])
def test_no_answer_or_supabase_down_says_so_and_can_be_tried_again(
    worker: SimpleNamespace, answer: Any
) -> None:
    worker.answers = [answer]
    with pytest.raises(ServiceUnavailable, match="publish again in a minute"):
        ensure(client(limit=None), draft(plan=80))


def test_while_building_only_a_size_the_plan_never_takes_is_a_problem() -> None:
    [gap] = storage_limits.gap(client(plan="free"), draft(loi=25, plan=80))
    assert (gap.rule, gap.path) == ("storage_limit", "fields.plan") and "50 MB" in gap.message
    assert storage_limits.gap(client(plan="free"), draft(plan=50)) == []
    # raised at Publish, or nobody knows yet
    assert storage_limits.gap(client(limit=50, plan="pro"), draft(plan=80)) == []
    assert storage_limits.gap(client(limit=None, plan=None), draft(plan=80)) == []


@pytest.mark.parametrize(
    ("plan", "gb", "share", "warning"),
    [("pro", 79, 0.79, False), ("pro", 80, 0.8, True), ("free", 1, 1.0, True),
     ("enterprise", 500, None, False), (None, 5, None, False)],
)  # fmt: skip
def test_the_console_warns_at_80_percent_of_the_space_all_clients_share(
    plan: str | None, gb: int, share: float | None, warning: bool
) -> None:
    out = client_storage(
        {"measured_at": datetime.now(UTC), "used_bytes": 5, "growth_bytes_30d": 1,
         "upload_limit_mb": 50, "plan": plan, "all_used_bytes": gb * GB}
    )  # fmt: skip
    assert (out.share, out.warning) == (share, warning)
