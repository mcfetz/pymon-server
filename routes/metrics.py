import re
from datetime import UTC, datetime

from flask import jsonify, request
from sqlalchemy import and_

from config import IS_POSTGRES, MAX_METRIC_ROWS
from db_models import Alarm, MetricNote, Metrics
from functions import (
    _parse_time_param,
    dict_value_to_metric,
    get_value_from_row,
    list_metric_names as metric_names_for_scope,
    touch_metric_last_seen,
)
from rules import evaluate_rules_for_payload
from core import DB_WRITE_LOCK, SessionLocal, app, logger
from auth import require_agent_apikey, require_frontend_user
from audit import record_audit
from routes.admin import _load_json_config
from topology import store_topology


# Keys that configure server-side post-processing and must never reach the agent.
POST_PROCESS_CONFIG_KEYS = ("discard_with_heartbeat", "heartbeat")
MAX_METRIC_NOTE_LENGTH = 4000


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


def _as_utc(dt) -> datetime:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _load_plugin_post_config(agentid: str, pluginid: str) -> dict:
    """Return the server-side post-processing config for an agent's plugin."""
    try:
        cfg = _load_json_config()
        agent = cfg.get("agents", {}).get(agentid)
        if agent is None:
            return {}
        plugin_config = agent.get("plugins", {}) or {}
        entry = plugin_config.get(pluginid, {})
        return entry if isinstance(entry, dict) else {}
    except Exception as e:
        logger.error("Error loading post-processing config for agent '%s' plugin '%s': %s", agentid, pluginid, e)
        return {}


def _values_equal(a, b) -> bool:
    """Compare two metric values for discard purposes (float-tolerant)."""
    if a is None or b is None:
        return a is b
    if isinstance(a, float) or isinstance(b, float):
        try:
            af, bf = float(a), float(b)
            return abs(af - bf) <= 1e-9 * max(1.0, abs(af), abs(bf))
        except (ValueError, TypeError):
            return a == b
    return a == b


def _should_discard(
    session,
    agentid: str,
    pluginid: str,
    metric_name: str,
    value,
    timestamp: datetime,
    heartbeat_minutes: float,
) -> tuple[bool, Metrics | None]:
    """Return (discard, last_stored_row) for an incoming metric value.

    discard is True when the incoming value should not be stored.
    heartbeat <= 0: discard when the value equals the last stored value.
    heartbeat > 0: discard when equal AND the time since the last stored value
    is less than the heartbeat. Otherwise store (keeps at most one value per
    heartbeat interval for unchanged values).

    The last stored row is returned so callers can reference it (its id) when
    building rule-evaluation records for discarded values.
    """
    last_row = (
        session.query(Metrics)
        .filter(
            Metrics.agentid == agentid,
            Metrics.pluginid == pluginid,
            Metrics.metric == metric_name,
        )
        .order_by(Metrics.timestamp.desc(), Metrics.id.desc())
        .first()
    )
    if last_row is None:
        return False, None

    if not _values_equal(get_value_from_row(last_row), value):
        return False, last_row

    if heartbeat_minutes <= 0:
        return True, last_row

    last_ts = _as_utc(last_row.timestamp)
    if last_ts is None:
        return False, last_row
    current_ts = _as_utc(timestamp)
    if current_ts is None:
        return False, last_row
    delta_seconds = (current_ts - last_ts).total_seconds()
    return delta_seconds < heartbeat_minutes * 60, last_row


def _in_memory_metric(
    last_row: Metrics,
    metric_name: str,
    value,
    timestamp: datetime,
    received_at,
) -> Metrics:
    """Build a non-persisted Metrics record for a discarded poll.

    A discarded value is identical to the last stored value, so the record can
    safely reuse the last stored row's id (alarm.metrics_id is NOT NULL and
    references a persisted row).
    """
    m = Metrics(
        id=last_row.id,
        agentid=last_row.agentid,
        pluginid=last_row.pluginid,
        timestamp=timestamp,
        received_at=received_at,
        metric=metric_name,
    )
    return dict_value_to_metric(value, m)


