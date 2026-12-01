"""Background evaluation for rules that detect missing metric data.

Two passes share the monitor thread:

* no-data rules fire when a metric stops arriving (condition ``no_data``).
* rules with ``auto_close`` and an explicit ``auto_close_stale_seconds`` get
  their open alarms closed once their metric has been missing that long — the
  hatch for subjects that vanish for good (a CI container removed after the
  run, a deleted swarm service). Those never emit again, so the in-payload
  auto_close of ``evaluate_single_rule`` can never run and the alarm would
  otherwise stick until someone acks it by hand.
"""

import logging
import threading
from datetime import UTC, datetime

from sqlalchemy import func

from core import DB_WRITE_LOCK, SessionLocal
from db_models import Alarm, MetricLastSeen, Metrics
from rules import (
    PostCommitAction,
    Rule,
    _ack_open_alarms,
    _maybe_create_alarm,
    _resolve_threshold,
    has_open_alarm,
    load_rules,
    _rule_applies_to_agent,
)

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 30


def _latest_metrics_for_rule(session, rule) -> list[dict]:
    """Return one latest received metric per agent for an exact rule metric.

    Uses the per-metric last-received tracker, which is updated on every ingest
    (including discarded unchanged values), so no-data rules keep working when
    the discard feature suppresses writes for stable metrics.
    """
    rows = (
        session.query(
            MetricLastSeen.agentid,
            func.max(MetricLastSeen.last_received_at).label("last_received_at"),
        )
        .where(
            MetricLastSeen.pluginid == rule.pluginid,
            MetricLastSeen.metric == rule.metric,
            MetricLastSeen.last_received_at.is_not(None),
        )
        .group_by(MetricLastSeen.agentid)
        .all()
    )

    result = []
    for agentid, last_received_at in rows:
        # Alarm.metrics_id must reference a persisted row; every metric has at
        # least one stored value (the first poll is never discarded).
        #
        # Resolve the newest row through idx_metrics_agent_plugin_metric_ts
        # (agentid, pluginid, metric, timestamp) with a backward index scan and
        # ORDER BY timestamp DESC LIMIT 1 - not with max(id). `id` is not part
        # of that index, so max(id) degrades into a full backward walk over the
        # whole 21-day history (24k+ rows) with a per-row heap fetch. That query
        # ran once per (rule x agent) ~240 times per 30 s while holding
        # DB_WRITE_LOCK and saturated pymon-db.
        metric_id = (
            session.query(Metrics.id)
            .filter(
                Metrics.agentid == agentid,
                Metrics.pluginid == rule.pluginid,
                Metrics.metric == rule.metric,
            )
            .order_by(Metrics.timestamp.desc())
            .limit(1)
            .scalar()
        )
        result.append(
            {
                "agentid": agentid,
                "last_received_at": last_received_at,
                "metric_id": metric_id,
            }
        )
    return result


def _collect_no_data_candidates(session, checked_at: datetime) -> list[dict]:
    """Read-only pass: find stale (rule, agent) pairs and their latest row.

    Only touches the metrics / _metric_last_seen tables, so callers can run it
    outside DB_WRITE_LOCK without serializing the ingest write path.
    """
    candidates: list[dict] = []

    for rule in load_rules():
        if not rule.enabled or rule.condition != "no_data" or rule.scope != "single":
            continue
        if not rule.pluginid or rule.pluginid == "*":
            logger.warning(
                "rule '%s': no-data not supported for wildcard plugin selector", rule.id
            )
            continue

        for latest_metric in _latest_metrics_for_rule(session, rule):
            agentid = latest_metric["agentid"]
            if not _rule_applies_to_agent(rule, agentid):
                continue
            received_at = latest_metric["last_received_at"]
            if received_at is None:
                continue
            if received_at.tzinfo is None:
                received_at = received_at.replace(tzinfo=UTC)
            metric_id = latest_metric["metric_id"]
            if metric_id is None:
                continue

            try:
                threshold_seconds = _resolve_threshold(rule.threshold, agentid)
            except (TypeError, ValueError):
                logger.warning("rule '%s' has an invalid no-data threshold", rule.id)
                continue
            if threshold_seconds <= 0:
                logger.warning(
                    "rule '%s' has a non-positive no-data threshold", rule.id
                )
                continue

            elapsed_seconds = max(0.0, (checked_at - received_at).total_seconds())
            candidates.append(
                {
                    "rule": rule,
                    "agentid": agentid,
                    "metric_id": metric_id,
                    "elapsed_seconds": elapsed_seconds,
                    "stale": elapsed_seconds >= threshold_seconds,
                }
            )

    return candidates


def _apply_no_data_candidates(
    session,
    candidates: list[dict],
    actions: list[PostCommitAction],
) -> None:
    """Write pass: raise or auto-close alarms for the collected candidates."""
    for candidate in candidates:
        rule = candidate["rule"]
        agentid = candidate["agentid"]
        if candidate["stale"]:
            # No-data alarms stay single-open even if fire=multi is selected.
            if not has_open_alarm(session, agentid, rule):
                _maybe_create_alarm(
                    session,
                    agentid,
                    rule,
                    rule.metric,
                    candidate["elapsed_seconds"],
                    candidate["metric_id"],
                    actions,
                )
        elif rule.auto_close:
            _ack_open_alarms(session, agentid, rule, rule.metric)


