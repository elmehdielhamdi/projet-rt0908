"""Capteur simulé d'un nœud Thread et charge utile CoAP de la ressource /sensor.

Charge (contrat, section 4.3), JSON compact sans espace :
    {"t":20.4,"h":49.0,"p":1013.0,"b":100,"n":57,"e":"a1b2c3"}

- `t`, `h`, `p`, `b` : température, humidité, pression, batterie ;
- `n` : compteur de mesures du nœud, incrémenté à chaque nouvelle mesure ;
- `e` : valeur aléatoire tirée au démarrage du nœud.
Le couple (`e`, `n`) identifie une mesure (dédoublonnage par l'ingestion).

La ligne de commande OpenThread découpe les arguments sur les espaces : la
charge ne doit donc contenir aucun espace, ce que garantit le JSON compact.
"""

from __future__ import annotations

import json
import random
import secrets

from iotcommon.constants import RANGES  # plages valides (contrat, section 2)

# Taille maximale de la ressource CoAP de la CLI, relevée à 128 octets dans le
# Dockerfile (kMaxBufferSize) ; une place est réservée au zéro final.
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
        """Nouvelle mesure : `n` augmente de 1, les valeurs évoluent un peu."""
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
    """Quand remplacer la mesure exposée par le serveur CoAP du nœud ?

    - dès qu'une lecture l'a servie (deux lectures ne doivent jamais renvoyer
      le même couple (e, n), sinon l'ingestion écarte la seconde comme doublon) ;
    - sinon au bout de `period_s` secondes ;
    - sauf pour une mesure hors plage (`simctl bad`) : elle reste exposée
      jusqu'à ce qu'une lecture l'ait réellement servie, sinon le scénario de
      rejet pourrait ne jamais être observé (terminal endormi lu rarement,
      lecture déjà signalée au moment où la mesure hors plage est posée).

    Les lectures sont repérées par le compteur de lectures servies du nœud :
    `exposed()` reçoit sa valeur au moment où la nouvelle mesure a été posée
    (le `Done` de `coap set`), `should_refresh()` sa valeur courante.
    """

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
        if self.served(reads_now):
            return True
        if self.bad:
            return False
        return now - self.exposed_at >= self.period_s


def encode(values: dict) -> str:
    """Encode la mesure en JSON compact, sans espace, en vérifiant la taille."""
    text = json.dumps(values, separators=(",", ":"), ensure_ascii=True)
    if " " in text or len(text) > MAX_PAYLOAD:
        raise ValueError(f"charge CoAP invalide ({len(text)} octets) : {text}")
    return text
