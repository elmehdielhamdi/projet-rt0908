"""Modèle ZCL (Zigbee Cluster Library) des capteurs simulés.

Un nœud Zigbee expose des *endpoints* ; chaque endpoint porte des *clusters*
(groupes fonctionnels normalisés), et chaque cluster des *attributs* numérotés,
typés, qui contiennent des valeurs **brutes** (entiers dans l'unité du ZCL).

Le coordinateur lit ces valeurs brutes et les convertit en unités physiques,
exactement comme le font les convertisseurs de Zigbee2MQTT
(zigbee-herdsman-converters, fichier `fromZigbee.ts`) :

| Propriété     | Cluster                         | Attribut                            | Type    | Conversion        |
|---------------|---------------------------------|-------------------------------------|---------|-------------------|
| `battery`     | genPowerCfg 0x0001              | batteryPercentageRemaining 0x0021   | uint8   | brute / 2         |
| `temperature` | msTemperatureMeasurement 0x0402 | measuredValue 0x0000                | int16   | brute / 100       |
| `pressure`    | msPressureMeasurement 0x0403    | measuredValue 0x0000                | int16   | brute (hPa)       |
| `humidity`    | msRelativeHumidity 0x0405       | measuredValue 0x0000                | uint16  | brute / 100       |

Le modèle complet est documenté dans `MODELE_ZCL.md`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

# Tous les capteurs utilisent un seul endpoint applicatif, le n° 1
# (profil Home Automation 0x0104).
ENDPOINT = 1
PROFILE_ID = 0x0104

# Types de données ZCL utilisés, avec leurs bornes et la valeur réservée
# « mesure non disponible » (spécification ZCL, chapitre 2.6).
DATA_TYPES: dict[str, tuple[int, int, int]] = {
    # nom : (minimum, maximum, valeur invalide)
    "uint8": (0x00, 0xFF, 0xFF),
    "uint16": (0x0000, 0xFFFF, 0xFFFF),
    "int16": (-0x8000, 0x7FFF, -0x8000),
}

# Clusters exposés par les capteurs : identifiant -> nom Zigbee2MQTT.
CLUSTERS: dict[int, str] = {
    0x0000: "genBasic",
    0x0001: "genPowerCfg",
    0x0402: "msTemperatureMeasurement",
    0x0403: "msPressureMeasurement",
    0x0405: "msRelativeHumidity",
}

# Clusters d'entrée (serveur) de l'endpoint 1 d'un capteur, dans l'ordre de `bridge/devices`.
SENSOR_INPUT_CLUSTERS: tuple[int, ...] = (0x0000, 0x0001, 0x0402, 0x0403, 0x0405)

# Attributs du cluster genBasic utilisés pour décrire l'équipement.
BASIC_MANUFACTURER_NAME = 0x0004  # chaîne
BASIC_MODEL_IDENTIFIER = 0x0005  # chaîne
BASIC_POWER_SOURCE = 0x0007  # enum8 : 0x01 secteur, 0x03 pile

# Valeurs de genBasic.powerSource et texte affiché par Zigbee2MQTT dans `power_source`.
POWER_SOURCES = {0x00: "Unknown", 0x01: "Mains (single phase)", 0x03: "Battery", 0x04: "DC Source"}


@dataclass(frozen=True)
class Attribute:
    """Un attribut ZCL : cluster, identifiant, nom et type."""

    cluster_id: int
    attr_id: int
    name: str
    data_type: str

    @property
    def cluster_name(self) -> str:
        return CLUSTERS[self.cluster_id]

    @property
    def key(self) -> tuple[int, int]:
        """Clé de l'attribut dans la table d'un nœud : (cluster, attribut)."""
        return (self.cluster_id, self.attr_id)


@dataclass(frozen=True)
class Measurement:
    """Lien entre une propriété Zigbee2MQTT (`temperature`) et l'attribut ZCL qui la porte.

    `divisor` : valeur physique = valeur brute / divisor.
    """

    prop: str
    unit: str
    attribute: Attribute
    divisor: int

    def to_raw(self, value: float) -> int:
        """Valeur physique -> valeur brute ZCL (ce que fait le capteur).

        La valeur est arrondie puis bornée au type ZCL, en évitant la valeur
        réservée « non disponible ».
        """
        low, high, invalid = DATA_TYPES[self.attribute.data_type]
        if invalid == low:
            low += 1
        else:
            high -= 1
        return max(low, min(high, round(value * self.divisor)))

    def from_raw(self, raw: int) -> float | int:
        """Valeur brute ZCL -> valeur physique (ce que fait le coordinateur).

        Comme Zigbee2MQTT : division puis arrondi à 2 décimales. Une valeur
        entière reste un entier (`95` et non `95.0`), comme en JavaScript.
        """
        value = round(raw / self.divisor, 2)
        return int(value) if value.is_integer() else value


# Les quatre mesures du contrat (section 2), dans l'ordre du message d'état.
MEASUREMENTS: dict[str, Measurement] = {
    m.prop: m
    for m in (
        Measurement("temperature", "°C", Attribute(0x0402, 0x0000, "measuredValue", "int16"), 100),
        Measurement("humidity", "%", Attribute(0x0405, 0x0000, "measuredValue", "uint16"), 100),
        Measurement("pressure", "hPa", Attribute(0x0403, 0x0000, "measuredValue", "int16"), 1),
        Measurement("battery", "%", Attribute(0x0001, 0x0021, "batteryPercentageRemaining", "uint8"), 2),
    )
}


def raw_to_state(attributes: dict[tuple[int, int], int]) -> dict[str, float | int]:
    """Convertit la table d'attributs bruts d'un nœud en propriétés Zigbee2MQTT."""
    state: dict[str, float | int] = {}
    for prop, m in MEASUREMENTS.items():
        raw = attributes.get(m.attribute.key)
        _low, _high, invalid = DATA_TYPES[m.attribute.data_type]
        if raw is not None and raw != invalid:
            state[prop] = m.from_raw(raw)
    return state


# Options par défaut d'une commande ZCL, telles que zigbee-herdsman les écrit
# dans son message d'erreur (reprises pour un message d'échec réaliste).
_ZCL_OPTIONS = {
    "timeout": 10000,
    "disableResponse": False,
    "disableRecovery": False,
    "disableDefaultResponse": True,
    "direction": 0,
    "reservedBits": 0,
    "writeUndiv": False,
}


def read_failure_message(node_name: str, ieee: str, nwk: int, prop: str) -> str:
    """Message d'échec d'une lecture, au format de Zigbee2MQTT.

    Zigbee2MQTT (lib/extension/publish.ts) écrit :
        Publish 'get' '<propriété>' to '<nom>' failed: '<erreur>'
    et zigbee-herdsman (endpoint.ts) formule l'erreur :
        Error: ZCL command <ieee>/<endpoint> <cluster>.read([...], {...}) failed (<cause>)
    La cause d'un nœud endormi qui ne répond pas est « Delivery failed for '<adresse réseau>'. ».
    """
    attr = MEASUREMENTS[prop].attribute
    command = (
        f"ZCL command {ieee}/{ENDPOINT} {attr.cluster_name}.read("
        f"{json.dumps([attr.name])}, {json.dumps(_ZCL_OPTIONS, separators=(',', ':'))})"
    )
    error = f"Error: {command} failed (Delivery failed for '{nwk}'.)"
    return f"Publish 'get' '{prop}' to '{node_name}' failed: '{error}'"
