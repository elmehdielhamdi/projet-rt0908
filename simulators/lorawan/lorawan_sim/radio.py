"""Canal radio simulé entre les nœuds et les passerelles.

La radio est la seule partie qui n'existe pas : les trames, elles, sont de
vraies trames LoRaWAN. Une émission d'un nœud est « entendue » par chaque
passerelle en marche, avec un niveau de réception (RSSI, SNR) qui dépend du
couple nœud–passerelle, et un petit retard aléatoire (temps de traitement de
la passerelle). Une émission d'une passerelle est entendue par tous les nœuds ;
chaque nœud garde ce qui lui est destiné (DevAddr, MIC).
"""

from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .gateway import Gateway

# Canaux montants obligatoires de la région EU868 (MHz), connus de tout nœud
# avant même l'activation. Les cinq canaux du CFList ne sont pas utilisés.
UPLINK_CHANNELS_MHZ = (868.1, 868.3, 868.5)
# DR5 = facteur d'étalement 7, largeur de bande 125 kHz ; taux de codage 4/5.
UPLINK_DATR = "SF7BW125"
UPLINK_CODR = "4/5"

# Écart maximal entre les deux passerelles pour une même trame. Il doit rester
# bien inférieur à la fenêtre de dédoublonnage de ChirpStack (200 ms).
MAX_GATEWAY_SKEW_S = 0.08


class Listener(Protocol):
    name: str

    def on_air(self, phy: bytes, freq_mhz: float, datr: str, gateway: str) -> None: ...


class Radio:
    def __init__(self) -> None:
        self.gateways: list[Gateway] = []
        self.nodes: list[Listener] = []

    def link_quality(self, node: str, gateway: str) -> tuple[int, float]:
        """RSSI (dBm) et SNR (dB) d'une réception.

        Chaque couple nœud–passerelle a un niveau moyen fixe (tiré une fois
        pour toutes à partir des deux noms), auquel s'ajoute un bruit.
        """
        base = random.Random(f"{node}/{gateway}").uniform(-112.0, -68.0)
        rssi = round(base + random.gauss(0, 2))
        snr = round((rssi + 120) / 3 - 4 + random.gauss(0, 1), 1)
        return rssi, max(-20.0, min(12.0, snr))

    def uplink(self, node: str, phy: bytes, freq_mhz: float, datr: str = UPLINK_DATR, codr: str = UPLINK_CODR) -> int:
        """Émission d'un nœud. Renvoie le nombre de passerelles qui l'entendent.

        Toutes les passerelles reçoivent la trame avec les mêmes paramètres
        radio (fréquence, débit, taux de codage), à quelques dizaines de ms
        d'écart : ChirpStack les fusionne en un seul événement.
        """
        loop = asyncio.get_running_loop()
        heard = 0
        for gw in self.gateways:
            if not gw.active:
                continue
            rssi, snr = self.link_quality(node, gw.name)
            loop.call_later(random.uniform(0, MAX_GATEWAY_SKEW_S), gw.receive, phy, freq_mhz, datr, codr, rssi, snr)
            heard += 1
        return heard

    def downlink(self, gateway: str, phy: bytes, freq_mhz: float, datr: str) -> None:
        """Émission d'une passerelle : tous les nœuds l'entendent."""
        for node in self.nodes:
            node.on_air(phy, freq_mhz, datr, gateway)
