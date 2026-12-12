"""Constantes partagées par les services : nœuds, plages, délais, topics."""

from __future__ import annotations

NETWORKS = ("lorawan", "zigbee", "thread")

PERIODS_S = {"lorawan": 30, "zigbee": 15, "thread": 5}

# Plages valides, bornes incluses.
RANGES = {
    "temperature": (-40.0, 60.0),
    "humidity": (0.0, 100.0),
    "pressure": (900.0, 1100.0),
    "battery": (0.0, 100.0),
}
MEASURE_FIELDS = tuple(RANGES)

QUERY_TIMEOUTS_S = {"lorawan": 75, "zigbee": 30, "thread": 10}

NODE_STATES = ("en_ligne", "en_retard", "perdu")

# Les dix nœuds : nom court -> (réseau, rôle affiché).
NODES = {
    "lora-01": ("lorawan", "Classe A"),
    "lora-02": ("lorawan", "Classe A"),
    "lora-03": ("lorawan", "Classe A"),
    "zb-01": ("zigbee", "Toujours éveillé"),
    "zb-02": ("zigbee", "Endormi par périodes"),
    "zb-03": ("zigbee", "Endormi par périodes"),
    "th-01": ("thread", "Leader"),
    "th-02": ("thread", "Routeur"),
    "th-03": ("thread", "Terminal"),
    "th-04": ("thread", "Terminal endormi"),
}

# LoRaWAN : ports applicatifs et commande d'interrogation.
LORAWAN_FPORT_MEASURE = 1
LORAWAN_FPORT_QUERY_REPLY = 2
LORAWAN_FPORT_QUERY_DOWN = 10
LORAWAN_CMD_READ_NOW = 0x01

# Thread : ressource CoAP exposée par chaque nœud.
THREAD_COAP_RESOURCE = "sensor"

MQTT_HOST = "mosquitto"
MQTT_PORT = 8883  # TLS
MQTT_QOS = 1

TOPIC_COUNTERS = "iot/compteurs"
TOPIC_Z2M_BRIDGE_DEVICES = "zigbee2mqtt/bridge/devices"
TOPIC_Z2M_BRIDGE_LOGGING = "zigbee2mqtt/bridge/logging"


def topic_measure(network: str, node: str) -> str:
    return f"iot/{network}/{node}/mesure"


def topic_service_status(user: str) -> str:
    """Topic d'état retenu (online/offline) d'un service."""
    return f"services/{user}/status"


def node_state(age_s: float | None, period_s: float) -> str:
    """État d'un nœud d'après l'âge de sa dernière mesure valide."""
    if age_s is None or age_s >= 3 * period_s:
        return "perdu"
    if age_s >= 1.5 * period_s:
        return "en_retard"
    return "en_ligne"
