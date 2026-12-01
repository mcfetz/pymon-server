"""Tests for the cron scheduler's catch-up window.

A task used to be due only while the agent polled inside its exact
scheduled minute. On 2026-11-21 that swallowed the daily borg backup
(`tborgbackup`, "30 5 * * *", agent a43eue5p): the agent loop was stretched,
no single /cron/due request landed in the 05:30 UTC minute, and the task was
never marked due — no exit code, no alarm, one night without a GlusterFS
snapshot. `last_due_at` stayed on 2026-11-20.

The scheduler now keeps a task due for CATCH_UP_WINDOW_MINUTES after its
scheduled minute and catches the missed slot up on the next poll. What has
to hold:

1. A missed slot is served later — but only once (no run storm, also not
   for */5 or */15 tasks after a long agent gap).
2. A slot is never replayed: not by a server restart inside the window and
   not by an admin edit of the task (both drop in-process state).
3. Slots older than the window are dropped, so a long agent outage does
   not replay yesterday's runs.
4. Every allowed agent of a task gets its own catch-up.
"""

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

TMP = tempfile.mkdtemp(prefix="pymon_cron_scheduler_")
os.environ["PYMON_DATA_DIR"] = TMP
os.environ["PYMON_TZ"] = "Europe/Berlin"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash  # noqa: E402

import cron_scheduler  # noqa: E402
from config import CONF_DIR  # noqa: E402
from core import app  # noqa: E402

import routes.admin  # noqa: E402,F401
import routes.auth  # noqa: E402,F401  (/login)

AGENT = "a43eue5p"
EXECUTOR_ID = "eborg"
TZ = ZoneInfo("Europe/Berlin")  # == config.LOCAL_TZ (PYMON_TZ is pinned above)

os.makedirs(CONF_DIR, exist_ok=True)
with open(os.path.join(CONF_DIR, "users.json"), "w", encoding="utf-8") as handle:
    json.dump({"daniel": generate_password_hash("secret")}, handle)
with open(os.path.join(CONF_DIR, "agents.json"), "w", encoding="utf-8") as handle:
    json.dump(
        {"agents": {AGENT: {"apikey": "testkey", "enabled": True}}, "groups": {}},
        handle,
    )


# ── Helpers ──


def _at(day=1, hour=5, minute=30, second=10):
    """Aware timestamp in the configured local timezone (December 2026)."""
    return datetime(2026, 12, day, hour, minute, second, tzinfo=TZ)


def _write_json(name, payload):
    with open(os.path.join(CONF_DIR, name), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _read_json(name):
    with open(os.path.join(CONF_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


def _executors():
    return {
        EXECUTOR_ID: {
            "id": EXECUTOR_ID,
            "title": "glusterfs-backup.sh",
            "command": "true",
            "execution_target": "agent",
            "enabled": True,
            "timeout": 3600,
        }
    }


def _task(task_id="tborgbackup", **overrides):
    task = {
        "id": task_id,
        "title": "Borg Backup GlusterFS -> Synology",
        "description": "",
        "enabled": True,
        "agents_mode": "include",
        "agents": [AGENT],
        "schedule": "30 5 * * *",
        "executor_id": EXECUTOR_ID,
    }
    task.update(overrides)
    return task


def _setup(*tasks, executors=None):
    _write_json("cron_tasks.json", {task["id"]: task for task in tasks})
    _write_json("executors.json", _executors() if executors is None else executors)
    cron_scheduler._fired.clear()


def _stored(task_id):
    return _read_json("cron_tasks.json")[task_id]


# ── Normal case ──


def test_poll_inside_the_scheduled_minute_serves_the_task():
    _setup(_task())

    due = cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=10))

    assert len(due) == 1, due
    assert due[0]["task_id"] == "tborgbackup"
    assert due[0]["due_at"].startswith("2026-12-01T05:30"), due[0]
    assert due[0]["late_by_seconds"] == 10, due[0]
    assert due[0]["timeout"] == 3600, due[0]
    stored = _stored("tborgbackup")
    assert stored["last_served"][AGENT]["slot"] == "2026-12-01 05:30", stored
    assert stored["last_due_at"].startswith("2026-12-01T05:30:10"), stored


def test_a_second_poll_in_the_same_minute_gets_nothing():
    _setup(_task())

    assert len(cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=10))) == 1
    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=40)) == []


