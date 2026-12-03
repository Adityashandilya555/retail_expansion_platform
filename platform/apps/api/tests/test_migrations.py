"""The control-plane migrations (Alembic) form one line: two PRs adding a revision after the same
parent would leave two heads, and `alembic upgrade head` in the API's preDeploy would refuse."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def test_the_platform_migrations_have_one_head() -> None:
    heads = ScriptDirectory.from_config(Config(str(INI))).get_heads()
    assert len(heads) == 1, f"several heads {heads}: chain the newer revision after the other"
