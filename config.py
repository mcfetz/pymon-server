"""
Central path configuration for pymon-server.

All persistent data lives under DATA_DIR so the application can be
containerised by pointing PYMON_DATA_DIR at a mounted volume:

    docker run -v /host/pymon-data:/data -e PYMON_DATA_DIR=/data pymon-server

In development (no env var set) DATA_DIR defaults to the server root so
nothing changes for existing setups.
"""

import math
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from werkzeug.utils import secure_filename

# Absolute path to the directory containing this file (pymon-server/)
_SERVER_ROOT = os.path.dirname(os.path.abspath(__file__))

# ── Persistent data directory ─────────────────────────────────────────────
# Override with PYMON_DATA_DIR for Docker / production deployments.
DATA_DIR = os.path.abspath(os.environ.get("PYMON_DATA_DIR", _SERVER_ROOT))

# Derived paths
CONF_DIR       = os.path.join(DATA_DIR, "conf")
DB_PATH        = os.path.join(DATA_DIR, "metrics.db")

# ── Database ───────────────────────────────────────────────────────────────
# PostgreSQL connection override. When set (e.g.
# PYMON_DATABASE_URL=postgresql://pymon:pass@pymon-db:5432/pymon) the server
# uses PostgreSQL instead of the default SQLite file.
DATABASE_URL = os.environ.get("PYMON_DATABASE_URL", "").strip() or f"sqlite:///{DB_PATH}"
# SQLAlchemy 2.1 resolves the bare "postgresql://" scheme to psycopg 3. The
# image already ships psycopg2-binary, so make the common URL form explicit
# instead of requiring callers to remember the driver suffix.
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg2://" + DATABASE_URL[len("postgresql://"):]
IS_POSTGRES = DATABASE_URL.startswith("postgresql")
# Set to "1" to migrate the existing SQLite database into PostgreSQL at startup.
MIGRATE_SQLITE_TO_PSQL = os.environ.get("PYMON_MIGRATE_SQLITE_TO_PSQL", "").strip() == "1"

# Plugins directory (defaults to bundled plugins inside the server root).
# Override with PYMON_PLUGINS_DIR to use a custom/external plugins directory.
PLUGINS_DIR = os.path.abspath(
    os.environ.get("PYMON_PLUGINS_DIR", os.path.join(_SERVER_ROOT, "plugins"))
)

# ── Plugin-Dateizugriff ───────────────────────────────────────────────────
# Plugin-Namen kommen aus URLs (/plugins/<name>) und aus Metrik-/Regeldaten. Ohne
# Whitelist waere "../../etc/passwd" ein Pfad-Ausbruch. Deshalb an EINER Stelle
# kapseln und von allen Aufrufern benutzen (routes/plugins.py, notifications.py,
# routes/admin.py) statt den Pfad jeweils selbst zusammenzusetzen.
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def safe_plugin_path(name: object) -> str | None:
    """Pfad zu <PLUGINS_DIR>/<name>.py — oder None, wenn der Name unzulaessig ist.

    Der Name muss ein reiner Bezeichner sein (Buchstaben, Ziffern, _ und -).
    Zusaetzlich laeuft er durch werkzeug.utils.secure_filename — das ist ein von
    CodeQL erkanntes Sanitizing fuer py/path-injection, die Whitelist darueber ist
    die eigentliche Absicherung. Zuletzt muss der aufgeloeste Pfad direkt im
    Plugin-Verzeichnis liegen.
    """
    if not isinstance(name, str) or not _PLUGIN_NAME_RE.fullmatch(name):
        return None
    cleaned = secure_filename(name)
    if not cleaned or cleaned != name:
        return None
    base = os.path.realpath(PLUGINS_DIR)
    candidate = os.path.realpath(os.path.join(base, f"{cleaned}.py"))
    if os.path.dirname(candidate) != base:
        return None
    return candidate

# ── Local timezone ────────────────────────────────────────────────────────
# Cron schedules and the daily cleanup time are interpreted in this
# timezone. Override with PYMON_TZ (e.g. "Europe/Berlin"); default is the
# host/container configured local time (respects the TZ env var).
try:
    LOCAL_TZ: object = ZoneInfo(os.environ.get("PYMON_TZ", "").strip()) if os.environ.get("PYMON_TZ", "").strip() else datetime.now().astimezone().tzinfo
except Exception:
    LOCAL_TZ = datetime.now().astimezone().tzinfo


# ── Caps for the history read endpoints ───────────────────────────────────
def _env_number(name: str, default: float, allow_zero: bool = False) -> float:
    """Read a non-negative number from the environment, default on junk."""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        return default
    return value


# Hard row cap for every endpoint that reads stored metric history
# (GET /metrics, /metrics/<agentid>, /metrics/<agentid>/<pluginid> and
# /agents/<a>/plugins/<p>/metrics/<b64>). None of them has a client-side
# limit, so a single request used to materialise the complete stored history:
# 25.9 million rows / several GB of Python objects on 2026-12-01, which drove
# the server container into the OOM killer and took the whole node with it.
# When the cap bites, the endpoints answer with the newest rows and set
# X-Truncated: true. Must stay positive - 0 (or junk) falls back to the
# default instead of disabling the cap.
MAX_METRIC_ROWS = int(_env_number("PYMON_MAX_METRIC_ROWS", 200_000))

# Default time window in days for the per-metric history endpoint
# (/agents/<a>/plugins/<p>/metrics/<b64>) when the client sends neither `from`
# nor `to`. pymon-cli does exactly that for its "All time" filter. 0 disables
# the window; an explicit from/to always wins.
METRIC_HISTORY_DEFAULT_WINDOW_DAYS = _env_number(
    "PYMON_METRIC_DEFAULT_WINDOW_DAYS", 7.0, allow_zero=True
)
