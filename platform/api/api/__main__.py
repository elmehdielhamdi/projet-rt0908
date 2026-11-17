"""Point d'entrée : `python -m api` (un seul processus uvicorn, port 8000).

Un seul processus, car l'état des interrogations en cours et la liste des
clients du flux SSE sont gardés en mémoire.

Arrêt sur SIGTERM : uvicorn attend la fin des réponses en cours avant
d'arrêter l'application ; or un flux SSE ne finit jamais de lui-même. On
intercepte donc le signal pour fermer d'abord tous les flux, puis uvicorn
termine normalement (arrêt mesuré en moins de 10 s, voir NOTES.md).
"""

from __future__ import annotations

import logging
import os

import uvicorn

from iotcommon.logs import setup_logging

from .app import create_app
from .service import Platform

PORT = int(os.environ.get("TP_API_PORT", "8000"))


class Server(uvicorn.Server):
    """Serveur uvicorn qui ferme les flux SSE dès la réception du signal d'arrêt."""

    def __init__(self, config: uvicorn.Config, platform: Platform) -> None:
        super().__init__(config)
        self.platform = platform

    def handle_exit(self, sig, frame) -> None:  # appelé par le gestionnaire de signal
        logging.getLogger("api").info("signal %s reçu, arrêt en cours", sig)
        loop = self.platform.loop
        if loop is not None and not loop.is_closed():
            # Un gestionnaire de signal ne doit pas manipuler asyncio directement.
            loop.call_soon_threadsafe(self.platform.begin_shutdown)
        super().handle_exit(sig, frame)


def main() -> None:
    setup_logging("api")
    # Journaux d'uvicorn réduits aux avertissements (les nôtres sont en français).
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    platform = Platform()
    config = uvicorn.Config(
        create_app(platform),
        host="0.0.0.0",
        port=PORT,
        log_config=None,  # garde la configuration de setup_logging
        access_log=False,
        timeout_graceful_shutdown=5,  # filet de sécurité si une réponse traîne
        proxy_headers=False,
    )
    Server(config, platform).run()


if __name__ == "__main__":
    main()
