"""Point d'entrée du service `zigbee-sim` : une connexion MQTT qui publie tout et reçoit `zigbee2mqtt/+/get`."""

from __future__ import annotations

import os
import signal
import threading

import paho.mqtt.client as mqtt
from iotcommon.constants import MQTT_QOS, PERIODS_S
from iotcommon.logs import setup_logging
from iotcommon.mqtt import make_client, start, stop

from . import simctl
from .coordinator import Coordinator
from .nodes import build_nodes

USER = "zigbee-sim"
TICK_S = 0.2


def main() -> None:
    log = setup_logging(USER)
    period_s = PERIODS_S["zigbee"]
    awake_window_s = float(os.environ.get("ZB_AWAKE_WINDOW_S", "3"))

    nodes = build_nodes(awake_window_s=awake_window_s)
    for n in nodes:
        mode = "endormi par périodes" if n.sleepy else "toujours éveillé"
        log.info("nœud %s : IEEE %s, adresse réseau 0x%04x, %s", n.name, n.spec.ieee_address, n.spec.nwk, mode)

    client: mqtt.Client | None = None  # créé juste après : le coordinateur y accède à l'exécution

    def publish(topic: str, payload: str, retain: bool) -> None:
        client.publish(topic, payload, qos=MQTT_QOS, retain=retain)

    coordinator = Coordinator(
        nodes,
        publish,
        period_s=period_s,
        is_connected=lambda: client is not None and client.is_connected(),
    )
    client = make_client(
        USER,
        subscriptions=["zigbee2mqtt/+/get"],
        on_message=coordinator.handle_message,
        on_ready=lambda _c: coordinator.on_connected(),
    )

    simctl.serve(coordinator.execute)
    start(client)
    log.info("simulateur Zigbee démarré : période %g s, fenêtre d'éveil %g s", period_s, awake_window_s)

    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())

    while not stopping.wait(TICK_S):
        try:
            coordinator.tick()
        except Exception:  # une erreur ponctuelle ne doit pas arrêter la simulation
            log.exception("erreur dans la boucle de simulation")

    log.info("arrêt demandé")
    stop(client, USER)
    log.info("simulateur arrêté")


if __name__ == "__main__":
    main()
