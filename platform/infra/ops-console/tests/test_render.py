"""The ops console's start script (#87): neo's backends and nginx's proxies from OPS_ENGINES, an
allowlist that is never left open, and refusals that stop the container with a reason. How nginx
then behaves is in test_console.py."""

import json
import re
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
SCRIPT = HERE / "render.sh"
ENGINES = "pilot=operaton-pilot.railway.internal:8080 qsr=operaton-qsr.railway.internal:8080"


def render(
    tmp_path: Path, nameserver: str = "fd12::10", **env: str
) -> subprocess.CompletedProcess[str]:
    resolv = tmp_path / "resolv.conf"
    resolv.write_text(f"search railway.internal\nnameserver {nameserver}\n")
    base = {
        "PATH": "/usr/bin:/bin",
        "CONF_DIR": str(tmp_path / "conf"),
        "RESOLV_CONF": str(resolv),
    }
    return subprocess.run(["sh", str(SCRIPT)], env=base | env, capture_output=True, text=True)


def test_two_engines_become_two_backends_and_two_proxies(tmp_path: Path) -> None:
    done = render(
        tmp_path, OPS_ENGINES=ENGINES, OPS_ALLOW="203.0.113.0/24, 2001:db8::/32", PORT="9000"
    )
    assert done.returncode == 0, done.stderr
    config = json.loads((tmp_path / "conf" / "config.json").read_text())
    assert config == {
        "backends": [
            {"name": "pilot", "url": "/engines/pilot"},
            {"name": "qsr", "url": "/engines/qsr"},
        ],
        "authMode": "basic",
    }
    conf = (tmp_path / "conf" / "ops-console.conf").read_text()
    assert "listen 9000;" in conf and "resolver [fd12::10] valid=30s ipv6=on;" in conf
    # neo asks `${url}/engine-rest/...`: the proxy strips /engines/<slug> and keeps the rest
    assert "location ^~ /engines/pilot/engine-rest/ {" in conf
    plain = "http"  # the default scheme on the private network
    assert f"set $engine {plain}://operaton-pilot.railway.internal:8080;" in conf
    assert "rewrite ^/engines/pilot/(.*)$ /$1 break;" in conf
    assert "allow 203.0.113.0/24;" in conf and "allow 2001:db8::/32;" in conf
    assert conf.index("allow 2001:db8::/32;") < conf.index("deny all;")
    assert "X-Frame-Options DENY" in conf
    assert "set_real_ip_from 100.64.0.0/10;" in conf  # Railway's edge, unless OPS_EDGE says


def test_https_engines_when_asked(tmp_path: Path) -> None:
    done = render(tmp_path, OPS_ENGINES=ENGINES, OPS_ALLOW="10.0.0.0/8", OPS_ENGINE_SCHEME="https")
    assert done.returncode == 0, done.stderr
    conf = (tmp_path / "conf" / "ops-console.conf").read_text()
    assert "set $engine https://operaton-qsr.railway.internal:8080;" in conf


def test_an_ipv4_nameserver_is_not_bracketed(tmp_path: Path) -> None:
    assert render(tmp_path, "10.0.0.2", OPS_ENGINES=ENGINES, OPS_ALLOW="10.0.0.0/8").returncode == 0
    assert "resolver 10.0.0.2 " in (tmp_path / "conf" / "ops-console.conf").read_text()


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({"OPS_ENGINES": ENGINES}, "set OPS_ALLOW"),
        ({"OPS_ALLOW": "10.0.0.0/8"}, "set OPS_ENGINES"),
        (
            {"OPS_ENGINES": "bad;slug=x:8080", "OPS_ALLOW": "10.0.0.0/8"},
            "is not a client slug",
        ),
        (
            {"OPS_ENGINES": "pilot=x:8080/engine-rest", "OPS_ALLOW": "10.0.0.0/8"},
            "no scheme or path",
        ),
        ({"OPS_ENGINES": "pilot", "OPS_ALLOW": "10.0.0.0/8"}, "is not slug=host:port"),
        (
            {"OPS_ENGINES": f"{ENGINES},pilot=y:8080", "OPS_ALLOW": "10.0.0.0/8"},
            "listed twice",
        ),
        ({"OPS_ENGINES": ENGINES, "OPS_ALLOW": "all"}, "is not an address or CIDR"),
        ({"OPS_ENGINES": ENGINES, "OPS_ALLOW": "10.0.0.0/8 ::/0"}, "'::/0' is every address"),
        ({"OPS_ENGINES": ENGINES, "OPS_ALLOW": " , "}, "holds no address"),
        (
            {"OPS_ENGINES": ENGINES, "OPS_ALLOW": "10.0.0.0/8", "OPS_EDGE": "0.0.0.0/0"},
            "OPS_EDGE: '0.0.0.0/0' is every address",
        ),
        (
            {"OPS_ENGINES": ENGINES, "OPS_ALLOW": "10.0.0.0/8", "OPS_ENGINE_SCHEME": "ftp"},
            "http or https",
        ),
        (
            {"OPS_ENGINES": ENGINES, "OPS_ALLOW": "10.0.0.0/8", "PORT": "80;"},
            "PORT must be a number",
        ),
    ],
)
def test_a_bad_setting_stops_the_container_and_says_why(
    tmp_path: Path, env: dict[str, str], reason: str
) -> None:
    done = render(tmp_path, **env)
    assert done.returncode == 1 and reason in done.stderr
    assert not (tmp_path / "conf" / "config.json").exists()


def test_the_image_copies_neo_from_where_its_build_puts_it() -> None:
    vite = (HERE.parents[2] / "webapps-neo/frontend/vite.config.js").read_text()
    [out] = re.findall(r"outDir: ['\"](\w+)['\"]", vite)  # either quote style
    assert f"COPY --from=build /app/{out} /var/www/html/" in (HERE / "Dockerfile").read_text()
