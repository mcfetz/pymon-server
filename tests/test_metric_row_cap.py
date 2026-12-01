"""Tests for the row cap and the default window on the history read endpoints.

Covers GET /metrics, /metrics/<agentid>, /metrics/<agentid>/<pluginid> and
/agents/<a>/plugins/<p>/metrics/<b64> (PYMON_MAX_METRIC_ROWS,
PYMON_METRIC_DEFAULT_WINDOW_DAYS). Before the cap these endpoints returned the
complete stored history - 25.9 million rows in production, several GB of Python
objects per request.
"""

import base64
import json
import os
import shutil
import sys
import tempfile
from datetime import UTC, datetime, timedelta

TMP = tempfile.mkdtemp(prefix="pymon_metric_cap_")
os.environ["PYMON_DATA_DIR"] = TMP
# Small limits, so the test does not have to write 200k rows.
os.environ["PYMON_MAX_METRIC_ROWS"] = "5"
os.environ["PYMON_METRIC_DEFAULT_WINDOW_DAYS"] = "7"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash  # noqa: E402

from config import MAX_METRIC_ROWS, METRIC_HISTORY_DEFAULT_WINDOW_DAYS  # noqa: E402
from core import app, SessionLocal  # noqa: E402
from db_models import Alarm, AuditLog, MetricNote, Metrics  # noqa: E402

import routes.admin  # noqa: E402,F401
import routes.agents  # noqa: E402,F401
import routes.auth  # noqa: E402,F401
import routes.metrics  # noqa: E402,F401

CONF = os.path.join(TMP, "conf")
os.makedirs(CONF, exist_ok=True)
with open(os.path.join(CONF, "agents.json"), "w", encoding="utf-8") as handle:
    json.dump(
        {
            "agents": {"testagent": {"apikey": "testkey", "enabled": True}},
            "groups": {},
        },
        handle,
    )
with open(os.path.join(CONF, "users.json"), "w", encoding="utf-8") as handle:
    json.dump({"daniel": generate_password_hash("secret")}, handle)

AGENT_HEADERS = {"agentid": "testagent", "X-API-Key": "testkey"}
AGENT = "a1"
PLUGIN = "p1"
METRIC = "cap.test"


def _ts(seconds_ago: float) -> datetime:
    """Naive UTC, exactly like the timestamps the ingest stores."""
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds_ago)


def _reset_data():
    session = SessionLocal()
    try:
        session.query(MetricNote).delete()
        session.query(Alarm).delete()
        session.query(Metrics).delete()
        session.query(AuditLog).delete()
        session.commit()
    finally:
        session.close()


def _add_metric(value: float, seconds_ago: float, metric: str = METRIC) -> int:
    session = SessionLocal()
    try:
        row = Metrics(
            agentid=AGENT,
            pluginid=PLUGIN,
            metric=metric,
            timestamp=_ts(seconds_ago),
            received_at=_ts(seconds_ago),
            value_float=value,
        )
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


def _add_alarm(metrics_id: int, rule_id: str, acknowledged: bool) -> int:
    session = SessionLocal()
    try:
        row = Alarm(
            agentid=AGENT,
            rule_id=rule_id,
            pluginid=PLUGIN,
            metric=METRIC,
            severity="warning",
            metrics_id=metrics_id,
            acknowledged=acknowledged,
        )
        session.add(row)
        session.commit()
        return row.id
    finally:
        session.close()


def _metric_url(metric: str = METRIC) -> str:
    encoded = base64.urlsafe_b64encode(metric.encode("utf-8")).decode("ascii")
    return f"/agents/{AGENT}/plugins/{PLUGIN}/metrics/{encoded}"


def _values(rows):
    return [row["value"] for row in rows]


def test_config_reads_the_env_override():
    # The import above ran with PYMON_MAX_METRIC_ROWS=5 / window=7 days.
    assert MAX_METRIC_ROWS == 5, MAX_METRIC_ROWS
    assert METRIC_HISTORY_DEFAULT_WINDOW_DAYS == 7.0, METRIC_HISTORY_DEFAULT_WINDOW_DAYS


