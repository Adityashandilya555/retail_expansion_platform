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


def api(*labels: str, started: list[dict], sites: tuple[dict, ...] = ()) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/login":
            return httpx.Response(200, json={"access_token": "t"})
        if request.url.path == "/app/ui":
            fields = [{"key": x.lower(), "label": x} for x in labels]
            flow = {"key": "store_launch", "start_fields": fields}
            return httpx.Response(200, json={"release": {"version": 1}, "flows": [flow]})
        if request.method == "GET":
            assert dict(request.url.params) == {"flow": "store_launch", "status": "open"}
            return httpx.Response(200, json=list(sites))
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


def site(title: str, version: int) -> dict:
    return {"code": "MX-0007", "title": title, "release_version": version}


@pytest.mark.parametrize(
    ("sites", "reused"),
    [
        ((site("Indiranagar", 1),), True),  # run again: the open site on the live release
        ((site("Indiranagar", 0),), False),  # an earlier run's site, on an older release
        ((site("Koramangala", 1),), False),  # another site
    ],
)
def test_seed_starts_no_second_site_on_the_same_release(
    demo: ModuleType, sites: tuple[dict, ...], reused: bool
) -> None:
    started: list[dict] = []
    http = httpx.Client(
        base_url="http://api.test", transport=api("City", started=started, sites=sites)
    )
    code, version, new = demo.seed(http, "MX", USERS)
    assert (code, version, new) == (("MX-0007", 1, False) if reused else ("MX-0001", 1, True))
    assert len(started) == (0 if reused else 1)


@pytest.mark.parametrize(
    ("drafted", "people", "requests", "unchanged"),
    [(False, 0, 0, True), (True, 0, 0, False), (False, 2, 0, False), (False, 0, 1, False)],
)
def test_reset_says_unchanged_only_when_it_did_nothing(
    demo: ModuleType, drafted: bool, people: int, requests: int, unchanged: bool
) -> None:
    assert ("unchanged" in demo.said("pilot", drafted, people, requests)) is unchanged


def test_reset_calls_the_agents_tool_as_it_is() -> None:
    """The reset itself runs only against the local stack: a new argument must have a default."""
    import inspect

    from zm_api.agent.tools import reset_draft

    inspect.signature(reset_draft).bind("ctx", "by", "args")
