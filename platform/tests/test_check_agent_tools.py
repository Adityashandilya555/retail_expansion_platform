"""check_agent_tools.py hands npx only a `rea-agents@<version>` spec from .mcp.json: an option or a
path there stops the check before npx runs (SonarCloud S6350)."""

import json
import runpy
import subprocess
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_agent_tools.py"


def check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str) -> list[list[str]]:
    """Runs the script in a folder whose .mcp.json pins `pin`; each command is recorded and
    answers as a missing tool would."""
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"rea": {"command": "npx", "args": ["-y", pin, "mcp"]}}})
    )
    monkeypatch.chdir(tmp_path)
    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "not here")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert stopped.value.code == 1
    return ran


BAD = ["rea-agents@--global-style", "rea-agents@../../evil", "rea-agents@"]


@pytest.mark.parametrize("pin", BAD)
def test_a_pin_that_isnt_a_version_never_reaches_npx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pin: str
) -> None:
    ran = check(tmp_path, monkeypatch, pin)
    assert not any(cmd[0] == "npx" for cmd in ran)
    assert "unexpected rea pin in .mcp.json" in capsys.readouterr().out


def test_a_version_pin_is_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ran = check(tmp_path, monkeypatch, "rea-agents@6.4.0")
    assert ["npx", "-y", "rea-agents@6.4.0", "mcp"] in ran
