import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import Callable, Literal

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from audit import record_audit
from db_models import Alarm, Metrics
from functions import get_value_from_row
from notifications import notify_targets
from cache import timed_cache
from executors import run_executors
from config import CONF_DIR
from snooze import is_snoozed

logger = logging.getLogger(__name__)

PostCommitAction = Callable[[], list[dict[str, str]]]

Condition = Literal["gt", "lt", "ge", "le", "eq", "ne", "between", "outside", "no_data"]
Scope = Literal["single", "moving_avg", "count_ratio", "change"]
FireMode = Literal["single", "multi", "replace"]
AgentsMode = Literal["exclude", "include"]


@dataclass
class Rule:
    id: str
    title: str
    enabled: bool
    description: str
    pluginid: str
    metric: str
    condition: Condition
    threshold: float | str   # float or "$VARNAME" reference
    scope: Scope
    window_size: int | None = None
    min_violations: int | None = None
    severity: str = "warning"
    notifications: list[str] | None = None
    fire: FireMode = "single"
    executors: list[str] | None = None
    agents: list[str] | None = None
    agents_mode: AgentsMode = "exclude"
    auto_close: bool = False
    threshold_min: float | str | None = None
    threshold_max: float | str | None = None
    # Optional guard for auto_close on metrics that simply stop being emitted
    # when their subject disappears (a container removed after a CI run, a
    # deleted swarm service). While a metric keeps arriving, auto_close works;
    # once the entity is gone no sample arrives, evaluate_single_rule is never
    # called again and the open alarm would stick forever. Set this to the
    # number of seconds a metric may be missing before the monitor closes the
    # rule's open alarms with ack_method=auto_close. None = disabled, so only
    # rules that opt in are affected.
    auto_close_stale_seconds: float | None = None


def _safe_float(val) -> float | str:
    """Return val as float, or as-is if it's a variable reference ($VARNAME)."""
    if isinstance(val, str) and val.startswith("$"):
        return val  # preserve variable reference
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0


def _safe_range_threshold(val) -> float | str | None:
    if val is None or val == "":
        return None
    return _safe_float(val)


def _safe_optional_seconds(val) -> float | None:
    """Return a positive number of seconds, or None to disable the feature.

    Used for optional auto-close guards that must stay inert (None) unless a
    positive value is configured explicitly, so existing rules keep their
    behaviour unchanged.
    """
    if val is None or val == "":
        return None
    try:
        seconds = float(val)
    except (ValueError, TypeError):
        return None
    return seconds if seconds > 0 else None


@timed_cache(ttl_seconds=5)
def load_rules(path: str = "") -> list[Rule]:
    fpath = path or os.path.join(CONF_DIR, "rules.json")
    if not os.path.exists(fpath):
        return []
    with open(fpath, encoding="utf-8") as f:
        raw = json.load(f)
    rules: list[Rule] = []
    for rule_id, r in raw.items():
        rules.append(
            Rule(
                id=rule_id,
                title=r.get("title", ""),
                enabled=r.get("enabled", True),
                description=r.get("description", ""),
                pluginid=r.get("pluginid", ""),
                metric=r.get("metric", ""),
                condition=r.get("condition", "gt"),
                threshold=_safe_float(r.get("threshold", 0)),
                scope=r.get("scope", "single"),
                window_size=r.get("window_size"),
                min_violations=r.get("min_violations"),
                severity=r.get("severity", "warning"),
                notifications=r.get("notifications", []),
                fire=r.get("fire", "single"),
                executors=r.get("executors", []),
                agents=r.get("agents", []),
                agents_mode=r.get("agents_mode", "exclude"),
                auto_close=r.get("auto_close", False),
                threshold_min=_safe_range_threshold(r.get("threshold_min")),
                threshold_max=_safe_range_threshold(r.get("threshold_max")),
                auto_close_stale_seconds=_safe_optional_seconds(
                    r.get("auto_close_stale_seconds")
                ),
            )
        )
    return rules


