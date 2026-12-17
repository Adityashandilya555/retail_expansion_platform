"""The release step (issue 363) without an engine: a client already live is left alone."""

from types import SimpleNamespace

import httpx
import pytest

from zm_worker.provision import release
from zm_worker.provision.runner import Context, Settings


@pytest.mark.parametrize("stage", ["live", "rehearsal"])
def test_a_pass_after_go_live_purges_nothing(monkeypatch, stage: str) -> None:
    """A worker that made the client live and stopped before marking the step done leaves the step
    claimable: the next pass must not purge the live client's work."""

    def no_purge(*_args: object) -> None:
        raise AssertionError("purged a client that isn't releasing")

    monkeypatch.setattr(release.context, "open_context", no_purge)
    with httpx.Client() as http:
        release.release(
            Context(
                client_id=None,
                slug="c",
                settings=Settings("", "", "", "", ""),
                secrets={},
                mgmt=http,
                http=http,
                persist_secrets=lambda changes: None,
                persist_columns=lambda columns: None,
                heartbeat=lambda: None,
                sleep=lambda _seconds: None,
                client=lambda: SimpleNamespace(stage=stage),
                go_live=no_purge,
            )
        )
