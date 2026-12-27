"""Tests fuer die Fehler- und SSRF-Guards im Notification-Test.

CodeQL-Befunde vom 27.12.2026:
* py/stack-trace-exposure - ``str(e)`` der vier Notification-Test-Zweige in
  routes/admin.py und die Regex-Fehlermeldung in routes/metrics.py gaben den
  Exception-Text an den Client.
* py/full-ssrf - die ntfy-URL im Test-Endpunkt wird vom Request-Body bestimmt;
  _validate_ntfy_url prueft nur den literalen Host, nicht die DNS-Aufloesung,
  und urllib folgt standardmaessig Redirects.
"""

import os
import shutil
import sys
import tempfile
import urllib.error

TMP = tempfile.mkdtemp(prefix="pymon_notify_error_")
os.environ["PYMON_DATA_DIR"] = TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routes.admin import _notification_test_error, _ntfy_host_is_public  # noqa: E402


def test_exception_text_does_not_reach_the_client():
    for exc in (
        RuntimeError("password=hunter2 dial tcp 10.0.0.5:25"),
        ValueError("secret detail"),
    ):
        message = _notification_test_error(exc)
        assert message == "notification test failed", message
        for leak in ("hunter2", "10.0.0.5", "secret"):
            assert leak not in message


def test_http_and_url_errors_are_classified_without_details():
    assert _notification_test_error(urllib.error.URLError("boom")) == "notification service unreachable"
    assert _notification_test_error(TimeoutError("timed out")) == "notification service timed out"
    http = urllib.error.HTTPError("https://ntfy.sh", 404, "Not Found", None, None)
    try:
        assert _notification_test_error(http) == "notification service returned HTTP 404"
    finally:
        http.close()


def test_ntfy_host_must_resolve_to_public_addresses():
    assert _ntfy_host_is_public("") is False
    assert _ntfy_host_is_public("localhost") is False
    assert _ntfy_host_is_public("127.0.0.1") is False
    assert _ntfy_host_is_public("::1") is False
    assert _ntfy_host_is_public("10.1.2.3") is False
    assert _ntfy_host_is_public("1.1.1.1") is True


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
