"""Modèle ZCL des capteurs : clusters, attributs à valeurs brutes, conversions comme Zigbee2MQTT."""

from __future__ import annotations

from dataclasses import dataclass

# Endpoint applicatif unique, profil Home Automation 0x0104.
ENDPOINT = 1

# (minimum, maximum, valeur réservée « non disponible »), spécification ZCL 2.6.
DATA_TYPES: dict[str, tuple[int, int, int]] = {
    "uint8": (0x00, 0xFF, 0xFF),
    "uint16": (0x0000, 0xFFFF, 0xFFFF),
    "int16": (-0x8000, 0x7FFF, -0x8000),
}

# Identifiant de cluster -> nom Zigbee2MQTT.
CLUSTERS: dict[int, str] = {
    0x0000: "genBasic",
    0x0001: "genPowerCfg",
    0x0402: "msTemperatureMeasurement",
    0x0403: "msPressureMeasurement",
    0x0405: "msRelativeHumidity",
}

# Clusters d'entrée (serveur) de l'endpoint 1, dans l'ordre de `bridge/devices`.
SENSOR_INPUT_CLUSTERS: tuple[int, ...] = (0x0000, 0x0001, 0x0402, 0x0403, 0x0405)


@dataclass(frozen=True)
class Attribute:
    cluster_id: int
    attr_id: int
    name: str
    data_type: str

    @property
    def key(self) -> tuple[int, int]:
        return (self.cluster_id, self.attr_id)


@dataclass(frozen=True)
class Measurement:
    """Propriété Zigbee2MQTT et attribut ZCL qui la porte ; valeur physique = brute / divisor."""

    prop: str
    unit: str
    attribute: Attribute
    divisor: int

    def to_raw(self, value: float) -> int:
        """Côté capteur : arrondi et borné au type, sans tomber sur la valeur réservée."""
        low, high, invalid = DATA_TYPES[self.attribute.data_type]
        if invalid == low:
            low += 1
        else:
            high -= 1
        return max(low, min(high, round(value * self.divisor)))

    def from_raw(self, raw: int) -> float | int:
        """Côté coordinateur, comme Zigbee2MQTT : arrondi à 2 décimales, `95` et non `95.0`."""
        value = round(raw / self.divisor, 2)
        return int(value) if value.is_integer() else value


# Clusters 0x0402 température (0,01 °C), 0x0405 humidité (0,01 %), 0x0403 pression (hPa),
# 0x0001 attribut 0x0021 batterie (0,5 %) ; dans l'ordre du message d'état.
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
    """Attributs bruts -> propriétés Zigbee2MQTT, en sautant les valeurs « non disponible »."""
    state: dict[str, float | int] = {}
    for prop, m in MEASUREMENTS.items():
        raw = attributes.get(m.attribute.key)
        _low, _high, invalid = DATA_TYPES[m.attribute.data_type]
        if raw is not None and raw != invalid:
            state[prop] = m.from_raw(raw)
    return state


def read_failure_message(node_name: str, nwk: int, prop: str) -> str:
    """Message d'échec de lecture, au format de Zigbee2MQTT."""
    return f"Publish 'get' '{prop}' to '{node_name}' failed: 'Delivery failed for {nwk}'"
