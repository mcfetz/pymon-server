"""Der Download-Endpunkt muss den Body so ausliefern, dass der Agent ihn byte-genau
zurueckschreiben kann.

Regression zum 13.12.2026: Der Endpunkt lieferte `Content-Type: text/plain` ohne charset.
`requests` dekodiert einen text/*-Body ohne charset nach RFC 2616 als ISO-8859-1; die zwei
Em-Dashes in der agent.py wurden damit zu 6 Bytes Mojibake (+3 Bytes je Zeichen). Der Agent
schrieb das Ergebnis als UTF-8 zurueck, sein Hash passte nie zum angebotenen Hash — und alle
11 Agenten luden sich im 2-Sekunden-Takt endlos selbst neu (pymon-server bei 46 % CPU).

Wichtig fuer den Testaufbau: ein Hash-Vergleich `sha256(Body) == /agent/version` genuegt NICHT.
Der Flask-Testclient liefert die Bytes korrekt, das Mojibake entsteht erst im Agenten beim
Dekodieren. Der Test bildet deshalb genau diesen Schritt nach — dekodieren mit dem deklarierten
charset (ohne Angabe: ISO-8859-1) und als UTF-8 zurueckschreiben.

Der charset im Header ist der Fix fuer die *laufenden* Agenten; die Byte-Rueckgabe in
`agent.py` (`resp.content`, binaeres Schreiben) macht den Pfad unabhaengig davon.

Run with:  venv/bin/python tests/test_agent_download_bytes.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import app  # noqa: E402

import routes.agents  # noqa: E402,F401


def _agent_roundtrip(body: bytes, content_type: str) -> bytes:
    """Was der Agent mit dem Body tut: dekodieren und als UTF-8 zurueckschreiben."""
    lowered = content_type.lower()
    if "charset=" in lowered:
        encoding = lowered.split("charset=", 1)[1].split(";")[0].strip().strip('"')
    else:
        # RFC 2616: text/* ohne charset gilt als ISO-8859-1. Genau das war der Fehler.
        encoding = "iso-8859-1"
    return body.decode(encoding).encode("utf-8")


def test_agent_roundtrip_is_byte_exact():
    resp = app.test_client().get("/agent/download")
    assert resp.status_code == 200, resp.status_code
    body = resp.data
    written = _agent_roundtrip(body, resp.headers.get("Content-Type", ""))
    assert written == body, (
        f"Rundlauf nicht byte-genau: {len(body)} -> {len(written)} Bytes — der Agent "
        "schreibt das zurueck und findet seinen Hash nie wieder (Endlosschleife)"
    )


def test_agent_source_is_non_ascii_so_the_roundtrip_matters():
    """Ohne Nicht-ASCII im Skript waere der charset-Fehler unsichtbar — dann hier nachziehen."""
    body = app.test_client().get("/agent/download").data
    assert body != body.decode("iso-8859-1").encode("utf-8"), (
        "agent.py enthaelt kein Nicht-ASCII mehr; die Aussage dieses Tests ist damit veraltet"
    )


def main():
    tests = [
        test_agent_roundtrip_is_byte_exact,
        test_agent_source_is_non_ascii_so_the_roundtrip_matters,
    ]
    ok = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"  FAIL  {t.__name__}: {exc}")
        else:
            print(f"  PASS  {t.__name__}")
            ok += 1
    print(f"\n{ok}/{len(tests)} bestanden")
    return 0 if ok == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