def test_metric_history_is_capped_to_the_newest_rows():
    _reset_data()
    for i in range(8):
        # value 1 is the oldest, value 8 the newest
        _add_metric(float(i + 1), seconds_ago=800 - 100 * i)

    response = app.test_client().get(_metric_url(), headers=AGENT_HEADERS)
    assert response.status_code == 200, response.status_code
    # newest five, ascending - not the oldest five of the metric
    assert _values(response.get_json()) == [4.0, 5.0, 6.0, 7.0, 8.0]
    assert response.headers.get("X-Truncated") == "true"


def test_metric_history_below_the_cap_has_no_truncation_header():
    _reset_data()
    for i in range(3):
        _add_metric(float(i + 1), seconds_ago=300 - 100 * i)

    response = app.test_client().get(_metric_url(), headers=AGENT_HEADERS)
    assert response.status_code == 200
    assert _values(response.get_json()) == [1.0, 2.0, 3.0]
    assert response.headers.get("X-Truncated") is None


def test_metric_history_defaults_to_the_recent_window():
    _reset_data()
    _add_metric(99.0, seconds_ago=30 * 24 * 3600)  # outside the 7 day window
    for i in range(3):
        _add_metric(float(i + 1), seconds_ago=300 - 100 * i)

    client = app.test_client()
    response = client.get(_metric_url(), headers=AGENT_HEADERS)
    assert response.status_code == 200
    assert _values(response.get_json()) == [1.0, 2.0, 3.0]

    # An explicit range always wins over the default window.
    response = client.get(
        _metric_url(),
        query_string={"from": (_ts(40 * 24 * 3600)).isoformat() + "Z"},
        headers=AGENT_HEADERS,
    )
    assert response.status_code == 200
    assert _values(response.get_json()) == [99.0, 1.0, 2.0, 3.0]


def test_metrics_all_is_capped():
    _reset_data()
    for i in range(8):
        _add_metric(float(i + 1), seconds_ago=800 - 100 * i)

    response = app.test_client().get("/metrics", headers=AGENT_HEADERS)
    assert response.status_code == 200
    assert _values(response.get_json()) == [4.0, 5.0, 6.0, 7.0, 8.0]
    assert response.headers.get("X-Truncated") == "true"


def test_metrics_for_agent_is_capped():
    _reset_data()
    for i in range(8):
        _add_metric(float(i + 1), seconds_ago=800 - 100 * i)

    response = app.test_client().get(f"/metrics/{AGENT}", headers=AGENT_HEADERS)
    assert response.status_code == 200
    assert _values(response.get_json()) == [4.0, 5.0, 6.0, 7.0, 8.0]
    assert response.headers.get("X-Truncated") == "true"


def test_metrics_for_agent_plugin_is_capped():
    _reset_data()
    for i in range(8):
        _add_metric(float(i + 1), seconds_ago=800 - 100 * i)

    response = app.test_client().get(
        f"/metrics/{AGENT}/{PLUGIN}", headers=AGENT_HEADERS
    )
    assert response.status_code == 200
    assert _values(response.get_json()) == [4.0, 5.0, 6.0, 7.0, 8.0]
    assert response.headers.get("X-Truncated") == "true"


def test_time_from_filter_still_applies_to_metrics_all():
    _reset_data()
    for i in range(4):
        _add_metric(float(i + 1), seconds_ago=400 - 100 * i)

    response = app.test_client().get(
        "/metrics",
        query_string={"time-from": _ts(250).isoformat() + "Z"},
        headers=AGENT_HEADERS,
    )
    assert response.status_code == 200
    assert _values(response.get_json()) == [3.0, 4.0]


def test_metric_history_keeps_alarm_metadata():
    _reset_data()
    metric_id = _add_metric(7.5, seconds_ago=100)
    first_alarm = _add_alarm(metric_id, "rule_a", acknowledged=True)
    second_alarm = _add_alarm(metric_id, "rule_b", acknowledged=False)

    response = app.test_client().get(_metric_url(), headers=AGENT_HEADERS)
    assert response.status_code == 200
    rows = response.get_json()
    # The outer join keeps one data point per alarm (unchanged behaviour).
    assert len(rows) == 2, rows
    assert [row["value"] for row in rows] == [7.5, 7.5]
    assert sorted(row["alarm_id"] for row in rows) == sorted(
        [first_alarm, second_alarm]
    )
    assert any(row["acknowledged"] is True for row in rows)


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