def _query_metrics(
    session,
    agentid: str | None = None,
    pluginid: str | None = None,
    time_from: datetime | None = None,
    time_to: datetime | None = None,
    search: str | None = None,
) -> tuple[list[dict], bool]:
    """Query stored metrics, capped at ``MAX_METRIC_ROWS`` rows.

    Returns ``(rows, truncated)``; ``truncated`` says whether the cap cut the
    result off. The rows are the *newest* ones, still returned in ascending
    timestamp order - a plain ascending LIMIT would answer with the oldest
    history of the table, which no client wants.

    Why the cap: these endpoints have no client-side limit and no default time
    window, so a single request used to materialise the complete stored history
    (25.9 million rows / several GB of Python objects on 2026-12-01) and drove
    the container into the OOM killer. Columns instead of ORM entities keep the
    peak flat as well.
    """
    q = session.query(
        Metrics.agentid,
        Metrics.pluginid,
        Metrics.metric,
        Metrics.timestamp,
        Metrics.value_float,
        Metrics.value_int,
        Metrics.value_str,
    )

    filters = []
    if agentid is not None:
        filters.append(Metrics.agentid == agentid)
    if pluginid is not None:
        filters.append(Metrics.pluginid == pluginid)
    if time_from is not None:
        filters.append(Metrics.timestamp >= time_from)
    if time_to is not None:
        filters.append(Metrics.timestamp <= time_to)
    if search is not None:
        # case-insensitive LIKE search on the metric column
        filters.append(Metrics.metric.ilike(f"%{search}%"))

    if filters:
        q = q.filter(and_(*filters))

    rows = (
        q.order_by(Metrics.timestamp.desc(), Metrics.id.desc())
        .limit(MAX_METRIC_ROWS + 1)
        .all()
    )
    truncated = len(rows) > MAX_METRIC_ROWS
    if truncated:
        rows = rows[:MAX_METRIC_ROWS]
    rows.reverse()

    result: list[dict] = []
    for row in rows:
        # Wert aus value_float / value_int / value_str bestimmen
        result.append(
            {
                "agentid": row.agentid,
                "pluginid": row.pluginid,
                "metric": row.metric,
                "timestamp": row.timestamp.isoformat(),
                "value": get_value_from_row(row),
            }
        )
    return result, truncated


def _capped_response(data: list[dict], truncated: bool):
    """JSON response for a capped metric list, flagged with X-Truncated."""
    resp = jsonify(data)
    if truncated:
        resp.headers["X-Truncated"] = "true"
    return resp, 200


@app.route("/metrics", methods=["GET"])
@require_agent_apikey
def get_metrics_all():
    """
    Query metrics for all agents and plugins.
    ---
    tags:
      - metrics
    parameters:
      - in: query
        name: time-from
        required: false
        schema:
          type: string
          format: date-time
        description: Start timestamp (ISO 8601)
      - in: query
        name: time-to
        required: false
        schema:
          type: string
          format: date-time
        description: End timestamp (ISO 8601)
      - in: query
        name: search
        required: false
        schema:
          type: string
        description: Case-insensitive substring filter on metric name
    responses:
      200:
        description: List of metrics, newest MAX_METRIC_ROWS rows
          (X-Truncated: true when the cap cut the result off)
        content:
          application/json:
            schema:
              type: array
              items:
                type: object
                properties:
                  agentid:
                    type: string
                  pluginid:
                    type: string
                  metric:
                    type: string
                  timestamp:
                    type: string
                    format: date-time
                  value:
                    type: number
      400:
        description: Invalid time-from or time-to format
    """
    # optionale Query-Parameter: time-from, time-to (ISO 8601)
    time_from_param = request.args.get("time-from")
    time_to_param = request.args.get("time-to")
    search = request.args.get("search")

    time_from = _parse_time_param(time_from_param)
    time_to = _parse_time_param(time_to_param)

    if (time_from_param and time_from is None) or (time_to_param and time_to is None):
        return jsonify({"error": "invalid time-from or time-to format, expected ISO 8601"}), 400

    session = SessionLocal()
    try:
        data, truncated = _query_metrics(
            session,
            agentid=None,
            pluginid=None,
            time_from=time_from,
            time_to=time_to,
            search=search,
        )
        return _capped_response(data, truncated)
    finally:
        session.close()


