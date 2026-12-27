from core import DB_WRITE_LOCK, app, logger, SessionLocal
from flask import request, jsonify
from datetime import UTC, datetime, timedelta
from dateutil import parser as dateutil_parser
from auth import require_agent_apikey
from db_models import Metrics, Alarm
from functions import get_value_from_row, list_metric_names, touch_metric_last_seen
from config import (
    CONF_DIR,
    MAX_METRIC_ROWS,
    METRIC_HISTORY_DEFAULT_WINDOW_DAYS,
    PLUGINS_DIR,
)
import base64
import hashlib
import html
import json
import os
import re

# Werte, die in das generierte Install-Skript interpoliert werden, muessen
# zeichenweise begrenzt sein (keine Quotes, Backticks, $, Semikolons, Newlines).
_AGENTID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_APIKEY_RE = re.compile(r"[A-Za-z0-9_.\-]{1,128}")
_SERVER_URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]{1,253}(:[0-9]{1,5})?(/[A-Za-z0-9._~\-/]*)?")


def _parse_iso_timestamp(value: str | None) -> datetime | None:
    """
    Parse an ISO 8601 timestamp string into a datetime object.
    Returns None if value is None or empty.
    Raises ValueError if parsing fails.
    """
    if not value:
        return None
    return dateutil_parser.isoparse(value)


@app.route("/agents/status", methods=["POST"])
@require_agent_apikey
def status():
    """
    Update agent status.
    ---
    tags:
      - status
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
        name: body
        required: true
        schema:
          type: object
          properties:
            status:
              type: string
              enum: [online, offline]
              description: Agent status
    responses:
      200:
        description: Current status of the agent
        content:
          application/json:
            schema:
              type: object
              properties:
                agentid:
                  type: string
                status:
                  type: string
      401:
        description: Invalid or missing API key
    """
    agentid = request.agentid
    data = request.get_json(silent=True) or {}
    status = data.get("status", "undefined")
    version = data.get("version")

    status_value = {"online": 1, "offline": 0}.get(status) if isinstance(status, str) else None
    if status_value is None:
        return jsonify({"error": "status must be either online or offline"}), 400

    received_at = datetime.now(UTC)
    session = SessionLocal()
    try:
        with DB_WRITE_LOCK:
            session.add(
                Metrics(
                    agentid=agentid,
                    pluginid="agent",
                    timestamp=received_at,
                    received_at=received_at,
                    metric="online",
                    value_int=status_value,
                )
            )
            if status_value == 1:
                # Liveness for no-data rules on agent/online + agent/version.
                # Only a running agent refreshes this: an "offline" report must
                # not, otherwise a clean shutdown would postpone the alarm by a
                # whole threshold window.
                touch_metric_last_seen(session, agentid, "agent", "online", received_at)
                if isinstance(version, str) and version:
                    touch_metric_last_seen(
                        session, agentid, "agent", "version", received_at
                    )
            if isinstance(version, str) and version:
                session.add(
                    Metrics(
                        agentid=agentid,
                        pluginid="agent",
                        timestamp=received_at,
                        received_at=received_at,
                        metric="version",
                        value_str=version,
                    )
                )
            session.commit()
    except Exception as e:
        with DB_WRITE_LOCK:
            session.rollback()
        logger.error("Error storing status metric for agent '%s': %s", agentid, e)
        return jsonify({"error": "Error while storing agent status"}), 500
    finally:
        session.close()

    logger.info("AgentID: %s, Status: %s", agentid, status)
    return jsonify({"agentid": agentid, "status": status}), 200


def _load_agents_json() -> dict:
    """Load agents.json config."""
    fpath = os.path.join(CONF_DIR, "agents.json")
    try:
        with open(fpath) as f:
            return json.load(f)
    except Exception:
        return {"agents": {}, "groups": {}}


