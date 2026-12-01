"""Crontab-style task scheduler for cron tasks assigned to agents.

The server evaluates the 5-field cron schedules on its local time and
marks tasks as due for the current minute. Agents poll GET /cron/due and
execute the referenced agent-side executor themselves.

A task is not lost when the agent misses its exact minute: it stays due
for CATCH_UP_WINDOW_MINUTES after the scheduled time and the missed slot
is caught up on the next poll (at most once per slot and agent). Slots
older than the window are dropped, so a long agent outage does not replay
yesterday's runs.

No third-party cron library is used; schedules support the common
5-field syntax: minutes hours day-of-month month day-of-week with
'*', '*/n', 'a-b', 'a,c' and single values.
"""

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta

from config import CONF_DIR, LOCAL_TZ
from core import logger

CRON_JSON = os.path.join(CONF_DIR, "cron_tasks.json")
TICK_INTERVAL_SECONDS = 15
# A missed agent poll must not cost the whole run: on 2026-11-21 the daily
# borg backup (tborgbackup, "30 5 * * *") was swallowed because no single
# /cron/due request landed inside the 05:30 UTC minute — the task was never
# marked due, so there was no exit code and no alarm, just one night without
# a snapshot. A task therefore stays due for this many minutes after its
# scheduled minute and the missed slot is caught up on the next poll.
CATCH_UP_WINDOW_MINUTES = 120
FIVE_FIELDS_MAX = [
    (0, 59),    # minute
    (0, 23),    # hour
    (1, 31),    # day of month
    (1, 12),    # month
    (0, 7),     # day of week (0 and 7 = sunday, 1-6 = mon-sat, cron style)
]

_lock = threading.Lock()


def task_config_lock() -> threading.Lock:
    """Lock guarding every read-modify-write of ``cron_tasks.json``.

    The admin routes write the same file (task CRUD); they take this lock
    instead of their own, otherwise a save and a serve overwrite each other
    and a served slot could be forgotten.
    """
    return _lock


# key (task_id, "YYYY-MM-DD HH:MM|agentid") -> epoch timestamp of the serve
_fired: dict[tuple[str, str], float] = {}


# ── Cron expression parsing ──

def parse_field(field: str, lo: int, hi: int) -> set[int]:
    """Parse a single cron field like '*', '*/15', '1-5', '0,30' into a set."""
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            return set()
        if part == "*":
            values.update(range(lo, hi + 1))
            continue
        step = 1
        if "/" in part:
            base, _, step_str = part.partition("/")
            try:
                step = int(step_str)
            except ValueError:
                return set()
            if step <= 0:
                return set()
            part = base
            if part == "*":
                part = f"{lo}-{hi}"
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                a, b = int(a), int(b)
            except ValueError:
                return set()
            if a > b:
                return set()
            values.update(range(a, b + 1, step))
        else:
            try:
                value = int(part)
            except ValueError:
                return set()
            if value < lo or value > hi:
                return set()
            values.add(value)
    return values


def parse_schedule(schedule: str) -> list[set[int]] | None:
    """Parse a 5-field cron schedule; return None if invalid.

    The day-of-week field accepts the cron convention (0 and 7 = sunday,
    1-6 = monday-saturday) and is normalized to python's weekday() values.
    """
    fields = schedule.split()
    if len(fields) != 5:
        return None
    parsed = []
    for idx, (raw, (lo, hi)) in enumerate(zip(fields, FIVE_FIELDS_MAX)):
        values = parse_field(raw, lo, hi)
        if not values:
            return None
        if idx == 4:
            values = {(v % 7 + 6) % 7 for v in values}
        parsed.append(values)
    return parsed


def schedule_matches(parsed: list[set[int]], now: datetime) -> bool:
    """Check whether a parsed schedule matches the given local datetime."""
    if now.minute not in parsed[0]:
        return False
    if now.hour not in parsed[1]:
        return False
    if now.day not in parsed[2]:
        return False
    if now.month not in parsed[3]:
        return False
    return now.weekday() in parsed[4]


def latest_slot(
    parsed: list[set[int]],
    now: datetime,
    window_minutes: int = CATCH_UP_WINDOW_MINUTES,
) -> datetime | None:
    """Newest scheduled minute at or before ``now``, minute precision.

    Only slots inside the catch-up window count: once the newest matching
    minute is older than ``window_minutes`` the task is not due any more
    (no stale catch-up after a long agent outage). Returns None when no
    slot falls inside the window.
    """
    slot = now.replace(second=0, microsecond=0)
    for _ in range(window_minutes + 1):
        if schedule_matches(parsed, slot):
            return slot
        slot -= timedelta(minutes=1)
    return None


# ── Config I/O ──

def _load_tasks() -> dict:
    if os.path.exists(CRON_JSON):
        try:
            with open(CRON_JSON, encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError) as e:
            logger.error("Corrupt cron tasks config %s: %s", CRON_JSON, e)
            return {}
    return {}


