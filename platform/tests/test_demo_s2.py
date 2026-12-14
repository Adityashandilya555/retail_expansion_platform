"""The Sprint 2 demo script's checks (#49), in the unit run; the demo itself, its reset included,
runs against the local stack in tests/isolation/test_demo_s2.py."""

import importlib
import json
from pathlib import Path
from types import ModuleType

import httpx
import pytest

USERS = [
    {"email": f"{d}{n}@x.demo", "password": "p", "department": d, "level": n}
    for d in ("bd", "legal")
    for n in (1, 2)
]


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("demo_s2")


def api(*labels: str, started: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/login":
            return httpx.Response(200, json={"access_token": "t"})
        if request.url.path == "/app/ui":
            fields = [{"key": x.lower(), "label": x} for x in labels]
            flow = {"key": "store_launch", "start_fields": fields}
            return httpx.Response(200, json={"release": {"version": 1}, "flows": [flow]})
        started.append(json.loads(request.content))
        return httpx.Response(201, json={"code": "MX-0001"})

    return httpx.MockTransport(handler)


def test_seed_starts_one_site_with_its_city(
    demo: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    (tmp_path / ".demo-users.json").write_text(json.dumps({"users": USERS}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("API_BASE_URL", "https://api.test")
    monkeypatch.delenv("DEMO_USERS_FILE", raising=False)
    started: list[dict] = []
    assert demo.main(["--client", "MX"], transport=api("City", started=started)) == 0
    assert "MX-0001 (Indiranagar) runs on v1" in capsys.readouterr().out
    assert [s["values"]["city"] for s in started] == ["Bengaluru"]


@pytest.mark.parametrize("labels", [("City", "State"), ("City", "District"), ("Address",)])
def test_seed_refuses_a_release_the_change_request_would_not_change(
    demo: ModuleType, labels: tuple[str, ...]
) -> None:
    started: list[dict] = []
    http = httpx.Client(base_url="http://api.test", transport=api(*labels, started=started))
    with pytest.raises(demo.DemoError, match="--reset"):
        demo.seed(http, "MX", USERS)
    assert started == []


@pytest.mark.parametrize("args", [["--reset"], ["--owner", "o@x.demo"]])
def test_reset_and_owner_go_together(demo: ModuleType, args: list[str]) -> None:
    with pytest.raises(SystemExit):
        demo.main(["--client", "MX", *args])
