import pytest

from zm_worker import relay


@pytest.fixture(autouse=True)
def no_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts the warehouse relay (#50): never against a real database in these tests
    (test_relay.py calls `relay_client` itself)."""
    monkeypatch.setattr(relay, "run_once", lambda full=False: {})
