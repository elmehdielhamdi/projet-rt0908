"""Point d'entrée `python -m api` : un seul processus, car les interrogations vivent en mémoire."""

from __future__ import annotations

import logging

import uvicorn

from iotcommon.logs import setup_logging

from .app import create_app

PORT = 8000


def main() -> None:
    setup_logging("api")
    # Journaux d'uvicorn réduits aux avertissements (les nôtres sont en français).
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    config = uvicorn.Config(
        create_app(),
        host="0.0.0.0",
        port=PORT,
        log_config=None,  # garde la configuration de setup_logging
        access_log=False,
        proxy_headers=False,
    )
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
