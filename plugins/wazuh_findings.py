#!/usr/bin/env python3
"""wazuh_findings.py — Wazuh-Findings: neue Regel/Agent-Kombinationen melden.

Der Indexer wird ausschliesslich lesend benutzt (POST <index>/_search, sonst
nichts). Gemeldet wird, welche (rule.id, agent.name)-Kombinationen im aktuellen
Fenster auftreten und im Vergleichsfenster davor NICHT vorkamen — das ist die
Kernmetrik `wazuh_findings_new`, auf die eine Alarm-Regel gesetzt werden kann.

Zwei Fenster statt Zustand im Plugin: der Agent startet das Skript bei jedem
Lauf neu, ein Plugin hat also kein Gedaechtnis zwischen den Laeufen. Der
Vergleich laeuft deshalb ueber den Indexer selbst — das aktuelle Fenster
[now-W, now] gegen das davor [now-W-C, now-W].

Retention: der Indexer hat 7 Tage (ISM-Policy). Ein Vergleichsfenster jenseits
davon kann prinzipiell nichts finden, deshalb ist 10080 Minuten die harte
Obergrenze (siehe _clamp_minutes).
"""

import base64
import json
import ssl
import sys
import time
import urllib.error
import urllib.request

__schema__ = {
    "label": "Wazuh Findings",
    "description": "Neue Wazuh-Findings (Regel/Agent-Kombination) aus dem Indexer",
    "fields": [
        {
            "key": "sleep",
            "label": "Interval (s)",
            "type": "number",
            "default": 300,
            "min": 30,
        },
        {
            "key": "indexer_url",
            "label": "Indexer URL",
            "type": "string",
            "default": "https://192.168.181.23:9200",
        },
        {
            "key": "username",
            "label": "Indexer user",
            "type": "string",
            "default": "admin",
        },
        {"key": "password", "label": "Indexer password", "type": "string"},
        {
            "key": "index",
            "label": "Index pattern",
            "type": "string",
            "default": "wazuh-alerts-*",
            "optional": True,
        },
        {
            "key": "window_minutes",
            "label": "Aktuelles Fenster (min)",
            "type": "number",
            "default": 60,
            "min": 1,
            "max": 10080,
        },
        {
            "key": "compare_window_minutes",
            "label": "Vergleichsfenster davor (min)",
            "type": "number",
            "default": 10080,
            "min": 1,
            "max": 10080,
        },
        {
            "key": "critical_level",
            "label": "Critical ab rule.level",
            "type": "number",
            "default": 10,
            "min": 1,
            "max": 15,
            "optional": True,
        },
        {
            "key": "max_new_metrics",
            "label": "Max. Einzelmetriken pro Lauf",
            "type": "number",
            "default": 25,
            "min": 0,
            "max": 200,
            "optional": True,
        },
        {
            "key": "verify_ssl",
            "label": "Verify SSL",
            "type": "boolean",
            "default": False,
            "optional": True,
        },
        {
            "key": "timeout",
            "label": "HTTP timeout (s)",
            "type": "number",
            "default": 20,
            "min": 5,
            "max": 20,
            "optional": True,
        },
    ],
}

DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 20.0
# Der Agent killt ein Plugin nach 30 s (agent:error=2). Der Lauf bleibt
# darunter und liefert stattdessen einen lesbaren exit(1).
TOTAL_BUDGET = 26.0

# Retention des Indexers: 7 Tage. Laenger zurueck kann nichts gefunden werden.
RETENTION_MAX_MINUTES = 10080
DEFAULT_WINDOW_MINUTES = 60
DEFAULT_COMPARE_MINUTES = 10080
DEFAULT_INDEX = "wazuh-alerts-*"
DEFAULT_CRITICAL_LEVEL = 10
DEFAULT_MAX_NEW_METRICS = 25

# Eine composite-Aggregation liefert seitenweise; 1000 Buckets pro Seite
# reichen fuer die gemessene Lage (11 rule.ids x 6 Agenten = 66 Kombinationen).
# MAX_PAGES ist der Schutz gegen eine endlose Schleife.
COMPOSITE_PAGE_SIZE = 1000
MAX_PAGES = 10

# Ein Metric-Name wird aus der rule.id gebaut. Wazuh-IDs sind numerisch, aber
# ein Name soll auch dann heil bleiben, wenn das mal nicht gilt.
SAFE_NAME_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"


def _resolve_timeout(value):
    """Clamp the configured per-request timeout into [5, MAX_TIMEOUT] seconds."""
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    return max(5.0, min(timeout, MAX_TIMEOUT))


