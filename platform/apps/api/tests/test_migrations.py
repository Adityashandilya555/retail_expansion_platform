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