def _save_tasks(data: dict) -> None:
    os.makedirs(CONF_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONF_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CRON_JSON)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_executors() -> dict:
    fpath = os.path.join(CONF_DIR, "executors.json")
    try:
        with open(fpath, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _slot_key_from_timestamp(value: object) -> str | None:
    """Minute key ("YYYY-MM-DD HH:MM", local time) of a stored ISO timestamp."""
    if not isinstance(value, str):
        return None
    try:
        local = datetime.fromisoformat(value).astimezone(LOCAL_TZ)
    except ValueError:
        return None
    return local.strftime("%Y-%m-%d %H:%M")


def _served_slot(task: dict, agentid: str) -> str | None:
    """Slot last served for this agent, or None if the slot is still open.

    Tasks written before the catch-up window existed carry no ``last_served``
    marker at all; ``last_due_at`` is the fallback for those, so a slot that
    already ran before the upgrade is not repeated right after it. That
    fallback is only usable for a task with exactly one agent — ``last_due_at``
    is a single value per task, not per agent.
    """
    served = task.get("last_served")
    if isinstance(served, dict):
        entry = served.get(agentid)
        if isinstance(entry, dict) and isinstance(entry.get("slot"), str):
            return entry["slot"]
        return None
    agents = task.get("agents") or []
    if task.get("agents_mode") == "include" and agents == [agentid]:
        return _slot_key_from_timestamp(task.get("last_due_at"))
    return None


def _task_allowed_for_agent(task: dict, agentid: str) -> bool:
    """Agent restriction semantics identical to rules.py._rule_applies_to_agent."""
    agents = task.get("agents") or []
    if not agents:
        return True
    if task.get("agents_mode") == "include":
        return agentid in agents
    return agentid not in agents


def _resolve_executor(task: dict, executors: dict) -> dict | None:
    """Resolve the referenced executor, or None if unusable for agent-side runs."""
    executor = executors.get(task.get("executor_id"))
    if not executor:
        logger.warning("Cron task '%s': executor '%s' not found", task.get("id"), task.get("executor_id"))
        return None
    if not executor.get("enabled", True):
        logger.warning("Cron task '%s': executor '%s' is disabled", task.get("id"), task.get("executor_id"))
        return None
    if executor.get("execution_target", "server") != "agent":
        logger.warning("Cron task '%s': executor '%s' is not agent-side", task.get("id"), task.get("executor_id"))
        return None
    command = executor.get("command")
    if not command or not isinstance(command, str):
        logger.warning("Cron task '%s': executor '%s' has no command", task.get("id"), task.get("executor_id"))
        return None
    return executor


def due_tasks_for_agent(agentid: str, now: datetime | None = None) -> list[dict]:
    """Return due cron tasks for the given agent (enabled + allowed + slot not
    served yet for this agent + usable executor). Marks them served.

    Due means: the newest scheduled slot inside CATCH_UP_WINDOW_MINUTES has
    not been served yet for this agent. That covers the normal case (the
    agent polls inside its minute) and the catch-up case (it missed the
    minute and polls later) — each slot runs at most once per agent.

    Schedules are interpreted in the configured LOCAL_TZ so a 04:00 cron
    entry always runs at 04:00 local time, regardless of the container's
    UTC bias. ``now`` is injectable for tests.
    """
    now = now if now is not None else datetime.now(LOCAL_TZ)

    with _lock:
        tasks = _load_tasks()
        executors = load_executors()
        result = []
        tasks_changed = False
        for task_id, task in tasks.items():
            if task.get("id") != task_id:
                task["id"] = task_id
            if not task.get("enabled", True):
                continue
            if not _task_allowed_for_agent(task, agentid):
                continue
            parsed = parse_schedule(task.get("schedule", ""))
            if parsed is None:
                continue
            slot = latest_slot(parsed, now)
            if slot is None:
                continue
            slot_key = slot.strftime("%Y-%m-%d %H:%M")
            if (task_id, f"{slot_key}|{agentid}") in _fired:
                continue
            # A slot that was already served for this agent must not run a
            # second time. The marker lives in the task config, so a server
            # restart inside the catch-up window does not replay it.
            previous_slot = _served_slot(task, agentid)
            if previous_slot is not None and previous_slot >= slot_key:
                continue
            executor = _resolve_executor(task, executors)
            if executor is None:
                continue
            timeout = executor.get("timeout")
            late_by = int((now - slot).total_seconds())
            result.append({
                "task_id": task_id,
                "title": task.get("title", task_id),
                "command": executor["command"],
                "timeout": int(timeout) if isinstance(timeout, (int, float)) and timeout > 0 else 60,
                "due_at": slot.isoformat(),
                "late_by_seconds": max(0, late_by),
            })
            _fired[(task_id, f"{slot_key}|{agentid}")] = now.timestamp()
            served = task.get("last_served")
            if not isinstance(served, dict):
                served = {}
            served[agentid] = {"slot": slot_key, "at": now.isoformat()}
            task["last_served"] = served
            task["last_due_at"] = now.isoformat()
            tasks_changed = True
            if late_by > 60:
                logger.warning(
                    "Cron task '%s' for agent %s missed slot %s by %ss — caught up late",
                    task_id,
                    agentid,
                    slot_key,
                    late_by,
                )

        # Keep the marker map bounded.
        if len(_fired) > 5000:
            _fired.clear()

        if tasks_changed:
            _save_tasks(tasks)

    return result


# ── Scheduler thread (maintenance only — due matching is demand-driven) ──

def _loop() -> None:
    while True:
        try:
            # Drop in-process markers once their slot has left the catch-up
            # window (plus an hour of slack) — the persisted last_served
            # marker keeps a slot from running twice in the meantime.
            cutoff = time.time() - (CATCH_UP_WINDOW_MINUTES * 60 + 3600)
            stale = [k for k, ts in _fired.items() if ts < cutoff]
            if stale:
                with _lock:
                    for k in stale:
                        _fired.pop(k, None)
        except Exception:
            logger.error("Cron scheduler maintenance failed", exc_info=True)
        threading.Event().wait(300)


def start_cron_scheduler() -> threading.Thread:
    thread = threading.Thread(
        target=_loop,
        name="pymon-cron-scheduler",
        daemon=True,
    )
    thread.start()
    return thread