"""Capteur simulé d'un nœud Thread et charge JSON de la ressource CoAP /sensor.
Le couple (`e`, `n`) identifie une mesure : `e` est tiré au démarrage, `n` compte les mesures."""

from __future__ import annotations

import json
import random
import secrets

from iotcommon.constants import RANGES

# Limite de la ressource CoAP de la CLI, relevée à 128 dans le Dockerfile, moins le zéro final.
MAX_PAYLOAD = 127

# Valeur hors plage utilisée par `simctl bad` (température > 60 °C).
BAD_TEMPERATURE = 84.2


def _clamp(value: float, field: str) -> float:
    low, high = RANGES[field]
    return min(max(value, low), high)


class Sensor:
    """Marche aléatoire douce autour de valeurs plausibles, dans les plages."""

    def __init__(self, rng: random.Random | None = None):
        self.rng = rng or random.Random()
        self.epoch = secrets.token_hex(3)  # `e` : 6 chiffres hexadécimaux
        self.count = 0  # `n`
        self.temperature = self.rng.uniform(17.0, 24.0)
        self.humidity = self.rng.uniform(40.0, 60.0)
        self.pressure = self.rng.uniform(1005.0, 1020.0)
        self.battery = self.rng.uniform(85.0, 100.0)
        self.bad_next = False

    def sample(self) -> dict:
        self.count += 1
        self.temperature = _clamp(self.temperature + self.rng.gauss(0, 0.15), "temperature")
        self.humidity = _clamp(self.humidity + self.rng.gauss(0, 0.4), "humidity")
        self.pressure = _clamp(self.pressure + self.rng.gauss(0, 0.2), "pressure")
        self.battery = _clamp(self.battery - self.rng.uniform(0, 0.02), "battery")
        values = {
            "t": round(self.temperature, 1),
            "h": round(self.humidity, 1),
            "p": round(self.pressure, 1),
            "b": int(round(self.battery)),
            "n": self.count,
            "e": self.epoch,
        }
        if self.bad_next:  # mesure volontairement hors plage, une seule fois
            values["t"] = BAD_TEMPERATURE
            self.bad_next = False
        return values


class RefreshPolicy:
    """Décide quand remplacer la mesure exposée, d'après le compteur de lectures servies."""

    def __init__(self, period_s: float):
        self.period_s = period_s
        self.reads_at_exposure = 0
        self.exposed_at = 0.0
        self.bad = False

    def exposed(self, reads_at_exposure: int, now: float, bad: bool) -> None:
        self.reads_at_exposure = reads_at_exposure
        self.exposed_at = now
        self.bad = bad

    def served(self, reads_now: int) -> bool:
        return reads_now > self.reads_at_exposure

    def should_refresh(self, reads_now: int, now: float) -> bool:
        # Une mesure déjà lue serait écartée comme doublon par l'ingestion.
        if self.served(reads_now):
            return True
        # Hors plage : gardée jusqu'à sa 1re lecture, sinon un terminal endormi lu rarement la raterait.
        if self.bad:
            return False
        return now - self.exposed_at >= self.period_s


def encode(values: dict) -> str:
    """JSON compact : la CLI coupe ses arguments sur les espaces, donc aucun espace permis."""
    text = json.dumps(values, separators=(",", ":"), ensure_ascii=True)
    if " " in text or len(text) > MAX_PAYLOAD:
        raise ValueError(f"charge CoAP invalide ({len(text)} octets) : {text}")
    return text
