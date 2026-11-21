"""Point d'entrée : `python -m ingest`."""

from __future__ import annotations

import signal
import sys
import threading

from iotcommon import mqtt
from iotcommon.logs import setup_logging

from .adapters import SUBSCRIPTIONS
from .service import IngestService

MQTT_USER = "ingest"


def main() -> None:
    log = setup_logging("ingest")
    service = IngestService()

    client = mqtt.make_client(
        MQTT_USER, subscriptions=SUBSCRIPTIONS, on_message=service.on_mqtt_message, on_ready=service.on_connected
    )
    service.client = client

    # PID 1 du conteneur : sans ce gestionnaire, SIGTERM est ignoré (Docker tue au bout de 10 s).
    signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))

    worker = threading.Thread(target=service.run, name="traitement", daemon=True)
    worker.start()
    mqtt.start(client)
    log.info("ingestion démarrée, abonnements : %s", ", ".join(SUBSCRIPTIONS))
    worker.join()


if __name__ == "__main__":
    main()
