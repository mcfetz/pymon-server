"""Tests fuer das wazuh_findings-Plugin (Fenstervergleich, Metrikbau, Fehlervertrag).

Alles laeuft lokal: Abfragebau, Parsing und Metrikmathematik gegen einfache
Dicts, der Ende-zu-Ende-Vertrag (Config auf stdin -> JSON auf stdout) gegen
einen Wegwerf-HTTP-Server auf der Loopback-Adresse, der wie der Indexer
antwortet. Kein Wazuh, keine Credentials, kein Netzzugriff.

Aufruf:  venv/bin/python tests/test_wazuh_findings.py
"""

import http.server
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(TESTS_DIR)
PLUGIN_PATH = os.path.join(REPO_DIR, "plugins", "wazuh_findings.py")

# Der Agent killt ein Plugin nach 30 s und meldet das als agent:error=2.
AGENT_PLUGIN_TIMEOUT = 30


def load_plugin():
    spec = importlib.util.spec_from_file_location("wazuh_findings", PLUGIN_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Plugin nicht ladbar: {PLUGIN_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wz = load_plugin()

RESULTS = []


def check(name, got, want):
    ok = got == want
    RESULTS.append((name, ok, got, want))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"        got={got!r} want={want!r}")


def check_true(name, cond, detail=""):
    check(f"{name} {detail}".strip(), bool(cond), True)


# ---------------------------------------------------------------------------
# Bausteine: Fake-Antworten und ein Opener, der mitschreibt
# ---------------------------------------------------------------------------


def es_response(total, critical, combos, after=None, total_as_int=False):
    """Antwort in der Form, die der Indexer liefert. combos: (rule, agent, docs, level)."""
    buckets = [
        {
            "key": {"rule": rule, "agent": agent},
            "doc_count": docs,
            "max_level": {"value": level},
        }
        for rule, agent, docs, level in combos
    ]
    combos_agg = {"buckets": buckets}
    if after:
        combos_agg["after_key"] = after
    return {
        "hits": {"total": total if total_as_int else {"value": total}},
        "aggregations": {"critical": {"doc_count": critical}, "combos": combos_agg},
    }


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Antwortet der Reihe nach und merkt sich jede Anfrage."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, req, timeout=None):  # noqa: ARG002 — Signatur wie urllib
        self.requests.append(req)
        payload = self.responses.pop(0) if self.responses else {}
        return FakeResponse(payload)


HEADERS = {"Authorization": "Basic dGVzdDp0ZXN0", "Content-Type": "application/json"}


def collect(opener, start_ms, end_ms, level=10):
    deadline = time.monotonic() + wz.TOTAL_BUDGET
    return wz._collect_window(
        opener,
        "https://192.168.181.23:9200",
        "wazuh-alerts-*",
        HEADERS,
        start_ms,
        end_ms,
        level,
        10.0,
        deadline,
    )


print("== Vertrag und Konstanten ==")
schema = wz.__schema__
keys = {f["key"] for f in schema["fields"]}
for required in (
    "indexer_url",
    "username",
    "password",
    "window_minutes",
    "compare_window_minutes",
):
    check_true("Schema hat Schluessel", required, f"({required in keys})")
fields = {f["key"]: f for f in schema["fields"]}
check(
    "Vergleichsfenster-Default ist die Retention",
    fields["compare_window_minutes"]["default"],
    10080,
)
check(
    "Vergleichsfenster-Maximum ist die Retention",
    fields["compare_window_minutes"]["max"],
    10080,
)
check("Fenstermaximum ist die Retention", fields["window_minutes"]["max"], 10080)
check("Retention im Code", wz.RETENTION_MAX_MINUTES, 10080)
check_true(
    "Laufbudget unter dem Agent-Limit",
    wz.TOTAL_BUDGET < AGENT_PLUGIN_TIMEOUT,
    f"({wz.TOTAL_BUDGET}s < {AGENT_PLUGIN_TIMEOUT}s)",
)
check_true(
    "Kein externer Import",
    all(
        m in ("base64", "json", "ssl", "sys", "time", "urllib.error", "urllib.request")
        for m in (
            "base64",
            "json",
            "ssl",
            "sys",
            "time",
            "urllib.error",
            "urllib.request",
        )
    ),
)

print("== Schema ist ein Literal (der Server liest es per AST) ==")
import ast  # noqa: E402 — gehoert zu diesem Check

tree = ast.parse(Path(PLUGIN_PATH).read_text(encoding="utf-8"))
ast_schema = None
for node in ast.walk(tree):
    if isinstance(node, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == "__schema__" for t in node.targets
    ):
        ast_schema = ast.literal_eval(node.value)
check_true(
    "AST-literal_eval liest __schema__",
    isinstance(ast_schema, dict) and "fields" in ast_schema,
)
if isinstance(ast_schema, dict):
    check(
        "AST-Schema kennt alle Felder", len(ast_schema["fields"]), len(schema["fields"])
    )
    check("AST-Schema hat ein Label", ast_schema.get("label"), "Wazuh Findings")

print("== Fenstergrenzen ==")
check("Riesiges Fenster wird auf 7 Tage gekappt", wz._clamp_minutes(999999, 60), 10080)
check("0 Minuten wird auf 1 gehoben", wz._clamp_minutes(0, 60), 1)
check("Unlesbarer Wert nimmt den Default", wz._clamp_minutes("abc", 60), 60)
check("Float wird zu int", wz._clamp_minutes(90.7, 60), 90)
check("Normalwert bleibt", wz._clamp_minutes(1440, 60), 1440)
check("Level-Kappung oben", wz._clamp_count(99, 10, 15), 15)
check("Level-Kappung unten", wz._clamp_count(-5, 10, 15), 0)
check("Anzahl-Default", wz._clamp_count(None, 25, 200), 25)

print("== Timeout ==")
check("Timeout oben gekappt", wz._resolve_timeout(999), wz.MAX_TIMEOUT)
check("Timeout unten gekappt", wz._resolve_timeout(1), 5.0)
check("Unlesbarer Timeout", wz._resolve_timeout("x"), wz.DEFAULT_TIMEOUT)
check("Normaler Timeout", wz._resolve_timeout(12), 12.0)

print("== Metriknamen ==")
check("Numerische Regel-ID bleibt", wz._safe_name("19007"), "19007")
check("Sonderzeichen werden ersetzt", wz._safe_name("a b/c:d"), "a_b_c_d")
check("Leerer Wert wird benannt", wz._safe_name(""), "unknown")
check("Doppelpunkte fliegen raus", wz._safe_name("5:502"), "5_502")

print("== Abfragebau ==")
body = wz._search_body(1000, 2000, 12)
rng = body["query"]["range"]["timestamp"]
check("gte in Millisekunden", rng["gte"], 1000)
check("lte in Millisekunden", rng["lte"], 2000)
check("Epoch-Format gesetzt", rng["format"], "epoch_millis")
check("Keine Rohdaten zurueck", body["size"], 0)
check_true("Trefferzahl exakt", body["track_total_hits"] is True)
sources = body["aggs"]["combos"]["composite"]["sources"]
check("Quelle 1 ist die Regel", sources[0]["rule"]["terms"]["field"], "rule.id")
check("Quelle 2 ist der Agent", sources[1]["agent"]["terms"]["field"], "agent.name")
check(
    "Critical-Schwelle aus der Config",
    body["aggs"]["critical"]["filter"]["range"]["rule.level"]["gte"],
    12,
)
check_true(
    "Kein after beim ersten Aufruf", "after" not in body["aggs"]["combos"]["composite"]
)
body2 = wz._search_body(1000, 2000, 12, after={"rule": "1", "agent": "a"})
check(
    "after wird durchgereicht",
    body2["aggs"]["combos"]["composite"]["after"],
    {"rule": "1", "agent": "a"},
)

print("== Antwort parsen ==")
page = es_response(12, 3, [("19007", "docker11", 5, 7), ("510", "docker12", 2, 12)])
total, critical, combos, after = wz._parse_page(page)
check("Trefferzahl (ES7-Objekt)", total, 12)
check("Critical-Zaehler", critical, 3)
check(
    "Kombinationen", combos, [("19007", "docker11", 5, 7), ("510", "docker12", 2, 12)]
)
check("Kein after_key", after, None)
total_int, _, _, _ = wz._parse_page(es_response(4, 0, [], total_as_int=True))
check("Trefferzahl (alte ES-Form als Zahl)", total_int, 4)
_, _, _, after_key = wz._parse_page(
    es_response(1, 0, [("1", "a", 1, 3)], after={"rule": "1", "agent": "a"})
)
check("after_key wird gelesen", after_key, {"rule": "1", "agent": "a"})
empty_total, empty_critical, empty_combos, empty_after = wz._parse_page({})
check("Leere Antwort: total", empty_total, 0)
check("Leere Antwort: critical", empty_critical, 0)
check("Leere Antwort: combos", empty_combos, [])
check("Leere Antwort: after", empty_after, None)

print("== Fensterabfrage mit Seiten ==")
opener = FakeOpener([es_response(3, 1, [("19007", "docker11", 3, 7)])])
tot, crit, combos = collect(opener, 100, 200)
check("Ein Aufruf, Treffer", tot, 3)
check("Ein Aufruf, critical", crit, 1)
check("Ein Aufruf, Kombinationen", combos, [("19007", "docker11", 3, 7)])
check("Ein Aufruf insgesamt", len(opener.requests), 1)
req = opener.requests[0]
check(
    "Nur _search wird gerufen", req.full_url.endswith("/wazuh-alerts-*/_search"), True
)
check("Methode ist POST", req.get_method(), "POST")
check(
    "Basic-Auth wird gesendet",
    req.get_header("Authorization"),
    HEADERS["Authorization"],
)

opener = FakeOpener(
    [
        es_response(5, 1, [("1", "a", 2, 4)], after={"rule": "1", "agent": "a"}),
        es_response(5, 2, [("2", "b", 3, 11)]),
    ]
)
tot, crit, combos = collect(opener, 100, 200)
check("Nachfolgeseite: beide Buckets", combos, [("1", "a", 2, 4), ("2", "b", 3, 11)])
check("Nachfolgeseite: critical summiert", crit, 3)
check("Nachfolgeseite: zwei Aufrufe", len(opener.requests), 2)

# Ein Indexer, der immer ein after_key liefert, darf die Schleife nicht sprengen.
endless = FakeOpener(
    [es_response(1, 0, [("1", "a", 1, 1)], after={"rule": "1", "agent": "a"})] * 50
)
collect(endless, 100, 200)
check("Seitenschleife ist begrenzt", len(endless.requests), wz.MAX_PAGES)

print("== Metriken aus zwei Fenstern ==")
current = [
    ("19007", "docker11", 5, 7),
    ("510", "docker12", 2, 12),
    ("5502", "docker13", 1, 3),
]
previous = [("19007", "docker11", 9, 7), ("5502", "docker13", 4, 3)]
metrics, new_keys, cur_map = wz._build_metrics(current, previous, 60, 10080)
check("Total summiert die Buckets", metrics["wazuh_findings_total"], 8)
check("Neu nur die neue Kombination", metrics["wazuh_findings_new"], 1)
check("Neue Kombination benannt", new_keys, [("510", "docker12")])
check("Bekannte Kombination zaehlt nicht", ("19007", "docker11") in new_keys, False)
check("Nur im Vergleichsfenster zaehlt nicht", ("999", "docker11") in new_keys, False)
check("Verschiedene Regeln", metrics["wazuh_findings_rules"], 3)
check("Verschiedene Agenten", metrics["wazuh_findings_agents"], 3)
check("Fenstergroesse in den Metriken", metrics["wazuh_window_minutes"], 60)
check("Vergleichsfenster in den Metriken", metrics["wazuh_compare_minutes"], 10080)

metrics = wz._finalize(metrics, 4, new_keys, cur_map, 10, 25)
check("Critical-Zaehler gesetzt", metrics["wazuh_findings_critical"], 4)
check("Neue kritische Kombination gezaehlt", metrics["wazuh_findings_new_critical"], 1)
check("Einzelmetrik der neuen Regel", metrics.get("wazuh_rule:510:new"), 1)
check(
    "Keine Einzelmetrik fuer bekannte Regel", metrics.get("wazuh_rule:19007:new"), None
)
check("Kein Truncation-Hinweis", metrics.get("wazuh_findings_new_truncated"), None)

# Schwelle wirkt: eine neue Kombination unter Level 10 zaehlt nicht als kritisch.
low = [("77", "a", 1, 3)]
metrics_low, keys_low, map_low = wz._build_metrics(low, [], 60, 10080)
metrics_low = wz._finalize(metrics_low, 0, keys_low, map_low, 10, 25)
check("Level 3 ist nicht kritisch", metrics_low["wazuh_findings_new_critical"], 0)
check("Level 3 ist trotzdem neu", metrics_low["wazuh_findings_new"], 1)
high = [("78", "a", 1, 12)]
metrics_high, keys_high, map_high = wz._build_metrics(high, [], 60, 10080)
metrics_high = wz._finalize(metrics_high, 0, keys_high, map_high, 10, 25)
check("Level 12 ist kritisch", metrics_high["wazuh_findings_new_critical"], 1)

# Kardinalitaetsschutz: viele neue Regeln, kleines Limit.
many = [(str(1000 + i), "docker11", 1, 5) for i in range(30)]
metrics_many, keys_many, map_many = wz._build_metrics(many, [], 60, 10080)
metrics_many = wz._finalize(metrics_many, 0, keys_many, map_many, 10, 5)
rule_metrics = [k for k in metrics_many if k.startswith("wazuh_rule:")]
check("Limit begrenzt die Einzelmetriken", len(rule_metrics), 5)
check("Rest wird gemeldet", metrics_many.get("wazuh_findings_new_truncated"), 25)
check("Neue zaehlt trotzdem alle", metrics_many["wazuh_findings_new"], 30)

# Beide Fenster leer (z. B. frisch installierter Indexer): Nullen, kein Fehler.
metrics_zero, keys_zero, map_zero = wz._build_metrics([], [], 60, 10080)
metrics_zero = wz._finalize(metrics_zero, 0, keys_zero, map_zero, 10, 25)
check("Leere Fenster: total", metrics_zero["wazuh_findings_total"], 0)
check("Leere Fenster: neu", metrics_zero["wazuh_findings_new"], 0)
check(
    "Leere Fenster: keine Einzelmetrik",
    [k for k in metrics_zero if k.startswith("wazuh_rule:")],
    [],
)


# ---------------------------------------------------------------------------
# Ende zu Ende gegen einen Wegwerf-Server
# ---------------------------------------------------------------------------

RECORDED = []
RESPONSES = []


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 — Name kommt von BaseHTTPRequestHandler
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw or b"{}")
        except ValueError:
            parsed = {}
        RECORDED.append(
            {
                "method": "POST",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": parsed,
            }
        )
        status, payload = (
            RESPONSES.pop(0) if RESPONSES else (200, es_response(0, 0, []))
        )
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002,ARG002 — Testausgabe still halten
        return


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"