def _slice(want, deadline):
    """Cap a per-request timeout to what is left of the run's time budget."""
    left = deadline - time.monotonic()
    if left <= 1.0:
        raise TimeoutError("plugin time budget exhausted")
    return min(want, left)


def _clamp_minutes(value, default, minimum=1, maximum=RETENTION_MAX_MINUTES):
    """Fenstergroesse in Minuten, hart auf die Indexer-Retention begrenzt."""
    try:
        minutes = int(float(value))
    except (TypeError, ValueError):
        minutes = default
    return max(minimum, min(minutes, maximum))


def _clamp_count(value, default, maximum):
    try:
        count = int(float(value))
    except (TypeError, ValueError):
        count = default
    return max(0, min(count, maximum))


def _safe_name(value):
    """Nur Zeichen, die als Metrikname unproblematisch sind."""
    text = "".join(ch if ch in SAFE_NAME_CHARS else "_" for ch in str(value))
    return text.strip("_") or "unknown"


def _basic_auth(username, password):
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}", "Content-Type": "application/json"}


def _opener(verify):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))


def _search_body(start_ms, end_ms, critical_level, after=None):
    """ES-Body: Trefferzahl, Critical-Zaehler und die Kombinationen als Buckets.

    Die Zeitschranken gehen als Epoch-Millisekunden rein — unabhaengig davon,
    wie das Feld `timestamp` im Index gemappt ist (Wazuh schreibt +0000, nicht
    ISO mit Doppelpunkt).
    """
    sources = [
        {"rule": {"terms": {"field": "rule.id", "missing_bucket": False}}},
        {"agent": {"terms": {"field": "agent.name", "missing_bucket": False}}},
    ]
    composite = {"size": COMPOSITE_PAGE_SIZE, "sources": sources}
    if after:
        composite["after"] = after
    return {
        "size": 0,
        "track_total_hits": True,
        "query": {
            "range": {
                "timestamp": {
                    "gte": int(start_ms),
                    "lte": int(end_ms),
                    "format": "epoch_millis",
                }
            }
        },
        "aggs": {
            "critical": {"filter": {"range": {"rule.level": {"gte": critical_level}}}},
            "combos": {
                "composite": composite,
                "aggs": {"max_level": {"max": {"field": "rule.level"}}},
            },
        },
    }


def _post_json(opener, url, headers, body, timeout, deadline):
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with opener.open(req, timeout=_slice(timeout, deadline)) as resp:
        payload = resp.read()
    return json.loads(payload.decode())


def _parse_page(response):
    """(total, critical, combos, after_key) aus einer ES-Antwort ziehen.

    combos ist eine Liste von (rule_id, agent_name, doc_count, max_level).
    hits.total ist in ES 7 ein Objekt, in aelteren Staenden eine Zahl.
    """
    aggs = response.get("aggregations") or {}
    total = (response.get("hits") or {}).get("total")
    if isinstance(total, dict):
        total = total.get("value", 0)
    total = int(total or 0)
    critical = int((aggs.get("critical") or {}).get("doc_count", 0) or 0)
    combos_agg = aggs.get("combos") or {}
    combos = []
    for bucket in combos_agg.get("buckets") or []:
        key = bucket.get("key") or {}
        rule = str(key.get("rule", "")).strip()
        agent = str(key.get("agent", "")).strip()
        if not rule:
            continue
        level = (bucket.get("max_level") or {}).get("value")
        combos.append((rule, agent, int(bucket.get("doc_count", 0) or 0), level))
    return total, critical, combos, combos_agg.get("after_key")


def _collect_window(
    opener,
    base_url,
    index,
    headers,
    start_ms,
    end_ms,
    critical_level,
    timeout,
    deadline,
):
    """Ein Fenster auszaehlen — inklusive Nachfolgeseiten der composite-Aggregation."""
    url = f"{base_url.rstrip('/')}/{index}/_search"
    total, critical, combos = 0, 0, []
    after = None
    for _ in range(MAX_PAGES):
        body = _search_body(start_ms, end_ms, critical_level, after)
        page_total, page_critical, page_combos, after = _parse_page(
            _post_json(opener, url, headers, body, timeout, deadline)
        )
        total = page_total or total
        critical += page_critical
        combos.extend(page_combos)
        if not after:
            break
    return total, critical, combos


