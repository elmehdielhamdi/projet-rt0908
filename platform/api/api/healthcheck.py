"""Contrôle de santé : `python -m api.healthcheck`, sain si `/api/health` répond 200."""

from __future__ import annotations

import sys
import urllib.request


def main() -> int:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/health", timeout=3) as response:
            return 0 if response.status == 200 else 1
    except OSError as exc:
        print(f"API injoignable : {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
