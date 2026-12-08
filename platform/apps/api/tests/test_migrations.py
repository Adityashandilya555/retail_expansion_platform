"""The control-plane migrations (Alembic) form one line: two PRs adding a revision after the same
parent would leave two heads, and `alembic upgrade head` in the API's preDeploy would refuse."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def test_the_platform_migrations_have_one_head() -> None:
    heads = ScriptDirectory.from_config(Config(str(INI))).get_heads()
    assert len(heads) == 1, f"several heads {heads}: chain the newer revision after the other"


def test_0005_upgrade_downgrade() -> None:
    """0005 adds the template origin columns and its downgrade drops exactly those (the SQL runs
    in the integration tests' `alembic upgrade head`)."""
    script = ScriptDirectory.from_config(Config(str(INI))).get_revision("0005")
    assert script is not None and script.down_revision == "0004"
    mod = script.module
    up = " ".join(mod.UPGRADE)
    for column in ("origin", "source_client", "source_version", "created_by"):
        assert f"add column {column}" in up
    assert "'disk'" in up and "references platform.owners" in up
    down = " ".join(mod.DOWNGRADE)
    for column in ("origin", "source_client", "source_version", "created_by"):
        assert f"drop column {column}" in down


def test_0006_engine_history_readings() -> None:
    """0006 (S3-60) chains on 0005 and keeps sizes and counts only, per client, gone with it."""
    script = ScriptDirectory.from_config(Config(str(INI))).get_revision("0006")
    assert script is not None and script.down_revision == "0005"
    up = " ".join(script.module.UPGRADE)
    assert "create table platform.engine_history" in up
    assert "references platform.clients (id) on delete cascade" in up
    for column in ("operaton_bytes", "history_bytes", "growth_bytes_30d", "disk_bytes", "largest"):
        assert column in up
    assert script.module.DOWNGRADE == ["drop table platform.engine_history"]
