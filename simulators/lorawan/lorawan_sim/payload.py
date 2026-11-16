"""Charge utile applicative des nœuds (contrat, section 4.1), octets gros-boutistes.

Port 1, 7 octets : température int16 (centièmes de °C), humidité uint16
(centièmes de %), pression uint16 (dixièmes de hPa), batterie uint8 (%).
Port 2, 9 octets : jeton uint16, puis les 7 octets du port 1.
Port 10 (descendant), 3 octets : 0x01 puis le jeton uint16.

Le décodage côté serveur est fait par init/chirpstack/codec.js.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from iotcommon.constants import LORAWAN_CMD_READ_NOW


@dataclass
class Measure:
    temperature: float  # °C
    humidity: float     # %
    pressure: float     # hPa
    battery: int        # %


def encode_measure(m: Measure) -> bytes:
    """Mesure -> 7 octets (format « >hHHB » : gros-boutiste, int16, uint16, uint16, uint8)."""
    return struct.pack(
        ">hHHB",
        round(m.temperature * 100),
        round(m.humidity * 100),
        round(m.pressure * 10),
        m.battery,
    )


def encode_query_reply(token: int, m: Measure) -> bytes:
    """Réponse à une interrogation (port 2) : jeton puis mesure."""
    return struct.pack(">H", token) + encode_measure(m)


def decode_query_command(data: bytes) -> int | None:
    """Commande descendante du port 10. Renvoie le jeton, ou None si ce n'est pas une interrogation."""
    if len(data) == 3 and data[0] == LORAWAN_CMD_READ_NOW:
        return struct.unpack(">H", data[1:3])[0]
    return None