def evaluate_no_data_rules(
    session,
    now: datetime | None = None,
) -> list[PostCommitAction]:
    """Evaluate enabled no-data rules and return post-commit actions."""
    checked_at = now or datetime.now(UTC)
    actions: list[PostCommitAction] = []
    candidates = _collect_no_data_candidates(session, checked_at)
    _apply_no_data_candidates(session, candidates, actions)
    return actions


def check_no_data_once() -> None:
    """Run one no-data pass, committing alarms before external actions."""
    session = SessionLocal()
    actions: list[PostCommitAction] = []
    try:
        # The read-only scan over metrics/_metric_last_seen runs *without*
        # DB_WRITE_LOCK: only the alarm writes and the commit are serialized
        # with the ingest write path, so a slow lookup cannot stall ingestion.
        candidates = _collect_no_data_candidates(session, datetime.now(UTC))
        with DB_WRITE_LOCK:
            _apply_no_data_candidates(session, candidates, actions)
            session.commit()
    except Exception:
        with DB_WRITE_LOCK:
            session.rollback()
        logger.error("No-data rule evaluation failed", exc_info=True)
        return
    finally:
        session.close()

    for action in actions:
        try:
            action()
        except Exception:
            logger.error("No-data post-commit action failed", exc_info=True)


def _collect_stale_alarm_candidates(session, checked_at: datetime) -> list[dict]:
    """Read-only pass: open alarms of opted-in rules whose metric went silent.

    Only rules that explicitly set ``auto_close`` *and* a positive
    ``auto_close_stale_seconds`` are considered — a metric stopping is normal
    for sparse plugins (``cert_valid`` daily, ``github`` every 15 min, cron
    ``:exitcode`` between runs) and must not close alarms on its own.

    no-data rules are excluded on purpose: for them a missing sample *is* the
    alarm, so closing on staleness would immediately undo the alarm it just
    raised.
    """
    opted_in: dict[str, tuple[Rule, float]] = {}
    for rule in load_rules():
        if not rule.enabled or not rule.auto_close:
            continue
        if rule.condition == "no_data":
            continue
        seconds = rule.auto_close_stale_seconds
        if not seconds or seconds <= 0:
            continue
        opted_in[rule.id] = (rule, float(seconds))
    if not opted_in:
        return []

    candidates: list[dict] = []
    open_alarms = (
        session.query(Alarm).filter(Alarm.acknowledged == False).all()  # noqa: E712
    )
    for alarm in open_alarms:
        entry = opted_in.get(alarm.rule_id)
        if entry is None:
            continue
        rule, threshold_seconds = entry
        last_seen = (
            session.query(MetricLastSeen.last_received_at)
            .filter(
                MetricLastSeen.agentid == alarm.agentid,
                MetricLastSeen.pluginid == alarm.pluginid,
                MetricLastSeen.metric == alarm.metric,
            )
            .scalar()
        )
        if last_seen is None:
            # Never tracked (legacy row): leave it alone rather than guess.
            continue
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=UTC)
        elapsed_seconds = max(0.0, (checked_at - last_seen).total_seconds())
        if elapsed_seconds >= threshold_seconds:
            candidates.append(
                {
                    "rule": rule,
                    "agentid": alarm.agentid,
                    "pluginid": alarm.pluginid,
                    "metric": alarm.metric,
                    "elapsed_seconds": elapsed_seconds,
                }
            )
    return candidates


def _apply_stale_alarm_candidates(session, candidates: list[dict]) -> None:
    """Write pass: close the open alarms whose metric stopped being reported."""
    for candidate in candidates:
        logger.info(
            "auto-closing stale alarm: agent=%s plugin=%s metric=%s (missing %.0fs)",
            candidate["agentid"],
            candidate["pluginid"],
            candidate["metric"],
            candidate["elapsed_seconds"],
        )
        _ack_open_alarms(
            session,
            candidate["agentid"],
            candidate["rule"],
            candidate["metric"],
            candidate["pluginid"],
        )


def check_stale_alarms_once() -> None:
    """Run one stale-autoclose pass for opted-in rules."""
    session = SessionLocal()
    try:
        # The scan over alarms/_metric_last_seen stays outside DB_WRITE_LOCK;
        # only the ack writes and the commit are serialized with the ingest.
        candidates = _collect_stale_alarm_candidates(session, datetime.now(UTC))
        if not candidates:
            return
        with DB_WRITE_LOCK:
            _apply_stale_alarm_candidates(session, candidates)
            session.commit()
    except Exception:
        with DB_WRITE_LOCK:
            session.rollback()
        logger.error("Stale alarm auto-close evaluation failed", exc_info=True)
    finally:
        session.close()


def _monitor_loop() -> None:
    while True:
        try:
            check_no_data_once()
        except Exception:
            logger.error("No-data monitor iteration failed", exc_info=True)
        try:
            check_stale_alarms_once()
        except Exception:
            logger.error("Stale alarm monitor iteration failed", exc_info=True)
        threading.Event().wait(CHECK_INTERVAL_SECONDS)


def start_no_data_monitor() -> threading.Thread:
    """Start the daemon monitor thread used by the standalone server."""
    thread = threading.Thread(
        target=_monitor_loop,
        name="pymon-no-data-monitor",
        daemon=True,
    )
    thread.start()
    return thread
