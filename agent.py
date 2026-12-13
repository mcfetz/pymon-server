"""pymon-agent -- Thin metric agent with subprocess plugin execution.

Each plugin is a standalone script invoked as a subprocess.
Contract:
  - Plugin reads config (JSON object) from stdin, one line
  - Plugin writes metrics (JSON object) to stdout, one line
  - Plugin exits 0 on success, non-zero on error (stderr for diagnostics)
  - Agent enforces a timeout (default 30s) per plugin run
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from hashlib import sha256
from typing import Optional

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

PLUGINS_DIR = "plugins"
POLL_INTERVAL = 5
PLUGIN_REFRESH_INTERVAL = 30
PLUGIN_TIMEOUT = 30
VERSION_CHECK_INTERVAL = 300
CONFIG_FILE = "agent.json"
HTTP_TIMEOUT = (5, 15)
WATCHDOG_STALL = 120

SYSTEMD_SYSTEM_DIR = "/etc/systemd/system"


def _load_config() -> dict:
    try:
        with open(os.path.join(os.path.dirname(__file__), CONFIG_FILE)) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _service_name(agentid: str) -> str:
    return f"pymon-agent-{agentid}.service"


def _install_service(agentid: str) -> None:
    """Install agent as a system-wide systemd service.
    Credentials are read from agent.json in WorkingDirectory at runtime.
    """
    python_exe   = sys.executable
    agent_script = os.path.abspath(__file__)
    agent_dir    = os.path.dirname(agent_script)
    svc_name     = _service_name(agentid)

    unit = (
        "[Unit]\n"
        f"Description=pymon agent -- {agentid}\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={agent_dir}\n"
        f"ExecStart={python_exe} {agent_script}\n"
        "Restart=always\n"
        "RestartSec=10\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )

    os.makedirs(SYSTEMD_SYSTEM_DIR, exist_ok=True)
    svc_path = os.path.join(SYSTEMD_SYSTEM_DIR, svc_name)
    with open(svc_path, "w") as f:
        f.write(unit)
    print(f"Written:  {svc_path}")

    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", svc_name], check=True)
    subprocess.run(["systemctl", "start",  svc_name], check=True)

    print(f"Service   {svc_name} installed and started.")
    print(f"Status:   systemctl status {svc_name}")
    print(f"Logs:     journalctl -u {svc_name} -f")


def _uninstall_service(agentid: str) -> None:
    """Stop, disable and remove the system-wide systemd service."""
    svc_name = _service_name(agentid)
    svc_path = os.path.join(SYSTEMD_SYSTEM_DIR, svc_name)

    subprocess.run(["systemctl", "stop",    svc_name], check=False)
    subprocess.run(["systemctl", "disable", svc_name], check=False)

    if os.path.exists(svc_path):
        os.remove(svc_path)
        print(f"Removed:  {svc_path}")
    else:
        print(f"Not found: {svc_path} (already removed?)")

    subprocess.run(["systemctl", "daemon-reload"], check=False)
    print(f"Service   {svc_name} uninstalled.")


cfg_file = _load_config()

parser = argparse.ArgumentParser(description="pymon Agent")
parser.add_argument("--server",    default=cfg_file.get("server"),  help="Server URL")
parser.add_argument("--agentid",   default=cfg_file.get("agentid"), help="Agent ID")
parser.add_argument("--api-key",   default=cfg_file.get("api_key"), type=str, help="API key for server auth")
parser.add_argument("--install",   action="store_true", help="Install as system-wide systemd service and exit")
parser.add_argument("--uninstall", action="store_true", help="Remove system-wide systemd service and exit")
parser.add_argument("--no-self-update", action="store_true",
                    help="Disable automatic self-update (overrides config)")
args = parser.parse_args()

self_update_enabled = not args.no_self_update and bool(cfg_file.get("self_update", True))

if args.install:
    if not args.agentid:
        print("ERROR: --agentid is required for --install")
        sys.exit(1)
    _install_service(args.agentid)
    sys.exit(0)

if args.uninstall:
    if not args.agentid:
        print("ERROR: --agentid is required for --uninstall")
        sys.exit(1)
    _uninstall_service(args.agentid)
    sys.exit(0)

if not args.server or not args.agentid or not args.api_key:
    print("ERROR: server, agentid, and api-key are required (pass as args or in agent.json)")
    sys.exit(1)


def _build_headers(extra: Optional[dict] = None) -> dict:
    base = {"agentid": args.agentid, "x-api-key": args.api_key}
    if extra:
        base.update(extra)
    return base


# ---------------------------------------------------------------------------
# Plugin file helpers
# ---------------------------------------------------------------------------

def plugin_path(name: str) -> str:
    return os.path.join(PLUGINS_DIR, f"{name}.py")


def plugin_hash(name: str) -> Optional[str]:
    try:
        with open(plugin_path(name), "rb") as f:
            return sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return None


def fetch_plugin_list() -> Optional[list[str]]:
    try:
        resp = requests.get(f"{args.server}/plugins", headers=_build_headers(), timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        plugins = resp.json()
        if not isinstance(plugins, list):
            raise ValueError("plugin list response is not an array")
        return plugins
    except Exception as e:
        logging.error("Error fetching plugin list: %s", e)
        return None


def download_plugin(plugin: str) -> bool:
    try:
        resp = requests.get(f"{args.server}/plugins/{plugin}", headers=_build_headers(), timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        os.makedirs(PLUGINS_DIR, exist_ok=True)
        with open(plugin_path(plugin), "wb") as f:
            f.write(resp.content)
        logging.info("Plugin '%s' downloaded", plugin)
        return True
    except Exception as e:
        logging.error("Error downloading plugin '%s': %s", plugin, e)
        return False


def fetch_plugin_hash(plugin: str) -> Optional[str]:
    try:
        resp = requests.get(f"{args.server}/plugins/{plugin}/version", headers=_build_headers(), timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        plugin_hash_value = resp.json().get("hash")
        return plugin_hash_value if isinstance(plugin_hash_value, str) else None
    except Exception as e:
        logging.warning("Error fetching version for '%s': %s", plugin, e)
        return None


def fetch_plugin_config(plugin: str) -> Optional[dict]:
    try:
        resp = requests.get(f"{args.server}/plugins/{plugin}/config", headers=_build_headers(), timeout=HTTP_TIMEOUT)
        if resp.status_code == 403:
            logging.info("No active config for '%s'; skipping run", plugin)
            return None
        resp.raise_for_status()
        config = resp.json()
        if not isinstance(config, dict):
            raise ValueError("plugin config response is not an object")
        return config
    except Exception as e:
        logging.warning("Error fetching config for '%s': %s", plugin, e)
        return None


def sync_plugins(plugins: list[str]) -> bool:
    """Synchronize assigned plugins without stopping on an empty assignment."""
    fresh = fetch_plugin_list()
    if fresh is None:
        return False

    fresh = [plugin for plugin in fresh if plugin != "plugin_base"]
    active = []
    for plugin in fresh:
        remote_hash = fetch_plugin_hash(plugin)
        if remote_hash is not None:
            if plugin_hash(plugin) != remote_hash and not download_plugin(plugin):
                continue
        elif plugin_hash(plugin) is None and not download_plugin(plugin):
            continue
        active.append(plugin)

    previous = set(plugins)
    plugins[:] = active
    if previous != set(active):
        if active:
            logging.info("Assigned plugins: %s", active)
        else:
            logging.info("No plugins assigned; retrying in %ss", PLUGIN_REFRESH_INTERVAL)
    return True


# ---------------------------------------------------------------------------
# Plugin execution (subprocess model)
# ---------------------------------------------------------------------------

ERR_OK = 0
ERR_EXIT = 1
ERR_TIMEOUT = 2
ERR_NO_OUTPUT = 3
ERR_INVALID_JSON = 4
ERR_NOT_FOUND = 5
ERR_NO_INTERPRETER = 6


def run_plugin(plugin: str, config: dict) -> tuple[Optional[dict], float, int]:
    """Run a plugin and return (metrics, runtime_seconds, error_code)."""
    path = plugin_path(plugin)
    if not os.path.exists(path):
        logging.error("Plugin file not found: %s", path)
        return None, 0.0, ERR_NOT_FOUND

    start = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, path],
            input=json.dumps(config or {}),
            capture_output=True, text=True,
            timeout=PLUGIN_TIMEOUT,
        )
    except FileNotFoundError:
        logging.error("Python interpreter not found for plugin '%s'", plugin)
        return None, time.time() - start, ERR_NO_INTERPRETER
    except subprocess.TimeoutExpired:
        logging.warning("Plugin '%s' timed out after %ss; continuing", plugin, PLUGIN_TIMEOUT)
        return None, time.time() - start, ERR_TIMEOUT

    runtime = time.time() - start

    output = proc.stdout.strip()

    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        if stderr:
            logging.warning("Plugin '%s' stderr: %s", plugin, stderr)
        # A plugin may exit non-zero *after* printing a metric payload (for
        # example a failed scrape that still reports scrape_success/error).
        # Keep that payload so dashboards and rules stay informed, while
        # ERR_EXIT still flags the failed run through `agent:error`.
        if output:
            try:
                return json.loads(output), runtime, ERR_EXIT
            except json.JSONDecodeError:
                pass
        return None, runtime, ERR_EXIT

    if not output:
        return None, runtime, ERR_NO_OUTPUT

    try:
        return json.loads(output), runtime, ERR_OK
    except json.JSONDecodeError as e:
        logging.error("Plugin '%s' returned invalid JSON: %s", plugin, e)
        return None, runtime, ERR_INVALID_JSON


# ---------------------------------------------------------------------------
# Agent lifecycle
# ---------------------------------------------------------------------------

def agent_hash() -> str:
    """SHA256 of the running agent script, used as a version identifier."""
    try:
        with open(__file__, "rb") as f:
            return sha256(f.read()).hexdigest()
    except OSError:
        return ""


def send_status(status: str):
    try:
        requests.post(
            f"{args.server}/agents/status",
            json={"status": status, "version": agent_hash()},
            headers=_build_headers(),
            timeout=10,
        )
    except Exception as e:
        logging.error("Error sending status '%s': %s", status, e)


def _run_agent_executors(response_data: object) -> None:
    if not isinstance(response_data, dict):
        logging.warning("POST /metrics returned an unexpected response shape")
        return

    executors = response_data.get("executors", [])
    if not isinstance(executors, list):
        logging.warning("POST /metrics returned an invalid executors field")
        return

    for executor in executors:
        if not isinstance(executor, dict):
            logging.warning("Ignoring malformed agent-side executor: %r", executor)
            continue

        command = executor.get("command")
        executor_id = executor.get("id", "")
        if not isinstance(command, str) or not command:
            logging.warning("Skipping agent-side executor '%s': missing command", executor_id)
            continue

        timeout = executor.get("timeout", 60)
        try:
            timeout = int(timeout) if timeout else 60
        except (TypeError, ValueError):
            timeout = 60
        if timeout < 1:
            timeout = 60

        logging.info("Running agent-side executor '%s': %s (timeout %ss)", executor_id, command, timeout)
        try:
            subprocess.run(command, shell=True, check=False, timeout=timeout)
        except subprocess.TimeoutExpired:
            logging.error("Executor '%s' timed out", executor_id)
        except (OSError, subprocess.SubprocessError) as e:
            logging.error("Executor '%s' failed: %s", executor_id, e)
        else:
            logging.info("Executor '%s' finished", executor_id)


POST_TIMEOUT = 15

# A POST /metrics that never lands (server down, DNS outage, OOM) used to be
# logged and dropped — a silent metric gap. Payloads that fail now go into a
# bounded outbox and are replayed oldest-first once the server answers again.
# Both bounds are deliberate: a long outage must not grow the agent's memory.
POST_OUTBOX_MAX = 60
POST_OUTBOX_FLUSH_MAX = 5

# Consecutive failed POST attempts since the last success. Reported as the
# `agent:post_fail_streak` metric, so a server outage becomes visible (and can
# raise an alarm) the moment the agent reaches the server again — the server's
# own no-data monitor cannot see it, because recovery refreshes every
# last-received timestamp within seconds.
_post_fail_streak = 0
_post_outbox: deque = deque(maxlen=POST_OUTBOX_MAX)


def _send_payload(payload: dict) -> tuple[bool, object]:
    """POST one payload to the server. Returns (ok, parsed_body_or_None)."""
    try:
        resp = requests.post(
            f"{args.server}/metrics",
            json=payload,
            headers=_build_headers(),
            timeout=POST_TIMEOUT,
        )
    except Exception as e:
        logging.warning("POST /metrics failed for '%s': %s", payload.get("pluginid"), e)
        return False, None
    if not resp.ok:
        logging.warning(
            "POST /metrics returned %s for '%s'",
            resp.status_code,
            payload.get("pluginid"),
        )
        return False, None
    try:
        return True, resp.json()
    except ValueError as e:
        logging.warning(
            "POST /metrics returned invalid JSON for '%s': %s",
            payload.get("pluginid"),
            e,
        )
        return True, None


def _flush_outbox() -> None:
    """Replay buffered payloads oldest-first, stopping at the first failure.

    Bounded per call so a slow-but-reachable server cannot stall the main loop
    past the watchdog. Agent-side executors are deliberately *not* run for
    replayed payloads: an old alarm action must not fire twice just because its
    metrics arrived late.
    """
    attempts = 0
    while _post_outbox and attempts < POST_OUTBOX_FLUSH_MAX:
        attempts += 1
        ok, _ = _send_payload(_post_outbox[0])
        if not ok:
            return
        _post_outbox.popleft()


def post_metrics(
    plugin: str,
    metrics_list: list[dict],
    timestamp: str,
    topology: Optional[dict] = None,
):
    global _post_fail_streak
    # Capture the streak before this attempt: the first payload that lands after
    # an outage therefore reports how many POSTs were lost in a row.
    metrics_list.append({"agent:post_fail_streak": _post_fail_streak})
    payload = {
        "pluginid": plugin,
        "agentid": args.agentid,
        "metrics": metrics_list,
        "timestamp": timestamp,
    }
    # Topology travels as its own field: it is a snapshot of the nodes and
    # edges this plugin currently knows, not a measurement.
    if topology:
        payload["topology"] = topology

    # Heal earlier gaps first, so a finished outage does not leave the buffered
    # payloads sitting behind the fresh one forever.
    if _post_outbox:
        _flush_outbox()

    ok, response_data = _send_payload(payload)
    if ok:
        _post_fail_streak = 0
        _run_agent_executors(response_data)
    else:
        _post_fail_streak += 1
        _post_outbox.append(payload)


CRON_POLL_INTERVAL = 30

# Long-running cron tasks must not block the main loop: while a task runs inline the
# watchdog sees no progress and kills the agent after WATCHDOG_STALL seconds, which
# SIGTERMs the running child (verified 11/2026: a 20-min borg backup died after ~2 min).
# Every task therefore runs in its own daemon thread so the main loop keeps ticking.
_cron_tasks_running: set[str] = set()
_cron_tasks_lock = threading.Lock()


def _run_cron_task(task_id: str, command: str, timeout: int) -> None:
    """Execute one cron task in a worker thread and report its metrics."""
    started = time.time()
    exit_code = -1
    try:
        proc = subprocess.run(command, shell=True, check=False, timeout=timeout)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        logging.error("Cron task '%s' timed out after %ss", task_id, timeout)
        exit_code = -2
    except (OSError, subprocess.SubprocessError) as e:
        logging.error("Cron task '%s' failed: %s", task_id, e)
    duration = round(time.time() - started, 3)
    try:
        post_metrics(
            "cron",
            [
                {f"{task_id}:exitcode": exit_code},
                {f"{task_id}:duration": duration},
            ],
            datetime.now(timezone.utc).isoformat(),
        )
    finally:
        with _cron_tasks_lock:
            _cron_tasks_running.discard(task_id)


def check_cron_tasks() -> None:
    """Fetch due cron tasks, run their commands locally and report metrics."""
    try:
        resp = requests.get(f"{args.server}/cron/due", headers=_build_headers(), timeout=20)
        if not resp.ok:
            return
        data = resp.json()
    except Exception as e:
        logging.error("Failed to fetch cron tasks: %s", e)
        return

    tasks = data.get("tasks", []) if isinstance(data, dict) else []
    if not isinstance(tasks, list) or not tasks:
        return

    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = task.get("task_id")
        command = task.get("command")
        if not task_id or not isinstance(command, str) or not command:
            logging.warning("Skipping malformed cron task: %r", task)
            continue

        timeout = 60
        try:
            timeout = int(task.get("timeout") or 60)
        except (TypeError, ValueError):
            pass
        if timeout < 1:
            timeout = 60

        with _cron_tasks_lock:
            if task_id in _cron_tasks_running:
                logging.info("Cron task '%s' still running, skipping this poll", task_id)
                continue
            _cron_tasks_running.add(task_id)

        logging.info("Running cron task '%s': %s (timeout %ss, worker thread)",
                     task_id, command, timeout)
        threading.Thread(
            target=_run_cron_task, args=(task_id, command, timeout), daemon=True
        ).start()


def signal_handler(sig, frame):
    logging.info("Shutting down... sending offline status")
    send_status("offline")
    sys.exit(0)


# ---------------------------------------------------------------------------
# Watchdog: restart if the main loop stalls for too long
# ---------------------------------------------------------------------------

_last_progress = time.monotonic()
_last_progress_lock = threading.Lock()


def mark_progress() -> None:
    global _last_progress
    with _last_progress_lock:
        _last_progress = time.monotonic()


def _watchdog_loop(stall_seconds: float) -> None:
    while True:
        time.sleep(stall_seconds / 2)
        with _last_progress_lock:
            idle = time.monotonic() - _last_progress
        if idle >= stall_seconds:
            logging.error("Watchdog: agent stalled for %.0fs, exiting for systemd restart", idle)
            os._exit(3)


def start_watchdog(stall_seconds: float = WATCHDOG_STALL) -> None:
    mark_progress()
    threading.Thread(target=_watchdog_loop, args=(stall_seconds,), daemon=True).start()


# ---------------------------------------------------------------------------
# Self-update
# ---------------------------------------------------------------------------

def self_update():
    """Check for a newer agent version on the server and replace ourselves."""
    try:
        resp = requests.get(f"{args.server}/agent/version", headers=_build_headers(), timeout=10)
        resp.raise_for_status()
        remote_hash = resp.json().get("hash")
        if not remote_hash:
            return
    except Exception:
        return

    if agent_hash() == remote_hash:
        return

    logging.info("New agent version detected, downloading...")
    try:
        resp = requests.get(
            f"{args.server}/agent/download",
            headers=_build_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        # Bytes statt Text: der Endpunkt liefert text/plain ohne charset, `resp.text` wuerde
        # nach RFC 2616 als ISO-8859-1 dekodieren. Nicht-ASCII-Zeichen im Skript wuerden dabei
        # zu Mojibake und der geschriebene Hash nie zum angebotenen Hash passen — der Agent
        # laedt sich dann endlos selbst neu. Byte-genau ist die einzige sichere Uebertragung.
        new_code = resp.content
    except Exception as e:
        logging.error("Failed to download new agent version: %s", e)
        return

    backup = __file__ + ".bak"
    try:
        with open(backup, "wb") as f:
            f.write(new_code)
        os.replace(backup, __file__)
        logging.info("Agent updated. Restarting...")
        os.execv(sys.executable, [sys.executable, __file__] + sys.argv[1:])
    except Exception as e:
        logging.error("Failed to apply agent update: %s", e)
        if os.path.exists(backup):
            os.remove(backup)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

if __name__ == "__main__":
    os.makedirs(PLUGINS_DIR, exist_ok=True)

    start_watchdog()
    plugins: list[str] = []
    sync_plugins(plugins)
    if not plugins:
        logging.info("No plugins assigned; waiting for server configuration.")

    send_status("online")
    logging.info("Agent online (version %s).", agent_hash()[:8])

    last_plugin_refresh = time.time()
    last_version_check = 0.0
    last_cron_check = 0.0
    last_run: dict[str, float] = {}
    plugin_sleeps: dict[str, int] = {}

    while True:
        mark_progress()
        now = time.time()

        # Periodic plugin list refresh
        if now - last_plugin_refresh >= PLUGIN_REFRESH_INTERVAL:
            if sync_plugins(plugins):
                for stale in (set(last_run) | set(plugin_sleeps)) - set(plugins):
                    last_run.pop(stale, None)
                    plugin_sleeps.pop(stale, None)
            last_plugin_refresh = now

        # Periodic self-update check
        if self_update_enabled and now - last_version_check >= VERSION_CHECK_INTERVAL:
            self_update()
            last_version_check = now

        # Poll for due cron tasks (scheduled by the server, run locally)
        if now - last_cron_check >= CRON_POLL_INTERVAL:
            check_cron_tasks()
            last_cron_check = now

        # Run plugins respecting per-plugin sleep interval
        ts = datetime.now(timezone.utc).isoformat()
        for plugin in plugins:
            if plugin_hash(plugin) is None:
                continue

            last_ts = last_run.get(plugin, 0.0)
            plugin_sleep = plugin_sleeps.get(plugin, 0)
            if plugin_sleep and now - last_ts < plugin_sleep:
                continue

            # Fetch the current config immediately before a due run.
            cfg = fetch_plugin_config(plugin)
            if cfg is None:
                continue
            try:
                plugin_sleep = max(1, int(cfg.get("sleep", 60)))
            except (TypeError, ValueError):
                plugin_sleep = 60
            plugin_sleeps[plugin] = plugin_sleep
            if last_ts and now - last_ts < plugin_sleep:
                continue

            metrics, runtime, err_code = run_plugin(plugin, cfg)

            # A plugin may describe the topology next to its metrics under the
            # reserved key "__topology__". It is not a metric, so strip it here
            # and send it as its own payload field (see topology.py in the
            # server). A plugin that reports ONLY topology is a valid,
            # successful run, not an empty one.
            topology = None
            if isinstance(metrics, dict):
                topology = metrics.pop("__topology__", None)
                if topology is not None and not isinstance(topology, dict):
                    logging.warning("Plugin '%s' returned a non-object __topology__, ignoring it", plugin)
                    topology = None

            # Normalize: plugin returns dict -> list of {key: value}
            if isinstance(metrics, dict):
                metrics_list = [{k: v} for k, v in metrics.items()]
            elif isinstance(metrics, list):
                metrics_list = metrics  # already a list
            else:
                metrics_list = []

            metrics_list.append({"agent:runtime": round(runtime, 3)})
            metrics_list.append({"agent:error": err_code})

            post_metrics(plugin, metrics_list, ts, topology=topology)
            last_run[plugin] = now

        time.sleep(POLL_INTERVAL)
