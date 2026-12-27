"""Admin routes — Agent & Plugin configuration via JSON storage."""

import hashlib
import ipaddress
import json
import os
import pathlib
import re
import socket
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from flask import jsonify, request
from sqlalchemy import func

from auth import require_admin, require_agent_apikey, require_frontend_user
from audit import audit_config, record_audit
import cron_scheduler
from core import app, logger, SessionLocal, DB_WRITE_LOCK
from config import CONF_DIR, PLUGINS_DIR, DB_PATH, IS_POSTGRES, safe_plugin_path
from db_models import Alarm, MetricLastSeen, MetricNote, Metrics

CONF_DIR    = CONF_DIR   # re-export for local use (keeps existing references)
CONFIG_JSON    = os.path.join(CONF_DIR, "agents.json")
RULES_JSON     = os.path.join(CONF_DIR, "rules.json")
EXECUTORS_JSON = os.path.join(CONF_DIR, "executors.json")
NOTIFY_JSON    = os.path.join(CONF_DIR, "notifications.json")
PLUGIN_DIR     = PLUGINS_DIR
BLACKOUTS_JSON = os.path.join(CONF_DIR, "blackouts.json")
VARIABLES_JSON = os.path.join(CONF_DIR, "variables.json")

# Die Namens-Whitelist fuer Plugin-Pfade liegt jetzt in config.safe_plugin_path().

# ── Per-file threading locks (prevent read-modify-write races) ──
_config_lock = threading.Lock()
_rules_lock = threading.Lock()
_executors_lock = threading.Lock()
_notify_lock = threading.Lock()
_blackouts_lock = threading.Lock()

_PATH_LOCK_MAP: dict[str, threading.Lock] = {}


def _get_lock(path: str) -> threading.Lock:
    return {
        CONFIG_JSON: _config_lock,
        RULES_JSON: _rules_lock,
        EXECUTORS_JSON: _executors_lock,
        NOTIFY_JSON: _notify_lock,
        BLACKOUTS_JSON: _blackouts_lock,
    }.get(path, threading.Lock())


@contextmanager
def _locked(path: str):
    """Acquire the per-file lock for the duration of a read-modify-write cycle."""
    with _get_lock(path):
        yield


