"""Point d'entrée : `python -m ingest`."""

from __future__ import annotations

import signal
import threading

from iotcommon import mqtt
from iotcommon.logs import setup_logging

from .adapters import SUBSCRIPTIONS
from .service import IngestService

MQTT_USER = "ingest"


def main() -> None:
    log = setup_logging("ingest")
    service = IngestService()

    # Client commun (identifiant fixe tp-ingest, session persistante, QoS 1,
    # réabonnement et dernière volonté). On reprend la main sur la réception
    # pour acquitter chaque message seulement après son stockage.
    client = mqtt.make_client(MQTT_USER, subscriptions=SUBSCRIPTIONS, on_ready=service.on_connected)
    client.manual_ack_set(True)
    client.on_message = service.on_mqtt_message
    service.client = client

    def request_stop(signum: int, _frame: object) -> None:
        log.info("signal %s reçu, arrêt en cours", signal.Signals(signum).name)
        service.stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    worker = threading.Thread(target=service.run, name="traitement", daemon=True)
    worker.start()
    mqtt.start(client)
    log.info("ingestion démarrée, abonnements : %s", ", ".join(SUBSCRIPTIONS))

    while not service.stopping.wait(1):
        pass

    # Arrêt propre en moins de 10 s : le fil de traitement termine le message en
    # cours (5 s au plus), puis on publie « offline » et on ferme la connexion.
    # Les messages non acquittés restent dans la session du broker.
    worker.join(timeout=5)
    mqtt.stop(client, MQTT_USER)
    log.info("ingestion arrêtée")


if __name__ == "__main__":
    main()
