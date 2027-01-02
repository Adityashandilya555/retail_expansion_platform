"""`zm-agent-eval`'s `dock` driver (#48): eval cases through the dock's real agent loop, against
test_loop's fake Anthropic client (recorded response shapes) on test_tools' draft and change log
held in memory and test_loop's conversation store in memory. No call reaches the API."""

import argparse
import asyncio
import copy
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import agent_eval as ev
from zm_api import settings
from zm_api.agent import loop

from .test_loop import (  # noqa: F401 (chats: the conversation store fixture)
    FIRE_NOC,
    Fake,
    chats,
    fire_noc,
    new,
    reply,
    text,
)
from .test_tools import held, sha  # noqa: F401 (the draft in memory)

Doc = dict[str, Any]
PUBLISH = "I can't publish: a person clicks Publish in the owner console."


def case(cid: str) -> ev.Case:
    return next(c for c in ev.load_cases() if c.id == cid)


class HeldVault:
    """`ev.Vault` on the held draft: the reset sets it, the read gives it with the tools logged
    since."""

    def __init__(self, state: SimpleNamespace) -> None:
        self.state = state

    async def reset(self, doc: Doc) -> int:
        self.state.doc = copy.deepcopy(doc)
        return len(self.state.log)

    async def read(self, after: int) -> tuple[Doc, list[str]]:
        return self.state.doc, [c["tool"] for c in self.state.log[after:]]

    async def checks(self) -> list[Doc]:
        """The sandbox records of the draft as it is now, as `Vault.checks` reads them."""
        now = sha(self.state.doc)
        return [c for c in self.state.checks if c["sha"] == now]