@app.route("/metrics/names/<pluginid>", methods=["GET"])
@require_agent_apikey
def list_metric_names(pluginid: str):
    """List distinct stored metric names for a plugin across all agents.

    Read from the ingest tracker instead of a DISTINCT over ``metrics``: the
    name list must not scan the metrics table (see
    functions.list_metric_names).
    """
    session = SessionLocal()
    try:
        names = metric_names_for_scope(session, pluginid=pluginid)
        return jsonify(names), 200
    except Exception as e:
        logger.error("Error listing metric names for plugin '%s': %s", pluginid, e)
        return jsonify({"error": "internal error"}), 500
    finally:
        session.close()


@app.route("/metrics/<agentid>", methods=["GET"])
@require_agent_apikey
def get_metrics_for_agent(agentid: str):
    """
    Query metrics for a specific agent.
    ---
    tags:
      - metrics
    parameters:
      - in: path
        name: agentid
        required: true
        schema:
          type: string
        description: Agent identifier
      - in: query
        name: time-from
        required: false
        schema:
          type: string
          format: date-time
        description: Start timestamp (ISO 8601)
      - in: query
        name: time-to
        required: false
        schema:
          type: string
          format: date-time
        description: End timestamp (ISO 8601)
      - in: query
        name: search
        required: false
        schema:
          type: string
        description: Case-insensitive substring filter on metric name
    responses:
      200:
        description: List of metrics for the agent, newest MAX_METRIC_ROWS rows
          (X-Truncated: true when the cap cut the result off)
        content:
          application/json:
            schema:
              type: array
              items:
                type: object
                properties:
                  agentid:
                    type: string
                  pluginid:
                    type: string
                  metric:
                    type: string
                  timestamp:
                    type: string
                    format: date-time
                  value:
                    type: number
      400:
        description: Invalid time-from or time-to format
    """
    time_from_param = request.args.get("time-from")
    time_to_param = request.args.get("time-to")
    search = request.args.get("search")

    time_from = _parse_time_param(time_from_param)
    time_to = _parse_time_param(time_to_param)

    if (time_from_param and time_from is None) or (time_to_param and time_to is None):
        return jsonify({"error": "invalid time-from or time-to format, expected ISO 8601"}), 400

    session = SessionLocal()
    try:
        data, truncated = _query_metrics(
            session,
            agentid=agentid,
            pluginid=None,
            time_from=time_from,
            time_to=time_to,
            search=search,
        )
        return _capped_response(data, truncated)
    finally:
        session.close()


@app.route("/metrics/<agentid>/<pluginid>", methods=["GET"])
@require_agent_apikey
def get_metrics_for_agent_plugin(agentid: str, pluginid: str):
    """
    Query metrics for a specific agent and plugin.
    ---
    tags:
      - metrics
    parameters:
      - in: path
        name: agentid
        required: true
        schema:
          type: string
        description: Agent identifier
      - in: path
        name: pluginid
        required: true
        schema:
          type: string
        description: Plugin identifier
      - in: query
        name: time-from
        required: false
        schema:
          type: string
          format: date-time
        description: Start timestamp (ISO 8601)
      - in: query
        name: time-to
        required: false
        schema:
          type: string
          format: date-time
        description: End timestamp (ISO 8601)
      - in: query
        name: search
        required: false
        schema:
          type: string
        description: Case-insensitive substring filter on metric name
    responses:
      200:
        description: List of metrics for the agent and plugin, newest
          MAX_METRIC_ROWS rows (X-Truncated: true when the cap cut the result off)
        content:
          application/json:
            schema:
              type: array
              items:
                type: object
                properties:
                  agentid:
                    type: string
                  pluginid:
                    type: string
                  metric:
                    type: string
                  timestamp:
                    type: string
                    format: date-time
                  value:
                    type: number
      400:
        description: Invalid time-from or time-to format
    """
    time_from_param = request.args.get("time-from")
    time_to_param = request.args.get("time-to")
    search = request.args.get("search")

    time_from = _parse_time_param(time_from_param)
    time_to = _parse_time_param(time_to_param)

    if (time_from_param and time_from is None) or (time_to_param and time_to is None):
        return jsonify({"error": "invalid time-from or time-to format, expected ISO 8601"}), 400

    session = SessionLocal()
    try:
        data, truncated = _query_metrics(
            session,
            agentid=agentid,
            pluginid=pluginid,
            time_from=time_from,
            time_to=time_to,
            search=search,
        )
        return _capped_response(data, truncated)
    finally:
        session.close()


