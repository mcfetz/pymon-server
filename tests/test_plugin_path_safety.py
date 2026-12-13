"""Tests fuer die Plugin-Pfad-Whitelist (config.safe_plugin_path) und fuer die
Werte-Validierung im generierten Agent-Install-Skript.

Hintergrund: Plugin-Namen kommen aus URLs (/plugins/<name>) und aus Metrikdaten,
die Werte des Install-Skripts aus Query-Parametern und Headern. Ohne Whitelist
waeren beide ein Einfallstor (CodeQL py/path-injection bzw. py/reflective-xss).
"""

import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="pymon_plugin_paths_")
os.environ["PYMON_DATA_DIR"] = TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import PLUGINS_DIR, safe_plugin_path  # noqa: E402

from core import app  # noqa: E402

import routes.agents  # noqa: E402,F401
import routes.plugins  # noqa: E402,F401


def test_accepts_plain_names():
    for name in ("cpu", "docker_host", "ucg-eth4", "a", "a" * 64, "0abc", "Docker-Host_1"):
        assert safe_plugin_path(name) is not None, name


def test_rejects_traversal_and_junk():
    for name in (
        "../etc/passwd",
        "../../plugins/cpu",
        "..",
        ".",
        "/etc/passwd",
        "sub/cpu",
        "sub\\cpu",
        "cpu.py",
        "",
        " ",
        "a" * 65,
        "plug in",
        "plug;id",
        "plug$(id)",
        "plug\x00",
        None,
        42,
        ["cpu"],
    ):
        assert safe_plugin_path(name) is None, name


def test_stays_inside_plugins_dir():
    path = safe_plugin_path("cpu")
    assert path is not None
    assert os.path.dirname(os.path.realpath(path)) == os.path.realpath(PLUGINS_DIR)
    assert os.path.basename(path) == "cpu.py"


def test_install_script_rejects_injection():
    client = app.test_client()
    bad_queries = [
        {"agentid": "a1", "apikey": "k1", "server": 'https://x";id;#'},
        {"agentid": "a1", "apikey": "k1", "server": "https://x/$(id)"},
        {"agentid": "a1", "apikey": "k1", "server": "javascript:alert(1)"},
        {"agentid": "a1", "apikey": "k1", "server": "https://x/`id`"},
        {"agentid": 'a";id;#', "apikey": "k1"},
        {"agentid": "a1", "apikey": 'k";id;#'},
        {"agentid": "a1\n", "apikey": "k1"},
    ]
    for query in bad_queries:
        response = client.get("/agent/install.sh", query_string=query)
        assert response.status_code == 400, (query, response.status_code)


def test_install_script_accepts_normal_input():
    client = app.test_client()
    response = client.get(
        "/agent/install.sh",
        query_string={
            "agentid": "a43eue5p",
            "apikey": "abc123_-.",
            "server": "https://pymon.example.org/api",
        },
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'SERVER="https://pymon.example.org/api"' in body
    assert 'AGENTID="a43eue5p"' in body


def test_install_script_uses_forwarded_headers_only_when_sane():
    client = app.test_client()
    ok = client.get(
        "/agent/install.sh",
        query_string={"agentid": "a1", "apikey": "k1"},
        headers={"X-Forwarded-Host": "pymon.example.org", "X-Forwarded-Proto": "https"},
    )
    assert ok.status_code == 200
    assert 'SERVER="https://pymon.example.org/api"' in ok.get_data(as_text=True)

    # Ein Proto ausserhalb http/https darf nicht durchgereicht werden.
    odd = client.get(
        "/agent/install.sh",
        query_string={"agentid": "a1", "apikey": "k1"},
        headers={
            "X-Forwarded-Host": "pymon.example.org",
            "X-Forwarded-Proto": 'https";id;#',
        },
    )
    assert odd.status_code == 200
    assert '";id;#' not in odd.get_data(as_text=True)


def main():
    tests = [
        (name, value)
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    failed = []
    try:
        for name, test in tests:
            try:
                test()
                print(f"  PASS  {name}")
            except Exception as exc:  # noqa: BLE001 - report, do not abort the run
                failed.append(name)
                print(f"  FAIL  {name}: {exc}")
        print()
        print(f"{len(tests) - len(failed)}/{len(tests)} bestanden")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