def _get_plugin_label(name: str) -> str | None:
    """Read the label from a plugin's __schema__."""
    import ast
    fpath = os.path.join(PLUGINS_DIR, f"{name}.py")
    if not os.path.exists(fpath):
        return None
    try:
        with open(fpath, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__schema__":
                        schema = ast.literal_eval(node.value)
                        return schema.get("label")
    except Exception:
        pass
    return None


@app.route("/agents", methods=["GET"])
@require_agent_apikey
def list_agents():
    """
    List all known agents with id and title.
    """
    cfg = _load_agents_json()
    agents = cfg.get("agents", {})
    result = [{"id": aid, "title": agent.get("title", aid)} for aid, agent in agents.items()]
    return jsonify(sorted(result, key=lambda a: a["id"])), 200


@app.route("/groups", methods=["GET"])
@require_agent_apikey
def list_groups():
    """
    List all known groups and their assigned agents.
    """
    cfg = _load_agents_json()
    groups = cfg.get("groups", {})
    agents = cfg.get("agents", {})

    group_to_agents: dict[str, list[str]] = {g: [] for g in groups}
    for agent_id, agent_data in agents.items():
        for group in agent_data.get("groups", []):
            if group in group_to_agents:
                group_to_agents[group].append(agent_id)

    return jsonify(group_to_agents), 200


@app.route("/agents/<agentname>/plugins", methods=["GET"])
@require_agent_apikey
def list_agent_plugins(agentname: str):
    """
    List all plugins assigned to a given agent via groups or direct assignment.
    Returns objects with id and title (from plugin schema label, fallback to id).
    """
    cfg = _load_agents_json()
    agent = cfg.get("agents", {}).get(agentname)
    if agent is None:
        return jsonify({"error": "agent not found"}), 404

    assigned = set()
    for group in agent.get("groups", []):
        grp = cfg.get("groups", {}).get(group, [])
        plugin_list = grp.get("plugins", grp) if isinstance(grp, dict) else grp
        for p in plugin_list:
            assigned.add(p)
    for p in agent.get("plugins", {}):
        assigned.add(p)

    result = []
    for pid in sorted(assigned):
        title = _get_plugin_label(pid)
        result.append({"id": pid, "title": title or pid})
    return jsonify(result), 200


@app.route("/agents/<agentname>/plugins/<pluginname>/metrics", methods=["GET"])
@require_agent_apikey
def list_agent_plugin_metrics(agentname: str, pluginname: str):
    """
    List all unique metric names stored in the database for the given agent and plugin.
    ---
    tags:
      - agents
    parameters:
      - in: path
        name: agentname
        required: true
        schema:
          type: string
        description: Agent identifier
      - in: path
        name: pluginname
        required: true
        schema:
          type: string
        description: Plugin identifier
    responses:
      200:
        description: List of unique metric names for the given agent and plugin
        content:
          application/json:
            schema:
              type: array
              items:
                type: string
      500:
        description: Error while querying metrics
    """
    session = SessionLocal()
    try:
        # Distinct metric names for this agent + plugin, read from the ingest
        # tracker: the name list must not scan the metrics table (see
        # functions.list_metric_names).
        metric_names = list_metric_names(
            session, agentid=agentname, pluginid=pluginname
        )

        return jsonify(metric_names), 200
    except Exception as e:
        logger.error(
            "Error querying metrics for agent '%s', plugin '%s': %s",
            agentname,
            pluginname,
            e,
        )
        return jsonify({"error": "Error while querying metrics"}), 500
    finally:
        session.close()


@app.route(
    "/agents/<agentname>/plugins/<pluginname>/metrics/<metricname>",
    methods=["GET"],
)
@require_agent_apikey
def list_agent_plugin_metric_data(agentname: str, pluginname: str, metricname: str):
    """
    List metric data points for the given agent, plugin and metric.
    Supports optional 'from' and 'to' query parameters to filter by timestamp.

    Without 'from' and 'to' the answer is limited to the recent history
    (METRIC_HISTORY_DEFAULT_WINDOW_DAYS) and to at most MAX_METRIC_ROWS rows:
    the endpoint used to return the complete history of the metric, which is
    up to several million rows for one agent/plugin/metric pair. When the row
    cap bites, the response carries X-Truncated: true and holds the newest
    rows.
    """
    try:
        # metricname is expected to be base64-encoded UTF-8
        decoded_metricname = base64.b64decode(metricname).decode("utf-8")
    except Exception as e:
        logger.warning("Invalid base64 metricname '%s': %s", metricname, e)
        return jsonify({"error": "Invalid base64-encoded metricname"}), 400

    from_param = request.args.get("from")
    to_param = request.args.get("to")

    try:
        ts_from = _parse_iso_timestamp(from_param)
        ts_to = _parse_iso_timestamp(to_param)
    except ValueError as e:
        logger.warning("Invalid timestamp in query params: %s", e)
        return jsonify({"error": "Invalid 'from' or 'to' timestamp format"}), 400

    # pymon-cli asks without from/to for its "All time" filter. Bound that to
    # the default window instead of the whole retention; the stored timestamps
    # are naive UTC, so compare against naive UTC as well.
    if ts_from is None and ts_to is None and METRIC_HISTORY_DEFAULT_WINDOW_DAYS > 0:
        ts_from = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            days=METRIC_HISTORY_DEFAULT_WINDOW_DAYS
        )

    session = SessionLocal()
    try:
        # Columns instead of ORM entities: the outer join repeats a row per
        # alarm, and the cap bounds the materialised rows either way.
        query = (
            session.query(
                Metrics.timestamp,
                Metrics.value_float,
                Metrics.value_int,
                Metrics.value_str,
                Alarm.id.label("alarm_id"),
                Alarm.acknowledged.label("alarm_acknowledged"),
            )
            .select_from(Metrics)
            .outerjoin(Alarm, Metrics.id == Alarm.metrics_id)
            .filter(
                Metrics.agentid == agentname,
                Metrics.pluginid == pluginname,
                Metrics.metric == decoded_metricname,
            )
        )

        if ts_from is not None:
            query = query.filter(Metrics.timestamp >= ts_from)
        if ts_to is not None:
            query = query.filter(Metrics.timestamp <= ts_to)

        # Newest rows first, then reversed: an ascending, capped list would
        # answer with the oldest points of the metric.
        rows = (
            query.order_by(Metrics.timestamp.desc(), Metrics.id.desc())
            .limit(MAX_METRIC_ROWS + 1)
            .all()
        )
        truncated = len(rows) > MAX_METRIC_ROWS
        if truncated:
            rows = rows[:MAX_METRIC_ROWS]
        rows.reverse()

        result = []
        for row in rows:
            value = get_value_from_row(row)

            data_point = {
                "timestamp": row.timestamp.isoformat(),
                "value": value,
            }

            if row.alarm_id is not None:
                data_point["alarm_id"] = row.alarm_id
                data_point["acknowledged"] = row.alarm_acknowledged

            result.append(data_point)

        resp = jsonify(result)
        if truncated:
            resp.headers["X-Truncated"] = "true"
        return resp, 200
    except Exception as e:
        logger.error(
            "Error querying metric data for agent '%s', plugin '%s', metric '%s': %s",
            agentname,
            pluginname,
            decoded_metricname,
            e,
        )
        return jsonify({"error": "Error while querying metrics"}), 500
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Agent self-update
# ---------------------------------------------------------------------------

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_FILE = os.path.join(SERVER_ROOT, "agent.py")


