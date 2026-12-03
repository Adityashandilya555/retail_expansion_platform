import json
import logging

import pytest
from cryptography.fernet import Fernet, InvalidToken

from zm_api.logs import JsonFormatter
from zm_api.secrets import rotate, seal, unseal

DATA = {
    "zm_api_dsn": "postgresql://zm_api:p@db:5432/postgres",
    "zm_engine_dsn": "postgresql://zm_engine:p@db:5432/postgres",
    "service_account_password": "s3cret-ü",
    "service_role_key": "sb_secret_x",
}


@pytest.fixture(autouse=True)
def key(monkeypatch) -> str:
    value = Fernet.generate_key().decode()
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", value)
    return value


def test_round_trip_is_exact() -> None:
    assert unseal(seal(DATA)) == DATA


def test_sealed_bytes_are_opaque() -> None:
    sealed = seal(DATA)
    assert b"zm_api" not in sealed and b"s3cret" not in sealed
    with pytest.raises(json.JSONDecodeError):
        json.loads(sealed)


def test_wrong_key_cannot_open(monkeypatch) -> None:
    sealed = seal(DATA)
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(InvalidToken):
        unseal(sealed)


def test_missing_key_is_a_clear_error(monkeypatch) -> None:
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY")
    with pytest.raises(RuntimeError, match="SECRETS_ENCRYPTION_KEY"):
        seal(DATA)


# --- key rotation and logs (S2-18, #58) -------------------------------------------------------


def test_the_previous_key_still_opens_and_seal_uses_the_current_one(monkeypatch, key) -> None:
    old = seal(DATA)
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY_PREVIOUS", key)
    assert unseal(old) == DATA
    fresh = seal(DATA)
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY_PREVIOUS")
    assert unseal(fresh) == DATA
    with pytest.raises(InvalidToken):
        unseal(old)


def test_rotate_moves_a_token_to_the_current_key(monkeypatch, key) -> None:
    old = seal(DATA)
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY_PREVIOUS", key)
    fresh = rotate(old)
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY_PREVIOUS")
    assert unseal(fresh) == DATA  # the new key alone opens it


def test_rotate_refuses_a_token_neither_key_opens(monkeypatch) -> None:
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY_PREVIOUS", Fernet.generate_key().decode())
    stranger = Fernet(Fernet.generate_key()).encrypt(b"{}")
    with pytest.raises(InvalidToken):
        rotate(stranger)


def test_json_logs_never_print_a_sealed_secret_or_a_dsn_password(caplog) -> None:
    box = seal(DATA)
    log = logging.getLogger("zm_api.test")
    try:
        raise RuntimeError(f"can't connect to {DATA['zm_api_dsn']}")
    except RuntimeError:
        log.exception("vault %s down, secrets %r", DATA["zm_engine_dsn"], box)
    line = JsonFormatter().format(caplog.records[-1])
    assert box.decode() not in line
    assert ":p@" not in line
    assert "postgresql://zm_api:***@db:5432/postgres" in line  # the rest stays readable
    assert json.loads(line)["msg"].startswith("vault postgresql://zm_engine:***@db")
