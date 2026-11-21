"""Contrôle de santé : `python -m ingest.healthcheck` (0 si fichier de santé récent et MQTT connecté)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

# Écrit toutes les 5 s par le fil de traitement ; un fil bloqué cesse de l'écrire.
HEALTH_FILE = Path("/tmp/ingest-health.json")
MAX_AGE_S = 30


def main() -> int:
    try:
        state = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("fichier de santé absent ou illisible")
        return 1
    age = time.time() - float(state.get("time", 0))
    if age > MAX_AGE_S:
        print(f"fil de traitement inactif depuis {age:.0f} s")
        return 1
    if not state.get("mqtt"):
        print("non connecté au broker")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