@app.route("/agent/version", methods=["GET"])
def agent_version():
    """Return SHA256 hash of canonical agent.py for self-update."""
    if not os.path.exists(AGENT_FILE):
        return jsonify({"error": "agent.py not found"}), 404
    with open(AGENT_FILE, "rb") as f:
        h = hashlib.sha256(f.read()).hexdigest()
    return jsonify({"hash": h}), 200


@app.route("/agent/download", methods=["GET"])
def agent_download():
    """Download canonical agent.py for self-update."""
    if not os.path.exists(AGENT_FILE):
        return jsonify({"error": "agent.py not found"}), 404
    with open(AGENT_FILE, encoding="utf-8") as f:
        content = f.read()
    # charset MUSS deklariert sein: ohne Angabe dekodiert `requests` einen text/*-Body nach
    # RFC 2616 als ISO-8859-1. Aus einem Em-Dash (3 Bytes UTF-8) werden dann 6 Bytes Mojibake,
    # der Agent schreibt das als UTF-8 zurueck, sein Hash passt nie zum /agent/version-Hash —
    # und er laedt sich in einer Endlosschleife immer wieder neu (13.12.2026: 11 Agenten,
    # ~2s Intervall, pymon-server bei 46 % CPU). Siehe auch die Byte-Rueckgabe in agent.py.
    return content, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/agent/install.sh", methods=["GET"])