def compare(
    value: float,
    condition: Condition,
    threshold: float,
    threshold_max: float | None = None,
) -> bool:
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            logger.warning("compare: cannot convert string '%s' to float, skipping", value)
            return False
    if condition == "gt":
        return value > threshold
    if condition == "ge":
        return value >= threshold
    if condition == "lt":
        return value < threshold
    if condition == "le":
        return value <= threshold
    if condition == "eq":
        return value == threshold
    if condition == "ne":
        return value != threshold
    if condition == "between":
        return threshold_max is not None and threshold <= value <= threshold_max
    if condition == "outside":
        return threshold_max is not None and (value < threshold or value > threshold_max)
    logger.error("compare: unknown condition '%s' in rule evaluation", condition)
    return False


def compare_rule_value(value: float, rule: Rule, agentid: str) -> bool:
    """Compare a value using a single threshold or an inclusive range."""
    if rule.condition in ("between", "outside"):
        if rule.threshold_min is None or rule.threshold_max is None:
            logger.warning("rule '%s' has incomplete range thresholds", rule.id)
            return False
        threshold_min = _resolve_threshold(rule.threshold_min, agentid)
        threshold_max = _resolve_threshold(rule.threshold_max, agentid)
        if threshold_min > threshold_max:
            logger.warning("rule '%s' has threshold_min greater than threshold_max", rule.id)
            return False
        return compare(value, rule.condition, threshold_min, threshold_max)

    threshold = _resolve_threshold(rule.threshold, agentid)
    return compare(value, rule.condition, threshold)