# ── Catch-up ──


def test_a_missed_minute_is_caught_up():
    _setup(_task())

    # 21.11.2026: der Agent verpasst die 05:30-Minute und meldet sich erst 05:47.
    due = cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=47, second=0))

    assert len(due) == 1, due
    assert due[0]["due_at"].startswith("2026-12-01T05:30"), due[0]
    assert due[0]["late_by_seconds"] == 17 * 60, due[0]


def test_the_caught_up_slot_runs_only_once():
    _setup(_task())

    assert len(cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=47))) == 1
    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=48)) == []
    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(hour=6, minute=29)) == []


def test_the_catch_up_window_ends_at_its_edge():
    _setup(_task())
    edge = cron_scheduler.due_tasks_for_agent(
        AGENT, now=_at(hour=7, minute=30, second=0)
    )
    assert len(edge) == 1, edge

    _setup(_task())
    past = cron_scheduler.due_tasks_for_agent(
        AGENT, now=_at(hour=7, minute=31, second=0)
    )
    assert past == [], past


def test_a_stale_slot_is_not_replayed_after_a_long_outage():
    _setup(_task())

    # 05:30 liegt hier 150 Minuten zurueck — kein Nachholen uralter Laeufe.
    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(hour=8)) == []


def test_the_next_day_slot_is_served_again():
    _setup(_task())

    assert (
        len(cron_scheduler.due_tasks_for_agent(AGENT, now=_at(day=1, second=10))) == 1
    )
    due = cron_scheduler.due_tasks_for_agent(AGENT, now=_at(day=2, second=10))

    assert len(due) == 1, due
    assert due[0]["due_at"].startswith("2026-12-02T05:30"), due[0]


# ── No replay ──


def test_a_restart_does_not_replay_a_served_slot():
    _setup(_task())
    assert len(cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=10))) == 1

    # Neustart: nur die Markierung im Speicher geht verloren, die im
    # Task-Config bleibt.
    cron_scheduler._fired.clear()

    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=40)) == []


def test_a_restart_still_serves_a_genuinely_missed_slot():
    _setup(_task())
    cron_scheduler._fired.clear()

    due = cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=40, second=0))

    assert len(due) == 1, due
    assert due[0]["late_by_seconds"] == 10 * 60, due[0]


def test_a_pre_change_record_does_not_repeat_an_already_served_slot():
    # Aufgabe aus der Zeit vor dem Kulanzfenster: kein last_served, aber
    # last_due_at beweist, dass der 05:30-Slot gelaufen ist.
    _setup(_task(last_due_at=_at(second=24).isoformat()))

    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=47)) == []


def test_a_pre_change_record_uses_the_local_slot_of_a_utc_timestamp():
    # last_due_at steht in UTC (04:30Z == 05:30 Europe/Berlin).
    _setup(_task(last_due_at="2026-12-01T05:30:24+00:00"))

    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=47)) == []


def test_a_pre_change_record_without_a_timestamp_is_caught_up():
    _setup(_task())

    due = cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=47))

    assert len(due) == 1, due


def test_a_multi_agent_pre_change_record_blocks_no_agent():
    # last_due_at ist pro Task, nicht pro Agent: fuer einen Task mit mehreren
    # Agents taugt es nicht als "schon gelaufen"-Marker.
    _setup(
        _task(
            "tdockerhygiene",
            schedule="30 4 * * *",
            agents=["a43eue5p", "ak9paszk"],
            last_due_at=_at(hour=4, minute=30, second=20).isoformat(),
        )
    )

    due = cron_scheduler.due_tasks_for_agent("ak9paszk", now=_at(hour=4, minute=52))

    assert len(due) == 1, due


def test_admin_and_scheduler_share_one_config_lock():
    import routes.admin as admin_routes

    assert admin_routes._cron_tasks_lock is cron_scheduler.task_config_lock()


