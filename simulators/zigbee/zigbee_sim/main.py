"""Point d'entrée du service `zigbee-sim`.

Deux connexions MQTT, toutes deux avec l'utilisateur `zigbee-sim` :

1. le client principal, créé par `iotcommon.mqtt` (identifiant `tp-zigbee-sim`,
   session persistante, dernière volonté `offline` sur
   `services/zigbee-sim/status`, reconnexion sans fin) : il publie tout et
   reçoit les demandes `zigbee2mqtt/+/get` ;
2. une connexion « pont » (`tp-zigbee-sim-bridge`) dont le seul rôle est de
   porter la dernière volonté de Zigbee2MQTT : `{"state":"offline"}` retenu sur
   `zigbee2mqtt/bridge/state`. Une connexion MQTT n'a qu'une dernière volonté :
   il en faut donc deux pour respecter à la fois la section 11 du contrat et
   le format de Zigbee2MQTT (voir NOTES.md).
"""

from __future__ import annotations

import os
import signal
import threading

import paho.mqtt.client as mqtt
from iotcommon.constants import MQTT_QOS, PERIODS_S, TOPIC_Z2M_BRIDGE_STATE
from iotcommon.logs import setup_logging
from iotcommon.mqtt import make_client, start, stop
from iotcommon.secrets import read_secret

from .control import ControlServer
from .coordinator import OFFLINE, ONLINE, Coordinator
from .nodes import build_nodes

USER = "zigbee-sim"
TICK_S = 0.2  # pas de la boucle principale


def make_bridge_client(log) -> mqtt.Client:
    """Connexion qui porte la dernière volonté `bridge/state` = offline."""
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"tp-{USER}-bridge", clean_session=True)
    client.username_pw_set(USER, read_secret(f"mqtt/{USER}"))
    client.will_set(TOPIC_Z2M_BRIDGE_STATE, OFFLINE, qos=MQTT_QOS, retain=True)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def on_connect(c, _userdata, _flags, reason_code, _properties):
        if reason_code.is_failure:
            log.warning("connexion « pont » refusée : %s", reason_code)
            return
        c.publish(TOPIC_Z2M_BRIDGE_STATE, ONLINE, qos=MQTT_QOS, retain=True)
        log.info("bridge/state publié : online")

    client.on_connect = on_connect
    return client


def main() -> None:
    log = setup_logging(USER)
    period_s = float(os.environ.get("ZB_PERIOD_S", PERIODS_S["zigbee"]))
    awake_window_s = float(os.environ.get("ZB_AWAKE_WINDOW_S", "3"))
    seed = os.environ.get("ZB_SEED")

    nodes = build_nodes(awake_window_s=awake_window_s, seed=int(seed) if seed else None)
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
    bridge = make_bridge_client(log)

    control = ControlServer(coordinator.execute)
    control.start()
    start(bridge)
    start(client)
    log.info("simulateur Zigbee démarré : période %g s, fenêtre d'éveil %g s", period_s, awake_window_s)

    # Arrêt propre sur SIGTERM (docker stop) ou SIGINT (Ctrl+C).
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())

    while not stopping.wait(TICK_S):
        try:
            coordinator.tick()
        except Exception:  # une erreur ponctuelle ne doit pas arrêter la simulation
            log.exception("erreur dans la boucle de simulation")

    log.info("arrêt demandé")
    control.stop()
    # Comme Zigbee2MQTT : bridge/state passe à offline juste avant l'arrêt.
    try:
        bridge.publish(TOPIC_Z2M_BRIDGE_STATE, OFFLINE, qos=MQTT_QOS, retain=True).wait_for_publish(timeout=2)
    except Exception:
        pass
    bridge.disconnect()
    bridge.loop_stop()
    stop(client, USER)
    log.info("simulateur arrêté")


if __name__ == "__main__":
    main()
