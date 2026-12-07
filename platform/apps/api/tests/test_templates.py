import json
from pathlib import Path
from typing import Any

import pytest

from zm_api import cli, templates


def test_loads_the_disk_templates() -> None:
    found = templates.load_templates()
    assert [t.key for t in found] == ["blank", "matrix-retail", "qsr"]
    assert all(t.version == 1 and t.workflow["schema_version"] == 2 for t in found)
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
