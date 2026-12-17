"""The release step (issue 363) without an engine: a client already live is left alone, and going
live drops the rehearsal's test password."""

from types import SimpleNamespace

import httpx
import pytest

from zm_api.people import TEST_PASSWORD
from zm_worker.provision import release
from zm_worker.provision.runner import Context, Settings


def step_context(stage: str, done: list, go_live) -> Context:
    with httpx.Client() as http:
        return Context(
            client_id=None,
            slug="c",
            settings=Settings("", "", "", "", ""),
            secrets={},
            mgmt=http,
            http=http,
            persist_secrets=lambda changes: done.append(changes),
            persist_columns=lambda columns: None,
            heartbeat=lambda: None,
            sleep=lambda _seconds: None,
            client=lambda: SimpleNamespace(stage=stage),
            go_live=go_live,
        )


@pytest.mark.parametrize("stage", ["live", "rehearsal"])
def test_a_pass_after_go_live_purges_nothing(monkeypatch, stage: str) -> None:
    """A worker that made the client live and stopped before marking the step done leaves the step
    claimable: the next pass must not purge the live client's work."""

    def no_purge(*_args: object) -> None:
        raise AssertionError("purged a client that isn't releasing")

    monkeypatch.setattr(release.context, "open_context", no_purge)
    release.release(step_context(stage, [], no_purge))


def test_the_test_password_is_dropped_before_the_client_goes_live(monkeypatch) -> None:
    done: list = []

    class Vault:
        async def aclose(self) -> None:
            done.append("closed")

    async def purged(*_args: object) -> None:
        done.append("purged")

    monkeypatch.setattr(release.context, "open_context", lambda _row: Vault())
    monkeypatch.setattr(release.purge, "run", purged)
    release.release(step_context("releasing", done, lambda: done.append("live")))
    assert done == ["purged", "closed", {TEST_PASSWORD: None}, "live"]
