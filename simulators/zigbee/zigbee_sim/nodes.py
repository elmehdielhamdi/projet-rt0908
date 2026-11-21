"""Nœuds Zigbee simulés (sans MQTT) : attributs ZCL, mesures et sommeil, avec `now` en argument pour les tests."""

from __future__ import annotations

import random
from dataclasses import dataclass

from . import zcl

# Température publiée par `simctl bad` : hors de la plage valide (−40 à 60 °C).
BAD_TEMPERATURE_C = 84.2


@dataclass(frozen=True)
class WalkParams:
    sigma: float
    low: float
    high: float


# Pas gaussien d'écart type sigma, rappel de 5 % vers la valeur de départ, puis borne.
WALKS = {
    "temperature": WalkParams(sigma=0.15, low=-10.0, high=40.0),
    "humidity": WalkParams(sigma=0.6, low=10.0, high=95.0),
    "pressure": WalkParams(sigma=0.4, low=960.0, high=1050.0),
}
MEAN_REVERSION = 0.05


@dataclass(frozen=True)
class NodeSpec:
    name: str
    ieee: int  # adresse IEEE (EUI-64), 64 bits, fixée en usine
    nwk: int  # adresse réseau courte, 16 bits, attribuée à l'association
    sleepy: bool
    phase_s: float  # décalage de la première émission, pour étaler les nœuds
    temperature: float  # valeurs de départ de l'environnement
    humidity: float
    pressure: float
    battery: float
    battery_drain: float  # % par mesure
    lqi: int  # qualité de lien moyenne (0 à 255)

    @property
    def ieee_address(self) -> str:
        """Format Zigbee2MQTT : `0x` + 16 chiffres hexadécimaux minuscules."""
        return f"0x{self.ieee:016x}"


DEFAULT_SPECS = (
    NodeSpec("zb-01", 0x00158D0001A2B301, 0x4F21, sleepy=False, phase_s=1.0,
             temperature=21.5, humidity=45.0, pressure=1013.0, battery=97.0, battery_drain=0.02, lqi=210),
    NodeSpec("zb-02", 0x00158D0001A2B302, 0x8C3A, sleepy=True, phase_s=6.0,
             temperature=18.0, humidity=60.0, pressure=1009.0, battery=84.0, battery_drain=0.005, lqi=150),
    NodeSpec("zb-03", 0x00158D0001A2B303, 0xB1D7, sleepy=True, phase_s=11.0,
             temperature=8.5, humidity=78.0, pressure=1016.0, battery=63.0, battery_drain=0.005, lqi=95),
)


class SensorNode:
    """Capteur Zigbee simulé (terminal sur pile)."""

    def __init__(self, spec: NodeSpec, *, awake_window_s: float):
        self.spec = spec
        self.awake_window_s = awake_window_s
        self.rng = random.Random()

        self._env = {
            "temperature": spec.temperature,
            "humidity": spec.humidity,
            "pressure": spec.pressure,
            "battery": spec.battery,
        }

        # (cluster, attribut) -> valeur brute.
        self.attributes: dict[tuple[int, int], int] = {}
        self._write_measurements()

        self.running = True
        self.forced_sleep_until: float | None = None  # fin d'un `simctl sleep`
        self.awake_until = 0.0  # fin de la fenêtre d'éveil (nœud endormi par périodes)
        self.bad_pending = False
        self.next_report_at = 0.0
        self.last_payload: str | None = None  # pour `simctl duplicate`
        self.last_seen: str | None = None

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def sleepy(self) -> bool:
        return self.spec.sleepy

    def forced_asleep(self, now: float) -> bool:
        """Vrai pendant un sommeil forcé par `simctl sleep`."""
        if self.forced_sleep_until is not None and now >= self.forced_sleep_until:
            self.forced_sleep_until = None
        return self.forced_sleep_until is not None

    def can_report(self, now: float) -> bool:
        """Un nœud endormi par périodes se réveille pour émettre : seuls l'arrêt et le sommeil forcé l'empêchent."""
        return self.running and not self.forced_asleep(now)

    def is_awake(self, now: float) -> bool:
        """Le nœud répond-il à une lecture d'attribut ?"""
        if not self.can_report(now):
            return False
        if not self.sleepy:
            return True
        return now < self.awake_until

    def on_wake(self, now: float) -> None:
        if self.sleepy:
            self.awake_until = now + self.awake_window_s

    def force_sleep(self, now: float, seconds: float) -> None:
        self.forced_sleep_until = now + seconds
        self.awake_until = 0.0

    def wake(self, now: float) -> None:
        self.forced_sleep_until = None
        self.on_wake(now)

    def state_label(self, now: float) -> str:
        if not self.running:
            return "arrêté"
        if self.forced_asleep(now):
            return f"sommeil forcé (reste {self.forced_sleep_until - now:.0f} s)"
        if not self.sleepy:
            return "éveillé"
        if now < self.awake_until:
            return f"éveillé (fenêtre, reste {self.awake_until - now:.1f} s)"
        return "endormi"

    def measure(self) -> None:
        """L'environnement évolue, le capteur écrit ses attributs bruts."""
        for prop, walk in WALKS.items():
            start = getattr(self.spec, prop)
            value = self._env[prop]
            value += MEAN_REVERSION * (start - value) + self.rng.gauss(0.0, walk.sigma)
            self._env[prop] = max(walk.low, min(walk.high, value))
        self._env["battery"] = max(0.0, self._env["battery"] - self.spec.battery_drain)
        self._write_measurements()

        if self.bad_pending:
            m = zcl.MEASUREMENTS["temperature"]
            self.attributes[m.attribute.key] = m.to_raw(BAD_TEMPERATURE_C)
            self.bad_pending = False

    def _write_measurements(self) -> None:
        for prop, m in zcl.MEASUREMENTS.items():
            self.attributes[m.attribute.key] = m.to_raw(self._env[prop])

    def read_attributes(self, attributes: list[zcl.Attribute]) -> dict[tuple[int, int], int]:
        """ZCL « Read Attributes » : valeurs brutes."""
        return {a.key: self.attributes[a.key] for a in attributes}

    def link_quality(self) -> int:
        return max(0, min(255, self.spec.lqi + self.rng.randint(-12, 12)))


def build_nodes(*, awake_window_s: float) -> list[SensorNode]:
    return [SensorNode(spec, awake_window_s=awake_window_s) for spec in DEFAULT_SPECS]
