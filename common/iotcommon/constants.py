"""Constantes du contrat (docs/contrats.md). Ne pas les recopier ailleurs."""

from __future__ import annotations

NETWORKS = ("lorawan", "zigbee", "thread")

# Période d'émission d'un nœud, en secondes, par réseau (contrat, section 1).
PERIODS_S = {"lorawan": 30, "zigbee": 15, "thread": 5}

# Plages valides, bornes incluses (contrat, section 2).
RANGES = {
    "temperature": (-40.0, 60.0),
    "humidity": (0.0, 100.0),
    "pressure": (900.0, 1100.0),
    "battery": (0.0, 100.0),
}
MEASURE_FIELDS = tuple(RANGES)

# Délai d'expiration d'une interrogation, en secondes (contrat, section 6).
QUERY_TIMEOUTS_S = {"lorawan": 75, "zigbee": 30, "thread": 10}

# États d'une interrogation et d'un nœud.
QUERY_STATES = ("envoyee", "en_attente", "reussie", "expiree")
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
LORAWAN_GATEWAYS = ("gw-01", "gw-02")

# LoRaWAN : ports applicatifs et commande d'interrogation (contrat, section 4.1).
LORAWAN_FPORT_MEASURE = 1
LORAWAN_FPORT_QUERY_REPLY = 2
LORAWAN_FPORT_QUERY_DOWN = 10
LORAWAN_CMD_READ_NOW = 0x01

# Thread : ressource CoAP exposée par chaque nœud (contrat, section 4.3).
THREAD_COAP_RESOURCE = "sensor"

# MQTT.
MQTT_HOST = "mosquitto"
MQTT_PORT = 1883
MQTT_QOS = 1

TOPIC_COUNTERS = "iot/compteurs"
TOPIC_REJECTS = "iot/rejets"
TOPIC_THREAD_NODES = "thread/reseau/noeuds"
TOPIC_Z2M_BRIDGE_STATE = "zigbee2mqtt/bridge/state"
TOPIC_Z2M_BRIDGE_DEVICES = "zigbee2mqtt/bridge/devices"
TOPIC_Z2M_BRIDGE_LOGGING = "zigbee2mqtt/bridge/logging"


def topic_measure(network: str, node: str) -> str:
    """Topic de la mesure normalisée d'un nœud."""
    return f"iot/{network}/{node}/mesure"


def topic_service_status(user: str) -> str:
    """Topic d'état (retenu) d'un service, identifié par son utilisateur MQTT."""
    return f"services/{user}/status"


def node_state(age_s: float | None, period_s: float) -> str:
    """État d'un nœud d'après l'âge de sa dernière mesure valide (contrat, section 1)."""
    if age_s is None or age_s >= 3 * period_s:
        return "perdu"
    if age_s >= 1.5 * period_s:
        return "en_retard"
    return "en_ligne"
