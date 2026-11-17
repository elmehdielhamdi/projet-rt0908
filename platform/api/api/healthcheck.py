"""Contrôle de santé du conteneur : `python -m api.healthcheck` (code 0 si sain).

Interroge `/api/health` en local. Le service est sain s'il répond 200 : il
sert alors le tableau de bord, même si la base ou le broker sont coupés (les
routes de données renvoient 503 et le tableau de bord l'affiche).
Module sans dépendance lourde : il est lancé souvent.
"""

from __future__ import annotations

import os
import sys
import urllib.request


def main() -> int:
    port = os.environ.get("TP_API_PORT", "8000")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as response:
            return 0 if response.status == 200 else 1
    except OSError as exc:
        print(f"API injoignable : {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