def test_an_admin_edit_keeps_the_runtime_markers():
    _setup(_task())
    assert len(cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=10))) == 1

    client = app.test_client()
    login = client.post("/login", json={"username": "daniel", "password": "secret"})
    assert login.status_code == 200, login.get_data(as_text=True)

    saved = client.put(
        "/admin/cron-tasks/tborgbackup",
        json={
            "title": "Borg Backup GlusterFS -> Synology",
            "enabled": True,
            "agents_mode": "include",
            "agents": [AGENT],
            "schedule": "30 5 * * *",
            "executor_id": EXECUTOR_ID,
        },
        headers={"Authorization": f"Bearer {login.get_json()['token']}"},
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)

    stored = _stored("tborgbackup")
    assert stored["last_served"][AGENT]["slot"] == "2026-12-01 05:30", stored
    assert stored["last_due_at"], stored
    # ... und der Slot laeuft danach nicht ein zweites Mal.
    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=35)) == []


# ── Several agents per task ──


def test_every_allowed_agent_gets_its_own_catch_up():
    _setup(
        _task(
            "tdockerhygiene",
            schedule="30 4 * * *",
            agents=["a43eue5p", "ak9paszk", "adpqg73w"],
        )
    )

    first = cron_scheduler.due_tasks_for_agent(
        "a43eue5p", now=_at(hour=4, minute=30, second=20)
    )
    late = cron_scheduler.due_tasks_for_agent("ak9paszk", now=_at(hour=4, minute=52))
    again = cron_scheduler.due_tasks_for_agent("ak9paszk", now=_at(hour=4, minute=53))
    last = cron_scheduler.due_tasks_for_agent("adpqg73w", now=_at(hour=5, minute=40))

    assert len(first) == 1 and len(late) == 1, (first, late)
    assert again == [], again
    assert len(last) == 1, last
    stored = _stored("tdockerhygiene")["last_served"]
    assert stored["a43eue5p"]["slot"] == "2026-12-01 04:30", stored
    assert stored["adpqg73w"]["slot"] == "2026-12-01 04:30", stored


# ── Frequent schedules must not storm ──


def test_a_frequent_task_does_not_storm_after_a_gap():
    _setup(_task("ttrmnlfeed", schedule="*/15 * * * *"))

    # Der Agent hing 31 Minuten in einem langen Cron-Job: ein Lauf, nicht sieben.
    due = cron_scheduler.due_tasks_for_agent(
        AGENT, now=_at(hour=14, minute=31, second=5)
    )

    assert len(due) == 1, due
    assert due[0]["due_at"].startswith("2026-12-01T14:30"), due[0]


def test_an_every_minute_task_still_runs_every_minute():
    _setup(_task("ttest01", schedule="* * * * *"))

    first = cron_scheduler.due_tasks_for_agent(
        AGENT, now=_at(hour=14, minute=31, second=30)
    )
    second = cron_scheduler.due_tasks_for_agent(
        AGENT, now=_at(hour=14, minute=32, second=10)
    )
    same_minute = cron_scheduler.due_tasks_for_agent(
        AGENT, now=_at(hour=14, minute=32, second=40)
    )

    assert len(first) == 1 and len(second) == 1, (first, second)
    assert same_minute == [], same_minute
    assert second[0]["due_at"].startswith("2026-12-01T14:32"), second[0]


# ── Filters ──


def test_disabled_and_foreign_tasks_are_not_served():
    _setup(
        _task("ttest01", enabled=False),
        _task("tborgmac", schedule="0 1 * * *", agents=["akecbjyf"]),
    )

    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=10)) == []


def test_a_task_without_a_usable_executor_is_not_marked_served():
    _setup(_task(), executors={})

    assert cron_scheduler.due_tasks_for_agent(AGENT, now=_at(second=10)) == []
    assert "last_served" not in _stored("tborgbackup")

    # Sobald der Executor wieder da ist, wird der Slot nachgeholt.
    _write_json("executors.json", _executors())
    due = cron_scheduler.due_tasks_for_agent(AGENT, now=_at(minute=35))

    assert len(due) == 1, due


# ── Runner ──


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