@app.route("/metrics", methods=["POST"])
@require_agent_apikey
def collect_metrics():
    """
    Ingest metrics from an agent.
    ---
    tags:
      - metrics
    parameters:
      - in: header
        name: agentid
        required: true
        schema:
          type: string
        description: Authenticated agent identifier
      - in: header
        name: X-API-Key
        required: true
        schema:
          type: string
        description: API key for the agent
      - in: body
        name: payload
        required: true
        schema:
          type: object
          properties:
            pluginid:
              type: string
            agentid:
              type: string
              description: Ignored; authenticated agentid from header is used
            timestamp:
              type: string
              format: date-time
            metrics:
              type: array
              items:
                type: object
                additionalProperties:
                  oneOf:
                    - type: number
                    - type: integer
                    - type: boolean
                    - type: string
    responses:
      200:
        description: Metrics stored successfully
        content:
          application/json:
            schema:
              type: object
              properties:
                status:
                  type: string
      400:
        description: Invalid payload
      401:
        description: Invalid or missing API key
      500:
        description: Internal error while storing or evaluating metrics
    """
    # /metrics endpoint: store payload and authenticated agentid
    agentid = request.agentid
    received_at = datetime.now(UTC)
    payload = request.get_json(silent=True)

    logger.info(f"Received data from agentid: {agentid}")
    logger.debug("Received payload: %s", payload)

    # Check if agent is enabled
    cfg = _load_json_config()
    agent_cfg = cfg.get("agents", {}).get(agentid)
    if agent_cfg is not None and not agent_cfg.get("enabled", True):
        logger.info("Agent %s is disabled, discarding metrics", agentid)
        return jsonify({"status": "agent disabled, metrics discarded"}), 200

    # Open a SQLAlchemy session
    session = SessionLocal()
    agent_execs = []
    post_commit_actions = []
    agentid_payload = agentid
    pluginid = None
    db_metrics = []
    try:
        try:
            with DB_WRITE_LOCK:
                if not isinstance(payload, dict):
                    return jsonify({"error": "invalid payload: only dict is allowed."}), 400
                # Expect payload structure: pluginid, agentid, timestamp, metrics (as list)
                pluginid = payload.get("pluginid")
                if not pluginid:
                    return jsonify({"error": "no plugin id found."}), 400

                timestamp = payload.get("timestamp")
                # Convert timestamp: accept ISO 8601 string, Unix float, or datetime
                if isinstance(timestamp, str):
                    try:
                        timestamp = datetime.fromisoformat(timestamp)
                    except ValueError as e:
                        logger.error("invalid timestamp format: %s", e)
                        timestamp = datetime.now(UTC)
                elif isinstance(timestamp, (int, float)):
                    # Unix timestamp (seconds since epoch) from agent
                    timestamp = datetime.fromtimestamp(timestamp, tz=UTC)
                elif not isinstance(timestamp, datetime):
                    # If no valid timestamp was provided, use the current time
                    timestamp = datetime.now(UTC)

                metrics_list = payload.get("metrics", [])

                # Any accepted push proves the agent itself is alive. Keep the
                # agent-level liveness metric fresh here as well: the agent only
                # calls /agents/status on start and stop, so a rule on
                # pluginid=agent/metric=online would otherwise never see this
                # agent again — and a killed agent (SIGKILL/OOM) would stay
                # invisible for good.
                touch_metric_last_seen(
                    session, agentid_payload, "agent", "online", received_at
                )

                # Post-processing: discard values that haven't changed (optionally
                # keeping at least one value per heartbeat interval).
                post_cfg = _load_plugin_post_config(agentid_payload, pluginid)
                discard_enabled = bool(post_cfg.get("discard_with_heartbeat"))
                heartbeat_minutes = _to_float(post_cfg.get("heartbeat"), 0.0)

                discarded_metrics: list[Metrics] = []
                for metric_dict in metrics_list:
                    if isinstance(metric_dict, dict):
                        for metric_name, value in metric_dict.items():
                            try:
                                # Track the latest receipt time per metric even when
                                # the value is discarded, so no-data rules do not
                                # false-alarm for stable metrics.
                                touch_metric_last_seen(
                                    session,
                                    agentid_payload,
                                    pluginid,
                                    metric_name,
                                    received_at,
                                )
                                if discard_enabled:
                                    should_discard, last_row = _should_discard(
                                        session, agentid_payload, pluginid, metric_name, value, timestamp, heartbeat_minutes
                                    )
                                else:
                                    should_discard, last_row = False, None
                                if should_discard:
                                    logger.debug(
                                        "discarding unchanged metric '%s' for agent '%s' plugin '%s'",
                                        metric_name, agentid_payload, pluginid,
                                    )
                                    # Discarded values are not persisted, but rules must still
                                    # "see" every poll. Build an in-memory record referencing
                                    # the last stored row (its value is identical) so window/
                                    # violation counting works while storage stays compact.
                                    if last_row is not None:
                                        discarded_metrics.append(
                                            _in_memory_metric(
                                                last_row, metric_name, value, timestamp, received_at
                                            )
                                        )
                                    continue
                                metric_entry = Metrics(
                                    agentid=agentid_payload,
                                    pluginid=pluginid,
                                    timestamp=timestamp,
                                    received_at=received_at,
                                    metric=metric_name,
                                )
                                metric_entry = dict_value_to_metric(value, metric_entry)
                                session.add(metric_entry)
                                db_metrics.append(metric_entry)
                            except Exception as e:
                                logger.error("Error storing metric '%s' from plugin '%s': value=%r, error=%s", metric_name, pluginid, value, e)
                                raise

                # Optional topology contribution: the nodes and edges this
                # plugin knows about (see topology.py). Stored as a snapshot
                # within the same write lock, and deliberately not fatal - a
                # broken plugin must not cost every other plugin its metrics.
                topology_payload = payload.get("topology")
                if topology_payload:
                    try:
                        # A savepoint. Without it a failing statement poisons the
                        # surrounding transaction, so the flush below fails and
                        # every metric of this payload is lost too - the agent
                        # then looks healthy while its topology silently never
                        # arrives (and the log only says "error while storing
                        # metrics", pointing at the wrong place).
                        with session.begin_nested():
                            store_topology(
                                session, agentid_payload, pluginid, topology_payload, received_at
                            )
                    except Exception as e:
                        logger.error(
                            "Error storing topology from plugin '%s': %s", pluginid, e
                        )

                # Flush to get IDs for new metrics, then evaluate rules.
                session.flush()
                post_commit_actions = evaluate_rules_for_payload(
                    session,
                    agentid_payload,
                    pluginid,
                    db_metrics,
                )
                if discarded_metrics:
                    # Count/ratio rules need every poll (discarded ones included) so
                    # windows fill up at the real poll cadence. Other scopes keep their
                    # existing stored-row behaviour.
                    post_commit_actions.extend(
                        evaluate_rules_for_payload(
                            session,
                            agentid_payload,
                            pluginid,
                            discarded_metrics,
                            only_scopes=("count_ratio",),
                        )
                    )
                session.commit()
        except Exception as e:
            with DB_WRITE_LOCK:
                session.rollback()
            logger.error("Error while storing metrics or evaluating rules: %s", e)
            logger.error("Failed payload detail: agent=%s plugin=%s metrics_count=%d", agentid_payload, pluginid, len(db_metrics))
            logger.error("Traceback:", exc_info=True)
            return jsonify({"status": "error", "message": "internal error"}), 500

        for action in post_commit_actions:
            try:
                action_result = action()
                if action_result:
                    agent_execs.extend(action_result)
            except Exception:
                logger.error("Error running post-commit alarm action", exc_info=True)
    finally:
        session.close()

    response = {"status": "Metrics stored"}
    if agent_execs:
        response["executors"] = agent_execs
        logger.info("Returning %d agent-side executor(s) for agent '%s'", len(agent_execs), agentid_payload)
    return jsonify(response), 200


