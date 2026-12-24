import json
from pathlib import Path
from typing import Any

import pytest

from zm_api import cli, templates


def test_loads_the_disk_templates() -> None:
    found = templates.load_templates()
    assert [t.key for t in found] == ["blank", "matrix-retail", "qsr"]
    assert all(t.version == 1 and t.workflow["schema_version"] == 8 for t in found)
    assert found[1].name == templates.TEMPLATE_NAMES["matrix-retail"]


def test_invalid_template_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "workflow.json").write_text(json.dumps({"schema_version": 1}))
    monkeypatch.setattr(templates, "TEMPLATES_DIR", tmp_path)
    with pytest.raises(templates.TemplateError, match="broken: org"):
        templates.load_templates()


def test_sync_needs_a_database_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("PLATFORM_DATABASE_URL", raising=False)
    assert cli.main(["templates", "sync"]) == 1
    assert "PLATFORM_DATABASE_URL is not set" in capsys.readouterr().err


def test_sync_refuses_a_disk_key_a_client_template_has() -> None:
    import asyncio
    from types import SimpleNamespace

    class Conn:
        def __init__(self, taken: list[str]) -> None:
            self.taken, self.ran = taken, 0

        async def execute(self, statement: Any, params: Any = None) -> Any:
            if params and "keys" in params:
                return [(k,) for k in params["keys"] if k in self.taken]
            self.ran += 1
            return SimpleNamespace()

    found = templates.load_templates()
    clash = Conn(["qsr"])
    with pytest.raises(templates.TemplateError, match="qsr"):
        asyncio.run(templates.sync(clash, found))  # type: ignore[arg-type]
    assert clash.ran == 0  # nothing was written
    free = Conn([])
    asyncio.run(templates.sync(free, found))  # type: ignore[arg-type]
    assert free.ran == len(found)


# --- what an owner and the agent are offered (#439) -------------------------------------------


def _row(key: str, origin: str = "disk") -> templates.TemplateRow:
    return templates.TemplateRow(key, key, origin, {})


def test_blank_is_offered_first_then_examples_then_client_templates() -> None:
    rows = [_row("shop_v2", "client"), _row("qsr"), _row("matrix-retail"), _row("blank")]
    assert [r.key for r in templates.offered(rows)] == ["blank", "matrix-retail", "shop_v2"]


def test_a_client_template_is_never_taken_for_a_test_only_or_default_one() -> None:
    """Only disk rows are hidden or put first: the keys can't collide (sync refuses), but the
    rule is the origin's, not the key's alone."""
    rows = [_row("qsr", "client"), _row("zeta")]
    assert [r.key for r in templates.offered(rows)] == ["zeta", "qsr"]


def test_the_default_and_test_only_templates_are_on_disk() -> None:
    disk = {t.key for t in templates.load_templates()}
    assert templates.DEFAULT_TEMPLATE in disk
    assert templates.TEST_ONLY <= disk
    assert templates.DEFAULT_TEMPLATE not in templates.TEST_ONLY
    assert templates.TEMPLATE_NAMES["matrix-retail"] == "Retail store launch (example)"