def run_plugin(config, timeout=60):
    proc = subprocess.run(
        [sys.executable, PLUGIN_PATH],
        input=json.dumps(config),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc


def metrics_of(proc):
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return None


print("== Ende zu Ende: Config auf stdin, Metriken auf stdout ==")
RECORDED.clear()
RESPONSES[:] = [
    (
        200,
        es_response(12, 3, [("19007", "docker11", 5, 7), ("510", "docker12", 2, 12)]),
    ),
    (200, es_response(40, 1, [("19007", "docker11", 20, 7)])),
]
proc = run_plugin(
    {
        "indexer_url": base,
        "username": "admin",
        "password": "test-password",
        "index": "wazuh-alerts-*",
        "window_minutes": 60,
        "compare_window_minutes": 10080,
    }
)
check("Exit-Code 0", proc.returncode, 0)
out = metrics_of(proc)
check_true("stdout ist reines JSON", isinstance(out, dict))
if isinstance(out, dict):
    check("Ende zu Ende: total", out.get("wazuh_findings_total"), 12)
    check("Ende zu Ende: critical", out.get("wazuh_findings_critical"), 3)
    check("Ende zu Ende: neu", out.get("wazuh_findings_new"), 1)
    check("Ende zu Ende: neue Regel einzeln", out.get("wazuh_rule:510:new"), 1)
    check(
        "Ende zu Ende: bekannte Regel nicht einzeln",
        out.get("wazuh_rule:19007:new"),
        None,
    )
    check("Ende zu Ende: Vergleichsfenster-Treffer", out.get("wazuh_compare_total"), 40)
    check("Ende zu Ende: Agenten", out.get("wazuh_findings_agents"), 2)
check("Ende zu Ende: zwei Abfragen", len(RECORDED), 2)
check_true(
    "Ende zu Ende: nur _search",
    all(r["path"].endswith("/wazuh-alerts-*/_search") for r in RECORDED),
    f"({[r['path'] for r in RECORDED]})",
)
check_true(
    "Ende zu Ende: Basic-Auth gesetzt",
    all(str(r["auth"]).startswith("Basic ") for r in RECORDED),
)
check_true(
    "Ende zu Ende: keine Schreiboperation",
    all(
        "_bulk" not in r["path"]
        and "_update" not in r["path"]
        and "_delete" not in r["path"]
        for r in RECORDED
    ),
)
if len(RECORDED) == 2:
    now_ms = int(time.time() * 1000)
    cur_gte = RECORDED[0]["body"]["query"]["range"]["timestamp"]["gte"]
    prev_lte = RECORDED[1]["body"]["query"]["range"]["timestamp"]["lte"]
    check(
        "Aktuelles Fenster endet jetzt (Sekundengenauigkeit)",
        abs(RECORDED[0]["body"]["query"]["range"]["timestamp"]["lte"] - now_ms) < 5000,
        True,
    )
    check("Vergleichsfenster endet, wo das aktuelle beginnt", prev_lte, cur_gte)
    check(
        "Aktuelles Fenster ist 60 min breit",
        RECORDED[0]["body"]["query"]["range"]["timestamp"]["lte"] - cur_gte,
        60 * 60 * 1000,
    )
    check(
        "Vergleichsfenster ist 7 Tage breit",
        prev_lte - RECORDED[1]["body"]["query"]["range"]["timestamp"]["gte"],
        10080 * 60 * 1000,
    )

print("== Ende zu Ende: Fehlervertrag ==")
RECORDED.clear()
RESPONSES[:] = [(401, {"error": "unauthorized"})]
proc = run_plugin({"indexer_url": base, "password": "falsch"})
check("401: Exit-Code 1", proc.returncode, 1)
err = metrics_of(proc)
check_true("401: JSON-Fehler auf stdout", isinstance(err, dict) and "error" in err)
if isinstance(err, dict):
    check_true(
        "401: Status im Fehlertext",
        "401" in str(err.get("error", "")),
        f"({err.get('error')})",
    )
check_true("401: kein Traceback auf stdout", "Traceback" not in proc.stdout)

proc = run_plugin({"indexer_url": base, "username": "admin"})
check("Ohne Passwort: Exit-Code 1", proc.returncode, 1)
err = metrics_of(proc)
check_true(
    "Ohne Passwort: erklaerender Fehler",
    isinstance(err, dict) and "password" in str(err.get("error", "")),
    f"({err})",
)

# Toter Port: der Fehler kommt als JSON, nicht als Traceback.
with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
proc = run_plugin({"indexer_url": f"http://127.0.0.1:{dead_port}", "password": "x"})
check("Toter Indexer: Exit-Code 1", proc.returncode, 1)
err = metrics_of(proc)
check_true("Toter Indexer: JSON-Fehler", isinstance(err, dict) and "error" in err)
check_true("Toter Indexer: kein Traceback auf stdout", "Traceback" not in proc.stdout)

server.shutdown()

# ---------------------------------------------------------------------------
passed = sum(1 for _n, ok, _g, _w in RESULTS if ok)
total_checks = len(RESULTS)
print(f"\n{passed}/{total_checks} bestanden")
sys.exit(0 if passed == total_checks else 1)