def agent_install_script():
    """Generate a shell script to install the pymon-agent on a target host.
    
    Usage: curl -s 'http://SERVER:5000/agent/install.sh?agentid=NAME&apikey=KEY' | sh
    """
    agentid = request.args.get("agentid", "AGENTID")
    apikey = request.args.get("apikey", "APIKEY")
    explicit = request.args.get("server", "").strip()

    # Alle drei Werte landen in einem generierten Shell-Skript. Sie kommen aus
    # Query-Parametern bzw. Headern und werden deshalb auf ein strenges Muster
    # begrenzt - sonst schliesst ein Anfuehrungszeichen im Wert das Skript auf
    # (Header-Injection / CodeQL py/reflective-xss).
    if not _AGENTID_RE.fullmatch(agentid) or not _APIKEY_RE.fullmatch(apikey):
        return jsonify({"error": "invalid agentid or apikey"}), 400

    if explicit:
        server_url = explicit.rstrip("/")
    else:
        # Detect public URL behind reverse proxy
        forwarded_host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if forwarded_host and forwarded_proto in ("http", "https"):
            server_url = f"{forwarded_proto}://{forwarded_host}/api"
        else:
            server_url = request.host_url.rstrip("/")

    if not _SERVER_URL_RE.fullmatch(server_url):
        return jsonify({"error": "invalid server url"}), 400

    # Die Regex-Grenzen oben sind die eigentliche Absicherung. Zusaetzlich
    # werden die Werte HTML-escaped in das Skript geschrieben: der Endpunkt
    # liefert text/x-shellscript, CodeQL modelliert den Content-Type aber nicht
    # als XSS-Barriere (py/reflective-xss) und erkennt html.escape als Sanitizer.
    server_url_esc = html.escape(server_url, quote=True)
    agentid_esc = html.escape(agentid, quote=True)
    apikey_esc = html.escape(apikey, quote=True)
    script = f"""#!/bin/sh
# pymon-agent install (generated by pymon-server)
set -e
SERVER="{server_url_esc}"
AGENTID="{agentid_esc}"
APIKEY="{apikey_esc}"
DIR="${{HOME:-/tmp}}/pymon-agent-$AGENTID"
mkdir -p "$DIR/plugins"
cd "$DIR"
echo "Downloading agent..."
curl -sL -H "agentid: $AGENTID" -H "X-API-Key: $APIKEY" "$SERVER/agent/download" -o agent.py
echo "Creating config..."
cat > agent.json <<EOF
{{
  "server": "$SERVER",
  "agentid": "$AGENTID",
  "api_key": "$APIKEY"
}}
EOF
echo "Fetching plugins..."
PLUGINS=$(curl -s -H "agentid: $AGENTID" -H "X-API-Key: $APIKEY" "$SERVER/plugins")
for plugin in $PLUGINS; do
  [ "$plugin" = "plugin_base" ] && continue
  curl -s -H "agentid: $AGENTID" -H "X-API-Key: $APIKEY" "$SERVER/plugins/$plugin" -o "plugins/${{plugin}}.py"
done
echo ""
echo "Agent $AGENTID installed in $DIR."
echo ""
echo "The local agent.json stores the server URL, agent ID and API key."
echo "The server's agents.json stores agent registration, API keys and plugin assignments."
echo ""
echo "Start the agent interactively:"
echo "  cd $DIR && python3 agent.py"
echo ""
echo "Install as a system-wide systemd service:"
echo "  cd $DIR && sudo python3 agent.py --install --agentid $AGENTID"
echo ""
echo "Uninstall the system-wide systemd service:"
echo "  cd $DIR && sudo python3 agent.py --uninstall --agentid $AGENTID"
"""
    return script, 200, {"Content-Type": "text/x-shellscript"}