def _resolve_group_agents(group_name: str) -> list[str]:
    """Resolve a group name to agent IDs using agents.json."""
    import json
    import os

    from config import CONF_DIR

    fpath = os.path.join(CONF_DIR, "agents.json")
    try:
        with open(fpath) as f:
            cfg = json.load(f)
    except Exception:
        return []
    agents = cfg.get("agents", {})
    result = []
    for agent_id, agent_data in agents.items():
        if group_name in agent_data.get("groups", []):
            result.append(agent_id)
    return result


@app.route("/metrics/query", methods=["GET"])
@require_agent_apikey
def query_metrics():
    """
    Query metrics with filters and joined alarm data.
    ---
    tags:
      - metrics
    parameters:
      - in: query
        name: group
        required: false
        schema:
          type: string
        description: Filter by group name (resolves to agents)
      - in: query
        name: agentid
        required: false
        schema:
          type: string
        description: Filter by agent
      - in: query
        name: pluginid
        required: false
        schema:
          type: string
        description: Filter by plugin
      - in: query
        name: metric
        required: false
        schema:
          type: string
        description: Filter by metric name (case-insensitive LIKE, or regex when metric_regex is set)
      - in: query
        name: metric_regex
        required: false
        schema:
          type: boolean
        description: Treat the metric filter as a case-insensitive regular expression
      - in: query
        name: from
        required: false
        schema:
          type: string
          format: date-time
        description: Start timestamp (ISO 8601)
      - in: query
        name: to
        required: false
        schema:
          type: string
          format: date-time
        description: End timestamp (ISO 8601)
      - in: query
        name: limit
        required: false
        schema:
          type: integer
        description: Max results (default 200)
    responses:
      200:
        description: List of metrics with optional alarm info
    """
    group_param = request.args.get("group")
    agentid_raw = request.args.get("agentid")
    pluginid_param = request.args.get("pluginid")
    metric_param = request.args.get("metric")
    metric_regex = request.args.get("metric_regex", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    time_from_param = request.args.get("from")
    time_to_param = request.args.get("to")
    limit = request.args.get("limit", 200, type=int)
    offset = request.args.get("offset", 0, type=int)

    time_from = _parse_time_param(time_from_param)
    time_to = _parse_time_param(time_to_param)

    # Resolve group → agents. If both filters are present, keep their
    # intersection instead of silently ignoring the explicit agent filter.
    requested_agentids = [a.strip() for a in agentid_raw.split(",") if a.strip()] if agentid_raw else []
    agentids: list[str] | None = None
    if group_param:
        group_agentids = _resolve_group_agents(group_param)
        if requested_agentids:
            group_agent_set = set(group_agentids)
            agentids = [agentid for agentid in requested_agentids if agentid in group_agent_set]
        else:
            agentids = group_agentids
        if not agentids:
            return jsonify([]), 200
    elif requested_agentids:
        agentids = requested_agentids

    if metric_param and metric_regex:
        try:
            re.compile(metric_param)
        except re.error as exc:
            logger.warning("invalid metric regex: %s", exc)
            return jsonify({"error": "invalid regular expression"}), 400

    session = SessionLocal()
    try:
        q = session.query(Metrics)

        if agentids is not None:
            q = q.filter(Metrics.agentid.in_(agentids))
        if pluginid_param:
            q = q.filter(Metrics.pluginid == pluginid_param)
        if metric_param:
            if metric_regex:
                if IS_POSTGRES:
                    q = q.filter(Metrics.metric.op("~*")(metric_param))
                else:
                    q = q.filter(Metrics.metric.op("REGEXP")(metric_param))
            else:
                q = q.filter(Metrics.metric.ilike(f"%{metric_param}%"))
        if time_from is not None:
            q = q.filter(Metrics.timestamp >= time_from)
        if time_to is not None:
            q = q.filter(Metrics.timestamp <= time_to)

        rows = q.order_by(Metrics.timestamp.desc()).offset(offset).limit(limit).all()

        # Batch-load alarm info to avoid JOIN duplication (1 metric → N alarms)
        metric_ids = [m.id for m in rows]
        alarm_rows = (
            session.query(Alarm.metrics_id, Alarm.id, Alarm.acknowledged)
            .filter(Alarm.metrics_id.in_(metric_ids))
            .all()
        )
        alarm_map: dict[int, tuple[int, bool]] = {}
        for am_id, a_id, a_ack in alarm_rows:
            # Only keep the first (latest) alarm per metric
            if am_id not in alarm_map:
                alarm_map[am_id] = (a_id, a_ack)

        # Human notes are only exposed to frontend users, not agent API keys.
        note_map: dict[int, MetricNote] = {}
        if getattr(request, "frontend_role", None) in ("admin", "user") and metric_ids:
            note_rows = (
                session.query(MetricNote)
                .filter(MetricNote.metrics_id.in_(metric_ids))
                .all()
            )
            note_map = {note.metrics_id: note for note in note_rows}

        result = []
        for metric_row in rows:
            alarm_id, acknowledged = alarm_map.get(metric_row.id, (None, None))
            note = note_map.get(metric_row.id)
            result.append({
                "id": metric_row.id,
                "timestamp": metric_row.timestamp.isoformat(),
                "agentid": metric_row.agentid,
                "pluginid": metric_row.pluginid,
                "metric": metric_row.metric,
                "value": get_value_from_row(metric_row),
                "alarm_id": alarm_id,
                "acknowledged": acknowledged,
                "note_id": note.id if note else None,
                "note": note.note if note else None,
                "note_by": (note.updated_by or note.created_by) if note else None,
                "note_updated_at": note.updated_at.isoformat() if note else None,
            })
        return jsonify(result), 200
    except Exception as e:
        logger.error("Error in metrics query: %s", e)
        return jsonify({"error": "internal error"}), 500
    finally:
        session.close()


@app.route("/metrics/<int:metricid>/note", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def update_metric_note(metricid: int):
    """Create, update or clear the note on one stored metric value."""
    data = request.get_json(silent=True) or {}
    note = data.get("note")
    if not isinstance(note, str):
        return jsonify({"error": "note must be a string"}), 400
    note = note.strip()
    if len(note) > MAX_METRIC_NOTE_LENGTH:
        return jsonify({"error": f"note too long (max {MAX_METRIC_NOTE_LENGTH})"}), 400

    session = SessionLocal()
    try:
        with DB_WRITE_LOCK:
            metric = session.get(Metrics, metricid)
            if metric is None:
                return jsonify({"error": f"Metric with id {metricid} not found"}), 404

            actor = getattr(request, "frontend_user", None) or "unknown"
            now = datetime.now(UTC)
            entry = (
                session.query(MetricNote)
                .filter(MetricNote.metrics_id == metricid)
                .first()
            )
            if not note:
                if entry is not None:
                    session.delete(entry)
                result = {
                    "status": "saved",
                    "metric_id": metricid,
                    "note_id": None,
                    "note": None,
                    "note_by": None,
                    "note_updated_at": None,
                }
                summary = f"cleared note on metric {metric.metric} ({metric.agentid}/{metric.pluginid})"
            else:
                if entry is None:
                    entry = MetricNote(
                        metrics_id=metricid,
                        note=note,
                        created_by=actor,
                        created_at=now,
                        updated_by=actor,
                        updated_at=now,
                    )
                    session.add(entry)
                else:
                    entry.note = note
                    entry.updated_by = actor
                    entry.updated_at = now
                session.flush()
                result = {
                    "status": "saved",
                    "metric_id": metricid,
                    "note_id": entry.id,
                    "note": entry.note,
                    "note_by": entry.updated_by or entry.created_by,
                    "note_updated_at": entry.updated_at.isoformat(),
                }
                summary = f"saved note on metric {metric.metric} ({metric.agentid}/{metric.pluginid})"

            record_audit(
                "metric.note",
                "metric",
                metricid,
                summary=summary,
                details={
                    "agentid": metric.agentid,
                    "pluginid": metric.pluginid,
                    "metric": metric.metric,
                    "timestamp": metric.timestamp.isoformat(),
                    "value": get_value_from_row(metric),
                    "has_note": bool(note),
                    "note_length": len(note),
                },
                session=session,
            )
            session.commit()
            return jsonify(result), 200
    except Exception as e:
        with DB_WRITE_LOCK:
            session.rollback()
        logger.error("Error while saving note for metric %s: %s", metricid, e)
        return jsonify({"error": "internal error"}), 500
    finally:
        session.close()
