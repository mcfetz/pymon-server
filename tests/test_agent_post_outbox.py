"""The agent must not drop POST /metrics silently when the server is away.

Regression for the pymon-server OOM window of 30.11./01.12.2026: while the
server was OOM-killed, every agent kept running and every POST /metrics failed
the same way — logged once, payload thrown away. The metrics of the whole outage
were gone, and nothing alarmed (the server's own no-data monitor cannot see a
server outage: recovery refreshes every last-received timestamp within seconds).

The agent now keeps failed payloads in a *bounded* outbox, replays them
oldest-first once the server answers again, and reports the length of the last
failure streak as the `agent:post_fail_streak` metric so a rule can alarm on it.

Run with:  venv/bin/python tests/test_agent_post_outbox.py
(No network, no host access — `requests` is replaced by a stub.)
"""

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

# agent.py parses its own argv at import time and exits without valid creds.
sys.argv = [
    "agent.py",
    "--server",
    "http://stub.invalid",
    "--agentid",
    "testagent",
    "--api-key",
    "testkey",
    "--no-self-update",
]

import agent  # noqa: E402

# The failures under test are expected; keep the run output readable.
import logging  # noqa: E402

logging.disable(logging.CRITICAL)


class _Resp:
    def __init__(self, ok=True, status=200, body=None):
        self.ok = ok
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class StubRequests:
    """Minimal stand-in for the `requests` module used by post_metrics."""

    def __init__(self):
        self.posts = []  # every attempt, including ones that fail
        self.ok_posts = []  # only the attempts the server accepted
        self.fail = False
        self.raise_exc = False
        self.body = {"status": "Metrics stored"}

    def post(self, url, json=None, headers=None, timeout=None):  # noqa: A002
        self.posts.append(json)
        if self.raise_exc:
            raise ConnectionError("server unreachable")
        if self.fail:
            return _Resp(ok=False, status=503)
        self.ok_posts.append(json)
        return _Resp(body=self.body)


def _reset(stub):
    agent.requests = stub
    agent._post_outbox.clear()
    agent._post_fail_streak = 0
    stub.posts.clear()
    stub.ok_posts.clear()
    stub.fail = False
    stub.raise_exc = False
    stub.body = {"status": "Metrics stored"}


def _metrics_of(payload):
    return next(iter(payload["metrics"]))


def _streak_of(payload):
    for item in payload["metrics"]:
        if "agent:post_fail_streak" in item:
            return item["agent:post_fail_streak"]
    raise AssertionError("payload carries no agent:post_fail_streak metric")


def test_successful_post_carries_zero_streak_and_no_buffer():
    stub = StubRequests()
    _reset(stub)

    agent.post_metrics("p1", [{"cpu": 1.0}], "2026-12-01T00:00:00+00:00")

    assert len(stub.posts) == 1, stub.posts
    assert _streak_of(stub.posts[0]) == 0
    assert len(agent._post_outbox) == 0
    assert agent._post_fail_streak == 0


def test_failed_post_is_buffered_and_streak_counts():
    stub = StubRequests()
    _reset(stub)
    stub.fail = True

    agent.post_metrics("p1", [{"cpu": 1.0}], "t1")
    agent.post_metrics("p1", [{"cpu": 2.0}], "t2")

    assert agent._post_fail_streak == 2
    assert len(agent._post_outbox) == 2
    assert _metrics_of(agent._post_outbox[0]) == {"cpu": 1.0}
    assert _metrics_of(agent._post_outbox[1]) == {"cpu": 2.0}


def test_connection_error_is_buffered_too():
    stub = StubRequests()
    _reset(stub)
    stub.raise_exc = True

    agent.post_metrics("p1", [{"cpu": 1.0}], "t1")

    assert agent._post_fail_streak == 1
    assert len(agent._post_outbox) == 1


def test_recovery_flushes_oldest_first_and_reports_streak():
    stub = StubRequests()
    _reset(stub)
    stub.fail = True
    for value in (1.0, 2.0, 3.0):
        agent.post_metrics("p1", [{"cpu": value}], f"t{value}")
    assert agent._post_fail_streak == 3
    assert len(agent._post_outbox) == 3

    # Server answers again: buffer drains before the fresh payload, and the
    # fresh payload reports the streak of the outage that just ended.
    stub.fail = False
    agent.post_metrics("p1", [{"cpu": 4.0}], "t4")

    order = [_metrics_of(p) for p in stub.ok_posts]
    assert order == [{"cpu": 1.0}, {"cpu": 2.0}, {"cpu": 3.0}, {"cpu": 4.0}], order
    assert _streak_of(stub.ok_posts[-1]) == 3
    assert len(agent._post_outbox) == 0
    assert agent._post_fail_streak == 0


def test_outbox_is_bounded():
    stub = StubRequests()
    _reset(stub)
    stub.fail = True

    for _ in range(agent.POST_OUTBOX_MAX + 10):
        agent.post_metrics("p1", [{"cpu": 1.0}], "t")

    assert len(agent._post_outbox) == agent.POST_OUTBOX_MAX
    assert agent._post_fail_streak == agent.POST_OUTBOX_MAX + 10


def test_flush_is_bounded_per_call():
    stub = StubRequests()
    _reset(stub)
    stub.fail = True
    for _ in range(8):
        agent.post_metrics("p1", [{"cpu": 1.0}], "t")
    assert len(agent._post_outbox) == 8

    stub.fail = False
    agent.post_metrics("p1", [{"cpu": 9.0}], "t9")

    # At most POST_OUTBOX_FLUSH_MAX replays plus the fresh payload in one call.
    assert len(stub.ok_posts) == agent.POST_OUTBOX_FLUSH_MAX + 1, len(stub.ok_posts)
    assert len(agent._post_outbox) == 8 - agent.POST_OUTBOX_FLUSH_MAX


def test_replayed_payloads_do_not_run_executors():
    stub = StubRequests()
    _reset(stub)
    ran = []
    agent._run_agent_executors = lambda data: ran.append(data)

    stub.fail = True
    for _ in range(2):
        agent.post_metrics("p1", [{"cpu": 1.0}], "t")

    stub.fail = False
    stub.body = {
        "status": "Metrics stored",
        "executors": [{"id": "x", "command": "true"}],
    }
    agent.post_metrics("p1", [{"cpu": 2.0}], "t2")

    # Only the fresh payload may run executors — an old command must not fire
    # twice because its metrics arrived late.
    assert len(ran) == 1, ran


def test_timestamp_and_topology_pass_through():
    stub = StubRequests()
    _reset(stub)

    agent.post_metrics(
        "p1", [{"cpu": 1.0}], "2026-12-01T00:00:00+00:00", topology={"nodes": []}
    )

    payload = stub.posts[0]
    assert payload["timestamp"] == "2026-12-01T00:00:00+00:00"
    assert payload["topology"] == {"nodes": []}
    assert payload["pluginid"] == "p1"
    assert payload["agentid"] == "testagent"


def main():
    print("agent POST /metrics outbox tests")
    tests = [
        (name, value)
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    failed = []
    for name, test in tests:
        try:
            test()
            print(f"  PASS  {name}")
        except Exception as exc:  # noqa: BLE001 - report, do not abort the run
            failed.append(name)
            print(f"  FAIL  {name}: {exc!r}")
    print()
    print(f"{len(tests) - len(failed)}/{len(tests)} bestanden")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
