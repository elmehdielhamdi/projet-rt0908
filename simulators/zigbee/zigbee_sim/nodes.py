"""Nœuds Zigbee simulés : identité, attributs ZCL, mesures et sommeil.

Un nœud ne connaît pas MQTT. Il tient :
- son identité réseau (adresse IEEE sur 64 bits, adresse réseau sur 16 bits) ;
- sa table d'attributs ZCL, avec des valeurs **brutes** ;
- l'environnement physique simulé (température « réelle », etc.), qu'il
  mesure et écrit dans ses attributs à chaque mesure ;
- son état de simulation : en marche ou arrêté, sommeil forcé, fenêtre d'éveil.

Toutes les méthodes liées au temps reçoivent l'instant `now` (horloge
monotone, en secondes) en argument : la logique de sommeil se teste ainsi
sans attendre.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from . import zcl

# Température publiée par `simctl bad` : hors de la plage valide (−40 à 60 °C).
BAD_TEMPERATURE_C = 84.2


@dataclass(frozen=True)
class WalkParams:
    """Paramètres de la marche aléatoire bornée d'une grandeur physique."""

    sigma: float  # écart type du pas aléatoire
    low: float  # borne basse plausible
    high: float  # borne haute plausible


# Marche aléatoire : à chaque mesure, la valeur fait un pas gaussien et revient
# doucement vers sa valeur de départ (rappel de 5 %), puis elle est bornée.
# Les bornes sont plausibles et restent dans les plages du contrat.
WALKS = {
    "temperature": WalkParams(sigma=0.15, low=-10.0, high=40.0),
    "humidity": WalkParams(sigma=0.6, low=10.0, high=95.0),
    "pressure": WalkParams(sigma=0.4, low=960.0, high=1050.0),
}
MEAN_REVERSION = 0.05


@dataclass(frozen=True)
class NodeSpec:
    """Description fixe d'un nœud."""

    name: str
    ieee: int  # adresse IEEE (EUI-64), 64 bits, fixée en usine
    nwk: int  # adresse réseau courte, 16 bits, attribuée à l'association
    sleepy: bool  # True : terminal endormi par périodes
    phase_s: float  # décalage de la première émission, pour étaler les nœuds
    temperature: float  # valeurs de départ de l'environnement
    humidity: float
    pressure: float
    battery: float
    battery_drain: float  # baisse de batterie par mesure, en %
    lqi: int  # qualité de lien moyenne vue par le coordinateur (0 à 255)

    @property
    def ieee_address(self) -> str:
        """Adresse IEEE au format Zigbee2MQTT : `0x` + 16 chiffres hexadécimaux minuscules."""
        return f"0x{self.ieee:016x}"


# Les trois nœuds du contrat (section 1). Adresses fixes et fictives.
DEFAULT_SPECS = (
    NodeSpec("zb-01", 0x00158D0001A2B301, 0x4F21, sleepy=False, phase_s=1.0,
             temperature=21.5, humidity=45.0, pressure=1013.0, battery=97.0, battery_drain=0.02, lqi=210),
    NodeSpec("zb-02", 0x00158D0001A2B302, 0x8C3A, sleepy=True, phase_s=6.0,
             temperature=18.0, humidity=60.0, pressure=1009.0, battery=84.0, battery_drain=0.005, lqi=150),
    NodeSpec("zb-03", 0x00158D0001A2B303, 0xB1D7, sleepy=True, phase_s=11.0,
             temperature=8.5, humidity=78.0, pressure=1016.0, battery=63.0, battery_drain=0.005, lqi=95),
)