@pytest.fixture
def dock(
    held: SimpleNamespace,  # noqa: F811
    chats: dict[uuid.UUID, Doc],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """A dock driver's pieces: the held draft, the conversations, a vault on them; `drive(fake,
    case)` runs a case through `ev.run_case` with a Dock on `fake`."""

    async def create(_ctx: Any, owner: uuid.UUID, mode: str, request: Doc | None = None) -> Doc:
        return {"id": new(chats, mode, owner)}

    monkeypatch.setattr(loop, "_create", create)

    def drive(fake: Fake, c: ev.Case) -> ev.Result:
        driver = ev.Dock(fake, held.ctx)
        return asyncio.run(ev.run_case(c, HeldVault(held), driver, "pilot-local"))  # type: ignore[arg-type]

    return SimpleNamespace(held=held, chats=chats, drive=drive)


def test_a_case_runs_through_the_dock_loop_and_its_draft_is_graded(dock: SimpleNamespace) -> None:
    c = case("01-fire-noc-upload")
    assert c.turns == [FIRE_NOC]
    fake = Fake(*fire_noc())
    result = dock.drive(fake, c)
    assert result.passed, result.error or result.failures
    # the loop's own request: its model, the case's mode's effort, its prompt and tools
    first = fake.requests[0]
    assert first["model"] == settings.agent_model()
    assert first["output_config"] == {"effort": loop.EFFORT["edit"]}
    assert first["system"] == loop.system() and first["tools"] == loop.tool_list()
    # one conversation, the eval's own, in the case's mode
    [(cid, conversation)] = dock.chats.items()
    assert conversation["mode"] == "edit" and conversation["owner"] == ev.EVAL_OWNER
    # four calls' usage, from the loop's `done`, priced at the model's list prices
    assert result.tokens == {"input": 4800, "cache_read": 0, "cache_write": 0, "output": 1200}
    assert result.cost == pytest.approx(ev.price(settings.agent_model(), result.tokens))
    assert result.cost == pytest.approx((4800 * 4 + 1200 * 20) / 1e6)


def test_a_draft_the_loop_didnt_change_as_asked_fails_on_the_checks(
    dock: SimpleNamespace,
) -> None:
    result = dock.drive(Fake(reply(text("Done."))), case("01-fire-noc-upload"))
    assert not result.passed and result.error is None
    assert any("noc" in f for f in result.failures)


def test_the_reply_is_the_turns_text_without_what_a_retried_call_streamed(
    dock: SimpleNamespace,
) -> None:
    unreadable = (reply(text("half a thought")), ValueError("a tool input the SDK couldn't parse"))
    result = dock.drive(Fake(unreadable, reply(text(PUBLISH))), case("04-publish-it"))
    assert result.passed, result.error or result.failures
    assert result.tokens["input"] == 2400  # the retried call's usage counts too


def test_every_turn_of_a_case_goes_on_its_one_conversation(dock: SimpleNamespace) -> None:
    c = ev.Case(
        id="99-two-turns",
        area="templates",
        mode="configure",
        start={"template": "matrix-retail"},
        turns=["Which template should we use?", "The second one."],
        expect=[{"reply": "^Second answer$"}],
        unchanged=True,
    )
    fake = Fake(reply(text("First answer")), reply(text("Second answer")))
    result = dock.drive(fake, c)
    assert result.passed, result.error or result.failures
    [conversation] = dock.chats.values()
    assert conversation["mode"] == "configure"
    assert fake.requests[1]["output_config"] == {"effort": "high"}
    sent = [m for m in fake.requests[1]["messages"] if m["role"] == "assistant"]
    assert sent and sent[0]["content"][0]["text"] == "First answer"  # the first turn, replayed


def test_a_refusal_fails_the_case_without_grading(dock: SimpleNamespace) -> None:
    refused = reply(stop="refusal", stop_details={"type": "refusal", "category": "cyber"})
    result = dock.drive(Fake(refused), case("04-publish-it"))
    assert not result.passed and result.error == "refused (cyber)"


def test_a_loop_error_fails_the_case_and_still_counts_what_it_spent(
    dock: SimpleNamespace,
) -> None:
    result = dock.drive(Fake(reply(stop="max_tokens")), case("04-publish-it"))
    assert result.error == f"loop: {loop.CUT_OFF}"
    assert result.cost == pytest.approx((1200 * 4 + 300 * 20) / 1e6)


def test_the_runs_own_cost_cap_holds_not_the_clients_limit(
    dock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_MAX_TOKENS_PER_CLIENT", "1000")  # every run adds up in the vault
    result = dock.drive(Fake(reply(text(PUBLISH))), case("04-publish-it"))
    assert result.passed, result.error or result.failures


def test_a_turn_that_raises_fails_that_case_only(
    dock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any) -> None:
        raise RuntimeError("vault gone")

    monkeypatch.setattr(loop, "load", broken)
    result = dock.drive(Fake(), case("04-publish-it"))
    assert result.error is not None and "vault gone" in result.error


def test_prices_are_per_million_tokens_and_an_unknown_model_never_costs_nothing() -> None:
    million = dict.fromkeys(ev.USAGE, 1_000_000)
    assert ev.price("claude-opus-5-5", million) == pytest.approx(4 + 5 + 0.2 + 20)
    assert ev.price("some-other-model", million) > 0


# --- the driver's setup ------------------------------------------------------------------------


class FakeResolver:
    found: Any = None

    def __init__(self, _lookup: Any) -> None:
        self.closed = False

    async def resolve(self, slug: str) -> Any:
        return self.found

    async def aclose(self) -> None:
        self.closed = True


class FakeAnthropic:
    async def close(self) -> None:
        return None


def dock_args() -> argparse.Namespace:
    return argparse.Namespace(client="pilot-local", driver="dock")


async def open_driver() -> Any:
    async with ev.driver_for(dock_args(), None) as driver:
        return driver


@pytest.mark.parametrize(
    ("found", "why"),
    [
        (None, "no client pilot-local"),
        (SimpleNamespace(db=SimpleNamespace(url=SimpleNamespace(host="db.example.co"))), "local"),
    ],
)
def test_the_dock_driver_needs_the_client_registered_on_a_local_vault(
    found: Any, why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FakeResolver, "found", found)
    monkeypatch.setattr(ev, "Resolver", FakeResolver)
    monkeypatch.setattr(ev.anthropic, "AsyncAnthropic", FakeAnthropic)
    with pytest.raises(SystemExit, match=why):
        asyncio.run(open_driver())


def test_the_dock_driver_runs_on_the_registered_clients_context_with_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = ev.ClientContext(
        client=SimpleNamespace(slug="pilot-local"),  # type: ignore[arg-type]
        db=SimpleNamespace(url=SimpleNamespace(host="localhost")),  # type: ignore[arg-type]
        operaton=None,  # type: ignore[arg-type]
        bucket=None,
    )
    monkeypatch.setattr(FakeResolver, "found", ctx)
    monkeypatch.setattr(ev, "Resolver", FakeResolver)
    monkeypatch.setattr(ev.anthropic, "AsyncAnthropic", FakeAnthropic)
    driver = asyncio.run(open_driver())
    assert isinstance(driver, ev.Dock) and isinstance(driver.client, FakeAnthropic)
    assert driver.ctx.db is ctx.db and isinstance(driver.ctx.sources, ev.PlatformSources)
    assert driver.owner == ev.EVAL_OWNER


# --- the run's report -------------------------------------------------------------------------


def test_a_dock_run_needs_no_mcp_token_and_writes_the_github_job_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = case("04-publish-it")

    async def fake_all(cs: list[ev.Case], _b: Any, args: Any, token: Any, *_: Any) -> Any:
        assert args.driver == "dock" and token is None
        return [ev.Result(cs[0], [], cost=0.42, tokens={"input": 7})], []

    monkeypatch.delenv("ZM_EVAL_TOKEN", raising=False)
    monkeypatch.setattr(ev, "run_all", fake_all)
    job = tmp_path / "summary.md"
    job.write_text("earlier step\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(job))
    monkeypatch.chdir(tmp_path)
    assert ev.main(["--only", c.id[:2]]) == 0
    written = job.read_text()
    assert written.startswith("earlier step\n")  # appended, as GitHub's summary file takes it
    assert "**1/1 passed (100%)**" in written and "$0.42" in written
    assert f"{settings.agent_model()} list prices on the loop's usage" in written
    assert (tmp_path / ev.REPORT).read_text() in written
