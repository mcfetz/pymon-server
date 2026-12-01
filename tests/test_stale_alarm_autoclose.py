"""Tests for auto-close of alarms whose metric stopped being reported.

Context (rule ``ruavnjv6``, docker_host ``:image_outdated``): auto_close only
runs inside ``evaluate_single_rule``, which is called per incoming sample. A CI
throwaway container (``bgmon-ci-db``, ``GITEA-ACTIONS-*``) is removed right
after the run, so its ``container:<name>:image_outdated`` metric stops — no
sample, no evaluation, no auto_close, and the alarm sticks until someone acks
it by hand (measured: #14785/#15230, both manual acks).

The fix is opt-in per rule via ``auto_close_stale_seconds``: while a metric
keeps arriving, nothing changes; once it has been missing that long, the
monitor closes the rule's open alarms with ``ack_method=auto_close``.

These tests pin the four things that must not regress:
* opted-in rules close stale alarms (including the boundary),
* fresh metrics keep the alarm open,
* rules that did not opt in (or use no_data) are never touched,
* a stale alarm without a ``_metric_last_seen`` row is left alone.
"""

import json
import os
import shutil
import sys
import tempfile
from datetime import UTC, datetime, timedelta

TMP = tempfile.mkdtemp(prefix="pymon_stale_alarm_")
os.environ["PYMON_DATA_DIR"] = TMP
os.makedirs(os.path.join(TMP, "conf"), exist_ok=True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RULES = {
    # Opted in: auto_close + a positive stale threshold.
    "roptin": {
        "title": "opt-in",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
        "auto_close_stale_seconds": 900,
    },
    "rfresh": {
        "title": "opt-in (fresh sample keeps it open)",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
        "auto_close_stale_seconds": 900,
    },
    # auto_close but no stale threshold -> unchanged behaviour.
    "rnoopt": {
        "title": "no stale field",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
    },
    # Stale threshold but auto_close off -> never touched.
    "rnoauto": {
        "title": "auto_close off",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": False,
        "auto_close_stale_seconds": 900,
    },
    # no_data rule: a missing sample IS the alarm, never self-close it.
    "rnodata": {
        "title": "no_data rule",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "containers_running",
        "condition": "no_data",
        "threshold": 900,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
        "auto_close_stale_seconds": 900,
    },
    "rdisabled": {
        "title": "disabled",
        "enabled": False,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
        "auto_close_stale_seconds": 900,
    },
    "rzero": {
        "title": "zero threshold",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
        "auto_close_stale_seconds": 0,
    },
    "rbad": {
        "title": "garbage threshold",
        "enabled": True,
        "pluginid": "docker_host",
        "metric": "container:.*:image_outdated",
        "condition": "eq",
        "threshold": 1,
        "scope": "single",
        "severity": "warning",
        "fire": "single",
        "auto_close": True,
        "auto_close_stale_seconds": "abc",
    },
}
with open(os.path.join(TMP, "conf", "rules.json"), "w", encoding="utf-8") as fh:
    json.dump(RULES, fh)

import no_data_monitor  # noqa: E402
from core import SessionLocal  # noqa: E402
from db_models import Alarm, AuditLog, MetricLastSeen, Metrics  # noqa: E402
from rules import load_rules  # noqa: E402


def _reset():
    session = SessionLocal()
    try:
        session.query(AuditLog).delete()
        session.query(Alarm).delete()
        session.query(MetricLastSeen).delete()
        session.query(Metrics).delete()
        session.commit()
    finally:
        session.close()


def _seed(rule_id, metric, last_seen_at, acknowledged=False, track=True):
    """Create a metric row, an alarm and its last-seen tracker row."""
    session = SessionLocal()
    try:
        row = Metrics(
            agentid="a1",
            pluginid="docker_host",
            metric=metric,
            timestamp=datetime.now(UTC).replace(tzinfo=None),
            value_int=1,
        )
        session.add(row)
        session.flush()
        alarm = Alarm(
            agentid="a1",
            rule_id=rule_id,
            pluginid="docker_host",
            metric=metric,
            severity="warning",
            value=1,
            message="test alarm",
            acknowledged=acknowledged,
            ack_method="manual" if acknowledged else None,
            metrics_id=row.id,
        )
        session.add(alarm)
        if track:
            session.add(
                MetricLastSeen(
                    agentid="a1",
                    pluginid="docker_host",
                    metric=metric,
                    last_received_at=last_seen_at,
                )
            )
        session.commit()
        return alarm.id
    finally:
        session.close()


def _candidates(now=None):
    session = SessionLocal()
    try:
        return no_data_monitor._collect_stale_alarm_candidates(
            session, now or datetime.now(UTC)
        )
    finally:
        session.close()


def _alarm(alarm_id):
    session = SessionLocal()
    try:
        return session.query(Alarm).filter(Alarm.id == alarm_id).one()
    finally:
        session.close()


def _now_naive():
    return datetime.now(UTC).replace(tzinfo=None)


def test_opted_in_stale_alarm_is_closed():
    _reset()
    alarm_id = _seed(
        "roptin",
        "container:ci-fixture:image_outdated",
        _now_naive() - timedelta(hours=1),
    )
    candidates = _candidates()
    assert len(candidates) == 1, candidates

    session = SessionLocal()
    try:
        no_data_monitor._apply_stale_alarm_candidates(session, candidates)
        session.commit()
    finally:
        session.close()

    alarm = _alarm(alarm_id)
    assert alarm.acknowledged is True
    assert alarm.ack_method == "auto_close", alarm.ack_method
    assert alarm.acknowledged_by == "system:auto_close", alarm.acknowledged_by
    assert alarm.acknowledged_source == "system", alarm.acknowledged_source
    assert alarm.acknowledged_at is not None

    session = SessionLocal()
    try:
        audits = session.query(AuditLog).filter(AuditLog.action == "alarm.ack").all()
        assert len(audits) == 1, audits
        assert audits[0].actor_type == "system", audits[0].actor_type
    finally:
        session.close()


def test_fresh_metric_keeps_alarm_open():
    _reset()
    alarm_id = _seed(
        "rfresh", "container:fresh:image_outdated", _now_naive() - timedelta(seconds=60)
    )
    assert _candidates() == []
    assert _alarm(alarm_id).acknowledged is False


def test_exactly_at_threshold_closes():
    _reset()
    _seed(
        "roptin", "container:edge:image_outdated", _now_naive() - timedelta(seconds=900)
    )
    assert len(_candidates()) == 1


def test_just_below_threshold_stays_open():
    _reset()
    _seed(
        "roptin",
        "container:edge2:image_outdated",
        _now_naive() - timedelta(seconds=899),
    )
    assert _candidates() == []


def test_auto_close_disabled_is_ignored():
    _reset()
    alarm_id = _seed(
        "rnoauto", "container:x:image_outdated", _now_naive() - timedelta(days=3)
    )
    assert _candidates() == []
    assert _alarm(alarm_id).acknowledged is False


def test_missing_stale_field_is_ignored():
    _reset()
    alarm_id = _seed(
        "rnoopt", "container:y:image_outdated", _now_naive() - timedelta(days=3)
    )
    assert _candidates() == []
    assert _alarm(alarm_id).acknowledged is False


def test_no_data_rule_is_never_closed():
    _reset()
    alarm_id = _seed("rnodata", "containers_running", _now_naive() - timedelta(days=3))
    assert _candidates() == []
    assert _alarm(alarm_id).acknowledged is False


def test_disabled_rule_is_ignored():
    _reset()
    alarm_id = _seed(
        "rdisabled", "container:z:image_outdated", _now_naive() - timedelta(days=3)
    )
    assert _candidates() == []
    assert _alarm(alarm_id).acknowledged is False


def test_untracked_metric_is_left_alone():
    _reset()
    alarm_id = _seed(
        "roptin",
        "container:never-seen:image_outdated",
        _now_naive() - timedelta(days=3),
        track=False,
    )
    assert _candidates() == []
    assert _alarm(alarm_id).acknowledged is False


def test_already_acked_alarm_is_ignored():
    _reset()
    alarm_id = _seed(
        "roptin",
        "container:done:image_outdated",
        _now_naive() - timedelta(days=3),
        acknowledged=True,
    )
    assert _candidates() == []
    alarm = _alarm(alarm_id)
    assert alarm.ack_method == "manual", alarm.ack_method


def test_check_once_closes_stale_alarm_end_to_end():
    _reset()
    alarm_id = _seed(
        "roptin", "container:ci-run:image_outdated", _now_naive() - timedelta(hours=2)
    )
    no_data_monitor.check_stale_alarms_once()
    alarm = _alarm(alarm_id)
    assert alarm.acknowledged is True
    assert alarm.ack_method == "auto_close"


def test_check_once_is_a_noop_when_nothing_is_stale():
    _reset()
    alarm_id = _seed(
        "roptin", "container:live:image_outdated", _now_naive() - timedelta(seconds=30)
    )
    no_data_monitor.check_stale_alarms_once()
    assert _alarm(alarm_id).acknowledged is False


def test_load_rules_parses_optional_seconds():
    rules = {r.id: r for r in load_rules(os.path.join(TMP, "conf", "rules.json"))}
    assert rules["roptin"].auto_close_stale_seconds == 900.0
    assert rules["rnoopt"].auto_close_stale_seconds is None
    assert rules["rzero"].auto_close_stale_seconds is None
    assert rules["rbad"].auto_close_stale_seconds is None
    # unchanged defaults elsewhere
    assert rules["roptin"].auto_close is True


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
