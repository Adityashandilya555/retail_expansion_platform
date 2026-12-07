import pytest

from zm_worker import away, external_tasks, relay


@pytest.fixture(autouse=True)
def no_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts the warehouse relay (#50): never against a real database in these tests
    (test_relay.py calls `relay_client` itself)."""
    monkeypatch.setattr(relay, "run_once", lambda full=False: {})


@pytest.fixture(autouse=True)
def no_away(monkeypatch: pytest.MonkeyPatch) -> None:
    """The out-of-office sweep (#232) runs on the reconcile tick: never against a real registry
    in these tests (test_away.py calls `sweep_all` itself)."""
    monkeypatch.setattr(away, "run_once", lambda: {})


@pytest.fixture(autouse=True)
def no_external(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts the external task loop (#223): never against a real registry in these
    tests (test_external_tasks.py calls the handlers itself)."""
    monkeypatch.setattr(external_tasks, "run_once", lambda: {})