def _atomic_write_json(path: str, data: dict) -> None:
    """Write JSON atomically using a temp file + os.replace to prevent partial writes."""
    dir_ = os.path.dirname(path) or "."
    os.makedirs(dir_, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dir_, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_plugin_path(name: str) -> pathlib.Path | None:
    """Return resolved plugin path only if it stays within PLUGIN_DIR, else None."""
    resolved = safe_plugin_path(name)
    return pathlib.Path(resolved) if resolved else None


def _notification_test_error(exc: Exception) -> str:
    """Klassifizierte Fehlermeldung fuer den Notification-Test.

    Der Exception-Text kann Verbindungs- und Implementierungsdetails preisgeben
    (CodeQL py/stack-trace-exposure); die Details gehen ins Server-Log, der
    Client bekommt eine kurze, kontrollierte Einordnung.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return f"notification service returned HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return "notification service unreachable"
    if isinstance(exc, TimeoutError):
        return "notification service timed out"
    return "notification test failed"


def _ntfy_host_is_public(host: str) -> bool:
    """True if every address the host resolves to is globally routable.

    ``_validate_ntfy_url`` only sees the literal host; a hostname can still
    resolve to a private address (DNS rebinding / internal names).
    """
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (
            not addr.is_global
            or addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
        ):
            return False
    return True


def _validate_ntfy_url(url: str) -> bool:
    """Return True only if the URL is safe to use as an ntfy endpoint (prevents SSRF)."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = parsed.hostname or ""
        if not host:
            return False
        # Block localhost / loopback names
        if host.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return False
        # Block private / link-local / loopback IP ranges
        try:
            addr = ipaddress.ip_address(host)
            if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast:
                return False
        except ValueError:
            pass  # hostname — allow
        return True
    except Exception:
        return False


# ── Plugin Schemas ──

# PLUGIN_DIR already set from config import above

DEFAULT_SCHEMA = {
    "label": "no label set",
    "description": "no description available",
    "fields": [
        {"key": "sleep", "label": "Interval (s)", "type": "number", "default": 300, "min": 5},
    ],
}


def _get_plugin_schema(name: str) -> dict | None:
    """Read __schema__ from a plugin file using AST (no execution)."""
    import ast
    fpath = _safe_plugin_path(name)
    if fpath is None or not fpath.exists():
        return None
    try:
        with open(fpath, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__schema__":
                        return ast.literal_eval(node.value)
    except Exception:
        pass
    return None


def _get_all_plugin_names() -> list[str]:
    """Return all plugin names from the plugins directory."""
    if not os.path.isdir(PLUGIN_DIR):
        return []
    names = []
    for fname in sorted(os.listdir(PLUGIN_DIR)):
        if fname.endswith(".py") and not fname.startswith("_"):
            names.append(fname[:-3])
    return names


# ── JSON Config I/O ──

def _load_json_config() -> dict:
    """Load config from agents.json."""
    if os.path.exists(CONFIG_JSON):
        try:
            with open(CONFIG_JSON, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s — returning empty config", CONFIG_JSON, e)
            return {"agents": {}, "groups": {}}
    cfg = {"agents": {}, "groups": {}}
    _save_json_config(cfg)
    return cfg


def _save_json_config(cfg: dict) -> None:
    """Write config to agents.json atomically."""
    _atomic_write_json(CONFIG_JSON, cfg)


def _agent_script_hash() -> str:
    """SHA256 of the canonical agent.py the server distributes to agents."""
    agent_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent.py")
    try:
        with open(agent_file, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def _parse_last_seen(value) -> datetime | None:
    """Parse a stored last_seen value into an aware datetime (or None)."""
    try:
        seen_at = datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None
    if seen_at is not None and seen_at.tzinfo is None:
        seen_at = seen_at.replace(tzinfo=UTC)
    return seen_at


def _agent_last_seen_from_db(session) -> dict[str, datetime]:
    """Newest accepted metric timestamp per agent, from the ingest tracker.

    ``_metric_last_seen`` is upserted on every accepted ingest (including
    discarded unchanged values), so it is the authoritative source for
    "agent was last heard from". ``agents.json`` is only written on admin
    changes and no longer carries a per-POST last_seen.
    """
    rows = (
        session.query(
            MetricLastSeen.agentid,
            func.max(MetricLastSeen.last_received_at).label("last_received_at"),
        )
        .where(MetricLastSeen.last_received_at.is_not(None))
        .group_by(MetricLastSeen.agentid)
        .all()
    )
    result: dict[str, datetime] = {}
    for agentid, last_received_at in rows:
        if last_received_at is None:
            continue
        if last_received_at.tzinfo is None:
            last_received_at = last_received_at.replace(tzinfo=UTC)
        result[agentid] = last_received_at
    return result


# ── Routes ──

@app.route("/admin/plugins/schemas", methods=["GET"])
@require_agent_apikey
def admin_plugin_schemas():
    """Return schemas for all plugins, reading from plugin files first."""
    plugins_dir = os.path.join(os.path.dirname(__file__), "..", "plugins")
    schemas = {}
    if os.path.isdir(plugins_dir):
        for fname in sorted(os.listdir(plugins_dir)):
            if not fname.endswith(".py") or fname.startswith("_"):
                continue
            mod_name = fname[:-3]
            schema = _get_plugin_schema(mod_name)
            if schema is not None:
                schemas[mod_name] = schema
    # Fallback for plugins without __schema__
    for name in _get_all_plugin_names():
        if name not in schemas:
            schemas[name] = DEFAULT_SCHEMA
    return jsonify(schemas)


@app.route("/admin/agents", methods=["GET"])
@require_agent_apikey
def admin_list_agents():
    """List all agents with groups, plugin configs, and online status."""
    cfg = _load_json_config()
    agents = cfg.get("agents", {})
    now = datetime.now(UTC)

    # Latest reported agent.py hash per agent (stored as metric by the agent)
    latest_versions: dict[str, str] = {}
    db_last_seen: dict[str, datetime] = {}
    session = SessionLocal()
    try:
        rows = (
            session.query(Metrics.agentid, Metrics.value_str)
            .filter(Metrics.pluginid == "agent", Metrics.metric == "version", Metrics.value_str.isnot(None))
            .order_by(Metrics.timestamp.desc())
            .all()
        )
        seen = set()
        for agent_id, version in rows:
            if agent_id not in seen:
                latest_versions[agent_id] = version
                seen.add(agent_id)
        db_last_seen = _agent_last_seen_from_db(session)
    except Exception as e:
        logger.error("Error loading agent versions: %s", e)
    finally:
        session.close()

    server_agent_hash = _agent_script_hash()

    result = {}
    for agent_id, agent_data in agents.items():
        data = dict(agent_data)
        if getattr(request, "frontend_role", None) != "admin":
            data.pop("apikey", None)
        data["agent_version"] = latest_versions.get(agent_id)
        data["server_agent_hash"] = server_agent_hash
        last_seen = _parse_last_seen(data.get("last_seen"))
        # The ingest tracker is authoritative; the value kept in agents.json is
        # only a fallback for agents that never reported to this database.
        db_seen = db_last_seen.get(agent_id)
        if db_seen is not None and (last_seen is None or db_seen > last_seen):
            last_seen = db_seen
        data["last_seen"] = last_seen.isoformat() if last_seen else None

        # Compute offline threshold: min sleep across all configured plugins
        plugin_configs = data.get("plugins", {})
        sleeps = []
        for pname, pcfg in plugin_configs.items():
            sleep_val = pcfg.get("sleep")
            if sleep_val:
                try:
                    sleeps.append(int(sleep_val))
                except (ValueError, TypeError):
                    pass
        threshold = min(sleeps) if sleeps else 60

        if last_seen is None:
            data["online"] = False
        else:
            elapsed = (now - last_seen).total_seconds()
            data["online"] = elapsed < threshold * 2  # 2x sleep as grace period
        result[agent_id] = data

    return jsonify(result)


@app.route("/admin/maintenance/stats", methods=["GET"])
@require_agent_apikey
@require_admin
def admin_maintenance_stats():
    """Return configuration and stored metric counts for maintenance tools."""
    cfg = _load_json_config()
    resources = {
        "agents": len(cfg.get("agents", {})),
        "groups": len(cfg.get("groups", {})),
        "rules": len(_load_rules()),
        "notifications": len(_load_notify()),
        "executors": len(_load_executors()),
        "blackouts": len(_load_blackouts()),
        "variables": len(_load_variables()),
        "plugins": len(_get_all_plugin_names()),
    }

    from sqlalchemy import text
    from core import SessionLocal

    session = SessionLocal()
    try:
        row = session.execute(
            text("SELECT value FROM _db_stats WHERE name = 'metrics'")
        ).first()
        resources["metrics"] = row[0] if row else 0
        if IS_POSTGRES:
            db_size = session.execute(
                text("SELECT pg_database_size(current_database())")
            ).scalar()
            resources["db_size"] = int(db_size or 0)
        else:
            resources["db_size"] = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
    finally:
        session.close()

    return jsonify(resources)


@app.route("/admin/maintenance/vacuum", methods=["POST"])
@require_agent_apikey
@require_admin
def admin_vacuum_db():
    """Rebuild the database to reclaim space freed by deletes (SQLite only)."""
    if IS_POSTGRES:
        return jsonify({"error": "vacuum is only supported for the SQLite backend"}), 400
    import sqlite3

    before = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        logger.error("Database vacuum failed: %s", e)
        return jsonify({"error": "Database vacuum failed"}), 500
    finally:
        conn.close()

    after = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
    logger.info("Database vacuumed: %d -> %d bytes", before, after)
    record_audit(
        "maintenance.vacuum", "database", "metrics",
        summary="vacuumed metrics database",
        details={"before_bytes": before, "after_bytes": after},
    )
    return jsonify({"status": "vacuumed", "before": before, "after": after})


@app.route("/admin/maintenance/metrics", methods=["DELETE"])
@require_agent_apikey
@require_admin
def admin_cleanup_metrics():
    """Delete stored metrics older than the given age in days, optionally
    filtered by agent, plugin and/or metric name. Alarms referencing deleted
    metrics are removed as well."""
    data = request.get_json(silent=True) or {}
    try:
        days = int(data.get("days", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "days must be an integer"}), 400
    if days < 0:
        return jsonify({"error": "days must be >= 0"}), 400

    agent = (data.get("agent") or "").strip() or None
    plugin = (data.get("plugin") or "").strip() or None
    metric = (data.get("metric") or "").strip() or None

    cutoff = datetime.now(UTC) - timedelta(days=days)

    filters = [Metrics.timestamp < cutoff]
    if agent:
        filters.append(Metrics.agentid == agent)
    if plugin:
        filters.append(Metrics.pluginid == plugin)
    if metric:
        filters.append(Metrics.metric == metric)

    # Delete in bounded batches, releasing the write lock between batches so
    # agents keep ingesting and slow/networked storage cannot wedge the whole
    # database. SQLite is limited to one writer, so a huge single DELETE would
    # otherwise block every ingest for the entire run.
    BATCH_SIZE = 2000
    session = SessionLocal()
    deleted_alarms = 0
    deleted_metrics = 0
    try:
        from sqlalchemy import select
        with DB_WRITE_LOCK:
            metric_ids = select(Metrics.id).where(*filters)
            session.query(MetricNote).filter(
                MetricNote.metrics_id.in_(metric_ids)
            ).delete(synchronize_session=False)
            deleted_alarms = (
                session.query(Alarm)
                .filter(Alarm.metrics_id.in_(metric_ids))
                .delete(synchronize_session=False)
            )
            session.commit()
        while True:
            with DB_WRITE_LOCK:
                batch_ids = [
                    row[0]
                    for row in session.query(Metrics.id)
                    .filter(*filters)
                    .limit(BATCH_SIZE)
                    .all()
                ]
                if not batch_ids:
                    break
                session.query(MetricNote).filter(
                    MetricNote.metrics_id.in_(batch_ids)
                ).delete(synchronize_session=False)
                deleted_metrics += (
                    session.query(Metrics)
                    .filter(Metrics.id.in_(batch_ids))
                    .delete(synchronize_session=False)
                )
                session.commit()
            if len(batch_ids) < BATCH_SIZE:
                break
    except Exception as e:
        session.rollback()
        logger.error("Metric cleanup failed: %s", e)
        return jsonify({"error": "Metric cleanup failed"}), 500
    finally:
        session.close()

    logger.info(
        "Metric cleanup: deleted %d metrics and %d alarms (days=%d, agent=%s, plugin=%s, metric=%s)",
        deleted_metrics, deleted_alarms, days, agent, plugin, metric,
    )
    record_audit(
        "maintenance.cleanup", "metrics", "metrics",
        summary=f"deleted {deleted_metrics} metrics and {deleted_alarms} alarms",
        details={
            "days": days,
            "agent": agent,
            "plugin": plugin,
            "metric": metric,
            "metrics": deleted_metrics,
            "alarms": deleted_alarms,
        },
    )
    return jsonify({"status": "deleted", "metrics": deleted_metrics, "alarms": deleted_alarms})


@app.route("/admin/maintenance/cleanup-job", methods=["GET"])
@require_agent_apikey
@require_admin
def admin_cleanup_job_get():
    """Return automatic cleanup job settings and last run statistics."""
    from cleanup_job import get_state
    return jsonify(get_state())


@app.route("/admin/maintenance/cleanup-job", methods=["PUT"])
@require_agent_apikey
@require_admin
def admin_cleanup_job_save():
    """Update automatic cleanup job settings."""
    from cleanup_job import apply_settings
    payload = request.get_json(silent=True) or {}
    result = apply_settings(payload)
    if isinstance(result, tuple):
        error, status = result
        return jsonify(error), status
    record_audit(
        "maintenance.cleanup_settings", "cleanup_job", "cleanup",
        summary="updated automatic metric cleanup settings",
        details=payload,
    )
    return jsonify(result)


@app.route("/admin/agents", methods=["POST"])
@require_agent_apikey
@require_frontend_user
def admin_create_agent():
    """Create a new agent."""
    import secrets
    data = request.get_json(silent=True) or {}
    agent_id = data.get("id", "").strip()
    if not agent_id:
        agent_id = "a" + secrets.token_hex(4)
    if not agent_id.isalnum():
        return jsonify({"error": "agent id must be alphanumeric"}), 400

    api_key = data.get("apikey") or secrets.token_hex(8)

    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        if agent_id in cfg.get("agents", {}):
            return jsonify({"error": "agent already exists"}), 409
        cfg.setdefault("agents", {})[agent_id] = {
            "title": data.get("title", agent_id),
            "groups": data.get("groups", []),
            "apikey": api_key,
            "plugins": {},
        }
        _save_json_config(cfg)
    audit_config(
        "config.agent.create", "agent", agent_id, before=None,
        after=cfg["agents"][agent_id], summary=f"created agent {agent_id}",
    )
    return jsonify({"status": "created", "agentid": agent_id, "apikey": api_key}), 201


@app.route("/admin/agents/<agentid>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_agent(agentid: str):
    """Delete an agent."""
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        if agentid not in cfg.get("agents", {}):
            return jsonify({"error": "not found"}), 404
        before = cfg["agents"].pop(agentid)
        _save_json_config(cfg)
    audit_config(
        "config.agent.delete", "agent", agentid, before=before, after=None,
        summary=f"deleted agent {agentid}",
    )
    return jsonify({"status": "deleted"})


@app.route("/admin/agents/<agentid>/enabled", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_toggle_agent_enabled(agentid: str):
    """Enable or disable an agent."""
    data = request.get_json(silent=True) or {}
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        agents = cfg.get("agents", {})
        if agentid not in agents:
            return jsonify({"error": "not found"}), 404
        before = dict(agents[agentid])
        agents[agentid]["enabled"] = bool(data.get("enabled", True))
        after = dict(agents[agentid])
        _save_json_config(cfg)
    audit_config(
        "config.agent.enabled", "agent", agentid, before=before, after=after,
        summary=f"set agent {agentid} enabled={after['enabled']}",
    )
    return jsonify({"status": "updated", "enabled": agents[agentid]["enabled"]})


@app.route("/admin/agents/<agentid>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_update_agent(agentid: str):
    """Update agent metadata (title, description, etc.)."""
    data = request.get_json(silent=True) or {}
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        agents = cfg.get("agents", {})
        if agentid not in agents:
            return jsonify({"error": "not found"}), 404
        before = dict(agents[agentid])
        if "title" in data:
            agents[agentid]["title"] = data["title"]
        if "description" in data:
            agents[agentid]["description"] = data["description"]
        after = dict(agents[agentid])
        _save_json_config(cfg)
    audit_config(
        "config.agent.save", "agent", agentid, before=before, after=after,
        summary=f"updated agent {agentid}",
    )
    return jsonify({"status": "updated"})


@app.route("/admin/agents/<agentid>/groups", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_set_agent_groups(agentid: str):
    """Update agent group membership."""
    data = request.get_json(silent=True) or {}
    groups = data.get("groups", [])
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        if agentid not in cfg.get("agents", {}):
            return jsonify({"error": "not found"}), 404
        before = list(cfg["agents"][agentid].get("groups") or [])
        cfg["agents"][agentid]["groups"] = groups
        _save_json_config(cfg)
    audit_config(
        "config.agent.groups", "agent", agentid,
        before={"groups": before}, after={"groups": groups},
        summary=f"updated groups for agent {agentid}",
    )
    return jsonify({"status": "updated", "groups": groups})


@app.route("/admin/agents/<agentid>/plugins", methods=["GET"])
@require_agent_apikey
def admin_get_agent_plugins(agentid: str):
    """Get plugin config for an agent."""
    cfg = _load_json_config()
    agent = cfg.get("agents", {}).get(agentid)
    if agent is None:
        return jsonify({})
    return jsonify(agent.get("plugins", {}))


@app.route("/admin/agents/<agentid>/plugins/<pluginid>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_set_plugin_config(agentid: str, pluginid: str):
    """Update plugin config for an agent."""
    data = request.get_json(silent=True) or {}
    schema = _get_plugin_schema(pluginid) or DEFAULT_SCHEMA
    if schema is None:
        return jsonify({"error": f"unknown plugin: {pluginid}"}), 400
    clean = _validate_against_schema(data, schema)
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        agent = cfg.get("agents", {}).get(agentid)
        if agent is None:
            return jsonify({"error": "agent not found"}), 404
        # Common per-plugin settings independent of the plugin schema. These are
        # runtime/server-side state (enabled flag, post-processing options).
        existing = agent.get("plugins", {}).get(pluginid, {})
        common = {
            "enabled": (bool, True),
            "discard_with_heartbeat": (bool, False),
            "heartbeat": (float, 0),
        }
        for key, (coerce, default) in common.items():
            if key in data:
                try:
                    clean[key] = coerce(data[key])
                except (ValueError, TypeError):
                    clean[key] = default
            elif isinstance(existing, dict) and key in existing:
                clean[key] = existing[key]
            else:
                clean[key] = default
        agent.setdefault("plugins", {})[pluginid] = clean
        _save_json_config(cfg)
    audit_config(
        "config.plugin.save", "plugin", f"{agentid}/{pluginid}",
        before=existing, after=clean,
        summary=f"updated plugin {pluginid} on {agentid}",
    )
    return jsonify({"status": "updated", "config": clean})


@app.route("/admin/agents/<agentid>/plugins/<pluginid>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_remove_plugin(agentid: str, pluginid: str):
    """Remove a plugin from an agent."""
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        agent = cfg.get("agents", {}).get(agentid)
        if agent is None:
            return jsonify({"error": "not found"}), 404
        before = (agent.get("plugins") or {}).pop(pluginid, None)
        _save_json_config(cfg)
    audit_config(
        "config.plugin.delete", "plugin", f"{agentid}/{pluginid}",
        before=before, after=None,
        summary=f"removed plugin {pluginid} from {agentid}",
    )
    return jsonify({"status": "removed"})


@app.route("/admin/groups", methods=["GET"])
@require_agent_apikey
def admin_list_groups():
    """List all groups with their plugins."""
    cfg = _load_json_config()
    return jsonify(cfg.get("groups", {}))


# ── Rules CRUD ──

RULE_SCHEMA = {
    "fields": [
        {"key": "id", "label": "ID", "type": "string"},
        {"key": "title", "label": "Title", "type": "string", "default": ""},
        {"key": "enabled", "label": "Enabled", "type": "boolean", "default": True},
        {"key": "description", "label": "Description", "type": "string", "default": ""},
        {"key": "notes", "label": "Notes", "type": "string", "default": "", "optional": True},
        {"key": "pluginid", "label": "Plugin", "type": "string", "required": True, "description": "Exact plugin name, full-match regex, or * for all plugins"},
        {"key": "metric", "label": "Metric or regex", "type": "string", "required": True, "description": "Exact metric name, full-match regex, or * for all metrics"},
        {"key": "condition", "label": "Condition", "type": "select", "options": ["gt", "ge", "lt", "le", "eq", "ne", "between", "outside", "no_data"], "default": "gt", "required": True},
        {"key": "threshold", "label": "Threshold", "type": "number", "required": True},
        {"key": "threshold_min", "label": "Minimum threshold", "type": "string", "optional": True},
        {"key": "threshold_max", "label": "Maximum threshold", "type": "string", "optional": True},
        {"key": "scope", "label": "Scope", "type": "select", "options": ["single", "moving_avg", "count_ratio", "change"], "default": "single", "required": True},
        {"key": "window_size", "label": "Window (N measurements)", "type": "number", "default": 10, "optional": True},
        {"key": "min_violations", "label": "Violations", "type": "number", "default": 1, "optional": True},
        {"key": "severity", "label": "Severity", "type": "select", "options": ["warning", "critical"], "default": "warning", "required": True},
        {"key": "fire", "label": "Fire mode", "type": "select", "options": ["single", "multi", "replace"], "default": "single", "required": True},
        {"key": "auto_close", "label": "Auto-close open alarms when rule recovers", "type": "boolean", "default": False},
        {"key": "auto_close_stale_seconds", "label": "Auto-close after N seconds without samples", "type": "number", "optional": True, "description": "Only with auto_close. Closes open alarms of this rule once its metric has not been reported for N seconds (e.g. a CI container that is removed after the run, a deleted service). Never applies to no_data rules. Empty = disabled."},
        {"key": "notifications", "label": "Notifications", "type": "array:string", "default": []},
        {"key": "executors", "label": "Executors", "type": "array:string", "default": []},
        {"key": "agents_mode", "label": "Mode", "type": "select", "options": ["exclude", "include"], "default": "exclude"},
        {"key": "agents", "label": "Agents", "type": "agents", "default": [], "optional": True},
    ],
}

RULE_CONDITIONS = {"gt", "ge", "lt", "le", "eq", "ne", "between", "outside", "no_data"}
RULE_SCOPES = {"single", "moving_avg", "count_ratio", "change"}
RULE_SEVERITIES = {"warning", "critical", "info"}
RULE_FIRE_MODES = {"single", "multi", "replace"}


def _validate_rule_thresholds(data: dict) -> str | None:
    condition = data.get("condition")
    if not condition:
        return "condition is required"
    if condition not in RULE_CONDITIONS:
        return f"invalid condition: {condition}"
    if not isinstance(data.get("pluginid"), str) or not data["pluginid"].strip():
        return "pluginid is required"
    if not isinstance(data.get("metric"), str) or not data["metric"].strip():
        return "metric is required"
    scope = data.get("scope")
    if not scope:
        return "scope is required"
    if scope not in RULE_SCOPES:
        return f"invalid scope: {scope}"
    severity = data.get("severity")
    if not severity:
        return "severity is required"
    if severity not in RULE_SEVERITIES:
        return f"invalid severity: {severity}"
    fire = data.get("fire")
    if not fire:
        return "fire is required"
    if fire not in RULE_FIRE_MODES:
        return f"invalid fire mode: {fire}"

    if condition == "no_data":
        if scope != "single":
            return "no_data rules must use the single scope"
        threshold = data.get("threshold")
        if threshold is None or threshold == "":
            return "threshold is required for no_data rules"
        if isinstance(threshold, str) and threshold.startswith("$"):
            if len(threshold) == 1:
                return "threshold must be seconds or a $VARIABLE reference"
            return None
        try:
            if float(threshold) <= 0:
                return "threshold must be greater than 0 seconds"
        except (TypeError, ValueError):
            return "threshold must be seconds or a $VARIABLE reference"
        return None

    if scope in {"moving_avg", "count_ratio"}:
        try:
            window_size = int(data.get("window_size"))
        except (TypeError, ValueError):
            return "window_size is required and must be at least 1"
        if window_size < 1:
            return "window_size must be at least 1"
    if scope == "count_ratio":
        try:
            min_violations = int(data.get("min_violations"))
        except (TypeError, ValueError):
            return "min_violations is required and must be at least 1"
        if min_violations < 1:
            return "min_violations must be at least 1"
        if min_violations > window_size:
            return "min_violations cannot exceed window_size"
    if condition not in {"between", "outside"}:
        if data.get("threshold") is None or data.get("threshold") == "":
            return "threshold is required"
        return None

    minimum = data.get("threshold_min")
    maximum = data.get("threshold_max")
    if minimum is None or minimum == "" or maximum is None or maximum == "":
        return "threshold_min and threshold_max are required for range conditions"

    def parse_threshold(value):
        if isinstance(value, str) and value.startswith("$"):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return "invalid"

    parsed_min = parse_threshold(minimum)
    parsed_max = parse_threshold(maximum)
    if parsed_min == "invalid" or parsed_max == "invalid":
        return "range thresholds must be numbers or $VARIABLE references"
    if parsed_min is not None and parsed_max is not None and parsed_min > parsed_max:
        return "threshold_min must be less than or equal to threshold_max"
    return None


def _load_rules() -> dict:
    if os.path.exists(RULES_JSON):
        try:
            with open(RULES_JSON, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s — returning empty rules", RULES_JSON, e)
            return {}
    rules_map = {}
    _save_rules(rules_map)
    return rules_map


def _save_rules(rules_map: dict) -> None:
    _atomic_write_json(RULES_JSON, rules_map)


@app.route("/admin/rules/schema", methods=["GET"])
@require_agent_apikey
def admin_rules_schema():
    """Return the rule schema for the UI form."""
    return jsonify(RULE_SCHEMA)


@app.route("/admin/rules", methods=["GET"])
@require_agent_apikey
def admin_list_rules():
    """List all rules."""
    return jsonify(_load_rules())


@app.route("/admin/rules/<rule_id>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_update_rule(rule_id: str):
    """Create or update a rule."""
    data = request.get_json(silent=True) or {}
    if data.get("id") and data["id"] != rule_id:
        return jsonify({"error": "cannot change ID of existing entity"}), 400
    threshold_error = _validate_rule_thresholds(data)
    if threshold_error:
        return jsonify({"error": threshold_error}), 400
    data["id"] = rule_id
    with _locked(RULES_JSON):
        rules_map = _load_rules()
        before = rules_map.get(rule_id)
        rules_map[rule_id] = data
        _save_rules(rules_map)
    audit_config(
        "config.rule.save", "rule", rule_id, before=before, after=data,
        summary=f"saved rule {rule_id}",
    )
    return jsonify({"status": "saved", "rule": data})


@app.route("/admin/rules/<rule_id>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_rule(rule_id: str):
    """Delete a rule."""
    with _locked(RULES_JSON):
        rules_map = _load_rules()
        if rule_id not in rules_map:
            return jsonify({"error": "not found"}), 404
        before = rules_map.pop(rule_id)
        _save_rules(rules_map)
    audit_config(
        "config.rule.delete", "rule", rule_id, before=before, after=None,
        summary=f"deleted rule {rule_id}",
    )
    return jsonify({"status": "deleted"})


@app.route("/admin/groups/<groupid>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_set_group(groupid: str):
    """Set group data: title, description, plugins."""
    data = request.get_json(silent=True) or {}
    plugins = data.get("plugins", [])
    title = data.get("title", "")
    description = data.get("description", "")
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        before = (cfg.get("groups") or {}).get(groupid)
        cfg.setdefault("groups", {})[groupid] = {
            "title": title,
            "description": description,
            "plugins": plugins,
        }
        _save_json_config(cfg)
    audit_config(
        "config.group.save", "group", groupid, before=before, after=cfg["groups"][groupid],
        summary=f"saved group {groupid}",
    )
    return jsonify({"status": "updated"})


@app.route("/admin/groups/<groupid>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_group(groupid: str):
    """Delete a group."""
    with _locked(CONFIG_JSON):
        cfg = _load_json_config()
        before = (cfg.get("groups") or {}).pop(groupid, None)
        _save_json_config(cfg)
    audit_config(
        "config.group.delete", "group", groupid, before=before, after=None,
        summary=f"deleted group {groupid}",
    )
    return jsonify({"status": "deleted"})


# ── Executors CRUD ──

def _load_executors() -> dict:
    if os.path.exists(EXECUTORS_JSON):
        try:
            with open(EXECUTORS_JSON, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s — returning empty executors", EXECUTORS_JSON, e)
            return {}
    exec_map = {}
    _save_executors(exec_map)
    return exec_map


def _save_executors(exec_map: dict) -> None:
    _atomic_write_json(EXECUTORS_JSON, exec_map)


@app.route("/admin/executors", methods=["GET"])
@require_agent_apikey
def admin_list_executors():
    return jsonify(_load_executors())


@app.route("/admin/executors/<exec_id>", methods=["PUT"])
@require_agent_apikey
@require_admin
def admin_save_executor(exec_id: str):
    data = request.get_json(silent=True) or {}
    if data.get("id") and data["id"] != exec_id:
        return jsonify({"error": "cannot change ID of existing entity"}), 400
    if "timeout" in data and data["timeout"] is not None:
        try:
            timeout = int(data["timeout"])
        except (TypeError, ValueError):
            return jsonify({"error": "timeout must be an integer >= 1"}), 400
        if timeout < 1:
            return jsonify({"error": "timeout must be an integer >= 1"}), 400
        data["timeout"] = timeout
    data["id"] = exec_id
    with _locked(EXECUTORS_JSON):
        exec_map = _load_executors()
        before = exec_map.get(exec_id)
        exec_map[exec_id] = data
        _save_executors(exec_map)
    audit_config(
        "config.executor.save", "executor", exec_id, before=before, after=data,
        summary=f"saved executor {exec_id}",
    )
    return jsonify({"status": "saved"})


@app.route("/admin/executors/<exec_id>", methods=["DELETE"])
@require_agent_apikey
@require_admin
def admin_delete_executor(exec_id: str):
    with _locked(EXECUTORS_JSON):
        exec_map = _load_executors()
        if exec_id not in exec_map:
            return jsonify({"error": "not found"}), 404
        before = exec_map.pop(exec_id)
        _save_executors(exec_map)
    audit_config(
        "config.executor.delete", "executor", exec_id, before=before, after=None,
        summary=f"deleted executor {exec_id}",
    )
    return jsonify({"status": "deleted"})


# ── Notifications CRUD ──

NOTIFY_SCHEMA = {
    "fields": [
        {"key": "id", "label": "ID", "type": "string"},
        {"key": "title", "label": "Title", "type": "string", "default": ""},
        {"key": "description", "label": "Description", "type": "string", "default": ""},
        {"key": "enabled", "label": "Enabled", "type": "boolean", "default": True},
        {"key": "type", "label": "Type", "type": "select", "options": ["email", "web_push", "ntfy", "twilio_call"]},
        {"key": "to", "label": "Recipient", "type": "string"},
        {"key": "from", "label": "Sender", "type": "string"},
        {"key": "server", "label": "SMTP Server", "type": "string"},
        {"key": "port", "label": "Port", "type": "number", "default": 587},
        {"key": "user", "label": "SMTP User", "type": "string"},
        {"key": "password", "label": "Password (or env NOTIFY_EMAIL_PASSWORD)", "type": "string", "optional": True},
        {"key": "use_tls", "label": "Use TLS", "type": "boolean", "default": True},
        {"key": "vapid_public_key", "label": "VAPID Public Key", "type": "string", "optional": True},
        {"key": "vapid_private_key", "label": "VAPID Private Key", "type": "string", "optional": True},
        {"key": "vapid_subject", "label": "VAPID Subject (mailto:...)", "type": "string", "default": "mailto:admin@localhost", "optional": True},
        {"key": "ntfy_url", "label": "ntfy Server URL", "type": "string", "default": "https://ntfy.sh", "optional": True},
        {"key": "ntfy_topic", "label": "ntfy Topic", "type": "string", "optional": True},
        {"key": "ntfy_access_token", "label": "ntfy Access Token", "type": "string", "optional": True},
        {"key": "twilio_account_sid", "label": "Twilio Account SID", "type": "string", "optional": True},
        {"key": "twilio_auth_token", "label": "Twilio Auth Token", "type": "string", "optional": True},
        {"key": "twilio_call_from", "label": "Call From Number", "type": "string", "optional": True},
        {"key": "twilio_call_to", "label": "Call To Number", "type": "string", "optional": True},
    ],
}


def _load_notify() -> dict:
    if os.path.exists(NOTIFY_JSON):
        try:
            with open(NOTIFY_JSON, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s — returning empty notifications", NOTIFY_JSON, e)
            return {}
    notify_map = {}
    _save_notify(notify_map)
    return notify_map


def _save_notify(notify_map: dict) -> None:
    _atomic_write_json(NOTIFY_JSON, notify_map)


@app.route("/admin/notifications", methods=["GET"])
@require_agent_apikey
def admin_list_notify():
    return jsonify(_load_notify())


@app.route("/admin/notifications/schema", methods=["GET"])
@require_agent_apikey
def admin_notify_schema():
    return jsonify(NOTIFY_SCHEMA)


@app.route("/admin/notifications/<notify_id>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_save_notify(notify_id: str):
    data = request.get_json(silent=True) or {}
    if data.get("id") and data["id"] != notify_id:
        return jsonify({"error": "cannot change ID of existing entity"}), 400
    data["id"] = notify_id
    with _locked(NOTIFY_JSON):
        notify_map = _load_notify()
        before = notify_map.get(notify_id)
        notify_map[notify_id] = data
        _save_notify(notify_map)
    audit_config(
        "config.notification.save", "notification", notify_id,
        before=before, after=data, summary=f"saved notification {notify_id}",
    )
    return jsonify({"status": "saved"})


@app.route("/admin/notifications/<notify_id>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_notify(notify_id: str):
    with _locked(NOTIFY_JSON):
        notify_map = _load_notify()
        if notify_id not in notify_map:
            return jsonify({"error": "not found"}), 404
        before = notify_map.pop(notify_id)
        _save_notify(notify_map)
    audit_config(
        "config.notification.delete", "notification", notify_id,
        before=before, after=None, summary=f"deleted notification {notify_id}",
    )
    return jsonify({"status": "deleted"})


@app.route("/admin/notifications/test", methods=["POST"])
@require_agent_apikey
@require_frontend_user
def admin_test_notify():
    """Send a test notification."""
    data = request.get_json(silent=True) or {}
    target_type = data.get("type")
    if target_type == "email":
        from notifications import send_email_notification
        subject = f"[pymon] Test notification from {data.get('id', 'unknown')}"
        body = "This is a test notification from pymon.\n\nIf you receive this, your email config works."
        try:
            send_email_notification(data, subject, body)
            return jsonify({"status": "test sent"})
        except Exception as e:
            logger.exception("notification test failed")
            return jsonify({"error": _notification_test_error(e)}), 500

    elif target_type == "web_push":
        from services.web_push import send_push_notification
        try:
            send_push_notification(
                "[pymon] Test",
                "Web Push test notification from pymon",
                tag="pymon-test",
                private_key=data.get("vapid_private_key") or None,
                public_key=data.get("vapid_public_key") or None,
                subject=data.get("vapid_subject") or None,
            )
            return jsonify({"status": "test sent"})
        except Exception as e:
            logger.exception("notification test failed")
            return jsonify({"error": _notification_test_error(e)}), 500

    elif target_type == "ntfy":
        import urllib.request as _urllib_request
        ntfy_url = (data.get("ntfy_url") or "https://ntfy.sh").rstrip("/")
        ntfy_host = urllib.parse.urlparse(ntfy_url).hostname or ""
        if not _validate_ntfy_url(ntfy_url) or not _ntfy_host_is_public(ntfy_host):
            return jsonify({"error": "invalid or disallowed ntfy_url"}), 400
        topic = data.get("ntfy_topic")
        if not topic:
            return jsonify({"error": "ntfy_topic required"}), 400
        token = data.get("ntfy_access_token") or None
        import json
        payload = json.dumps({
            "topic": topic,
            "title": "[pymon] Test",
            "message": "Test notification from pymon",
            "tags": ["test"],
        }).encode()
        req = _urllib_request.Request(
            ntfy_url, data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        class _NoRedirect(_urllib_request.HTTPRedirectHandler):
            """Ein Redirect koennte sonst an der Host-Pruefung vorbeifuehren."""

            def redirect_request(self, *args, **kwargs):
                return None

        try:
            opener = _urllib_request.build_opener(_NoRedirect)
            with opener.open(req, timeout=10) as resp:
                resp.read()
            return jsonify({"status": "test sent"})
        except Exception as e:
            logger.exception("notification test failed")
            return jsonify({"error": _notification_test_error(e)}), 500

    elif target_type == "twilio_call":
        try:
            from twilio.rest import Client
        except ImportError:
            return jsonify({"error": "twilio package not installed"}), 500
        sid = data.get("twilio_account_sid")
        token = data.get("twilio_auth_token")
        call_from = data.get("twilio_call_from")
        call_to = data.get("twilio_call_to")
        if not all([sid, token, call_from, call_to]):
            return jsonify({"error": "twilio_account_sid, twilio_auth_token, twilio_call_from, twilio_call_to required"}), 400
        try:
            client = Client(sid, token)
            client.calls.create(
                twiml="<Response><Say>This is a test call from pymon.</Say></Response>",
                to=call_to,
                from_=call_from,
            )
            return jsonify({"status": "test sent"})
        except Exception as e:
            logger.exception("notification test failed")
            return jsonify({"error": _notification_test_error(e)}), 500

    return jsonify({"error": f"unknown type: {target_type}"}), 400


# ── Plugin Management ──

PLUGIN_META_JSON = os.path.join(CONF_DIR, "plugins.json")


def _load_plugin_meta() -> dict:
    if os.path.exists(PLUGIN_META_JSON):
        with open(PLUGIN_META_JSON, encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_plugin_meta(meta: dict) -> None:
    with open(PLUGIN_META_JSON, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)


@app.route("/admin/plugins", methods=["GET"])
@require_agent_apikey
def admin_list_plugins():
    """List all available plugins with metadata."""
    plugins = []
    if not os.path.exists(PLUGIN_DIR):
        return jsonify([])
    for fname in sorted(os.listdir(PLUGIN_DIR)):
        if not fname.endswith(".py") or fname.startswith("_"):
            continue
        name = fname[:-3]
        fpath = os.path.join(PLUGIN_DIR, fname)
        try:
            size = os.path.getsize(fpath)
            with open(fpath, encoding="utf-8") as f:
                first_line = f.readline().strip()
            desc = ""
            # Extract description from docstring or shebang
            if first_line.startswith("#!"):
                with open(fpath, encoding="utf-8") as f:
                    f.readline()
                    second = f.readline().strip()
                    if second.startswith('"""') or second.startswith("'''"):
                        desc = second.strip('"\' ')
            elif first_line.startswith('"""') or first_line.startswith("'''"):
                desc = first_line.strip('"\' ')
            schema = _get_plugin_schema(name) or DEFAULT_SCHEMA
            meta = _load_plugin_meta()
            pm = meta.get(name, {})
            plugins.append({
                "name": name,
                "label": pm.get("label") or schema.get("label", name),
                "description": pm.get("description") or schema.get("description", desc),
                "size": size,
                "enabled": pm.get("enabled", True),
            })
        except Exception:
            plugins.append({"name": name, "label": name, "description": "", "size": 0})
    return jsonify(plugins)


@app.route("/admin/plugins/template", methods=["GET"])
@require_agent_apikey
@require_admin
def admin_plugin_template():
    """Return the plugin template source code."""
    tpath = os.path.join(PLUGIN_DIR, "_template.py")
    if not os.path.exists(tpath):
        return jsonify({"error": "template not found"}), 404
    with open(tpath, encoding="utf-8") as f:
        return f.read(), 200, {"Content-Type": "text/plain"}


@app.route("/admin/plugins/<name>/source", methods=["GET"])
@require_agent_apikey
@require_admin
def admin_get_plugin_source(name: str):
    """Get plugin source code."""
    fpath = _safe_plugin_path(name)
    if fpath is None:
        return jsonify({"error": "invalid plugin name"}), 400
    if not fpath.exists():
        return jsonify({"error": "not found"}), 404
    with open(fpath, encoding="utf-8") as f:
        return f.read(), 200, {"Content-Type": "text/plain"}


@app.route("/admin/plugins/<name>/source", methods=["PUT"])
@require_agent_apikey
@require_admin
def admin_save_plugin_source(name: str):
    """Update plugin source code."""
    fpath = _safe_plugin_path(name)
    if fpath is None:
        return jsonify({"error": "invalid plugin name"}), 400
    data = request.get_data(as_text=True)
    if not data:
        return jsonify({"error": "empty source"}), 400
    try:
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(data)
    except OSError as e:
        logger.error("Error writing plugin source for '%s': %s", name, e)
        return jsonify({"error": "could not save plugin source"}), 500
    record_audit(
        "config.plugin.source", "plugin", name,
        summary=f"saved source for plugin {name}",
        details={"bytes": len(data.encode("utf-8"))},
    )
    return jsonify({"status": "saved"}), 200


@app.route("/admin/plugins/<name>", methods=["DELETE"])
@require_agent_apikey
@require_admin
def admin_delete_plugin(name: str):
    """Delete a plugin file."""
    fpath = _safe_plugin_path(name)
    if fpath is None:
        return jsonify({"error": "invalid plugin name"}), 400
    if not fpath.exists():
        return jsonify({"error": "not found"}), 404
    os.remove(fpath)
    record_audit(
        "config.plugin.delete", "plugin", name,
        summary=f"deleted plugin {name}",
    )
    return jsonify({"status": "deleted"}), 200


@app.route("/admin/plugins/<name>/enabled", methods=["PUT"])
@require_agent_apikey
@require_admin
def admin_toggle_plugin(name: str):
    """Toggle plugin enabled state."""
    data = request.get_json(silent=True) or {}
    enabled = data.get("enabled", True)
    meta = _load_plugin_meta()
    before = dict(meta.get(name) or {})
    meta[name] = {"enabled": enabled}
    _save_plugin_meta(meta)
    audit_config(
        "config.plugin.enabled", "plugin", name,
        before=before, after=meta[name],
        summary=f"set plugin {name} enabled={enabled}",
    )
    return jsonify({"status": "updated", "enabled": enabled})


@app.route("/admin/plugins/<name>/meta", methods=["PUT"])
@require_agent_apikey
@require_admin
def admin_save_plugin_meta(name: str):
    """Save plugin metadata (label, description)."""
    data = request.get_json(silent=True) or {}
    meta = _load_plugin_meta()
    before = dict(meta.get(name) or {})
    entry = meta.setdefault(name, {})
    if "label" in data:
        entry["label"] = data["label"]
    if "description" in data:
        entry["description"] = data["description"]
    _save_plugin_meta(meta)
    audit_config(
        "config.plugin.meta", "plugin", name,
        before=before, after=entry,
        summary=f"updated metadata for plugin {name}",
    )
    return jsonify({"status": "updated"})


@app.route("/admin/plugins/check", methods=["POST"])
@require_agent_apikey
@require_admin
def admin_check_plugin():
    """Check Python source for syntax errors and optionally run ruff."""
    data = request.get_data(as_text=True)
    if not data:
        return jsonify({"error": "empty source"}), 400

    errors = []
    # 1. compile check
    try:
        compile(data, "<plugin>", "exec")
    except SyntaxError as e:
        errors.append({"type": "syntax", "line": e.lineno, "msg": e.msg})

    # 2. ruff check (if available)
    import os
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        tmp = f.name
    try:
        result = subprocess.run(
            ["ruff", "check", "--select", "E,F", "--output-format", "json", tmp],
            capture_output=True, text=True, timeout=10,
        )
        if result.stdout:
            import json as _json
            for issue in _json.loads(result.stdout):
                errors.append({
                    "type": "ruff",
                    "line": issue.get("location", {}).get("row"),
                    "msg": f"{issue.get('code', '?')} {issue.get('message', '')}",
                })
    except FileNotFoundError:
        pass  # ruff not installed
    except Exception:
        pass
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

    return jsonify({"ok": len(errors) == 0, "errors": errors})


# ── Schema Helpers ──

def _validate_against_schema(data: dict, schema: dict) -> dict:
    """Strip unknown fields and apply defaults from schema."""
    result = {}
    for field in schema.get("fields", []):
        key = field["key"]
        if key in data:
            result[key] = data[key]
        elif "default" in field:
            # For array types, copy default to avoid mutation
            default = field["default"]
            if isinstance(default, list):
                result[key] = list(default)
            else:
                result[key] = default
    return result


# ── Blackouts CRUD ──

def _load_blackouts() -> dict:
    if not os.path.exists(BLACKOUTS_JSON):
        return {}
    try:
        with open(BLACKOUTS_JSON, encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        logger.error("Corrupt config file %s: %s — returning empty blackouts", BLACKOUTS_JSON, e)
        return {}


def _save_blackouts(data: dict) -> None:
    _atomic_write_json(BLACKOUTS_JSON, data)


BLACKOUT_SCHEMA = {
    "fields": [
        {"key": "id", "label": "ID", "type": "string"},
        {"key": "enabled", "label": "Enabled", "type": "boolean", "default": True},
        {"key": "title", "label": "Title", "type": "string", "default": ""},
        {"key": "description", "label": "Description", "type": "string", "default": ""},
        {"key": "weekdays", "label": "Weekdays", "type": "weekdays", "default": []},
        {"key": "start_time", "label": "Start time", "type": "string", "default": "00:00"},
        {"key": "end_time", "label": "End time", "type": "string", "default": "23:59"},
        {"key": "target_rules", "label": "Target rules", "type": "targets", "default": []},
        {"key": "target_agents", "label": "Target agents", "type": "targets", "default": []},
        {"key": "target_groups", "label": "Target groups", "type": "targets", "default": []},
        {"key": "mode", "label": "Blackout mode", "type": "select", "options": ["no_alarms", "no_notifications"], "default": "no_alarms"},
    ],
}


@app.route("/admin/blackouts", methods=["GET"])
@require_agent_apikey
def admin_list_blackouts():
    return jsonify(_load_blackouts())


@app.route("/admin/blackouts/schema", methods=["GET"])
@require_agent_apikey
def admin_blackout_schema():
    return jsonify(BLACKOUT_SCHEMA)


@app.route("/admin/blackouts/<blackout_id>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_save_blackout(blackout_id: str):
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "no data"}), 400
    if data.get("id") and data["id"] != blackout_id:
        return jsonify({"error": "cannot change ID of existing entity"}), 400
    item = _validate_against_schema(data, BLACKOUT_SCHEMA)
    item["id"] = blackout_id
    with _locked(BLACKOUTS_JSON):
        blackouts = _load_blackouts()
        before = blackouts.get(blackout_id)
        blackouts[blackout_id] = item
        _save_blackouts(blackouts)
    audit_config(
        "config.blackout.save", "blackout", blackout_id,
        before=before, after=item, summary=f"saved blackout {blackout_id}",
    )
    return jsonify({"status": "saved", "id": blackout_id})


@app.route("/admin/blackouts/<blackout_id>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_blackout(blackout_id: str):
    with _locked(BLACKOUTS_JSON):
        blackouts = _load_blackouts()
        before = blackouts.pop(blackout_id, None)
        if before is not None:
            _save_blackouts(blackouts)
    if before is not None:
        audit_config(
            "config.blackout.delete", "blackout", blackout_id,
            before=before, after=None, summary=f"deleted blackout {blackout_id}",
        )
    return jsonify({"status": "deleted"})


# ── Variables CRUD ──

_variables_lock = threading.Lock()
_VARNAME_RE = re.compile(r'^\$[A-Z0-9_]+$')


def _load_variables() -> dict:
    if os.path.exists(VARIABLES_JSON):
        try:
            with open(VARIABLES_JSON, encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s", VARIABLES_JSON, e)
            return {}
    return {}


def _save_variables(data: dict) -> None:
    _atomic_write_json(VARIABLES_JSON, data)


@app.route("/admin/variables", methods=["GET"])
@require_agent_apikey
def admin_list_variables():
    return jsonify(_load_variables())


@app.route("/admin/variables/<var_id>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_save_variable(var_id: str):
    data = request.get_json(silent=True) or {}
    name = data.get("name", "").strip().upper()
    if not _VARNAME_RE.match(name):
        return jsonify({"error": "name must match $[A-Z0-9_]+ (e.g. $CPU_THRESHOLD)"}), 400

    data["id"] = var_id
    data["name"] = name

    with _variables_lock:
        variables = _load_variables()
        # Enforce unique name (ignore own entry)
        for vid, v in variables.items():
            if v.get("name") == name and vid != var_id:
                return jsonify({"error": f"variable name {name} already exists"}), 409
        before = variables.get(var_id)
        variables[var_id] = data
        _save_variables(variables)
    audit_config(
        "config.variable.save", "variable", var_id,
        before=before, after=data, summary=f"saved variable {name}",
    )
    return jsonify({"status": "saved", "variable": data})


@app.route("/admin/variables/<var_id>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_variable(var_id: str):
    with _variables_lock:
        variables = _load_variables()
        if var_id not in variables:
            return jsonify({"error": "not found"}), 404
        before = variables.pop(var_id)
        _save_variables(variables)
    audit_config(
        "config.variable.delete", "variable", var_id,
        before=before, after=None, summary=f"deleted variable {var_id}",
    )
    return jsonify({"status": "deleted"})


# ── Dashboards CRUD ──

DASHBOARDS_JSON = os.path.join(CONF_DIR, "dashboards.json")
_dashboards_lock = threading.Lock()
_PANEL_TYPES = {"chart", "table", "stats", "last"}
_TIME_RANGES = {"1h", "6h", "12h", "1d", "1w"}


def _load_dashboards() -> dict:
    if os.path.exists(DASHBOARDS_JSON):
        try:
            with open(DASHBOARDS_JSON, encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s", DASHBOARDS_JSON, e)
            return {}
    return {}


def _save_dashboards(data: dict) -> None:
    _atomic_write_json(DASHBOARDS_JSON, data)


def _normalize_dashboard(data: dict) -> dict | None:
    """Validate and normalize a dashboard payload."""
    name = str(data.get("name", "")).strip()
    if not name:
        return None
    timerange = data.get("timerange", "1h")
    if timerange not in _TIME_RANGES:
        timerange = "1h"
    try:
        columns = int(data.get("columns", 2))
    except (TypeError, ValueError):
        columns = 2
    if columns not in (1, 2):
        columns = 2
    panels = []
    for raw in data.get("panels", []) or []:
        if not isinstance(raw, dict):
            continue
        ptype = raw.get("type", "chart")
        if ptype not in _PANEL_TYPES:
            ptype = "chart"
        agentid = raw.get("agentid") or []
        if not isinstance(agentid, list):
            agentid = []
        panels.append({
            "id": str(raw.get("id") or ""),
            "type": ptype,
            "title": str(raw.get("title") or ""),
            "comment": str(raw.get("comment") or ""),
            "group": str(raw.get("group") or ""),
            "agentid": [str(a) for a in agentid],
            "pluginid": str(raw.get("pluginid") or ""),
            "metric": str(raw.get("metric") or ""),
        })
    return {
        "id": str(data.get("id") or ""),
        "name": name,
        "timerange": timerange,
        "columns": columns,
        "panels": panels,
    }


@app.route("/admin/dashboards", methods=["GET"])
@require_agent_apikey
def admin_list_dashboards():
    return jsonify(_load_dashboards())


@app.route("/admin/dashboards/<dash_id>", methods=["PUT"])
@require_agent_apikey
@require_frontend_user
def admin_save_dashboard(dash_id: str):
    data = request.get_json(silent=True) or {}
    normalized = _normalize_dashboard(data)
    if normalized is None:
        return jsonify({"error": "dashboard name is required"}), 400
    normalized["id"] = dash_id
    with _dashboards_lock:
        dashboards = _load_dashboards()
        before = dashboards.get(dash_id)
        dashboards[dash_id] = normalized
        _save_dashboards(dashboards)
    audit_config(
        "config.dashboard.save", "dashboard", dash_id,
        before=before, after=normalized,
        summary=f"saved dashboard {normalized.get('name') or dash_id}",
    )
    return jsonify({"status": "saved", "dashboard": normalized})


@app.route("/admin/dashboards/<dash_id>", methods=["DELETE"])
@require_agent_apikey
@require_frontend_user
def admin_delete_dashboard(dash_id: str):
    with _dashboards_lock:
        dashboards = _load_dashboards()
        if dash_id not in dashboards:
            return jsonify({"error": "not found"}), 404
        before = dashboards.pop(dash_id)
        _save_dashboards(dashboards)
    audit_config(
        "config.dashboard.delete", "dashboard", dash_id,
        before=before, after=None, summary=f"deleted dashboard {dash_id}",
    )
    return jsonify({"status": "deleted"})


# ── Cron Tasks CRUD ──

CRON_TASKS_JSON = os.path.join(CONF_DIR, "cron_tasks.json")
# cron_scheduler.py writes the same file (it marks served slots), so both
# sides share one lock — two locks would let a save and a serve overwrite
# each other.
_cron_tasks_lock = cron_scheduler.task_config_lock()
_TASK_ID_RE = re.compile(r"^t[a-zA-Z0-9_-]{0,63}$")


def _load_cron_tasks() -> dict:
    if os.path.exists(CRON_TASKS_JSON):
        try:
            with open(CRON_TASKS_JSON, encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except json.JSONDecodeError as e:
            logger.error("Corrupt config file %s: %s", CRON_TASKS_JSON, e)
            return {}
    return {}


def _save_cron_tasks(data: dict) -> None:
    _atomic_write_json(CRON_TASKS_JSON, data)


@app.route("/admin/cron-tasks", methods=["GET"])
@require_agent_apikey
@require_admin
def admin_list_cron_tasks():
    return jsonify(_load_cron_tasks())


@app.route("/admin/cron-tasks/<task_id>", methods=["PUT"])
@require_agent_apikey
@require_admin
def admin_save_cron_task(task_id: str):
    data = request.get_json(silent=True) or {}
    if not _TASK_ID_RE.match(task_id):
        return jsonify({"error": "task id must start with 't' followed by letters, digits, _ or -"}), 400

    schedule = str(data.get("schedule", "")).strip()
    if cron_scheduler.parse_schedule(schedule) is None:
        return jsonify({"error": "schedule must be 5 cron fields: minute hour dom month dow"}), 400

    executor_id = str(data.get("executor_id", "")).strip()
    executors = _load_executors()
    executor = executors.get(executor_id)
    if not executor:
        return jsonify({"error": "referenced executor does not exist"}), 400
    if executor.get("execution_target", "server") != "agent":
        return jsonify({"error": "executor must be an agent-side executor (execute on = agent)"}), 400

    agents = data.get("agents") or []
    if not isinstance(agents, list):
        agents = []
    agents_mode = str(data.get("agents_mode", "exclude"))
    if agents_mode not in ("include", "exclude"):
        return jsonify({"error": "agents_mode must be 'include' or 'exclude'"}), 400

    task = {
        "id": task_id,
        "title": str(data.get("title") or task_id),
        "description": str(data.get("description") or ""),
        "enabled": bool(data.get("enabled", True)),
        "agents_mode": agents_mode,
        "agents": [str(a) for a in agents],
        "schedule": schedule,
        "executor_id": executor_id,
    }
    with _cron_tasks_lock:
        tasks = _load_cron_tasks()
        before = tasks.get(task_id)
        # Runtime bookkeeping belongs to the scheduler, not to this form:
        # dropping it here would let a slot that was already served run
        # again (duplicate run inside the catch-up window).
        if isinstance(before, dict):
            for carried in ("last_due_at", "last_served"):
                if carried in before:
                    task[carried] = before[carried]
        tasks[task_id] = task
        _save_cron_tasks(tasks)
    audit_config(
        "config.cron.save", "cron_task", task_id,
        before=before, after=task,
        summary=f"saved cron task {task.get('title') or task_id}",
    )
    return jsonify({"status": "saved", "task": task})


@app.route("/admin/cron-tasks/<task_id>", methods=["DELETE"])
@require_agent_apikey
@require_admin
def admin_delete_cron_task(task_id: str):
    with _cron_tasks_lock:
        tasks = _load_cron_tasks()
        if task_id not in tasks:
            return jsonify({"error": "not found"}), 404
        before = tasks.pop(task_id)
        _save_cron_tasks(tasks)
    audit_config(
        "config.cron.delete", "cron_task", task_id,
        before=before, after=None, summary=f"deleted cron task {task_id}",
    )
    return jsonify({"status": "deleted"})