@lru_cache(maxsize=256)
def _compile_metric_pattern(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error as e:
        logger.warning("invalid metric regex '%s': %s", pattern, e)
        return None


def metric_matches(pattern: str, metric: str) -> bool:
    """Match an exact metric name, wildcard, or full-name regex pattern."""
    if pattern == "*" or pattern == metric:
        return True
    if not isinstance(pattern, str) or not pattern:
        return False
    compiled = _compile_metric_pattern(pattern)
    return compiled is not None and compiled.fullmatch(metric) is not None


def _rule_applies_to_plugin(rule: Rule, pluginid: str) -> bool:
    """True if the rule's plugin selector matches this plugin ('*' or empty = all plugins)."""
    pattern = rule.pluginid
    if not pattern or pattern == "*":
        return True
    return metric_matches(pattern, pluginid)


def has_open_alarm(
    session: Session,
    agentid: str,
    rule: Rule,
    pluginid: str | None = None,
    metric: str | None = None,
) -> bool:
    """True if an open alarm already exists for this agent+rule and, when
    given, also pinned to the exact pluginid/metric. fire=single must treat
    (agentid, pluginid, metric) as the composite key so wildcard plugin
    rules can hold one open alarm per plugin/metric instead of one per
    agent+rule."""
    effective_pluginid = pluginid if pluginid is not None else rule.pluginid
    effective_metric = metric if metric is not None else rule.metric
    q = (
        select(Alarm)
        .where(
            Alarm.agentid == agentid,
            Alarm.rule_id == rule.id,
            Alarm.pluginid == effective_pluginid,
            Alarm.metric == effective_metric,
            Alarm.acknowledged == False,  # noqa: E712
        )
        .limit(1)
    )
    return session.execute(q).scalars().first() is not None


BLACKOUTS_FILE = os.path.join(CONF_DIR, "blackouts.json")
VARIABLES_FILE = os.path.join(CONF_DIR, "variables.json")


def _load_variables_fresh() -> dict:
    try:
        with open(VARIABLES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _resolve_threshold(threshold: float | str, agentid: str) -> float:
    """Resolve a threshold value: return float directly, or resolve $VARNAME.

    Priority for variable exceptions:
      1. Explicit agent exception
      2. Group exception (first matching group)
      3. Default variable value
    """
    if not isinstance(threshold, str) or not threshold.startswith("$"):
        return float(threshold)

    variables = _load_variables_fresh()
    var = next((v for v in variables.values() if v.get("name") == threshold), None)
    if var is None:
        logger.error("Variable '%s' not found — using 0 as threshold", threshold)
        return 0.0

    exceptions = var.get("exceptions", [])

    # 1. Agent-level exception (highest priority)
    for exc in exceptions:
        if exc.get("type") == "agent" and exc.get("id") == agentid:
            return float(exc["value"])

    # 2. Group-level exception
    agent_groups = _get_agent_groups(agentid)
    for exc in exceptions:
        if exc.get("type") == "group" and exc.get("id") in agent_groups:
            return float(exc["value"])

    # 3. Default value
    return float(var.get("value", 0))


def _is_snoozed(rule_id: str, agentid: str, pluginid: str, metric: str) -> bool:
    return is_snoozed(rule_id, agentid, pluginid, metric)



def _get_agent_groups(agentid: str) -> list[str]:
    """Get the groups an agent belongs to from agents.json."""
    try:
        agents_file = os.path.join(CONF_DIR, "agents.json")
        with open(agents_file, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg.get("agents", {}).get(agentid, {}).get("groups", [])
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _get_plugin_sleep(agentid: str, pluginid: str) -> float:
    """Return the plugin's configured poll interval (sleep seconds). 0 if unknown."""
    try:
        agents_file = os.path.join(CONF_DIR, "agents.json")
        with open(agents_file, encoding="utf-8") as f:
            cfg = json.load(f)
        sleep = (
            cfg.get("agents", {})
            .get(agentid, {})
            .get("plugins", {})
            .get(pluginid, {})
            .get("sleep")
        )
        return float(sleep or 0.0)
    except Exception as e:
        logger.warning("cannot resolve poll interval for agent '%s' plugin '%s': %s", agentid, pluginid, e)
        return 0.0


def _get_plugin_heartbeat(agentid: str, pluginid: str) -> float:
    """Return the plugin's discard heartbeat interval in minutes. 0 if unset.

    With ``discard_with_heartbeat`` an unchanged value is still stored once per
    heartbeat interval. A gap longer than that therefore proves the metric was
    not being emitted at all (a plugin that only emits on change, or an
    outage) - the older value must not be stretched across it.
    """
    try:
        agents_file = os.path.join(CONF_DIR, "agents.json")
        with open(agents_file, encoding="utf-8") as f:
            cfg = json.load(f)
        plugin = (
            cfg.get("agents", {})
            .get(agentid, {})
            .get("plugins", {})
            .get(pluginid, {})
        )
        if not plugin.get("discard_with_heartbeat"):
            return 0.0
        return float(plugin.get("heartbeat") or 0.0)
    except Exception as e:
        logger.warning("cannot resolve heartbeat for agent '%s' plugin '%s': %s", agentid, pluginid, e)
        return 0.0


def _plugin_emitted_in_gap(
    session: Session,
    agentid: str,
    pluginid: str | None,
    metric: str | None,
    older_ts: datetime,
    newer_ts: datetime,
) -> bool:
    """True if the plugin stored any *other* metric inside the gap.

    Values that do not change are discarded (``discard_with_heartbeat``), so
    the rows of a single metric are sparse while the plugin runs fine. A gap in
    the rows of the evaluated metric therefore means one of two things:

    * the plugin kept polling and the value stayed the same (the older value
      persisted across the gap) - it may cover the window, or
    * the plugin stopped emitting (outage, DSL retrain) - the stale value must
      not be smeared over the window; that fabricated an alarm on 2026-10-04.

    Any row of another metric of the same plugin proves the plugin was running
    inside the gap.
    """
    if not pluginid or not metric:
        return False
    row = (
        session.query(Metrics.id)
        .filter(
            Metrics.agentid == agentid,
            Metrics.pluginid == pluginid,
            Metrics.metric != metric,
            Metrics.timestamp > older_ts,
            Metrics.timestamp < newer_ts,
        )
        .limit(1)
        .first()
    )
    return row is not None


def _count_ratio_violations(
    session: Session,
    base_filter,
    rule: Rule,
    agentid: str,
    window: int,
    sleep_seconds: float,
    now: datetime,
    pluginid: str | None = None,
    metric: str | None = None,
    max_gap_seconds: float | None = None,
) -> tuple[int, float | None]:
    """Count violations across the last ``window`` polls.

    Returns ``(violations, violating_value)`` where ``violating_value`` is the
    value of the most recent violating row, so the alarm reports what actually
    tripped instead of the newest (possibly healthy) value.

    Stored rows are sparse when unchanged values are discarded. A discarded
    value always equals the last stored value, so each stored row represents
    the polls back to the previous stored row. Walk the newest rows and
    attribute the virtual polls to the row's value.
    """
    rows = (
        session.query(Metrics)
        .where(*base_filter)
        .order_by(Metrics.timestamp.desc(), Metrics.id.desc())
        .limit(window)
        .all()
    )
    if not rows:
        return 0, None

    def _utc(dt):
        if dt is None:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    # The window covers ``window`` polls, i.e. roughly window * sleep seconds.
    # A row older than that lies outside the window: stretching it over the
    # recent polls is what fabricated violations. During a long outage the
    # plugin stops emitting the metric entirely, the dedup leaves a single old
    # row, and the old value used to be smeared across the whole window.
    window_span = max(0.0, (window - 1) * sleep_seconds)

    total_polls = 0
    violations = 0
    violating_value: float | None = None
    prev_ts = _utc(now)
    for index, row in enumerate(rows):
        ts = _utc(row.timestamp)
        if ts is None:
            continue
        delta = max(0, (prev_ts - ts).total_seconds())
        if index > 0 and delta > window_span:
            # A gap wider than the window only carries the older value when the
            # plugin kept emitting during it (unchanged values are discarded, so
            # the value persisted). Two proofs are needed:
            #   * the gap does not exceed the discard heartbeat - longer than
            #     that the value would have been stored, so the metric itself
            #     was absent (emit-on-change plugins like vigor rate_perhour);
            #   * the plugin wrote other metrics inside the gap, so it was not
            #     silent (outage, DSL retrain - the 2026-10-04 incident).
            if max_gap_seconds is not None and delta > max_gap_seconds:
                break
            if not _plugin_emitted_in_gap(
                session, agentid, pluginid, metric, ts, prev_ts
            ):
                break
        if index == 0:
            covered = 1 + int(delta / sleep_seconds)
        else:
            covered = max(1, int(delta / sleep_seconds))
        prev_ts = ts
        if covered <= 0:
            continue
        remaining = window - total_polls
        if covered > remaining:
            covered = remaining
        total_polls += covered
        try:
            v = float(get_value_from_row(row))
        except (TypeError, ValueError):
            continue
        if compare_rule_value(v, rule, agentid):
            violations += covered
            if violating_value is None:
                violating_value = v
        if total_polls >= window:
            break
    return violations, violating_value


def _load_blackouts() -> list[dict]:
    try:
        with open(BLACKOUTS_FILE, encoding="utf-8") as f:
            return list(json.load(f).values())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _check_blackout(agentid: str, rule_id: str) -> tuple[bool, str | None]:
    """Check if a blackout is active for this agent+rule.
    Returns (should_block, mode) where mode is 'no_alarms' or 'no_notifications'.
    """
    blackouts = _load_blackouts()
    if not blackouts:
        return False, None

    now = datetime.now(timezone.utc)
    weekday = now.weekday()  # 0=Mon, 6=Sun
    time_str = now.strftime("%H:%M")

    for b in blackouts:
        if not b.get("enabled", True):
            continue

        weekdays = b.get("weekdays", [])
        if weekdays and weekday not in weekdays:
            continue

        start = b.get("start_time", "")
        end = b.get("end_time", "")
        if start and end:
            if end >= start:
                # Same-day window (e.g. 08:00–22:00)
                if not (start <= time_str <= end):
                    continue
            else:
                # Overnight window (e.g. 22:00–06:00): active if time >= start OR time <= end
                if not (time_str >= start or time_str <= end):
                    continue

        target_rules = b.get("target_rules", [])
        target_agents = b.get("target_agents", [])
        target_groups = b.get("target_groups", [])

        if rule_id in target_rules or agentid in target_agents:
            return True, b.get("mode", "no_alarms")

        if target_groups:
            agent_groups = _get_agent_groups(agentid)
            if any(g in target_groups for g in agent_groups):
                return True, b.get("mode", "no_alarms")

        if not target_rules and not target_agents and not target_groups:
            continue

    return False, None


def _maybe_create_alarm(
    session: Session,
    agentid: str,
    rule: Rule,
    metric: str,
    value: float,
    metric_id: int,
    post_commit_actions: list[PostCommitAction] | None = None,
    pluginid: str | None = None,
) -> None:
    blocked, mode = _check_blackout(agentid, rule.id)
    if blocked:
        if mode == "no_notifications":
            create_alarm(
                session,
                agentid,
                rule,
                metric,
                value,
                metric_id,
                suppress_notifications=True,
                post_commit_actions=post_commit_actions,
                pluginid=pluginid,
            )
        return
    create_alarm(
        session,
        agentid,
        rule,
        metric,
        value,
        metric_id,
        post_commit_actions=post_commit_actions,
        pluginid=pluginid,
    )


def _ack_open_alarms(session: Session, agentid: str, rule: Rule, metric: str, pluginid: str | None = None) -> None:
    effective_pluginid = pluginid or rule.pluginid
    now = datetime.now(timezone.utc)
    q = (
        select(Alarm)
        .where(
            Alarm.agentid == agentid,
            Alarm.rule_id == rule.id,
            Alarm.pluginid == effective_pluginid,
            Alarm.metric == metric,
            Alarm.acknowledged == False,  # noqa: E712
        )
    )
    for alarm in session.execute(q).scalars().all():
        alarm.acknowledged = True
        alarm.acknowledged_at = now
        alarm.ack_method = "auto_close"
        alarm.acknowledged_by = "system:auto_close"
        alarm.acknowledged_source = "system"
        record_audit(
            "alarm.ack",
            "alarm",
            alarm.id,
            summary=f"auto-closed alarm #{alarm.id} ({rule.id} / {agentid})",
            details={
                "rule_id": rule.id,
                "agentid": agentid,
                "pluginid": effective_pluginid,
                "metric": metric,
                "ack_method": "auto_close",
            },
            session=session,
            actor=("system", "auto_close"),
        )


def create_alarm(
    session: Session,
    agentid: str,
    rule: Rule,
    metric: str,
    value: float,
    metric_id: int,
    suppress_notifications: bool = False,
    post_commit_actions: list[PostCommitAction] | None = None,
    pluginid: str | None = None,
) -> None:
    effective_pluginid = pluginid or rule.pluginid

    # fire=single: nur ein offener Alarm pro (agentid, pluginid, metric).
    # Bei pluginid="*"-Regeln kann jeder Plugin/Metrik-Kombination ihr
    # eigener offener Alarm existieren, ohne den der anderen zu blockieren.
    if rule.fire == "single" and has_open_alarm(session, agentid, rule, effective_pluginid, metric):
        return

    # fire=replace: bestehende offene Alarme acknoledgen, dann neuen auslösen
    if rule.fire == "replace":
        _ack_open_alarms(session, agentid, rule, metric, effective_pluginid)

    # snoozed: skip alarm creation for this combo
    if _is_snoozed(rule.id, agentid, effective_pluginid, metric):
        return

    message = f"Rule '{rule.id}' triggered for agent '{agentid}', plugin '{effective_pluginid}', metric '{metric}': value={value}"
    logger.info("%s", message)
    alarm = Alarm(
        agentid=agentid,
        rule_id=rule.id,
        pluginid=effective_pluginid,
        metric=metric,
        severity=rule.severity,
        value=value,
        message=message,
        metrics_id=metric_id,
    )
    session.add(alarm)
    session.flush()  # ensure alarm.id is available before commit
    alarm_id = alarm.id

    def run_post_commit_actions() -> list[dict[str, str]]:
        # Do not hold the SQLite write transaction during network or shell I/O.
        if not suppress_notifications:
            try:
                notify_targets(rule, agentid, metric, value, message, alarm_id, effective_pluginid)
            except Exception as e:
                logger.error("Notification failed for rule '%s', agent '%s': %s", rule.id, agentid, e)

        try:
            return run_executors(rule, agentid, metric, value, message, effective_pluginid)
        except Exception as e:
            logger.error("Executor failed for rule '%s', agent '%s': %s", rule.id, agentid, e)
            return []

    if post_commit_actions is None:
        run_post_commit_actions()
    else:
        post_commit_actions.append(run_post_commit_actions)


def _rule_applies_to_agent(rule: Rule, agentid: str) -> bool:
    agents = rule.agents or []
    if not agents:
        return True
    if rule.agents_mode == "include":
        return agentid in agents
    return agentid not in agents


def evaluate_single_rule(
    session: Session,
    agentid: str,
    pluginid: str,
    metric: str,
    rule: Rule,
    trigger_metric: Metrics,
    post_commit_actions: list[PostCommitAction] | None = None,
) -> None:
    if not _rule_applies_to_agent(rule, agentid):
        return
    base_filter = (
        (Metrics.agentid == agentid),
        (Metrics.pluginid == pluginid),
        (Metrics.metric == metric),
    )

    value = get_value_from_row(trigger_metric)
    if value is None:
        return
    # String metrics (e.g. service status "running"/"stopped") cannot be evaluated
    # with numeric conditions like "gt", "lt" — skip silently
    if isinstance(value, str):
        return

    if rule.scope == "single":
        try:
            v = float(value)
            if compare_rule_value(v, rule, agentid):
                _maybe_create_alarm(
                    session,
                    agentid,
                    rule,
                    metric,
                    v,
                    trigger_metric.id,
                    post_commit_actions,
                    pluginid,
                )
            elif rule.auto_close:
                _ack_open_alarms(session, agentid, rule, metric, pluginid)
        except (ValueError, TypeError) as e:
            logger.warning("rule '%s' skipped: cannot convert metric='%s' value=%r to float: %s", rule.id, metric, value, e)

    elif rule.scope == "moving_avg":
        window = rule.window_size or 10
        # PostgreSQL rejects ORDER BY on a non-grouped aggregate. Select the
        # newest window in a subquery, then average that window in the outer
        # query; this is valid on both PostgreSQL and SQLite.
        window_rows = (
            select(func.coalesce(Metrics.value_float, Metrics.value_int).label("v"))
            .where(*base_filter)
            .order_by(desc(Metrics.timestamp))
            .limit(window)
            .subquery()
        )
        avg_value = session.execute(select(func.avg(window_rows.c.v))).scalar()
        if avg_value is None:
            return
        try:
            v = float(avg_value)
            if compare_rule_value(v, rule, agentid):
                _maybe_create_alarm(
                    session,
                    agentid,
                    rule,
                    metric,
                    v,
                    trigger_metric.id,
                    post_commit_actions,
                    pluginid,
                )
            elif rule.auto_close:
                _ack_open_alarms(session, agentid, rule, metric, pluginid)
        except (ValueError, TypeError) as e:
            logger.warning("rule '%s' moving_avg: cannot convert avg=%r to float: %s", rule.id, avg_value, e)

    elif rule.scope == "count_ratio":
        window = rule.window_size or 10
        min_violations = rule.min_violations or 1
        sleep_seconds = _get_plugin_sleep(agentid, pluginid)
        if sleep_seconds > 0:
            # Reconstruct the polls represented by the sparse stored rows so the
            # window reflects the real poll cadence even when unchanged values
            # are discarded. A gap longer than the discard heartbeat plus slack
            # proves the metric was not emitted, so it may not cover the window.
            heartbeat_minutes = _get_plugin_heartbeat(agentid, pluginid)
            max_gap_seconds = (
                heartbeat_minutes * 60 + max(2 * sleep_seconds, 60.0)
                if heartbeat_minutes > 0
                else None
            )
            try:
                violations, violating_value = _count_ratio_violations(
                    session,
                    base_filter,
                    rule,
                    agentid,
                    window,
                    sleep_seconds,
                    datetime.now(timezone.utc),
                    pluginid=pluginid,
                    metric=metric,
                    max_gap_seconds=max_gap_seconds,
                )
            except (ValueError, TypeError) as e:
                logger.warning("rule '%s' count_ratio: cannot evaluate value: %s", rule.id, e)
                return
        else:
            q = select(func.coalesce(Metrics.value_float, Metrics.value_int).label("v")).where(*base_filter).order_by(desc(Metrics.timestamp)).limit(window)
            values = [row.v for row in session.execute(q) if row.v is not None]
            if not values:
                return
            try:
                violations = sum(1 for v in values if compare_rule_value(float(v), rule, agentid))
            except (ValueError, TypeError) as e:
                logger.warning("rule '%s' count_ratio: cannot convert value to float: %s", rule.id, e)
                return
        if violations >= min_violations:
                # Report the value that actually violated the condition rather
                # than the newest stored value, which may well be healthy.
                _maybe_create_alarm(
                    session,
                    agentid,
                    rule,
                    metric,
                    float(violating_value if violating_value is not None else value),
                    trigger_metric.id,
                    post_commit_actions,
                    pluginid,
                )
        elif rule.auto_close:
            _ack_open_alarms(session, agentid, rule, metric, pluginid)

    elif rule.scope == "change":
        previous = session.query(
            func.coalesce(Metrics.value_float, Metrics.value_int)
        ).where(
            *base_filter,
            Metrics.id < trigger_metric.id,
        ).order_by(desc(Metrics.timestamp)).limit(1).scalar()

        if previous is None:
            return
        try:
            v = float(value)
            prev = float(previous)
            delta = v - prev
            if compare_rule_value(delta, rule, agentid):
                _maybe_create_alarm(
                    session,
                    agentid,
                    rule,
                    metric,
                    delta,
                    trigger_metric.id,
                    post_commit_actions,
                    pluginid,
                )
            elif rule.auto_close:
                _ack_open_alarms(session, agentid, rule, metric, pluginid)
        except (ValueError, TypeError) as e:
            logger.warning("rule '%s' change: cannot compute delta: %s", rule.id, e)


def evaluate_rules_for_payload(
    session: Session,
    agentid: str,
    pluginid: str,
    saved_metrics: list[Metrics],
    only_scopes: tuple[str, ...] | None = None,
) -> list[PostCommitAction]:
    post_commit_actions: list[PostCommitAction] = []
    relevant_rules = [
        r for r in load_rules()
        if r.enabled
        and (only_scopes is None or r.scope in only_scopes)
        and _rule_applies_to_plugin(r, pluginid)
        and r.condition != "no_data"
    ]
    if not relevant_rules:
        return post_commit_actions

    for metric_obj in saved_metrics:
        for rule in relevant_rules:
            if not metric_matches(rule.metric, metric_obj.metric):
                continue
            evaluate_single_rule(
                session,
                agentid,
                pluginid,
                metric_obj.metric,
                rule,
                metric_obj,
                post_commit_actions,
            )

    return post_commit_actions