def _build_metrics(current, previous, window_minutes, compare_minutes):
    """Metriken aus beiden Fenstern bauen.

    current/previous: Listen von (rule_id, agent_name, doc_count, max_level).
    Neu ist eine Kombination, die im Vergleichsfenster nicht vorkam. Die
    Critical-Zaehler setzt der Aufrufer (_finalize), weil sie die Schwelle
    kennen muessen.
    """
    cur_map = {(rule, agent): (count, level) for rule, agent, count, level in current}
    prev_keys = {(rule, agent) for rule, agent, _count, _level in previous}
    new_keys = sorted(key for key in cur_map if key not in prev_keys)

    metrics = {
        "wazuh_findings_total": sum(count for _rule, _agent, count, _level in current),
        "wazuh_findings_new": len(new_keys),
        "wazuh_findings_rules": len({rule for rule, _agent, _c, _l in current}),
        "wazuh_findings_agents": len({agent for _rule, agent, _c, _l in current}),
        "wazuh_window_minutes": window_minutes,
        "wazuh_compare_minutes": compare_minutes,
    }
    return metrics, new_keys, cur_map


def _finalize(metrics, critical, new_keys, cur_map, critical_level, max_new_metrics):
    """Critical-Zaehler und die Einzelmetriken pro neuer Regel ergaenzen."""
    metrics["wazuh_findings_critical"] = critical
    metrics["wazuh_findings_new_critical"] = sum(
        1 for key in new_keys if (cur_map[key][1] or 0) >= critical_level
    )

    new_rules = sorted({rule for rule, _agent in new_keys})
    for rule in new_rules[:max_new_metrics]:
        # Konvention des Repos fuer Einzelmetriken: <subjekt>:<aspekt>:<detail>
        # (container:<name>:mem_percent, <host>:remaining_days). So laesst sich
        # mit einer Regel per Regex auf alle neuen Regeln alarmieren.
        metrics[f"wazuh_rule:{_safe_name(rule)}:new"] = 1
    if len(new_rules) > max_new_metrics:
        metrics["wazuh_findings_new_truncated"] = len(new_rules) - max_new_metrics
    return metrics


if __name__ == "__main__":
    config = json.load(sys.stdin)

    base_url = str(config.get("indexer_url", "") or "").strip()
    username = str(config.get("username", "admin") or "").strip()
    password = str(config.get("password", "") or "")
    index = str(config.get("index", DEFAULT_INDEX) or DEFAULT_INDEX).strip()
    window_minutes = _clamp_minutes(
        config.get("window_minutes"), DEFAULT_WINDOW_MINUTES
    )
    compare_minutes = _clamp_minutes(
        config.get("compare_window_minutes"), DEFAULT_COMPARE_MINUTES
    )
    critical_level = (
        _clamp_count(config.get("critical_level"), DEFAULT_CRITICAL_LEVEL, 15)
        or DEFAULT_CRITICAL_LEVEL
    )
    max_new_metrics = _clamp_count(
        config.get("max_new_metrics"), DEFAULT_MAX_NEW_METRICS, 200
    )
    verify = bool(config.get("verify_ssl", False))
    timeout = _resolve_timeout(config.get("timeout", DEFAULT_TIMEOUT))

    if not base_url or not password:
        print(json.dumps({"error": "indexer_url and password required"}))
        sys.exit(1)

    headers = _basic_auth(username, password)
    deadline = time.monotonic() + TOTAL_BUDGET
    now_ms = int(time.time() * 1000)
    window_ms = window_minutes * 60 * 1000
    compare_ms = compare_minutes * 60 * 1000

    try:
        opener = _opener(verify)
        cur_total, cur_critical, cur_combos = _collect_window(
            opener,
            base_url,
            index,
            headers,
            now_ms - window_ms,
            now_ms,
            critical_level,
            timeout,
            deadline,
        )
        prev_total, _prev_critical, prev_combos = _collect_window(
            opener,
            base_url,
            index,
            headers,
            now_ms - window_ms - compare_ms,
            now_ms - window_ms,
            critical_level,
            timeout,
            deadline,
        )
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:200]
        print(
            json.dumps(
                {"error": f"wazuh indexer http {e.code}: {e.reason}", "detail": body}
            )
        )
        sys.exit(1)
    except Exception as e:  # noqa: BLE001 — der Agent braucht einen lesbaren Fehler
        print(f"wazuh_findings: {e!r}", file=sys.stderr)
        print(json.dumps({"error": f"wazuh indexer request failed: {e}"}))
        sys.exit(1)

    metrics, new_keys, cur_map = _build_metrics(
        cur_combos, prev_combos, window_minutes, compare_minutes
    )
    metrics = _finalize(
        metrics, cur_critical, new_keys, cur_map, critical_level, max_new_metrics
    )
    # Der Lauf soll sich selbst erklaeren: Trefferzahl beider Fenster mitgeben,
    # damit ein auffaelliger Wert nicht geraten werden muss.
    metrics["wazuh_compare_total"] = prev_total
    metrics["wazuh_findings_total"] = cur_total or metrics["wazuh_findings_total"]
    print(json.dumps(metrics))