class SensorNode:
    """Un capteur Zigbee simulé (terminal, alimenté par pile)."""

    def __init__(self, spec: NodeSpec, *, awake_window_s: float, rng: random.Random | None = None):
        self.spec = spec
        self.awake_window_s = awake_window_s
        self.rng = rng or random.Random()

        # Environnement physique simulé (valeurs réelles, en flottants).
        self._env = {
            "temperature": spec.temperature,
            "humidity": spec.humidity,
            "pressure": spec.pressure,
            "battery": spec.battery,
        }

        # Table des attributs ZCL : (cluster, attribut) -> valeur brute.
        self.attributes: dict[tuple[int, int], int | str] = {
            (0x0000, zcl.BASIC_MANUFACTURER_NAME): "TP IoT",
            (0x0000, zcl.BASIC_MODEL_IDENTIFIER): "TP-ZB-ENV",
            (0x0000, zcl.BASIC_POWER_SOURCE): 0x03,  # pile
        }
        self._write_measurements()

        # État de simulation.
        self.running = True  # False après `simctl stop`
        self.forced_sleep_until: float | None = None  # fin d'un `simctl sleep`
        self.awake_until = 0.0  # fin de la fenêtre d'éveil courante (nœud endormi par périodes)
        self.bad_pending = False  # True après `simctl bad`
        self.next_report_at = 0.0  # prochaine émission périodique
        self.last_payload: str | None = None  # dernier état publié, pour `simctl duplicate`
        self.last_seen: str | None = None  # `last_seen` du dernier état publié

    # ------------------------------------------------------------------ identité

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def sleepy(self) -> bool:
        return self.spec.sleepy

    # ------------------------------------------------------------------ sommeil

    def forced_asleep(self, now: float) -> bool:
        """Vrai pendant un sommeil forcé par `simctl sleep`."""
        if self.forced_sleep_until is not None and now >= self.forced_sleep_until:
            self.forced_sleep_until = None  # le sommeil forcé est terminé
        return self.forced_sleep_until is not None

    def can_report(self, now: float) -> bool:
        """Le nœud peut-il émettre son état périodique ?

        Un nœud endormi par périodes se réveille justement pour émettre ; seuls
        l'arrêt et le sommeil forcé l'en empêchent.
        """
        return self.running and not self.forced_asleep(now)

    def is_awake(self, now: float) -> bool:
        """Le nœud répond-il à une lecture d'attribut à l'instant `now` ?"""
        if not self.can_report(now):
            return False
        if not self.sleepy:
            return True  # toujours éveillé : récepteur allumé en permanence
        return now < self.awake_until  # endormi par périodes : seulement dans la fenêtre

    def on_wake(self, now: float) -> None:
        """Réveil du nœud : ouvre une fenêtre d'éveil (nœud endormi par périodes)."""
        if self.sleepy:
            self.awake_until = now + self.awake_window_s

    def force_sleep(self, now: float, seconds: float) -> None:
        """Sommeil forcé : plus aucune émission ni lecture pendant `seconds`."""
        self.forced_sleep_until = now + seconds
        self.awake_until = 0.0

    def wake(self, now: float) -> None:
        """Fin du sommeil forcé et réveil immédiat."""
        self.forced_sleep_until = None
        self.on_wake(now)

    def state_label(self, now: float) -> str:
        """État lisible pour `simctl status`."""
        if not self.running:
            return "arrêté"
        if self.forced_asleep(now):
            return f"sommeil forcé (reste {self.forced_sleep_until - now:.0f} s)"
        if not self.sleepy:
            return "éveillé"
        if now < self.awake_until:
            return f"éveillé (fenêtre, reste {self.awake_until - now:.1f} s)"
        return "endormi"

    # ------------------------------------------------------------------ mesures

    def measure(self) -> None:
        """Nouvelle mesure : l'environnement évolue, le capteur écrit ses attributs bruts."""
        for prop, walk in WALKS.items():
            start = getattr(self.spec, prop)
            value = self._env[prop]
            value += MEAN_REVERSION * (start - value) + self.rng.gauss(0.0, walk.sigma)
            self._env[prop] = max(walk.low, min(walk.high, value))
        # La batterie baisse lentement, sans jamais passer sous 0 %.
        self._env["battery"] = max(0.0, self._env["battery"] - self.spec.battery_drain)
        self._write_measurements()

        if self.bad_pending:
            # Capteur défaillant : la prochaine mesure publiée est hors plage.
            m = zcl.MEASUREMENTS["temperature"]
            self.attributes[m.attribute.key] = m.to_raw(BAD_TEMPERATURE_C)
            self.bad_pending = False

    def _write_measurements(self) -> None:
        for prop, m in zcl.MEASUREMENTS.items():
            self.attributes[m.attribute.key] = m.to_raw(self._env[prop])

    def read_attributes(self, attributes: list[zcl.Attribute]) -> dict[tuple[int, int], int | str]:
        """Réponse à une lecture d'attributs (ZCL « Read Attributes ») : valeurs brutes."""
        return {a.key: self.attributes[a.key] for a in attributes}

    def link_quality(self) -> int:
        """Qualité de lien (LQI) de la dernière trame reçue par le coordinateur."""
        return max(0, min(255, self.spec.lqi + self.rng.randint(-12, 12)))


def build_nodes(*, awake_window_s: float, seed: int | None = None) -> list[SensorNode]:
    """Crée les trois nœuds du contrat."""
    rng = random.Random(seed)
    return [SensorNode(spec, awake_window_s=awake_window_s, rng=random.Random(rng.random())) for spec in DEFAULT_SPECS]
